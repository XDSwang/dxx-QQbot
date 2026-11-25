# -*- coding: utf-8 -*-
"""「过滤后无匹配」不推送的防回归测试。

背景（2026-11-25 用户拍板）：带过滤词的裂缝监控，条目到期时推「都已结束」
那条可以发；但数据源刷新清掉过期条目后，「按「xxx」过滤后当前无匹配」
占位文本被当成内容变化照发，多出一条无用回复。修复：推送层静默跳过，
用户主动查询仍由 worldstate 如实回这句。
"""
import os
import sys
import unittest
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from qbot.common import monitor_text as text
from qbot.common import monitor_state as st
from qbot.flows import monitor_push_flow as push_flow

NOMATCH = "🔥 裂缝：（按「扎里曼」过滤后当前无匹配）"
KEY = ("group", "G1")


class TestIsNoMatch(unittest.TestCase):
    """is_no_match：识别占位文案，不误伤正常内容与「都已结束」。"""

    def test_matches_placeholder(self):
        self.assertTrue(text.is_no_match(NOMATCH))
        self.assertTrue(text.is_no_match("⚙️ 钢铁裂缝：（按「古纪」过滤后当前无匹配）"))

    def test_normal_content_is_not_no_match(self):
        self.assertFalse(text.is_no_match("🔥 裂缝（共 5）\n— 中纪 —"))
        self.assertFalse(text.is_no_match("🔥 裂缝：（缓存里的 3 条都已结束，等下一次刷新）"))
        self.assertFalse(text.is_no_match(""))
        self.assertFalse(text.is_no_match(None))


class TestPrioritySkipsNoMatch(unittest.TestCase):
    """主推路径：changed 含无匹配栏目时不发送、不计入新增、基线照常推进。"""

    def setUp(self):
        self._snap = (dict(st._seen_priority), dict(st._priority_sent_at),
                      st._sender)
        st._seen_priority[KEY] = {"fissures": set()}
        st._priority_sent_at.pop(KEY, None)

    def tearDown(self):
        (st._seen_priority, st._priority_sent_at, st._sender) = self._snap

    def test_no_match_body_is_silent(self):
        sent = []
        st._sender = object()          # 通道可用，排除「sender 为 None 不发」的假阳性
        with patch.object(push_flow.text, "_col_text",
                          return_value=NOMATCH), \
             patch.object(push_flow.send, "_probe_allowed", return_value=True), \
             patch.object(push_flow.send, "_send_one",
                          side_effect=lambda *a, **k: sent.append(a) or True), \
             patch.object(push_flow.query, "query_busy", return_value=False), \
             patch.object(push_flow.store, "_save_seen_priority"):
            res = push_flow._push_priority("group", "G1", KEY, {}, ["fissures"],
                                           1000.0)
        self.assertEqual(res, 0, "无匹配应视为静默消化，返回 0")
        self.assertEqual(sent, [], "无匹配栏目不得发送")

    def test_real_send_still_works(self):
        fresh = {"fissures": {"new|entry|1"}}
        sent = []
        st._sender = object()
        with patch.object(push_flow.text, "_col_text",
                          return_value="🔥 裂缝（共 1）"), \
             patch.object(push_flow.send, "_probe_allowed", return_value=True), \
             patch.object(push_flow.send, "_send_one",
                          side_effect=lambda *a, **k: sent.append(a) or True), \
             patch.object(push_flow.query, "query_busy", return_value=False), \
             patch.object(push_flow.store, "_save_seen_priority"):
            res = push_flow._push_priority("group", "G1", KEY, {}, ["fissures"],
                                           1000.0)
        self.assertEqual(res, 1, "正常内容应照常发送")
        self.assertEqual(len(sent), 1)


class TestPeriodicSkipsNoMatch(unittest.TestCase):
    """周期路径：无匹配栏目在签名判定前就被跳过，不发送。"""

    def setUp(self):
        self._snap = (dict(st._monitors), dict(st._switches),
                      dict(st._last_sent), dict(st._pending), st._sender)
        st._monitors[KEY] = {"fissures"}
        st._switches.pop(KEY, None)
        st._last_sent.pop(KEY, None)
        st._pending.pop(KEY, None)

    def tearDown(self):
        (st._monitors, st._switches, st._last_sent,
         st._pending, st._sender) = self._snap

    def test_no_match_part_never_sent(self):
        sent = []
        with patch.object(push_flow, "ws") as wmock, \
             patch.object(push_flow.query, "effective_types",
                          return_value={"fissures"}), \
             patch.object(push_flow.query, "effective_priority", return_value=[]), \
             patch.object(push_flow.text, "_parts_of",
                          return_value=[("fissures", NOMATCH)]), \
             patch.object(push_flow.send, "_probe_allowed", return_value=True), \
             patch.object(push_flow.send, "_send_one",
                          side_effect=lambda *a, **k: sent.append(a) or True), \
             patch.object(push_flow.query, "query_busy", return_value=False), \
             patch.object(push_flow.config, "push_interval", return_value=0), \
             patch.object(push_flow.config, "active_min_gap", return_value=0), \
             patch.object(push_flow.config, "priority_skip_in_full",
                          return_value=True), \
             patch.object(push_flow.store, "_save_last_sent"):
            wmock.ensure_fresh.return_value = {"fissures": []}
            wmock.activity_touch.return_value = None
            res = push_flow.push_once()
        self.assertEqual(res, 0)
        self.assertEqual(sent, [], "无匹配栏目不得进入周期发送")


if __name__ == "__main__":
    unittest.main()
