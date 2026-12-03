"""入站消息判定与回复耗时计算（动作层）。

纯计算 + 纯判定：参数进返回值出，不读写文件、不持有状态；只服务 QQ 官方后端
这一个业务，因此留在执行层，不进公共层。

内容来源：2026-11-21 重构时从 common/qq_pure.py 原样搬移，行为不变。
"""

import datetime
import json
import os
import re
import time

from ..common import gateway_config, time_format

_MENTION_RE = re.compile(r"<@!?[^>]*>")


_BOT_MENTION_RE = re.compile(r"<@//[^>]*>|<@![^>]*>")


def _parse_event_epoch(ts):
    """动作：把事件时间戳解析成 epoch 秒（float），解析失败返回 None。

    支持秒 / 毫秒 epoch 数字与 ISO8601 字符串；不做负数 clamp，负值原样返回，
    交给调用方判断（时钟偏移时可能是负数，不能当成 0）。
    """
    if ts is None or str(ts).strip() == "":
        return None
    try:
        text = str(ts).strip()
        if text.replace(".", "", 1).isdigit():
            value = float(text)
            if value > 1e11:          # 毫秒级 epoch
                value /= 1000.0
            return value
        parsed = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
        return parsed.timestamp()
    except (ValueError, TypeError, OverflowError):
        return None


def compute_reply_latency(ctx, now_monotonic=None, now_wall=None):
    """动作：算本次回复的真实耗时，并生成随回复发出的秒数说明。

    基准优先用服务端事件时间戳(d.timestamp)：它代表「消息被服务端接收到」的
    第一时刻，断线补发(RESUME)回来的旧事件也带原始时间戳，这样响应时间才是
    用户真正等待的时长（服务端收到 → 我们发出），而不是「补发时刻 → 发出」的
    假短值。

    冻结/挂起的容错（2026-11-13 实测修正）：手机熄屏被 Doze 冻结后，进程可能
    几分钟不被调度，恢复后才把回复发出。这段时间【是真实等待】，必须算进去。
    旧逻辑用「12 秒补发窗口 ×5 = 60 秒」当上限，把 76/107 秒当脏数据丢掉，
    再回落到 CLOCK_MONOTONIC —— 而 Android 深睡期间 monotonic 不推进，挂起
    时间被整段抹掉，于是显示 0.0 / 5.9 秒的假短值。现改为：
      ① 服务端时间戳：只要 age 在 [0, REPLY_LATENCY_MAX_SECONDS] 就采信；
      ② 本地墙钟收到时刻 recv_wall：time.time() 随真实时间推进，冻结也照走；
      ③ 本地 monotonic：仅测试 / 老路径没有上面两个基准时的最后兜底。
    """
    c = ctx or {}
    now_mono = time.monotonic() if now_monotonic is None else float(now_monotonic)
    now_w = time.time() if now_wall is None else float(now_wall)
    note_of = lambda v: "\n\n⏱ 响应时间 " + time_format.format_latency_seconds(v)
    # ① 服务端事件时间戳优先：断线补发的旧事件也带原始时间戳，按它算才不会
    #    把「重连后才分发」误当成刚收到。
    ts = c.get("event_ts")
    epoch = _parse_event_epoch(ts)
    if epoch is not None:
        age = now_w - epoch
        # 冻结几分钟是合法的长等待；只有时间戳落在未来（时钟偏移）或离谱地旧
        # 才不可信。别再用补发窗口当响应时间上限。
        if 0.0 <= age <= gateway_config.REPLY_LATENCY_MAX_SECONDS:
            elapsed = max(0.0, age)
            return (elapsed, note_of(elapsed), "server-ts")
    # ② 本地墙钟收到时刻：服务端时间戳缺失/解析失败/时钟偏移时用它。墙钟
    #    在深睡期间照样推进，不会把挂起时间抹成 0。
    recv_wall = c.get("recv_wall")
    if recv_wall is not None:
        elapsed = max(0.0, now_w - float(recv_wall))
        return (elapsed, note_of(elapsed), "local-wall")
    # ③ 最后兜底（不含挂起时间的时钟，仅测试 / 老路径）。
    recv = float(c.get("recv_monotonic") or now_mono)
    elapsed = max(0.0, now_mono - recv)
    return elapsed, note_of(elapsed), "local-mono"


def build_connection_status_note(now_wall, session_started_at,
                                 last_gap_seconds, session_max=600.0):
    """动作：生成「当前连接状态」说明，挂在指令回复前，让用户主动问时能看到断线情况。

    11-20 用户最终方案：撤销所有主动断线播报，改为只在回应指令时附带状态——
    断线那一刻机器人被系统冻结、发不出消息，只有用户发指令、机器人在线处理时
    才能带出去。说明包含三段：当前会话已在线多久、上次断线空窗多久、预计在线窗口。

    参数：
      now_wall —— 当前墙钟秒（time.time）；
      session_started_at —— 本次会话建立时刻（墙钟秒），0 表示未知；
      last_gap_seconds —— 上次断线空窗秒数（本次会话建立前实测）；
      session_max —— 会话最长存活秒数，用于算预计在线窗口（缺省 600）。
    返回：状态说明文本（已带前导换行）；会话时间未知时返回空串，不凭空造状态。
    副作用：无（纯函数）。
    """
    if not session_started_at or now_wall <= 0:
        return ""
    online = max(0.0, now_wall - session_started_at)
    gap_part = ""
    if last_gap_seconds and last_gap_seconds > 20:
        gap_part = "；上次断线约 %s" % time_format.format_latency_seconds(last_gap_seconds)
    # 预计在线窗口：会话周期约 101 秒就会断一次（实测），给用户一个"尽快发"的预期；
    # session_max 是配置上限（600 秒），只作兜底上限，不拿它当承诺时长。
    window = min(101.0, float(session_max or 600.0))
    return ("\n\n📶 连接状态：本次已在线 %s%s。"
            "这类断线一般 1~2 分钟会重连，若稍后我没回应，通常是又被冻结，"
            "稍等重发即可。" % (time_format.format_latency_seconds(online), gap_part))


def strip_mention(text):
    """去掉消息里的 @占位符 "<@!xxx>" / "<@xxx>" / "<@all>"。

    群@消息（GROUP_AT_MESSAGE_CREATE）content 以 "<@!机器人id>" 开头；
    群消息全量模式（GROUP_MESSAGE_CREATE）content 是纯文本，但 @某成员时会替换成
    "<@成员openid>"、@全体成员替换成 "<@all>"。统一剥掉这些占位符，剩下的才是
    真正要判定的文字。
    """
    t = _MENTION_RE.sub("", text or "")
    return t.strip()


def _text_mentions_bot(raw, bot_name):
    """开头是不是明文的「@机器人昵称」。

    官方占位符（`<@!openid>`）是标准形态，但有的客户端 / 全量消息模式下，
    「@机器人」会以纯文字「@昵称」发过来 —— 这时只能拿自己的昵称去对。
    只看开头（与 qq_common.strip_mentions 的口径一致），句中 / 句尾不算。
    """
    if not bot_name:
        return False
    t = (raw or "").lstrip()
    return t.startswith("@" + bot_name) or t.startswith("＠" + bot_name)


def _mention_hits_bot(mentions, bot_openid, bot_name, group_openid=None):
    """群消息的 mentions 字段里是否包含「机器人」本身（群 @ 的权威来源）。

    QQ 官方群里 @机器人 时，消息正文里是群作用域占位 openid（如 <@9700B570...>），
    与 GET /users/@me 返回的全局 openid（如 9481694390289337455）并不是同一个，
    单拿全局 openid 去比永远对不上 → 免前缀指令被当闲聊静默（「@ 了没反应」）。
    mentions 字段直接列出被 @ 的实体，按 type=='bot' / 展示名 / 全局 openid 任一命中即可
    确认 @的是机器人。返回 (是否命中, 命中的群作用域 openid 或 None) —— 调用方可把群作用域
    openid 记下来，供后续精确比对与「@ 回对方」使用。
    """
    for m in (mentions or []):
        if not isinstance(m, dict):
            continue
        mid = str(m.get("id") or "").strip()
        mname = str(m.get("name") or m.get("username") or "").strip()
        mtype = str(m.get("type") or "").strip().lower()
        if mtype == "bot":
            return True, mid or None
        if bot_name and mname:
            if mname == bot_name or mname.startswith(bot_name) or (
                    len(bot_name) >= 3 and bot_name.startswith(mname)):
                return True, mid or None
        if (bot_openid and mid and mid == bot_openid) or (group_openid and mid and mid == group_openid):
            return True, mid or None
    return False, None


def _is_at_bot(raw, bot_openid, bot_name, group_openid=None):
    """全量群消息里，这条消息是否 @ 了机器人（决定 at_me）。

    覆盖官方全部 @机器人 占位形态：
      <@!bot_id>  /  <@//bot_openid/>  /  <@//bot_openid>（缺结尾斜杠）  /
      <@bot_id>（无斜杠无叹号，QQ 版本差异）；openid 含连字符等 \\w 匹配不到的
      字符也兼容。bot_openid 已知时优先精确比对，绝不会误判 @普通成员（成员
      id 与机器人 id 不同）；bot_openid 未知才退到宽匹配 + 明文昵称兜底。
    """
    raw = raw or ""
    # 1) 已知自身 openid：精确比对，[<@ 与 >] 之间任意装饰（! / // / 单斜杠 / 无装饰）
    #    都认；只认机器人自身 openid，绝不误判 @普通成员（成员 id 与机器人不同）。
    #    覆盖 <@id> / <@!id> / <@//id/> / <@/id/> 等所有形态。
    for _bid in (bot_openid, group_openid):
        if _bid and re.search(r"<@[^>]*%s[^>]*>" % re.escape(_bid), raw):
            return True
    # 2) 宽匹配：官方 @机器人 占位形态（<@!id> / <@//id/>）；不含纯 <@id>（那是 @成员），
    #    避免把「@普通成员」误当「@机器人」去 @ 回。
    if _BOT_MENTION_RE.search(raw):
        return True
    # 3) 明文昵称 @（有的客户端 / 全量消息把「@机器人」发成纯文字「@昵称」）
    if _text_mentions_bot(raw, bot_name):
        return True
    return False


def _sender_ids(author):
    """发送者身份，返回 (user_openid, member_openid, 昵称)。

    群聊事件里 member_openid 才有值（user_openid 是单聊场景用的），而官方
    @ 用户标签的 id 只认 member_openid —— 取错字段就会 @ 不出去。
    昵称（username）只用来打日志，拿不到就是空串。
    """
    a = author or {}
    return (str(a.get("user_openid") or "").strip(),
            str(a.get("member_openid") or "").strip(),
            str(a.get("username") or "").strip())


def reply_at_tag(ctx, kind):
    """回复要不要 @ 回去：只在「这条消息 @ 了机器人」时给标签，其余一律不 @。

    官方 @ 用户标签形如 `<qqbot-at-user id="member_openid" />`，文档明确它
    只支持 markdown 消息（文本 / 富媒体消息塞进去会原样显示成文字），所以
    标签只在 Markdown 通道用；id 必须是群成员 member_openid。
    群聊 @ 消息（GROUP_AT_MESSAGE_CREATE）天然算「@了我」；全量消息
    （GROUP_MESSAGE_CREATE）由入站时判定 at_me 决定 —— 两者共用同一条判定线。
    """
    if kind != "group" or not (ctx or {}).get("at_me"):
        return ""
    c = ctx or {}
    # 指令末尾带「群」参数：本次回复不 @ 发起人（无全量权限时靠 @ 才收得到，
    # 用户主动要求把回复当普通群消息发，不 @ 回去）。
    if c.get("no_at"):
        return ""
    # 官方 @ 标签只认 member_openid；但个别事件里它可能为空（只剩 user_openid），
    # 此时回退到入站时记下的 user_id，否则就会出现「@ 了机器人，回复却不 @ 我」。
    mid = str(c.get("member_openid") or c.get("user_id") or "").strip()
    return ('<qqbot-at-user id="%s" />' % mid) if mid else ""


def _mk_raw(md):
    """取 markdown 对象的代码层原文：native 直接取 content；template 取整份 JSON。"""
    if isinstance(md, dict) and "content" in md:
        return md["content"]
    return json.dumps(md, ensure_ascii=False, sort_keys=True)


def mixed_message_enabled():
    """WM_QQ_MIX_MESSAGE：默认开。关掉就退回「图一条 + 文本一条」的老行为。"""
    return (os.environ.get("WM_QQ_MIX_MESSAGE") or "1").strip().lower() \
        not in ("0", "false", "no", "off", "none")
