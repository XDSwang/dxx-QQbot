"""写流程日志与链路记录（动作层）。

每条日志写完立即 flush：手机被冻结 / 断电时也不丢已写内容。
本模块保存「当天是否已归档」这类自身状态，不保存调用方状态。

⭐异常规范代码 | 用户：dxx | 日期：2026-11-09 | 违反：通用规范 1.3（流程日志按日期滚动生成多份） |
原因：用户明确要求按天保留、可设保留天数；非临时实现，同按 1.4 锁进本组函数 |
隔离：仅本组函数内，归档命名 / 日期判定 / 清理都由统一入口提供，不扩散到业务代码。

内容来源：2026-11-21 重构时从 qq_official.py 原样搬移，行为不变。
"""

import os
import threading
import time

import rescue_line

from ..common import log_store, time_format

_LOG_PATH = os.path.join(log_store.LOG_DIR, "bot_flow.log")


_flow_log_lock = threading.Lock()


_flow_log_day = None


TRACE_LOG_PATH = os.path.join(log_store.LOG_DIR, "selfcheck_trace.log")


TRACE_STAGES = ("收到", "组装", "已发送", "连接", "静默")


TRACE_LOG_PREFIX = "selfcheck_trace-"


_trace_log_day = None


def _flow_log_rotate(now):
    """跨天归档 + 超期清理；每次 flog 调用，同一天只做一次目录扫描。"""
    global _flow_log_day
    today = log_store.flow_log_day(now)
    with _flow_log_lock:
        if _flow_log_day == today:
            return today
        os.makedirs(log_store.LOG_DIR, exist_ok=True)
        if os.path.isfile(_LOG_PATH):
            old_day = log_store.flow_log_day(os.path.getmtime(_LOG_PATH))
            if old_day != today:
                log_store._flow_log_archive(
                    _LOG_PATH, os.path.join(log_store.LOG_DIR, log_store.flow_log_archive_name(old_day)))
        log_store.flow_log_prune(log_store.LOG_DIR, today, log_store.flow_log_keep_days())
        _flow_log_day = today
    return today


def flog(msg, now=None):
    """写流程日志：当天追加、跨天归档；每条写完立即 flush，程序被冻结也不丢。"""
    try:
        now = time.time() if now is None else now
        _flow_log_rotate(now)
        with open(_LOG_PATH, "a", encoding="utf-8") as f:
            f.write("%s %s\n" % (time.strftime("%H:%M:%S", time.localtime(now)), msg))
            f.flush()
    except Exception:
        pass


def life(thread, event, **kv):
    """动作：写一条【线程生命周期】日志，固定「线程= / 事件=」+ key=value。

    用途：手机断电/Doze 冻结时，事后看 bot_flow.log 就能一眼分清是
      「网关接收线程断了（连事件都没收到）」还是「回复线程卡住/没发出」，
      以及「断线空窗有多久」——不用再靠猜。
    参数：thread 线程名（网关接收 / 回复 / 推送）；event 事件名（启动/会话建立/
      会话结束/重连等待/收到事件/入队/开始处理/已发送/静默/退出/异常）；
      kv 该事件的证据字段。返回：无。副作用：追加一行流程日志。
    """
    parts = " ".join("%s=%s" % (k, v) for k, v in sorted(kv.items()))
    flog("[LIFE] 线程=%s 事件=%s%s" % (thread, event,
                                     (" | " + parts) if parts else ""))


def _trace_log_rotate(now):
    """链路日志跨天归档 + 超期清理：与 bot_flow 同参数、同命名规则，只换前缀。"""
    global _trace_log_day
    today = log_store.flow_log_day(now)
    with _flow_log_lock:
        if _trace_log_day == today:
            return today
        directory = os.path.dirname(TRACE_LOG_PATH)
        os.makedirs(directory, exist_ok=True)
        if os.path.isfile(TRACE_LOG_PATH):
            old_day = log_store.flow_log_day(os.path.getmtime(TRACE_LOG_PATH))
            if old_day != today:
                log_store._flow_log_archive(TRACE_LOG_PATH, os.path.join(
                    directory, log_store.flow_log_archive_name(old_day, TRACE_LOG_PREFIX)))
        log_store.flow_log_prune(directory, today, log_store.flow_log_keep_days(), TRACE_LOG_PREFIX)
        _trace_log_day = today
    return today


def trace_chain(stage, detail, raw=None):
    """链路记录，逐条追加、立刻刷盘；异常静默返回 False，绝不卡住消息主流程。

    raw 是「代码层原样、未被客户端渲染处理」的完整内容（图片链接原样、不截断、
    不做展示层替换），单独成块写出，方便整段复制出来验证链接与拼接。
    """
    if stage not in TRACE_STAGES:
        return False
    head = "%s | %s | %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), stage, detail)
    if raw is not None:
        head += "---- 完整内容（代码层原样，未渲染）----\n" \
                + str(raw) + "\n---- 完整内容结束 ----\n"
    try:
        _trace_log_rotate(time.time())
    except Exception:
        pass                       # 归档失败也要照常写当天记录，绝不丢链路证据
    try:
        with open(TRACE_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(head)
            f.flush()
            os.fsync(f.fileno())
        return True
    except Exception:
        return False


def log_reply_latency(elapsed, way, client_seconds=None, source=None):
    """动作：把「收到 → 送达」的真实耗时追加一条流程日志（单位秒）。

    参数：
      elapsed：本次回复的真实耗时（秒），与用户端显示同源（均来自
        compute_reply_latency），保证两边对照一致；负数按 0 处理
      way：实际送达的通道名，写进日志便于区分图片 / 文本
      client_seconds：用户端消息里显示的秒数；None 表示这条回复没带注记
      source：计时基准（server-ts / local-wall / local-mono），便于事后判断
        这条秒数是按服务端时间戳还是本地时钟算的
    返回：无。
    副作用：向流程日志追加一行；写日志失败由 flog 自己吞掉。
    """
    elapsed = max(0.0, float(elapsed))
    shown = ("" if client_seconds is None
             else " 用户端显示 " + time_format.format_latency_seconds(client_seconds))
    src = (" 基准=%s" % source) if source else ""
    flog("响应耗时 %s 通道=%s%s%s"
         % (time_format.format_latency_seconds(elapsed), way, shown, src))


rescue_line.bind_logger(flog, life)
