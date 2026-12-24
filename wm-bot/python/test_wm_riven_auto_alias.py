"""紫卡错字别名自动学习离线单元测试：唯一高置信候选判定 / 独立 JSON 落盘 / 解析生效。

全部使用临时别名文件，不污染 data/riven_typo_aliases.json，不联网。
"""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import wm


class TestRivenAutoAlias(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "riven_typo_aliases.json"
        self.orig_file = wm.RIVEN_TYPO_ALIASES_FILE
        self.orig_cache = wm._RIVEN_TYPO_ALIASES_CACHE
        self.orig_usage = wm.KEYWORD_USAGE_FILE
        wm.RIVEN_TYPO_ALIASES_FILE = self.path
        wm._RIVEN_TYPO_ALIASES_CACHE = (None, None)
        wm.KEYWORD_USAGE_FILE = Path(self.tmp.name) / "keyword_usage.json"

    def tearDown(self):
        wm.RIVEN_TYPO_ALIASES_FILE = self.orig_file
        wm._RIVEN_TYPO_ALIASES_CACHE = self.orig_cache
        wm.KEYWORD_USAGE_FILE = self.orig_usage
        self.tmp.cleanup()

    def test_default_alias_fallback_when_file_missing_or_broken(self):
        self.assertEqual(wm.get_riven_typo_aliases(), {"葬名": "葬铭"})
        self.path.write_text("{not json", encoding="utf-8")
        wm._RIVEN_TYPO_ALIASES_CACHE = (None, None)
        self.assertEqual(wm.get_riven_typo_aliases(), {"葬名": "葬铭"})

    def test_save_alias_idempotent_and_no_overwrite(self):
        self.assertTrue(wm.save_riven_typo_alias("葬明", "葬铭"))
        self.assertFalse(wm.save_riven_typo_alias("葬明", "葬铭"))
        self.assertFalse(wm.save_riven_typo_alias("葬明", "其它"))
        d = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(d, {"葬名": "葬铭", "葬明": "葬铭"})

    def test_auto_learn_unique_high_confidence_candidate(self):
        got = wm.auto_learn_riven_typo("葬明 Prime", ["葬铭 Prime"])
        self.assertEqual(got, ("葬明", "葬铭"))
        self.assertEqual(wm.get_riven_typo_aliases()["葬明"], "葬铭")
        # 别名只用于提示，不改写查询归一
        self.assertEqual(wm.normalize_riven_prime_abbrev("葬明p"), "葬明 Prime")
        self.assertIsNotNone(wm.resolve_riven_weapon_name("葬明p")[2])
        self.assertEqual(wm.riven_typo_hints("葬明 Prime"), ["葬铭 Prime"])

    def test_auto_learn_requires_unique_candidate(self):
        self.assertIsNone(wm.auto_learn_riven_typo("葬明 Prime", []))
        self.assertIsNone(wm.auto_learn_riven_typo("葬明 Prime", ["葬铭 Prime", "葬名 Prime"]))
        self.assertFalse(self.path.exists())

    def test_auto_learn_rejects_low_confidence(self):
        cases = [
            ("葬明铭 Prime", ["葬铭 Prime"]),   # 长度不同
            ("埋铭 Prime", ["葬铭 Prime"]),     # 首字不同
            ("葬冥铭 Prime", ["葬铭 Prime"]),   # 长度不同
            ("葬明x Prime", ["葬铭 Prime"]),    # 含非中文
            ("葬铭 Prime", ["葬名 Prime"]),     # 错词本身是词库本体名（葬铭）
            ("托里德普 Prime", ["托里德 Prime"]),  # 长度不同，候选不唯一/不满足
        ]
        for seed, close in cases:
            self.assertIsNone(wm.auto_learn_riven_typo(seed, close), (seed, close))
        self.assertFalse(self.path.exists())

    def test_auto_learn_requires_translatable_candidate(self):
        self.assertIsNone(wm.auto_learn_riven_typo("葬明 Prime", ["不存在的武器 Prime"]))
        self.assertFalse(self.path.exists())

    def test_format_reply_auto_learn_on_riven_error_only(self):
        r = {"served": "error", "permanent": True, "errorMsg": "未收录「葬明p」",
             "raw": "葬明p", "cmd_type": "riven", "variant": "reroll0"}
        text = wm.format_reply(r)
        self.assertIn("是不是想查", text)
        self.assertIn("已自动记住「葬明」→「葬铭」", text)
        self.assertIn("仅用于提示", text)
        self.assertEqual(wm.get_riven_typo_aliases()["葬明"], "葬铭")
        # 非紫卡指令（wm）不自动加别名
        r2 = {"served": "error", "permanent": True, "errorMsg": "未收录",
              "raw": "葬名", "cmd_type": "item"}
        wm.format_reply(r2)
        self.assertEqual(wm.get_riven_typo_aliases(), {"葬名": "葬铭", "葬明": "葬铭"})

    def test_learned_alias_survives_reload_as_hint_only(self):
        wm.auto_learn_riven_typo("葬明 Prime", ["葬铭 Prime"])
        wm._RIVEN_TYPO_ALIASES_CACHE = (None, None)
        self.assertEqual(wm.riven_typo_hints("葬明 Prime"), ["葬铭 Prime"])
        # 重载后仍不改写查询：错词进入失败提示分支，不直接查成 Epitaph Prime
        self.assertIsNotNone(wm.resolve_riven_weapon_name("0洗葬明p")[2])
        r = {"served": "error", "permanent": True, "errorMsg": "未收录",
             "raw": "葬明p", "cmd_type": "riven", "variant": "reroll0"}
        self.assertIn("zk 0洗 葬铭 Prime", wm.format_reply(r))
        # 已记住后不再重复触发自动学习
        self.assertIsNone(wm.auto_learn_riven_typo(
            "葬明 Prime", wm.suggest_close_names("葬明 Prime")))

    def test_typo_query_never_calls_fetch_riven(self):
        # 核心红线：错误同音字只提示，绝不代用户发真实查询请求
        from unittest import mock
        wm.auto_learn_riven_typo("葬明 Prime", ["葬铭 Prime"])
        with mock.patch.object(wm, "fetch_riven") as mocked:
            r = wm.query_variant("riven", "0洗葬明p", "reroll0")
            self.assertEqual(r["served"], "error")
            mocked.assert_not_called()
            r2 = wm.query_variant("riven", "0洗葬名p", "reroll0")
            self.assertEqual(r2["served"], "error")
            mocked.assert_not_called()
        # 用户发正确名称才真正查询
        with mock.patch.object(wm, "fetch_riven", return_value={"orders": []}) as mocked:
            r3 = wm.query_variant("riven", "0洗葬铭p", "reroll0")
            self.assertEqual(r3["served"], "fresh")
            mocked.assert_called_once()
            self.assertEqual(mocked.call_args[0][0], "Epitaph Prime")

    def test_item_branch_typo_hint_and_no_fetch(self):
        from unittest import mock
        with mock.patch.object(wm, "fetch_item") as mocked:
            r = wm.get_cached_or_refresh("item", "葬名p")
            self.assertEqual(r["served"], "error")
            mocked.assert_not_called()
        text = wm.format_reply({"served": "error", "permanent": True,
                                "errorMsg": r["errorMsg"], "raw": "葬名p",
                                "cmd_type": "item"})
        self.assertIn("是不是想查", text)
        self.assertIn("WM 葬铭 Prime", text)

    def test_typo_prefix_guard_both_branches(self):
        from unittest import mock
        with mock.patch.object(wm, "fetch_item") as m_item, \
                mock.patch.object(wm, "fetch_riven") as m_riven:
            r_item = wm.get_cached_or_refresh("item", "托里德普p")
            r_riven = wm.query_variant("riven", "0洗托里德普p", "reroll0")
            self.assertEqual(r_item["served"], "error")
            self.assertEqual(r_riven["served"], "error")
            m_item.assert_not_called()
            m_riven.assert_not_called()
        t_item = wm.format_reply({"served": "error", "permanent": True,
                                  "errorMsg": r_item["errorMsg"], "raw": "托里德普p",
                                  "cmd_type": "item"})
        t_riven = wm.format_reply({"served": "error", "permanent": True,
                                   "errorMsg": r_riven["errorMsg"], "raw": "托里德普p",
                                   "cmd_type": "riven", "variant": "reroll0"})
        self.assertIn("  · WM 托里德", t_item)
        self.assertIn("  · zk 0洗 托里德", t_riven)
        # 正确名称仍正常查询，不误伤
        with mock.patch.object(wm, "fetch_riven", return_value={"orders": []}) as mocked:
            r_ok = wm.query_variant("riven", "0洗托里德p", "reroll0")
            self.assertEqual(r_ok["served"], "fresh")
            mocked.assert_called_once()
            self.assertEqual(mocked.call_args[0][0], "Torid")

    def test_multi_candidate_hints_usage_sorted_and_cap(self):
        base = wm.keyword_typo_hints("丧铭 Prime")
        self.assertEqual(base, ["丧钟 Prime", "葬铭 Prime"])
        self.assertLessEqual(len(wm.keyword_typo_hints("丧铭 Prime", limit=20)), 20)
        self.assertEqual(wm.record_keyword_usage("葬铭 Prime"), 1)
        self.assertEqual(wm.record_keyword_usage("葬铭 Prime"), 2)
        self.assertEqual(wm.get_keyword_usage()["葬铭 Prime"], 2)
        self.assertEqual(wm.keyword_typo_hints("丧铭 Prime"), ["葬铭 Prime", "丧钟 Prime"])
        text = wm.format_reply({"served": "error", "permanent": True, "errorMsg": "mock",
                                "raw": "丧铭p", "cmd_type": "riven", "variant": "reroll0"})
        self.assertLess(text.index("zk 0洗 葬铭 Prime"), text.index("zk 0洗 丧钟 Prime"))


class TestPrimeAbbrevItemBranch(unittest.TestCase):
    """物品与紫卡共用 p/pr→Prime 简写，防止「压迫点p」落到普通版个位数报价。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.orig_cache = wm.CACHE_FILE
        self.orig_usage = wm.KEYWORD_USAGE_FILE
        wm.CACHE_FILE = Path(self.tmp.name) / "cache.json"
        wm.KEYWORD_USAGE_FILE = Path(self.tmp.name) / "keyword_usage.json"

    def tearDown(self):
        wm.CACHE_FILE = self.orig_cache
        wm.KEYWORD_USAGE_FILE = self.orig_usage
        self.tmp.cleanup()

    def test_prime_abbrev_on_item_resolves_primed_mod(self):
        cases = {
            "压迫点p": ("Primed Pressure Point", "压迫点 Prime"),
            "压迫点pr": ("Primed Pressure Point", "压迫点 Prime"),
            "持久力p": ("Primed Continuity", "持久力 Prime"),
            "抵近射击pr": ("Primed Point Blank", "抵近射击 Prime"),
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(wm.resolve_query_name(raw), expected + (None,))

    def test_prime_abbrev_does_not_break_exact_names(self):
        self.assertEqual(wm.resolve_query_name("压迫点"), ("Pressure Point", "压迫点", None))
        self.assertEqual(wm.resolve_query_name("压迫点 Prime"),
                         ("Primed Pressure Point", "压迫点 Prime", None))
        self.assertEqual(wm.resolve_query_name("Pressure Point"),
                         ("Pressure Point", "压迫点", None))

    def test_item_query_with_prime_abbrev_skips_base_item_cache(self):
        from unittest import mock
        now = int(time.time() * 1000)
        cache = {"entries": {
            "item:pressure point": {
                "type": "item", "name": "Pressure Point", "zh": "压迫点",
                "data": {"price": 1, "orders": [{"seller": "low", "price": 1}]},
                "lastUpdated": "2026-12-24T00:00:00Z", "ts": now, "status": "ok",
            },
            "item:primed pressure point": {
                "type": "item", "name": "Primed Pressure Point", "zh": "压迫点 Prime",
                "data": {"price": 30, "orders": [{"seller": "real", "price": 30}]},
                "lastUpdated": "2026-12-24T00:00:00Z", "ts": now, "status": "ok",
            },
        }}
        wm.CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
        with mock.patch.object(wm, "fetch_item") as mocked:
            r = wm.get_cached_or_refresh("item", "压迫点p")
            mocked.assert_not_called()
        self.assertEqual(r["en"], "Primed Pressure Point")
        self.assertEqual(r["entry"]["data"]["price"], 30)


if __name__ == "__main__":
    unittest.main()
