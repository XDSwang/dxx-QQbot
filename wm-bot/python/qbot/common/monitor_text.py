"""公共能力层：文本 / 签名 / 标签叶子（参数进返回值出）。

内容来源：2026-11-21 从 ws_monitor.py 机械搬迁，函数体逻辑未改。
"""

import hashlib
import re

import worldstate as ws

from . import monitor_state as st, monitor_log as mlog


# 这几个栏目有专用分词过滤（纪 / 任务类型 / 地点），格式函数本身就接受 toks，
# 走原路径；其余栏目走新增的通用 state 过滤（见 worldstate.filter_state_for_column）。
_NATIVE_TOKEN_COLUMNS = ("fissures", "steel", "railjack", "bounty")


def _col_text(state, t, key):
    """格式化某栏目；按本会话过滤词缩小范围（key 为会话）。

    裂缝系走格式函数自带的 tokens 过滤；其余栏目先过滤 state 数据再格式化，
    没有 state 字段映射的（如平原昼夜）退化为格式化后整段文本匹配。
    """
    toks = (st._fissure_filters.get(key) or {}).get(t) if key else None
    try:
        if not toks:
            return ws.TYPES[t][1](state)
        if t in _NATIVE_TOKEN_COLUMNS:
            return ws.TYPES[t][1](state, toks)
        filtered, matched = ws.filter_state_for_column(state, t, toks)
        if matched == 0 or matched is None and not ws.generic_text_matches(
                ws.TYPES[t][1](state), toks):
            return "%s：（按「%s」%s）" % (
                ws.TYPES[t][0], "、".join(str(x) for x in toks), NO_MATCH_MARK)
        if matched is None:                       # 文本兜底命中：原样返回
            return ws.TYPES[t][1](state)
        return ws.TYPES[t][1](filtered)
    except Exception:
        return ""

def _event_keys(state, t, key=None):
    """把某栏目的当前条目压成一组稳定键，用来判断「有没有新东西」。

    键里含 expiry（条目的固定结束时刻，不会随刷新漂移）和奖励 / 描述，
    所以换节点、换奖励、换活动描述都算新条目；倒计时不进键。
    返回 None 表示本轮取不到可靠数据，调用方应跳过、不动基线。
    """
    try:
        toks = (st._fissure_filters.get(key) or {}).get(t) if key else None
        # alerts / events 有条目级稳定键（含 expiry / 奖励 / 描述），别退化成整栏签名。
        # 带通用过滤词时先用过滤后的 state 算键，无关条目增删就不触发误推。
        if t == "alerts":
            data = (ws.filter_state_for_column(state, t, toks)[0] if toks else state)
            out = set()
            for a in (data.get("alerts") or []):
                m = a.get("mission") or {}
                rw = a.get("reward") or {}
                out.add("|".join(str(x) for x in (
                    m.get("node"), m.get("type"), m.get("faction"),
                    ",".join(str(i) for i in (rw.get("items") or [])),
                    rw.get("credits"), a.get("expiry"))))
            return out
        if t == "events":
            data = (ws.filter_state_for_column(state, t, toks)[0] if toks else state)
            return {"|".join(str(x) for x in (e.get("description"), e.get("expiry")))
                    for e in (data.get("events") or [])}
        # 其它栏目没有「条目列表」结构：用稳定化后的整栏文本当一个键，
        # 粒度粗一些，但任何栏目都能被配成主推。复用 _col_text 的过滤逻辑，
        # 使裂缝系 / 通用栏目过滤后的「内容变化」才判定新增。
        txt = _col_text(state, t, key)
        if not txt or is_no_match(txt):
            return set()
        return {stable_sig(txt)}
    except Exception:
        return None

def _sig(text):
    """内容签名：用来判断「世界状态有没有变化」，变了才有必要主动推。"""
    return hashlib.sha1((text or "").encode("utf-8", "ignore")).hexdigest()

def _truncate(s, limit):
    """按【整行】截断（不切断一条数据、不切坏 UTF-8），并注明被省略。"""
    s = s or ""
    if limit <= 0 or len(s.encode("utf-8")) <= limit:
        return s
    out, used = [], 0
    for line in s.split("\n"):
        need = len(line.encode("utf-8")) + 1
        if used + need > limit:
            break                     # 这一行放不下就停，绝不留半行
        out.append(line)
        used += need
    body = "\n".join(out).rstrip()
    if not body:                      # 连第一行都超限：退化为按字节安全切
        body = s.encode("utf-8")[:limit].decode("utf-8", "ignore").rstrip()
    return body + "\n…（监控内容过长已省略，发「监控 <词>」可缩小范围）"

def monitor_label(text):
    """监控推送图文混排时用的文字标签：返回「【来源监控信息如下】」。

    **只匹配首行**：每个栏目的标题都在首行（「希图斯（地球平原）」「🔄 赏金轮换」
    「💎 瓦奇娅」…），而正文里会内嵌「赏金 · …」这类跨栏目行——若按全文匹配，
    平原栏目会被正文里的「赏金」误标成「赏金」，监控全部时好几条全叫赏金、
    看着像重复。只认首行，每个栏目就能拿到自己的标签。

    规则按 st._MONITOR_LABEL_RULES 顺序（更具体的来源在前），命中第一个即返回；
    一个都不命中返回通用「【监控信息如下】」。纯关键字匹配，不动任何渲染，原图不变。
    """
    text = text or ""
    head = text.split("\n", 1)[0]
    low = head.lower()
    matched = None
    for keys, source in st._MONITOR_LABEL_RULES:
        for k in keys:
            if k and k.lower() in low:
                matched = source
                break
        if matched:
            break
    if not matched:
        # 兜底：直接拿 TYPES 里的栏目规范名去匹配首行（长的优先，避免「赏金」
        # 抢了「赏金轮换」）。这样以后 TYPES 新增栏目、忘了补规则表时，也不会
        # 掉进通用标签——本次「突击 / 仲裁」显示成通用标签就是这个坑。
        for name in st._TYPE_NAMES_LONGEST_FIRST:
            if name and name in head:
                matched = name
                break
    if not matched:
        return "【监控信息如下】"
    # 平原昼夜 = 多个区域拼接而成的组合视图：首行只会落成第一个区域，
    # 整段出现 ≥2 个区域标题时归为「平原昼夜」，避免和各区域单栏目撞名。
    if matched in st._REGION_LABELS:
        hits = sum(1 for r in st._REGION_LABELS if r in text)
        if hits >= 2:
            return "【平原昼夜监控信息如下】"
    return "【%s监控信息如下】" % matched

def _push_worthy(t, state):
    """该栏目这一轮值不值得进周期推送（只挡「没有实质新信息」的形态）。

    目前只管商人：用户 2026-12-11 反馈——商人离场后周期推送仍发一条「x 后抵达」，
    商人刚 active 但商品接口还没回填时又发一条「已在某地」空壳，等于在真正的
    「到场 + 商品」之前多刷两条。规矩改为：只有【已到场且拿到商品】才推；
    离场倒计时 / 空壳一律不推。用户主动问「商人」时仍由 worldstate 如实回答，
    不受这里影响（这里只作用于周期推送的拆分入口）。
    """
    if t == "voidtrader":
        vt = (state or {}).get("voidTrader") or {}
        return bool(vt.get("active")) and bool(vt.get("inventory"))
    return True


def _parts_of(state, types, key=None):
    """按栏目拆分格式化结果，便于附带时精确剔除重复栏目（顺序按 TYPES 展示序）。

    key：会话键；提供时 fissures / steel 会应用该会话的维度过滤。
    带 _push_worthy 门槛：没有实质信息的栏目不进周期推送（见 _push_worthy）。
    """
    out = []
    for t in ws.TYPES:
        if t not in types:
            continue
        if not _push_worthy(t, state):
            continue
        txt = _col_text(state, t, key)
        if txt:
            out.append((t, txt))
    return out

def _pick(p, covered):
    """从暂存记录里挑出本次要附带的内容（剔除已被本次查询覆盖的栏目）。"""
    parts = p.get("parts")
    if parts:
        keep = [(t, x) for t, x in parts if not (covered and t in set(covered))]
        if not keep:
            return ""
        return "\n\n".join(x for _, x in keep)
    # 兼容没有 parts 的旧结构（例如测试直接塞进来的）
    have = set(p.get("types") or ())
    if covered and have and have <= set(covered):
        return ""
    return p.get("text") or ""

NO_MATCH_MARK = "过滤后当前无匹配"   # worldstate._fmt_fissure_list 过滤后 0 条的占位文案

def is_no_match(s):
    """判断栏目文本是否为「过滤后无匹配」占位（监控推送层据此静默跳过）。

    用户 2026-11-25 拍板：条目到期时推「都已结束」那条可以发，但数据源刷新
    清掉过期条目后「按「xxx」过滤后当前无匹配」那条不该发——它不是新信息，
    只是旧条目消失的副作用。用户主动查询时仍由 worldstate 如实回这句，不受影响。
    参数：s —— 栏目格式化文本，可为空。返回：bool。副作用：无。
    """
    return bool(s) and NO_MATCH_MARK in s

def stable_sig(text):
    """【周期推送专用】剔除倒计时后再签名。

    卡片里每条都带「剩余：5分30秒」，用原文签名的话每 10 秒都变，
    「内容不变不重发」这道闸形同虚设，实际会每 5 分钟固定刷一条。
    把时长串换成 <T> 后，只有条目增删 / 奖励变化 / 状态变化才会触发推送。
    """
    return _sig(st._DURATION.sub("<T>", text or ""))

# 各数据源表示「本条结束时刻」的字段名（大小写不敏感）。只收结束类：
# start / activation 是开始时刻，拿它当到期会提前误催，不能进来。
_EXPIRY_FIELD_NAMES = ("expiry", "expires", "expire", "end", "ends",
                       "endtime", "expireat", "until")
# 合法时间戳下限（2001-09-09）：挡住 progress=30、count=1 这类小数字被当时间。
_MIN_EPOCH = 1e9


def _expiry_of(mapping):
    """从一条记录里取「结束时刻」（epoch 秒）。

    参数：mapping —— 单条记录 dict。
    返回：float 时刻；该记录没有任何结束类字段、或字段不是时间戳（字符串 /
          小数字）时返回 None。
    副作用：无。
    """
    for k, v in mapping.items():
        if not isinstance(k, str) or k.lower() not in _EXPIRY_FIELD_NAMES:
            continue
        if isinstance(v, bool):          # bool 是 int 子类，先挡掉
            continue
        if isinstance(v, (int, float)) and float(v) >= _MIN_EPOCH:
            return float(v)
    return None


def _expiries_from(value):
    """从 state 里某个栏目的原始值中抽所有「结束时刻」（epoch 秒）。

    结构多样（单 dict / dict 套 dict / dict 套 list / list of dict），统一兜底；
    字段名兼容 expiry / expires / end / until 等（见 _EXPIRY_FIELD_NAMES），
    所以「只有结束日期、没有 expiry 字段」的栏目也能判到期。
    参数：value —— state 里该栏目的原始值。
    返回：时刻列表（可能为空 = 该栏目确实没有任何结束时间，如入侵 / 新闻）。
    副作用：无。
    """
    out = []
    if isinstance(value, dict):
        e = _expiry_of(value)
        if e:
            out.append(e)
        for v in value.values():
            if isinstance(v, dict):
                e2 = _expiry_of(v)
                if e2:
                    out.append(e2)
            elif isinstance(v, list):
                for it in v:
                    if isinstance(it, dict):
                        e3 = _expiry_of(it)
                        if e3:
                            out.append(e3)
    elif isinstance(value, list):
        for it in value:
            if isinstance(it, dict):
                e = _expiry_of(it)
                if e:
                    out.append(e)
    return out

