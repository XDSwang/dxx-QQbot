"""QQ 官方 OpenAPI 的 REST 动作（动作层）。

TokenManager 自持 token 状态；其余函数只发一次请求并返回 (成功, 结果)，
失败不抛异常，由调用方按业务决定怎么处理。

内容来源：2026-11-21 重构时从 common/qq_rest.py 原样搬移，行为不变。
"""

import base64
import json
import threading
import time
import urllib.error
import urllib.request

import config as bot_config

DEFAULT_API_BASE = "https://api.bot.qq.com"


TOKEN_URL = "https://bots.qq.com/app/getAppAccessToken"


DEFAULT_INTENTS = 33554432


class TokenManager:
    """获取并缓存 app_access_token（7200s 有效期，临近过期 60s 自动刷新）。"""

    def __init__(self, appid, secret, api_base=DEFAULT_API_BASE):
        self.appid = appid
        self.secret = secret
        self.api_base = api_base.rstrip("/")
        self._token = None
        self._expires_at = 0
        self._lock = threading.Lock()

    def get_token(self, force=False):
        with self._lock:
            now = time.time()
            if not force and self._token and now < self._expires_at - 60:
                return self._token
            data = json.dumps(
                {"appId": self.appid, "clientSecret": self.secret}
            ).encode("utf-8")
            req = urllib.request.Request(
                TOKEN_URL, data=data, method="POST",
                headers={"Content-Type": "application/json"},
            )
            try:
                with bot_config.urlopen(req, timeout=10) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                detail = e.read().decode("utf-8", "ignore")
                raise RuntimeError(f"获取 access_token 失败 HTTP {e.code}: {detail}")
            except Exception as e:
                raise RuntimeError(f"获取 access_token 失败: {e}")
            token = body.get("access_token")
            if not token:
                raise RuntimeError(f"access_token 为空: {body}")
            try:
                exp = int(body.get("expires_in", 7200))
            except (TypeError, ValueError):
                exp = 7200
            self._token = token
            self._expires_at = time.time() + exp
            return token


def send_message(token, appid, api_base, target_kind, target_id, content, msg_id=None):
    """
    发送被动/主动消息。target_kind: "group"（群）| "user"（单聊）。
    被动回复带 msg_id（来自事件的 d.id）可走 5 分钟有效窗口、避开主动频控。
    注意：GROUP_AT_MESSAGE_CREATE / C2C_MESSAGE_CREATE 这类消息事件必须用 msg_id；
    event_id 仅支持 INTERACTION_CREATE / GROUP_ADD_ROBOT / GROUP_MSG_RECEIVE 等特定事件。
    返回 (ok, resp_json_or_error_str)。
    """
    if target_kind == "group":
        path = f"/v2/groups/{target_id}/messages"
    else:
        path = f"/v2/users/{target_id}/messages"
    url = api_base.rstrip("/") + path
    body = {"content": content, "msg_type": 0}
    if msg_id:
        body["msg_id"] = msg_id
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"QQBot {token}",
            "X-Union-Appid": str(appid),
        },
    )
    try:
        with bot_config.urlopen(req, timeout=10) as resp:
            return True, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}: {e.read().decode('utf-8', 'ignore')}"
    except Exception as e:
        return False, str(e)


def _api_get(token, appid, api_base, path, timeout=10):
    """统一 GET，返回 (ok, resp_dict_or_err)。失败不抛异常（与 _api_post 对称）。"""
    url = api_base.rstrip("/") + path
    req = urllib.request.Request(
        url, method="GET",
        headers={
            "Authorization": f"QQBot {token}",
            "X-Union-Appid": str(appid),
        },
    )
    try:
        with bot_config.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "ignore")
            try:
                return True, json.loads(raw)
            except ValueError:
                return True, {"raw": raw}
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}: {e.read().decode('utf-8', 'ignore')}"
    except Exception as e:
        return False, str(e)


def _api_post(token, appid, api_base, path, body, timeout=15):
    """统一 POST，返回 (ok, resp_dict_or_err)。失败不抛异常。"""
    url = api_base.rstrip("/") + path
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"QQBot {token}",
            "X-Union-Appid": str(appid),
        },
    )
    try:
        with bot_config.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "ignore")
            try:
                return True, json.loads(raw)
            except ValueError:
                return True, {"raw": raw}
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}: {e.read().decode('utf-8', 'ignore')}"
    except Exception as e:
        return False, str(e)


def upload_image(token, appid, api_base, target_kind, target_id, png,
                 file_name="card.png"):
    """上传图片，返回 (file_info, err)。

    走「二进制直传」：官方 /files 接口的 file_data 字段，≤5MB 一次搞定，
    比分片上传（prepare → PUT → part_finish → 合并，4 次请求）省 3 次往返。
    单聊和群聊的上传接口隔离，不能混用。
    """
    path = (f"/v2/groups/{target_id}/files" if target_kind == "group"
            else f"/v2/users/{target_id}/files")
    body = {
        "file_type": 1,                       # 1=图片（png/jpg）
        "file_name": file_name,
        "file_data": base64.b64encode(png).decode("ascii"),
    }
    ok, info = _api_post(token, appid, api_base, path, body, timeout=25)
    if not ok:
        return None, info
    if isinstance(info, dict) and info.get("file_info"):
        return info["file_info"], None
    return None, str(info)[:300]


def send_image(token, appid, api_base, target_kind, target_id, file_info,
               msg_id=None, content=None):
    """用上一步的 file_info 发图片消息（msg_type=7）。

    content 非空 = 图文混排：官方 OpenAPI 允许 msg_type=7 的【图片】消息同时带
    content，客户端把文字显示在图片同属的一条消息里（其它文件类型会忽略 content）。
    这样「行情卡片 + /w 指令」就只占一条消息，而不是两条。
    """
    path = (f"/v2/groups/{target_id}/messages" if target_kind == "group"
            else f"/v2/users/{target_id}/messages")
    body = {"msg_type": 7, "media": {"file_info": file_info}}
    if msg_id:
        body["msg_id"] = msg_id
    if content:
        body["content"] = content
    return _api_post(token, appid, api_base, path, body, timeout=15)


class _ImageSendResult:
    """发图结果：可当 bool 用（兼容旧的 True/False 判断），另带 mixed 标记。

    mixed=True 表示 tail 已随图片一起发出，上层不用再单独补发文本。
    """

    def __init__(self, ok, mixed=False):
        self.ok = bool(ok)
        self.mixed = bool(mixed)

    def __bool__(self):
        return self.ok

    def __repr__(self):
        return f"_ImageSendResult(ok={self.ok}, mixed={self.mixed})"
