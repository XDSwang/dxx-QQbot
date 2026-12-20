# -*- coding: utf-8 -*-
"""聊天桥接客户端：把本地未识别的消息交给电脑侧的 user-memory 桥接服务。

零第三方依赖，Python 3.8+（桌面 / Termux 通用）。
设计原则：原有指令全部先走 base_handler，只有它静默时才尝试聊天；
聊天默认只在私聊或 @机器人 时触发，不把群聊刷屏。
地址策略：显式配置优先；没配就在本机私网里探查开放 8090 且 /health 自报
服务名的电脑，结果缓存并每次校验，IP 变了会自动重探。
"""

import argparse
import concurrent.futures
import ipaddress
import json
import os
import socket
import sys
import threading
import time
import urllib.error
import urllib.request

import config as bot_config

# 三态：0=保持/交给原流程，1=允许/成功，2=拒绝/失败
STATE_KEEP = 0
STATE_HIT = 1
STATE_MISS = 2

# 探查到的桥接服务必须自报这个名字，避免连到别人家的 8090
BRIDGE_SERVICE = "user-memory-bridge"

DEFAULT_SETTINGS = {
    "base": "",                 # 电脑侧桥接地址，如 http://192.168.1.100:8090；空则自动探查
    "token": "",                # 与电脑侧 QQMEM_TOKEN 一致
    "timeout": 200,             # 27B 生成慢，读超时给足
    "scope": "both",            # private / at / both / all
    "gap": 2.0,                 # 同一人最小请求间隔，防连发刷屏
    "port": 8090,               # 探查目标端口，与桥接服务一致
    "scan_timeout": 0.6,        # 单主机连接/健康校验超时秒，短一点
    "scan_workers": 16,         # 探查并发上限，避免扫爆局域网
    "cache_file": "",           # 探查结果缓存路径；空则用默认 ~/.qqchat_base.json
}

CACHE_TTL = 300.0               # 缓存免校验秒数；超过后重探
_last_request_at = {}

# 聊天桥接零历史：模型看不到上一条消息。本群最近一条"带图/@别人"后的一段时间内，
# 紧跟的纯文字多半是接着别人话题聊，模型必然理解错，短窗口内一律静默、不交模型。
# @机器人 是明确对话，不受此窗口限制。
CONTEXT_WINDOW = 60.0           # 接话上下文静默窗口（秒）
_group_context_at = {}          # {群号: 最近一条带图/@别人消息的时间戳}


def read_settings():
    """作用：从环境变量读取桥接配置，缺项用默认值。

    参数：无。

    返回值：dict，含 base / token / timeout / scope / gap / port / scan_timeout /
            scan_workers / cache_file。

    副作用：无。口令只从环境变量取，不落文件。
    """
    cfg = dict(DEFAULT_SETTINGS)
    cfg["base"] = os.environ.get("QQCHAT_BASE", "").strip()
    cfg["token"] = os.environ.get("QQCHAT_TOKEN", "").strip()
    try:
        cfg["timeout"] = float(os.environ.get("QQCHAT_TIMEOUT") or cfg["timeout"])
    except ValueError:
        pass
    cfg["scope"] = (os.environ.get("QQCHAT_SCOPE") or cfg["scope"]).strip().lower()
    try:
        cfg["gap"] = float(os.environ.get("QQCHAT_GAP") or cfg["gap"])
    except ValueError:
        pass
    try:
        cfg["port"] = int(os.environ.get("QQCHAT_PORT") or cfg["port"])
    except ValueError:
        pass
    try:
        cfg["scan_timeout"] = float(os.environ.get("QQCHAT_SCAN_TIMEOUT") or cfg["scan_timeout"])
    except ValueError:
        pass
    try:
        cfg["scan_workers"] = int(os.environ.get("QQCHAT_SCAN_WORKERS") or cfg["scan_workers"])
    except ValueError:
        pass
    cfg["cache_file"] = os.environ.get("QQCHAT_CACHE_FILE", "").strip()
    return cfg


def build_request(settings, qq, text, allow_skip=False):
    """作用：构造发往桥接服务 /chat 的 POST 请求。

    参数：
      settings: dict，read_settings 的结果。
      qq: str，发送者 QQ 号。
      text: str，本轮消息正文。
      allow_skip: bool，True 时桥接启用接话判断，模型对不值得回应的消息
                  返回 skipped=true（群聊免 @ 场景用）；False 时每条必回。

    返回值：urllib.request.Request，可直接交给 urlopen。

    副作用：无。不在这里发请求，也不拼本机路径。
    """
    body = json.dumps({"qq": qq, "text": text, "allow_skip": bool(allow_skip)},
                      ensure_ascii=False).encode("utf-8")
    return urllib.request.Request(
        settings["base"].rstrip("/") + "/chat",
        data=body,
        headers={"Content-Type": "application/json",
                 "X-QQMemory-Token": settings["token"]},
        method="POST",
    )


def fetch_reply(req, timeout):
    """作用：向桥接服务发一次请求并取回回复文本。

    参数：
      req: urllib.request.Request，build_request 的结果。
      timeout: float，读超时秒数。

    返回值：tuple(str, int)，(回复文本, 状态)；STATE_HIT=1 成功，STATE_MISS=2 失败。

    副作用：发起一次局域网请求；失败时写一行诊断，不抛异常给调用方。
    """
    try:
        with bot_config.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        bot_config.echo("[chat] 桥接请求失败：%s" % str(exc)[:120])
        return "", STATE_MISS
    if not data.get("ok"):
        bot_config.echo("[chat] 桥接返回错误：%s" % data.get("error", "unknown"))
        return "", STATE_MISS
    # 桥接接话判断（allow_skip=true 时）：skipped=true 表示模型认为不该接话。
    if data.get("skipped"):
        return "", STATE_MISS
    return str(data.get("reply") or "").strip(), STATE_HIT


def is_private_ip(text):
    """作用：判断字符串是否为可探查的私有 IPv4（排除回环/链路本地）。

    参数：
      text: str，待判断的 IP 字符串。

    返回值：bool，是私有 IPv4 返回 True，否则 False。

    副作用：无，纯计算。
    """
    try:
        addr = ipaddress.ip_address(text)
    except ValueError:
        return False
    return addr.version == 4 and addr.is_private and not addr.is_loopback and not addr.is_link_local


def local_cidrs():
    """作用：枚举本机所在私有 /24 网段，作为探查候选。

    参数：无。

    返回值：list[str]，去重后的 CIDR 字符串，如 ['192.168.x.0/24']；取不到返回空列表。

    副作用：无网络发包，只查本机接口地址。取默认出口用 UDP connect（不真正发包）。
    """
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("10.255.255.255", 1))
        ips.add(probe.getsockname()[0])
    except OSError:
        pass
    finally:
        probe.close()
    nets = []
    for ip in sorted(ips):
        if not is_private_ip(ip):
            continue
        cidr = str(ipaddress.ip_network("%s/24" % ip, strict=False))
        if cidr not in nets:
            nets.append(cidr)
    return nets


def probe_host(host, settings):
    """作用：探测单个 IP 的桥接端口，确认是自家服务才返回地址。

    参数：
      host: str，目标 IPv4。
      settings: dict，read_settings 的结果，用 port / scan_timeout。

    返回值：str，命中返回 http://host:port，否则空串。

    副作用：发一次 TCP 连接 + 一次 GET /health；失败静默，不写文件、不抛异常。
    """
    port = int(settings["port"])
    timeout = float(settings["scan_timeout"])
    url = "http://%s:%d" % (host, port)
    try:
        with bot_config.urlopen(url + "/health", timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError):
        return ""
    if data.get("service") == BRIDGE_SERVICE and data.get("ok"):
        return url
    return ""


def scan_bridge(settings):
    """作用：并发扫描本机私网，找出自家桥接服务地址。

    参数：
      settings: dict，read_settings 的结果，用 scan_workers。

    返回值：str，首个命中的 http://host:port，全无命中返回空串。

    副作用：向候选网段每台主机发一次探测；命中即取消其余任务，不写文件。
    """
    targets = []
    for cidr in local_cidrs():
        for host in ipaddress.ip_network(cidr, strict=False).hosts():
            targets.append(str(host))
    if not targets:
        return ""
    workers = max(1, min(64, int(settings["scan_workers"])))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(probe_host, host, settings): host for host in targets}
        for future in concurrent.futures.as_completed(futures):
            try:
                url = future.result()
            except Exception:
                url = ""
            if url:
                for other in futures:
                    other.cancel()
                return url
    return ""


def cache_path(settings):
    """作用：算出探查结果的缓存文件路径。

    参数：
      settings: dict，read_settings 的结果，cache_file 为空时用默认路径。

    返回值：str，缓存文件绝对路径。

    副作用：无，只拼路径不创建文件。
    """
    custom = (settings.get("cache_file") or "").strip()
    if custom:
        return os.path.expanduser(custom)
    return os.path.expanduser("~/.qqchat_base.json")


def read_cached_base(settings):
    """作用：读取缓存的桥接地址与时间戳。

    参数：
      settings: dict，read_settings 的结果。

    返回值：tuple(str, float)，(地址, 写入时间戳)；无缓存或格式错误返回 ('', 0.0)。

    副作用：只读文件；文件不存在返回空，不抛异常。
    """
    try:
        with open(cache_path(settings), "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return str(data.get("base") or ""), float(data.get("ts") or 0.0)
    except (OSError, ValueError, TypeError):
        return "", 0.0


def write_cached_base(settings, base):
    """作用：把探查到的桥接地址写入缓存。

    参数：
      settings: dict，read_settings 的结果。
      base: str，http://host:port 形式的地址。

    返回值：bool，写入成功 True，失败 False。

    副作用：创建/覆盖缓存文件；写入失败静默返回 False，不影响主流程。
    """
    try:
        payload = json.dumps({"base": base, "ts": time.time()})
        with open(cache_path(settings), "w", encoding="utf-8") as handle:
            handle.write(payload)
        return True
    except OSError:
        return False


def resolve_base(settings):
    """作用：解析可用的桥接地址——显式配置优先，否则用缓存并校验，失效再全网段探查。

    参数：
      settings: dict，read_settings 的结果。

    返回值：str，可用地址 http://host:port；确定拿不到返回空串。

    副作用：命中探查时更新缓存文件；显式配置时不探查、不读缓存、不写缓存。
            缓存地址会发一次轻量校验，IP 变了自动触发重扫。
    """
    explicit = (settings.get("base") or "").strip()
    if explicit:
        return explicit.rstrip("/")

    cached, cached_at = read_cached_base(settings)
    if cached and time.time() - cached_at < CACHE_TTL:
        return cached
    if cached:
        verified = probe_host(_host_from_url(cached), settings)
        if verified:
            write_cached_base(settings, verified)
            return verified

    found = scan_bridge(settings)
    if found:
        write_cached_base(settings, found)
        bot_config.echo("[chat] 探查到桥接服务：%s" % found)
    return found


def _host_from_url(url):
    """作用：从 http://host:port 里取出 host，供缓存校验复用探测函数。

    参数：
      url: str，http://host:port 形式的地址。

    返回值：str，host；解析失败返回空串。

    副作用：无，纯字符串处理。
    """
    try:
        return url.split("//", 1)[1].split(":", 1)[0]
    except (IndexError, AttributeError):
        return ""


def _mentions_others(text, ctx):
    """群消息是否明确@了别人（不是@机器人）。官方占位符 <@...> 或开头明文 @昵称都算。"""
    raw = str((ctx or {}).get("raw") or text or "")
    return "<@" in raw or raw.lstrip().startswith(("@", "＠"))


def check_chat_scope(ctx, settings):
    """作用：判断这条消息是否允许触发聊天。

    参数：
      ctx: dict，传输层给的上下文，含 channel/message_type/at_me。
      settings: dict，read_settings 的结果，scope 取值 private/at/both/all。

    返回值：int，STATE_HIT=1 允许，STATE_MISS=2 静默。

    副作用：无。默认 both：私聊或 @机器人 才回，避免群里闲聊刷屏。
    """
    ctx = ctx or {}
    channel = str(ctx.get("channel") or ctx.get("message_type") or "").lower()
    is_private = channel in ("private", "c2c")
    is_at = bool(ctx.get("at_me"))
    scope = settings["scope"]
    if scope == "all":
        return STATE_HIT
    if scope == "private":
        return STATE_HIT if is_private else STATE_MISS
    if scope == "at":
        return STATE_HIT if is_at else STATE_MISS
    return STATE_HIT if (is_private or is_at) else STATE_MISS


def check_cooldown(qq, settings):
    """作用：限制同一人的请求频率，并校验口令是否配置。

    参数：
      qq: str，发送者 QQ。
      settings: dict，read_settings 的结果。

    返回值：int，STATE_HIT=1 可以请求，STATE_MISS=2 口令缺失或间隔太短。

    副作用：成功放行时更新模块级 _last_request_at 时间戳；不写文件。
            地址由 resolve_base 负责，这里不再校验 base，避免探查地址被挡。
    """
    if not settings["token"]:
        return STATE_MISS
    now = time.time()
    gap = max(0.0, float(settings["gap"]))
    if now - _last_request_at.get(qq, 0.0) < gap:
        return STATE_MISS
    _last_request_at[qq] = now
    return STATE_HIT


class ChatReply(str):
    """标记类型：来自聊天模型的回复。

    作用：继承 str 保有全部字符串行为，仅供发送端 isinstance 识别；
    发送端识别到就不附加「连接状态 / 响应时间」注记，让聊天回复
    只有模型正文，完全模仿真人发言。

    参数：无（构造参数与 str 一致，传回复正文）。

    返回值：str 子类实例，可当普通字符串使用。

    副作用：无。
    """
    pass


def make_chat_fallback(settings=None):
    """作用：生成可注入 qq_common.make_handler 的聊天兜底函数。

    参数：
      settings: dict|None，桥接配置；None 时读环境变量。

    返回值：callable(text, ctx) -> str|None，命中聊天条件时返回模型回复，否则 None。

    副作用：无（闭包只在被调用时发网络请求）。调用方须保证已通过群白名单与余额判定。
    """
    cfg = settings or read_settings()
    # 全局聊天互斥锁：同一时刻整个 bot 只生成一条聊天回复（单线），
    # 别的聊天请求撞锁直接跳过，不排队不堆积；指令回复不走这里不受影响。
    busy_lock = threading.Lock()

    def fallback(text, ctx=None):
        info = ctx or {}
        channel = str(info.get("channel") or info.get("message_type") or "").lower()
        is_group = channel == "group"
        at_me = bool(info.get("at_me"))
        # —— 记录"本群最近一条带图/@别人"的时间，供后续纯文字判定上下文 ——
        # 只在群消息记；@机器人(at_me)是明确对话，不算"接别人话题"的信号。
        mentions_other = is_group and not at_me and _mentions_others(text, info)
        has_image = bool(info.get("image_url"))
        if is_group and (mentions_other or has_image):
            gid = str(info.get("group_id") or "")
            if gid:
                _group_context_at[gid] = time.time()
        # 带图片的消息不接话：聊天桥接是纯文本，模型看不到图片内容，硬答必然答非所问。
        # 紫卡分析带图在 official_flow 走独立 OCR 分支，不会进到这里，不受影响。
        if has_image:
            return None
        # 群里明确@了别人（不是@机器人）的消息不接话：那是针对特定人的对话，机器人插进去会答非所问。
        if mentions_other:
            return None
        # 群里紧跟在"带图/@别人"后面的纯文字（没@机器人、没图）：模型零历史，
        # 看不到上一条，硬答必错；短窗口内静默。@机器人 是明确对话，不受窗口限制。
        if is_group and not at_me and not has_image:
            gid = str(info.get("group_id") or "")
            last = _group_context_at.get(gid, 0.0)
            if gid and (time.time() - last) < CONTEXT_WINDOW:
                return None
        # 队列里还有等待处理的任务（官方流 job 打的标记）：跳过，保持单线不堆积。
        if info.get("queue_backlog"):
            return None
        if check_chat_scope(ctx, cfg) != STATE_HIT:
            return None
        qq = str(info.get("user_id") or "").strip()
        if not qq:
            return None
        if check_cooldown(qq, cfg) != STATE_HIT:
            return None
        base = resolve_base(cfg)
        if not base:
            return None
        if not busy_lock.acquire(blocking=False):
            return None
        try:
            request_cfg = dict(cfg)
            request_cfg["base"] = base
            # 接话判断只给群聊免 @ 消息开：私聊、@ 机器人是明确对话，每条必回。
            is_group = info.get("channel") == "group" or info.get("message_type") == "group"
            allow_skip = is_group and not info.get("at_me")
            reply, state = fetch_reply(
                build_request(request_cfg, qq, text, allow_skip=allow_skip), cfg["timeout"])
        finally:
            busy_lock.release()
        # 用 ChatReply 包一层：发送端据此跳过状态/耗时注记，只发模型正文。
        return ChatReply(reply) if state == STATE_HIT and reply else None

    return fallback


def make_chat_handler(base_handler, settings=None):
    """作用：包装原 handler 的便捷写法，原指令优先、静默时尝试聊天。

    参数：
      base_handler: callable(text, ctx) -> str|None，原有指令处理器。
      settings: dict|None，桥接配置；None 时读环境变量。

    返回值：callable(text, ctx) -> str|None，可直接传给 OneBot / 官方后端。

    副作用：无（闭包只在调用时发网络请求）。正式接入推荐用 make_chat_fallback 注入，
            以便复用已有的群白名单与余额判定。
    """
    fallback = make_chat_fallback(settings)

    def handler(text, ctx=None):
        original = base_handler(text, ctx)
        return original if original else fallback(text, ctx)

    return handler


def main(argv=None):
    """作用：命令行自检，直接打一次桥接服务并打印回复。

    参数：
      argv: list[str]|None，命令行参数；None 时取 sys.argv[1:]。

    返回值：int，0 成功，1 请求失败。

    副作用：向标准输出打印回复或错误；不修改机器人状态。
    """
    parser = argparse.ArgumentParser(prog="chat_client.py", description="聊天桥接自检")
    parser.add_argument("--base", default=None, help="桥接地址，默认读 QQCHAT_BASE；留空则自动探查")
    parser.add_argument("--token", default=None, help="访问口令，默认读 QQCHAT_TOKEN")
    parser.add_argument("--qq", default=None, help="测试用 QQ 号（发消息时必填）")
    parser.add_argument("--text", default=None, help="测试消息（发消息时必填）")
    parser.add_argument("--timeout", type=float, default=None, help="读超时秒数")
    parser.add_argument("--show-base", action="store_true", help="只打印解析到的桥接地址并退出")
    args = parser.parse_args(argv)

    settings = read_settings()
    if args.base:
        settings["base"] = args.base
    if args.token:
        settings["token"] = args.token
    if args.timeout:
        settings["timeout"] = args.timeout
    base = resolve_base(settings)
    if args.show_base:
        print(base)
        return 0 if base else 1
    if not base:
        print("未找到桥接服务，请确认电脑侧已启动或手动指定 --base。", file=sys.stderr)
        return 1
    if not args.qq or not args.text:
        print("发消息自检需要同时提供 --qq 和 --text。", file=sys.stderr)
        return 1
    settings["base"] = base
    reply, state = fetch_reply(build_request(settings, args.qq, args.text), settings["timeout"])
    if state != STATE_HIT:
        print("请求失败，请检查桥接地址、口令与服务状态。", file=sys.stderr)
        return 1
    print(reply)
    return 0


if __name__ == "__main__":
    sys.exit(main())
