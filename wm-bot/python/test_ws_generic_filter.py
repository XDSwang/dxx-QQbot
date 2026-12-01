# -*- coding: utf-8 -*-
"""通用栏目过滤（所有栏目「栏目 + 关键词」）的防回归测试。

背景（2026-12-01 用户拍板）：原来只有裂缝 / 赏金能按维度过滤，「监控 仲裁防御」
里的「防御」被当未知词丢掉，仲裁栏目照推所有任务类型。修复：给其余所有栏目
补一层通用过滤——单栏目时把关键词挂到该栏目，按 AND 匹配原始数据。
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import worldstate as ws
import qbot.common.monitor_state as st
from qbot.common import monitor_text as text

KEY = ("group", "GF1")
ARB = {"node": "地球/Everest", "type": "防御", "enemy": "Grineer", "level": 5}
STATE = {
    "arbitration": dict(ARB),
    "alerts": [
        {"mission": {"node": "火星", "type": "防御", "faction": "Grineer"},
         "reward": {"items": ["物A"]}, "expiry": 1700000000},
        {"mission": {"node": "金星", "type": "拦截", "faction": "Corpus"},
         "reward": {"items": ["物B"]}, "expiry": 1700000100},
    ],
    "news": [{"message": "版本更新公告"}, {"message": "周末活动"}],
}


class TestGenericParse(unittest.TestCase):
    """解析：任意栏目 + 任意关键词都能挂过滤；多栏目不挂。"""

    def test_single_column_with_mission_type(self):
        out = ws.parse_ws_command("监控 仲裁防御")
        self.assertEqual(out["types"], ["arbitration"])
        self.assertEqual(out["fissure_filter"], {"arbitration": ["防御"]})

    def test_single_column_with_any_keyword(self):
        out = ws.parse_ws_command("监控 新闻 更新")
        self.assertEqual(out["fissure_filter"], {"news": ["更新"]})

    def test_multi_keywords_and(self):
        out = ws.parse_ws_command("监控 仲裁 拦截 火星")
        self.assertEqual(set(out["fissure_filter"]["arbitration"]),
                         {"拦截", "火星"})

    def test_multi_columns_no_filter(self):
        out = ws.parse_ws_command("监控 仲裁 警报")
        self.assertEqual(set(out["types"]), {"arbitration", "alerts"})
        self.assertNotIn("fissure_filter", out)

    def test_fissure_and_bounty_untouched(self):
        self.assertEqual(ws.parse_ws_command("监控 裂缝 后纪")["fissure_filter"],
                         {"fissures": ["后纪"]})
        self.assertEqual(ws.parse_ws_command("监控 赏金 Ostron")["bounty_filter"],
                         ["Ostron"])


class TestGenericFilterState(unittest.TestCase):
    """结构体过滤：dict 整栏命中、list 按条目筛。"""

    def test_dict_hit_and_miss(self):
        self.assertEqual(ws.filter_state_for_column(STATE, "arbitration", ["防御"])[1], 1)
        self.assertEqual(ws.filter_state_for_column(STATE, "arbitration", ["生存"])[1], 0)

    def test_dict_multi_field(self):
        self.assertEqual(ws.filter_state_for_column(STATE, "arbitration",
                                                    ["防御", "Grineer"])[1], 1)
        self.assertEqual(ws.filter_state_for_column(STATE, "arbitration",
                                                    ["防御", "Corpus"])[1], 0)

    def test_list_filters_entries(self):
        fs, n = ws.filter_state_for_column(STATE, "alerts", ["防御"])
        self.assertEqual(n, 1)
        self.assertEqual(fs["alerts"][0]["mission"]["type"], "防御")
        self.assertEqual(len(STATE["alerts"]), 2)      # 入参未被改

    def test_no_token_means_no_filter(self):
        fs, n = ws.filter_state_for_column(STATE, "alerts", [])
        self.assertIs(fs, STATE)
        self.assertEqual(n, -1)

    def test_no_mapping_returns_none(self):
        fs, n = ws.filter_state_for_column(STATE, "cycles", ["地球"])
        self.assertEqual(n, None)                       # 走文本兜底


class TestTextFallback(unittest.TestCase):
    """格式化层接入：命中出内容、不命中出无匹配占位、事件键随之收缩。"""

    def setUp(self):
        self._snap = dict(st._fissure_filters)
        st._fissure_filters[KEY] = {}

    def tearDown(self):
        st._fissure_filters.clear()
        st._fissure_filters.update(self._snap)

    def test_arbitration_hit_shows_mission_type(self):
        st._fissure_filters[KEY] = {"arbitration": ["防御"]}
        out = text._col_text(STATE, "arbitration", KEY)
        self.assertIn("防御", out)
        self.assertNotIn(text.NO_MATCH_MARK, out)

    def test_arbitration_miss_is_no_match(self):
        st._fissure_filters[KEY] = {"arbitration": ["生存"]}
        out = text._col_text(STATE, "arbitration", KEY)
        self.assertTrue(text.is_no_match(out))

    def test_list_filter_shrinks_event_keys(self):
        full = text._event_keys(STATE, "alerts", None)
        st._fissure_filters[KEY] = {"alerts": ["防御"]}
        filtered = text._event_keys(STATE, "alerts", KEY)
        self.assertEqual(len(full), 2)
        self.assertEqual(len(filtered), 1)

    def test_no_match_event_keys_empty(self):
        st._fissure_filters[KEY] = {"arbitration": ["生存"]}
        self.assertEqual(text._event_keys(STATE, "arbitration", KEY), set())


if __name__ == "__main__":
    unittest.main()
