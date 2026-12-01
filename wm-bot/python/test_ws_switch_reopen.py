# -*- coding: utf-8 -*-
"""「显式关闭后重新监控」防回归测试。

背景（2026-12-01）：群里先发「仲裁=关闭」写下了显式关闭标记，随后又发
「监控 仲裁 防御」重新订阅；但开启监控时没清掉旧标记，effective_types
仍把仲裁剔除，导致全天防御仲裁不推送。本测试锁住「重新监控即恢复」。
"""
import os
import sys
import unittest
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from qbot.actions import monitor_query_actions as query
from qbot.common import monitor_state as st
from qbot.flows import monitor_subscribe_flow as sub_flow

KEY = ("group", "G1")


class TestReopenAfterExplicitClose(unittest.TestCase):
    """显式关过的栏目，重新发监控指令后必须真正纳入监控。"""

    def setUp(self):
        self._snap = {
            "monitors": dict(st._monitors),
            "switches": {k: dict(v) for k, v in st._switches.items()},
            "subs": {k: {t: set(u) for t, u in v.items()}
                     for k, v in st._subs.items()},
            "filters": {k: dict(v) for k, v in st._fissure_filters.items()},
            "at_users": dict(st._at_users),
            "seen_priority": dict(st._seen_priority),
        }
        st._monitors.clear()
        st._switches.clear()
        st._subs.clear()
        st._fissure_filters.clear()
        st._at_users.clear()
        st._seen_priority.clear()

    def tearDown(self):
        st._monitors.clear()
        st._monitors.update(self._snap["monitors"])
        st._switches.clear()
        st._switches.update(self._snap["switches"])
        st._subs.clear()
        st._subs.update(self._snap["subs"])
        st._fissure_filters.clear()
        st._fissure_filters.update(self._snap["filters"])
        st._at_users.clear()
        st._at_users.update(self._snap["at_users"])
        st._seen_priority.clear()
        st._seen_priority.update(self._snap["seen_priority"])

    def _patch_side_effects(self):
        """屏蔽落盘 / 线程 / 后台刷新，只验证内存里的监控集合。"""
        return (
            patch.object(sub_flow.store, "_save_switches"),
            patch.object(sub_flow.store, "_save_subs"),
            patch.object(sub_flow.store, "_save_filters"),
            patch.object(sub_flow.store, "_save_at_users"),
            patch.object(sub_flow.store, "_save_seen_priority"),
            patch.object(sub_flow.ws, "ensure_active"),
            patch.object(sub_flow.push, "_ensure_push_thread"),
            patch.object(sub_flow, "_signal_subscription_change"),
        )

    def test_reopen_clears_explicit_close(self):
        """关掉仲裁后再监控仲裁，effective_types 必须重新包含仲裁。"""
        patches = self._patch_side_effects()
        for p in patches:
            p.start()
        try:
            sub_flow.set_switch("group", "G1", ["arbitration"], False)
            self.assertNotIn(
                "arbitration",
                query.effective_types(KEY, st._monitors.get(KEY)),
                "前置条件：显式关闭时仲裁应被剔除",
            )
            sub_flow.start_monitor(
                "group", "G1", ["arbitration"],
                filters={"arbitration": ["防御"]},
            )
            self.assertIn(
                "arbitration",
                query.effective_types(KEY, st._monitors.get(KEY)),
                "重新监控必须清掉显式关闭标记，否则全天不推仲裁",
            )
            self.assertEqual(
                st._fissure_filters.get(KEY, {}).get("arbitration"),
                ["防御"],
                "重新监控时挂上的过滤条件应保留",
            )
        finally:
            for p in reversed(patches):
                p.stop()

    def test_unrelated_switch_stays_closed(self):
        """清关闭标记只作用于本次点到的栏目，不误开其它栏目。"""
        patches = self._patch_side_effects()
        for p in patches:
            p.start()
        try:
            sub_flow.set_switch("group", "G1", ["arbitration", "railjack"], False)
            sub_flow.start_monitor("group", "G1", ["arbitration"])
            eff = query.effective_types(KEY, st._monitors.get(KEY))
            self.assertIn("arbitration", eff)
            self.assertNotIn("railjack", eff, "没重新监控的栏目不应被误开")
        finally:
            for p in reversed(patches):
                p.stop()


if __name__ == "__main__":
    unittest.main()
