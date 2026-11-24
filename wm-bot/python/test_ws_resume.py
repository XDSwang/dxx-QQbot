"""网关恢复唤醒推送线程（解冻即恢复推送）的离线单元测试。
不联网、不依赖真实世界状态：mock ws 与世界状态，只验证唤醒/节流/判断逻辑。"""
import os
import sys
import threading
import time
import unittest
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import ws_monitor
import worldstate as ws
from qbot.common import monitor_state as st
from qbot.flows import monitor_push_flow as push_flow


class TestNotifyGatewayResumed(unittest.TestCase):
    """notify_gateway_resumed：置位 _resume 信号 + 节流防频繁重连刷屏。"""

    def setUp(self):
        self._old_last = list(st._last_resume_handled)
        self._old_gap = st.RESUME_MIN_GAP
        st._last_resume_handled[0] = 0.0
        st.RESUME_MIN_GAP = 60.0
        st._resume.clear()

    def tearDown(self):
        st._last_resume_handled[:] = self._old_last
        st.RESUME_MIN_GAP = self._old_gap
        st._resume.clear()

    def test_first_resume_sets_signal(self):
        self.assertTrue(ws_monitor.notify_gateway_resumed(now=1000.0))
        self.assertTrue(st._resume.is_set())

    def test_too_soon_is_throttled(self):
        ws_monitor.notify_gateway_resumed(now=1000.0)
        st._resume.clear()
        # 30 秒后再次恢复：小于 60 秒节流阈值，应被忽略、不置位
        self.assertFalse(ws_monitor.notify_gateway_resumed(now=1030.0))
        self.assertFalse(st._resume.is_set())

    def test_after_gap_resumes_again(self):
        ws_monitor.notify_gateway_resumed(now=1000.0)
        st._resume.clear()
        # 61 秒后：超过节流阈值，应重新置位
        self.assertTrue(ws_monitor.notify_gateway_resumed(now=1061.0))
        self.assertTrue(st._resume.is_set())


class TestWaitForAny(unittest.TestCase):
    """_wait_for_any：到期 / 订阅变更 / 网关恢复 任一信号都能提前唤醒。"""

    def setUp(self):
        st._resume.clear()
        st._wake.clear()
        st._stop.clear()
        self._old_poll = st._RESUME_POLL
        st._RESUME_POLL = 0.05  # 测试加速

    def tearDown(self):
        st._RESUME_POLL = self._old_poll
        st._resume.clear()
        st._wake.clear()
        st._stop.clear()

    def test_resume_signal_breaks_long_wait(self):
        # 计划睡 100 秒，但 0.2 秒后置 _resume —— 应立即返回，不等满 100 秒
        result = {}

        def setter():
            time.sleep(0.2)
            st._resume.set()

        t = threading.Thread(target=setter, daemon=True)
        t.start()
        start = time.monotonic()
        ws_monitor._wait_for_any(100.0)
        elapsed = time.monotonic() - start
        t.join(timeout=1)
        self.assertTrue(st._resume.is_set())
        self.assertLess(elapsed, 2.0, "网关恢复信号应提前打断长睡，而不是等满 100 秒")

    def test_wake_signal_breaks_long_wait(self):
        def setter():
            time.sleep(0.2)
            st._wake.set()

        t = threading.Thread(target=setter, daemon=True)
        t.start()
        start = time.monotonic()
        ws_monitor._wait_for_any(100.0)
        elapsed = time.monotonic() - start
        t.join(timeout=1)
        self.assertTrue(st._wake.is_set())
        self.assertLess(elapsed, 2.0)

    def test_timeout_returns_on_its_own(self):
        start = time.monotonic()
        ws_monitor._wait_for_any(0.3)
        elapsed = time.monotonic() - start
        self.assertGreaterEqual(elapsed, 0.25, "无信号时应等到超时")

    def test_stop_signal_returns_immediately(self):
        st._stop.set()
        start = time.monotonic()
        ws_monitor._wait_for_any(100.0)
        elapsed = time.monotonic() - start
        self.assertLess(elapsed, 0.5, "停止信号应立即返回")


class TestResumeRecheck(unittest.TestCase):
    """_resume_recheck：状态为空安全跳过；正常状态按订阅推送一轮。"""

    def test_empty_state_skips(self):
        with patch.object(ws, "ensure_fresh", return_value=None):
            self.assertEqual(ws_monitor._resume_recheck(1), 0)

    def test_calls_push_once_when_state_ok(self):
        with patch.object(ws, "ensure_fresh", return_value={"alerts": []}), \
                patch.object(push_flow, "push_once", return_value=2) as po:
            self.assertEqual(ws_monitor._resume_recheck(2), 2)
            po.assert_called_once_with()

    def test_exception_is_swallowed(self):
        with patch.object(ws, "ensure_fresh",
                          side_effect=RuntimeError("boom")):
            self.assertEqual(ws_monitor._resume_recheck(3), 0)


class TestMonitorModuleImports(unittest.TestCase):
    """防回归（11-21）：ws_monitor 拆四层时曾漏 import os/time/Path/config，
    函数体内 NameError 被 except 吞掉→测试全绿但真机指令报错、数据不写盘。
    dis 的 LOAD_GLOBAL 检查不依赖是否走到该分支，能静态抓出所有未定义全局引用。"""

    def test_all_monitor_modules_have_resolvable_globals(self):
        import builtins
        import dis
        from pathlib import Path as _Path

        qbot_root = _Path(__file__).resolve().parent / "qbot"
        missing = []
        for py in sorted(qbot_root.rglob("monitor_*.py")):
            mod_name = "qbot." + ".".join(
                py.relative_to(qbot_root).with_suffix("").parts)
            mod = __import__(mod_name, fromlist=["*"])
            g = vars(mod)
            for name, obj in list(g.items()):
                if not (hasattr(obj, "__code__")
                        and getattr(obj, "__module__", None) == mod_name):
                    continue
                for ins in dis.get_instructions(obj):
                    if (ins.opname == "LOAD_GLOBAL" and ins.argval
                            and ins.argval not in g
                            and not hasattr(builtins, ins.argval)):
                        missing.append("%s.%s -> %s"
                                       % (mod_name, name, ins.argval))
        self.assertEqual(missing, [],
                         "监控模块存在未定义全局引用（拆分漏 import）: %s"
                         % missing)

    def test_shared_aliases_not_shadowed_by_locals(self):
        """防回归（11-22）：_push_loop 里 `st = ws.ensure_fresh()` 把模块别名
        st 变成局部变量 → 函数开头 `st._stop` 抛 UnboundLocalError，推送线程
        一启动就崩。LOAD_GLOBAL 扫描抓不到（此时 st 是 LOAD_FAST/STORE_FAST）。
        这里检查：被 import 为模块别名的名字不得在同函数内被赋值成局部变量。"""
        import dis
        from pathlib import Path as _Path

        qbot_root = _Path(__file__).resolve().parent / "qbot"
        # 各 monitor 模块顶部的 `import X as alias` 别名即共享别名
        aliases = {"st", "config", "ws", "query", "send", "mlog"}
        shadowed = []
        for py in sorted(qbot_root.rglob("monitor_*.py")):
            mod_name = "qbot." + ".".join(
                py.relative_to(qbot_root).with_suffix("").parts)
            mod = __import__(mod_name, fromlist=["*"])
            module_aliases = {a for a in aliases if a in vars(mod)}
            if not module_aliases:
                continue
            g = vars(mod)
            for name, obj in list(g.items()):
                if not (hasattr(obj, "__code__")
                        and getattr(obj, "__module__", None) == mod_name):
                    continue
                stored = {ins.argval for ins in dis.get_instructions(obj)
                          if ins.opname in ("STORE_FAST", "STORE_DEREF")}
                for a in stored & module_aliases:
                    shadowed.append("%s.%s 把别名 %s 赋值成局部变量"
                                    % (mod_name, name, a))
        self.assertEqual(shadowed, [],
                         "共享模块别名被同名局部变量遮蔽（UnboundLocalError 风险）: %s"
                         % shadowed)


if __name__ == "__main__":
    unittest.main()
