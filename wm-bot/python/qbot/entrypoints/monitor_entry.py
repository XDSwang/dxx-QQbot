"""运行入口层：监控推送的装配入口（只做注册与调用，不写业务细节）。

应用装配发生在 qq_common / qq_bot 调用 ws_monitor.set_sender(fn) 时；
本模块提供显式入口供外部按需启动推送线程。
内容来源：2026-11-21 重构。
"""
from ..flows import monitor_push_flow as push_flow


def ensure_push_thread():
    """入口：按 flows 组合启动后台推送线程（幂等，由组合层判定）。"""
    return push_flow._ensure_push_thread()
