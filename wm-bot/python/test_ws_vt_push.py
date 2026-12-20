# -*- coding: utf-8 -*-
"""商人周期推送门槛的防回归测试（不联网）。

背景（2026-12-11 用户反馈）：群里商人到来前，推送多出两条——
①商人已离场后仍发「x 后抵达」的倒计时；②商人刚 active、商品接口还没回填时
又发一条「已在某地」的空壳。用户要的只有一条：到来 + 具体商品。

修复：monitor_text._parts_of 对 voidtrader 加 _push_worthy 门槛，
只有「active 且 inventory 非空」才进周期推送；用户主动查询不受影响。

锁死四件事：
①离场不推；②空壳不推；③到场有货才推且正文含商品；④门槛不外溢到别的栏目。
激活方式：`python3 -m unittest test_ws_vt_push` 或直接运行本文件。
"""
import os
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from qbot.common import monitor_text as text


def _state(active, inventory=None, activation=None):
    vt = {"active": active, "location": "Strata 中继站", "inventory": inventory or []}
    vt["activation"] = activation if activation is not None else time.time() + 3600
    return {"voidTrader": vt, "dailyDeals": []}


class TestVoidTraderPushGate(unittest.TestCase):
    """_parts_of 里商人的三种形态。"""

    def test_left_trader_is_not_pushed(self):
        """离场（只剩抵达倒计时）不进推送。"""
        parts = text._parts_of(_state(False), {"voidtrader"})
        self.assertEqual(parts, [])

    def test_active_without_inventory_is_not_pushed(self):
        """已到场但商品还没回填：空壳不推。"""
        parts = text._parts_of(_state(True, inventory=[]), {"voidtrader"})
        self.assertEqual(parts, [])

    def test_active_with_inventory_is_pushed(self):
        """到场且有商品：推，且正文含商品名与件数。"""
        st = _state(True, inventory=[
            {"item": "领袖 蓝图", "ducats": 500, "credits": 100000},
            {"item": "高阶 卡片", "ducats": 300, "credits": 50000},
        ])
        parts = text._parts_of(st, {"voidtrader"})
        self.assertEqual(len(parts), 1)
        t, body = parts[0]
        self.assertEqual(t, "voidtrader")
        self.assertIn("已在", body)
        self.assertIn("共 2 件", body)
        self.assertIn("领袖 蓝图", body)
        self.assertNotIn("后抵达", body)

    def test_gate_does_not_leak_to_other_columns(self):
        """别的栏目照常进推送，门槛只作用于商人。"""
        parts = text._parts_of(_state(False), {"voidtrader", "daily"})
        types = [t for t, _ in parts]
        self.assertNotIn("voidtrader", types)
        self.assertIn("daily", types)


class TestWorthyDirect(unittest.TestCase):
    """_push_worthy 的返回值口径。"""

    def test_left(self):
        self.assertFalse(text._push_worthy("voidtrader", _state(False)))

    def test_empty_shell(self):
        self.assertFalse(text._push_worthy("voidtrader", _state(True, inventory=[])))

    def test_active_with_items(self):
        self.assertTrue(text._push_worthy(
            "voidtrader", _state(True, inventory=[{"item": "x", "ducats": 1}])))

    def test_other_columns_always_true(self):
        self.assertTrue(text._push_worthy("daily", _state(False)))
        self.assertTrue(text._push_worthy("fissures", {}))

    def test_missing_node_is_false(self):
        self.assertFalse(text._push_worthy("voidtrader", {}))


if __name__ == "__main__":
    unittest.main(verbosity=2)
