"""官方 QQ 机器人会话编排（组合层）。

OfficialBot 只调度动作层能力，不重新实现动作：连接网关、维护心跳链、
判定会话健康、补发断线期间遗漏的事件、组装并发出回复。
run_official_bot 负责装配与调用顺序。状态归业务层。

内容来源：2026-11-21 重构时从 qq_official.py 原样搬移，行为不变。
"""

import json
import os
import queue
import re
import socket
import sys
import threading
import time
import urllib.parse

import config as bot_config
import drops
import qq_common
import rescue_line
import wm
import worldstate
from onebot import WSConn, client_handshake

from ..actions import (
    gateway_actions,
    group_permission_actions,
    heartbeat_actions,
    log_actions,
    reply_actions,
    rest_actions,
    riven_actions,
)
from ..common import gateway_config, time_format
from . import riven_flow, self_wake_flow

try:                       # 可选通道：手机漏拷这个文件也不能让整个机器人起不来
    import qq_markdown
except ImportError:        # pragma: no cover - 取决于部署文件是否齐全
    qq_markdown = None

_active_fail_at = [0.0]


def _first_image_url(event_data):
    """从群/单聊事件的 attachments 里取第一张图片 URL，没有返回 None。

    参数：event_data = 网关事件体 d。
    返回：图片 URL 字符串或 None。
    """
    for att in (event_data.get("attachments") or []):
        ctype = str(att.get("content_type") or "")
        if ctype.startswith("image/") or att.get("url"):
            return att.get("url")
    return None


def _is_riven_analyze_command(text, has_image):
    """判定是否紫卡分析意图：明确指令词，或「@机器人 + 发图」且带分析字样。

    参数：text = 剥离 @ 与 dxx 前缀后的文本；has_image = 本条消息是否带图片。
    返回：True/False。
    副作用：无；明确指令词复用动作层常量，避免两处词表漂移。
    """
    body = (text or "").strip().lower()
    if riven_actions.riven_actions_is_explicit_command(body):
        return True
    # 带图时「紫卡」「分析」任意出现也算，容忍「帮我分析这张紫卡」
    return bool(has_image and ("紫卡" in body or "分析" in body or "riven" in body))


class OfficialBot:
    def __init__(self, appid, secret, handler, api_base=rest_actions.DEFAULT_API_BASE,
                 intents=rest_actions.DEFAULT_INTENTS):
        self.appid = appid
        self.secret = secret
        self.api_base = api_base.rstrip("/")
        self.intents = intents
        self.handler = handler
        self.token_mgr = rest_actions.TokenManager(appid, secret, api_base)
        self._stop = threading.Event()
        self._created_at = time.time()   # 对象创建时刻：自唤醒用它算启动宽限
        self._seq = None
        # 断线补发状态：READY 存会话 ID、会话结束记时刻，_resuming 标记补发阶段。
        self._session_id = ""
        self._session_ended_at = 0.0
        self._resuming = False
        self._hb_timer = None
        # 网关会话健康状态（读循环单线程写、心跳线程只读；浮点赋值本身原子）
        self._hb_generation = 0       # 心跳链代次：重连后旧链按代次自行退出
        self._last_frame_at = 0.0     # 最后一次收到服务端任意帧
        self._last_ack_at = 0.0       # 最后一次收到心跳 ACK
        self._last_event_at = 0.0     # 最后一次收到 op0 dispatch 消息事件
        self._session_started_at = 0.0
        self._last_gap_seconds = 0.0   # 上次断线空窗，供指令回复附带连接状态用
        self._last_proof_at = 0.0     # 上一次写存活存证
        self._last_hb_at = 0.0        # 最近一次成功发出 op1 的时间
        self._hb_interval = 0.0       # 当前会话心跳间隔（Hello 下发）
        try:
            self._session_max = float(os.environ.get(
                "WM_QQ_SESSION_MAX", gateway_config.GATEWAY_SESSION_MAX_SECONDS))
        except (TypeError, ValueError):
            self._session_max = float(gateway_config.GATEWAY_SESSION_MAX_SECONDS)
        # 用户查询的异步处理：每个会话一条串行队列 + 一个工作线程。
        # 只有真的跑起网关主循环（_loop）时才开启；测试里直接调 _dispatch_reply
        # 仍是同步执行，断言不受影响。
        self._async_replies = False
        self._reply_queues = {}
        self._reply_threads = {}
        self._reply_qlock = threading.Lock()
        # 机器人自己的名字（GET /users/@me 自动取，失败再用 WM_QQ_BOT_NAME 兜底）；
        # 有的客户端把「@机器人」发成明文「@昵称」而不是占位符，没有它就没法判断
        # 「@ 的是不是我」。WM_QQ_BOT_NAME 让用户显式写死昵称，避免 @me 接口抽风时
        # 明文 @机器人 认不出来、免前缀指令静默（线上「@ 了没反应」的根因之一）。
        self.bot_name = os.environ.get("WM_QQ_BOT_NAME", "") or ""
        # 自身 openid（READY.user.id / /users/@me.id）：全量消息里「@机器人」还会
        # 写成不带叹号的 <@openid>，只能靠它精确比对，别把 @普通成员也当成 @我。
        self.bot_openid = ""
        # 群作用域 openid（群里 @机器人 时正文占位符 <@群作用域id> 用的就是它，
        # 与 /users/@me 的全局 openid 不是同一个）——没有它，全量模式下「@机器人 x」
        # 精确比对永远对不上、免前缀指令被当闲聊静默。值稳定，从日志占位符提取填入。
        self.bot_group_openid = os.environ.get("WM_QQ_BOT_GROUP_OPENID", "") or ""
        self._self_tries = 0

    def stop(self):
        self._stop.set()
        self._cancel_heartbeat()

    def _cancel_heartbeat(self):
        """取消当前心跳 Timer，并让旧链在下次触发时按代次自行退出。

        旧链若不收干净，会一直持有上一次连接的 conn，每 45s 往死 socket 发帧
        （异常被吞）并无限续期；重连次数越多僵尸线程越多。
        """
        self._hb_generation += 1
        t = self._hb_timer
        self._hb_timer = None
        if t is not None:
            try:
                t.cancel()
            except Exception:
                pass

    def send_active(self, kind, target_id, text, at_user=None):
        """主动推送（不带 msg_id）：用于世界状态定时监控。

        at_user：发起监控的人（member_openid，可为单个或列表）。群聊推送时在
        卡片最前面 @ 他 —— 官方 @ 标签 `<qqbot-at-user id="..." />` 只在原生
        Markdown 里生效，因此只在 Markdown 通道加；私聊 / 纯文本回退不加（会变原文）。

        前提：群管理员 / 用户在机器人资料页打开「机器人主动在群聊内发言」开关
        （对应 GROUP_MSG_RECEIVE / C2C_MSG_RECEIVE 事件），否则固定 40034105。
        结构：与 WM 交易卡片同一套单条 Markdown 通道，但把【文字标签放在图片上方】
        —— 交易卡是「图在上、字在下」，监控反过来「字在上、图在下」，一条消息搞定。
        做法：原生 Markdown（msg_type=2）内容里先写标签文字、再写图片标签即可，
        QQ 自定义 Markdown 允许文字排在图片前面（不像富媒体 caption 永远在图下），
        因此「单条消息 + 字在上」两者可同时成立，原图完全不变。
        优先单条 Markdown；Markdown 不可用 / 没拿到图片引用 / 发送失败时回退：
          两条消息（文字标签在上 + 卡片图在下，保持「字在上」意图）→ 纯文本。
        两者都失败才返回 False，由 ws_monitor 暂存、等本会话有人发消息时随回复带出。
        失败日志按 5 分钟节流。
        """
        if not target_id:
            return False
        try:
            from ws_monitor import monitor_label
            label = monitor_label(text)
        except Exception:
            label = ""
        # 推送时 @ 发起监控的人（只群聊；私聊没有 @ 概念）。at_user 可能是单个
        # member_openid 或列表（同栏目多人订阅时逐个 @）。官方 @ 标签只在原生
        # Markdown 里生效，所以只在 Markdown 通道加，纯文本回退不加（否则原文外露）。
        at_tag = ""
        if kind == "group" and at_user:
            uids = (at_user if isinstance(at_user, (list, tuple, set))
                    else [at_user])
            at_tag = "".join('<qqbot-at-user id="%s" />' % str(u).strip()
                             for u in uids if str(u).strip())
        try:
            token = self.token_mgr.get_token()
        except Exception as e:
            log_actions.flog(f"主动推送取 token 失败: {e}")
            return False
        mode = (os.environ.get("WM_WS_CARD") or "always").strip().lower()
        if mode not in ("off", "0", "false", "no", "none"):
            try:
                import render_card
                pngs = render_card.render(text, title="星际战甲 · 监控推送")
            except Exception:
                pngs = None
            if pngs:
                # 单条 Markdown：文字标签在上、卡片图在下（与交易卡反过来，占一条消息）
                if self._send_active_markdown(token, kind, target_id, pngs, label,
                                              at_tag=at_tag):
                    _active_fail_at[0] = 0.0
                    log_actions.flog(f"主动推送(单条Markdown·字在上)成功: {kind} {target_id} "
                         f"{label or '【监控信息如下】'} 张数={len(pngs)}")
                    print(f"[official] 主动推送 单条Markdown(字在上) {kind} {target_id} "
                          f"{label or '【监控信息如下】'}（{len(pngs)} 张）", file=sys.stderr)
                    return True
                # Markdown 没成（没图引用 / 被拒 / 关了）：回退两条消息（字在上+图在下），
                # 保证「字在上」的意图在兜底时也不丢；多页卡片图也能全部发出
                label_sent = False
                if label:
                    ok_l, _ = rest_actions.send_message(token, self.appid, self.api_base,
                                          kind, target_id, label, msg_id=None)
                    label_sent = ok_l
                res = self._reply_images(token, kind, target_id, pngs, None,
                                         content=None)
                if res and res.ok:
                    _active_fail_at[0] = 0.0
                    log_actions.flog(f"主动推送(两条·字在上)成功: {kind} {target_id} "
                         f"{label or '【监控信息如下】'} 张数={len(pngs)}")
                    print(f"[official] 主动推送 两条(字在上) {kind} {target_id} "
                          f"{label or '【监控信息如下】'}（{len(pngs)} 张）", file=sys.stderr)
                    return True
                # 图片也没发成：补发纯文本；标签若已发出则省略，避免重复
                fb = text if label_sent else ((label + "\n\n" + text) if label else text)
                ok2, info2 = rest_actions.send_message(token, self.appid, self.api_base,
                                          kind, target_id, fb, msg_id=None)
                if ok2:
                    _active_fail_at[0] = 0.0
                    return True
                log_actions.flog("主动推送图片与文本均失败")
        # 回退纯文本（卡片模式关 / 渲染失败 / 上面都没成功）
        body = (label + "\n\n" + text) if label else text
        ok, info = rest_actions.send_message(token, self.appid, self.api_base,
                                kind, target_id, body, msg_id=None)
        if not ok:
            now = time.time()
            if now - _active_fail_at[0] >= 300:
                _active_fail_at[0] = now
                log_actions.flog(f"主动推送失败（转为随消息附带）: {info}")
        else:
            _active_fail_at[0] = 0.0
            log_actions.flog(f"主动推送文本成功: {kind} {target_id}")
        return ok

    def _send_active_markdown(self, token, kind, target_id, pngs, label,
                              at_tag=""):
        """单条 Markdown 主动推送：文字标签在上、卡片图在下（与交易卡反过来）。

        复用 qq_markdown 的原生 Markdown 通道（msg_type=2）：内容里先写标签文字、
        再逐个写图片标签，即可实现「字在上、图在下」且只占一条消息，原图不变。
        多页卡片逐张上传并依次排在标签下方。无图引用 / Markdown 关闭 / 发送失败
        时返回 False，由 send_active 回退两条消息或纯文本。
        """
        if qq_markdown is None or not qq_markdown.enabled():
            return False
        try:
            tags = []
            for png in pngs[:4]:
                url = qq_markdown.resolve_image_url(
                    [png], token, self.appid, self.api_base)
                if not url:
                    log_actions.flog("主动推送 Markdown 未取得图片引用，回退两条消息")
                    return False
                tags.append(f"![img {qq_markdown.image_markup_size([png])}]({url})")
        except Exception as e:
            log_actions.flog(f"主动推送 Markdown 取图失败: {e}")
            return False
        # @ 标签在最前（原生 Markdown 生效），随后文字在上、图在下
        md = ((at_tag.strip() + "\n") if at_tag and at_tag.strip() else "") \
            + ((label.strip() + "\n\n") if label and label.strip() else "") \
            + "\n".join(tags)
        try:
            ok, info = qq_markdown.send(token, self.appid, self.api_base, kind,
                                        target_id, {"content": md}, msg_id=None)
        except Exception as e:
            log_actions.flog(f"主动推送 Markdown 发送异常: {e}")
            return False
        if not ok:
            log_actions.flog(f"主动推送 Markdown 发送失败({info})，回退两条消息")
        return bool(ok)

    def connection_health(self):
        """返回 (是否健康, 说明)：最近 SELF_WAKE_UNHEALTHY_SECONDS 秒内收到过网关帧 / 心跳 ACK 就算健康。

        参数：无。
        返回：(bool 健康, str 说明)；说明带「最后帧=xxs前 会话=xxs」供自唤醒日志定位。
        副作用：无，只读本对象的状态字段。
        前置条件：网关主循环启动后调用；还没连过网关时按「不健康」返回，好让自唤醒去救。
        """
        now = time.time()
        seen = max(float(self._last_frame_at or 0.0), float(self._last_ack_at or 0.0))
        if seen <= 0.0:
            if now - self._created_at < self_wake_flow.SELF_WAKE_STARTUP_GRACE_SECONDS:
                return True, "启动宽限"
            return False, "尚未连过网关"
        age = now - seen
        if age < self_wake_flow.SELF_WAKE_UNHEALTHY_SECONDS:
            return True, "最近有帧"
        return False, "最后帧=%.0fs前 会话=%.0fs" % (
            age, now - float(self._session_started_at or now))

    def run_forever(self):
        # 启动即落一条追加式存证：日志里连这行都没有 = 进程没起来 / 被冻结，
        # 有这行但一直没有「收到」= 网关没推事件，两者一眼分开。
        log_actions.trace_chain("连接", "进程已启动，进入 run_forever（准备连接网关）")
        log_actions.life("网关接收", "启动", tid=threading.current_thread().name)
        round_no = 0
        try:
            while not self._stop.is_set():
                round_no += 1
                try:
                    self._connect_loop()
                except Exception as e:
                    print(f"[official] 连接/处理出错: {e}", file=sys.stderr)
                    log_actions.flog(f"连接/处理出错，准备重连: {e}")
                    log_actions.life("网关接收", "异常", 轮次=round_no,
                         原因=("%s: %s" % (type(e).__name__, str(e)[:120])))
                    log_actions.trace_chain("连接", "连接异常，准备重连: %s" % str(e)[:200])
                # 代码只等 5 秒就重连；若日志里「重连等待」到下次「会话建立」
                # 相隔几分钟，那是进程被 Doze 冻结没被调度，不是重连间隔太大。
                log_actions.life("网关接收", "重连等待", 轮次=round_no, 等待秒=5)
                if self._stop.wait(5):
                    break
        except KeyboardInterrupt:
            self.stop()
        finally:
            log_actions.life("网关接收", "退出", 轮次=round_no)

    # ---- 连接并维持网关会话 ----
    def _connect_loop(self):
        token = self.token_mgr.get_token()
        self._fetch_self(token)
        gateway = self._get_gateway(token)
        u = urllib.parse.urlparse(gateway)
        host = u.hostname or "api.bot.qq.com"
        port = u.port or 443
        path = u.path or "/"
        if u.query:
            path += "?" + u.query
        sock = socket.create_connection((host, port), timeout=15)
        # 长连接空闲读取超时：必须 > 网关心跳间隔(约45s)，否则空闲期被误判断线→重连死循环
        sock.settimeout(90)
        if u.scheme == "wss":
            ctx = bot_config.ssl_context()   # 与 REST 共用同一套 CA / 降级策略
            sock = ctx.wrap_socket(sock, server_hostname=host)
        # 握手返回值是「101 响应之后已被读进来的剩余字节」：QQ 网关常在握手后
        # 立刻发 op10 Hello，两者可能落在同一个 TCP 段里。丢掉它会让客户端干等
        # 90 秒读超时才重连（现象：日志显示已连网关，但一直没有任何事件）。
        leftover = client_handshake(sock, host, port, path, token=None)
        conn = WSConn(sock, client_mask=True, initial=leftover)   # 客户端→服务端 发帧需掩码
        print(f"[official] 已连网关 {host}{path}", file=sys.stderr)
        log_actions.flog(f"已连网关 {host}{path}")
        now = time.time()
        # 「上次会话结束 → 本次会话建立」的真实空窗：代码只等 5 秒，超出即连接
        # 曾中断（多为网络断开 / WiFi 休眠 / 手机切网；也可能进程被冻）。
        # 显式落盘，事后不用猜「重连怎么这么久」。
        gap = (now - self._session_ended_at) if self._session_ended_at else 0.0
        log_actions.life("网关接收", "会话建立", host=host,
             断线空窗秒=round(gap, 1),
             判定=("空窗偏大(多为网络中断或进程未调度)" if gap > 20 else "正常重连"))
        if gap > 20:
            log_actions.flog(f"⚠️ 断线空窗 {gap:.1f}s：此窗口内他人@/指令 QQ 不缓存、已丢失，"
                 f"需对方在连接恢复后重发（即「第一条没反应、第二条才成功」）")
            # 11-20 用户最终定：不再主动发群播报。断线状态改为挂在指令回复上
            # （见 build_connection_status_note / _do_reply），用户发指令时才带。
            # 同日把断线救援整体隔离到 rescue_line.py（RESCUE_ENABLED=False 默认关）：
            # 这里只经 rescue_line 判断是否起亮屏/解锁自救线程，代码全在救援专线里，
            # 删掉那个文件也不影响本段断线事实日志与下面的状态记录。
            if rescue_line.rescue_is_enabled():
                threading.Thread(target=rescue_line.rescue_then_offline_notice,
                                 args=(self, now, gap, self.appid, self.secret, self.api_base),
                                 daemon=True).start()
        # 保存本轮实测空窗，供后续指令回复附带「上次断线多久」；必须在刷新
        # _session_started_at 之前取用（gap 是基于旧会话结束时刻算出来的）。
        self._last_gap_seconds = gap
        self._session_started_at = now
        self._last_frame_at = now
        self._last_ack_at = now
        # 新会话不继承上一条连接的心跳节奏：否则第一帧会被旧时间戳判成「心跳链
        # 超时」，先用旧间隔发一次 op1 并建一条马上被 Hello 拆掉的 Timer 链。
        self._hb_interval = 0.0
        self._last_hb_at = 0.0
        log_actions.trace_chain("连接", "已连网关 %s%s，会话开始" % (host, path))
        try:
            self._loop(conn, token)
        finally:
            # 每次会话结束都收干净：旧心跳链、旧 socket，否则重连会越堆越僵尸。
            self._cancel_heartbeat()
            try:
                conn.close()
            except Exception:
                pass
            # 记下断线时刻：重连时据此判断还在不在 12 秒补发窗口内。
            self._session_ended_at = time.time()
            log_actions.life("网关接收", "会话结束",
                 存活秒=round(self._session_ended_at - self._session_started_at, 1))
            log_actions.trace_chain("连接", "会话结束，准备重连")

    def _fetch_self(self, token):
        """拉一次机器人自己的资料（GET /users/@me），username 就是群里显示的昵称。

        只在启动后试（成功后不再试；失败最多 3 次，符合静默重试上限）；
        接口不可用（老应用 / 权限不足）也不报错，继续用 `<@!openid>` 占位符与
        WM_QQ_BOT_NAME 判定，不影响正常收发。
        """
        # 两个身份都拿到了才跳过；只拿到昵称（如来自 WM_QQ_BOT_NAME）时仍要
        # 去 /users/@me 取 openid（精确比对 @机器人 / @ 回去都靠它）。
        # 已失败满 3 次（或测试里显式置 3）也跳过，避免反复打接口。
        if (self.bot_openid and self.bot_name) or self._self_tries >= 3:
            return
        self._self_tries += 1
        ok, info = rest_actions._api_get(token, self.appid, self.api_base, "/users/@me")
        if ok and isinstance(info, dict):
            if info.get("username") and not self.bot_name:
                self.bot_name = str(info["username"]).strip()
                bot_config.echo("[official] 自身信息：昵称=%r" % self.bot_name)
                log_actions.flog(f"自身信息 昵称={self.bot_name!r}")
            if info.get("id") and not self.bot_openid:
                self.bot_openid = str(info["id"]).strip()
                log_actions.flog(f"自身信息 openid={self.bot_openid!r}")
        elif not ok:
            log_actions.flog(f"取自身资料失败（改用占位符/配置判定）: {info}")

    def _get_gateway(self, token):
        url = self.api_base + "/gateway"
        req = urllib.request.Request(url, headers={"Authorization": f"QQBot {token}"})
        with bot_config.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))["url"]

    # ---- 网关收发主循环 ----
    def _loop(self, conn, token):
        # 用户查询改走「每会话一条串行队列」，网关读取循环立刻回来读下一帧：
        # 这样某一问要跑网络/重试时，不会把后面的消息全堵在 socket 里
        # （那种堵法看起来就像「回复排了长队、回的是上一句」）。
        # 监控推送本来就在自己的 ws-push 线程里串行发，两边互不占线。
        self._async_replies = True
        while not self._stop.is_set():
            try:
                typ, payload = conn.recv_message()
            except (socket.timeout, TimeoutError):
                # 空闲读超时 = 该发心跳了，不是断线。由读循环主线程亲自补发，
                # 不依赖可能被冻结/未调度的 Timer 子线程，然后继续读下一帧。
                self._idle_heartbeat(conn)
                continue
            except Exception as e:
                raise RuntimeError(f"网关读取失败: {e}")
            now = time.time()
            self._last_frame_at = now      # 任意帧都算「网关还活着」的证据
            # 重连后校验心跳是否真发出：Timer 链在冻结恢复后可能没续上，
            # 收到任意帧就由主线程补一次，别让新会话又是「零心跳」。
            if self._hb_interval > 0 and gateway_actions.heartbeat_overdue(
                    self._last_hb_at, now, self._hb_interval):
                self._kick_heartbeat(conn, now)
            if typ == "close":
                log_actions.flog("收到 close 帧，关闭连接")
                log_actions.trace_chain("连接", "收到 close 帧，会话结束")
                try:
                    conn.send_close()
                except Exception:
                    pass
                return
            if typ != "text":
                continue
            try:
                pkt = json.loads(payload.decode("utf-8"))
            except Exception:
                log_actions.flog("收到无法解析的帧（非 JSON），已跳过")
                continue
            op = pkt.get("op")
            log_actions.flog(f"收到帧 op={op} t={pkt.get('t')}")
            if op == 10:    # Hello：启动心跳 + 发送 Identify
                interval = pkt.get("d", {}).get("heartbeat_interval", 45000) / 1000.0
                log_actions.flog(f"Hello：心跳间隔 {interval}s，开始心跳并登录（Resume/Identify）")
                self._start_heartbeat(conn, interval)
                self._apply_idle_timeout(conn, interval)
                # 任意帧（含服务端的 WebSocket ping / pong）到达都校验一次心跳：
                # 服务端用 ping 保活时读超时永不触发，不挂这个钩子就一条 op1 都发不出。
                conn.heartbeat_hook = lambda: self._idle_heartbeat(conn)
                self._login(conn, token)
            elif op == 11:  # Heartbeat ACK
                self._last_ack_at = now
                log_actions.flog("心跳 ACK（op11）已确认")
                # 会话到期软重连：服务端「只回 ACK、不推事件」时读超时永远不触发，
                # 只有主动重建会话才能恢复收消息（否则就是一下午全静默）。
                # 特意放在 ACK 帧上判断，不拦在消息事件前面，避免正好到点时丢一条。
                if gateway_actions.session_expired(self._session_started_at, now, self._session_max):
                    log_actions.flog(f"网关会话已存活 {now - self._session_started_at:.0f}s，主动软重连")
                    log_actions.trace_chain("连接", "会话到期（上限 %ds），主动断开重建会话"
                                % int(self._session_max))
                    return
            elif op == 1:   # 服务器心跳探测：必须立即回一个心跳，否则服务器可能停止推事件
                try:
                    conn.send_text(json.dumps({"op": 1, "d": self._seq}))
                    log_actions.flog("收到服务器心跳探测(op1)，已立即回心跳")
                except Exception as e:
                    log_actions.flog(f"回心跳失败: {e}")
            elif op == 7:   # Reconnect：断开由外层重连
                print("[official] 收到 op7 重连指令", file=sys.stderr)
                log_actions.flog("收到 op7 重连指令，断开等待外层重连")
                return
            elif op == 9:   # Invalid Session：Resume 失效，清会话状态回退 Identify
                self._session_id = ""
                self._seq = None
                self._resuming = False
                print("[official] op9 invalid session", file=sys.stderr)
                log_actions.flog("收到 op9 invalid session，已清会话状态，下次重连回退 Identify")
                return
            elif op == 0:   # Dispatch 事件
                self._seq = pkt.get("s")
                self._last_event_at = now
                if pkt.get("t") in ("READY", "RESUMED"):
                    log_actions.trace_chain("连接", "网关 %s：会话已就绪，开始接收群消息"
                                % pkt.get("t"))
                    d0 = pkt.get("d")
                    if isinstance(d0, dict):
                        sid = str(d0.get("session_id") or "").strip()
                        if sid:
                            self._session_id = sid
                            log_actions.flog("记录会话 session_id（供断线 Resume 补发）")
                        u0 = d0.get("user")
                        if isinstance(u0, dict) and u0.get("id") and not self.bot_openid:
                            self.bot_openid = str(u0["id"]).strip()
                    if pkt.get("t") == "RESUMED":
                        self._resuming = False
                        log_actions.flog("断线遗漏事件补发完成（RESUMED）")
                    # 网关恢复 = 进程刚从 Doze 解冻：叫醒推送线程立即判断数据并推送，
                    # 否则它睡在最长 1800 秒的到期等待里，解冻后也不推（内置节流防频繁重连刷屏）。
                    try:
                        import ws_monitor
                        ws_monitor.notify_gateway_resumed()
                    except Exception as e:
                        log_actions.flog(f"通知网关恢复唤醒推送失败: {e}")
                    self._on_event(conn, pkt, token)
                    continue
                # 补发阶段：超过 12 秒的旧消息用户早走了，只记日志、不回复。
                # 正常在线的消息不走这道闸，17 秒 SLA 不受影响。
                if self._resuming and self._replay_expired(pkt):
                    continue
                if self._resuming:
                    log_actions.flog("补发事件 t=%s seq=%s（进入回复分发）"
                         % (pkt.get("t"), self._seq))
                self._on_event(conn, pkt, token)

    def _start_heartbeat(self, conn, interval):
        """一条心跳链只服务本次连接：重连后旧链按代次自行退出，不再往死 socket 发帧。"""
        self._cancel_heartbeat()
        generation = self._hb_generation
        now0 = time.time()
        self._last_ack_at = now0
        self._hb_interval = float(interval)
        self._last_hb_at = now0   # 新链基线：给 Timer 一个完整周期去发第一次 op1

        def hb():
            if self._stop.is_set() or generation != self._hb_generation:
                return
            renew = True
            try:
                now = time.time()
                # ① 看门狗：连续 N 个心跳周期没收到任何帧 / ACK，主动断开让外层重连。
                # socket 的 90s 读超时只在「一个字节都没有」时触发，且没有明确证据；
                # 这里额外留下一条可查的假死记录。
                if gateway_actions.gateway_is_stale(self._last_frame_at, self._last_ack_at, now,
                                    interval, gateway_config.GATEWAY_STALE_FACTOR):
                    log_actions.flog(f"⚠️ 网关看门狗：{now - max(self._last_frame_at, self._last_ack_at):.0f}s "
                         f"没收到任何帧/ACK，主动断开重连")
                    log_actions.trace_chain("连接", "看门狗触发：连续无帧/ACK，主动断开重连")
                    try:
                        conn.close()
                    except Exception:
                        pass
                    renew = False
                    return
                # ② 会话到期也由心跳线程兜底：读循环万一卡在 recv 里执行不到检查，
                #    这条独立线程仍能强制断连，让外层重建会话恢复收消息。
                if gateway_actions.session_expired(self._session_started_at, now, self._session_max):
                    log_actions.flog(f"心跳线程：网关会话已存活 {now - self._session_started_at:.0f}s，"
                         f"主动软重连")
                    log_actions.trace_chain("连接", "心跳线程检测到会话到期，主动断开重建会话")
                    try:
                        conn.close()
                    except Exception:
                        pass
                    renew = False
                    return
                try:
                    conn.send_text(json.dumps({"op": 1, "d": self._seq}))
                    self._last_hb_at = now
                    log_actions.flog(f"发送心跳(op1) seq={self._seq}")
                except Exception as e:
                    log_actions.flog(f"发送心跳失败: {e}")
                # ③ 存活存证：群里安静时日志也不空，能区分「进程被冻结」和
                #    「网关还回 ACK 但就是不推消息事件」。
                if now - self._last_proof_at >= gateway_config.GATEWAY_PROOF_SECONDS:
                    self._last_proof_at = now
                    log_actions.trace_chain("连接", "网关存活存证：心跳正常，最后帧=%.0fs前，"
                                "最后消息事件=%.0fs前" % (
                                    now - self._last_frame_at,
                                    (now - self._last_event_at) if self._last_event_at else -1))
            finally:
                # Timer 是一次性的：hb() 里只要抛一次异常（含日志 / 存证），整条链
                # 就再也不续期。用 finally 保证正常路径一定排下一个 Timer，冻结恢复
                # 后心跳链能自己接上。
                if renew and not self._stop.is_set() \
                        and generation == self._hb_generation:
                    self._hb_timer = threading.Timer(interval, hb)
                    self._hb_timer.daemon = True
                    self._hb_timer.start()

        self._hb_timer = threading.Timer(interval, hb)
        self._hb_timer.daemon = True
        self._hb_timer.start()

    def _kick_heartbeat(self, conn, now):
        """读循环兜底：校验到心跳链超时未发 op1，直接由主线程补发并重建链。

        冻结恢复后 Timer 子线程可能已静默死掉，只有被 socket 事件唤醒的读循环
        还活着；不补发就会一直「READY → 60s socket closed → 重连」循环。
        """
        try:
            conn.send_text(json.dumps({"op": 1, "d": self._seq}))
            self._last_hb_at = now
            log_actions.flog(f"读循环兜底：心跳链超时未发，主线程补发 op1 seq={self._seq}")
            log_actions.trace_chain("连接", "心跳链校验：Timer 超时未发 op1，读循环主线程补发并重建心跳链")
        except Exception as e:
            log_actions.flog(f"读循环兜底补发心跳失败: {e}")
        self._start_heartbeat(conn, self._hb_interval)

    def _apply_idle_timeout(self, conn, interval):
        """动作：把网关 socket 的读超时压到心跳间隔的 GATEWAY_IDLE_FACTOR 倍，让「空闲超时」成为心跳触发点。

        参数：
          conn：当前网关连接（WSConn，内部持有已 TLS 包装的 socket）
          interval：Hello 下发的心跳间隔（秒）
        返回：无。
        副作用：改 socket 读超时；失败只记链路日志、沿用原超时，不影响收发。
        """
        try:
            conn.sock.settimeout(max(5.0, float(interval) * gateway_config.GATEWAY_IDLE_FACTOR))
            log_actions.flog(f"网关读超时设为 {max(5.0, float(interval) * gateway_config.GATEWAY_IDLE_FACTOR):.1f}s"
                 f"（空闲即由读循环发心跳）")
        except Exception as e:
            log_actions.flog(f"设置网关读超时失败（沿用原超时）: {e}")

    def _idle_heartbeat(self, conn):
        """动作：读循环空闲超时后补发一次 op1 心跳（不依赖 Timer 子线程）。

        参数：
          conn：当前网关连接
        返回：是否真的发出了心跳（离上次心跳未到 0.75 个周期则只忽略）。
        副作用：向网关发 op1、更新最近心跳时间、写流程日志。前置：Hello 已下发间隔。
        """
        now = time.time()
        interval = float(self._hb_interval or 0.0)
        if interval <= 0:
            return False
        if (now - float(self._last_hb_at or 0.0)) < interval * gateway_config.GATEWAY_HB_MIN_GAP:
            return False    # Timer 链还正常，别重复发
        try:
            conn.send_text(json.dumps({"op": 1, "d": self._seq}))
            self._last_hb_at = now
            log_actions.flog(f"空闲心跳(op1) seq={self._seq}：由读循环主线程发送")
            return True
        except Exception as e:
            log_actions.flog(f"空闲心跳发送失败: {e}")
            return False

    def _login(self, conn, token):
        """组合：调度 can_resume → build_resume_payload / _identify 完成本次登录。

        参数：
          conn：当前网关连接
          token：当前 access_token
        返回：无。
        副作用：向网关发 op6 或 op2；清 / 置会话与补发状态；写流程日志与链路日志。
        前置：已收到 op10 Hello 并设好心跳。
        """
        now_wall = time.time()
        if gateway_actions.can_resume(self._session_id, self._seq, self._session_ended_at,
                      now_wall, gateway_config.REPLY_RESUME_MAX_SECONDS):
            self._resuming = True
            payload = gateway_actions.build_resume_payload(token, self._session_id, self._seq)
            conn.send_text(json.dumps(payload, ensure_ascii=False))
            gap = max(0.0, now_wall - self._session_ended_at)
            log_actions.flog("已发送 Resume(op6) seq=%s 断线 %.1fs，等待补发遗漏事件"
                 % (self._seq, gap))
            log_actions.trace_chain("连接", "断线 %.1fs，改用 Resume 补发遗漏事件" % gap)
            return
        if self._session_id or self._session_ended_at:
            gap = max(0.0, now_wall - self._session_ended_at)
            log_actions.flog("断线 %.1fs 超出 %.0fs 补发窗口，回退全新 Identify"
                 % (gap, gateway_config.REPLY_RESUME_MAX_SECONDS))
        self._resuming = False
        self._session_id = ""
        self._seq = None
        self._identify(conn, token)

    def _replay_expired(self, pkt):
        """动作：补发阶段的事件是否已超时不该回复。

        参数：pkt：网关 dispatch 包（dict）
        返回：bool，True 表示超时、调用方应跳过回复。
        副作用：超时时写一条流程日志与链路日志，不改事件包。
        前置：只在 self._resuming 为真时调用；正常在线消息不受 12 秒闸门影响。
        """
        d = pkt.get("d")
        if not isinstance(d, dict):
            return False
        age = gateway_actions.event_age_seconds(d.get("timestamp"), time.time())
        if not gateway_actions.replay_is_stale(age, gateway_config.REPLY_RESUME_MAX_SECONDS):
            return False
        log_actions.flog("补发事件已超时 %.1fs（上限 %.0fs），不回复 t=%s"
             % (age, gateway_config.REPLY_RESUME_MAX_SECONDS, pkt.get("t")))
        log_actions.trace_chain("收到", "补发事件超时 %.1fs 丢弃 t=%s"
                    % (age, pkt.get("t")))
        return True

    def _identify(self, conn, token):
        payload = {
            "op": 2,
            "d": {
                "token": f"QQBot {token}",
                "intents": self.intents,
                "shard": [0, 1],
                "properties": {
                    "$os": "linux", "$browser": "wm-bot", "$device": "wm-bot",
                },
            },
        }
        conn.send_text(json.dumps(payload, ensure_ascii=False))
        print("[official] 已发送 Identify，等待事件...", file=sys.stderr)
        log_actions.flog("已发送 Identify，等待事件...")

    # ---- 事件分发 ----
    def _on_event(self, conn, pkt, token):
        t = pkt.get("t")
        d = pkt.get("d", {})
        if not isinstance(d, dict):
            # READY / RESUMED 等事件的 d 可能是空串，别让 sorted(d.keys()) 把连接搞崩
            log_actions.flog(f"非字典事件 t={t} d={str(d)[:80]!r}（已忽略）")
            return
        # 第一时间记录「服务端收到」信息：本地 monistic 收到时刻 + 服务端事件
        # 时间戳(d.timestamp) + 是否断线补发。响应时间据此算，保证「服务端收到
        # → 我们发出」的真实耗时；补发回来的旧事件也带原始时间戳，不会算成假短值。
        _recv_mono = time.monotonic()
        _recv_wall = time.time()          # 墙钟会随真实时间推进，冻结挂起也照走
        _recv_ts = d.get("timestamp")
        _recv_replay = bool(self._resuming)
        # 被动回复用消息 ID（事件 d.id）。注意：event_id 仅支持特定事件类型，
        # 普通群@/全量群消息/单聊消息事件必须用 msg_id。
        msg_id = d.get("id")
        log_actions.flog(f"事件分发 t={t} msg_id={msg_id} d_keys={sorted(d.keys())}")
        if t in ("GROUP_AT_MESSAGE_CREATE", "GROUP_MESSAGE_CREATE",
                 "C2C_MESSAGE_CREATE"):
            # 关键分界点：没有这行 = 消息根本没到网关事件流（断线窗口内发出，
            # QQ 不缓存 → 永久丢）；有这行但没有后面的「回复/已发送」= 回复链路卡住。
            log_actions.life("网关接收", "收到事件", t=t, msg_id=msg_id,
                 补发=_recv_replay)

        # ---- 1<<25 自带的关系 / 主动消息开关事件（无需额外 intents） ----
        if t in ("GROUP_MSG_RECEIVE", "C2C_MSG_RECEIVE"):
            # 官方文档事件体：GROUP 用 group_openid（另有 op_member_openid 操作人）；
            # C2C 用 openid（不是 user_openid！取错会拿不到会话、补推不触发）。
            ch = "group" if t.startswith("GROUP") else "private"
            tid = (d.get("group_openid") if ch == "group" else
                   (d.get("openid") or d.get("user_openid")
                    or (d.get("author") or {}).get("user_openid")))
            log_actions.flog(f"✅ 主动消息通知已开启 t={t} {ch}={tid} "
                 f"op={d.get('op_member_openid')} event_id={pkt.get('id')}")
            print(f"[official] {t}：{ch} {tid} 已开启主动发言，立刻补推一轮",
                  file=sys.stderr)
            if tid:
                try:
                    import ws_monitor
                    ws_monitor.notify_active_ready(ch, tid)
                except Exception as e:
                    log_actions.flog(f"通知开关触发补推失败: {e}")
            return
        if t in ("GROUP_MSG_REJECT", "C2C_MSG_REJECT"):
            ch = "group" if t.startswith("GROUP") else "private"
            tid = (d.get("group_openid") if ch == "group" else
                   (d.get("openid") or d.get("user_openid")))
            log_actions.flog(f"⚠️ 主动消息通知被关闭 t={t} {ch}={tid}（本会话改走随消息附带）")
            print(f"[official] {t}：{ch} {tid} 关闭了主动发言", file=sys.stderr)
            return
        if t in ("GROUP_ADD_ROBOT", "GROUP_DEL_ROBOT", "FRIEND_ADD", "FRIEND_DEL"):
            log_actions.flog(f"关系变更 t={t} group_openid={d.get('group_openid')} "
                 f"user_openid={d.get('user_openid')} d_keys={sorted(d.keys())}")
            print(f"[official] 收到 {t}（机器人进退群 / 好友变更）", file=sys.stderr)
            return

        if t == "GROUP_AT_MESSAGE_CREATE":
            raw = d.get("content", "")
            text = reply_actions.strip_mention(raw)
            group_openid = d.get("group_openid")
            uo, mo, name = reply_actions._sender_ids(d.get("author"))
            log_actions.flog(f"群@消息 group_openid={group_openid} 原始内容={raw!r} 剥离后={text!r}")
            bot_config.echo("[recv] 群@ %s 用户=%s 昵称=%s 原文=%r 剥离=%r"
                            % (group_openid, mo or uo, name or "-", raw, text))
            ctx = {"channel": "group", "group_id": group_openid,
                   # 群 @ 事件：明确对着机器人说的，允许不带 dxx  前缀；
                   # member_openid 记下来，回复时用它 @ 回去、之后的监控推送也 @ 他
                   "at_me": True,
                   "user_id": mo or uo,
                   "member_openid": mo,
                   # 链路日志「收到」层要用的原始内容 / 对方昵称 / 事件类型
                   "raw": raw, "nickname": name, "event": t,
                   "image_url": _first_image_url(d)}
            ctx["recv_monotonic"] = _recv_mono
            ctx["recv_wall"] = _recv_wall
            ctx["event_ts"] = _recv_ts
            ctx["replay"] = _recv_replay
            self._dispatch_reply(token, "group", group_openid, text, ctx, msg_id)
        elif t == "GROUP_MESSAGE_CREATE":
            # 群消息「全量模式」：机器人在 q.qq.com 开了「接收所有消息」后，
            # 群里每条消息（不限于 @机器人）都会推此事件。content 是纯文本，
            # @某人会替换成 "<@openid>" 占位（strip_mention 统一剥掉）。
            raw = d.get("content", "")
            text = reply_actions.strip_mention(raw)
            group_openid = d.get("group_openid")
            uo, mo, name = reply_actions._sender_ids(d.get("author"))
            log_actions.flog(f"群消息(全量) group_openid={group_openid} 原始内容={raw!r} 剥离后={text!r}")
            bot_config.echo("[recv] 群 %s 用户=%s 昵称=%s 原文=%r 剥离=%r"
                            % (group_openid, mo or uo, name or "-", raw, text))
            # full_message：这条消息不是专门 @ 机器人的，回复也不要「对着某人引用」，
            # 而是单纯往群里发一条普通消息（不 @ 任何人、不带 msg_id 引用）。
            ctx = {"channel": "group", "group_id": group_openid,
                   "full_message": True,
                   "user_id": mo or uo,
                   "member_openid": mo,
                   "raw": raw, "nickname": name, "event": t,
                   "image_url": _first_image_url(d)}
            ctx["recv_monotonic"] = _recv_mono
            ctx["recv_wall"] = _recv_wall
            ctx["event_ts"] = _recv_ts
            ctx["replay"] = _recv_replay
            # 全量模式下「@机器人 x」也走这个事件：QQ 各版本占位形态不一（<@!id> /
            # <@//id/> / <@//id>（缺结尾斜杠）/ <@id>（无斜杠无叹号），openid 还可能
            # 含连字符。识别成 @机器人 才能走「免前缀 + @ 回对方」，否则会被当闲聊静默
            # —— 用户看到的就是「@ 了没反应」。精确命中（自身 openid / 明文昵称）才清
            # full_message；宽匹配兜底不清除，避免把 @普通成员 误当 @机器人 去 @ 回。
            hit, hit_openid = reply_actions._mention_hits_bot(d.get("mentions"), self.bot_openid, self.bot_name, self.bot_group_openid)
            if reply_actions._is_at_bot(raw, self.bot_openid, self.bot_name, self.bot_group_openid) or hit:
                ctx["at_me"] = True
                # 记下群作用域 openid（与 /users/@me 的全局 openid 不同），供精确比对 / @ 回使用
                if hit_openid and not self.bot_openid:
                    self.bot_openid = hit_openid
                    log_actions.flog(f"记下群作用域 bot_openid={hit_openid!r}（来自 mentions）")
                bot_id = self.bot_openid or ""
                precise = bool(bot_id
                               and re.search(r"<@[^>]*%s[^>]*>" % re.escape(bot_id), raw or ""))
                if precise or reply_actions._text_mentions_bot(raw, self.bot_name) or hit:
                    ctx.pop("full_message", None)
            else:
                # 兜底：全量模式下，消息里带任意 @ 标记（官方 <@...> 占位符 或 开头明文
                # @昵称），剥掉 @ 后正好是「监控 / 停止监控」这类机器人控制指令，多半就是
                # 「@机器人 监控」之类——宁可误收一条，也不能让用户「@ 了没反应」。
                # 只限监控/停止类控制指令，且【必须有 @ 标记】才点亮，确保群里没人 @
                # 直接发「监控 警报」仍静默、不会被误触发；不清除 full_message（不 @ 回普通人）。
                # 注意：<@...> 占位符各种形态（<@id>/<@!id>/<@//id/>）都算「有 @ 标记」，
                # 之前只认字面 @昵称 导致纯占位符形态漏判，@机器人 监控 直接静默。
                has_at = bool(re.search(r"<@[^>]*>", raw or "")) \
                    or (raw or "").lstrip().startswith(("@", "＠"))
                if has_at:
                    body_after_at = re.sub(
                        r"^\s*(<@[^>]*>\s*|@[^\s＠]{1,32}\s*)", "",
                        (raw or "")).strip()
                    if (body_after_at.startswith(("监控", "monitor", "停止监控",
                                                 "取消监控", "停止", "取消"))
                            or body_after_at in ("监控", "监控全部", "监控所有",
                                                 "停止监控", "取消监控",
                                                 "停止全部监控", "取消全部监控",
                                                 "主推状态")):
                        ctx["at_me"] = True
                        log_actions.flog(f"兜底点亮 at_me（控制类指令 + 含@）: raw={raw!r} "
                             f"text={text!r} body={body_after_at!r}")
            self._dispatch_reply(token, "group", group_openid, text, ctx, msg_id)
        elif t == "C2C_MESSAGE_CREATE":
            raw = d.get("content", "")
            text = reply_actions.strip_mention(raw)
            openid, _mo, name = reply_actions._sender_ids(d.get("author"))
            log_actions.flog(f"单聊消息 user_openid={openid} 原始内容={raw!r} 剥离后={text!r}")
            bot_config.echo("[recv] 单聊 %s 昵称=%s 原文=%r 剥离=%r"
                            % (openid, name or "-", raw, text))
            ctx = {"channel": "private", "group_id": openid,
                   "raw": raw, "nickname": name, "event": t,
                   "image_url": _first_image_url(d)}
            ctx["recv_monotonic"] = _recv_mono
            ctx["recv_wall"] = _recv_wall
            ctx["event_ts"] = _recv_ts
            ctx["replay"] = _recv_replay
            self._dispatch_reply(token, "user", openid, text, ctx, msg_id)
        else:
            log_actions.flog(f"未处理的事件类型 t={t}（已忽略）")

    def _dispatch_reply(self, token, kind, target_id, text, ctx, msg_id):
        """回复入口：网关循环只负责「登记」，真正的查询/发图交给工作线程。

        每会话单独一条队列 + 一个线程：同一会话仍按顺序一问一答（不会串台、
        不会乱序），不同会话之间并行，谁都别被别人的慢查询或监控推送拖住。
        """
        if not target_id:
            return
        c = ctx or {}
        ctx = c
        # 群权限推断：这条消息走的是全量事件（GROUP_MESSAGE_CREATE）还是 @ 事件，
        # 直接反映该群有没有开「获取群聊信息范围」。检测指令 / 低频提醒都读它。
        if kind == "group" and c.get("event"):
            group_permission_actions.record_event(
                "group", target_id, c.get("event"), bool(c.get("at_me")))
            group_permission_actions.save_permissions()
        # 收到时刻只记 monotonic：响应时间统一按秒算，不受系统时间调整影响，
        # 服务端流程日志与用户端消息显示同一个单位，便于逐条对照。
        c.setdefault("recv_monotonic", time.monotonic())
        # 墙钟兜底：深睡冻结时 monotonic 不推进，只有 time.time() 能把挂起时长算进来
        c.setdefault("recv_wall", time.time())
        # 自检只是「一条真实样本」：打标只用于日志区分，不产生新消息，
        # 所以不会递归触发自己、也不会刷屏。
        tag = ""
        try:
            q = qq_common.strip_query_prefix(text) or text
            if qq_common.is_diagnostic(q):
                tag = "[自检] "
        except Exception:
            tag = ""
        nick = str(c.get("nickname") or "").strip() or "-"
        log_actions.trace_chain("收到", "%s事件=%s 目标=%s %s msg_id=%s 昵称=%s 剥离后=%r"
                    % (tag, c.get("event") or "-", kind, target_id,
                       msg_id or "-", nick, text),
                    raw=str(c.get("raw", text)))
        # 自己的昵称交给 handler：明文「@昵称」靠它判定（取不到就退回配置/占位符）
        if self.bot_name:
            ctx.setdefault("bot_name", self.bot_name)
        if not self._async_replies:
            self._do_reply(token, kind, target_id, text, ctx, msg_id)
            return
        key = "%s:%s" % (kind, target_id)
        log_actions.flog(f"用户查询入队 key={key} msg_id={msg_id} 文本={text!r}")
        log_actions.life("回复", "入队", key=key, msg_id=msg_id)

        def job():
            # 注意：job 内绝不给外层 ctx 赋值（赋值会让 ctx 变成本函数局部变量，
            # 没走赋值分支时就会 UnboundLocalError——2026-11-26 全量消息回复全炸的根因）。
            # 复制改用 _job_ctx：开头无条件赋值，后面只改 _job_ctx。
            _job_ctx = ctx
            log_actions.flog(f"用户查询开始处理 key={key} msg_id={msg_id} 文本={text!r}")
            log_actions.life("回复", "开始处理", key=key, msg_id=msg_id,
                 tid=threading.current_thread().name)
            # 队列里还有等待任务时给 ctx 打 backlog 标记：聊天兜底看到就跳过，
            # 不让闲聊回复堆积成长龙（指令回复不受影响，照常逐条处理）。
            try:
                with self._reply_qlock:
                    _q = self._reply_queues.get(key)
                    _backlog = _q.qsize() if _q is not None else 0
                if _backlog:
                    _job_ctx = dict(ctx or {})
                    _job_ctx["queue_backlog"] = _backlog
                    log_actions.flog(f"队列积压 {_backlog} 条，聊天兜底将跳过 key={key}")
            except Exception:
                pass
            try:
                tok = self.token_mgr.get_token()     # 排队久了 token 可能过期，重新取
            except Exception:
                tok = token
            mon = None
            try:
                # 查询期间给推送线程打「让行」标记：推送排队，查询不排队
                import ws_monitor as _mon
                mon = _mon
                mon.query_begin()
            except Exception:
                mon = None
            try:
                self._do_reply(tok, kind, target_id, text, _job_ctx, msg_id)
            finally:
                if mon is not None:
                    try:
                        mon.query_end()
                    except Exception:
                        pass

        self._submit_reply(key, job)

    def _submit_reply(self, key, job):
        with self._reply_qlock:
            q = self._reply_queues.get(key)
            th = self._reply_threads.get(key)
            # 兜底：工作线程如果异常退出（不是正常空闲注销），队列还在但没有消费者，
            # 之后的任务会永远躺在队列里、用户一条回复都收不到。这里发现线程已死
            # 就补一个新消费者接着消费同一个队列（队列里排着的任务不会丢）。
            if q is None or (th is not None and not th.is_alive()):
                if q is None:
                    q = queue.Queue()
                    self._reply_queues[key] = q
                else:
                    log_actions.flog(f"⚠️ 会话 {key} 的回复线程已退出，重建消费者（队列中 {q.qsize()} 条待处理）")
                th = threading.Thread(target=self._reply_worker, args=(key, q),
                                      daemon=True, name="reply-%s" % key)
                self._reply_threads[key] = th
                th.start()
                log_actions.life("回复", "线程启动", key=key, tid=th.name,
                     待处理=q.qsize())
        q.put(job)

    def _reply_worker(self, key, q):
        """单会话串行执行；空闲 5 分钟自动退出并注销，避免线程越积越多。

        等待用 1 秒一轮的 get，好处是 bot.stop() 时能立刻退出（不然要等满超时）。
        """
        log_actions.life("回复", "线程进入", key=key, tid=threading.current_thread().name)
        idle = 0.0
        while not self._stop.is_set():
            try:
                job = q.get(timeout=1.0)
            except queue.Empty:
                idle += 1.0
                if idle >= 300:
                    with self._reply_qlock:
                        if q.empty() and self._reply_queues.get(key) is q:
                            self._reply_queues.pop(key, None)
                            self._reply_threads.pop(key, None)
                            log_actions.life("回复", "线程退出", key=key, 原因="空闲300秒")
                            return
                    idle = 0.0
                continue
            idle = 0.0
            try:
                job()
            except Exception as e:
                log_actions.flog(f"用户查询处理异常 key={key}: {e}")
        with self._reply_qlock:
            if self._reply_queues.get(key) is q:
                self._reply_queues.pop(key, None)
            if self._reply_threads.get(key) is threading.current_thread():
                self._reply_threads.pop(key, None)
        log_actions.life("回复", "线程退出", key=key, 原因="停止信号")

    def _do_reply(self, token, kind, target_id, text, ctx, msg_id):
        if not target_id:
            return
        c = ctx or {}
        recv_monotonic = float(c.get("recv_monotonic") or time.monotonic())
        # 聊天模型的回复不附加状态/耗时注记，完全模仿真人聊天。
        # 初始 False；handler 返回后若识别出 ChatReply 再置 True（见下方赋值）。
        chat_reply = False
        # 11-20 用户最终方案：主动断线播报已撤销，连接状态改挂在指令回复上。
        # 这里生成状态说明（当前在线多久 / 上次断线空窗），无会话数据时为空串。
        status_note = reply_actions.build_connection_status_note(
            time.time(), getattr(self, "_session_started_at", 0.0),
            getattr(self, "_last_gap_seconds", 0.0), getattr(self, "_session_max", 600.0))

        def with_status(note):
            """动作：把连接状态说明拼到耗时注记前，随所有发送通道一起发出。

            参数：note —— 本次耗时说明（compute_reply_latency 生成，可能为空串）。
            返回：状态说明 + 耗时说明；无状态时原样返回 note。
            副作用：无（纯拼接）。
            """
            return (status_note + note) if status_note else note

        # 响应时间基准：服务端事件时间戳优先（服务端收到 → 我们发出，断线补发也
        # 按原始时间戳算对），本地 monistic 收到时刻兜底。与流程日志同源，便于对照。
        elapsed, latency_note, _lat_src = reply_actions.compute_reply_latency(
            c, time.monotonic(), time.time())
        latency_note = with_status(latency_note)
        client_elapsed = elapsed
        # 只有网关事件登记过收到时刻（本地/服务端时间戳/墙钟）才回显耗时；测试 / 内部
        # 直接调用没这字段，不凭空造秒数，也不改变它们既有的回复内容。
        has_clock = ("recv_monotonic" in c or c.get("event_ts") is not None
                     or c.get("recv_wall") is not None)
        if not has_clock:
            latency_note = with_status("")
            client_elapsed = None
        # 扣掉文本发送预留，剩下的才是卡片图上传能用的预算（按入口已耗时算，
        # 冻结久了就跳过传图直发文本，符合「先让用户拿到内容」）。
        upload_budget = gateway_config.REPLY_SLA_SECONDS - elapsed - gateway_config.REPLY_TEXT_RESERVE_SECONDS
        log_actions.flog("开始回复 已耗时 %.2fs 上传预算 %.2fs" % (elapsed, upload_budget))

        lat_src = _lat_src

        # 服务端运行日志：写一条真实开始时刻 + 逐阶段耗时，事后能还原「时间
        # 花在哪」，而不是只留一个「收到→发出」的端到端总秒数（用户端注记仍
        # 按那个总秒数算，两条口径互不干扰）。
        reply_start_wall = time.time()
        reply_start_mono = time.monotonic()
        last_stage_mono = reply_start_mono
        start_clock = time_format.format_wall_clock(reply_start_wall)
        recv_clock = time_format.format_wall_clock(float(c.get("recv_wall") or reply_start_wall))
        log_actions.life("回复", "回复开始", msg_id=msg_id,
             收到时刻=recv_clock, 开始时刻=start_clock,
             服务端时间戳=str(c.get("event_ts") or "-").replace(" ", "_"),
             排队秒=round(elapsed, 2), SLA秒=gateway_config.REPLY_SLA_SECONDS,
             文本预留秒=gateway_config.REPLY_TEXT_RESERVE_SECONDS,
             上传预算秒=round(upload_budget, 2))

        def stage(name, **kv):
            """动作：写一条回复阶段日志，记录真实时刻、距开始秒、本阶段耗时秒。

            参数：name 阶段常量名；kv 该阶段的附加证据字段。返回：无。
            副作用：追加一行流程日志，并推进本条回复的上次阶段时刻。
            """
            nonlocal last_stage_mono
            now_mono = time.monotonic()
            log_actions.life("回复", "阶段", 阶段=name, 时刻=time_format.format_wall_clock(),
                 距开始秒=round(now_mono - reply_start_mono, 2),
                 阶段耗时秒=round(now_mono - last_stage_mono, 2), **kv)
            last_stage_mono = now_mono

        def refresh_latency():
            """动作：在【真正发出前一刻】重算响应时间注记。

            入口那次只用于上传预算；handler 查询、卡片渲染、素材上传、以及手机
            被 Doze 冻结挂起的时间都发生在入口之后。若注记沿用入口值，就会出现
            「08:14:54 收到 → 08:16:41 才发出（107 秒）却显示 0.0 秒」。这里用
            同一份 ctx 按当前时刻重算，保证用户端秒数 = 服务端收到 → 实际发出。
            副作用：刷新 elapsed / latency_note / client_elapsed / lat_src。
            """
            nonlocal elapsed, latency_note, client_elapsed, lat_src
            if not has_clock:
                return
            elapsed, latency_note, lat_src = reply_actions.compute_reply_latency(
                c, time.monotonic(), time.time())
            # 聊天回复（ChatReply）：耗时照算（日志/预算要用），但不拼任何注记。
            latency_note = ("" if chat_reply else with_status(latency_note))   # 重算后重新拼上连接状态说明
            client_elapsed = elapsed
        trace_tag = ""
        try:
            q = qq_common.strip_query_prefix(text) or text
            if qq_common.is_diagnostic(q):
                trace_tag = "[自检] "
        except Exception:
            trace_tag = ""
        log_actions.flog(f"进入回复分发 kind={kind} target_id={target_id} msg_id={msg_id} 文本={text!r}")
        # 紫卡分析走独立 flow，不进普通 handler（普通「紫卡」是查拍卖价的简写，语义不同）。
        # 触发来源由统一回复模式开关判定：direct=裸发明确指令词、at=@机器人、
        # prefix=dxx 前缀、私聊直接发；裸发只认明确指令词，防别人发图误触。
        image_url = (ctx or {}).get("image_url")
        reply_flags = bot_config.reply_mode_flags()
        prefixed = qq_common.strip_query_prefix(text)
        has_prefix = prefixed is not None
        riven_body = prefixed if has_prefix else text
        riven_source = riven_actions.riven_actions_trigger_source(
            riven_body, has_prefix, ctx, bool(image_url), reply_flags)
        if riven_source:
            log_actions.flog(f"紫卡分析触发 来源={riven_source} 文本={riven_body!r}")
            try:
                reply = riven_flow.riven_flow_analyze(ctx, riven_body, image_url=image_url)
            except Exception as e:
                reply = f"⚠️ 紫卡分析出错：{e}"
                log_actions.flog(f"紫卡分析抛异常: {e}")
            # 紫卡结果渲染成图片卡片（与普通查询一致）；渲染失败自动退回文字。
            # 只对成功分析出图：识别失败 / 没读出词条的提示串保持纯文字。
            if isinstance(reply, str) and reply.startswith("🌸 紫卡分析"):
                try:
                    reply = qq_common.maybe_image(reply)
                except Exception as e:
                    log_actions.flog(f"紫卡卡片渲染异常，退回文字: {e}")
            stage("紫卡分析完成")
        else:
            try:
                reply = self.handler(text, ctx)
            except Exception as e:
                reply = f"⚠️ 处理出错：{e}"
                log_actions.flog(f"handler 抛出异常: {e}")
            # 识别聊天模型的回复（ChatReply 是 str 子类）：发送时不带状态/耗时注记。
            # chat-client 不在导入路径时按普通回复处理，不影响指令链路。
            try:
                import chat_client as _chat_client
                chat_reply = isinstance(reply, _chat_client.ChatReply)
            except Exception:
                chat_reply = False
            stage("handler查询完成")
        if not reply:
            log_actions.flog("handler 返回空（闲聊未带 dxx  前缀 / 白名单外群静默），不回复")
            log_actions.life("回复", "静默", kind=kind, target_id=target_id, msg_id=msg_id)
            bot_config.echo("[silent] %s %s 文本=%r 没命中指令或群不在白名单，不回复"
                            % (kind, target_id, text))
            # 有「收到」没「组装」时，这条能证明事件确实到了，只是被判定静默。
            log_actions.trace_chain("静默", "事件已收到但 handler 返回空：%s %s 文本=%r "
                        "（白名单外 / 未命中指令 / 判定闲聊）"
                        % (kind, target_id, text))
            return
        # 全量群消息（没 @ 机器人）：优先【不带 msg_id】发一条普通群消息，
        # 不 @ 任何人、也不显示「引用某条消息」；@ 消息才走被动引用回复。
        # 两条通道互为兜底：主动没权限 / 被动窗口被拒时自动换另一条再试。
        # 想让全量消息也走被动，把 data/config.txt 的 WM_FULLMSG_ACTIVE 设为 0。
        active_first = (bool((ctx or {}).get("full_message"))
                        and (os.environ.get("WM_FULLMSG_ACTIVE") or "1").strip().lower()
                        not in ("0", "false", "no", "off", "none"))
        skip = object()          # 哨兵：区分「不重试」和「回退到不带 msg_id 的主动通道」
        if msg_id and active_first:
            mid_try, mid_fallback = None, msg_id     # 主动优先，失败回退被动
        elif msg_id:
            mid_try, mid_fallback = msg_id, None     # 被动优先，失败回退主动
        else:
            mid_try, mid_fallback = None, skip       # 没有 msg_id 就只发一次

        def _can_retry():
            return mid_fallback is not skip and mid_fallback != mid_try

        def _retry_note(info):
            way = "主动" if mid_try is None else "被动"
            back = "被动" if mid_fallback else "主动"
            log_actions.flog(f"{way}发送失败({info})，改走{back}通道重试")

        def _send_text(content):
            ok, info = rest_actions.send_message(token, self.appid, self.api_base,
                                    kind, target_id, content, mid_try)
            if not ok and _can_retry():
                _retry_note(info)
                ok, info = rest_actions.send_message(token, self.appid, self.api_base,
                                        kind, target_id, content, mid_fallback)
            return ok, info

        def _send_images(png_list, content=None):
            res = self._reply_images(token, kind, target_id, png_list, mid_try,
                                     content=content)
            if not bool(res) and _can_retry():
                log_actions.flog("发图失败，换另一条消息通道重试")
                res = self._reply_images(token, kind, target_id, png_list,
                                         mid_fallback, content=content)
            return res

        # 卡片 PNG + 可复制的 /w 指令字符串
        pngs = list(getattr(reply, "pngs", None) or [])
        # 排队（Doze 冻结 / 断线补发）把 SLA 吃光时剩余预算会很小甚至为负，
        # 但 SLA 这时已经破了，再抠预算只会让用户拿到纯文字。有图就补一份
        # 上传保底时间，坚持「图片优先」，传不动再由 Markdown 通道自己降级。
        if pngs and upload_budget < gateway_config.REPLY_CARD_MIN_UPLOAD_SECONDS:
            log_actions.flog("上传预算 %.2fs 不足（排队 %.2fs），补到卡片保底 %.1fs"
                             % (upload_budget, elapsed,
                                gateway_config.REPLY_CARD_MIN_UPLOAD_SECONDS))
            upload_budget = gateway_config.REPLY_CARD_MIN_UPLOAD_SECONDS
        tail = str(getattr(reply, "tail", "") or "").strip()
        # 这条消息 @ 了机器人 → 回复也 @ 回去（与 dxx  指令同一套处理，只多这一行）
        at_tag = reply_actions.reply_at_tag(ctx, kind)
        if (ctx or {}).get("at_me") and not at_tag:
            # 排查用：@ 了机器人却没生成 @ 回标签，说明事件里 member_openid/user_id 都是空。
            log_actions.flog(f"⚠️ @ 了机器人但拿不到 @ 回标签（member_openid/user_id 均空）: "
                 f"{kind} {target_id}")
        nick = str((ctx or {}).get("nickname") or "").strip() or "-"
        composed = ("@%s %s" % (nick, str(reply))) if at_tag else str(reply)
        log_actions.trace_chain("组装", "%s准备发送 昵称=%s at_tag=%r 回复类型=%s"
                    % (trace_tag, nick, at_tag, type(reply).__name__),
                    raw=composed)

        # ① 默认 Markdown 消息（msg_type=2）：图片 + 图下两条 /w（图里已有正文，不重复）
        #    config.txt: WM_QQ_MARKDOWN = native；设为 0 可关。
        #    发送失败自动回退下面的富媒体图文混排 / 纯文本。
        if (qq_markdown is not None and qq_markdown.enabled()
                and upload_budget > 0):
            # 注记在「发出前一刻」重算，把查询/渲染/冻结等待都算进响应时间
            refresh_latency()
            # 捕获组装完成、尚未交给客户端渲染的 markdown 原文，供「已发送」层落盘
            built = {}

            def _capture_mk(mode, md):
                built["mode"] = mode
                built["md"] = md

            ok_md, info_md, md_mode = qq_markdown.send_reply(
                token, self.appid, self.api_base, kind, target_id, reply,
                msg_id=mid_try, pngs=pngs, tail=tail, post=rest_actions._api_post,
                at_tag=at_tag, on_built=_capture_mk,
                latency_note=latency_note, budget_seconds=upload_budget)
            # 图片没上传成功时换 msg_id 重试毫无意义（还是没图），直接回退发图通道
            no_image = str(info_md).startswith(qq_markdown.NO_IMAGE)
            no_budget = str(info_md).startswith(qq_markdown.NO_BUDGET)
            # 预算已尽时换 msg_id 重跑只会秒回 NO_BUDGET，白耗几秒还挤压
            # 排队中的下一条；只有「素材拿不到」这类与预算无关的失败才值得换通道。
            if not ok_md and _can_retry() and not no_image and not no_budget:
                log_actions.flog(f"markdown 首选通道失败({info_md})，换另一条消息通道重试")
                # 重试按「收到时刻」重算剩余预算，不能又给一轮完整预算；
                # 注记同步重算，用户端秒数才对得上这一次实际发出的时刻。
                retry_budget = max(
                    0.0, gateway_config.REPLY_SLA_SECONDS - gateway_config.REPLY_TEXT_RESERVE_SECONDS
                    - (time.monotonic() - recv_monotonic))
                # 重试同样要补卡片保底，否则这条通道又秒回 NO_BUDGET、白白降级成文字。
                if pngs:
                    retry_budget = max(retry_budget,
                                       gateway_config.REPLY_CARD_MIN_UPLOAD_SECONDS)
                refresh_latency()          # 重试这一刻又过了几秒，注记/日志同步重算
                ok_md, info_md, md_mode = qq_markdown.send_reply(
                    token, self.appid, self.api_base, kind, target_id, reply,
                    msg_id=mid_fallback, pngs=pngs, tail=tail, post=rest_actions._api_post,
                    at_tag=at_tag, on_built=_capture_mk,
                    latency_note=latency_note, budget_seconds=retry_budget)
            stage("Markdown通道结束", 结果=("成功" if ok_md else "失败"))
            if ok_md:
                print(f"[official] 已回复 Markdown（{md_mode}）{kind} {target_id}",
                      file=sys.stderr)
                log_actions.flog(f"发送 Markdown 成功: {kind} {target_id} 模式={md_mode}")
                log_actions.log_reply_latency(elapsed, "Markdown(%s)" % md_mode,
                                  client_elapsed, lat_src)
                log_actions.life("回复", "已发送", 通道="Markdown", 模式=md_mode,
                     msg_id=msg_id, 耗时秒=round(elapsed, 1), 基准=lat_src,
                     开始时刻=start_clock)
                log_actions.trace_chain("已发送", "%s方式=Markdown(msg_type=2,%s) 目标=%s %s 模式=%s"
                            % (trace_tag, built.get("mode", md_mode), kind,
                               target_id, md_mode),
                            raw=reply_actions._mk_raw(built.get("md", {})))
                return
            log_actions.flog(f"Markdown 发送失败({info_md})，回退富媒体/文本通道")
            # 上传预算用尽就别再走富媒体（又一轮三步 HTTP），直接发完整文本。
            if no_budget:
                pngs = []
                log_actions.flog("回复预算用尽，跳过富媒体上传，直发完整文本")
            # 没图属于「通道拿不到素材」，不是业务发送失败：即便调试时关了
            # WM_QQ_MD_FALLBACK，也要让富媒体把卡片图发出去。
            if not qq_markdown.fallback_enabled() and not no_image and not no_budget:
                log_actions.flog(f"⚠️ 回复未送达（Markdown 失败且已关闭回退）: {kind} {target_id} msg_id={msg_id}")
                return

        # ② 默认并进【同一条】图文混排消息（msg_type=7 + content）
        # 富媒体回退通道也要带响应时间：混排 content 末尾追加，纯图则让 content
        # 至少带这一行，保证「指令式 / @ 指令」每条回复用户端都看得到秒数。
        refresh_latency()              # 富媒体通道发出前一刻重算
        mix_tail = None
        if pngs and reply_actions.mixed_message_enabled() and (tail or latency_note):
            mix_tail = (tail + latency_note) if tail else latency_note.strip()
        img_result = _send_images(pngs, content=mix_tail) if pngs else None
        sent_img = bool(img_result)
        mixed = bool(getattr(img_result, "mixed", False))
        if sent_img:
            way = ("单条图文混排（含 /w 指令）" if (mixed and tail)
                   else "单条图文混排" if mixed else "纯图")
            print(f"[official] 已回复图片 {kind} {target_id}"
                  f"（{len(pngs)} 张，{way}）", file=sys.stderr)
            log_actions.flog(f"发送图片成功: {kind} {target_id} 张数={len(pngs)} {way}")
            log_actions.log_reply_latency(elapsed, "富媒体(msg_type=7)",
                              client_elapsed, lat_src)
            log_actions.life("回复", "已发送", 通道="富媒体", msg_id=msg_id,
                 耗时秒=round(elapsed, 1), 基准=lat_src,
                 开始时刻=start_clock)
            if (tail or latency_note) and not mixed:
                # 混排被关掉 / 不被服务端支持：单独补一条文本，/w 指令不能丢，
                # 响应时间也并进这一条里发，不额外多一条消息。
                text_tail = ((tail + latency_note) if tail
                             else latency_note.strip())
                ok2, info2 = _send_text(text_tail)
                if ok2:
                    log_actions.flog(f"图片后 /w 字符串补发成功: {kind} {target_id}")
                else:
                    print(f"[official] 图片后字符串发送失败: {info2}",
                          file=sys.stderr)
                    log_actions.flog(f"图片后字符串发送失败: {info2}")
            log_actions.trace_chain("已发送", "%s方式=富媒体(msg_type=7) 目标=%s %s 张数=%d %s"
                        % (trace_tag, kind, target_id, len(pngs), way),
                        raw=mix_tail if mix_tail is not None else "(纯图，无文字)")
            return
        # 图片没发成：退回完整文本；tail（/w 指令）并回正文一起发，不能丢
        refresh_latency()              # 文本通道发出前一刻重算
        text_out = str(reply) + latency_note
        if tail:
            text_out = (text_out + "\n\n" + tail) if text_out.strip() else tail
        log_actions.flog(f"handler 返回回复（前80字）: {text_out[:80]!r}")
        ok, info = _send_text(text_out)
        stage("文本通道结束", 结果=("成功" if ok else "失败"))
        if not ok:
            print(f"[official] 发送失败: {info}", file=sys.stderr)
            # 明确标记「用户没收到」：QQ 侧频控/权限/网络全失败时用户看不到任何东西，
            # 只能靠这行日志定位（含 msg_id，可对着用户反馈的时间点排查）。
            log_actions.flog(f"⚠️ 回复未送达（文字通道也失败）: {kind} {target_id} msg_id={msg_id} 原因={info}")
        else:
            print(f"[official] 已回复 {kind} {target_id}", file=sys.stderr)
            log_actions.flog(f"发送成功: {kind} {target_id}")
            log_actions.log_reply_latency(elapsed, "文本(msg_type=0)",
                              client_elapsed, lat_src)
            log_actions.life("回复", "已发送", 通道="文本", msg_id=msg_id,
                 耗时秒=round(elapsed, 1), 基准=lat_src,
                 开始时刻=start_clock)
            log_actions.trace_chain("已发送", "%s方式=文本(msg_type=0) 目标=%s %s"
                        % (trace_tag, kind, target_id), raw=text_out)

    def _reply_images(self, token, kind, target_id, pngs, msg_id, content=None):
        """逐张上传 + 发送；content 非空时并进【最后一张】图片消息做图文混排。

        官方富媒体 msg_type=7 + content 只对图片生效，客户端把图与文字放在同一条
        消息里，因此「行情卡片 + /w 指令」只占一条。返回 _ImageSendResult；
        混排请求若被服务端拒绝（如 22006），用同一个 file_info 重发纯图，并让
        上层单独补发 tail 文本，/w 指令绝不丢。
        """
        try:
            token = self.token_mgr.get_token()
        except Exception as e:
            log_actions.flog(f"发图取 token 失败: {e}")
            return rest_actions._ImageSendResult(False)
        items = list(pngs[:4])
        if not items:
            return rest_actions._ImageSendResult(False)
        use_mixed = bool(content)
        last = len(items) - 1
        for i, png in enumerate(items):
            info, err = rest_actions.upload_image(token, self.appid, self.api_base,
                                     kind, target_id, png,
                                     file_name=f"card{i + 1}.png")
            if err:
                print(f"[official] 图片上传失败: {err}", file=sys.stderr)
                log_actions.flog(f"图片上传失败: {err}")
                return rest_actions._ImageSendResult(False)
            tail_here = content if (use_mixed and i == last) else None
            ok, resp = rest_actions.send_image(token, self.appid, self.api_base,
                                  kind, target_id, info, msg_id,
                                  content=tail_here)
            if not ok and tail_here:
                # 服务端不支持 / 拒绝图文混排：同一 file_info 改发纯图，
                # tail 交给上层用文本消息补发
                print(f"[official] 图文混排不支持，回退两条消息: {resp}",
                      file=sys.stderr)
                log_actions.flog(f"图文混排被拒({resp})，改发纯图 + 单独文本")
                use_mixed = False
                ok, resp = rest_actions.send_image(token, self.appid, self.api_base,
                                      kind, target_id, info, msg_id)
            if not ok:
                print(f"[official] 图片发送失败: {resp}", file=sys.stderr)
                log_actions.flog(f"图片发送失败: {resp}")
                return rest_actions._ImageSendResult(False)
        return rest_actions._ImageSendResult(True, mixed=use_mixed)


def run_official_bot():
    bot_config.apply()    # 读同目录 data/config.txt；直接运行本文件时也生效
    ca = bot_config.ensure_ssl_ca()
    if ca:
        print(f"[ssl] 已启用 CA 根证书：{ca}", file=sys.stderr)
    wm.LOG_HOOK = log_actions.flog    # 把缓存判定 / 刷新耗时 / 失败原因记进 bot_flow.log（项目外层 logs/）
    wm.reset_all_locks()   # 清掉上次可能残留的后台刷新锁
    appid = os.environ.get("WM_QQ_APPID")
    secret = os.environ.get("WM_QQ_SECRET")
    if not appid or not secret:
        print("[official] 缺少 WM_QQ_APPID / WM_QQ_SECRET。"
              "请把同目录 config.txt 模板复制到 data/config.txt 并填入凭证"
              "（到 https://q.qq.com 申请）。",
              file=sys.stderr)
        sys.exit(2)
    api_base = os.environ.get("WM_QQ_API_BASE", rest_actions.DEFAULT_API_BASE)
    try:
        intents = int(os.environ.get("WM_QQ_INTENTS", rest_actions.DEFAULT_INTENTS))
    except ValueError:
        intents = rest_actions.DEFAULT_INTENTS
    groups_file = os.environ.get("WM_QQ_GROUPS_FILE",
                                 str(qq_common.DEFAULT_GROUPS_FILE))
    # 群胡萝卜余额表：白名单内的群再按余额开关服务（充值后即时生效，无需重启）
    credit_file = os.environ.get("WM_QQ_CREDIT_FILE",
                                 str(qq_common.DEFAULT_CREDIT_FILE))
    allowed = qq_common.load_allowed_groups(groups_file)
    allow_all = bot_config.flag("WM_QQ_ALLOW_ALL_GROUPS")
    # 本地聊天模型：默认关闭；设 QQCHAT_ENABLED=1 时，仅「已过群白名单/余额且指令未命中」才走桥接
    chat_fallback = None
    if os.environ.get("QQCHAT_ENABLED") == "1":
        import chat_client
        chat_fallback = chat_client.make_chat_fallback()
    base_handler = qq_common.make_handler(allowed, allow_all=allow_all,
                                         groups_file=groups_file,
                                         credit_file=credit_file,
                                         chat_fallback=chat_fallback)
    # 全量群消息下任意一条消息都能作为「监控内容被动捎带」的窗口，
    # 不必非等有人发查询指令（白名单外依然严格静默）。
    handler = qq_common.make_monitor_aware_handler(base_handler)

    import ws_monitor
    # 第四参 at_user：监控推送时 @ 发起监控的人（ws_monitor 用 _sender_takes_at()
    # 探测本回调是否收这个参数；不收则推送全程不 @ 人 —— 之前只写 3 参就是这样漏的）。
    ws_monitor.set_sender(
        lambda kind, tid, text, at_user=None:
        bot.send_active(kind, tid, text, at_user=at_user))
    # 恢复上次的去重记录：重启后只要内容没变，就不再重发首轮监控（防刷屏 / 重复）
    ws_monitor.restore_last_sent()
    # 恢复主推基线：停机期间新出现的警报要能被识别成「新增」并补推；
    # 只恢复内存基线，不落盘任何「已推送」状态，所以不会把现状整份重发。
    saved_p = ws_monitor.restore_seen_priority()
    if saved_p:
        print(f"[official] 已恢复 {saved_p} 个会话的主推基线"
              "（停机期间新增的警报会补推）", file=sys.stderr)
    # 先恢复聊天指令保存的开关（「活动=开启」等），再按配置补自动注册；
    # 两者都只合并栏目，不覆盖对方 / 用户手动开的监控范围。
    saved_n = ws_monitor.load_switches()
    if saved_n:
        print(f"[official] 已恢复 {saved_n} 个会话保存的主推开关"
              "（发「主推状态」可查看）", file=sys.stderr)
    # 恢复裂缝类栏目的过滤条件（「监控 裂缝后纪中断」等），与开关各自独立存盘
    saved_f = ws_monitor.load_filters()
    if saved_f:
        print(f"[official] 已恢复 {saved_f} 个会话的裂缝过滤条件", file=sys.stderr)
    # 恢复「监控是谁开的」：官方主动消息不能 @ 人，这里只保留记录（换到 OneBot 时立刻生效）
    saved_a = ws_monitor.load_at_users()
    if saved_a:
        print(f"[official] 已恢复 {saved_a} 个会话的监控发起人", file=sys.stderr)
    # 恢复群权限判定与「群」参数（不@）订阅标记：重启后低频提醒照旧按权限发
    saved_perm = group_permission_actions.load_permissions()
    saved_noat = group_permission_actions.load_no_at()
    if saved_perm or saved_noat:
        print(f"[official] 已恢复 {saved_perm} 个群权限判定 / {saved_noat} 个不@订阅标记",
              file=sys.stderr)
    # 恢复成员级订阅：群里「停止监控」只撤自己，「停止全部监控」才清全群
    saved_s = ws_monitor.load_subs()
    if saved_s:
        print(f"[official] 已恢复 {saved_s} 个会话的成员订阅", file=sys.stderr)
    # 可选：对白名单群自动注册「警报 / 活动」主推（默认关，见 WS_AUTO_PRIORITY）
    auto_n = ws_monitor.auto_start_priority(allowed if not allow_all else ())
    if auto_n:
        print(f"[official] WS_AUTO_PRIORITY 已开启：{auto_n} 个白名单群自动主推 "
              f"{ws_monitor.priority_types()}（新条目即时推送）", file=sys.stderr)
    # 遗物 / 掉落索引：后台预抓一次（首次约 30 秒），之后查询只读本地索引秒回
    drops.ensure_async()
    # 世界状态后台刷新主任务：启动即拉起（11-22 教训——以前只有查询/监控指令会拉，
    # 重启后没人发指令就一整段没人刷新，缓存里条目全过期还照着回「都已结束」）。
    # 失败不挡启动：查询路径 handle_query 里还有陈旧兜底，会再补一次。
    try:
        worldstate.ensure_active()
    except Exception as e:
        log_actions.flog(f"世界状态后台刷新启动失败（不影响 bot 运行）：{e}")

    bot = OfficialBot(appid, secret, handler, api_base=api_base, intents=intents)
    print(f"[official] 官方 QQ 机器人启动，appid={appid}，intents={intents}",
          file=sys.stderr)
    if allow_all:
        print("[official] ⚠️ WM_QQ_ALLOW_ALL_GROUPS 已设：监控【所有群】（调试用，"
              "正式运行请勿开启）", file=sys.stderr)
    elif allowed:
        print(f"[official] 群白名单已加载 {len(allowed)} 个：{sorted(allowed)}",
              file=sys.stderr)
    else:
        print("[official] 群白名单为空（未配置）：默认不监控任何群。"
              f"请在 {groups_file} 每行写入一个 group_openid。", file=sys.stderr)
    print("[official] 群里直接发「WM <物品名>」/「ZK <武器名>」即可查询"
          "（开了全量消息可免 @，否则请 @机器人）；「帮助」看全部指令。", file=sys.stderr)
    print("[official] 两个开关都在【群资料页 → 机器人设置】按群单独开："
          "「机器人可获取的群聊消息范围 = 获取群内全部消息」(免@) / "
          "「机器人主动在群聊内发言」(定时监控推送)。intents=1<<25 无需改动。",
          file=sys.stderr)
    log_actions.flog("=" * 40)
    log_actions.flog(f"bot 启动 appid={appid} intents={intents} allow_all={allow_all}")
    log_actions.flog(f"白名单文件={groups_file} 生效群数={len(allowed)} groups={sorted(allowed)}")
    credit_map = qq_common.load_group_credit(credit_file)
    credit_off = sorted(g for g in credit_map
                        if not qq_common.group_credit_allows(credit_map, g))
    log_actions.flog(f"余额文件={credit_file} 记录群数={len(credit_map)} 余额关闭中={credit_off}")
    log_actions.flog("事件支持: GROUP_AT_MESSAGE_CREATE / GROUP_MESSAGE_CREATE(全量) / "
         "C2C_MESSAGE_CREATE / *_MSG_RECEIVE|REJECT / 进退群与好友事件")
    # 自唤醒：每 10 秒往存活日记追加一行（APP 靠 mtime 判 bot 有没有被调度），
    # 连接不健康时由 bot 自己调 APP 的 WAKE/UNLOCK 接口把设备拉回交互态。
    # 覆盖式 write_alive_heartbeat 与 ALIVE 指令已被本链路取代，函数本体保留作兼容接口。
    wake_config = heartbeat_actions.publish_wake_config()
    log_actions.flog("自唤醒已启用 间隔=%ds 看护配置=%s"
                     % (self_wake_flow.SELF_WAKE_INTERVAL_SECONDS,
                        wake_config or "写失败"))
    self_wake_flow.start_self_wake_loop(bot.connection_health)
    bot.run_forever()
