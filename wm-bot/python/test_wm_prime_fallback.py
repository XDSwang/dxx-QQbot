# -*- coding: utf-8 -*-
"""WM 查询 Prime 回退的离线单元测试（不联网）。

背景（2026-11-25 用户拍板）：普通版武器/战甲在 WM 不可交易（「wm 伯斯顿」
连试 burston / burston_set 全 404），WM 上真正有订单的是 Prime 整套
（burston_prime_set）。修复：非 prime 输入补第三候选 base_prime_set，
命中时回复带「已自动查 Prime 整套」注记，避免用户以为查的是原词。
"""
import os
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import wm


def _orders_payload(prices):
    """构造 /v2/orders/item/<slug> 的最小返回：卖单若干。"""
    data = [{"type": "sell", "platinum": p, "quantity": 1,
             "user": {"ingameName": "seller%d" % i, "status": "ingame",
                      "lastSeen": "2026-11-25T00:00:00Z"}}
            for i, p in enumerate(prices)]
    return {"data": data}


class TestPrimeFallbackCandidates(unittest.TestCase):
    """候选序列：非 prime 输入带 base_prime_set 兜底；prime/部件输入不受影响。"""

    def test_plain_name_appends_prime_set(self):
        self.assertEqual(wm.item_slug_candidates("Burston"),
                         ["burston", "burston_set", "burston_prime_set"])

    def test_prime_input_unchanged(self):
        self.assertEqual(wm.item_slug_candidates("Burston Prime"),
                         ["burston_prime_set", "burston_prime"])

    def test_part_input_unchanged(self):
        self.assertEqual(wm.item_slug_candidates("Burston Prime Barrel"),
                         ["burston_prime_barrel"])

    def test_robust_prime_still_first_for_prime_names(self):
        self.assertEqual(wm.item_slug_candidates("Robust")
                         and wm.item_slug_candidates("Boltor"),
                         ["boltor", "boltor_set", "boltor_prime_set"])


class TestFetchItemPrimeFallback(unittest.TestCase):
    """fetch_item：本名/套装 404 后回退 prime_set 命中，回复带注记。"""

    def setUp(self):
        self._old_source, self._old_http = wm.SOURCE, wm.http_get
        self._old_slug = wm.load_json(wm.SLUG_FILE, {})
        wm.SOURCE = "warframe"
        wm.save_json(wm.SLUG_FILE, {})          # 清局部 slug 缓存，走完整候选链

    def tearDown(self):
        wm.SOURCE, wm.http_get = self._old_source, self._old_http
        wm.save_json(wm.SLUG_FILE, self._old_slug)

    def test_fallback_hit_prime_set_with_note(self):
        seen = []

        def fake_get(path, params=None):
            seen.append(path)
            if path.endswith("burston") or path.endswith("burston_set"):
                raise wm.ItemNotFound("物品不存在 %s" % path)
            if path.endswith("burston_prime_set"):
                return _orders_payload([30, 25])
            raise AssertionError("不应请求其它 slug: %s" % path)

        wm.http_get = fake_get
        data = wm.fetch_item("Burston")
        self.assertEqual(seen, ["/v2/orders/item/burston",
                                "/v2/orders/item/burston_set",
                                "/v2/orders/item/burston_prime_set"])
        self.assertIn("已自动查 Prime 整套", data.get("filterNote", ""))
        self.assertIn("不可交易", data.get("filterNote", ""))
        self.assertTrue(data["url"].endswith("burston_prime_set"))
        self.assertEqual(data["orders"][0]["price"], 25)

    def test_direct_prime_hit_has_no_note(self):
        """Prime 输入正常命中：无回退注记。"""

        def fake_get(path, params=None):
            self.assertTrue(path.endswith("burston_prime_set"))
            return _orders_payload([99])

        wm.http_get = fake_get
        data = wm.fetch_item("Burston Prime")
        self.assertNotIn("filterNote", data)

    def test_no_prime_variant_still_reports_not_found(self):
        """连 prime_set 也不存在：照旧报「找不到可交易物品」并已列全部候选。"""

        def fake_get(path, params=None):
            raise wm.ItemNotFound("物品不存在 %s" % path)

        wm.http_get = fake_get
        with self.assertRaises(wm.ItemNotFound) as ctx:
            wm.fetch_item("Burston")
        self.assertIn("burston_prime_set", str(ctx.exception))


class TestArcaneWordOrder(unittest.TestCase):
    """「赋能XX」语序与词库「XX 赋能」互认，不被短子串「复仇」截胡。"""

    def test_arcane_prefix_word_order(self):
        self.assertEqual(wm.resolve_query_name("赋能复仇者"),
                         ("Arcane Avenger", "赋能复仇者", None))
        self.assertEqual(wm.resolve_query_name("赋能充沛"),
                         ("Arcane Energize", "赋能充沛", None))
        self.assertEqual(wm.resolve_query_name("复仇者 赋能"),
                         ("Arcane Avenger", "复仇者 赋能", None))

    def test_rank5_variant_uses_arcane_target(self):
        cmd = wm.parse_command("wm 满级赋能复仇者")
        self.assertEqual(cmd["variant"], "rank5")
        with mock.patch.object(wm, "fetch_item", return_value={"price": 80, "orders": []}) as fi:
            wm.query_variant("item", cmd["name"], cmd["variant"])
        self.assertEqual(fi.call_args[0][0], "Arcane Avenger")
        self.assertEqual(fi.call_args[1]["variant"], "rank5")


class TestLexiconWordOrderFamilies(unittest.TestCase):
    """词库修饰词前置/后置、间隔号等多族语序变体均走精确匹配，不被短子串截胡。"""

    def test_primed_prefix_word_order(self):
        """Primed 模组「PrimeXX」应命中 Primed XX，不落到普通版。"""
        cases = {
            "Prime压迫点": "Primed Pressure Point",
            "Prime 压迫点": "Primed Pressure Point",
            "Primed压迫点": "Primed Pressure Point",
            "Prime持久力": "Primed Continuity",
            "Prime川流不息": "Primed Flow",
            "Prime低温弹头": "Primed Cryo Rounds",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(wm.resolve_query_name(raw)[0], expected)

    def test_arcane_dot_and_suffix_word_order(self):
        """「赋能·XX」去间隔号或倒装为「XX赋能」都应命中具体赋能。"""
        for raw in ("赋能·卫士", "赋能卫士", "卫士赋能"):
            with self.subTest(raw=raw):
                self.assertEqual(wm.resolve_query_name(raw)[0], "Arcane Bodyguard")
        self.assertEqual(wm.resolve_query_name("主武充能赋能")[0],
                         "Arcane Primary Charger")

    def test_other_modifier_word_order_families(self):
        """遗物、秘奥头盔、镀层等修饰词族倒装同样命中精确词条。"""
        cases = {
            "遗物古纪H2": "Lith H2 Relic",
            "秘奥头盔震击": "Arcane Thrak Helmet",
            "地狱弹膛镀层": "Galvanized Hell",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(wm.resolve_query_name(raw)[0], expected)


if __name__ == "__main__":
    unittest.main()
