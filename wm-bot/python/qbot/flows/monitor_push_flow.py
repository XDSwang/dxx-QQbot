"""组合层：推送链——_push_loop 大组合调度 push_once/_resume_recheck/_wait_for_any 小组合。

内容来源：2026-11-21 从 ws_monitor.py 机械搬迁，函数体逻辑未改。
"""

import threading
import time

import worldstate as ws

from ..common import (monitor_state as st, monitor_config as config,
                      monitor_text as text, monitor_log as mlog)
from ..actions import (monitor_store_actions as store, monitor_query_actions as query,
                       monitor_send_actions as send, group_permission_actions as gp)


def _resume_recheck(round_no):
    """网关恢复后的即时判断：抓最新世界状态、按订阅推送一轮、更新去重记录。

    与到期唤醒复用 push_once，但不做「条目数回到基线」复查——解冻场景只需
    把当前数据按去重规则推一遍，内容没变 push_once 内部会自然跳过。
    参数：round_no —— 当前推送轮次（仅日志）。返回：本轮推送数。副作用：可能发消息、落盘。
    """
    try:
        state = ws.ensure_fresh()
        if state is None:
            mlog._life("恢复检查跳过", 轮次=round_no, 原因="世界状态为空")
            return 0
        sent = push_once()
        mlog._life("恢复检查完成", 轮次=round_no, 推送数=sent)
        return sent
    except Exception as e:
        mlog._life("恢复检查异常", 轮次=round_no,
              原因=("%s: %s" % (type(e).__name__, str(e)[:120])))
        return 0

def _push_priority(ch, tid, key, state, prio, now):
    """跑一轮主推检测，返回三态：1=成功发出 / 0=无新增或防抖跳过 / -1=发送失败。

    -1 表示「有新条目但没发出去，内容已进暂存」，调用方本轮要跳过周期推送，
    否则周期内容会覆盖暂存；而周期里又剔除了主推栏目，等于新警报在
    「主动权限没开、只能随消息捎带」时凭空消失。

    基线只在推送成功后才推进：发失败（40034105 / 频控 / 网络）时保留旧基线，
    下轮仍判定为「新增」自动重试，不会把新警报悄悄吞掉。
    """
    with st._lock:
        seen = dict(st._seen_priority.get(key) or {})
    fresh = {}
    for t in prio:
        keys = text._event_keys(state, t, key)
        if keys is None:
            return 0                  # 数据不可靠，本轮不动基线
        fresh[t] = keys
    if any(t not in seen for t in prio):
        # 首次只记基线：开监控时不无故往群里发一条「当前现状」，
        # 之后出现新条目才推。
        with st._lock:
            st._seen_priority[key] = fresh
        store._save_seen_priority()
        return 0
    added_by_type = {t: fresh[t] - seen.get(t, set()) for t in prio}
    changed = [t for t in prio if added_by_type[t]]
    if not changed:
        # 没有新增：静默消化已结束的条目，不推「活动结束」刷屏
        with st._lock:
            st._seen_priority[key] = fresh
        store._save_seen_priority()
        return 0
    with st._lock:
        last_at = st._priority_sent_at.get(key, 0.0)
    if now - last_at < config.priority_min_gap():
        return 0                      # 防抖；基线仍是旧的，下轮还能补
    if query.query_busy():
        return 0                      # 用户查询优先：本轮不发，基线不动，下轮补
    # 主推也【按栏目拆分】成一条条发：每条的内容首行就是栏目标题
    # （「📢 警报（共 N）」「🎉 活动（共 N）」），send_active 才能匹配出
    # 【警报监控信息如下】/【活动监控信息如下】。以前拼成一条带
    # 「🚨 世界状态主推 · 新增 N 条」抬头的消息，抬头不是栏目名 →
    # 标签永远掉进通用的【监控信息如下】，而且和「分开一条条发」的约定相悖。
    # 过滤后无匹配的栏目（fissures/steel + 过滤词，条目被数据源清掉）在这里
    # 静默跳过：不算新增、不进 total_added、不发消息（用户 11-25 拍板）。
    bodies = {}
    for t in changed:
        try:
            body = text._col_text(state, t, key)
        except Exception:
            body = ""
        if not body or text.is_no_match(body):
            continue
        bodies[t] = body
    total_added = sum(len(v) for t, v in added_by_type.items() if t in bodies)
    sent_types, failed_parts, sent_any = [], [], False
    for t, body in bodies.items():
        x = body + ("\n\n（新增 %d 条 · 即时推送，不等周期；发「停止监控」可关闭）"
                    % total_added)
        # 与周期推送一致：「群」参数过滤 @ 名单；低频栏目未开权限时附开启指引。
        ats = gp.filter_at_users(ch, tid, t, query.at_users_for(ch, tid, t))
        if gp.need_reminder(ch, tid, t):
            x += "\n\n" + gp.PERMISSION_REMINDER
        ok = False
        if st._sender is not None and send._probe_allowed(key, now):
            try:
                ok = bool(send._send_one(ch, tid, x, ats))
            except Exception:
                ok = False          # 被频控 / 网络抖动都不致命，下个周期再试
            send._note_probe(ok, key)
        if ok:
            sent_types.append(t)
            sent_any = True
            if config.push_interval():
                time.sleep(config.push_interval())   # 排队发：相邻两条之间稍歇，防官方频控
        else:
            failed_parts.append((t, body))
    with st._lock:
        if not failed_parts:
            # 全发成功：整份基线推进（顺带静默消化已结束的条目）
            st._seen_priority[key] = fresh
            if sent_any:
                st._priority_sent_at[key] = now
                st._pending.pop(key, None)
            result = 1 if sent_any else 0
        else:
            # 部分/全部失败：只有发成功的栏目推进基线，失败栏目保留旧基线，
            # 下轮仍判定为「新增」自动重试，不会把新警报悄悄吞掉。
            prev_seen = dict(st._seen_priority.get(key) or {})
            for t in sent_types:
                prev_seen[t] = fresh[t]
            st._seen_priority[key] = prev_seen
            if sent_any:
                st._priority_sent_at[key] = now
            prev = st._pending.get(key) or {}
            merged = list(prev.get("parts") or []) if prev.get("priority") else []
            have = {t for t, _ in merged}
            merged.extend((t, body) for t, body in failed_parts if t not in have)
            st._pending[key] = {
                "text": "\n\n".join(b for _, b in merged),
                "at": now,
                "fails": int(prev.get("fails") or 0) + 1,
                "types": {t for t, _ in merged},
                "parts": merged,
                "priority": True,         # 标记：别被周期推送的成功/失败覆盖掉
            }
            result = -1
    store._save_seen_priority()             # 基线变了就落盘，重启后不再把现状当「新增」重推
    return result

# 结构性没有结束时间的栏目：数据源不给任何时间字段，没有「到点」概念，
# 只能靠内容变化推送，订阅它们时按 WS_NO_EXPIRY_POLL_SECONDS 周期醒来查内容。
_NO_EXPIRY_TYPES = ("invasions", "news")


def _is_overdue(exps, now):
    """判「该栏目整批都过了结束时刻」——即到点却还没换新。

    用 max 而不是「任一过期」：列表型栏目天然残留已过期条目（手机上实测
    裂缝 26 条里有 1 条已过期、钢铁 11 条里有 1 条已过期），按「任一条过期」
    判会让线程每分钟白拉一次全量、连拉 30 分钟，纯误报。
    数据源真换新后整批结束时刻会整体前移，只有「最后一条也过了」才是没换新。
    参数：exps —— 该栏目所有结束时刻（epoch 秒）列表；now —— 当前时间。
    返回：True = 整批已过期且超过容差，需要催更。
    副作用：无。
    """
    if not exps:
        return False          # 没有结束时间（入侵 / 新闻 / 空列表）：不存在「到点」
    return max(exps) <= now - float(getattr(st, "WS_UPDATE_GRACE", 30))


def _overdue_types(state):
    """找出「已过换新时刻、缓存里却还留着旧条目」的栏目键。

    判据见 _is_overdue：该栏目最后一条的结束时刻也已过去。
    参数：state —— 全量世界状态 dict。
    返回：栏目键集合（空集 = 该换新的都换新了）。
    副作用：无（只读 state 与内存订阅表）。
    """
    now = time.time()
    out = set()
    try:
        sessions = query._monitored_sessions()
    except Exception:
        return out
    for key in sessions:
        try:
            types = query.effective_types(key, st._monitors.get(key))
        except Exception:
            continue
        for t in types:
            sk = st._STATE_EXPIRY_KEYS.get(t)
            if not sk:
                continue
            try:
                exps = text._expiries_from(state.get(sk))
            except Exception:
                continue
            if _is_overdue(exps, now):
                out.add(t)
    return out


def _note_overdue(types):
    """登记本轮仍过期的栏目，返回还允许主动拉取的栏目键。

    参数：types —— 本轮仍处于「过期未换新」的栏目键集合。
    返回：允许主动拉取的栏目键集合（超过 WS_UPDATE_WAIT_MAX 次的不再拉，
          防数据源故障时无限请求）。
    副作用：更新内存里的首次过期时刻与已催次数；已换新的栏目清零。
    """
    now = time.time()
    with st._lock:
        for t in list(st._overdue_since.keys()):
            if t not in types:
                st._overdue_since.pop(t, None)
                st._overdue_tries.pop(t, None)
        allow = set()
        for t in types:
            st._overdue_since.setdefault(t, now)
            n = int(st._overdue_tries.get(t, 0))
            if n >= st.WS_UPDATE_WAIT_MAX:
                continue
            st._overdue_tries[t] = n + 1
            allow.add(t)
    return allow


def _await_updated(round_no):
    """到期唤醒后把数据拉到「已换新」；没换新就留给下一轮（每分钟）再拉。

    到点必达的实现：醒来先看监控栏目里还有没有「过期未换新」的条目，有就
    立刻主动拉一次全量（走 ws.refresh_now，与主任务共用一把锁、不并发请求）。
    拉完还没换新也不在这里死等 —— 由 _compute_wake_seconds 返回 60 秒把线程
    每分钟叫醒一次再来一轮，直到换新后 push_once 正常推送、去重记录推进。
    参数：round_no —— 当前推送轮次（仅日志）。
    返回：(最新世界状态 dict 或 None, 是否仍有「到期未换新」的栏目)。
    副作用：可能发一次全量请求、写缓存、写日志。
    """
    state = ws.ensure_fresh()
    if state is None:
        return None, False
    overdue = _overdue_types(state)
    if not overdue:
        return state, False
    allow = _note_overdue(overdue)
    if not allow:
        mlog._life("催更已达上限", 轮次=round_no,
                   栏目=",".join(sorted(overdue)), 处理="停止主动拉取，等自然刷新")
        return state, False
    try:
        pulled = ws.refresh_now()
    except Exception as e:
        mlog._life("催更拉取失败", 轮次=round_no,
                   原因=("%s: %s" % (type(e).__name__, str(e)[:100])))
        return state, True
    new_state = ws.ensure_fresh() or state
    left = _overdue_types(new_state)
    mlog._life("到期未换新", 轮次=round_no, 栏目=",".join(sorted(overdue)),
               拉取=("已拉取" if pulled else "缓存已新/别人在拉"),
               剩余=(",".join(sorted(left)) if left else "已换新"))
    return new_state, bool(left)


def _compute_wake_seconds():
    """下次唤醒前 sleep 的秒数。

    常规：取所有监控条目里最早的到期时间距现在。
    到期必达：某栏目整批已过结束时刻但数据还没换新时，返回
    WS_UPDATE_WAIT_SECONDS（默认 60 秒），让线程每分钟醒一次去催更；
    该栏目催更次数到上限后不再靠它叫醒（不在这里死循环）。
    无到期栏目（入侵 / 新闻）：数据源不给时间字段，按 WS_NO_EXPIRY_POLL_SECONDS
    （默认 5 分钟）醒一次看内容有没有变。
    参数：无。
    返回：秒数；算不出（无数据 / 异常）返回 None → 调用方退化回原节拍。
    副作用：无（只读缓存与内存状态）。
    """
    try:
        state = ws.ensure_fresh()
        if not state:
            return None
        now = time.time()
        soonest = None
        poll_floor = None                # 无到期栏目的固定复查周期
        for key in query._monitored_sessions():
            types = query.effective_types(key, st._monitors.get(key))
            for t in types:
                if t in _NO_EXPIRY_TYPES:
                    poll_floor = float(st.WS_NO_EXPIRY_POLL_SECONDS)
                sk = st._STATE_EXPIRY_KEYS.get(t)
                if not sk:
                    continue
                exps = text._expiries_from(state.get(sk))
                if _is_overdue(exps, now):
                    if st._overdue_tries.get(t, 0) < st.WS_UPDATE_WAIT_MAX:
                        return st.WS_UPDATE_WAIT_SECONDS   # 到期没换新：每分钟催一次
                    continue                    # 已放弃催更：别靠它每分钟叫醒
                for e in exps:
                    if e <= now:
                        continue                # 同批里的残留旧条目，不算唤醒点
                    if soonest is None or e < soonest:
                        soonest = e
        if soonest is None:
            return poll_floor               # 无可算到期：有固定周期就按它，否则退化原节拍
        if poll_floor is not None and soonest > now + poll_floor:
            soonest = now + poll_floor      # 无到期栏目兜底：周期内至少醒一次
        return max(0.0, soonest - now)
    except Exception as e:
        mlog._flog("计算到期唤醒失败（退化原节拍）: %s" % e)
        return None

def _push_loop():
    """到期驱动推送线程：sleep 到最早到期 → 推送 → 数量回到基线则每 30 秒复查。

    唤醒节拍由「全局最早到期条目」决定，不再固定每 10 秒轮询，省 API 且推送
    时机与数据变化对齐。WS 实时监听（收 @ 消息）不在此线程，保持原样。

    复查循环（用户要求）：
      - 以 30 秒间隔反复查询用户所需数据、更新缓存并发送；
      - 各会话条目总数回到唤醒时基线（或用户中途取消后重标定的新基线）即结束；
      - 用户中途取消/新增监控 → 旧基线失效，按当前实际监控集重标定后再比较；
      - st.WS_SETTLE_MAX_RETRIES 上限兜底（防数量永远不回基线时死循环）。
    """
    mlog._life("线程进入", tid=threading.current_thread().name)
    round_no = 0
    while not st._stop.is_set():
        round_no += 1
        wake = _compute_wake_seconds()
        if wake is None:
            wake = ws.WS_PUSH_SECONDS          # 没数据可算时退化回原节拍
        wake = min(wake, st.WS_EXPIRY_WAKE_CAP)   # 安全上限：避免极端长睡
        mlog._life("进入休眠", 轮次=round_no, 休眠秒=round(wake, 1))
        # st._wake 由「订阅变更」置位，用来打断到期长睡；醒来后重算「全局最早到期」，
        # 不沿用旧的较长 sleep —— 保证最新最短到期项能立即接管唤醒节拍，而不是傻等
        # 旧的长 sleep 跑完（用户反馈：新增更短到期监控时，应先结束旧的、跑最短的）。
        # 关机由 st._stop 控制（while 条件已判断）；超时即自然醒来推送。
        # 两个唤醒源：st._wake=订阅变更（重算重睡，不推）；st._resume=网关恢复（立即推一轮）。
        # 单个 wait 同时挂两个 Event：Python 无内建 wait-any，用一个短轮询 wait 实现——
        # 每次最多等 1 秒再检查另一个信号，兼顾响应及时与不做满 CPU 空转。
        _wait_for_any(wake)
        if st._stop.is_set():
            break
        if st._resume.is_set():
            st._resume.clear()
            mlog._life("网关恢复唤醒", 轮次=round_no, 处理="立即推送一轮")
            _resume_recheck(round_no)          # 解冻即判断：抓最新数据、按订阅推送
            continue
        if st._wake.is_set():
            st._wake.clear()
            mlog._life("订阅变更打断", 轮次=round_no, 处理="重算全局最早到期")
            continue                           # 订阅变了 → 重算全局最早到期再睡
        mlog._life("到期唤醒", 轮次=round_no)
        try:
            sub_sig = query._subscription_signature()
            state0, waiting = _await_updated(round_no)   # 到期必达：没换新就拉
            if state0 is None:
                mlog._life("跳过本轮", 轮次=round_no, 原因="世界状态为空")
                continue
            baseline = query._all_session_counts(state0)
            mlog._life("推送开始", 轮次=round_no, 会话数=len(baseline))
            push_once()                        # 唤醒即先推一轮（查询+更新缓存+发送）
            if waiting:
                # 数据还没换新：不做「条目数回基线」复查（数量本来就不会变），
                # 直接走下一轮，按 WS_UPDATE_WAIT_SECONDS（60 秒）节拍继续催更。
                mlog._life("跳过复查", 轮次=round_no, 原因="数据未换新，每分钟继续拉")
                continue
            # 反复以 30 秒间隔查询用户数据、更新缓存并发送；数量回到基线即结束
            settle_no = 0
            for _ in range(st.WS_SETTLE_MAX_RETRIES):
                if st._stop.wait(st.WS_SETTLE_INTERVAL):
                    mlog._life("线程退出", 轮次=round_no, 原因="复查期间收到停止信号")
                    return
                settle_no += 1
                state1 = ws.ensure_fresh()
                if state1 is None:
                    break
                # 用户中途取消/新增监控 → 旧基线失效，按当前实际监控集重标定后再比
                if query._subscription_signature() != sub_sig:
                    sub_sig = query._subscription_signature()
                    baseline = query._all_session_counts(state1)
                    mlog._life("订阅变更重标定", 轮次=round_no, 复查=settle_no,
                         新基线会话数=len(baseline))
                    push_once()
                    continue
                push_once()
                if query._all_session_counts(state1) == baseline:
                    mlog._life("复查结束", 轮次=round_no, 复查次数=settle_no,
                         原因="条目数回到基线")
                    break
            else:
                mlog._life("复查结束", 轮次=round_no, 复查次数=settle_no,
                     原因="达到复查上限")
            mlog._life("推送结束", 轮次=round_no)
        except Exception as e:
            mlog._life("异常", 轮次=round_no,
                 原因=("%s: %s" % (type(e).__name__, str(e)[:120])))
            # 单轮异常不终止推送线程
    mlog._life("线程退出", 轮次=round_no, 原因="停止信号或循环结束")

def _ensure_push_thread():
    with st._lock:
        if st._push_thread and st._push_thread.is_alive():
            return
        st._stop.clear()
        t = threading.Thread(target=_push_loop, daemon=True, name="ws-push")
        st._push_thread = t
        t.start()
        mlog._life("线程启动", tid=t.name)

def _wait_for_any(seconds):
    """等待「到期 / 订阅变更 / 网关恢复」三者任一发生，或 st._stop 置位。

    分段等待 seconds，每段不超过 st._RESUME_POLL：到期自然醒由返回值控制；
    期间 st._wake / st._resume 任一置位都提前返回，由调用方分辨原因。
    参数：seconds —— 本次计划休眠秒数。返回：无。副作用：阻塞当前推送线程。
    """
    end = time.monotonic() + max(0.0, seconds)
    while not st._stop.is_set():
        if st._resume.is_set() or st._wake.is_set():
            return
        remain = end - time.monotonic()
        if remain <= 0:
            return
        (st._resume if not st._resume.is_set() else st._wake).wait(min(remain, st._RESUME_POLL))

def push_once():
    """跑一轮推送（抽出来便于离线测试）：主动成功即清暂存，失败则攒下来。

    WS_PUSH_SECONDS 只是「检查节拍」，不等于每轮都发消息。两路推送分开：
      ① 主推（警报 / 活动等）：出现【新条目】立刻单独发一条，只受
         WS_PRIORITY_MIN_GAP 防抖，不受下面 300 秒周期限制；
      ② 周期（其余栏目）：签名剔除倒计时，倒计时跳动不再算「内容变了」；
         内容真变了且距上次推送超过 WS_ACTIVE_MIN_GAP 才发。
    同一轮主推成功就不再发周期那条，避免连着两条刷屏；主推没发出去时本轮也
    跳过周期，防止周期内容覆盖掉主推暂存（那样新警报会被捎带通道漏掉）。
    主动通道不通时仍每轮刷新暂存（保鲜 + 失败计数），保证被动捎带拿到最新内容。

    每轮都按【会话】重算栏目：query.effective_types 应用「活动=开启 / 警报=关闭」
    这类开关，query.effective_priority 应用该会话对主推栏目的覆盖，互不影响其它群。
    """
    with st._lock:
        # 有「显式开启」开关但监控注册表还没建起来的会话也要能推
        keys = sorted(set(st._monitors) |
                      {k for k, sw in st._switches.items() if any(sw.values())})
        items = [(k, query.effective_types(k, st._monitors.get(k) or ())) for k in keys]
    if not items:
        return 0
    # 推送前确保数据新鲜；监控期间也持续「触碰」活动，保住后台刷新线程
    state = ws.ensure_fresh()
    if state is None:
        return 0
    sent = 0
    skip_full = config.priority_skip_in_full()
    for (ch, tid), types in items:
        ws.activity_touch()
        key = (ch, tid)
        now = time.time()
        types = set(types)
        # 每个会话单独算主推：聊天指令设的开关覆盖全局默认
        prio = query.effective_priority(key, types)

        # ① 事件主推：新警报 / 新活动立刻推
        prio_res = _push_priority(ch, tid, key, state, prio, now) if prio else 0
        if prio_res == 1:
            sent += 1
            continue                  # 本轮已经发过一条，周期那条等下一轮
        if prio_res == -1:
            continue                  # 主推没发出去，别让周期覆盖它的暂存

        # ② 周期推送：主推栏目默认从这里剔除，避免同一条警报推两遍。
        #    按栏目【拆分】成多条独立消息发送：每条 = 「【X监控信息如下】」文字标签
        #    （send_active 内由内容关键字自动匹配，如赏金/裂缝/商人…）+ 该栏目卡片图
        #    （图在下）。这样监控「全部」也不会把十几个栏目塞进一张超长图——超长图
        #    既容易加载失败、又会被 render_card 的页数上限截断（「超出了就没有了」）。
        #    每个栏目各自一张小图，清晰可靠。
        #    发送是【串行排队】的：本循环在本推送线程里一条条发，且两条之间停
        #    WS_PUSH_INTERVAL 秒，绝不会「一起发」刷屏；回复消息也是一问一答天然串行，
        #    所以全机器人所有外发消息都是一条条排队，不杂乱。
        #    各栏目按【内容签名】独立去重：只有变化的栏目才重发，避免每条都刷屏。
        full = set(types)
        if prio and skip_full:
            full -= set(prio)
        parts = text._parts_of(state, full, key)
        if not parts:
            continue
        split_max = config.push_split_max()
        interval = config.push_interval()
        sent_any = False
        for t, x in parts[:split_max]:
            if query.query_busy():
                break                       # 用户查询优先：剩下的下轮再发
            if text.is_no_match(x):
                continue                    # 过滤后无匹配：静默跳过不发（11-25 拍板）；
                                            # 不记签名——之后真出现匹配条目时签名自然变化照常推
            sig_t = text.stable_sig(x)
            with st._lock:
                rec = (st._last_sent.get(key) or {}).get(t)
            if rec and rec[0] == sig_t:
                continue                    # 该栏目内容没变，跳过
            if rec and now - rec[1] < config.active_min_gap():
                continue                    # 该栏目刚推过，太频繁，跳过
            # 「群」参数：本栏订阅者若标了不 @，从这份推送的 @ 名单里剔除
            ats = gp.filter_at_users(ch, tid, t, query.at_users_for(ch, tid, t))
            # 低频栏目（≥3天）：本群没开「获取群聊信息范围」时，正文后附开启指引，
            # 每次都加；已开权限的群 / 高频栏目不加。提醒不进签名，只影响实际发出文本。
            send_text = x
            if gp.need_reminder(ch, tid, t):
                send_text = x + "\n\n" + gp.PERMISSION_REMINDER
            ok = False
            if st._sender is not None and send._probe_allowed(key, now):
                try:
                    ok = bool(send._send_one(ch, tid, send_text, ats))
                except Exception:
                    ok = False              # 被频控 / 网络抖动都不致命，下个周期再试
                send._note_probe(ok, key)        # 只有真去试了才更新探测时刻
            with st._lock:
                ls = st._last_sent.setdefault(key, {})
                if ok:
                    ls[t] = (sig_t, now)
                    if not (st._pending.get(key) or {}).get("priority"):
                        st._pending.pop(key, None)  # 主动通道通了，不用再捎带
                    sent_any = True
                else:
                    prev = st._pending.get(key) or {}
                    if prev.get("priority"):
                        # 主推暂存优先：只刷新时间与失败计数，不覆盖内容
                        prev["at"] = now
                        prev["fails"] = int(prev.get("fails") or 0) + 1
                        st._pending[key] = prev
                    else:
                        # 多个栏目同时发不出去时要【累加】暂存：以前这里整份覆盖，
                        # 只留下最后失败的那个栏目，前面失败的栏目就悄悄丢了
                        # （用户最后随回复只拿到「仲裁」，看不到同一轮的「裂缝」）。
                        merged = list(prev.get("parts") or [])
                        have = {pt for pt, _ in merged}
                        if t not in have:
                            merged.append((t, x))
                        else:
                            merged = [(pt, x if pt == t else px)
                                      for pt, px in merged]
                        st._pending[key] = {
                            "text": "\n\n".join(px for _, px in merged),
                            "at": now,
                            "fails": int(prev.get("fails") or 0) + 1,
                            "types": {pt for pt, _ in merged},
                            "parts": merged,
                        }
            if interval and ok:
                time.sleep(interval)        # 相邻两条之间稍歇，防官方频控
        if sent_any:
            sent += 1
    if sent:
        store._save_last_sent()               # 本轮有改动 → 去重记录落盘，重启后不再重发
    return sent

