"""紫卡错字别名自动学习离线单元测试：唯一高置信候选判定 / 独立 JSON 落盘 / 解析生效。

全部使用临时别名文件，不污染 data/riven_typo_aliases.json，不联网。
"""
import json
import os
import sys
import tempfile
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
        wm.RIVEN_TYPO_ALIASES_FILE = self.path
        wm._RIVEN_TYPO_ALIASES_CACHE = (None, None)

    def tearDown(self):
        wm.RIVEN_TYPO_ALIASES_FILE = self.orig_file
        wm._RIVEN_TYPO_ALIASES_CACHE = self.orig_cache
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
        self.assertEqual(wm.normalize_riven_prime_abbrev("葬明p"), "葬铭 Prime")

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
        self.assertEqual(wm.get_riven_typo_aliases()["葬明"], "葬铭")
        # 非紫卡指令（wm）不自动加别名
        r2 = {"served": "error", "permanent": True, "errorMsg": "未收录",
              "raw": "葬名", "cmd_type": "item"}
        wm.format_reply(r2)
        self.assertEqual(wm.get_riven_typo_aliases(), {"葬名": "葬铭", "葬明": "葬铭"})

    def test_learned_alias_survives_reload(self):
        wm.auto_learn_riven_typo("葬明 Prime", ["葬铭 Prime"])
        wm._RIVEN_TYPO_ALIASES_CACHE = (None, None)
        self.assertEqual(wm.normalize_riven_prime_abbrev("0洗葬明p"), "0洗葬铭 Prime")
        # 已归一后不再重复触发自动学习
        self.assertIsNone(wm.auto_learn_riven_typo(
            wm.normalize_riven_prime_abbrev("葬明 Prime"),
            wm.suggest_close_names(wm.normalize_riven_prime_abbrev("葬明 Prime"))))


if __name__ == "__main__":
    unittest.main()
