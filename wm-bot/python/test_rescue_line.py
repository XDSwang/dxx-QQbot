#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""rescue_line.py 救援专线的单元测试（从 test_rescue_line.py 拆出，11-20 隔离）。

mock 掉本机 socket / 时间 / 日志，不联网、不真发亮屏指令。
"""
import os
import sys
import time
import unittest
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import rescue_line


class _FakeRescueBot:
    """救援复查用的假网关实例：只带复查要读的两个会话时间戳。"""

    def __init__(self, started_at, ended_at=0.0):
        self._session_started_at = started_at
        self._session_ended_at = ended_at


class TestRescueVerify(unittest.TestCase):
    """救援后30秒复查：靠会话时间戳判定是否又断，判定写成可 grep 日志。"""

    BASE = 1000.0

    def setUp(self):
        os.environ.pop("WM_QQ_RESCUE_VERIFY", None)

    def tearDown(self):
        os.environ.pop("WM_QQ_RESCUE_VERIFY", None)

    def _run_verify(self, bot):
        """跑一次复查，返回 (relapsed, life 调用参数)；mock 掉等待与写日志。"""
        with patch.object(rescue_line.time, "sleep"), \
                patch.object(rescue_line.time, "time", return_value=self.BASE + 30), \
                patch.object(rescue_line, "life") as life_mock, \
                patch.object(rescue_line, "flog"):
            relapsed = rescue_line.verify_rescue_result(bot, self.BASE, 262.0)
        return relapsed, life_mock.call_args

    def test_session_stable_verdict_is_stable(self):
        # 会话起始仍是基线、没有更晚的结束时刻 => 判定稳住
        relapsed, call = self._run_verify(_FakeRescueBot(self.BASE))
        self.assertFalse(relapsed)
        self.assertIn("稳住", call.kwargs["判定"])

    def test_session_restarted_verdict_is_relapsed(self):
        # 会话起始晚于基线 => 期间重建过会话 => 判定又断线
        relapsed, call = self._run_verify(_FakeRescueBot(self.BASE + 45))
        self.assertTrue(relapsed)
        self.assertIn("未稳住", call.kwargs["判定"])

    def test_session_ended_after_baseline_verdict_is_relapsed(self):
        # 会话结束时刻晚于基线 => 期间断过 => 判定又断线
        relapsed, call = self._run_verify(_FakeRescueBot(self.BASE, ended_at=self.BASE + 20))
        self.assertTrue(relapsed)
        self.assertEqual(call.kwargs["会话结束"], "是")

    def test_switch_off_skips_verify(self):
        os.environ["WM_QQ_RESCUE_VERIFY"] = "0"
        with patch.object(rescue_line.time, "sleep") as sleeper, \
                patch.object(rescue_line, "life") as life_mock:
            result = rescue_line.verify_rescue_result(_FakeRescueBot(self.BASE), self.BASE, 262.0)
        sleeper.assert_not_called()
        life_mock.assert_not_called()
        self.assertIsNone(result)

    def test_rescue_only_verifies_when_sent(self):
        # 救援未送达（冷却期/开关关）时不复查；送达后才复查
        bot = _FakeRescueBot(self.BASE)
        with patch.object(rescue_line, "request_screen_rescue", return_value=False), \
                patch.object(rescue_line, "verify_rescue_result") as verify:
            rescue_line.rescue_and_verify(bot, self.BASE, 262.0)
        verify.assert_not_called()

        with patch.object(rescue_line, "request_screen_rescue", return_value=True), \
                patch.object(rescue_line, "verify_rescue_result") as verify:
            rescue_line.rescue_and_verify(bot, self.BASE, 262.0)
        verify.assert_called_once_with(bot, self.BASE, 262.0)


class TestSendRescueOnce(unittest.TestCase):
    """救援动作：先发亮屏、再发上滑解锁两条；第二条失败不影响第一条成功判定。"""

    class _FakeSock(object):
        def __init__(self, replies):
            self.replies = list(replies)
            self.sent = []

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def sendall(self, data):
            self.sent.append(data.decode("utf-8"))

        def recv(self, size):
            return self.replies.pop(0).encode("utf-8")

    def test_sends_wake_then_swipe(self):
        # 两条指令各用一次连接：亮屏 WAKE + 上滑 SWIPE，均回执 OK。
        socks = [self._FakeSock(["OK wake"]), self._FakeSock(["OK swipe"])]
        with patch.object(rescue_line.socket, "create_connection", side_effect=socks) as conn, \
                patch.object(rescue_line.time, "sleep"), \
                patch.object(rescue_line, "flog"):
            ok = rescue_line.send_rescue_once(262.0)
        self.assertTrue(ok)
        self.assertEqual(conn.call_count, 2)
        first = socks[0].sent[0]
        second = socks[1].sent[0]
        self.assertTrue(first.endswith(" " + rescue_line.RESCUE_COMMAND + "\n"))
        self.assertTrue(second.endswith(" " + rescue_line.RESCUE_UNLOCK_COMMAND + "\n"))

    def test_sends_custom_second_command_when_requested(self):
        # 补发指定第二条指令：App 侧 LAUNCH 已移除，这里验证"显式传什么就发什么"的通用行为。
        socks = [self._FakeSock(["OK wake"]), self._FakeSock(["OK unlock"])]
        relay = rescue_line.RESCUE_UNLOCK_COMMAND
        with patch.object(rescue_line.socket, "create_connection", side_effect=socks) as conn, \
                patch.object(rescue_line.time, "sleep"), \
                patch.object(rescue_line, "flog"):
            ok = rescue_line.send_rescue_once(262.0, unlock_command=relay)
        self.assertTrue(ok)
        self.assertEqual(conn.call_count, 2)
        self.assertTrue(socks[0].sent[0].endswith(" " + rescue_line.RESCUE_COMMAND + "\n"))
        self.assertTrue(socks[1].sent[0].endswith(" " + relay + "\n"))

    def test_first_connection_fail_returns_false(self):
        # 第一条亮屏连接失败 → 返回 False，不发第二条。
        with patch.object(rescue_line.socket, "create_connection",
                          side_effect=OSError("down")), \
                patch.object(rescue_line, "flog"):
            ok = rescue_line.send_rescue_once(262.0)
        self.assertFalse(ok)

    def test_second_connection_fail_still_true(self):
        # 上滑那条失败 → 亮屏已成功，仍返回 True（尽力而为）。
        socks = [self._FakeSock(["OK wake"])]
        with patch.object(rescue_line.socket, "create_connection",
                          side_effect=[socks[0], OSError("down")]), \
                patch.object(rescue_line.time, "sleep"), \
                patch.object(rescue_line, "flog"):
            ok = rescue_line.send_rescue_once(262.0)
        self.assertTrue(ok)


class TestRescueRelayLoop(unittest.TestCase):
    """补发循环：未稳住→推进基线→补发→再复查，直到稳住/开关关/连接失败。"""

    BASE = 1000.0

    def setUp(self):
        os.environ.pop("WM_QQ_RESCUE", None)
        rescue_line._rescue_loop_running[0] = False

    def tearDown(self):
        os.environ.pop("WM_QQ_RESCUE", None)
        rescue_line._rescue_loop_running[0] = False

    def _run_loop(self, verify_side_effect, send_return=True, flag_return=True):
        """跑补发循环，返回 (verify 调用基线列表, send 次数, life 调用列表)。"""
        bot = _FakeRescueBot(self.BASE)
        baselines = []

        def fake_verify(client, baseline, gap):
            baselines.append(baseline)
            return verify_side_effect(client, len(baselines))

        with patch.object(rescue_line, "request_screen_rescue", return_value=True), \
                patch.object(rescue_line, "verify_rescue_result", side_effect=fake_verify) as verify, \
                patch.object(rescue_line, "send_rescue_once", return_value=send_return) as send, \
                patch.object(rescue_line.bot_config, "flag", return_value=flag_return), \
                patch.object(rescue_line.time, "sleep"), \
                patch.object(rescue_line, "life") as life_mock, \
                patch.object(rescue_line, "flog"):
            rescue_line.rescue_and_verify(bot, self.BASE, 262.0)
        life_calls = []
        for c in life_mock.call_args_list:
            record = dict(c.kwargs)
            if len(c.args) >= 2:
                record["事件"] = c.args[1]
            life_calls.append(record)
        return baselines, send.call_count, life_calls, verify.call_count

    def test_no_relay_when_stable_first_check(self):
        # 首轮复查即稳住 → 不补发
        baselines, send_count, life_calls, verify_count = self._run_loop(lambda bot, n: False)
        self.assertEqual(send_count, 0)
        self.assertEqual(verify_count, 1)
        self.assertIn("稳住", life_calls[-1]["判定"])

    def test_relay_once_then_stable(self):
        # 第一次未稳住、第二次稳住 → 补发一次后停
        baselines, send_count, life_calls, verify_count = self._run_loop(
            lambda bot, n: True if n == 1 else False)
        self.assertEqual(send_count, 1)
        self.assertEqual(verify_count, 2)
        relay_calls = [c for c in life_calls if c.get("事件") == "救援补发"]
        self.assertEqual(len(relay_calls), 1)
        self.assertEqual(relay_calls[0]["轮次"], 1)
        self.assertEqual(relay_calls[0]["判定"], "已发送")

    def test_baseline_advances_after_relapse(self):
        # 复查期间会话又重建：下一轮基线必须推进到最新会话时刻，否则永远判未稳住
        def fake_verify(bot, n):
            if n == 1:
                bot._session_started_at = self.BASE + 45
                return True
            return False

        baselines, send_count, life_calls, verify_count = self._run_loop(fake_verify)
        self.assertEqual(baselines, [self.BASE, self.BASE + 45])
        self.assertEqual(send_count, 1)

    def test_verify_exception_stops_relay(self):
        # 复查返回 None（异常/复查开关关）→ 停止补发
        baselines, send_count, life_calls, verify_count = self._run_loop(lambda bot, n: None)
        self.assertEqual(send_count, 0)
        self.assertIn("复查异常停止", life_calls[-1]["判定"])

    def test_switch_off_stops_relay(self):
        # 未稳住但救援总开关关闭 → 停止补发
        baselines, send_count, life_calls, verify_count = self._run_loop(
            lambda bot, n: True, flag_return=False)
        self.assertEqual(send_count, 0)
        self.assertIn("救援开关关闭停止", life_calls[-1]["判定"])

    def test_send_failure_stops_relay(self):
        # 补发指令连接失败 → 停止，不再进入下一轮复查
        baselines, send_count, life_calls, verify_count = self._run_loop(
            lambda bot, n: True, send_return=False)
        self.assertEqual(send_count, 1)
        self.assertEqual(verify_count, 1)
        self.assertIn("连接失败停止", life_calls[-1]["判定"])

    def test_relay_uses_unlock_command(self):
        # 未稳住→补发第二条必须是 UNLOCK 上滑解锁（LAUNCH 已移除），首发也 UNLOCK。
        bot = _FakeRescueBot(self.BASE)
        with patch.object(rescue_line, "request_screen_rescue", return_value=True) as request, \
                patch.object(rescue_line, "verify_rescue_result", side_effect=[True, False]), \
                patch.object(rescue_line, "send_rescue_once", return_value=True) as send, \
                patch.object(rescue_line.bot_config, "flag", return_value=True), \
                patch.object(rescue_line.time, "sleep"), \
                patch.object(rescue_line, "life"), \
                patch.object(rescue_line, "flog"):
            rescue_line.rescue_and_verify(bot, self.BASE, 262.0)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(send.call_args.kwargs.get("unlock_command"),
                         rescue_line.RESCUE_UNLOCK_COMMAND)

    def test_first_send_not_delivered_skips_loop(self):
        # 首发未送达（冷却期/开关关）→ 整段循环不执行
        with patch.object(rescue_line, "request_screen_rescue", return_value=False), \
                patch.object(rescue_line, "verify_rescue_result") as verify, \
                patch.object(rescue_line, "send_rescue_once") as send, \
                patch.object(rescue_line, "flog"):
            rescue_line.rescue_and_verify(_FakeRescueBot(self.BASE), self.BASE, 262.0)
        verify.assert_not_called()
        send.assert_not_called()

    def test_exceed_one_minute_writes_failure_log(self):
        # 一直判未稳住，累计超过 RESCUE_MAX_SECONDS → 写「救援不行」日志并停止
        clock = [self.BASE]

        def fake_time():
            clock[0] += 20  # 每轮推进20秒，累计超时后触发
            return clock[0]

        with patch.object(rescue_line, "request_screen_rescue", return_value=True), \
                patch.object(rescue_line, "verify_rescue_result", return_value=True), \
                patch.object(rescue_line, "send_rescue_once", return_value=True), \
                patch.object(rescue_line.bot_config, "flag", return_value=True), \
                patch.object(rescue_line.time, "time", side_effect=fake_time), \
                patch.object(rescue_line.time, "sleep"), \
                patch.object(rescue_line, "life") as life_mock, \
                patch.object(rescue_line, "flog"):
            rescue_line.rescue_and_verify(_FakeRescueBot(self.BASE), self.BASE, 262.0)
        records = []
        for c in life_mock.call_args_list:
            record = dict(c.kwargs)
            if len(c.args) >= 2:
                record["事件"] = c.args[1]
            records.append(record)
        failures = [r for r in records if r.get("事件") == "救援不行"]
        self.assertEqual(len(failures), 1)
        self.assertIn("超过%d秒仍未稳住" % rescue_line.RESCUE_MAX_SECONDS,
                      failures[0]["判定"])
        self.assertIn("持续秒", failures[0])
        # 救援专线不含任何发群符号（结构保证：隔离后发群不属于本线）
        self.assertFalse(hasattr(rescue_line, "broadcast_to_groups"))

    def test_reentrant_call_skipped(self):
        # 已有循环在跑 → 跳过新触发，避免并发狂点
        rescue_line._rescue_loop_running[0] = True
        with patch.object(rescue_line, "request_screen_rescue") as request, \
                patch.object(rescue_line, "flog"):
            rescue_line.rescue_and_verify(_FakeRescueBot(self.BASE), self.BASE, 262.0)
        request.assert_not_called()

    def test_need_notice_false_when_stable(self):
        # 复查稳住 → need_notice=False（不发群）
        with patch.object(rescue_line, "request_screen_rescue", return_value=True), \
                patch.object(rescue_line, "verify_rescue_result", return_value=False), \
                patch.object(rescue_line, "life"), patch.object(rescue_line, "flog"):
            result = rescue_line.rescue_and_verify(_FakeRescueBot(self.BASE), self.BASE, 262.0)
        self.assertIs(result, False)

    def test_need_notice_true_when_timeout(self):
        # 救援超时失败 → need_notice=True（发群）
        clock = [self.BASE]

        def fake_time():
            clock[0] += 20
            return clock[0]

        with patch.object(rescue_line, "request_screen_rescue", return_value=True), \
                patch.object(rescue_line, "verify_rescue_result", return_value=True), \
                patch.object(rescue_line, "send_rescue_once", return_value=True), \
                patch.object(rescue_line.bot_config, "flag", return_value=True), \
                patch.object(rescue_line.time, "time", side_effect=fake_time), \
                patch.object(rescue_line.time, "sleep"), \
                patch.object(rescue_line, "life"), patch.object(rescue_line, "flog"):
            result = rescue_line.rescue_and_verify(_FakeRescueBot(self.BASE), self.BASE, 262.0)
        self.assertIs(result, True)

    def test_need_notice_false_when_already_running(self):
        # 已有循环在跑 → need_notice=False（不发群，避免重复）
        rescue_line._rescue_loop_running[0] = True
        with patch.object(rescue_line, "flog"):
            result = rescue_line.rescue_and_verify(_FakeRescueBot(self.BASE), self.BASE, 262.0)
        self.assertIs(result, False)


class TestRescueOnlyNoNotice(unittest.TestCase):
    """11-20 最终：断线只自救、不主动发群；状态改挂指令回复。"""

    BASE = 1000.0

    def test_only_rescue_runs_no_notice(self):
        # 重连后只做救援：救援专线里没有主动发群符号，只调 rescue_and_verify
        self.assertFalse(hasattr(rescue_line, "send_offline_notice"))
        with patch.object(rescue_line, "rescue_and_verify") as verify, \
                patch.object(rescue_line, "flog"):
            rescue_line.rescue_then_offline_notice(None, self.BASE, 262.0,
                                                  "APP", "SEC", "https://x")
        verify.assert_called_once_with(None, self.BASE, 262.0)

    def test_rescue_exception_not_propagated(self):
        # 救援内部异常 → 只记日志、不外抛
        with patch.object(rescue_line, "rescue_and_verify",
                          side_effect=RuntimeError("boom")), \
                patch.object(rescue_line, "flog"):
            rescue_line.rescue_then_offline_notice(None, self.BASE, 25.0,
                                                  "APP", "SEC", "https://x")

class TestRescueMasterSwitch(unittest.TestCase):
    """11-20 隔离断线救援：总开关默认关，rescue_is_enabled 只读该开关。"""

    def test_rescue_disabled_by_default(self):
        self.assertFalse(rescue_line.RESCUE_ENABLED)

    def test_rescue_is_enabled_reads_constant(self):
        with patch.object(rescue_line, "RESCUE_ENABLED", True):
            self.assertTrue(rescue_line.rescue_is_enabled())
        with patch.object(rescue_line, "RESCUE_ENABLED", False):
            self.assertFalse(rescue_line.rescue_is_enabled())

