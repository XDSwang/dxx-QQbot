"""九重天裂缝独立一栏的离线单元测试。

不联网：用构造的世界状态验证「指令解析 / 三栏互不混列 / 遗物等级分组 / 监控标签」。
九重天（Empyrean 虚空风暴）在数据源里只有一份、不分普通/钢铁，必须与裂缝/钢铁裂缝分开。
"""
import os
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import worldstate as ws
from qbot.common import monitor_text as text


def _item(node, tier, mission="歼灭", enemy="Corpus", left=3600):
    return {"node": node, "missionType": mission, "enemy": enemy,
            "tier": tier, "expiry": time.time() + left}


def _state():
    return {
        "fissures": [
            _item("火星/暗猎区", "古纪", "拦截", "Grineer"),
            _item("地球比邻星域/克姆地带", "古纪", "前哨战", "Grineer"),
            _item("面纱比邻星域/R-9 星云", "后纪", "前哨战", "Grineer"),
        ],
        "steelPath": {"current": [_item("土星/Rhea", "前纪", "拦截", "Grineer")]},
    }


class TestRailjackCommand(unittest.TestCase):
    """九重天是指令（独立栏目），且要先于裂缝判定（「九重天裂缝」不能识别成普通裂缝）。"""

    def test_plain_and_alias(self):
        for cmd in ("九重天", "九重天裂缝", "railjack"):
            got = ws.parse_ws_command(cmd)
            self.assertEqual(got["types"], ["railjack"], cmd)

    def test_tier_filter(self):
        got = ws.parse_ws_command("九重天 后纪")
        self.assertEqual(got["types"], ["railjack"])
        self.assertEqual(got["filter"], ["后纪"])

    def test_monitor_and_stop(self):
        self.assertEqual(ws.parse_ws_command("监控 九重天")["types"], ["railjack"])
        got = ws.parse_ws_command("监控 九重天 后纪")
        self.assertEqual(got["types"], ["railjack"])
        self.assertEqual(got["fissure_filter"], {"railjack": ["后纪"]})
        self.assertEqual(ws.parse_ws_command("停止监控 九重天")["types"], ["railjack"])

    def test_switch(self):
        got = ws.parse_ws_command("九重天=关闭")
        self.assertEqual(got["items"], [{"types": "railjack", "on": False}])

    def test_other_columns_untouched(self):
        self.assertEqual(ws.parse_ws_command("裂缝")["types"], ["fissures"])
        self.assertEqual(ws.parse_ws_command("钢铁裂缝")["types"], ["steel"])


class TestRailjackSeparated(unittest.TestCase):
    """三栏互不混列：裂缝/钢铁只出常规星球，九重天只出比邻星域。"""

    def setUp(self):
        self.s = _state()

    def test_fissures_excludes_railjack(self):
        out = ws._fmt_fissures(self.s)
        self.assertIn("火星/暗猎区", out)
        self.assertNotIn("比邻星域", out)

    def test_steel_excludes_railjack(self):
        out = ws._fmt_steel(self.s)
        self.assertIn("土星/Rhea", out)
        self.assertNotIn("比邻星域", out)

    def test_railjack_only_railjack(self):
        out = ws._fmt_railjack(self.s)
        self.assertTrue(out.startswith("🌌 九重天裂缝（共 2）"), out)
        self.assertNotIn("火星/暗猎区", out)

    def test_grouped_by_relic_tier(self):
        out = ws._fmt_railjack(self.s)
        # 古纪在前、后纪在后，各带自己的等级分隔行（核桃等级分组）
        self.assertLess(out.index("— 古纪 —"), out.index("— 后纪 —"))
        self.assertIn("地球比邻星域/克姆地带", out)
        self.assertIn("面纱比邻星域/R-9 星云", out)

    def test_tier_filter(self):
        out = ws._fmt_railjack(self.s, ["后纪"])
        self.assertIn("面纱比邻星域/R-9 星云", out)
        self.assertNotIn("克姆地带", out)

    def test_empty_when_no_railjack(self):
        s = {"fissures": [_item("火星/暗猎区", "古纪")], "steelPath": {"current": []}}
        self.assertEqual(ws._fmt_railjack(s), "🌌 九重天裂缝：（当前无）")


class TestRailjackMonitor(unittest.TestCase):
    """监控侧：栏目名与推送标签要能认出九重天，不能落回「裂缝」。"""

    def test_label(self):
        self.assertEqual(text.monitor_label(ws._fmt_railjack(_state())),
                         "【九重天监控信息如下】")

    def test_event_keys_present(self):
        keys = text._event_keys(_state(), "railjack", None)
        self.assertTrue(keys and len(keys) == 1)


class TestTierFutureProof(unittest.TestCase):
    """档位映射前瞻（2026-11-22 官方核查）：官方 ActiveMissionTier 已下发 VoidT5/VoidT6
    新值（尚未分给九重天），映射表必须收全官方码；再出新值走未知档位兜底不丢条目。"""

    def test_official_codes_mapped(self):
        for code, era in (("VoidT1", "古纪"), ("VoidT2", "前纪"), ("VoidT3", "中纪"),
                          ("VoidT4", "后纪"), ("VoidT5", "安魂"), ("VoidT6", "全能")):
            self.assertEqual(ws.tier_name(code), era, code)

    def test_unknown_tier_kept_with_own_band(self):
        state = {"fissures": [
            _item("面纱比邻星域/R-9 星云", "后纪", "前哨战", "Grineer"),
            _item("地球比邻星域/克姆地带", "VoidT7", "前哨战", "Grineer"),
        ]}
        out = ws._fmt_railjack(state)
        self.assertIn("VoidT7", out)                 # 原始档位码可见
        self.assertIn("— 其它（VoidT7） —", out)      # 未知档位独立成组
        self.assertIn("共 2", out)                    # 条目一条不丢

    def test_empty_tier_falls_back(self):
        state = {"fissures": [_item("地球比邻星域/克姆地带", "", "前哨战", "Grineer")]}
        out = ws._fmt_railjack(state)
        self.assertIn("— 其它 —", out)
        self.assertIn("共 1", out)


class TestExpiredDisplay(unittest.TestCase):
    """过期条目显示（2026-11-22 用户拍板）：不再悄悄隐藏，单独一栏标「已过期 + 过了多久」，
    新一批数据刷新进来自然替换。裂缝/钢铁/九重天共用 _fmt_fissure_list，测一处管三栏。"""

    def test_expired_listed_with_label_and_time(self):
        state = {"fissures": [
            _item("地球比邻星域/克姆地带", "古纪", left=1800),
            _item("地球比邻星域/本达尔星团", "古纪", left=-600),   # 过期 10 分钟
        ]}
        out = ws._fmt_railjack(state)
        self.assertIn("— 已过期 —", out)
        self.assertIn("本达尔星团", out)
        self.assertIn("已过期 10分", out)
        self.assertRegex(out, r"剩余：\d+分")
        self.assertIn("共 2，其中 1 条已过期", out)

    def test_no_expired_keeps_plain_head(self):
        state = {"fissures": [_item("地球比邻星域/克姆地带", "古纪", left=600)]}
        out = ws._fmt_railjack(state)
        self.assertTrue(out.startswith("🌌 九重天裂缝（共 1）"), out)
        self.assertNotIn("已过期", out)

    def test_longer_expired_sorted_later(self):
        state = {"fissures": [
            _item("面纱比邻星域/蒲芦", "后纪", left=-120),    # 刚过期 2 分钟
            _item("冥王星比邻星域/芬顿之地", "后纪", left=-3600),  # 过期 1 小时
            _item("海王星比邻星域/薄暮星团", "中纪", left=900),
        ]}
        out = ws._fmt_railjack(state)
        self.assertLess(out.index("蒲芦"), out.index("芬顿之地"))

    def test_all_expired_still_one_liner(self):
        state = {"fissures": [_item("地球比邻星域/克姆地带", "古纪", left=-60)]}
        out = ws._fmt_railjack(state)
        self.assertIn("都已结束，等下一次刷新", out)


if __name__ == "__main__":
    unittest.main()
