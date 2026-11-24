"""ZK 词条筛选离线单元测试：简写拆分 / 指令解析 / 拍卖筛选 / 回复文案。

不联网：把 wm.http_get 换成返回构造数据的假函数。
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import wm
import qq_common


def _auction(price, attrs, buyout=True, status="ingame"):
    """构造一条拍卖：attrs 是 url_name 列表，price 兼作卖家昵称后缀。"""
    return {
        "closed": False,
        "buyout_price": price if buyout else None,
        "starting_price": price,
        "quantity": 1,
        "owner": {"ingame_name": "s%d" % price, "status": status, "last_seen": None},
        "item": {"weapon_url_name": "braton",
                 "attributes": [{"url_name": a} for a in attrs]},
    }


class TestSplitStats(unittest.TestCase):
    def test_joined_stats(self):
        weapon, groups, label = wm.split_riven_stat_filter("布拉玛双爆多")
        self.assertEqual(weapon, "布拉玛")
        self.assertEqual(groups, [("critical_chance",), ("critical_damage",), ("multishot",)])
        self.assertEqual(label, "双爆+多")

    def test_spaced_stats(self):
        weapon, groups, _ = wm.split_riven_stat_filter("布拉玛 双爆 多")
        self.assertEqual(weapon, "布拉玛")
        self.assertEqual(len(groups), 3)

    def test_no_stats(self):
        weapon, groups, label = wm.split_riven_stat_filter("布拉玛")
        self.assertEqual((weapon, groups, label), ("布拉玛", [], ""))

    def test_weapon_name_ending_with_alias_kept(self):
        # 以简写字结尾但前缀翻不出武器名：整串当武器名，不能误剥
        self.assertEqual(wm.split_riven_stat_filter("寒冰"), ("寒冰", [], ""))

    def test_longest_alias_first(self):
        # 「触发时间」不能被「触发」先吃掉
        _, groups, label = wm.split_riven_stat_filter("布莱顿 触发时间")
        self.assertEqual(groups, [("status_duration",)])
        self.assertEqual(label, "触发时间")

    def test_duplicate_alias_deduped(self):
        # 「双爆」已含暴击几率，再写「爆率」不重复计一组
        _, groups, _ = wm.split_riven_stat_filter("布莱顿 双爆 爆率")
        self.assertEqual(groups, [("critical_chance",), ("critical_damage",)])

    def test_english_weapon_with_stats(self):
        weapon, groups, _ = wm.split_riven_stat_filter("Tigris 双爆 多")
        self.assertEqual(weapon, "Tigris")
        self.assertEqual(len(groups), 3)


class TestParseCommand(unittest.TestCase):
    def test_riven_with_stats(self):
        cmd = wm.parse_command("zk 布拉玛 双爆多")
        self.assertEqual(cmd["type"], "riven")
        self.assertEqual(cmd["name"], "布拉玛")
        self.assertEqual(cmd["stat_label"], "双爆+多")
        self.assertEqual(len(cmd["stat_groups"]), 3)

    def test_riven_without_stats(self):
        cmd = wm.parse_command("ZK Tigris")
        self.assertEqual(cmd["name"], "Tigris")
        self.assertNotIn("stat_groups", cmd)

    def test_item_not_split(self):
        # 词条简写只对紫卡生效，物品查询原样保留名字
        cmd = wm.parse_command("wm 布莱顿 双爆多")
        self.assertEqual(cmd["type"], "item")
        self.assertEqual(cmd["name"], "布莱顿 双爆多")
        self.assertNotIn("stat_groups", cmd)

    def test_zk_joined_without_space(self):
        # ASCII 缩写紧贴中文武器名：zk凤殁 等价于 zk 凤殁
        cmd = wm.parse_command("zk凤殁")
        self.assertEqual(cmd["type"], "riven")
        self.assertEqual(cmd["name"], "凤殁")
        self.assertEqual(qq_common.is_wm_command("zk凤殁"), True)

    def test_wm_joined_without_space(self):
        # 英文物品名同样支持无空格连写
        cmd = wm.parse_command("wmBoltor")
        self.assertEqual(cmd["type"], "item")
        self.assertEqual(cmd["name"], "Boltor")

    def test_chinese_trigger_requires_space(self):
        # 中文触发词不参与连写：「紫卡分析」不能被拆成 紫卡+分析 抢走独立功能
        head, _ = wm.wm_split_command_head("紫卡分析", qq_common.WORD_TRIGGERS)
        self.assertIsNone(head)
        self.assertEqual(qq_common.is_wm_command("紫卡分析"), False)

    def test_joined_uses_longest_ascii_head(self):
        # translate 与 trans 并存时取最长，避免 trans 抢先命中
        head, name = wm.wm_split_command_head("translate凤殁", qq_common.WORD_TRIGGERS)
        self.assertEqual(head, "translate")
        self.assertEqual(name, "凤殁")


class TestFetchRivenFilter(unittest.TestCase):
    def setUp(self):
        self._old_source = wm.SOURCE
        self._old_http = wm.http_get
        wm.SOURCE = "warframe"          # 跳过 mock 分支，直接走被替换的 http_get

    def tearDown(self):
        wm.SOURCE = self._old_source
        wm.http_get = self._old_http

    def _patch(self, auctions):
        wm.http_get = lambda path, params=None: {"payload": {"auctions": auctions}}

    def test_full_and_partial(self):
        self._patch([
            _auction(100, ["critical_chance", "critical_damage", "multishot"]),
            _auction(200, ["critical_chance"]),
            _auction(300, ["heat_damage"]),
        ])
        groups = [("critical_chance",), ("critical_damage",), ("multishot",)]
        r = wm.fetch_riven("braton", groups, "双爆+多")
        self.assertEqual(r["count"], 1)
        self.assertEqual(r["orders"][0]["price"], 100)
        self.assertEqual(r["orders"][0]["hitCount"], 3)
        self.assertIn("全命中 1 条", r["filterNote"])
        self.assertIn("部分命中 1 条", r["filterNote"])
        self.assertIn("该武器在售 3 条", r["filterNote"])

    def test_no_full_match_returns_no_price(self):
        self._patch([_auction(200, ["critical_chance"]),
                     _auction(300, ["heat_damage"])])
        groups = [("critical_chance",), ("critical_damage",), ("multishot",)]
        r = wm.fetch_riven("braton", groups, "双爆+多")
        self.assertEqual(r["count"], 0)
        self.assertEqual(r["orders"], [])
        self.assertIsNone(r["price"])
        self.assertIn("全命中 0 条", r["filterNote"])

    def test_no_filter_keeps_old_behavior(self):
        self._patch([_auction(100, ["heat_damage"])])
        r = wm.fetch_riven("braton")
        self.assertEqual(r["count"], 1)
        self.assertNotIn("filterNote", r)


class TestReplyText(unittest.TestCase):
    def test_no_full_match_hint(self):
        result = {"served": "fresh", "en": "braton", "zh": "布莱顿", "entry": {
            "type": "riven", "name": "braton", "zh": "布莱顿",
            "data": {"price": None, "count": 0, "orders": [], "stats": {},
                     "priceBasis": "none", "url": "https://warframe.market/auctions/riven/braton",
                     "filterNote": "筛选：双爆+多（全命中 0 条；部分命中 5 条，最低 200 铂金；该武器在售 9 条）"},
            "source": "https://warframe.market/auctions/riven/braton",
            "lastUpdated": "2026-11-23T00:00:00Z", "ts": 0,
        }}
        text = wm.reply_body(result)
        self.assertIn("筛选：双爆+多", text)
        self.assertIn("没有同时满足全部词条的挂单", text)


if __name__ == "__main__":
    unittest.main()
