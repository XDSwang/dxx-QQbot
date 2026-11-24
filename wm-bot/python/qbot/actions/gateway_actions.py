"""网关会话健康判定与断线补发构造（动作层）。

纯判定 + 纯构造：参数进返回值出、不持有状态；只服务 QQ 官方后端这一个业务，
因此留在执行层，不进公共层。

内容来源：2026-11-21 重构时从 common/qq_pure.py 原样搬移，行为不变。
"""

import datetime

from ..common import gateway_config

def gateway_is_stale(last_frame_at, last_ack_at, now, interval, factor):
    """参数进返回值出：连续 factor 个心跳周期没收到任何帧 / ACK 即判假死。

    还没收到过任何帧（时间戳为 0）时不判死，避免刚连上就被误杀。
    """
    last = max(float(last_frame_at or 0.0), float(last_ack_at or 0.0))
    return last > 0 and (now - last) > float(interval) * float(factor)


def heartbeat_overdue(last_hb_at, now, interval, grace=gateway_config.GATEWAY_HEARTBEAT_GRACE):
    """参数进返回值出：本次会话的心跳链是否已超时没发出 op1。

    last_hb_at 是最近一次「成功发出」心跳的时间；Hello 时会先写入会话起点，
    所以刚连上不会被误判。重连后若 Timer 仍不工作，读循环收到任意帧即可据此
    补发并重建心跳链，不再出现「连上 READY、零心跳、60s 被踢」的静默死链。
    """
    return float(last_hb_at) > 0 \
        and (now - float(last_hb_at)) > float(interval) + float(grace)


def event_age_seconds(timestamp_text, now_wall):
    """动作：算一条网关事件从产生到现在过了多少秒。

    参数：
      timestamp_text：事件 d.timestamp，ISO8601 字符串或秒 / 毫秒 epoch 数字
      now_wall：当前 time.time()
    返回：年龄秒数（float，时钟回拨按 0 算）；时间戳缺失或无法解析时返回 None。
    副作用：无，纯计算，便于测试。
    """
    if timestamp_text is None or str(timestamp_text).strip() == "":
        return None
    try:
        text = str(timestamp_text).strip()
        if text.replace(".", "", 1).isdigit():
            value = float(text)
            if value > 1e11:          # 毫秒级 epoch
                value /= 1000.0
            return max(0.0, float(now_wall) - value)
        parsed = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
        return max(0.0, float(now_wall) - parsed.timestamp())
    except (ValueError, TypeError, OverflowError):
        return None


def replay_is_stale(age_seconds, max_age=gateway_config.REPLY_RESUME_MAX_SECONDS):
    """动作：判断补发事件是否已经过了用户还愿意等的时限。

    参数：
      age_seconds：event_age_seconds 的结果，None 表示时间未知
      max_age：允许的最大年龄（秒），缺省用 REPLY_RESUME_MAX_SECONDS
    返回：bool；时间未知时返回 False，宁可回复也不误杀。
    副作用：无，纯判断，便于测试。
    """
    if age_seconds is None:
        return False
    return float(age_seconds) > float(max_age)


def can_resume(session_id, seq, ended_at, now_wall,
               window=gateway_config.REPLY_RESUME_MAX_SECONDS):
    """动作：判断本次重连能否用 op6 Resume 补发断线期间的事件。

    参数：
      session_id：上次 READY 下发的会话 ID，空串表示没建立过会话
      seq：上次已处理事件的最新序列号 s，None 表示还没有事件
      ended_at：上次会话结束的 time.time()，0 表示没有上一会话
      now_wall：当前 time.time()
      window：允许的断线时长上限（秒）
    返回：bool；会话信息齐全且断线未超窗口才为 True。
    副作用：无，纯判断，便于测试。
    """
    if not session_id or seq is None or not ended_at:
        return False
    gap = float(now_wall) - float(ended_at)
    return 0.0 <= gap <= float(window)


def build_resume_payload(token, session_id, seq):
    """动作：构造 op6 Resume 的 payload，只构造不发送。

    参数：
      token：当前 access_token（不带 QQBot 前缀）
      session_id：上次 READY 的会话 ID
      seq：上次已处理事件的最新 s
    返回：可直接 json.dumps 的 dict。
    副作用：无，纯构造，便于测试。
    """
    return {"op": 6, "d": {"token": "QQBot %s" % token,
                           "session_id": str(session_id), "seq": seq}}


def session_expired(started_at, now, max_seconds):
    """会话是否到期需要软重连；max_seconds<=0 表示该机制已关闭。"""
    return float(max_seconds) > 0 and float(started_at) > 0 \
        and (now - float(started_at)) > float(max_seconds)
