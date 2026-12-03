# -*- coding: utf-8 -*-
"""群权限检测 + 低频栏目提醒 + 「群」参数防回归测试。

背景（2026-12-03）：
- 用户要在「更新间隔≥3天」的低频栏目（商人 / 瓦奇娅 / 电波等）推送正文后，
  对本群未开「获取群聊信息范围」权限的情况附一条开启指引，每次都加；
- 已开权限的群、天天更新的栏目（裂缝 / 警报 / 仲裁）不加；
- 指令末尾带「群」字：本次回复不 @ 发起人，且若是监控指令，其后续推送也不 @。
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import worldstate as ws
from qbot.actions import group_permission_actions as gp


class TestSlowColumns(unittest.TestCase):
    """「间隔≥3天」栏目清单：低频加提醒，高频不加。"""

    def test_slow_types_covered(self):
        for key in ("voidtrader", "varzia", "nightwave", "bountyrot",
                    "tenet", "coda", "upgrades", "outpost", "construction"):
            with self.subTest(key=key):
                self.assertIn(key, gp.SLOW_COLUMNS)

    def test_fast_types_excluded(self):
        for key in ("fissures", "steel", "railjack", "alerts", "arbitration",
                    "sortie", "invasions", "daily", "cycles"):
            with self.subTest(key=key):
                self.assertNotIn(key, gp.SLOW_COLUMNS)

    def test_is_slow_column(self):
        self.assertTrue(gp.is_slow_column("voidtrader"))
        self.assertFalse(gp.is_slow_column("fissures"))


class TestPermissionInference(unittest.TestCase):
    """按入站事件推断权限：非@的全量消息=已开，只有@=未开。"""

    def setUp(self):
        self._snap = dict(gp._permissions)
        gp._permissions.clear()

    def tearDown(self):
        gp._permissions.clear()
        gp._permissions.update(self._snap)

    def test_full_message_event_marks_open(self):
        gp.record_event("group", "G1", "GROUP_MESSAGE_CREATE", at_me=False)
        self.assertTrue(gp.is_open("group", "G1"))

    def test_at_event_marks_closed(self):
        gp.record_event("group", "G1", "GROUP_AT_MESSAGE_CREATE", at_me=True)
        self.assertFalse(gp.is_open("group", "G1"))

    def test_full_event_with_at_bot_still_open(self):
        """开了全量的群里 @机器人 也走 GROUP_MESSAGE_CREATE，仍算已开。"""
        gp.record_event("group", "G1", "GROUP_MESSAGE_CREATE", at_me=True)
        self.assertTrue(gp.is_open("group", "G1"))

    def test_unknown_defaults_closed(self):
        self.assertFalse(gp.is_open("group", "G-unknown"))

    def test_check_command_marks_open_explicitly(self):
        gp.mark_checked("group", "G1", True)
        self.assertTrue(gp.is_open("group", "G1"))
        gp.mark_checked("group", "G1", False)
        self.assertFalse(gp.is_open("group", "G1"))


class TestNeedReminder(unittest.TestCase):
    """提醒判定：只给低频栏目 + 未开权限的群。"""

    def setUp(self):
        self._snap = dict(gp._permissions)
        gp._permissions.clear()

    def tearDown(self):
        gp._permissions.clear()
        gp._permissions.update(self._snap)

    def test_slow_and_closed_needs_reminder(self):
        gp.mark_checked("group", "G1", False)
        self.assertTrue(gp.need_reminder("group", "G1", "voidtrader"))

    def test_slow_but_open_skips(self):
        gp.mark_checked("group", "G1", True)
        self.assertFalse(gp.need_reminder("group", "G1", "voidtrader"))

    def test_fast_and_closed_skips(self):
        gp.mark_checked("group", "G1", False)
        self.assertFalse(gp.need_reminder("group", "G1", "fissures"))

    def test_reminder_text_has_guidance(self):
        txt = gp.PERMISSION_REMINDER
        self.assertIn("群聊信息", txt)
        self.assertIn("@", txt)


class TestNoAtParam(unittest.TestCase):
    """「群」参数：解析置位 + 订阅标记 + 推送 @ 过滤。"""

    def test_parse_group_suffix(self):
        cmd = ws.parse_ws_command("监控 商人 群")
        self.assertEqual(cmd.get("action"), "monitor")
        self.assertIn("voidtrader", cmd.get("types") or [])
        self.assertTrue(cmd.get("no_at"))

    def test_parse_without_group_suffix(self):
        cmd = ws.parse_ws_command("监控 商人")
        self.assertFalse(cmd.get("no_at"))

    def test_parse_query_group_suffix(self):
        cmd = ws.parse_ws_command("仲裁 群")
        self.assertEqual(cmd.get("action"), "query")
        self.assertTrue(cmd.get("no_at"))

    def test_noat_subscription_blocks_push_at(self):
        from qbot.common import monitor_state as st
        from qbot.actions import monitor_query_actions as query
        snap = {k: dict(v) for k, v in gp._no_at_subs.items()}
        gp._no_at_subs.clear()
        try:
            gp.mark_no_at("group", "G1", {"voidtrader"}, "U1")
            # 订阅者 U1 标记不@后，at_users_for 的过滤结果应为空
            self.assertEqual(
                gp.filter_at_users("group", "G1", "voidtrader", ["U1", "U2"]),
                ["U2"],
            )
            self.assertEqual(
                gp.filter_at_users("group", "G1", "fissures", ["U1", "U2"]),
                ["U1", "U2"],
            )
        finally:
            gp._no_at_subs.clear()
            gp._no_at_subs.update(snap)


if __name__ == "__main__":
    unittest.main()
