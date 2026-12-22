#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""沉沦之地奖励动态读取回归：从当周 JSON 读奖励、英文转中文、缺失降级。"""
import json
import os
import tempfile
import unittest
from pathlib import Path

import weekly


class TestDescentReward(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.rewards_file = Path(self.tmpdir.name) / "rewards.json"
        self.old_env = os.environ.get("WS_DESCENTS_REWARDS_FILE")
        os.environ["WS_DESCENTS_REWARDS_FILE"] = str(self.rewards_file)
        # 造一座 21 关塔：每关只给层号，便于数奖励行。
        self.tower = {"descents": [{
            "name": "炼狱 1", "active": True, "expiry": 0,
            "challenges": [{"index": i, "mode": "歼灭", "challenge": ""}
                           for i in range(1, 22)],
        }]}
        # 当周奖励样本：只有 4 层有奖励，含资源/赋能/钢铁精华。
        self.sample = {
            "week_of": "12/14/2026",
            "rewards": {
                "2": {"normal": "50x Vosfor", "steel": "15x Maphica"},
                "6": {"normal": "Arcane Fury", "steel": "Arcane Concentration"},
                "18": {"normal": "3x 10,000 Credits", "steel": "25x Steel Essence"},
                "21": {"normal": "Secondary Arcane Adapter", "steel": "Omni Forma Blueprint"},
            },
        }

    def tearDown(self):
        if self.old_env is None:
            os.environ.pop("WS_DESCENTS_REWARDS_FILE", None)
        else:
            os.environ["WS_DESCENTS_REWARDS_FILE"] = self.old_env
        self.tmpdir.cleanup()

    def _write(self, data):
        self.rewards_file.write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def test_reward_from_json(self):
        self._write(self.sample)
        text = weekly._fmt_descent(self.tower)
        lines = text.splitlines()
        for floor in (2, 6, 18, 21):
            idx = next(i for i, s in enumerate(lines)
                       if s.strip().startswith("%02d " % floor))
            self.assertTrue(lines[idx + 1].strip().startswith("普 "),
                            "第 %d 层缺普通奖励" % floor)
        # 无奖励的层紧跟关卡行后不是奖励行
        for floor in (1, 3, 5, 19):
            idx = next(i for i, s in enumerate(lines)
                       if s.strip().startswith("%02d " % floor))
            self.assertFalse(lines[idx + 1].strip().startswith("普 "))

    def test_reward_count_four(self):
        self._write(self.sample)
        lines = weekly._fmt_descent(self.tower).splitlines()
        self.assertEqual(sum(1 for s in lines if s.strip().startswith("普 ")), 4)
        self.assertEqual(sum(1 for s in lines if s.strip().startswith("钢 ")), 4)

    def test_english_to_chinese(self):
        self._write(self.sample)
        text = weekly._fmt_descent(self.tower)
        self.assertIn("荧尘", text)        # Vosfor
        self.assertIn("怒火核", text)      # Maphica
        self.assertIn("赋能·狂怒", text)    # Arcane Fury
        self.assertIn("钢铁精华", text)    # Steel Essence
        self.assertIn("现金", text)        # Credits
        self.assertIn("次要武器赋能槽连接器", text)  # Secondary Arcane Adapter

    def test_missing_json_degrades_clean(self):
        # 无 JSON 文件：只列关卡、不显示奖励、不报错。
        if self.rewards_file.exists():
            self.rewards_file.unlink()
        text = weekly._fmt_descent(self.tower)
        self.assertIn("沉沦之地", text)
        self.assertIn("01 歼灭", text)
        self.assertNotIn("普 ", text)
        self.assertNotIn("钢 ", text)

    def test_broken_json_degrades_clean(self):
        self.rewards_file.write_text("not json", encoding="utf-8")
        text = weekly._fmt_descent(self.tower)
        self.assertIn("沉沦之地", text)
        self.assertNotIn("普 ", text)

    def test_unknown_item_keeps_english(self):
        # 未命中映射的物品保留英文原文，不硬造中文。
        self._write({"rewards": {"2": {"normal": "99x MysteryItem", "steel": ""}}})
        text = weekly._fmt_descent(self.tower)
        self.assertIn("MysteryItem", text)

    def test_empty_data(self):
        self.assertIn("没有数据", weekly._fmt_descent({"descents": []}))


if __name__ == "__main__":
    unittest.main()
