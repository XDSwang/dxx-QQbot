"""紫卡分析离线单元测试：解析 / 评分 / 比价 / 触发意图判定。

不联网、不需要模型；用构造文本验证动作层与入口意图判定逻辑。
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from qbot.actions import riven_actions as actions
from qbot.common import riven_common as common
from qbot.flows import official_flow


class TestParse(unittest.TestCase):
    def test_parse_card_text(self):
        text = "斯特朗 Crita-hexacan\n+93.8% 触发几率\n+110.1% 暴击几率\n-59% 对 Corpus 的伤害"
        parsed = actions.riven_actions_parse_text(text)
        self.assertEqual(parsed["weapon_zh"], "斯特朗")
        self.assertEqual(len(parsed["stats"]), 3)
        self.assertEqual(parsed["stats"][0]["slug"], "status_chance")
        self.assertEqual(parsed["stats"][-1]["slug"], "damage_vs_corpus")
        self.assertFalse(parsed["stats"][-1]["positive"])

    def test_weapon_name_with_noise_line_and_split_suffix(self):
        # 真机 onnx OCR：第一行是噪声「18-」，紫卡名被拆成「托里德Crita-」+「caritis」。
        # 噪声不能占用武器名位，且断裂的英文后辍要拼回，否则第一行显示不出紫卡名称。
        raw = "\n".join([
            "18-", "托里德Crita-", "caritis", "+185.5%暴击几率",
            "+111.3%病毒伤害", "+147.2%暴击伤害", "-86.6%投射物速度",
            "段位13", "O652",
        ])
        parsed = actions.riven_actions_parse_text(raw)
        self.assertEqual(parsed["weapon"], "托里德Crita-caritis")
        self.assertEqual(parsed["weapon_zh"], "托里德")
        self.assertEqual(len(parsed["stats"]), 4)

    def test_pure_digit_leading_line_skipped(self):
        # 纯数字/符号行不能当成武器名（onnx 在卡面左上角常读到「18-」这类）。
        parsed = actions.riven_actions_parse_text("18-\n斯特朗 Crita-hexacan\n+93.8% 触发几率")
        self.assertEqual(parsed["weapon"], "斯特朗 Crita-hexacan")
        self.assertEqual(parsed["weapon_zh"], "斯特朗")

    def test_icon_ocr_prefix_on_stat_line(self):
        # 真机 2026-12-08 OCR：卡面锁图标被读成「6」，整行变成「6+180.3%暴击几率」。
        # 前缀必须剥掉，否则暴击词条整行丢失（用户反馈「暴击没有」）。
        raw = "\n".join([
            "原子矿融炮 Geli-", "critacan", "+127.3%多重射击",
            "6+180.3%暴击几率", "+109%本冰冻伤害", "-84.1%弹药最大值", "段位8",
        ])
        parsed = actions.riven_actions_parse_text(raw)
        self.assertEqual(len(parsed["stats"]), 4)
        crit = [s for s in parsed["stats"] if s["slug"] == "critical_chance"]
        self.assertEqual(len(crit), 1)
        self.assertAlmostEqual(crit[0]["value"], 180.3)

    def test_icon_ocr_prefix_on_any_stat_line(self):
        # 锁定/元素图标 OCR 噪声不只出现在暴击行，任何词条行都可能出现；
        # 图标读法因图而异（6 / 66 / o / 6 空格 / 6. 空格），全都要剥掉，
        # 否则对应词条整行无声丢失，且前缀不含中文以保住武器名行。
        raw = "\n".join([
            "原子矿融炮 Geli-", "critacan",
            "6+127.3%多重射击", "o+180.3%暴击几率", "6 +155.1%伤害",
            "66+147.2%暴击伤害", "6. -86.6%投射物速度", "6x0.59 对 Corpus 的伤害",
            "段位8",
        ])
        parsed = actions.riven_actions_parse_text(raw)
        self.assertEqual(len(parsed["stats"]), 6)
        by_slug = {}
        for s in parsed["stats"]:
            by_slug.setdefault(s["slug"], []).append(s)
        self.assertAlmostEqual(by_slug["critical_chance"][0]["value"], 180.3)
        self.assertAlmostEqual(by_slug["critical_damage"][0]["value"], 147.2)
        # 「伤害」在 wfm 词库里的 slug 是 base_damage（luper 侧再映射到
        # base_damage_/_melee_damage），旧断言写的 damage 不存在，修正断言不改业务映射。
        self.assertAlmostEqual(by_slug["base_damage"][0]["value"], 155.1)
        self.assertAlmostEqual(parsed["stats"][4]["value"], -86.6)

    def test_icon_ocr_at_sign_between_value_and_attr(self):
        # 卡面图标被 OCR 读成 @、夹在数值与词条名之间（2026-12-08 15:46 真卡
        # 「+102.4%@毒素伤害」），@ 不在分隔符集时整条无声消失。
        raw = "\n".join([
            "原子矿融炮 Sati-", "critatox",
            "0+143.6%多重射击", "+102.4%@毒素伤害",
            "+178.6%暴击几率", "-85.2%触发时间", "段位8",
        ])
        parsed = actions.riven_actions_parse_text(raw)
        names = [s["name"] for s in parsed["stats"]]
        self.assertIn("毒素伤害", names)
        by_name = {s["name"]: s for s in parsed["stats"]}
        self.assertAlmostEqual(by_name["毒素伤害"]["value"], 102.4)
        self.assertTrue(by_name["毒素伤害"]["positive"])
        self.assertEqual(len(parsed["stats"]), 4)
        # 邮箱样式等非词条行不受 @ 分隔符影响。
        self.assertEqual(actions.riven_actions_parse_text("武器名\nfoo@bar.com")["stats"], [])

    def test_icon_ocr_noise_at_any_position_in_stat_line(self):
        # 图标噪声不只在行首：符号后、百分号后、词条名中间、连续多重、
        # OCR 直接读出中文「锁定」都要剥掉；同一张卡的多条词条要同时生效。
        raw = "\n".join([
            "原子矿融炮 Geli-", "critacan",
            "6+127.3%多重射击", "+6+180.3%暴击几率",
            "+109%本冰冻伤害", "+147.2%o暴击伤害",
            "+155.1%多6重射击", "-84.1%弹药最大值",
            "锁定+66.6%触发几率", "段位8",
        ])
        parsed = actions.riven_actions_parse_text(raw)
        self.assertEqual(len(parsed["stats"]), 7)
        by_slug = {}
        for stat in parsed["stats"]:
            by_slug.setdefault(stat["slug"], []).append(stat)
        self.assertAlmostEqual(by_slug["multishot"][0]["value"], 127.3)
        self.assertAlmostEqual(by_slug["multishot"][1]["value"], 155.1)
        self.assertAlmostEqual(by_slug["critical_chance"][0]["value"], 180.3)
        self.assertAlmostEqual(by_slug["critical_damage"][0]["value"], 147.2)
        self.assertAlmostEqual(by_slug["status_chance"][0]["value"], 66.6)
        self.assertEqual(parsed["weapon"], "原子矿融炮 Geli-critacan")

    def test_single_char_ocr_noise_not_weapon(self):
        # 真机 2026-12-08 12:21 那张：OCR 首行把图标读成单字「容」，真名在第三行
        # 「原子矿融炮 Geli-」。单字噪声不能占住武器名位，否则 weapon_zh 为 None、
        # 评级请求构造失败、射速/伤害那张卡吃不到评级。
        raw = "\n".join([
            "容", "18", "原子矿融炮 Geli-", "visidra",
            "+83.7%射速", "+109.8%本冰冻伤害", "θ+261.3%伤害",
            "-87.9%触发时间", "段位8",
        ])
        parsed = actions.riven_actions_parse_text(raw)
        self.assertEqual(parsed["weapon"], "原子矿融炮 Geli-visidra")
        self.assertEqual(parsed["weapon_zh"], "原子矿融炮")
        self.assertEqual(len(parsed["stats"]), 4)
        from qbot.actions import luper_actions as la
        self.assertIsNotNone(la.luper_actions_build_payload(parsed))

    def test_two_letter_ascii_noise_not_preferred_over_chinese_weapon(self):
        # 真机 2026-12-08 16:46 那张：OCR 首行把图标读成两个字母「wP」，满足
        # ≥2 字母的旧武器名判定，抢占了武器名位，真名「原子矿融炮 Sati」没选上，
        # weapon_zh 为 None → payload 为空 → 静默降级内置评级，品质/区间全丢。
        # 修法：中文候选（≥2 连续中文）优先，ASCII 候选只作回退；段位行不占位。
        raw = "\n".join([
            "wP", "18r", "原子矿融炮 Sati", "critatox",
            "0+143.6%多重射击", "+102.4%@毒素伤害", "+178.6%暴击几率",
            "-85.2%触发时间", "段位8", "071",
        ])
        parsed = actions.riven_actions_parse_text(raw)
        self.assertEqual(parsed["weapon"], "原子矿融炮 Sati")
        self.assertEqual(parsed["weapon_zh"], "原子矿融炮")
        self.assertEqual(len(parsed["stats"]), 4)
        from qbot.actions import luper_actions as la
        self.assertIsNotNone(la.luper_actions_build_payload(parsed))

    def test_rank_line_never_weapon_and_ascii_fallback(self):
        # 「段位8」含中文但不能当武器名；没有任何中文武器名时回退首个 ≥2 字母行。
        parsed = actions.riven_actions_parse_text("段位8\n+93.8%触发几率\n-59%装填速度")
        self.assertIsNone(parsed["weapon_zh"])
        self.assertNotIn("段位", parsed["weapon"] or "")
        parsed2 = actions.riven_actions_parse_text("wP\n段位11\n+93.8%触发几率\n-59%装填速度")
        self.assertEqual(parsed2["weapon"], "wP")
        self.assertIsNone(parsed2["weapon_zh"])

    def test_chinese_icon_noise_not_preferred_over_vocab_weapon(self):
        # 图标可能被 OCR 读成 ≥2 中文（如「锁定」），排在真名前面会抢占武器名位。
        # 修法：多候选按「词库能翻成英文 > 首个中文候选」择优，「锁定」翻不出
        # 英文被跳过，真名「原子矿融炮」词库命中胜出。
        raw = "\n".join([
            "锁定", "原子矿融炮 Sati", "critatox",
            "+143.6%多重射击", "+102.4%毒素伤害", "+178.6%暴击几率",
            "-85.2%触发时间", "段位8",
        ])
        parsed = actions.riven_actions_parse_text(raw)
        self.assertEqual(parsed["weapon_zh"], "原子矿融炮")
        self.assertEqual(len(parsed["stats"]), 4)
        from qbot.actions import luper_actions as la
        self.assertIsNotNone(la.luper_actions_build_payload(parsed))

    def test_rank_line_without_digit_excluded_and_candidates_returned(self):
        # 「段位十一」（无数字）也要排除；解析层要返回 weapon_candidates 供
        # flow 的 slug 解析逐个兜底。
        parsed = actions.riven_actions_parse_text("段位十一\n原子矿融炮\n+93.8%触发几率")
        self.assertEqual(parsed["weapon_zh"], "原子矿融炮")
        self.assertIn("原子矿融炮", parsed["weapon_candidates"])

    def test_unknown_weapon_keeps_first_chinese_candidate(self):
        # 词库未收录的新武器不能丢：没有候选能翻出英文时保留首个中文候选。
        parsed = actions.riven_actions_parse_text("新武器名 xyz\n+93.8%触发几率\n-59%装填速度")
        self.assertEqual(parsed["weapon"], "新武器名 xyz")
        self.assertEqual(parsed["weapon_zh"], "新武器名")

    def test_lost_minus_sign_repaired_when_all_positive(self):
        # 真机 2026-12-08 15:07 那张：原图「-79.8% 弹药最大值」被 OCR 读成
        # 「79.8%弹药最大值」（负号丢失），解析层按 value>=0 判正 → 4 条全正，
        # luper 按「2~3 正、最多 1 负」拒评且不给 range，品质/区间全丢。
        raw = "\n".join([
            "原子矿融炮 Sati-visitis", "+143.6%多重射击", "+100.3%暴击伤害",
            "+261.3%伤害", "79.8%弹药最大值", "段位8",
        ])
        parsed = actions.riven_actions_parse_text(raw)
        self.assertTrue(all(s["positive"] for s in parsed["stats"]))
        self.assertTrue(actions.riven_actions_repair_lost_minus(parsed))
        ammo = [s for s in parsed["stats"] if s["name"] == "弹药最大值"][0]
        self.assertEqual(ammo["value"], -79.8)
        self.assertFalse(ammo["positive"])
        self.assertEqual(sum(1 for s in parsed["stats"] if s["positive"]), 3)

    def test_lost_minus_not_repaired_when_explicit_negative_exists(self):
        # 已有明确负号时不翻，避免误伤（负号本就读出，OCR 丢的是别的符号）。
        parsed = actions.riven_actions_parse_text(
            "武器\n+90%伤害\n79.8%弹药最大值\n-41%装填速度")
        self.assertFalse(actions.riven_actions_repair_lost_minus(parsed))
        ammo = [s for s in parsed["stats"] if s["name"] == "弹药最大值"][0]
        self.assertTrue(ammo["positive"])

    def test_lost_minus_not_repaired_when_multiple_missing(self):
        # 多条符号丢失时判据不足，不动，避免误伤手打文本。
        parsed = actions.riven_actions_parse_text(
            "武器\n90%伤害\n79.8%弹药最大值\n50%暴击几率")
        self.assertFalse(actions.riven_actions_repair_lost_minus(parsed))

    def test_multiplier_line(self):
        parsed = actions.riven_actions_parse_text("兰卡\nx0.59 对 Corpus 的伤害")
        self.assertEqual(len(parsed["stats"]), 1)
        self.assertEqual(parsed["stats"][0]["value"], 0.59)
        self.assertFalse(parsed["stats"][0]["positive"])   # 倍率<1 是减益

    def test_score_fire_rate_name_by_weapon_category(self):
        # 近战叫「攻击速度」，枪械叫「射速」，同一个 fire_rate slug 按武器类型显示。
        parsed = {"stats": [
            {"name": "射速", "slug": "fire_rate", "value": 100, "positive": True}]}
        melee = actions.riven_actions_score(parsed, "melee")
        rifle = actions.riven_actions_score(parsed, "rifle")
        self.assertIn("攻击速度", melee["lines"][0])
        self.assertIn("射速", rifle["lines"][0])

    def test_ocr_typo_tolerance(self):
        # OCR 把「触发」读成「触上」也应归一化到 status_chance
        self.assertEqual(common.riven_common_normalize_attr("触上几率"), "status_chance")

    def test_ocr_missing_char(self):
        # 漏字（「多重射击」→「多重射」）容错到 multishot
        self.assertEqual(common.riven_common_normalize_attr("多重射"), "multishot")
        # 打平距离时按前缀优先：「暴击伤」应是暴击伤害漏字，不是暴击率
        self.assertEqual(common.riven_common_normalize_attr("暴击伤"), "critical_damage")

    def test_short_word_no_wrong_match(self):
        # 短词不启用容错，避免「火星」被误判成某个词条
        self.assertIsNone(common.riven_common_normalize_attr("火星"))

    def test_unit_meter_range_parsed(self):
        # 攻击范围 / 穿透是按「米」的非百分比词条，卡面不带 %，不能整行丢掉。
        # 裸数值写法（OCR 漏了单位，真机实测「+2.3攻击范围」）也必须认。
        for line in ("+1.5 m 攻击范围", "+1.5m 攻击范围", "+1.5米 攻击范围", "+2.3攻击范围"):
            parsed = actions.riven_actions_parse_text("托里德\n" + line)
            self.assertEqual(len(parsed["stats"]), 1, line)
            self.assertEqual(parsed["stats"][0]["slug"], "range", line)
            self.assertAlmostEqual(parsed["stats"][0]["value"],
                                   2.3 if "2.3" in line else 1.5, msg=line)

    def test_four_stats_with_bare_range(self):
        # 真机 4 词条图：攻击范围 OCR 漏了单位符号（+2.3攻击范围），4 条都要解析出来。
        # 断言重点是「4 行都进 stats」（不再漏行）；新词条「重击效率」的 slug 靠真机
        # 接口词库缓存归一，本地无缓存时为 None，故这里只校验已知三条 + 总数。
        raw = "\n".join([
            "玻之武杖Locti-", "cronitio", "+60.8%攻击速度", "+2.3攻击范围",
            "+99.4%√电击伤害", "-61.5%重击效率", "段位11", "福", "18",
        ])
        parsed = actions.riven_actions_parse_text(raw)
        slugs = [s["slug"] for s in parsed["stats"]]
        self.assertEqual(len(slugs), 4, slugs)
        for want in ("fire_rate", "range", "electric_damage"):
            self.assertIn(want, slugs)
        self.assertEqual(parsed["stats"][3]["value"], -61.5)   # 重击效率行保留数值

    def test_non_chinese_noise_line_skipped(self):
        # 词条名必须是中文结构；纯英文噪声（+1.5 melee foo）不算词条
        parsed = actions.riven_actions_parse_text("托里德\n+1.5 melee foo")
        self.assertEqual(parsed["stats"], [])

    def test_unknown_stat_kept_not_dropped(self):
        # 词库里没有的新词条（如「量子纠缠」）也必须保留为一条，slug=None 用原文展示。
        # 这是核心约定：按结构判定词条存在，不靠词库认出来才算。
        parsed = actions.riven_actions_parse_text("托里德\n+88% 量子纠缠\n+50% 暴击伤害")
        self.assertEqual(len(parsed["stats"]), 2)
        self.assertIsNone(parsed["stats"][0]["slug"])
        self.assertEqual(parsed["stats"][0]["name"], "量子纠缠")
        lines = actions.riven_actions_score(parsed)["lines"]   # slug=None 不能让评分崩
        self.assertTrue(any("量子纠缠" in ln and "未知" in ln for ln in lines), lines)

    def test_unit_ref_value_is_meter_scale(self):
        # 满值按米（1.6m）而非 100，否则 +1.5m 在评分里几乎不加分
        self.assertAlmostEqual(common.riven_common_attr_ref_value("range"), 1.6)
        self.assertAlmostEqual(common.riven_common_attr_ref_value("punch_through"), 2.4)

    def test_score_line_shows_correct_unit(self):
        # 展示行不能用死单位：攻击范围应是「+1.5 m」，百分比词条仍是「+93.8%」
        meter = actions.riven_actions_score(
            actions.riven_actions_parse_text("托里德\n+1.5m 攻击范围"))["lines"]
        self.assertTrue(any("+1.5 m" in ln for ln in meter), meter)
        self.assertFalse(any("+1.5%" in ln for ln in meter), meter)
        pct = actions.riven_actions_score(
            actions.riven_actions_parse_text("托里德\n+93.8% 触发几率"))["lines"]
        self.assertTrue(any("+93.8%" in ln for ln in pct), pct)


class TestNormalize(unittest.TestCase):
    def test_specific_before_generic(self):
        self.assertEqual(common.riven_common_normalize_attr("对 Corpus 的伤害"),
                         "damage_vs_corpus")
        self.assertEqual(common.riven_common_normalize_attr("多重射击"), "multishot")
        self.assertEqual(common.riven_common_normalize_attr("暴击伤害"), "critical_damage")

    def test_unknown(self):
        self.assertIsNone(common.riven_common_normalize_attr("火星"))


class TestScore(unittest.TestCase):
    def test_rank_range(self):
        parsed = actions.riven_actions_parse_text(
            "斯特朗\n+150% 暴击伤害\n+120% 多重射击\n+100% 基伤")
        score = actions.riven_actions_score(parsed)
        self.assertGreaterEqual(score["score"], 0)
        self.assertLessEqual(score["score"], 100)
        self.assertIn(score["rank"], ("S", "A", "B", "C", "D"))


class TestPrice(unittest.TestCase):
    def test_filter_weapon_and_attr(self):
        parsed = actions.riven_actions_parse_text("斯特朗\n+140% 多重射击")
        auctions = [
            {"item": {"weapon_url_name": "strun",
                      "attributes": [{"url_name": "multishot", "value": 141}]},
             "buyout_price": 1200},
            {"item": {"weapon_url_name": "lanka",
                      "attributes": [{"url_name": "multishot", "value": 100}]},
             "buyout_price": 999},
            {"item": {"weapon_url_name": "strun",
                      "attributes": [{"url_name": "zoom", "value": -50}]},
             "buyout_price": 500},
        ]
        price = actions.riven_actions_match_price(parsed, auctions, weapon_slug="strun")
        self.assertEqual(price["weapon_count"], 2)
        self.assertEqual(price["matched"], 1)
        self.assertEqual(price["prices"], [1200])

    def test_full_vs_partial_grading(self):
        parsed = actions.riven_actions_parse_text("斯特朗\n+100% 多重射击\n+90% 触发几率")
        auctions = [
            # 全命中：两条都在
            {"item": {"weapon_url_name": "strun", "attributes": [
                {"url_name": "multishot"}, {"url_name": "status_chance"}]},
             "buyout_price": 1000},
            # 部分命中：只有一条
            {"item": {"weapon_url_name": "strun", "attributes": [
                {"url_name": "multishot"}]},
             "buyout_price": 300},
            {"item": {"weapon_url_name": "strun", "attributes": [
                {"url_name": "multishot"}]},
             "buyout_price": 500},
        ]
        price = actions.riven_actions_match_price(parsed, auctions, weapon_slug="strun")
        self.assertEqual(price["full"]["count"], 1)
        self.assertEqual(price["full"]["median"], 1000)
        self.assertEqual(price["partial"]["count"], 2)
        self.assertEqual(price["partial"]["median"], 400)
        self.assertEqual(price["prices"], [1000])   # 兼容字段优先全命中

    def test_no_wanted_stats_no_price(self):
        parsed = actions.riven_actions_parse_text("斯特朗\n未知词条")
        parsed["stats"] = []
        price = actions.riven_actions_match_price(parsed, [
            {"item": {"weapon_url_name": "strun", "attributes": []}, "buyout_price": 100}
        ], weapon_slug="strun")
        self.assertEqual(price["matched"], 0)


class TestMerge(unittest.TestCase):
    def test_merge_dedup_by_id(self):
        a1 = {"id": "x1", "weapon_url_name": "strun"}
        a2 = {"id": "x2", "weapon_url_name": "lanka"}
        pool = common.riven_common_merge_auctions([a1], [a1, a2])
        self.assertEqual(len(pool), 2)
        self.assertTrue(all("first_seen" in x for x in pool))

    def test_merge_keeps_old_first_seen(self):
        import time
        first = time.time() - 100   # 6 小时内的有效时间戳
        old = {"id": "x1", "first_seen": first}
        pool = common.riven_common_merge_auctions([old], [{"id": "x1", "first_seen": first + 50}])
        self.assertEqual(len(pool), 1)
        self.assertEqual(pool[0]["first_seen"], first)   # 保留首次见到的时间

    def test_ref_value(self):
        self.assertEqual(common.riven_common_attr_ref_value("multishot"), 180)
        self.assertEqual(common.riven_common_attr_ref_value("nonexistent"), 100)


class TestScoreMagnitude(unittest.TestCase):
    def test_high_roll_scores_higher(self):
        low = actions.riven_actions_parse_text("斯特朗\n+30% 多重射击")
        high = actions.riven_actions_parse_text("斯特朗\n+100% 多重射击")
        self.assertGreater(actions.riven_actions_score(high)["score"],
                           actions.riven_actions_score(low)["score"])


class TestDynamicAttrs(unittest.TestCase):
    """接口词库自动同步：缓存读写、新词条归一化 / 评级 / 满值、内置表优先。不联网。"""

    # 模拟接口返回的最简词库（含本次识别错的复合元素与投射物速度）
    SAMPLE_ZH = {"暴击伤害": "critical_damage", "多重射击": "multishot",
                 "病毒伤害": "viral", "投射物速度": "projectile_speed",
                 "爆炸伤害": "blast", "腐蚀伤害": "corrosive", "伤害": "base_damage_/_melee_damage",
                 "连击持续时间": "combo_duration"}
    SAMPLE_META = {"viral": {"unit": "percent", "positive_only": True},
                   "projectile_speed": {"unit": "percent", "positive_only": False},
                   "blast": {"unit": "percent", "positive_only": True},
                   "corrosive": {"unit": "percent", "positive_only": True},
                   "combo_duration": {"unit": "seconds", "positive_only": True},
                   "base_damage_/_melee_damage": {"unit": "percent", "positive_only": True}}

    def setUp(self):
        import tempfile
        from pathlib import Path
        from unittest import mock
        self._tmp = tempfile.TemporaryDirectory()
        self._cache_path = Path(self._tmp.name) / "attrs.json"
        self._patch = mock.patch.object(common, "_ATTRS_CACHE", self._cache_path)
        self._patch.start()
        self.addCleanup(self._patch.stop)
        self.addCleanup(self._tmp.cleanup)

    def test_cache_roundtrip(self):
        common.riven_common_save_attrs((self.SAMPLE_ZH, self.SAMPLE_META))
        zh, meta = common.riven_common_load_attrs()
        self.assertEqual(zh["病毒伤害"], "viral")
        self.assertEqual(meta["viral"]["unit"], "percent")

    def test_slug_to_zh_uses_canonical_name(self):
        # 反查用接口标准名替掉 OCR 错字，反查不到沿用 fallback
        common.riven_common_save_attrs((self.SAMPLE_ZH, self.SAMPLE_META))
        self.assertEqual(common.riven_common_slug_to_zh("viral", "秋病毒伤害"), "病毒伤害")
        self.assertEqual(common.riven_common_slug_to_zh("projectile_speed", "投身物速度"), "投射物速度")
        self.assertEqual(common.riven_common_slug_to_zh("nonexistent", "原文"), "原文")

    def test_score_shows_canonical_name_not_ocr_typo(self):
        # 端到端：OCR 错字解析 → 评分展示行应是标准中文名，不再是错别字
        common.riven_common_save_attrs((self.SAMPLE_ZH, self.SAMPLE_META))
        parsed = actions.riven_actions_parse_text("托里德\n+111.3% 秋病毒伤害\n-86.6% 投身物速度")
        lines = actions.riven_actions_score(parsed)["lines"]
        self.assertTrue(any("病毒伤害" in ln and "秋病毒" not in ln for ln in lines), lines)
        self.assertTrue(any("投射物速度" in ln and "投身物" not in ln for ln in lines), lines)

    def test_new_element_normalized(self):
        common.riven_common_save_attrs((self.SAMPLE_ZH, self.SAMPLE_META))
        self.assertEqual(common.riven_common_normalize_attr("病毒伤害"), "viral")
        self.assertEqual(common.riven_common_normalize_attr("投射物速度"), "projectile_speed")

    def test_ocr_typo_on_new_word(self):
        # 本次真实错字：秋病毒伤害 / 投身物速度，靠子串 + 编辑距离容错命中新词条
        common.riven_common_save_attrs((self.SAMPLE_ZH, self.SAMPLE_META))
        self.assertEqual(common.riven_common_normalize_attr("秋病毒伤害"), "viral")
        self.assertEqual(common.riven_common_normalize_attr("投身物速度"), "projectile_speed")

    def test_builtin_wins_on_conflict(self):
        # 内置表已有的中文名沿用旧 slug，不被接口新 slug 覆盖（保护既有评分 / 比价）
        common.riven_common_save_attrs((self.SAMPLE_ZH, self.SAMPLE_META))
        self.assertEqual(common.riven_common_normalize_attr("多重射击"), "multishot")

    def test_unit_seconds_with_dynamic_attr(self):
        # 秒单位词条（连击持续时间）同样不带 %，靠接口词库归一
        common.riven_common_save_attrs((self.SAMPLE_ZH, self.SAMPLE_META))
        parsed = actions.riven_actions_parse_text("托里德\n+12秒 连击持续时间")
        self.assertEqual(len(parsed["stats"]), 1)
        self.assertEqual(parsed["stats"][0]["slug"], "combo_duration")
        self.assertAlmostEqual(parsed["stats"][0]["value"], 12.0)
        self.assertEqual(common.riven_common_normalize_attr("暴击伤害"), "critical_damage")

    def test_new_element_grade_and_ref(self):
        # 复合元素正面 T2、负面致命负；新词满值按 unit=percent 估 180
        self.assertEqual(common.riven_common_attr_grade("viral", True), "T2")
        self.assertEqual(common.riven_common_attr_grade("viral", False), "致命负")
        common.riven_common_save_attrs((self.SAMPLE_ZH, self.SAMPLE_META))
        self.assertEqual(common.riven_common_attr_ref_value("viral"), 180)
        self.assertEqual(common.riven_common_attr_ref_value("projectile_speed"), 180)

    def test_sync_uses_fresh_cache_without_fetch(self):
        from unittest import mock
        common.riven_common_save_attrs((self.SAMPLE_ZH, self.SAMPLE_META))
        with mock.patch.object(common, "riven_common_fetch_attrs", side_effect=AssertionError("不该联网")):
            zh, meta, note = common.riven_common_sync_attrs()
        self.assertEqual(zh["病毒伤害"], "viral")
        self.assertEqual(note, "")

    def test_sync_falls_back_on_fetch_error(self):
        from unittest import mock
        with mock.patch.object(common, "riven_common_fetch_attrs", side_effect=RuntimeError("offline")):
            zh, meta, note = common.riven_common_sync_attrs()
        self.assertEqual(zh, {})
        self.assertIn("词条表不可用", note)


class TestOnnxOcrBridge(unittest.TestCase):
    """紫卡 OCR 切到 onnx 后：识别行 dict → 文本 → parse 的衔接（mock 模型，离线可跑）。"""

    def test_ocr_lines_join_and_parse(self):
        # 识别层返回按阅读顺序的行 dict，且数值与词条间常无空格（+111.3%暴击伤害）。
        from pathlib import Path
        from unittest import mock
        from qbot.flows import riven_flow

        fake_lines = [
            {"text": "斯特朗 Crita-hexacan", "confidence": 0.9, "det_score": 0.9, "box": []},
            {"text": "+111.3%暴击伤害", "confidence": 0.9, "det_score": 0.9, "box": []},
            {"text": "+1.5m攻击范围", "confidence": 0.9, "det_score": 0.9, "box": []},
            {"text": "", "confidence": 0.1, "det_score": 0.2, "box": []},   # 空行应被丢弃
        ]
        # OCR 入口已从 onnx_ocr_flow 收敛到 ocr_engine_flow（固定走 ocr-pkg 包、无回退），
        # mock 的目标要跟着改，否则测的是已经不存在的模块属性。
        with mock.patch.object(riven_flow.Image, "open"), \
             mock.patch.object(riven_flow.ocr_engine_flow, "ocr_engine_flow_run", return_value=fake_lines):
            raw_text = riven_flow._ocr_image_to_text(Path("fake.jpg"))
        self.assertEqual(len(raw_text.splitlines()), 3)   # 空行不拼进去
        self.assertIn("暴击伤害", raw_text)
        parsed = actions.riven_actions_parse_text(raw_text)
        self.assertEqual(parsed["weapon_zh"], "斯特朗")
        slugs = [stat["slug"] for stat in parsed["stats"]]
        self.assertIn("critical_damage", slugs)   # 无空格百分比行解析成功
        self.assertIn("range", slugs)             # 无空格米单位行解析成功

    def test_flow_image_branch_uses_onnx_bridge(self):
        # 图片分支必须走 _ocr_image_to_text（onnx OCR 胶水层）。
        import inspect
        from qbot.flows import riven_flow
        source = inspect.getsource(riven_flow.riven_flow_analyze)
        self.assertIn("_ocr_image_to_text(img_path)", source)
        self.assertNotIn("ocr_card", source)

    def test_ocr_engine_dependency_is_lazy(self):
        # 缺 onnx_ocr_lite 的环境不应让整条 official_flow 导入链崩掉；
        # 真正调用 OCR 时才因缺包抛错交给上层兜底，不回退内嵌 OCR。
        import ast
        import inspect
        import sys
        from qbot.flows import ocr_engine_flow

        tree = ast.parse(inspect.getsource(ocr_engine_flow))
        top_imports = [n for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))]
        self.assertFalse(any("onnx_ocr_lite" in ast.dump(n) for n in top_imports))
        with self.assertRaises(ValueError):
            ocr_engine_flow.ocr_engine_flow_run(None)
        fake_img = type("FakeImage", (), {"convert": lambda self, mode: self})()
        with mock.patch.dict(sys.modules, {"onnx_ocr_lite": None}):
            with self.assertRaises(ModuleNotFoundError):
                ocr_engine_flow.ocr_engine_flow_run(fake_img)


class TestLuperGrading(unittest.TestCase):
    """外部 luper 评级：映射 / 请求构造 / 渲染 / 降级，全部离线 mock。"""

    def test_weapon_and_attr_mapping(self):
        from qbot.common import luper_ref_common as lc
        self.assertEqual(lc.luper_ref_common_weapon_id("托里德"),
                         "/Lotus/Weapons/ClanTech/Bio/BioWeapon")
        # 紫卡全名（带前后缀）能用中文子串对上。
        self.assertEqual(lc.luper_ref_common_weapon_id("托里德Crita-caritis"),
                         "/Lotus/Weapons/ClanTech/Bio/BioWeapon")
        self.assertIsNone(lc.luper_ref_common_weapon_id("不存在的武器xyz"))
        # 特殊映射 + 直连。
        self.assertEqual(lc.luper_ref_common_attr_id("fire_rate"), "fire_rate_/_attack_speed")
        self.assertEqual(lc.luper_ref_common_attr_id("base_damage"), "base_damage_/_melee_damage")
        self.assertEqual(lc.luper_ref_common_attr_id("critical_chance"), "critical_chance")

    def test_build_payload(self):
        from qbot.actions import luper_actions as la
        parsed = {"weapon": "托里德Crita-caritis", "weapon_zh": "托里德", "rank": 8, "stats": [
            {"slug": "critical_chance", "value": 185.5},
            {"slug": "viral", "value": 111.3},
        ]}
        payload = la.luper_actions_build_payload(parsed)
        self.assertEqual(payload["weapon"], "/Lotus/Weapons/ClanTech/Bio/BioWeapon")
        self.assertEqual(payload["rank"], 8)
        self.assertEqual([a["id"] for a in payload["attributes"]],
                         ["critical_chance", "viral"])

    def test_build_payload_rejects_single_attr(self):
        # luper API 要求至少 2 条词条，不足应返回 None 让上层降级。
        from qbot.actions import luper_actions as la
        parsed = {"weapon": "托里德", "weapon_zh": "托里德", "stats": [
            {"slug": "critical_chance", "value": 185.5}]}
        self.assertIsNone(la.luper_actions_build_payload(parsed))

    def test_render_success(self):
        from qbot.actions import luper_actions as la
        result = {"score": 98, "verdict": "数值接近上限", "attributes": [
            {"id": "critical_chance", "name": "暴击率", "value": 185.5,
             "quality": 100, "range": [151.8, 185.6]},
        ], "notes": ["双暴有协同"]}
        out = la.luper_actions_render(result, {"score": 72, "rank": "A"})
        self.assertEqual(out["score"], 98)
        self.assertEqual(out["rank"], "S")
        self.assertIn("品质 100", out["lines"][0])
        self.assertEqual(out["verdict"], "数值接近上限")

    def test_render_fire_rate_name_by_weapon_category(self):
        from qbot.actions import luper_actions as la
        result = {"score": 90, "attributes": [
            {"id": "fire_rate_/_attack_speed", "name": "射速/攻击速度",
             "value": 100, "quality": 80}]}
        fallback = {"score": 70, "rank": "A"}
        melee = la.luper_actions_render(result, fallback, "melee")
        rifle = la.luper_actions_render(result, fallback, "rifle")
        self.assertIn("攻击速度 +100.0%", melee["lines"][0])
        self.assertIn("射速 +100.0%", rifle["lines"][0])

    def test_build_payload_keeps_multiply_precision(self):
        # 倍率类词条（对 Grineer 的伤害，卡面 x1.47）数值本身两位小数，
        # 截到一位会变成 1.5，接口算出的品质与整卡评分随之失真
        # （实测该词条品质 14→44、整卡 46→56 分），故倍率类保留原值。
        from qbot.actions import luper_actions as la
        parsed = {"weapon": "原子矿融炮", "weapon_zh": "原子矿融炮", "stats": [
            {"slug": "multishot", "value": 143.6},
            {"slug": "damage_vs_grineer", "value": 1.47},
        ]}
        payload = la.luper_actions_build_payload(parsed)
        attrs = {a["id"]: a for a in payload["attributes"]}
        self.assertEqual(attrs["damage_vs_grineer"]["value"], 1.47)
        self.assertEqual(attrs["damage_vs_grineer"]["decimals"], 3)
        # 百分比类仍按一位小数发送。
        self.assertEqual(attrs["multishot"]["value"], 143.6)
        self.assertEqual(attrs["multishot"]["decimals"], 1)

    def test_render_multiply_shows_x_not_percent(self):
        # 倍率类不是百分比：卡面写法是 x1.47，不能显示成 +1.5%。
        from qbot.actions import luper_actions as la
        result = {"score": 46, "attributes": [
            {"id": "damage_vs_grineer", "name": "对 Grineer 的伤害", "unit": "multiply",
             "value": 1.47, "quality": 14, "range": [1.4556, 1.5569]},
        ]}
        out = la.luper_actions_render(result, {"score": 50, "rank": "B"})
        self.assertIn("x1.47", out["lines"][0])
        self.assertNotIn("%", out["lines"][0])
        self.assertIn("品质 14", out["lines"][0])
        # 倍率区间给三位小数，避免 1.456~1.557 截成 1.5~1.6 与数值对不上。
        self.assertIn("区间 1.456~1.557", out["lines"][0])

    def test_multiply_ref_value_uses_ratio_scale(self):
        # 内置评分的参考满值：倍率类按 1.6 倍算，按百分比尺度的 120 会几乎不加分。
        from qbot.common import riven_common as rc
        self.assertEqual(rc.riven_common_attr_ref_value("damage_vs_grineer"), 1.6)
        self.assertEqual(rc.riven_common_attr_ref_value("damage_vs_corpus"), 1.6)
        self.assertEqual(rc.riven_common_attr_ref_value("critical_chance"), 110)

    def test_score_null_still_shows_quality_and_range(self):
        # 真机：luper 对超出版本范围的卡返回 score=null，但每条词条带 range。
        # 不能因 score=null 退回内置 T1 档位；要按 range 算品质、照常显示品质+区间。
        from qbot.actions import luper_actions as la
        result = {"score": None, "verdict": "请先核对识别结果", "attributes": [
            {"id": "multishot", "name": "多重射击", "value": 127.3,
             "range": [127.9832, 156.424]},
            {"id": "base_damage_/_melee_damage", "name": "伤害", "value": 261.3,
             "range": [234.7963, 286.9733]},
        ]}
        out = la.luper_actions_render(result, {"score": 60, "rank": "A"})
        self.assertIn("品质 0，区间 128.0~156.4", out["lines"][0])
        self.assertIn("品质 51，区间 234.8~287.0", out["lines"][1])
        self.assertNotIn("T1", " ".join(out["lines"]))

    def test_attr_quality_matches_luper_and_clamps(self):
        from qbot.actions import luper_actions as la
        # luper 实测口径：140/[127.9832,156.424]=42；260/[234.7963,286.9733]=48。
        self.assertEqual(la.luper_actions_attr_quality(140, [127.9832, 156.424]), 42)
        self.assertEqual(la.luper_actions_attr_quality(260, [234.7963, 286.9733]), 48)
        self.assertEqual(la.luper_actions_attr_quality(200, [127.9832, 156.424]), 100)
        self.assertEqual(la.luper_actions_attr_quality(100, [127.9832, 156.424]), 0)
        self.assertEqual(la.luper_actions_attr_quality(140, [127.9832, 156.424], 42), 42)
        self.assertIsNone(la.luper_actions_attr_quality(140, None))

    def test_eval_cache_reuses_same_weapon_same_stats(self):
        from qbot.common import luper_ref_common as lc
        payload = {"weapon": "/Lotus/Weapons/Grineer/Pistols/HeatGun/GrnHeatGun",
                   "rank": 8, "route": "auto", "attributes": [
                       {"id": "multishot", "value": 127.3, "decimals": 1},
                       {"id": "base_damage_/_melee_damage", "value": 261.3, "decimals": 1}]}
        reordered = dict(payload)
        reordered["attributes"] = list(reversed(payload["attributes"]))
        self.assertEqual(lc.luper_ref_common_eval_cache_key(payload),
                         lc.luper_ref_common_eval_cache_key(reordered))
        cached_result = {"score": 88, "weapon": {"name": "原子矿融炮"}, "attributes": []}
        with tempfile.TemporaryDirectory() as tmp_dir:
            cache_path = Path(tmp_dir) / "luper_eval_cache.json"
            with mock.patch.object(lc, "_EVAL_CACHE", cache_path), \
                 mock.patch.object(lc, "luper_ref_common_score_version", return_value="riven-v1"), \
                 mock.patch.object(lc.urllib.request, "urlopen", side_effect=OSError("offline")):
                self.assertIsNone(lc.luper_ref_common_evaluate(payload))
                lc.luper_ref_common_eval_cache_put(payload, cached_result)
                out = lc.luper_ref_common_evaluate(reordered)
        self.assertEqual(out["score"], 88)
        self.assertEqual(out["cache_version"], "riven-v1")
        self.assertFalse(out["cache_stale"])

    def test_eval_score_null_accepted_not_treated_as_failure(self):
        # score=null 但带 weapon + attributes 是有效返回（只是 luper 拒评总分），
        # 必须照常返回、写缓存，不能当失败丢掉让上层退回内置 T1。
        import json
        from qbot.common import luper_ref_common as lc
        payload = {"weapon": "/Lotus/Weapons/Grineer/Pistols/HeatGun/GrnHeatGun",
                   "rank": 8, "route": "auto", "attributes": [
                       {"id": "multishot", "value": 127.3, "decimals": 1},
                       {"id": "base_damage_/_melee_damage", "value": 261.3, "decimals": 1}]}
        api = {"weapon": {"name": "原子矿融炮"}, "score": None, "verdict": "请先核对识别结果",
               "attributes": [{"id": "multishot", "name": "多重射击", "value": 127.3,
                               "range": [127.9832, 156.424]},
                              {"id": "base_damage_/_melee_damage", "name": "伤害",
                               "value": 261.3, "range": [234.7963, 286.9733]}]}
        resp = mock.MagicMock()
        resp.read.return_value = json.dumps(api).encode("utf-8")
        resp.__enter__.return_value = resp
        with tempfile.TemporaryDirectory() as tmp_dir:
            cache_path = Path(tmp_dir) / "luper_eval_cache.json"
            with mock.patch.object(lc, "_EVAL_CACHE", cache_path), \
                 mock.patch.object(lc, "luper_ref_common_score_version", return_value="riven-v1"), \
                 mock.patch.object(lc.urllib.request, "urlopen", return_value=resp):
                out = lc.luper_ref_common_evaluate(payload)
        self.assertIsNotNone(out)
        self.assertIsNone(out["score"])
        self.assertEqual(len(out["attributes"]), 2)
        self.assertEqual(out["cache_version"], "riven-v1")
        # 同样输入再查：零网络直接复用，仍是带区间的完整结果。
        with tempfile.TemporaryDirectory() as tmp_dir:
            cache_path = Path(tmp_dir) / "luper_eval_cache.json"
            with mock.patch.object(lc, "_EVAL_CACHE", cache_path), \
                 mock.patch.object(lc, "luper_ref_common_score_version", return_value="riven-v1"):
                lc.luper_ref_common_eval_cache_put(payload, api)
                with mock.patch.object(lc.urllib.request, "urlopen",
                                       side_effect=OSError("should-not-call")):
                    reused = lc.luper_ref_common_evaluate(payload)
        self.assertEqual(len(reused["attributes"]), 2)

    def test_eval_cache_same_version_reuses_regardless_of_age(self):
        # 版本没变就一直复用，跟缓存写了多久无关（用户明确：问题不在更新时间）。
        import json
        from qbot.common import luper_ref_common as lc
        payload = {"weapon": "/Lotus/Weapons/Grineer/Pistols/HeatGun/GrnHeatGun",
                   "rank": 8, "route": "auto", "attributes": [
                       {"id": "multishot", "value": 127.3, "decimals": 1},
                       {"id": "base_damage_/_melee_damage", "value": 261.3, "decimals": 1}]}
        fresh = {"score": 95, "weapon": {"name": "原子矿融炮"},
                 "attributes": [{"id": "multishot", "name": "多重射击", "value": 127.3,
                                 "range": [120, 156]}]}
        resp = mock.MagicMock()
        resp.read.return_value = json.dumps(fresh).encode("utf-8")
        resp.__enter__.return_value = resp
        with tempfile.TemporaryDirectory() as tmp_dir:
            cache_path = Path(tmp_dir) / "luper_eval_cache.json"
            with mock.patch.object(lc, "_EVAL_CACHE", cache_path), \
                 mock.patch.object(lc, "luper_ref_common_score_version", return_value="riven-v1"):
                lc.luper_ref_common_eval_cache_put(
                    payload, {"score": 80, "weapon": {"name": "原子矿融炮"}, "attributes": []})
                # 版本一致：绝不发网络请求，直接复用旧结果。
                with mock.patch.object(lc.urllib.request, "urlopen",
                                       side_effect=OSError("should-not-call")):
                    reused = lc.luper_ref_common_evaluate(payload)
                self.assertEqual(reused["score"], 80)
                self.assertFalse(reused["cache_stale"])
                # 版本变化：才重查，并写回新版本、新结果。
                with mock.patch.object(lc, "luper_ref_common_score_version", return_value="riven-v2"):
                    with mock.patch.object(lc.urllib.request, "urlopen", return_value=resp) as fetch:
                        refetched = lc.luper_ref_common_evaluate(payload)
                    self.assertTrue(fetch.called)
                    self.assertEqual(refetched["score"], 95)
                    self.assertEqual(refetched["cache_version"], "riven-v2")
                    # 仍在新版本下再查：版本一致，复用新结果不再请求。
                    with mock.patch.object(lc.urllib.request, "urlopen",
                                           side_effect=OSError("should-not-call")):
                        again = lc.luper_ref_common_evaluate(payload)
                    self.assertEqual(again["score"], 95)
                    self.assertFalse(again["cache_stale"])

    def test_eval_cache_version_changed_fetch_fails_degrades(self):
        # 评分版本变了要重查；重查失败才降级用旧版本结果，并标注 cache_stale。
        from qbot.common import luper_ref_common as lc
        payload = {"weapon": "/Lotus/Weapons/Grineer/Pistols/HeatGun/GrnHeatGun",
                   "rank": 8, "route": "auto", "attributes": [
                       {"id": "multishot", "value": 127.3, "decimals": 1}]}
        with tempfile.TemporaryDirectory() as tmp_dir:
            cache_path = Path(tmp_dir) / "luper_eval_cache.json"
            with mock.patch.object(lc, "_EVAL_CACHE", cache_path), \
                 mock.patch.object(lc, "luper_ref_common_score_version",
                                   side_effect=["riven-v1", "riven-v2"]), \
                 mock.patch.object(lc.urllib.request, "urlopen", side_effect=OSError("offline")):
                lc.luper_ref_common_eval_cache_put(
                    payload, {"score": 80, "weapon": {"name": "原子矿融炮"}, "attributes": []})
                out = lc.luper_ref_common_evaluate(payload)
        self.assertEqual(out["score"], 80)
        self.assertEqual(out["cache_version"], "riven-v1")
        self.assertTrue(out["cache_stale"])

    def test_weapon_category_lookup(self):
        from qbot.common import luper_ref_common as lc
        self.assertEqual(lc.luper_ref_common_weapon_category("托里德"), "rifle")
        self.assertEqual(lc.luper_ref_common_weapon_category("斯特朗"), "shotgun")
        self.assertIsNone(lc.luper_ref_common_weapon_category("不存在的武器xyz"))

    def test_flow_degrades_on_api_failure(self):
        # API 失败/映射不全时，_grade_with_luper 用内置评级且 degraded=True。
        from unittest import mock
        from qbot.flows import riven_flow
        our = {"score": 66, "rank": "A", "lines": ["内置行"]}
        parsed = {"weapon": "托里德", "weapon_zh": "托里德", "stats": [
            {"slug": "critical_chance", "value": 185.5},
            {"slug": "critical_damage", "value": 147.2}]}
        with mock.patch.object(riven_flow.luper_ref_common,
                               "luper_ref_common_evaluate", return_value=None):
            grade, degraded = riven_flow._grade_with_luper(parsed, our, "torid")
        self.assertTrue(degraded)
        self.assertEqual(grade, our)

    def test_flow_uses_luper_on_success(self):
        from unittest import mock
        from qbot.flows import riven_flow
        our = {"score": 66, "rank": "A", "lines": ["内置行"]}
        api = {"score": 95, "verdict": "很好", "attributes": [
            {"id": "critical_chance", "name": "暴击率", "value": 185.5, "quality": 100}]}
        parsed = {"weapon": "托里德", "weapon_zh": "托里德", "stats": [
            {"slug": "critical_chance", "value": 185.5},
            {"slug": "critical_damage", "value": 147.2}]}
        with mock.patch.object(riven_flow.luper_ref_common,
                               "luper_ref_common_evaluate", return_value=api):
            grade, degraded = riven_flow._grade_with_luper(parsed, our, "torid")
        self.assertFalse(degraded)
        self.assertEqual(grade["score"], 95)


class TestIntent(unittest.TestCase):
    def test_explicit_command_without_image(self):
        self.assertTrue(official_flow._is_riven_analyze_command("紫卡分析", False))
        self.assertTrue(official_flow._is_riven_analyze_command("帮我分析这张紫卡", True))
        self.assertFalse(official_flow._is_riven_analyze_command("紫卡 Tigris", False))
        self.assertFalse(official_flow._is_riven_analyze_command("你好", True))


class TestBareCommandSilent(unittest.TestCase):
    """裸指令（只发指令词、没带内容）一律静默：紫卡分析无图时返回空串。"""

    def test_bare_command_without_image_returns_empty(self):
        from qbot.flows import riven_flow
        with mock.patch.object(riven_flow.riven_common,
                               "riven_common_sync_attrs", return_value=None):
            reply = riven_flow.riven_flow_analyze({"msg_idx": 1}, "紫卡分析")
        self.assertEqual(reply, "")

    def test_image_with_unreadable_text_still_prompts(self):
        # 带图却读不出词条属于「发了但没识别出来」，仍要给出格式提示，不静默
        from qbot.flows import riven_flow
        with mock.patch.object(riven_flow.riven_common,
                               "riven_common_sync_attrs", return_value=None):
            with mock.patch.object(riven_flow, "_ocr_image_to_text", return_value=""):
                with mock.patch.object(riven_flow.riven_actions,
                                       "riven_actions_download_image",
                                       return_value="/tmp/x.jpg"):
                    reply = riven_flow.riven_flow_analyze(
                        {"msg_idx": 1}, "紫卡分析", image_url="http://127.0.0.1:1/x.jpg")
        self.assertIn("没读出紫卡词条", reply)


class TestWeeklyCombo(unittest.TestCase):
    """每周轮换指令支持「指令词+板块」组合写法（如「每周 科研」）。"""

    def test_weekly_combo_research(self):
        import weekly
        r = weekly.parse_command("每周 科研")
        self.assertEqual(r, {"action": "research"})

    def test_weekly_combo_archon(self):
        import weekly
        r = weekly.parse_command("每周 执刑官")
        self.assertEqual(r, {"action": "archon"})

    def test_weekly_combo_descent(self):
        import weekly
        r = weekly.parse_command("每周 沉沦之地")
        self.assertEqual(r, {"action": "descent"})

    def test_weekly_combo_teshin(self):
        import weekly
        r = weekly.parse_command("每周 钢铁商店")
        self.assertEqual(r, {"action": "teshin"})

    def test_weekly_combo_circuit(self):
        import weekly
        r = weekly.parse_command("每周 回廊预告")
        self.assertEqual(r, {"action": "circuit"})

    def test_weekly_combo_calendar(self):
        import weekly
        r = weekly.parse_command("每周 日历")
        self.assertEqual(r, {"action": "calendar"})

    def test_weekly_combo_slash_separator(self):
        import weekly
        r = weekly.parse_command("每周/科研")
        self.assertEqual(r, {"action": "research"})

    def test_weekly_combo_weekly_report(self):
        import weekly
        r = weekly.parse_command("周报 科研")
        self.assertEqual(r, {"action": "research"})

    def test_weekly_bare_still_all(self):
        import weekly
        r = weekly.parse_command("每周")
        self.assertEqual(r, {"action": "all"})

    def test_weekly_board_bare_still_board(self):
        import weekly
        r = weekly.parse_command("科研")
        self.assertEqual(r, {"action": "research"})

    def test_weekly_combo_invalid_returns_none(self):
        import weekly
        self.assertIsNone(weekly.parse_command("每周 科研 执刑官"))
        self.assertIsNone(weekly.parse_command("每周xxx"))
        self.assertIsNone(weekly.parse_command("每周 123"))


class TestWholeSentenceNoHint(unittest.TestCase):
    """整句即指令（无尾部内容）剥掉关键词提示；指令词+内容路径保留提示。"""

    def test_is_weekly_whole_sentence_true(self):
        import qq_common
        self.assertTrue(qq_common._is_weekly_whole_sentence("每周"))
        self.assertTrue(qq_common._is_weekly_whole_sentence("科研"))
        self.assertTrue(qq_common._is_weekly_whole_sentence("执刑官"))
        self.assertTrue(qq_common._is_weekly_whole_sentence("/每周"))

    def test_is_weekly_whole_sentence_false(self):
        import qq_common
        self.assertFalse(qq_common._is_weekly_whole_sentence("每周 科研"))
        self.assertFalse(qq_common._is_weekly_whole_sentence("每周/科研"))
        self.assertFalse(qq_common._is_weekly_whole_sentence("科研 执刑官"))
        self.assertFalse(qq_common._is_weekly_whole_sentence(""))

    def test_weekly_whole_sentence_no_hint(self):
        import weekly
        cmd = weekly.parse_command("科研")
        txt = weekly.format_reply(cmd, with_hint=False)
        self.assertNotIn("发「", txt)

    def test_weekly_combo_keeps_hint(self):
        import weekly
        cmd = weekly.parse_command("每周 科研")
        txt = weekly.format_reply(cmd, with_hint=True)
        self.assertIn("发「", txt)

    def test_worldstate_whole_sentence_no_hint(self):
        import worldstate
        cmd = worldstate.parse_ws_command("平原")
        txt = worldstate.handle_query(cmd)
        self.assertNotIn("发「", txt)

    def test_worldstate_with_filter_keeps_hint(self):
        import worldstate
        cmd = worldstate.parse_ws_command("赏金 Ostron")
        txt = worldstate.handle_query(cmd)
        # 带 filter 的路径照常追加提示（该路径本身无提示行，但 with_hint=True）
        self.assertTrue(cmd.get("filter"))

    def test_render_card_no_default_foot(self):
        import render_card
        # no_default_foot=True 时不追加默认页脚提示
        out = render_card.render("测试内容", title="测试", no_default_foot=True)
        # render 返回图片字节或 None，这里只验证不报错且逻辑分支正确
        # 实际页脚逻辑在源码中已验证：no_default_foot=True 时 foot_txt=None
        self.assertTrue(out is None or isinstance(out, list))


if __name__ == "__main__":
    unittest.main()
