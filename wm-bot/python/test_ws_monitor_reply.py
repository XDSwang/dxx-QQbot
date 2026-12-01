# -*- coding: utf-8 -*-
"""监控回执防回归测试：栏目全名可当开关 / 重复订阅可识别。

背景（2026-12-01）：用户重复发「监控仲裁防御」，机器人仍回「已开始监控」，
无法区分首次与重复；另外「全局加成 / Darvo特惠」两个栏目照着推送标签打
开关指令会落到 help。本测试锁住两条行为。
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import worldstate as ws
from qbot.actions import monitor_query_actions as query
from qbot.common import monitor_state as st

KEY = ("group", "G1")


def _kind(cmd):
    """把解析结果压成可断言的稳定串：动作 + 参数。"""
    action = cmd.get("action")
    if action == "switch":
        return "switch:" + ",".join(
            "%s=%s" % (i["types"], i["on"]) for i in cmd["items"])
    if action == "monitor":
        return "monitor:" + ",".join(cmd.get("types") or [])
    return action or "?"


class TestAllColumnLabelsParse(unittest.TestCase):
    """TYPES 里每个栏目的中文标签，都必须能当开关指令的左词。"""

    def test_every_type_label_works_as_switch(self):
        for key, (label, _) in ws.TYPES.items():
            with self.subTest(label=label):
                self.assertEqual(
                    _kind(ws.parse_ws_command(label + "=开启")),
                    "switch:%s=True" % key,
                )

    def test_every_type_label_works_in_monitor(self):
        for key, (label, _) in ws.TYPES.items():
            with self.subTest(label=label):
                cmd = ws.parse_ws_command("监控" + label)
                self.assertEqual(cmd.get("action"), "monitor")
                self.assertIn(key, cmd.get("types") or [])


class TestAlreadySubscribed(unittest.TestCase):
    """判定本次指令的栏目里，哪些此前已经订阅过。"""

    def setUp(self):
        self._snap = {k: {t: set(u) for t, u in v.items()}
                      for k, v in st._subs.items()}
        self._sw_snap = {k: dict(v) for k, v in st._switches.items()}
        st._subs.clear()
        st._switches.clear()

    def tearDown(self):
        st._subs.clear()
        st._subs.update(self._snap)
        st._switches.clear()
        st._switches.update(self._sw_snap)

    def test_none_subscribed_yet(self):
        self.assertEqual(
            query.already_subscribed_types("group", "G1", ["arbitration"]),
            [],
        )

    def test_only_existing_types_returned(self):
        st._subs[KEY] = {"arbitration": {"U1"}}
        self.assertEqual(
            query.already_subscribed_types(
                "group", "G1", ["arbitration", "steel"]),
            ["arbitration"],
        )

    def test_order_follows_input(self):
        st._subs[KEY] = {"arbitration": {"U1"}, "steel": {"U2"}}
        self.assertEqual(
            query.already_subscribed_types(
                "group", "G1", ["steel", "alerts", "arbitration"]),
            ["steel", "arbitration"],
        )

    def test_empty_channel(self):
        st._subs[KEY] = {"arbitration": {"U1"}}
        self.assertEqual(
            query.already_subscribed_types(None, "G1", ["arbitration"]),
            [],
        )

    def test_closed_type_counts_as_first_time(self):
        """已显式关闭的栏目算「首次」，重发监控应回「已开始监控」而非「已在监控」。"""
        st._subs[KEY] = {"arbitration": {"U1"}}
        st._switches[KEY] = {"arbitration": False}
        self.assertEqual(
            query.already_subscribed_types("group", "G1", ["arbitration"]),
            [],
        )

    def test_closed_and_open_types_mixed(self):
        """同一会话里：关闭的栏目判首次、仍开启的判重复，互不影响。"""
        st._subs[KEY] = {"arbitration": {"U1"}, "steel": {"U1"}}
        st._switches[KEY] = {"arbitration": False, "steel": True}
        self.assertEqual(
            query.already_subscribed_types(
                "group", "G1", ["arbitration", "steel"]),
            ["steel"],
        )


if __name__ == "__main__":
    unittest.main()
