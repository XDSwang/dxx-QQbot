"""公共能力层：流程 / 存活日志能力（参数进返回值出）。

内容来源：2026-11-21 从 ws_monitor.py 机械搬迁，函数体逻辑未改。
"""

import time

import wm


def _flog(msg):
    """写流程日志（复用 qq_official 注入到 wm.LOG_HOOK 的 flog）；未注入时静默。"""
    hook = getattr(wm, "LOG_HOOK", None)
    if hook:
        try:
            hook("WS " + str(msg))
        except Exception:
            pass

def _life(event, **kv):
    """动作：写一条【推送线程生命周期】日志，与 qq_official.life 同格式同前缀。

    不加 _flog 的 "WS " 前缀，保证 [LIFE] 开头的行能被统一 grep；事后看日志
    就能分清「推送线程有没有按期醒来 / 有没有真的发出」与网关接收线程的问题。
    """
    hook = getattr(wm, "LOG_HOOK", None)
    if hook:
        parts = " ".join("%s=%s" % (k, v) for k, v in sorted(kv.items()))
        try:
            hook("[LIFE] 线程=推送 事件=%s%s"
                 % (event, (" | " + parts) if parts else ""))
        except Exception:
            pass

