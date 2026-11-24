#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""qq_official.py — QQ 官方后端的兼容入口（保留原模块路径）。

实现已按 code-style 三层规范拆到 qbot/ 包下：
  - qbot/common/      公共能力层（格式化 / 参数 / 日志目录）
  - qbot/actions/     动作层（最小动作：日志、心跳、REST、回复判定、网关判定）
  - qbot/flows/       组合层（OfficialBot 会话编排、启动装配）
  - qbot/entrypoints/ 入口层（只做装配与调用）

本文件只做符号转发，保持外部 `import qq_official` / `python qq_official.py`
的既有用法不变。真正的实现见上述各层模块。

拆分说明：跨层引用统一写成「模块.attr」形式（例：log_actions.flog(...)），
因此每个被测符号只有【属主模块】一个 patch 落点，测试不会出现「改了补丁
但生产代码没走这条路径」的假绿。

内容来源：2026-11-21 重构。
"""
import os
import sys
import threading

import qq_common

from qbot.actions import (
    gateway_actions,
    heartbeat_actions,
    log_actions,
    reply_actions,
    rest_actions,
)
from qbot.common import gateway_config, log_store, time_format
from qbot.flows import official_flow
from qbot.flows.official_flow import OfficialBot

# 供测试 patch 的模块级对象（与生产代码用的是同一个模块对象，改属性即生效）。
qq_markdown = official_flow.qq_markdown

# ---- 公共能力层 ----
FLOW_LOG_KEEP_DAYS = log_store.FLOW_LOG_KEEP_DAYS
FLOW_LOG_KEEP_KEY = log_store.FLOW_LOG_KEEP_KEY
FLOW_LOG_PREFIX = log_store.FLOW_LOG_PREFIX
FLOW_LOG_SUFFIX = log_store.FLOW_LOG_SUFFIX
LOG_DIR = log_store.LOG_DIR
_flow_log_archive = log_store._flow_log_archive
flow_log_archive_name = log_store.flow_log_archive_name
flow_log_archived_day = log_store.flow_log_archived_day
flow_log_cutoff = log_store.flow_log_cutoff
flow_log_day = log_store.flow_log_day
flow_log_keep_days = log_store.flow_log_keep_days
flow_log_prune = log_store.flow_log_prune
project_log_dir = log_store.project_log_dir

format_latency_seconds = time_format.format_latency_seconds
format_wall_clock = time_format.format_wall_clock

GATEWAY_HB_MIN_GAP = gateway_config.GATEWAY_HB_MIN_GAP
GATEWAY_HEARTBEAT_GRACE = gateway_config.GATEWAY_HEARTBEAT_GRACE
GATEWAY_IDLE_FACTOR = gateway_config.GATEWAY_IDLE_FACTOR
GATEWAY_PROOF_SECONDS = gateway_config.GATEWAY_PROOF_SECONDS
GATEWAY_SESSION_MAX_SECONDS = gateway_config.GATEWAY_SESSION_MAX_SECONDS
GATEWAY_STALE_FACTOR = gateway_config.GATEWAY_STALE_FACTOR
REPLY_LATENCY_MAX_SECONDS = gateway_config.REPLY_LATENCY_MAX_SECONDS
REPLY_RESUME_MAX_SECONDS = gateway_config.REPLY_RESUME_MAX_SECONDS
REPLY_SLA_SECONDS = gateway_config.REPLY_SLA_SECONDS
REPLY_TEXT_RESERVE_SECONDS = gateway_config.REPLY_TEXT_RESERVE_SECONDS
REPLY_CARD_MIN_UPLOAD_SECONDS = gateway_config.REPLY_CARD_MIN_UPLOAD_SECONDS

# ---- 动作层 ----
_LOG_PATH = log_actions._LOG_PATH
_flow_log_day_ = log_actions.flow_log_day if hasattr(log_actions, "flow_log_day") else None
_flow_log_lock = log_actions._flow_log_lock
_flow_log_day = log_actions._flow_log_day
TRACE_LOG_PATH = log_actions.TRACE_LOG_PATH
TRACE_LOG_PREFIX = log_actions.TRACE_LOG_PREFIX
TRACE_STAGES = log_actions.TRACE_STAGES
_trace_log_day = log_actions._trace_log_day
flog = log_actions.flog
life = log_actions.life
log_reply_latency = log_actions.log_reply_latency
trace_chain = log_actions.trace_chain

ALIVE_COMMAND = heartbeat_actions.ALIVE_COMMAND
ALIVE_FILE_KEY = heartbeat_actions.ALIVE_FILE_KEY
ALIVE_FILE_NAME = heartbeat_actions.ALIVE_FILE_NAME
ALIVE_HEARTBEAT_SECONDS = heartbeat_actions.ALIVE_HEARTBEAT_SECONDS
ALIVE_HOST = heartbeat_actions.ALIVE_HOST
ALIVE_PORT = heartbeat_actions.ALIVE_PORT
ALIVE_TIMEOUT_SECONDS = heartbeat_actions.ALIVE_TIMEOUT_SECONDS
alive_file_path = heartbeat_actions.alive_file_path
notify_app_alive = heartbeat_actions.notify_app_alive
start_alive_heartbeat = heartbeat_actions.start_alive_heartbeat
write_alive_heartbeat = heartbeat_actions.write_alive_heartbeat

DEFAULT_API_BASE = rest_actions.DEFAULT_API_BASE
DEFAULT_INTENTS = rest_actions.DEFAULT_INTENTS
TOKEN_URL = rest_actions.TOKEN_URL
TokenManager = rest_actions.TokenManager
_ImageSendResult = rest_actions._ImageSendResult
_api_get = rest_actions._api_get
_api_post = rest_actions._api_post
send_image = rest_actions.send_image
send_message = rest_actions.send_message
upload_image = rest_actions.upload_image

_BOT_MENTION_RE = reply_actions._BOT_MENTION_RE
_MENTION_RE = reply_actions._MENTION_RE
_is_at_bot = reply_actions._is_at_bot
_mk_raw = reply_actions._mk_raw
_mention_hits_bot = reply_actions._mention_hits_bot
_parse_event_epoch = reply_actions._parse_event_epoch
_sender_ids = reply_actions._sender_ids
_text_mentions_bot = reply_actions._text_mentions_bot
build_connection_status_note = reply_actions.build_connection_status_note
compute_reply_latency = reply_actions.compute_reply_latency
mixed_message_enabled = reply_actions.mixed_message_enabled
reply_at_tag = reply_actions.reply_at_tag
strip_mention = reply_actions.strip_mention

build_resume_payload = gateway_actions.build_resume_payload
can_resume = gateway_actions.can_resume
event_age_seconds = gateway_actions.event_age_seconds
gateway_is_stale = gateway_actions.gateway_is_stale
heartbeat_overdue = gateway_actions.heartbeat_overdue
replay_is_stale = gateway_actions.replay_is_stale
session_expired = gateway_actions.session_expired

# ---- 组合层 ----
# 状态对象按引用转发（列表是共享的），避免兼容入口与属主模块各持一份。
_active_fail_at = official_flow._active_fail_at


def main():
    """启动官方 QQ 机器人（真正的装配与调用在组合层）。"""
    from qbot.entrypoints.official_entry import main as entry_main
    entry_main()


if __name__ == "__main__":
    main()
