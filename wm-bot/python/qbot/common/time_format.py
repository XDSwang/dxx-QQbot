"""耗时与墙钟的格式化能力（公共能力层）。

参数进返回值出、无状态：动作层（写流程日志）与组合层（回复阶段打点）共用同一套
格式，保证用户端消息与服务端日志的秒数口径完全一致。

内容来源：2026-11-21 重构时从 qq_official.py 原样搬移，行为不变。
"""

import time

def format_latency_seconds(elapsed):
    """动作：把耗时数值格式化成「X.X 秒」这一统一单位文本。

    参数：
      elapsed：耗时秒数；负数按 0 处理
    返回：带「秒」单位的字符串，用户端消息与服务端流程日志共用同一格式。
    副作用：无，纯计算，便于测试。
    """
    return "%.1f 秒" % max(0.0, float(elapsed))


def format_wall_clock(epoch_seconds=None):
    """动作：把墙钟秒格式化成完整日期时刻（毫秒），供流程日志写真实开始时间。

    参数：
      epoch_seconds：time.time() 秒数；None 表示取当前时刻。
    返回：本地时区的「YYYY-MM-DD HH:MM:SS.mmm」文本。
    副作用：无，纯格式化，便于测试。
    """
    now = time.time() if epoch_seconds is None else float(epoch_seconds)
    return "%s.%03d" % (
        time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
        int((now % 1.0) * 1000))
