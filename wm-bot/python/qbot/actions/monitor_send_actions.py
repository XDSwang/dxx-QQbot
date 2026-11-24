"""动作层：主动发送与失败退避探针。

内容来源：2026-11-21 从 ws_monitor.py 机械搬迁，函数体逻辑未改。
"""

import hashlib
import inspect
import time

from ..common import monitor_state as st, monitor_config as config, monitor_log as mlog


def _probe_allowed(key, now=None):
    """本会话此刻是否允许尝试主动发送（全局强制退避 + 本会话退避都过了才行）。"""
    now = time.time() if now is None else now
    return now >= st._next_probe and now >= st._probe_until.get(tuple(key), 0.0)

def _send_one(ch, tid, text, at_user=None):
    """调后端 sender 发一条：能给就把发起人全 @ 上，后端不支持就退回三参。

    at_user 允许单个号或号列表（群里多人开监控时逐个 @）。
    """
    if at_user and _sender_takes_at():
        return st._sender(ch, tid, text, at_user)
    return st._sender(ch, tid, text)

def _sender_takes_at():
    """sender 是否支持 at_user 第四参。

    官方机器人主动消息不能 @ 人，注入的 sender 只有三个参数；OneBot 的可以。
    缓存一次（subscribe.set_sender 时复位），别每条推送都反射一遍。
    """
    if st._sender_at[0] is None:
        try:
            params = inspect.signature(st._sender).parameters.values()
            st._sender_at[0] = any(p.kind is p.VAR_POSITIONAL or p.name == "at_user"
                                for p in params)
        except (TypeError, ValueError):
            st._sender_at[0] = False
    return st._sender_at[0]

def _note_probe(ok, key=None):
    """记录主动通道的探测结果：通了就每轮都发，不通则退避 5 分钟再试。

    官方机器人未开通主动消息配额时，每次都会返回 40034105；如果每 10 秒空打一次，
    长期跑等于持续骚扰接口。退避后权限一开通，最多 5 分钟内自动恢复。

    退避按【会话】记账（key=(channel,target_id)）：某个群没开主动消息，
    只该停它自己，不能把私聊 / 其它群的推送一起拖住 5 分钟。
    """
    if key is None:
        st._next_probe = 0.0 if ok else time.time() + st.PROBE_GAP
        return
    if ok:
        st._probe_until.pop(tuple(key), None)
    else:
        st._probe_until[tuple(key)] = time.time() + st.PROBE_GAP

