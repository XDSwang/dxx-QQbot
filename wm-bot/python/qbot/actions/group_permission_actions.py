# -*- coding: utf-8 -*-
"""动作层：群「获取群聊信息范围」权限判定 / 低频栏目提醒 / 「群」参数订阅标记。

三件事各自独立，参数进返回值出：
  1. 权限状态：按入站事件推断 + 检测指令重判，落盘；
  2. 低频栏目：判定某栏目是否「更新间隔≥3天」，并给正文附提醒；
  3. 「群」参数：记下哪些订阅者本栏不要 @，推送时过滤掉。
"""

import json
import os
from pathlib import Path

import worldstate as ws

from ..common import monitor_state as st, monitor_log as mlog

HERE = Path(__file__).resolve().parent.parent.parent  # qbot/actions -> python 根

PERMISSION_FILE = HERE / "data" / "ws_group_permission.json"
NOAT_FILE = HERE / "data" / "ws_no_at.json"

# 更新间隔≥3天的栏目（商人 / 瓦奇娅 / 电波 / 赏金轮换 / 信条 / 终幕 /
# 全局加成 / 信使前哨 / 建造进度）。裂缝 / 警报 / 仲裁等天天刷新，不在此列。
SLOW_COLUMNS = frozenset((
    "voidtrader", "varzia", "nightwave", "bountyrot",
    "tenet", "coda", "upgrades", "outpost", "construction",
))

# 未开「获取群聊信息范围」时的提醒文案：告诉群主去哪开、开了有什么用。
PERMISSION_REMINDER = (
    "💡 本群尚未开启「获取群聊信息范围」：请在机器人设置里开启该权限，"
    "否则只有 @机器人 的消息能被收到，机器人也无法主动发言。"
)

_permissions = {}    # (channel, target_id) -> bool 是否已开权限
_no_at_subs = {}     # (channel, target_id) -> {type: set(uid)} 这些订阅者本栏推送不 @


def is_slow_column(ws_type):
    """栏目是否属于「更新间隔≥3天」的低频栏目。参数：ws_type 栏目键。返回 bool。"""
    return ws_type in SLOW_COLUMNS


def _session_key(channel, target_id):
    """把会话二元组压成落盘用的字符串键；参数 channel / target_id，返回 str。"""
    return "%s|%s" % (channel, str(target_id))


def record_event(channel, target_id, event, at_me=False):
    """按入站事件推断该会话权限并记入内存；返回判定结果 bool。

    参数：channel 通道 / target_id 会话 id / event 入站事件名 / at_me 是否 @ 了机器人。
    判据：收到 GROUP_MESSAGE_CREATE（全量事件，含 @机器人但走全量）即已开；
          只收到 GROUP_AT_MESSAGE_CREATE 说明没开。无副作用（不落盘，落盘由调用方触发）。
    """
    if channel != "group" or not target_id:
        return None
    opened = (event == "GROUP_MESSAGE_CREATE")
    _permissions[(channel, str(target_id))] = opened
    return opened


def mark_checked(channel, target_id, opened):
    """检测指令的结果覆盖写入权限状态（群主实测后主动重判）。参数 / 返回见下。

    参数：channel 通道 / target_id 会话 id / opened 是否已开权限（bool）。
    返回：写入的 bool。副作用：只改内存，落盘由 save_permissions 负责。
    """
    if not target_id:
        return bool(opened)
    _permissions[(channel, str(target_id))] = bool(opened)
    return bool(opened)


def is_open(channel, target_id):
    """该会话当前是否判定为已开权限；参数 channel / target_id，返回 bool。无记录按未开。"""
    return bool(_permissions.get((channel, str(target_id)), False))


def need_reminder(channel, target_id, ws_type):
    """该会话推这个栏目时是否要附权限提醒。参数为通道 / 会话 / 栏目键；返回 bool。

    条件：低频栏目 + 该会话未开权限 + 群会话；私聊与高频栏目一律不加。
    """
    return channel == "group" and is_slow_column(ws_type) and not is_open(channel, target_id)


def mark_no_at(channel, target_id, types, uid):
    """把某会话若干栏目记为「不 @ 指定订阅者」；返回写入的栏目列表。

    参数：channel 通道 / target_id 会话 id / types 栏目键集合 / uid 订阅者号。
    副作用：只改内存，落盘由 save_no_at 负责。
    """
    if not target_id or not uid:
        return []
    key = (channel, str(target_id))
    cols = _no_at_subs.setdefault(key, {})
    out = []
    for t in types:
        cols.setdefault(t, set()).add(str(uid))
        out.append(t)
    return out


def filter_at_users(channel, target_id, ws_type, uids):
    """按「群」参数标记过滤推送 @ 名单；参数 / 返回见下。无副作用。

    参数：channel 通道 / target_id 会话 id / ws_type 栏目键 / uids 待 @ 的用户号列表。
    返回：去掉本栏标记「不 @」的用户后剩下的列表（保持原顺序）。
    """
    if not target_id or not uids:
        return list(uids or [])
    blocked = _no_at_subs.get((channel, str(target_id)), {}).get(ws_type) or set()
    return [u for u in uids if u not in blocked]


def save_permissions():
    """原子落盘权限判定；返回是否成功。参数：无。磁盘不可写时降级为本次运行有效。"""
    try:
        payload = {"version": 1,
                   "sessions": {_session_key(ch, tid): bool(v)
                                for (ch, tid), v in _permissions.items()}}
        PERMISSION_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = PERMISSION_FILE.with_name(PERMISSION_FILE.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8")
        os.replace(str(tmp), str(PERMISSION_FILE))
        return True
    except Exception as e:
        mlog._flog("群权限落盘失败（忽略）: %s" % e)
        return False


def load_permissions():
    """启动恢复权限判定；返回恢复的会话数。参数：无。坏文件当空。"""
    data = {}
    try:
        obj = json.loads(PERMISSION_FILE.read_text(encoding="utf-8-sig"))
        for k, v in ((obj or {}).get("sessions") or {}).items():
            if isinstance(k, str) and "|" in k and isinstance(v, bool):
                ch, tid = k.split("|", 1)
                if ch in ("group", "private") and tid:
                    data[(ch, tid)] = v
    except Exception as e:
        mlog._flog("群权限恢复失败（忽略）: %s" % e)
    with st._lock:
        _permissions.clear()
        _permissions.update(data)
    return len(data)


def save_no_at():
    """原子落盘「群」参数订阅标记；返回是否成功。参数：无。"""
    try:
        payload = {"version": 1,
                   "sessions": {_session_key(ch, tid):
                                {t: sorted(us) for t, us in sorted(cols.items()) if us}
                                for (ch, tid), cols in _no_at_subs.items() if cols}}
        NOAT_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = NOAT_FILE.with_name(NOAT_FILE.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8")
        os.replace(str(tmp), str(NOAT_FILE))
        return True
    except Exception as e:
        mlog._flog("群参数订阅落盘失败（忽略）: %s" % e)
        return False


def load_no_at():
    """启动恢复「群」参数订阅标记；返回恢复的会话数。参数：无。坏文件当空。"""
    data = {}
    try:
        obj = json.loads(NOAT_FILE.read_text(encoding="utf-8-sig"))
        for k, cols in ((obj or {}).get("sessions") or {}).items():
            if isinstance(k, str) and "|" in k and isinstance(cols, dict):
                ch, tid = k.split("|", 1)
                if ch in ("group", "private") and tid:
                    got = {}
                    for t, us in cols.items():
                        if t in ws.TYPES and isinstance(us, list):
                            uids = {str(u) for u in us if u}
                            if uids:
                                got[t] = uids
                    if got:
                        data[(ch, tid)] = got
    except Exception as e:
        mlog._flog("群参数订阅恢复失败（忽略）: %s" % e)
    with st._lock:
        _no_at_subs.clear()
        _no_at_subs.update(data)
    return len(data)
