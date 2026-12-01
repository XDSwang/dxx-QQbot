"""世界状态监控推送——兼容薄入口。

实现已按四层拆分到 qbot/（common 状态/配置/文本/日志 · actions 存盘/查询/发送 ·
flows 推送组合/订阅组合 · entrypoints 装配）。本文件只做符号再导出，
保持外部 `import ws_monitor; ws_monitor.xxx(...)` 调用方式不变。
内容来源：2026-11-21 重构，行为不变。
"""

import worldstate as ws

from qbot.common import monitor_state as _st
from qbot.common import monitor_config as _cfg
from qbot.common import monitor_text as _text
from qbot.common import monitor_log as _mlog
from qbot.actions import monitor_store_actions as _store
from qbot.actions import monitor_query_actions as _query
from qbot.actions import monitor_send_actions as _send
from qbot.flows import monitor_push_flow as _push
from qbot.flows import monitor_subscribe_flow as _sub

set_sender = _sub.set_sender
start_monitor = _sub.start_monitor
stop_monitor = _sub.stop_monitor
set_switch = _sub.set_switch
auto_start_priority = _sub.auto_start_priority
notify_active_ready = _sub.notify_active_ready
notify_gateway_resumed = _sub.notify_gateway_resumed
load_switches = _sub.load_switches
load_filters = _sub.load_filters
load_at_users = _sub.load_at_users
load_subs = _sub.load_subs
restore_last_sent = _sub.restore_last_sent
restore_seen_priority = _sub.restore_seen_priority
pending_for = _query.pending_for
already_subscribed_types = _query.already_subscribed_types
switch_status_text = _query.switch_status_text
group_monitor_text = _query.group_monitor_text
my_monitor_text = _query.my_monitor_text
priority_types = _cfg.priority_types
priority_min_gap = _cfg.priority_min_gap
active_min_gap = _cfg.active_min_gap
push_once = _push.push_once
_resume_recheck = _push._resume_recheck
_wait_for_any = _push._wait_for_any
monitor_label = _text.monitor_label

RESUME_MIN_GAP = _st.RESUME_MIN_GAP
_RESUME_POLL = _st._RESUME_POLL
_last_resume_handled = _st._last_resume_handled
_resume = _st._resume
_wake = _st._wake
_stop = _st._stop

# 标量常量的重新赋值需在属主模块 st 上做；测试 patch 落点已迁至 st。
