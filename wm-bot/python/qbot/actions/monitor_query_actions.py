"""动作层：注册表 / 订阅 / 展示文本的查询叶子。

内容来源：2026-11-21 从 ws_monitor.py 机械搬迁，函数体逻辑未改。
"""

import time

import worldstate as ws

from ..common import (monitor_state as st, monitor_config as config,
                      monitor_text as text, monitor_log as mlog)


def group_monitor_text(channel, target_id):
    """「监控」（群内不带 @）的回复正文：本群监控状态总览。

    列出本群在监控哪些栏目、各栏目订阅人数（区分具体人 / 会话级）、主推栏目、
    维度过滤与发起人；空群也如实说明，不瞎编。
    """
    if channel is None or target_id in (None, ""):
        return "（无法识别会话，无法查看监控；群聊需在白名单内）"
    key = (channel, str(target_id))
    with st._lock:
        mon = set(st._monitors.get(key) or ())
        subs = {t: set(us) for t, us in (st._subs.get(key) or {}).items()}
        ff = {c: list(toks) for c, toks in (st._fissure_filters.get(key) or {}).items() if toks}
        at_uid = st._at_users.get(key)
    types = effective_types(key, mon)
    prio = effective_priority(key, types)
    type_names = [ws.TYPES[t][0] for t in ws.TYPES if t in types]
    lines = ["📊 本群世界状态监控状态", ""]
    if not type_names:
        lines.append("（本群当前没有任何监控栏目）")
    else:
        lines.append("监控栏目（共 %d）：%s" % (len(type_names), "、".join(type_names)))
    if prio:
        lines.append("主推栏目：%s" % "、".join(ws.TYPES[t][0] for t in prio))
    # 各栏目订阅人数：区分「具体人」与「会话级（主推开关带来的，无具体人）」
    if subs:
        lines.append("")
        lines.append("各栏目订阅人数：")
        for t in ws.TYPES:
            us = subs.get(t)
            if not us:
                continue
            real = sorted(u for u in us if u)
            sess = "" in us
            parts = []
            if real:
                parts.append("%d 人" % len(real))
            if sess:
                parts.append("会话级")
            lines.append("  · %s：%s" % (ws.TYPES[t][0], " + ".join(parts) if parts else "0 人"))
    if ff:
        parts = []
        for c, toks in ff.items():
            cn = ws.TYPES.get(c, (c,))[0]
            parts.append("%s %s" % (cn, " ".join(toks)))
        lines.append("")
        lines.append("维度过滤：%s" % "；".join(parts))
    if at_uid:
        lines.append("监控发起人：已记录（推送时 @）")
    lines.append("")
    lines.append("· 发「监控 警报」等继续添加栏目")
    lines.append("· 发「停止监控」停你自己的；「停止全部监控」清本群所有人")
    return "\n".join(lines)

def at_user_of(channel, target_id):
    """本会话最近一次开监控的人；没记录就返回 None（推送时不 @ 任何人）。"""
    with st._lock:
        return st._at_users.get((channel, str(target_id)))

def effective_priority(key, types):
    """本会话真正的主推栏目：全局默认 + 显式开启 - 显式关闭，且必须在监控范围内。"""
    with st._lock:
        sw = dict(st._switches.get(key) or {})
    base = set(config.priority_types())
    for t, v in sw.items():
        if v:
            base.add(t)
        else:
            base.discard(t)
    base &= set(types or ())
    return [t for t in ws.TYPES if t in base]

def subscribers_of(channel, target_id):
    """本会话每个栏目分别被谁订阅（调试 / 测试用，返回深拷贝）。"""
    with st._lock:
        cols = st._subs.get((channel, str(target_id))) or {}
        return {t: set(us) for t, us in cols.items()}

def my_monitor_text(channel, target_id, user):
    """「@机器人 监控」的回复正文：查看@的人（发指令者）自己的监控信息。

    user 为空（拿不到发指令的人）时如实说明、不瞎编。
    """
    if not user:
        return "（无法识别你是谁，无法查看你的监控；请 @ 机器人 再试一次）"
    uid = str(user)
    subs, ff = {}, {}
    if channel:
        key = (channel, str(target_id))
        with st._lock:
            subs = {t: set(us) for t, us in (st._subs.get(key) or {}).items()}
            ff = {c: list(toks) for c, toks in (st._fissure_filters.get(key) or {}).items() if toks}
    my = [t for t in ws.TYPES if uid in (subs.get(t) or ())]
    names = [ws.TYPES[t][0] for t in my]
    lines = ["👤 你的世界状态监控（本%s）" % ("群" if channel == "group" else "私聊"), ""]
    if not names:
        lines.append("（你还没有开启任何监控）")
    else:
        lines.append("你订阅了 %d 个栏目：%s" % (len(names), "、".join(names)))
    my_ff = {c: toks for c, toks in ff.items() if c in my}
    if my_ff:
        cols = "、".join(ws.TYPES[c][0] for c in my_ff)
        parts = []
        for c, toks in my_ff.items():
            cn = ws.TYPES.get(c, (c,))[0]
            parts.append("%s %s" % (cn, " ".join(toks)))
        lines.append("本会话维度过滤（影响你订阅的%s）：%s" % (cols, "；".join(parts)))
    lines.append("")
    lines.append("· 发「监控 警报」等继续添加")
    lines.append("· 发「停止监控」停你名下全部；「停止监控 警报」只停警报")
    return "\n".join(lines)

def at_users_for(channel, target_id, ws_type=None):
    """这一条推送该 @ 谁。

    ws_type 给了就【只 @ 订阅了这一栏的人】：
      - 甲乙都要「警报」→ 同一条警报消息里一起 @ 甲乙（内容相同就一起 @）；
      - 甲要「警报」、乙要「裂缝」→ 本来就是两条独立消息（推送按栏目拆开串行发），
        各 @ 各的人，不会把乙 @ 到他要的裂缝消息上。
    该栏目只有会话级订阅（主推开关 / 自动注册）时没有具体人，不 @ 任何人。
    ws_type 为 None 时退回「本会话所有订阅者」。
    老数据没有订阅者表时退回单个发起人记录，保证升级后照常 @ 得到人。
    """
    key = (channel, str(target_id))
    with st._lock:
        cols = st._subs.get(key) or {}
        if ws_type is not None:
            uids = sorted({u for u in (cols.get(ws_type) or ()) if u})
            if uids:
                return uids
            if cols:
                return []
        else:
            uids = sorted({u for us in cols.values() for u in us if u})
            if uids:
                return uids
        one = st._at_users.get(key)
    return [one] if one else []

def query_end():
    with st._lock:
        if st._query_depth[0] > 0:
            st._query_depth[0] -= 1

def switch_status_text(channel, target_id):
    """「主推状态」指令的回复正文。"""
    if channel is None or target_id in (None, ""):
        return "（无法识别会话，无法查看开关）"
    key = (channel, str(target_id))
    with st._lock:
        sw = dict(st._switches.get(key) or {})
        mon = set(st._monitors.get(key) or ())
    types = effective_types(key, mon)
    prio = effective_priority(key, types)
    lines = ["⚙️ 本会话主推开关",
             "监控中：%s" % ("、".join(ws.TYPES[t][0] for t in ws.TYPES if t in types) or "（无）"),
             "主推：%s" % ("、".join(ws.TYPES[t][0] for t in prio) or "（无）")]
    if sw:
        on = [ws.TYPES[t][0] for t in ws.TYPES if sw.get(t) is True]
        off = [ws.TYPES[t][0] for t in ws.TYPES if sw.get(t) is False]
        if on:
            lines.append("已手动开启：%s" % "、".join(on))
        if off:
            lines.append("已手动关闭：%s" % "、".join(off))
    else:
        d = set(config.priority_types())
        lines.append("未单独设置，按默认主推（%s）" %
                     ("、".join(ws.TYPES[t][0] for t in ws.TYPES if t in d) or "无"))
    lines.append("设置会存盘，重启后自动恢复；发「活动=开启」「警报=关闭」可随时改。")
    return "\n".join(lines)

def pending_count():
    """当前暂存的会话数（测试 / 状态查看用）。"""
    with st._lock:
        return len(st._pending)

def _expand_switch_types(types):
    """把解析层给的「__all__ / __priority__ / 单键」展开成真实栏目键列表。"""
    if types == "__all__":
        return list(ws.TYPES.keys())
    if types == "__priority__":
        default = [t for t in ("alerts", "events") if t in ws.TYPES]
        return list(config.priority_types() or default)
    if isinstance(types, (list, tuple, set)):
        out = []
        for t in types:
            if t in ws.TYPES and t not in out:
                out.append(t)
        return out
    return [types] if types in ws.TYPES else []

def at_users_of(channel, target_id):
    """本会话所有开过监控的人（不分栏目）。"""
    return at_users_for(channel, target_id, None)

def list_monitors():
    with st._lock:
        return {k: sorted(v) for k, v in st._monitors.items()}

def pending_for(channel, target_id, covered=None):
    """取本会话待捎带的监控内容；没有 / 过期 / 太频繁 / 已被本次查询覆盖则返回空串。

    不消耗内容（下次查询仍可取），只用 WS_ATTACH_GAP 限频，避免用户连发几条时
    每条都重复贴一遍同样的监控。

    covered：本次查询已经包含的栏目集合。监控的内容如果全在里面（例如监控「裂缝」
    时用户正好查「裂缝」），就没有附带的必要，直接跳过、不重复贴一遍。
    """
    if not config.attach_enabled() or channel is None or target_id in (None, ""):
        return ""
    key = (channel, str(target_id))
    now = time.time()
    with st._lock:
        p = st._pending.get(key)
        if not p:
            return ""
        if now - float(p.get("at") or 0) > config.attach_ttl():
            st._pending.pop(key, None)       # 太久了，别把半小时前的内容当现状
            return ""
        body = text._pick(p, covered)
        if not body:
            return ""
        if now - st._attached_at.get(key, 0.0) < config.attach_gap():
            return ""
        st._attached_at[key] = now
        return text._truncate(body, config.attach_max_bytes())

def my_types(channel, target_id, user):
    """这个人在本会话还订阅着哪些栏目（返回按 TYPES 顺序排列的键列表）。"""
    if not user:
        return []
    uid = str(user)
    with st._lock:
        cols = st._subs.get((channel, str(target_id))) or {}
        have = {t for t, us in cols.items() if uid in us}
    return [t for t in ws.TYPES if t in have]

def _all_session_counts(state):
    """所有会话的 (key, 条目数) 快照，用于比较唤醒前后是否「回到原数量」。"""
    return tuple((k, _session_item_count(state, k)) for k in _monitored_sessions())

def query_busy():
    with st._lock:
        return st._query_depth[0] > 0

def _monitored_sessions():
    """返回需要推送的所有会话键（含只有开关没注册表的）。"""
    with st._lock:
        return sorted(set(st._monitors) |
                     {k for k, sw in st._switches.items() if any(sw.values())})

def query_begin():
    with st._lock:
        st._query_depth[0] += 1

def effective_types(key, raw_types):
    """本会话真正要监控的栏目：原始监控集合 + 显式开启 - 显式关闭。"""
    with st._lock:
        sw = dict(st._switches.get(key) or {})
    out = set(raw_types or ())
    for t, v in sw.items():
        if v:
            out.add(t)
        else:
            out.discard(t)
    return out

def already_subscribed_types(channel, target_id, types):
    """从本次指令点到的栏目里挑出本会话此前已订阅的那些，保持传入顺序。

    channel：会话通道（group / private）；target_id：会话目标 id；
    types：本次「监控」指令解析出的栏目键列表。
    返回：仍生效的已订阅栏目键列表；无订阅返回空列表。无副作用。
    说明：被「X=关闭」显式关掉的栏目哪怕 _subs 残留也算首次，不进这个列表，
          让重发监控回「已开始监控」而不是「已在监控」。
    """
    if channel is None or target_id in (None, ""):
        return []
    key = (channel, str(target_id))
    with st._lock:
        subs = st._subs.get(key) or {}
        switches = st._switches.get(key) or {}
    return [t for t in types if t in subs and switches.get(t) is not False]

def _subscription_signature():
    """监控集指纹：哪些会话、各订阅了哪些类型。用于检测用户中途取消/新增监控，
    以便重新标定 settle 基线（见 push._push_loop）。订阅不变则指纹不变。"""
    with st._lock:
        return tuple(sorted(
            (k, tuple(sorted(effective_types(k, st._monitors.get(k)))))
            for k in _monitored_sessions()))

def _session_item_count(state, key):
    """本会话当前监控条目总数（各栏目条目集合长度之和），用于「数量回到基线」判断。"""
    types = effective_types(key, st._monitors.get(key))
    n = 0
    for t in types:
        keys = text._event_keys(state, t, key)
        if keys:
            n += len(keys)
    return n

