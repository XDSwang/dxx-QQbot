#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""沉沦之地 21 关塔奖励渲染回归：有奖励的层带普/钢两栏，无奖励层不带。"""
import unittest

import weekly


class TestDescentReward(unittest.TestCase):
    def setUp(self):
        # 造一座 21 关塔：每关只给层号，模式固定，便于数奖励行。
        self.tower = {"descents": [{
            "name": "炼狱 1", "active": True, "expiry": 0,
            "challenges": [{"index": i, "mode": "歼灭", "challenge": ""}
                           for i in range(1, 22)],
        }]}
        self.text = weekly._fmt_descent(self.tower)
        self.lines = self.text.splitlines()

    def test_reward_floors_have_normal_and_steel(self):
        # 2/4/6/9/11/13/16/18/20/21 共 10 层，每层普、钢各一行。
        for floor in (2, 4, 6, 9, 11, 13, 16, 18, 20, 21):
            with self.subTest(floor=floor):
                self.assertIn("普 ", self.text)
                idx = next(i for i, s in enumerate(self.lines)
                           if s.strip().startswith("%02d " % floor))
                self.assertTrue(self.lines[idx + 1].strip().startswith("普 "),
                                "第 %d 层缺普通奖励" % floor)
                # 普通奖励可能折行，钢铁行紧跟其后（中间最多 1 行折行）。
                steel_lines = [s.strip() for s in self.lines[idx + 2:idx + 5]]
                self.assertTrue(any(s.startswith("钢 ") for s in steel_lines),
                                "第 %d 层缺钢铁奖励" % floor)

    def test_no_reward_floors_are_clean(self):
        # 1/3/5/7/8/10/12/14/15/17/19 无奖励，关卡行的下一行不能是奖励行。
        for floor in (1, 3, 5, 7, 8, 10, 12, 14, 15, 17, 19):
            with self.subTest(floor=floor):
                idx = next(i for i, s in enumerate(self.lines)
                           if s.strip().startswith("%02d " % floor))
                next_line = self.lines[idx + 1].strip()
                self.assertFalse(next_line.startswith("普 "),
                                 "第 %d 层不该有奖励" % floor)
                self.assertFalse(next_line.startswith("钢 "),
                                 "第 %d 层不该有奖励" % floor)

    def test_reward_count_is_ten(self):
        # 整座塔恰好 10 个奖励层，普、钢各 10 行（折行可能另计，故用 startswith 精确数）。
        normal = sum(1 for s in self.lines if s.strip().startswith("普 "))
        steel = sum(1 for s in self.lines if s.strip().startswith("钢 "))
        self.assertEqual(normal, 10)
        self.assertEqual(steel, 10)

    def test_steel_essence_and_arcana(self):
        # 钢铁 18 层=钢铁精华×25，普通 20 层=夜灵赋能×3，21 层普通=Forma/连接器。
        self.assertIn("钢铁精华×25", self.text)
        self.assertIn("夜灵赋能×3", self.text)
        self.assertIn("Forma蓝图/武器赋能槽连接器", self.text)

    def test_empty_data(self):
        self.assertIn("没有数据", weekly._fmt_descent({"descents": []}))


if __name__ == "__main__":
    unittest.main()
