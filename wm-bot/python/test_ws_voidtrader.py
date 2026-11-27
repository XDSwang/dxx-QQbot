# -*- coding: utf-8 -*-
"""「未到场」类栏目倒计时的离线单元测试（不联网）。

背景（2026-11-27 实测缺陷）：worldstate._fmt_voidtrader 在 active=False 时
用 _fmt_left(expiry) 渲染「后抵达」，而 expiry 是【离场】时刻（到访 48 小时），
导致商人 22:00 已经到场，推送却写「1天23小时后抵达」，整体偏移一个到访周期。
修复：抽出 _arrive_text(activation) 供商人 / 瓦奇娅 / 信使前哨共用，
已过点回「应已抵达」、取不到回「未知」。

本测试锁死四件事防回归：
①倒计时只能按 activation 算，绝不能回退到 expiry；
②三种分支文案（未来 / 已过点 / 取不到）符合约定；
③三个栏目口径一致，不各写一套；
④在场时商品全量列出（当初硬截前 10 件，40 件漏 30 件），按宽度自适应每行最多三件，
  仅精简模式截断。
激活方式：`python3 -m unittest test_ws_voidtrader` 或直接运行本文件。
"""
import os
import re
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
    """商人在场分支：报地点、总件数与全部商品，不出现倒计时。"""

    def test_active_shows_location_and_items(self):
        out = ws._fmt_voidtrader(_vt(
            True,
            inventory=[{"item": "领袖 蓝图", "ducats": 500, "credits": 100000},
                       {"item": "沙暴 蓝图"}],
        ))
        lines = out.splitlines()
        self.assertEqual(lines[0], "🛸 虚空商人（白老头）：已在 Strata 中继站（共 2 件）")
        self.assertIn("领袖 蓝图 500杜/10万", out)
        self.assertIn("沙暴 蓝图", out)
        self.assertEqual(len(lines), 2)          # 两件都很短，装在同一行
        self.assertNotIn("后抵达", out)

    def test_active_without_inventory_single_line(self):
        out = ws._fmt_voidtrader(_vt(True))
        self.assertEqual(out.splitlines(), ["🛸 虚空商人（白老头）：已在 Strata 中继站"])

    def test_missing_node_returns_lack(self):
        self.assertEqual(ws._fmt_voidtrader({}), "🛸 虚空商人（白老头）：数据缺失")


class TestWanAndShortItem(unittest.TestCase):
    """_money_short 现金压缩 / _vt_item_short 单件短文本。"""

    def test_money_units(self):
        self.assertEqual(ws._money_short(100000), "10万")
        self.assertEqual(ws._money_short(275000), "27.5万")
        self.assertEqual(ws._money_short(5000), "5千")
        self.assertEqual(ws._money_short(150), "1.5百")
        self.assertEqual(ws._money_short(99), "99")
        self.assertIsNone(ws._money_short(None))

    def test_item_short_with_both_prices(self):
        self.assertEqual(
            ws._vt_item_short({"item": "压迫点 Prime", "ducats": 385, "credits": 300000}),
            "压迫点 Prime 385杜/30万")

    def test_item_short_without_price(self):
        self.assertEqual(ws._vt_item_short({"item": "沙暴 蓝图"}), "沙暴 蓝图")


class TestVoidTraderFullList(unittest.TestCase):
    """全量列出 + 宽度自适应：一件都不能漏（修复前硬截前 10 件，40 件漏 30 件）。"""

    @staticmethod
    def _inv(n):
        return [{"item": "物品%02d" % i, "ducats": 100 + i, "credits": 50000}
                for i in range(1, n + 1)]

    def test_all_40_listed(self):
        out = ws._fmt_voidtrader(_vt(True, inventory=self._inv(40)))
        for i in range(1, 41):
            self.assertIn("物品%02d" % i, out)
        self.assertIn("（共 40 件）", out)
        self.assertNotIn("未显示", out)          # 全量时不该有省略提示

    def test_rows_within_width(self):
        """每行估算宽度不超过上限 —— 超了卡片会折行，把尾巴挤到下一行。"""
        rows = ws._vt_rows(self._inv(40))
        self.assertTrue(all(ws._vt_text_weight(r) <= ws.VT_ROW_WEIGHT for r in rows))

    def test_short_names_pack_three(self):
        """短名字三件一行放得下。"""
        items = [{"item": "甲", "ducats": 1, "credits": 1000} for _ in range(3)]
        self.assertEqual(len(ws._vt_rows(items)), 1)

    def test_long_names_fall_back_to_two(self):
        """超长名字不硬塞三件，自动降为两件一行。"""
        items = [{"item": "很长的物品名字测试用例", "ducats": 100, "credits": 100000}
                 for _ in range(3)]
        self.assertGreater(len(ws._vt_rows(items)), 1)

    def test_same_kind_grouped(self):
        """同类型商品相邻：靠 icon 判类型，MOD 组整体排在武器组之前。"""
        items = [
            {"item": "甲武器", "ducats": 100, "credits": 50000,
             "icon": "https://x/StoreIcons/Weapons/a.png!00"},
            {"item": "乙卡片", "ducats": 100, "credits": 50000,
             "icon": "https://x/Cards/Images/Melee/b.jpg!00"},
            {"item": "丙武器", "ducats": 100, "credits": 50000,
             "icon": "https://x/StoreIcons/Weapons/c.png!00"},
            {"item": "丁卡片", "ducats": 100, "credits": 50000,
             "icon": "https://x/Cards/Images/Rifle/d.jpg!00"},
        ]
        pos = [text for text, _ in ws._vt_ordered_pieces(items)]
        last_card = max(n for n, t in enumerate(pos) if "卡片" in t)
        first_weapon = min(n for n, t in enumerate(pos) if "武器" in t)
        self.assertLess(last_card, first_weapon)   # 两条卡片都排在武器之前（组内聚在一起）

    def test_short_items_first(self):
        """短件先排：同一类型里名字短的排在前面，长件留到后面补空位。"""
        items = [{"item": "超长的商品名字示例", "ducats": 1, "credits": 50000},
                 {"item": "短", "ducats": 1, "credits": 50000}]
        self.assertIn("短", ws._vt_rows(items)[0])

    def test_pack_never_loses_or_duplicates(self):
        """装填只重排，不得丢件或重复。"""
        out = "\n".join(ws._vt_rows(self._inv(40)))
        for i in range(1, 41):
            self.assertEqual(out.count("物品%02d" % i), 1)

    def test_rows_capped_at_max_and_says_missing(self):
        """件数再多也不超过 VT_MAX_ROWS 行正文，并把真漏掉的件数写清楚。"""
        out = ws._fmt_voidtrader(_vt(True, inventory=self._inv(120)))
        lines = out.splitlines()
        self.assertLessEqual(len(lines), ws.VT_MAX_ROWS + 1)     # 标题 + 正文
        self.assertIn("未显示（已满 %d 行）" % ws.VT_MAX_ROWS, out)
        shown = sum(r.count("｜") + 1 for r in lines[1:] if not r.strip().startswith("……"))
        missing = int(re.search(r"另有 (\d+) 件未显示", out).group(1))
        self.assertEqual(shown + missing, 120)                   # 一件不多一件不少

    def test_compact_mode_limits_and_notes(self):
        """一次查很多类型时走精简模式：只列 6 件并注明剩余，避免刷屏。"""
        old = ws._COMPACT
        ws._COMPACT = True
        try:
            out = ws._fmt_voidtrader(_vt(True, inventory=self._inv(40)))
            self.assertIn("另有 34 件未显示", out)
            self.assertIn("物品06", out)
            self.assertNotIn("物品07", out)
        finally:
            ws._COMPACT = old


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
