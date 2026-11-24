"""公共能力层：配置读取叶子（参数进返回值出，无隐藏状态）。

内容来源：2026-11-21 从 ws_monitor.py 机械搬迁，函数体逻辑未改。
"""

import os
from pathlib import Path

import worldstate as ws

from . import monitor_state as st


def push_interval():
    """拆分推送时相邻两条消息之间的间隔（秒），避免一次性连发被官方频控。

    设 0 关闭间隔。默认 0.6 秒。
    """
    return st._num("WS_PUSH_INTERVAL", 0.6)

def auto_priority_enabled():
    """启动时是否对白名单群自动注册主推监控。默认关，不擅自往群里发消息。"""
    return st._on("WS_AUTO_PRIORITY", False)

def attach_ttl():
    return st._num("WS_ATTACH_TTL", 1800)

def switch_file():
    raw = os.environ.get("WS_SWITCH_FILE")
    return Path(raw) if raw else st.DEFAULT_SWITCH_FILE

def active_min_gap():
    """周期主动推送最小间隔（秒）。内容变化才推，但倒计时之类的字段会频繁变，
    所以再加一道下限，避免撞官方 20 qpm / 每群每天 1000 条的频控。"""
    return st._num("WS_ACTIVE_MIN_GAP", 300)

def attach_enabled():
    """是否允许把暂存的监控内容随查询回复带出（默认开）。"""
    v = (os.environ.get("WS_ATTACH_ON_QUERY") or "1").strip().lower()
    return v not in ("0", "false", "no", "off", "none", "null", "")

def attach_gap():
    return st._num("WS_ATTACH_GAP", 20)

def priority_min_gap():
    """主推防抖间隔（秒）。新条目立刻推，但同一波刷新别连发好几条。"""
    return st._num("WS_PRIORITY_MIN_GAP", 60)

def sub_file():
    raw = os.environ.get("WS_SUB_FILE")
    return Path(raw) if raw else st.DEFAULT_SUB_FILE

def attach_max_bytes():
    return int(st._num("WS_ATTACH_MAX_BYTES", 2000))

def priority_skip_in_full():
    """周期全量推送是否剔除主推栏目（避免同一条警报被推两遍）。"""
    return st._on("WS_PRIORITY_SKIP_IN_FULL", True)

def push_split_max():
    """周期全量推送【按栏目拆分】后，单轮推送最多发几条独立消息（防「全部」刷屏）。

    默认 10：监控「全部」(约 18 个栏目) 时，单轮最多发 10 条，超出的最不紧急栏目
    本轮不发、等下轮内容变化再补。配合「按栏目独立去重」，稳态下通常只发 1~3 条
    （仅变化的栏目），这个上限只在「刚开启监控 / 大量栏目同时变化」时兜底。
    """
    return int(st._num("WS_PUSH_SPLIT_MAX", 10))

def priority_types():
    """主推栏目（按 TYPES 展示序）。可写英文键或中文别名，逗号分隔；写 off = 关掉主推。"""
    raw = os.environ.get("WS_PRIORITY_TYPES")
    if raw is None or not raw.strip():
        raw = st.PRIORITY_DEFAULT
    if raw.strip().lower() in ("off", "none", "null", "0", "false", "no"):
        return []
    wanted = []
    for x in raw.replace("，", ",").split(","):
        x = x.strip().lower()
        if not x:
            continue
        k = ws.KEYWORDS.get(x, x)
        if k in ws.TYPES and k not in wanted:
            wanted.append(k)
    return [t for t in ws.TYPES if t in wanted]

def at_file():
    raw = os.environ.get("WS_AT_FILE")
    return Path(raw) if raw else st.DEFAULT_AT_FILE

def filter_file():
    raw = os.environ.get("WS_FILTER_FILE")
    return Path(raw) if raw else st.DEFAULT_FILTER_FILE

