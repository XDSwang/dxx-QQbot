"""公共能力层：监控共享状态与常量（模块级对象，供各层以 st.xxx 访问）。

内容来源：2026-11-21 从 ws_monitor.py 机械搬迁，函数体逻辑未改。
"""

import os
import re
import threading
from pathlib import Path

import worldstate as ws


def _num(name, default):
    try:
        return float(os.environ.get(name) or default)
    except (TypeError, ValueError):
        return float(default)

HERE = Path(__file__).resolve().parent.parent.parent  # qbot/common -> python 根

DEFAULT_SWITCH_FILE = HERE / "data" / "ws_switches.json"

LAST_SENT_FILE = HERE / "data" / "ws_last_sent.json"   # 按栏目去重记录（落盘，防重启重发）

SEEN_PRIORITY_FILE = HERE / "data" / "ws_seen_priority.json"  # 主推基线（落盘，重启后仍能识别「新增」）

DEFAULT_FILTER_FILE = HERE / "data" / "ws_filters.json"  # 裂缝维度过滤（落盘，重启后恢复）

DEFAULT_AT_FILE = HERE / "data" / "ws_at_users.json"     # 谁发的监控指令（推送时 @ 他）

DEFAULT_SUB_FILE = HERE / "data" / "ws_subs.json"        # 成员级订阅：谁开了哪些栏目

_sender = None                       # 由 QQ 后端注入：sender(channel, target_id, text[, at_user]) -> bool

_monitors = {}                       # (channel, target_id) -> set(types)

_subs = {}                           # (channel, target_id) -> {type: set(uid)}  成员级订阅

_at_users = {}                       # (channel, target_id) -> 发起监控的用户号（推送时 @ 他）

_fissure_filters = {}                # (channel, target_id) -> {栏目键: [token...]}

_switches = {}                       # (channel, target_id) -> {type: bool}  聊天指令设的开关

_pending = {}                        # (channel, target_id) -> {"text":str,"at":float,"fails":int}

_attached_at = {}                    # (channel, target_id) -> 上次随查询附带的时刻

_last_sent = {}                      # (channel, target_id) -> {类型键: (该栏目内容签名, 主动推送成功时刻)}

_seen_priority = {}                  # (channel, target_id) -> {type: set(条目键)}  主推基线

_seen_saved = [""]                   # 主推基线最近一次落盘的原文（内容没变就不重写）

_priority_sent_at = {}               # (channel, target_id) -> 上次主推成功时刻

_next_probe = 0.0                    # 全局强制退避（通道级；set_sender / 开关事件可清）

_probe_until = {}                    # (channel, target_id) -> 下次允许尝试时刻

_lock = threading.RLock()

_push_thread = None

_stop = threading.Event()

_wake = threading.Event()

_resume = threading.Event()

RESUME_MIN_GAP = float(os.environ.get("WM_WS_RESUME_MIN_GAP") or 60)

_last_resume_handled = [0.0]

_query_depth = [0]

PROBE_GAP = 300.0                    # 主动通道不通时，每 5 分钟才再试一次（别空打接口）

PRIORITY_DEFAULT = ""

_DURATION = re.compile(r"(?:\d+(?:天|小时|分|秒)){1,4}")

WS_EXPIRY_WAKE_CAP = _num("WS_EXPIRY_WAKE_CAP", 1800)   # 单次 sleep 安全上限（秒），防只有长到期条目时睡几天

WS_SETTLE_INTERVAL = _num("WS_SETTLE_INTERVAL", 30)     # 条目数未稳时复查间隔（秒）

WS_SETTLE_MAX_RETRIES = int(_num("WS_SETTLE_MAX_RETRIES", 4))  # 复查上限，防数量永远不回基线时死循环

# 到期必达：条目已过换新时刻、缓存却还是旧数据时，每分钟主动拉一次，直到换新。
WS_UPDATE_WAIT_SECONDS = _num("WS_UPDATE_WAIT_SECONDS", 60)    # 到期未换新时的重试间隔（秒）

WS_UPDATE_WAIT_MAX = int(_num("WS_UPDATE_WAIT_MAX", 30))       # 单栏目最多催更次数（防数据源故障时无限拉）

# 判「整批过期」的容差：到点后给数据源留几秒换新，避免刚到点就催、催到的是同一批。
WS_UPDATE_GRACE = _num("WS_UPDATE_GRACE", 30)

# 结构性没有结束时间的栏目（入侵只有进度、新闻只有正文，实测数据源不给他们任何时间字段）。
# 这类栏目没有「到点」概念，靠内容变化推送；订阅了它们时按这个周期醒来查一次内容，
# 默认 5 分钟（远大于同域名 3~5 秒节流，不会打接口）。
WS_NO_EXPIRY_POLL_SECONDS = _num("WS_NO_EXPIRY_POLL_SECONDS", 300)

_overdue_since = {}   # 栏目键 -> 首次发现「已过期但缓存没换新」的时刻

_overdue_tries = {}   # 栏目键 -> 已主动催更次数（换新后清零）

_STATE_EXPIRY_KEYS = {
    "alerts": "alerts", "events": "events", "fissures": "fissures",
    "steel": "steelPath", "railjack": "fissures",
    "sortie": "sortie", "arbitration": "arbitration",
    "invasions": "invasions", "nightwave": "nightwave", "voidtrader": "voidtrader",
    "daily": "dailyDeals", "varzia": "varzia", "tenet": "tenet", "coda": "coda",
    "bounty": "bounties", "bountyrot": "bounties", "circuit": "circuit",
    "cycles": "cycles", "cetus": "cycles", "vallis": "cycles",
    "cambion": "cycles", "duviri": "cycles", "zariman": "cycles",
    "upgrades": "upgrades", "news": "news",
    "outpost": "outpost", "syndicate": "syndicate", "construction": "construction",
}

def _on(name, default):
    v = (os.environ.get(name) or "").strip().lower()
    if not v:
        v = str(default).lower()
    return v not in ("0", "false", "no", "off", "none", "null", "")

_sender_at = [None]      # 缓存的探测结果：sender 是否收第四参 at_user

_MONITOR_LABEL_RULES = [
    # —— 具体来源优先 ——
    (("赏金轮换", "bountyrot"), "赏金轮换"),
    (("赏金", "悬赏", "bounty"), "赏金"),
    (("瓦奇娅", "varzia", "原初"), "瓦奇娅"),
    (("虚空商人", "baro", "白老头"), "商人"),
    (("信条武器", "信条", "tenet"), "信条武器"),
    (("终幕武器", "终幕", "coda"), "终幕武器"),
    (("九重天", "railjack", "empyrean"), "九重天"),
    (("钢铁裂缝", "steel"), "钢铁裂缝"),
    (("裂缝", "裂隙", "fissure"), "裂缝"),
    (("后纪中断", "中断", "强袭", "assault"), "中断"),
    (("突击", "sortie"), "突击"),
    (("仲裁", "arbitration", "arbi"), "仲裁"),
    # —— 平原各区域：每个区域独立标签（否则正文里内嵌的「赏金 ·」行会让
    #    平原栏目全被误标成「赏金」，监控全部时看起来一堆重复）——
    (("希图斯", "cetus"), "希图斯"),
    (("奥布山谷", "vallis", "山谷"), "奥布山谷"),
    (("魔胎之境", "cambion"), "魔胎之境"),
    (("双衍王境", "duviri", "王境"), "双衍王境"),
    # 回廊排在「双衍王境」之后：双衍王境块正文里内嵌了回廊明细，
    # 但标签只看首行，所以互不干扰；回廊独立推送时才落到这条。
    (("无尽回廊", "回廊", "灵化", "incarnon"), "回廊"),
    (("扎里曼", "zariman"), "扎里曼"),
    (("平原", "昼夜", "cycle"), "平原昼夜"),
    # —— 其余 ——
    (("地图", "星图"), "地图"),
    (("警报", "alert"), "警报"),
    (("活动", "event"), "活动"),
    (("入侵", "invasion"), "入侵"),
    (("虚空风暴", "虚空军团", "void"), "虚空风暴"),
    (("午夜电波", "电波", "nightwave", "夜波"), "电波"),
    (("Darvo", "特惠", "deal"), "特惠"),
    (("全局加成", "加成", "双倍"), "加成"),
    (("信使前哨", "outpost", "信使"), "信使前哨"),
    (("集团任务", "syndicate", "集团"), "集团任务"),
    (("建造进度", "construction", "建造"), "建造进度"),
    (("新闻", "news"), "新闻"),
]

_REGION_LABELS = ("希图斯", "奥布山谷", "魔胎之境", "双衍王境", "扎里曼")

_TYPE_NAMES_LONGEST_FIRST = tuple(sorted(
    {v[0] for v in ws.TYPES.values() if v and v[0]}, key=len, reverse=True))

_RESUME_POLL = 1.0

