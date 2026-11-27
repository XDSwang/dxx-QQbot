# -*- coding: utf-8 -*-
"""「未到场」类栏目倒计时的离线单元测试（不联网）。

背景（2026-11-27 实测缺陷）：worldstate._fmt_voidtrader 在 active=False 时
用 _fmt_left(expiry) 渲染「后抵达」，而 expiry 是【离场】时刻（到访 48 小时），
导致商人 22:00 已经到场，推送却写「1天23小时后抵达」，整体偏移一个到访周期。
修复：抽出 _arrive_text(activation) 供商人 / 瓦奇娅 / 信使前哨共用，
已过点回「应已抵达」、取不到回「未知」。

本测试锁死三件事防回归：
①倒计时只能按 activation 算，绝不能回退到 expiry；
②三种分支文案（未来 / 已过点 / 取不到）符合约定；
③三个栏目口径一致，不各写一套。
激活方式：`python3 -m unittest test_ws_voidtrader` 或直接运行本文件。
"""
import os
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import worldstate as ws


# 一个到访周期的长度（商人 / 瓦奇娅均为抵达后 48 小时离场）
VISIT_SECONDS = 48 * 3600


def _vt(active, activation=None, expiry=None, location="Strata 中继站", inventory=None):
    """构造一条最小 voidTrader 记录，只为验证渲染口径。"""
    node = {"active": active, "location": location, "inventory": inventory or []}
    if activation is not None:
        node["activation"] = activation
    if expiry is not None:
        node["expiry"] = expiry
    return {"voidTrader": node}


class TestArriveText(unittest.TestCase):
    """_arrive_text：未来 / 已过点 / 取不到 三种分支。"""

    def test_future_returns_countdown(self):
        out = ws._arrive_text(time.time() + 1800)
        # 30 分钟整，跨秒边界可能落到 29分59秒，两者都算对
        self.assertRegex(out, r"^(29|30)分\d+秒 后抵达$")

    def test_past_returns_arrived(self):
        self.assertEqual(ws._arrive_text(time.time() - 300), "应已抵达")

    def test_at_now_returns_arrived(self):
        self.assertEqual(ws._arrive_text(time.time() - 0.001), "应已抵达")

    def test_none_returns_unknown(self):
        self.assertEqual(ws._arrive_text(None), "未知")

    def test_empty_string_returns_unknown(self):
        self.assertEqual(ws._arrive_text(""), "未知")

    def test_iso_string_accepted(self):
        """数据源给 ISO 字符串时也要能算（冒号格式同样被 _to_epoch 接住）。"""
        iso = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() + 3600))
        self.assertTrue(ws._arrive_text(iso).endswith("后抵达"))

    def test_millisecond_timestamp_accepted(self):
        ms = int((time.time() + 1800) * 1000)
        self.assertTrue(ws._arrive_text(ms).endswith("后抵达"))


class TestVoidTraderActive(unittest.TestCase):
    """商人在场分支：只报地点与商品，不出现倒计时。"""

    def test_active_shows_location_and_items(self):
        out = ws._fmt_voidtrader(_vt(
            True,
            inventory=[{"item": "领袖 蓝图", "ducats": 500, "credits": 100000},
                       {"item": "沙暴 蓝图"}],
        ))
        lines = out.splitlines()
        self.assertEqual(lines[0], "🛸 虚空商人（白老头）：已在 Strata 中继站")
        self.assertIn("领袖 蓝图 · 500 杜卡德 / 100000 现金", out)
        self.assertIn("沙暴 蓝图", out)
        self.assertNotIn("后抵达", out)

    def test_active_without_inventory_single_line(self):
        out = ws._fmt_voidtrader(_vt(True))
        self.assertEqual(out.splitlines(), ["🛸 虚空商人（白老头）：已在 Strata 中继站"])

    def test_missing_node_returns_lack(self):
        self.assertEqual(ws._fmt_voidtrader({}), "🛸 虚空商人（白老头）：数据缺失")


class TestVoidTraderNotActive(unittest.TestCase):
    """未到场分支：本次 bug 的防回归核心 —— 只能用 activation。"""

    def setUp(self):
        self.now = time.time()
        self.activation = self.now + 1800              # 30 分钟后抵达
        self.expiry = self.activation + VISIT_SECONDS  # 到场 48 小时后离场

    def test_countdown_uses_activation_not_expiry(self):
        """activation 与 expiry 相差 48 小时，输出必须落在 30 分钟量级。"""
        out = ws._fmt_voidtrader(_vt(False, self.activation, self.expiry))
        self.assertRegex(out, r"分\d+秒 后抵达")
        self.assertNotIn("天", out)      # 错用 expiry 会算出「2天0小时0分」
        self.assertNotIn("小时", out)
        self.assertIn("（地点 Strata 中继站）", out)

    def test_stale_data_says_arrived(self):
        """数据比现实慢几分钟（到达时刻刚过）：如实说「应已抵达」。"""
        out = ws._fmt_voidtrader(_vt(False, self.now - 300, self.expiry))
        self.assertIn("应已抵达", out)
        self.assertNotIn("后抵达", out)

    def test_missing_activation_never_falls_back_to_expiry(self):
        """activation 缺失时只能回「未知」，绝不允许拿 expiry 顶上。"""
        out = ws._fmt_voidtrader(_vt(False, None, self.expiry))
        self.assertIn("未知", out)
        self.assertNotIn("后抵达", out)
        self.assertNotIn("天", out)


class TestVarziaNotActive(unittest.TestCase):
    """瓦奇娅未到场：字段本来就对，锁住「不能变回 expiry、不能出现已结束」。"""

    def test_countdown_uses_activation(self):
        now = time.time()
        out = ws._fmt_varzia({"varzia": {
            "active": False,
            "activation": now + 86400,
            "expiry": now + 86400 + VISIT_SECONDS,
        }})
        self.assertIn("未到场", out)
        self.assertIn("后抵达", out)
        self.assertNotIn("已结束", out)

    def test_missing_activation_returns_unknown(self):
        out = ws._fmt_varzia({"varzia": {"active": False}})
        self.assertEqual(out, "💎 瓦奇娅：未到场 · 未知")

    def test_stale_data_says_arrived(self):
        out = ws._fmt_varzia({"varzia": {"active": False, "activation": time.time() - 60}})
        self.assertIn("应已抵达", out)


class TestOutpostNotActive(unittest.TestCase):
    """信使前哨：口径与商人统一，取不到时不拼「未知」。"""

    def test_not_active_countdown_uses_activation(self):
        out = ws._fmt_outpost({"sentientOutpost": {
            "active": False, "activation": time.time() + 7200}})
        self.assertIn("未活跃", out)
        self.assertIn("后抵达", out)
        self.assertNotIn("未知", out)

    def test_not_active_without_activation_hides_countdown(self):
        out = ws._fmt_outpost({"sentientOutpost": {"active": False}})
        self.assertEqual(out, "📡 信使前哨：未活跃")

    def test_active_shows_location(self):
        out = ws._fmt_outpost({"sentientOutpost": {"active": True, "location": "地球"}})
        self.assertEqual(out, "📡 信使前哨：活跃 · 地点 地球")

    def test_missing_node_returns_lack(self):
        self.assertIn("信使前哨", ws._fmt_outpost({}))


if __name__ == "__main__":
    unittest.main()
