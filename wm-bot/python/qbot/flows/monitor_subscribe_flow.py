"""组合层：订阅管理——start_monitor/set_switch 等调度存盘动作并唤醒推送线程。

内容来源：2026-11-21 从 ws_monitor.py 机械搬迁，函数体逻辑未改。
"""

import json
import os
import time

import worldstate as ws

from ..common import (monitor_state as st, monitor_config as config,
                      monitor_text as text, monitor_log as mlog)
from ..actions import monitor_store_actions as store, monitor_query_actions as query
from . import monitor_push_flow as push


def set_switch(channel, target_id, types, on):
    """设置本会话某些栏目的主推开关，立即生效并存盘；返回实际生效的栏目键列表。

    on=True ：合并进本会话监控（不覆盖手动开的其它栏目）+ 设为主推；
    on=False：关掉主推，并从监控 / 周期全量推送里剔除该栏目。
    两个方向都会清掉该栏目的事件基线，避免「关了再开」把旧条目当新条目补推。
    """
    if channel is None or target_id in (None, ""):
        return []
    key = (channel, str(target_id))
    todo = query._expand_switch_types(types)
    if not todo:
        return []
    with st._lock:
        sw = st._switches.setdefault(key, {})
        for t in todo:
            sw[t] = bool(on)
        mon = st._monitors.get(key)
        if on:
            if mon is None:
                st._monitors[key] = set(todo)
            else:
                mon.update(todo)
            # 主推开关是会话级设置，不属于某个成员：记成空 uid 的会话级订阅，
            # 个人「停止监控」不会把它清掉，只有「停止全部监控」才清。
            cols = st._subs.setdefault(key, {})
            for t in todo:
                cols.setdefault(t, set()).add("")
        elif mon is not None:
            for t in todo:
                mon.discard(t)
            cols = st._subs.get(key)
            if cols:
                for t in todo:
                    cols.pop(t, None)
                if not cols:
                    st._subs.pop(key, None)
        seen = st._seen_priority.get(key)
        if seen:
            for t in todo:
                seen.pop(t, None)
        # 关掉某栏目时，顺手清掉它的裂缝维度过滤（不再适用）
        if not on:
            ff = st._fissure_filters.get(key)
            if ff:
                for t in todo:
                    ff.pop(t, None)
                if not ff:
                    st._fissure_filters.pop(key, None)
        store._save_switches()
        store._save_subs()
        if not on and st._fissure_filters:
            store._save_filters()
        store._save_seen_priority()        # 关栏目时基线也剥掉了，同步落盘
    if on:
        ws.ensure_active()
        push._ensure_push_thread()
    _signal_subscription_change()     # 增/删栏目 → 提前重算全局最早到期
    return todo

def clear_pending():
    with st._lock:
        st._pending.clear()
        st._attached_at.clear()
        st._last_sent.clear()
        st._seen_priority.clear()
        st._priority_sent_at.clear()
    store._save_seen_priority()             # 基线清空也要落盘，否则重启又「恢复」回来

def load_switches():
    """启动时恢复上次保存的开关，并给这些会话自动注册监控（只合并、不覆盖）。

    返回恢复的会话数。文件不存在 / 坏了 / 字段不认识都当空，
    绝不让一个坏 JSON 挡住机器人启动。
    """
    p = config.switch_file()
    data = {}
    try:
        obj = json.loads(p.read_text(encoding="utf-8-sig"))
        sessions = (obj or {}).get("sessions") or {}
        if isinstance(sessions, dict):
            for k, v in sessions.items():
                if not isinstance(k, str) or "|" not in k or not isinstance(v, dict):
                    continue
                ch, tid = k.split("|", 1)
                if ch not in ("group", "private") or not tid:
                    continue
                sw = {t: bool(x) for t, x in v.items() if t in ws.TYPES}
                if sw:
                    data[(ch, tid)] = sw
    except Exception:
        data = {}
    with st._lock:
        st._switches = data
        for key, sw in data.items():
            on = {t for t, v in sw.items() if v}
            if on:
                if key not in st._monitors:
                    st._monitors[key] = set(on)
                else:
                    st._monitors[key].update(on)
    if data:
        ws.ensure_active()
        push._ensure_push_thread()
        _signal_subscription_change()   # 启动时恢复了监控 → 提前重算全局最早到期
    return len(data)

def restore_last_sent():
    """启动时从磁盘恢复去重记录（须在 set_sender 清空之后调用）。

    这样即使机器人重启，只要世界状态内容没变，就不会把首轮监控内容再全发一遍；
    内容确实变了（签名不同）仍会正常推送，不影响「有变化才发」。
    """
    try:
        if not st.LAST_SENT_FILE.exists():
            return
        with open(st.LAST_SENT_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        mlog._flog("读取去重记录失败（当作全新启动）: %s" % e)
        return
    restored = {}
    try:
        for key, m in (data or {}).items():
            if "|" not in key or not isinstance(m, dict):
                continue
            ch, tid = key.split("|", 1)
            restored[(ch, tid)] = {
                t: (v[0], float(v[1]))
                for t, v in m.items()
                if isinstance(v, (list, tuple)) and len(v) == 2
            }
    except Exception as e:
        mlog._flog("解析去重记录失败（当作全新启动）: %s" % e)
        return
    with st._lock:
        st._last_sent.clear()
        st._last_sent.update(restored)
    mlog._flog("恢复去重记录：%d 个会话 / %d 条栏目" % (
        len(restored), sum(len(m) for m in restored.values())))

def stop_monitor(channel, target_id, types=None, user=None, everyone=False):
    """停止某会话的监控；返回是否确实停掉了什么。

    三种粒度，**都只作用于本条 (channel, target_id)**，绝不跨群、不跨私聊：
      everyone=True            「停止全部监控」：清本会话所有成员、所有栏目与开关；
      user + types             「停止监控 警报」：只撤这个人对这些栏目的订阅；
      user 不给 types          「停止监控」：只撤这个人名下的全部订阅；
      user 也不给（私聊 / 认不出人）：退回整会话清理。
    某个栏目撤到没人订阅才算真停（清过滤条件与去重记录），别人还在看就留着。
    """
    key = (channel, str(target_id))
    uid = str(user) if user else ""
    if everyone or not uid:
        with st._lock:
            st._pending.pop(key, None)
            st._attached_at.pop(key, None)
            st._last_sent.pop(key, None)
            st._seen_priority.pop(key, None)
            st._priority_sent_at.pop(key, None)
            had_switch = bool(st._switches.pop(key, None))
            had_filter = bool(st._fissure_filters.pop(key, None))
            had_at = st._at_users.pop(key, None) is not None
            had_sub = bool(st._subs.pop(key, None))
            removed = st._monitors.pop(key, None) is not None
            if had_switch:
                store._save_switches()
            if had_filter:
                store._save_filters()
            if had_at:
                store._save_at_users()
            if had_sub:
                store._save_subs()
            changed = removed or had_switch or had_filter or had_at or had_sub
        if changed:
            store._save_last_sent()        # 把「已移除该会话」的去重记录落盘
            store._save_seen_priority()    # 主推基线同步落盘，别让重启又「恢复」已停的会话
            _signal_subscription_change()   # 停监控 → 提前重算全局最早到期
        return changed

    with st._lock:
        cols = st._subs.get(key)
        if not cols:
            return False
        target = [t for t in (types or cols.keys()) if t in cols]
        touched, gone = False, []
        for t in target:
            us = cols.get(t)
            if not us or uid not in us:
                continue
            us.discard(uid)
            touched = True
            if not us:               # 最后一个人撤了 → 这个栏目才真停
                cols.pop(t, None)
                gone.append(t)
        if not touched:
            return False
        if gone:
            mon = st._monitors.get(key)
            if mon is not None:
                mon -= set(gone)
                if mon:
                    st._monitors[key] = mon
                else:
                    st._monitors.pop(key, None)
            st._pending.pop(key, None)
            ff = st._fissure_filters.get(key)
            if ff:
                for t in gone:
                    ff.pop(t, None)
                if not ff:
                    st._fissure_filters.pop(key, None)
                store._save_filters()
            ls = st._last_sent.get(key)
            if ls:
                for t in gone:
                    ls.pop(t, None)
                if not ls:
                    st._last_sent.pop(key, None)
            sp = st._seen_priority.get(key)
            if sp:
                for t in gone:
                    sp.pop(t, None)
        if not cols:
            st._subs.pop(key, None)
        # 推送 @ 的人走了：还有别人订阅就换成别人，没人了就清掉
        if st._at_users.get(key) == uid:
            left = sorted({u for us in cols.values() for u in us if u})
            if left:
                st._at_users[key] = left[0]
            else:
                st._at_users.pop(key, None)
            store._save_at_users()
        store._save_subs()
    if gone:
        store._save_last_sent()
    return True

def notify_active_ready(channel, target_id):
    """收到 GROUP_MSG_RECEIVE / C2C_MSG_RECEIVE：接收方刚开启主动消息通知。

    官方主动消息是「按群 / 按人」在机器人资料卡单独开的开关，开关一打开就
    立刻解除 5 分钟退避并补推一轮，不用干等；同时清掉旧暂存，免得通道通了
    之后用户查询时又被贴一遍过期内容。没开监控时 push.push_once 会直接返回 0。
    """
    if target_id in (None, ""):
        return 0
    key = (channel, str(target_id))
    with st._lock:
        # 只解除【本会话】的失败退避（别的群没开主动消息，不该拦着这个会话）；
        # 全局强制退避也一并清掉：开关是刚刚被用户亲手打开的，值得立刻试一次。
        st._probe_until.pop(key, None)
        st._next_probe = 0.0
        st._last_sent.pop(key, None)
        st._pending.pop(key, None)
        st._priority_sent_at.pop(key, None)   # 通道刚通，别被主推防抖挡住
    try:
        return push.push_once()
    except Exception:
        return 0

def load_subs():
    """启动时恢复成员级订阅；坏文件当空。

    老版本没有 ws_subs.json：用已经恢复出来的 st._monitors 补成「会话级订阅」，
    这样「停止全部监控」清得掉、个人「停止监控」也不会误清别人的设置。
    反过来文件里有、开关里没有的栏目也补回监控，避免两处记录不同步。
    """
    p = config.sub_file()
    data = {}
    try:
        obj = json.loads(p.read_text(encoding="utf-8-sig"))
        for k, cols in ((obj or {}).get("sessions") or {}).items():
            if not isinstance(k, str) or "|" not in k or not isinstance(cols, dict):
                continue
            ch, tid = k.split("|", 1)
            if ch not in ("group", "private") or not tid:
                continue
            got = {}
            for t, us in cols.items():
                if t in ws.TYPES and isinstance(us, list):
                    uids = {str(u) for u in us if u}
                    if uids:
                        got[t] = uids
            if got:
                data[(ch, tid)] = got
    except Exception:
        data = {}
    with st._lock:
        st._subs.clear()
        st._subs.update(data)
        for key, types in st._monitors.items():
            if not types:
                continue
            cols = st._subs.setdefault(key, {})
            for t in types:
                cols.setdefault(t, {""})
        for key, cols in st._subs.items():
            if cols:
                st._monitors.setdefault(key, set()).update(cols)
        resumed = bool(st._monitors)
    # 恢复出监控就【必须】把线程拉起来：以前只有 load_switches / auto_start_priority
    # 会调 ensure_active + push._ensure_push_thread，而 ws_switches.json 常常是空的
    # （用户只发过「监控 警报」，没动过「警报=开启」这类开关），于是重启后
    # 注册表恢复了、线程却没起 —— 表现就是「监控数据早就更新了却一条都不推」，
    # 直到有人再发一次监控指令才恢复。这里是重启后自动续跑的唯一入口。
    if resumed:
        ws.ensure_active()
        push._ensure_push_thread()
    return len(data)

def notify_gateway_resumed(now=None):
    """网关会话恢复（READY/RESUMED）时调用：解冻后立刻叫醒推送线程判断数据并推送。

    作用：只置 st._resume 信号（带节流），不在此处直接推送——推送统一在推送线程里做，
    避免与订阅变更、到期唤醒并发 push.push_once 导致重复发送。没监控时推送线程跑一轮即返回 0。

    参数：now —— 可选当前时间戳（秒），仅离线测试注入用；缺省 time.time()。
    返回：True 表示本次信号被接受（已置位），False 表示被节流忽略。
    副作用：置位 st._resume；接受时更新最近处理时刻。
    """
    t = time.time() if now is None else now
    if t - st._last_resume_handled[0] < st.RESUME_MIN_GAP:
        return False
    st._last_resume_handled[0] = t
    st._resume.set()
    return True

def load_filters():
    """启动时恢复上次保存的栏目过滤（裂缝系 + 通用）；坏文件 / 字段不认识都当空。"""
    p = config.filter_file()
    data = {}
    try:
        obj = json.loads(p.read_text(encoding="utf-8-sig"))
        sessions = (obj or {}).get("sessions") or {}
        if isinstance(sessions, dict):
            for k, v in sessions.items():
                if not isinstance(k, str) or "|" not in k or not isinstance(v, dict):
                    continue
                ch, tid = k.split("|", 1)
                if ch not in ("group", "private") or not tid:
                    continue
                f = {c: list(toks) for c, toks in v.items()
                     if c in ws.TYPES and isinstance(toks, list)}
                if f:
                    data[(ch, tid)] = f
    except Exception:
        data = {}
    with st._lock:
        st._fissure_filters.clear()
        st._fissure_filters.update(data)
    return len(data)

def _signal_subscription_change():
    """通知推送线程：监控集变了，提前唤醒重算全局最早到期。"""
    st._wake.set()

def restore_seen_priority():
    """启动时恢复主推基线（须在 set_sender / load_subs 之后调用）。

    恢复的是「上次已经算过的条目集合」，不含推送成功状态；因此重启后
    只对真正新增的条目推送，不会把整份现状重发一遍。
    """
    try:
        if not st.SEEN_PRIORITY_FILE.exists():
            return 0
        raw = st.SEEN_PRIORITY_FILE.read_text(encoding="utf-8")
        data = json.loads(raw or "{}")
    except Exception as e:
        mlog._flog("读取主推基线失败（当作全新启动）: %s" % e)
        return 0
    restored = {}
    try:
        for key, m in (data or {}).items():
            if "|" not in key or not isinstance(m, dict):
                continue
            ch, tid = key.split("|", 1)
            got = {}
            for t, keys in m.items():
                if t in ws.TYPES and isinstance(keys, list):
                    got[t] = {str(k) for k in keys}
            if got:
                restored[(ch, tid)] = got
    except Exception as e:
        mlog._flog("主推基线内容坏掉（当作全新启动）: %s" % e)
        return 0
    with st._lock:
        st._seen_priority.update(restored)
    st._seen_saved[0] = raw
    return len(restored)

def load_at_users():
    """启动时恢复「监控发起人」；坏文件 / 字段不认识都当空（只是不 @ 人，不影响推送）。"""
    p = config.at_file()
    data = {}
    try:
        obj = json.loads(p.read_text(encoding="utf-8-sig"))
        for k, uid in ((obj or {}).get("sessions") or {}).items():
            if not isinstance(k, str) or "|" not in k or not uid:
                continue
            ch, tid = k.split("|", 1)
            if ch in ("group", "private") and tid:
                data[(ch, tid)] = str(uid)
    except Exception:
        data = {}
    with st._lock:
        st._at_users.clear()
        st._at_users.update(data)
    return len(data)

def auto_start_priority(groups):
    """WS_AUTO_PRIORITY=1 时，对白名单群注册主推监控。

    只【合并】栏目，不覆盖用户手动开的监控范围；已经含主推栏目的会话跳过。
    返回实际改动的会话数。默认关，调用方可以无条件调用。
    """
    if not config.auto_priority_enabled():
        return 0
    prio = config.priority_types()
    if not prio or not groups:
        return 0
    changed = 0
    with st._lock:
        for gid in groups:
            key = ("group", str(gid))
            cur = st._monitors.get(key)
            hit = False
            if cur is None:
                st._monitors[key] = set(prio)
                hit = True
            elif not set(prio) <= cur:
                cur.update(prio)
                hit = True
            if not hit:
                continue
            changed += 1
            # 自动注册属于会话级（没有具体发起人），记成空 uid 订阅
            cols = st._subs.setdefault(key, {})
            for t in prio:
                cols.setdefault(t, set()).add("")
    if changed:
        store._save_subs()
        ws.ensure_active()
        push._ensure_push_thread()
        _signal_subscription_change()   # 自动注册主推 → 提前重算全局最早到期
    return changed

def reset_switches():
    """仅供离线测试：清空内存态开关，不动磁盘文件。"""
    with st._lock:
        st._switches.clear()

def set_sender(fn):
    """注入主动发送回调（QQ 后端启动时调用）。

    换 sender 视为换了一条通道，清掉上次成功记录，避免新通道因为
    「内容跟旧通道一样」被误判为无需推送。
    """
    st._sender = fn
    st._next_probe = 0.0
    st._probe_until.clear()         # 换通道：所有会话的失败退避一起作废
    st._sender_at[0] = None         # 换了通道，重新探测它收不收 at_user
    with st._lock:
        st._last_sent.clear()
        st._priority_sent_at.clear()

def start_monitor(channel, target_id, types, filters=None, at_user=None):
    """开启某会话的监控；types 为 worldstate.TYPES 的键集合。

    filters：可选 {栏目键: [过滤 token...]}。裂缝系（fissures / steel / railjack /
    bounty）走专用分词；其余栏目走通用 state 过滤。写盘后重启自动恢复。
    at_user：发指令的人（群成员号 / 用户 OpenID）。推送时 @ 他，
             让「@机器人 监控 警报」开出来的推送找得到是谁开的。
    副作用：写盘订阅 / 过滤 / @ 用户；若本次栏目此前被「X=关闭」显式关过，
            一并清掉该关闭标记（只清本次点到的栏目），否则 effective_types
            仍会把它剔除，重新监控不生效。
    """
    key = (channel, str(target_id))
    uid = str(at_user) if at_user else ""
    with st._lock:
        # 会话里可能不止一个人开过监控：这里只合并，不覆盖别人的栏目，
        # 否则群里 A 开了警报、B 再开裂缝，A 的警报就被顶掉了。
        st._monitors.setdefault(key, set()).update(types)
        # 「X=关闭」写下的 False 会一直压着栏目：用户重新发「监控 X」就是
        # 要恢复推送，必须清掉它（2026-12-01 仲裁防御全天不推的根因）。
        sw = st._switches.get(key)
        reopened = False
        if sw:
            for t in types:
                if sw.get(t) is False:
                    sw.pop(t, None)
                    reopened = True
        if reopened:
            store._save_switches()
        cols = st._subs.setdefault(key, {})
        for t in types:
            cols.setdefault(t, set()).add(uid)
        store._save_subs()
        # 本次指令点到的栏目以本次为准：带条件就设条件，不带条件就清掉旧条件
        # （否则「监控 裂缝」会静默沿用上次的「后纪中断」，看起来像没生效）
        ff = st._fissure_filters.setdefault(key, {})
        for c in types:
            toks = (filters or {}).get(c)
            if toks:
                ff[c] = list(toks)
            else:
                ff.pop(c, None)
        for c, toks in (filters or {}).items():
            if toks and c not in types:
                ff[c] = list(toks)
        if not ff:
            st._fissure_filters.pop(key, None)
        # 有过滤就落盘；即使本次是把条件清空，只要磁盘上已有文件也要重写，
        # 否则磁盘会残留上一次的条件，重启后又冒出来（不新建文件，避免无谓写盘）。
        if st._fissure_filters or config.filter_file().exists():
            store._save_filters()
        # 记住是谁开的监控：推送时 @ 回去（存盘，重启后照样 @ 得到人）
        if at_user and st._at_users.get(key) != str(at_user):
            st._at_users[key] = str(at_user)
            store._save_at_users()
    ws.ensure_active()               # 拉起世界状态后台刷新
    push._ensure_push_thread()
    _signal_subscription_change()    # 新增监控 → 提前重算全局最早到期

