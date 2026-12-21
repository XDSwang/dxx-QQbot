# -*- coding: utf-8 -*-
"""luper 富渲染测试：只依赖 luper_actions 纯函数，不 import PIL/riven_flow，
本机与手机都能跑。覆盖分区结构、数值口径、洗卡建议、字段缺失降级、不臆造、零回归。
"""
import unittest

from qbot.actions import luper_actions as la


def _result():
    return {
        "weapon": {"name": "毒囊双枪", "english": "Dual Toxocyst", "category": "pistol"},
        "score": 64,
        "assessment": {"score": 62, "grade": "C", "quality": 64,
                       "fit": 73, "negativeCost": 69,
                       "headline": "已有多重射击，仍可补触发几率、毒素伤害"},
        "scoreNote": "不是强度、配装收益、市场价值或玩家百分位",
        "report": {"rows": [
            {"id": "multishot", "name": "多重射击", "unit": "percent",
             "original": {"value": 133.1},
             "theory": {"min": 121.196, "mid": 134.663, "max": 148.129}},
            {"id": "corrosive", "name": "腐蚀伤害", "unit": "percent",
             "original": {"value": 108.2},
             "theory": {"min": 95.0, "mid": 105.0, "max": 116.0}},
            {"id": "damage_vs_infested", "name": "对 Infested 的伤害", "unit": "multiply",
             "original": {"value": 0.56},
             "theory": {"min": 0.55, "mid": 0.59, "max": 0.64}},
        ]},
        "guidance": {"reroll": {"keep": ["多重射击"],
                                "missing": ["触发几率", "毒素伤害"],
                                "improve": "优先检查负面代价。"}},
    }


class TestLuperRichRender(unittest.TestCase):
    """富渲染：用 luper 完整字段做分区分析，接口字段缺失时逐段降级，不臆造市场分/配卡。"""

    def test_rich_sections_and_score(self):
        out = la.luper_actions_render_rich(_result(), {"score": 60, "rank": "A"})
        self.assertEqual(out["score"], 64)
        joined = "\n".join(out["lines"])
        for title in ("紫卡数值分析", "紫卡综合评分", "洗卡建议"):
            self.assertIn(title, joined)
        self.assertIn("数值品质 64 / 适配度 73 / 负面代价 69 / 综合 C（64）", joined)

    def test_value_deviation_matches_official_page(self):
        # 图片口径：133.1 比均值 134.7 低 1.2%，两端是理论 min/max。
        out = la.luper_actions_render_rich(_result(), {"score": 60})
        self.assertIn("多重射击 +133.1% | 121.2% 均值 134.7% 低 1.2% 148.1%", out["lines"])
        self.assertIn("对 Infested 的伤害 x0.56 | x0.55 均值 x0.59",
                      "\n".join(out["lines"]))

    def test_reroll_advice(self):
        joined = "\n".join(la.luper_actions_render_rich(
            _result(), {"score": 60})["lines"])
        self.assertIn("建议保留：多重射击", joined)
        self.assertIn("可补词条：触发几率、毒素伤害", joined)

    def test_missing_fields_degrade_gracefully(self):
        out = la.luper_actions_render_rich({"weapon": {}, "score": 50}, {"score": 60})
        self.assertEqual(out["lines"], ["紫卡综合评分", "  综合 C（50）"])
        self.assertEqual(out["score"], 50)

    def test_no_market_or_buildout_fabrication(self):
        # 接口没给市场分/配卡图，富渲染不得编造。
        joined = "\n".join(la.luper_actions_render_rich(
            _result(), {"score": 60})["lines"])
        for word in ("市场分", "击杀效率", "配卡", "471P"):
            self.assertNotIn(word, joined)

    def test_simple_render_unchanged(self):
        # 零回归：旧简版渲染仍可用（降级路径依赖它）。
        result = {"score": 98, "attributes": [
            {"id": "critical_chance", "name": "暴击率", "value": 185.5,
             "quality": 100, "range": [151.8, 185.6]}]}
        out = la.luper_actions_render(result, {"score": 72, "rank": "A"})
        self.assertEqual(out["score"], 98)
        self.assertIn("品质 100", out["lines"][0])


if __name__ == "__main__":
    unittest.main()
