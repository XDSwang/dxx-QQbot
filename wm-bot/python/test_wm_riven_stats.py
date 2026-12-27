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

    def test_non_command_abbrev_stays_silent(self):
        # wmr / wmz 不是合法指令：不能被 wm 前缀吃掉当成物品查（群友本意是聊天/别的写法）。
        for s in ("wmr 0洗托里德", "wmr0洗杀格", "wmz xxx", "赋能", "满级搜索", "搜索"):
            self.assertFalse(qq_common.is_wm_command(s), s)
        # 合法连写（名字首字母大写或中文）不受影响
        for s in ("zk凤殁", "wmBoltor", "translate凤殁", "zk 托里德", "wm 托里德"):
            self.assertTrue(qq_common.is_wm_command(s), s)

    def test_joined_uses_longest_ascii_head(self):
        # translate 与 trans 并存时取最长，避免 trans 抢先命中
        head, name = wm.wm_split_command_head("translate凤殁", qq_common.WORD_TRIGGERS)
        self.assertEqual(head, "translate")
        self.assertEqual(name, "凤殁")


class TestWholeWordLexicon(unittest.TestCase):
    def test_short_abbrev_not_hit_inside_riven_name(self):
        # 紫卡名 Cori-cronican 里的 cr 不能被裸子串当成「星币」缩写抢走整串翻译。
        # 中文武器名子串匹配应正常命中 Dual Toxocyst。
        self.assertEqual(wm.resolve_query_name("毒囊双枪 Cori-cronican")[0], "Dual Toxocyst")
        self.assertEqual(wm.resolve_query_name("毒囊双枪 Feva-toxido")[0], "Dual Toxocyst")

    def test_short_abbrev_still_hits_as_standalone_word(self):
        # 独立输入 cr 仍应命中星币（完整词匹配，不误伤正常缩写查询）
        self.assertEqual(wm.lookup_i18n("cr")["en"], "cr")
        self.assertEqual(wm.lookup_i18n("cr")["zh"], "星币")

    def test_hyphen_weapon_name_still_hits(self):
        # 自带连字符的武器名不能被完整词匹配破坏
        self.assertEqual(wm.lookup_i18n("mk1-braton")["en"], "MK1-Braton")

    def test_prime_suffix_not_truncated(self):
        # Prime 后缀不能被基础名截胡
        self.assertEqual(wm.lookup_i18n("螺钉步枪Prime")["en"], "Boltor Prime")

    def test_zk_riven_name_with_variant(self):
        # 图中形态：zk 0洗 武器名+紫卡名 → 解析出武器 + reroll0 变体，翻译到正确武器
        cmd = wm.parse_command("zk 0洗 毒囊双枪 Cori-cronican")
        self.assertEqual(cmd["type"], "riven")
        self.assertEqual(cmd["variant"], "reroll0")
        self.assertEqual(wm.resolve_query_name(cmd["name"])[0], "Dual Toxocyst")


class TestRivenWeaponName(unittest.TestCase):
    def test_english_riven_name_stripped(self):
        # 全英文武器名+紫卡名：紫卡名无翻译，应剥掉只留武器名（否则 slug 拼错 → HTTP 400）
        for text, want in (("Torid Riven", "Torid"),
                           ("Dual Toxocyst Cori-cronican", "Dual Toxocyst"),
                           ("Torid-Riven", "Torid"),
                           ("Dual Toxocyst Feva-toxido", "Dual Toxocyst")):
            en, zh, err = wm.resolve_riven_weapon_name(text)
            self.assertIsNone(err, text)
            self.assertEqual(en, want, text)
            self.assertEqual(wm.riven_slug(en), wm.riven_slug(want), text)

    def test_chinese_form_unchanged(self):
        # 中文武器名+紫卡名形态保持原行为（翻译阶段靠子串命中已能剥紫卡名）
        self.assertEqual(wm.resolve_riven_weapon_name("毒囊双枪 Cori-cronican")[0],
                         "Dual Toxocyst")

    def test_multiword_weapon_still_whole(self):
        # 合法多词武器名靠最长命中整体保住，不被基础名截胡
        self.assertEqual(wm.resolve_riven_weapon_name("Boltor Prime Set")[0],
                         "Boltor Prime Set")

    def test_item_path_not_regressed(self):
        # 物品查询路径必须原样：Torid Prime 不能被基础名截胡成 Torid
        self.assertEqual(wm.resolve_query_name("Torid Prime")[0], "Torid Prime")
        self.assertEqual(wm.resolve_query_name("Boltor Prime Set")[0], "Boltor Prime Set")

    def test_prime_abbrev_in_zk_variant(self):
        # 群友高频写法：0洗 与武器名连写或空格均可；p / pr 归一为 Prime。
        # 正确的名称才落到 Epitaph Prime（紫卡族 epitaph）。
        inputs = ("zk 0洗葬铭p", "zk 0洗葬铭pr", "zk 0洗 葬铭 p",
                  "zk 0洗 葬铭pr", "zk 0洗葬铭 PR")
        for s in inputs:
            cmd = wm.parse_command(s)
            self.assertEqual(cmd["type"], "riven", s)
            self.assertEqual(cmd["variant"], "reroll0", s)
            en, zh, err = wm.resolve_riven_weapon_name(cmd["name"])
            self.assertIsNone(err, s)
            self.assertEqual(en, "Epitaph Prime", s)
            self.assertEqual(zh, "葬铭 Prime", s)
            self.assertEqual(wm.riven_slug(en), "epitaph", s)

    def test_known_typo_never_auto_queries(self):
        # 同音错字（含已进别名表的「葬名」）绝不直接归一去查询，只提示可能真名
        for s in ("zk 0洗葬名p", "zk 0洗葬名pr", "zk 0洗 葬名 p", "zk 0洗 葬名pr"):
            cmd = wm.parse_command(s)
            en, zh, err = wm.resolve_riven_weapon_name(cmd["name"])
            self.assertIsNotNone(err, s)
            self.assertNotEqual(en, "Epitaph Prime", s)
            r = {"served": "error", "permanent": True, "errorMsg": err,
                 "raw": cmd["name"], "cmd_type": "riven", "variant": cmd["variant"]}
            self.assertIn("zk 0洗 葬铭 Prime", wm.format_reply(r), s)

    def test_prime_abbrev_english_and_no_false_positive(self):
        # 英文武器名 + 空格 + p / pr 也展开；单独 p / 英文词尾字母不误当简写。
        # resolve 阶段按词库命中：Torid 无 Prime 条目，紫卡按武器族归档仍落 Torid。
        self.assertEqual(wm.normalize_riven_prime_abbrev("torid p"), "torid Prime")
        self.assertEqual(wm.normalize_riven_prime_abbrev("torid pr"), "torid Prime")
        self.assertEqual(wm.resolve_riven_weapon_name("torid p")[0], "Torid")
        self.assertEqual(wm.resolve_riven_weapon_name("torid pr")[0], "Torid")
        # 纯英文未命中词库时原样返回（既有行为），且不被当成 Prime 简写展开
        self.assertEqual(wm.normalize_riven_prime_abbrev("p"), "p")
        self.assertEqual(wm.resolve_riven_weapon_name("p")[0], "p")
        self.assertEqual(wm.normalize_riven_prime_abbrev("Epitaph"), "Epitaph")
        self.assertEqual(wm.normalize_riven_prime_abbrev("葬铭 Prime"), "葬铭 Prime")

    def test_item_path_unchanged_by_prime_abbrev(self):
        # 简写归一只接紫卡路径，物品查询不受影响
        self.assertEqual(wm.resolve_query_name("Torid Prime")[0], "Torid Prime")
        self.assertEqual(wm.resolve_query_name("葬铭 Prime")[0], "Epitaph Prime")
        self.assertIsNone(wm.resolve_query_name("葬名p")[0])


class TestWmItemsLexicon(unittest.TestCase):
    def _item(self, slug, en, zh):
        return {"slug": slug, "i18n": {"en": {"name": en}, "zh-hans": {"name": zh}}}

    def test_blueprint_adds_weapon_body(self):
        # 蓝图条目额外补本体键：凤殁蓝图 -> Phenmor/凤殁，供紫卡按本体归档查询
        entries = wm.wm_items_build_entries([
            self._item("phenmor_blueprint", "Phenmor Blueprint", "凤殁 蓝图")])
        self.assertEqual(entries["phenmor"]["en"], "Phenmor")
        self.assertEqual(entries["phenmor"]["zh"], "凤殁")
        self.assertEqual(entries["phenmor"]["slug"], "phenmor")

    def test_body_entry_not_overwritten(self):
        # 本体条目已存在时不被蓝图去后缀覆盖（本体优先）
        entries = wm.wm_items_build_entries([
            self._item("phenmor", "Phenmor", "凤殁"),
            self._item("phenmor_blueprint", "Phenmor Blueprint", "凤殁 蓝图")])
        self.assertEqual(entries["phenmor"]["slug"], "phenmor")

    def test_plain_item_keeps_name(self):
        # 非蓝图条目原样收录，不被误去后缀
        entries = wm.wm_items_build_entries([
            self._item("secura_dual_cestra", "Secura Dual Cestra", "保障·锡斯特双枪")])
        self.assertEqual(entries["secura dual cestra"]["slug"], "secura_dual_cestra")
        self.assertNotIn("secura dual", entries)

    def test_zh_to_en_uses_wfm_entry(self):
        # 补充条目进词库后，中文名能翻到紫卡本体名
        import json
        import tempfile
        from pathlib import Path
        tmp = tempfile.mkdtemp()
        path = Path(tmp) / "lexicon.json"
        path.write_text(json.dumps({"entries": {
            "phenmor": {"en": "Phenmor", "zh": "凤殁", "src": "wfm-items", "slug": "phenmor"}}}),
            encoding="utf-8")
        original = wm._lexicon_path
        wm._lexicon_path = lambda: path
        try:
            self.assertEqual(wm.translate_zh_to_en("凤殁"), "Phenmor")
        finally:
            wm._lexicon_path = original

    def test_sync_survives_community_source_failure(self):
        # 社区源(GitHub raw)失败时，WM items 仍能单独完成同步
        import json
        import tempfile
        from pathlib import Path
        tmp = tempfile.mkdtemp()
        wm.DATA_DIR = Path(tmp)
        old_fetch, old_lex, old_data = wm._lexicon_fetch_json, wm.wm_items_fetch, wm.DATA_DIR
        wm._lexicon_fetch_json = lambda fn: (_ for _ in ()).throw(RuntimeError("raw 超时"))
        wm.wm_items_fetch = lambda: [self._item("phenmor_blueprint", "Phenmor Blueprint", "凤殁 蓝图")]
        try:
            ok, msg = wm.sync_lexicon()
            self.assertTrue(ok)
            self.assertIn("凤殁", json.loads((Path(tmp) / "lexicon.json").read_text(encoding="utf-8"))
                          .get("entries", {}).get("phenmor", {}).get("zh", ""))
            self.assertIn("社区源失败", msg)
        finally:
            wm._lexicon_fetch_json, wm.wm_items_fetch, wm.DATA_DIR = old_fetch, old_lex, old_data

    def test_sync_fails_when_both_sources_down(self):
        # 两源都失败时返回 False，不落空词库
        import tempfile
        from pathlib import Path
        wm.DATA_DIR = Path(tempfile.mkdtemp())
        old_fetch, old_lex, old_data = wm._lexicon_fetch_json, wm.wm_items_fetch, wm.DATA_DIR
        wm._lexicon_fetch_json = lambda fn: (_ for _ in ()).throw(RuntimeError("raw 超时"))
        wm.wm_items_fetch = lambda: (_ for _ in ()).throw(RuntimeError("WM 超时"))
        try:
            ok, msg = wm.sync_lexicon()
            self.assertFalse(ok)
            self.assertIn("两源都不可用", msg)
        finally:
            wm._lexicon_fetch_json, wm.wm_items_fetch, wm.DATA_DIR = old_fetch, old_lex, old_data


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

    def test_only_reachable_cheapest_ten(self):
        # 明细只列游戏中/在线里最低 10 条；离线一律忽略（哪怕价格最低）
        self._patch([
            _auction(100, [], status="ingame"),
            _auction(200, [], status="ingame"),
            _auction(300, [], status="ingame"),
            _auction(50, [], status="online"),
            _auction(90, [], status="online"),
            _auction(1, [], status="offline"),        # 离线最低价，必须被忽略
        ])
        r = wm.fetch_riven("braton")
        self.assertEqual(r["count"], 5)               # 5 条可联系全部列出（不足 10）
        self.assertEqual([o["price"] for o in r["orders"]], [50, 90, 100, 200, 300])
        self.assertEqual(r["price"], 50)              # 默认最低价 = 可联系里最低
        self.assertEqual(r["stats"]["offline"], 1)    # 概览仍统计离线总数，只是不列出

    def test_cheapest_ten_caps_at_ten(self):
        # 超过 10 条时只列最低 10 条，且离线/太久没登录的不混入
        rows = [{"price": p, "status": "ingame", "rank": 0, "bidOnly": False}
                for p in range(100, 85, -1)]          # 100..86 共 15 条
        rows.append({"price": 1, "status": "offline", "rank": 2, "bidOnly": False})
        offers = wm.select_reachable_offers(rows)
        picked = wm.select_cheapest_offers(offers)
        self.assertEqual(len(picked), 10)
        self.assertEqual([o["price"] for o in picked], list(range(86, 96)))

    def test_price_stats_reference(self):
        # 参考价按可联系报价算：中位/众数(并列取低)/平均/最高；竞价起拍价不拉歪样本
        offers = [
            {"price": 100, "bidOnly": False}, {"price": 100, "bidOnly": False},
            {"price": 100, "bidOnly": False}, {"price": 200, "bidOnly": False},
            {"price": 300, "bidOnly": False},
            {"price": 1, "bidOnly": True},              # 起拍价：有可买样本时不参与统计
        ]
        s = wm.compute_price_stats(offers)
        self.assertEqual(s["sample_count"], 5)         # 只算 5 条一口价
        self.assertEqual(s["min"], 100)
        self.assertEqual(s["median"], 100)
        self.assertEqual(s["mode"], 100)
        self.assertEqual(s["mode_count"], 3)
        self.assertEqual(s["average"], 160)            # (100*3+200+300)/5
        self.assertEqual(s["highest"], 300)

    def test_price_stats_mode_tie_takes_lower(self):
        offers = [{"price": p, "bidOnly": False} for p in (50, 50, 70, 70, 90)]
        self.assertEqual(wm.compute_price_stats(offers)["mode"], 50)

    def test_auction_request_uses_price_sort(self):
        # 拍卖搜索必须带 sort_by=price_asc：WM 默认批次只回 100 条且排序不定，
        # 不加会把正常价位挂单挤出，导致最低价被天价单顶到 10000（见装机现场 DXX01 65p 缺失）。
        seen = {}
        def fake_get(path, params=None):
            seen["path"] = path
            seen["params"] = params
            return {"payload": {"auctions": [_auction(65, ["heat_damage"])]}}
        wm.http_get = fake_get
        wm.fetch_riven("strun")
        self.assertEqual(seen["path"], "/v1/auctions/search")
        self.assertEqual(seen["params"]["sort_by"], "price_asc")
        self.assertEqual(seen["params"]["weapon_url_name"], "strun")


class TestReplyText(unittest.TestCase):
    def test_no_full_match_hint(self):
        result = {"served": "fresh", "en": "braton", "zh": "布莱顿", "entry": {
            "type": "riven", "name": "braton", "zh": "布莱顿",
            "data": {"price": None, "count": 0, "orders": [], "stats": {},
                     "url": "https://warframe.market/auctions/riven/braton",
                     "filterNote": "筛选：双爆+多（全命中 0 条；部分命中 5 条，最低 200 铂金；该武器在售 9 条）"},
            "source": "https://warframe.market/auctions/riven/braton",
            "lastUpdated": "2026-11-23T00:00:00Z", "ts": 0,
        }}
        text = wm.reply_body(result)
        self.assertIn("筛选：双爆+多", text)
        self.assertIn("没有同时满足全部词条的挂单", text)

    def test_order_quantity_label(self):
        """明细行数量须带「数量」二字，避免把 ×1 误读成价格 1。"""
        result = {"served": "fresh", "en": "Volatile Rebound", "zh": "易爆反弹", "entry": {
            "type": "item", "name": "Volatile Rebound", "zh": "易爆反弹",
            "data": {"price": 8, "count": 1, "orders": [
                {"seller": "hunluan1", "price": 8, "quantity": 1, "status": "ingame"}],
                "stats": {"ingame": 1, "online": 0, "offline": 0},
                "totalCount": 1,
                "stats_ref": {"min": 8, "median": 8, "mode": 8, "mode_count": 1,
                              "average": 8, "highest": 8, "sample_count": 1}},
            "source": "https://warframe.market/items/volatile_rebound",
            "lastUpdated": "2026-12-24T11:11:42Z", "ts": 0,
        }}
        text = wm.reply_body(result)
        self.assertIn("1. 🟢 hunluan1 — 8 铂金 数量×1", text)


class TestVariantFilter(unittest.TestCase):
    """变体筛选（0洗紫卡 / 满级赋能 / 光辉遗物）离线单测。"""

    def setUp(self):
        self._old_source = wm.SOURCE
        self._old_http = wm.http_get
        wm.SOURCE = "live"

    def tearDown(self):
        wm.SOURCE = self._old_source
        wm.http_get = self._old_http

    def test_parse_variant(self):
        self.assertEqual(wm.parse_variant("0洗托里德"), ("托里德", "reroll0"))
        self.assertEqual(wm.parse_variant("满级 Energize"), ("Energize", "rank5"))
        self.assertEqual(wm.parse_variant("托里德"), ("托里德", None))

    def test_parse_command_variant(self):
        self.assertEqual(wm.parse_command("zk 0洗 托里德"),
                         {"type": "riven", "name": "托里德", "force": False, "variant": "reroll0"})
        self.assertEqual(wm.parse_command("wm 满级 Energize"),
                         {"type": "item", "name": "Energize", "force": False, "variant": "rank5"})

    def test_order_matches_variant(self):
        self.assertTrue(wm._order_matches_variant({"rank": 5}, "rank5"))
        self.assertFalse(wm._order_matches_variant({"rank": 0}, "rank5"))
        self.assertTrue(wm._order_matches_variant({"subtype": "radiant"}, "rank5", True))
        self.assertFalse(wm._order_matches_variant({"subtype": "intact"}, "rank5", True))

    def test_fetch_riven_reroll0(self):
        def auction(price, rerolls, status="ingame"):
            a = _auction(price, [])
            a["item"]["re_rolls"] = rerolls
            a["owner"]["status"] = status
            return a
        wm.http_get = lambda path, params=None: {"payload": {"auctions": [
            auction(100, 0), auction(80, 5), auction(90, 0),
        ]}}
        r = wm.fetch_riven("braton", variant="reroll0")
        self.assertEqual(r["count"], 2)
        self.assertEqual([o["price"] for o in r["orders"]], [90, 100])
        self.assertIn("0洗", r["filterNote"])

    def test_fetch_item_rank5(self):
        def order(rank, price, status="ingame"):
            return {"type": "sell", "platinum": price, "rank": rank, "quantity": 1,
                    "user": {"ingameName": "s", "status": status, "lastSeen": None}}
        wm.http_get = lambda path, params=None: {"data": [order(0, 9), order(5, 99), order(5, 100)]}
        r = wm.fetch_item("arcane_energize", variant="rank5")
        self.assertEqual(r["count"], 2)
        self.assertEqual(sorted(o["price"] for o in r["orders"]), [99, 100])
        self.assertIn("满级", r["filterNote"])

    def test_fetch_item_relic_radiant_offline_fallback(self):
        def order(subtype, price):
            return {"type": "sell", "platinum": price, "subtype": subtype, "quantity": 1,
                    "user": {"ingameName": "s", "status": "offline", "lastSeen": None}}
        wm.http_get = lambda path, params=None: {"data": [order("intact", 5), order("radiant", 20)]}
        r = wm.fetch_item("axi_a1_relic", variant="rank5")
        self.assertEqual(r["price"], 20)
        self.assertTrue(r.get("offlineOnly"))
        self.assertIn("光辉", r["filterNote"])
        self.assertIn("离线", r["filterNote"])


class TestItemPartsName(unittest.TestCase):
    def test_guardian_parts_chinese_resolved(self):
        # 守护部件中文名为空、口语"头部/机体/系统"与词库不一致，须反查到真实部件条目
        for text, want in (("死亡魔方 头部", "Dethcube Prime Cerebrum"),
                           ("死亡魔方 机体", "Dethcube Prime Carapace"),
                           ("死亡魔方 系统", "Dethcube Prime Systems"),
                           ("死亡魔方 外壳", "Dethcube Prime Carapace"),
                           ("搬运者 Prime 头部", "Carrier Prime Cerebrum")):
            en, zh, err = wm.resolve_query_name(text)
            self.assertIsNone(err, text)
            self.assertEqual(en, want, text)

    def test_warframe_and_weapon_parts_resolved(self):
        # 战甲部件"头部"→neuroptics、武器部件"蓝图/枪管"须命中，不再只留主体
        for text, want in (("Ash Prime 头部", "Ash Prime Neuroptics"),
                           ("Boltor Prime 蓝图", "Boltor Prime Blueprint"),
                           ("Boltor Prime 枪管", "Boltor Prime Barrel")):
            self.assertEqual(wm.resolve_query_name(text)[0], want, text)

    def test_mixed_zh_en_form(self):
        # 中英混排"死亡魔方Prime 头部"同样能命中
        self.assertEqual(wm.resolve_query_name("死亡魔方Prime 头部")[0],
                         "Dethcube Prime Cerebrum")

    def test_no_part_word_falls_back(self):
        # 无部件词时回退原逻辑，普通物品名零回归
        for text, want in (("Torid Prime", "Torid Prime"),
                           ("Boltor Prime Set", "Boltor Prime Set"),
                           ("死亡魔方", "Dethcube"),
                           ("毒囊双枪 Cori-cronican", "Dual Toxocyst"),
                           ("系统重划", "System Reroute")):
            self.assertEqual(wm.resolve_query_name(text)[0], want, text)

    def test_existing_zh_parts_unchanged(self):
        # 词库已有中文名的部件保持原行为
        for text, want in (("Ash Prime 机体", "Ash Prime Chassis"),
                           ("Ash Prime 系统", "Ash Prime Systems"),
                           ("Ash Prime 头部神经光元", "Ash Prime Neuroptics")):
            self.assertEqual(wm.resolve_query_name(text)[0], want, text)

    def test_part_slug_no_set_suffix(self):
        # 部件条目已带部件词，slug 候选不应再拼 _set 多发一次请求
        self.assertEqual(wm.item_slug_candidates("Dethcube Prime Cerebrum"),
                         ["dethcube_prime_cerebrum"])
        self.assertEqual(wm.item_slug_candidates("Ash Prime Chassis"),
                         ["ash_prime_chassis"])


class TestRelatedQueryHints(unittest.TestCase):
    """相关查法提示：查询成功/失败都给同主体其他可查条目，紫卡与不相干输入零回归。"""

    def setUp(self):
        # 失败回复可能触发自动学习，隔离到临时别名文件，不污染真实词库
        import tempfile
        from pathlib import Path
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_file = wm.RIVEN_TYPO_ALIASES_FILE
        self._orig_cache = wm._RIVEN_TYPO_ALIASES_CACHE
        wm.RIVEN_TYPO_ALIASES_FILE = Path(self._tmp.name) / "riven_typo_aliases.json"
        wm._RIVEN_TYPO_ALIASES_CACHE = (None, None)

    def tearDown(self):
        wm.RIVEN_TYPO_ALIASES_FILE = self._orig_file
        wm._RIVEN_TYPO_ALIASES_CACHE = self._orig_cache
        self._tmp.cleanup()

    def test_hint_on_hit_same_body_parts(self):
        # 命中部件后提示同主体其他部件/蓝图，且排除当前条目本身
        hints = wm.related_query_hints("Dethcube Prime Cerebrum")
        text = "\n".join(hints)
        self.assertIn("相关查法", text)
        self.assertIn("Dethcube Prime Blueprint", text)
        self.assertIn("Dethcube Prime Carapace", text)
        self.assertNotIn("· WM Dethcube Prime Cerebrum\n", text)  # 当前条目不重复提示

    def test_hint_same_part_first(self):
        # 最接近的相关性：同部件蓝图排在整机之前
        hints = wm.related_query_hints("Ash Prime Chassis")
        first = next(x for x in hints if x.startswith("  · "))
        self.assertIn("Chassis Blueprint", first)

    def test_hint_on_miss口语词(self):
        # 查不到时口语词也能定位主体给例子
        hints = wm.related_query_hints("死亡魔方 脑壳")
        self.assertIn("Dethcube Prime", "\n".join(hints))

    def test_hint_on_miss_typo(self):
        # 查不到时拼错英文名也能定位主体
        hints = wm.related_query_hints("Dethcube Prime Cerebrumm")
        self.assertIn("Dethcube Prime Cerebrum", "\n".join(hints))

    def test_no_hint_for_irrelevant(self):
        # 完全不相干的输入不给提示（不瞎猜）
        self.assertEqual(wm.related_query_hints("asdfghjklxyz"), [])

    def test_error_reply_appends_hint(self):
        # 失败回复末尾追加提示（permanent 分支 + raw 注入）
        r = {"served": "error", "entry": None, "error": True, "permanent": True,
             "errorMsg": "未收录「死亡魔方 脑壳」", "raw": "死亡魔方 脑壳"}
        text = wm.format_reply(r)
        self.assertIn("未收录", text)
        self.assertIn("相关查法", text)

    def test_error_reply_no_hint_irrelevant(self):
        # 失败但输入不相干：只回报错、不附提示
        r = {"served": "error", "entry": None, "error": True, "permanent": True,
             "errorMsg": "未收录", "raw": "zzzznotaword"}
        self.assertNotIn("相关查法", wm.format_reply(r))

    def test_riven_reply_no_hint(self):
        # 紫卡查询不附部件提示（部件与拍卖无关）
        import time
        entry = {"type": "riven", "name": "Dethcube Prime Cerebrum",
                 "ts": int(time.time() * 1000), "lastUpdated": "2026-12-21",
                 "data": {"totalCount": 1, "orders": [],
                          "stats": {"ingame": 1, "online": 0}, "stats_ref": {}}}
        r = {"served": "cache", "entry": entry, "en": "Dethcube Prime Cerebrum"}
        self.assertNotIn("相关查法", wm.format_reply(r))

    def test_suggest_close_names_typo(self):
        # 同音/错字给最接近的本体名，不相干输入不瞎猜
        self.assertIn("葬铭", wm.suggest_close_names("葬名"))
        self.assertEqual(wm.suggest_close_names("zzzznotaword"), [])
        self.assertEqual(wm.suggest_close_names("p"), [])

    def test_error_reply_typo_hint_copyable_command(self):
        # 命中自有指令(zk 0洗)后仅关键词错：给可直接复制的纠错指令，保留原报错
        r = {"served": "error", "entry": None, "error": True, "permanent": True,
             "errorMsg": "未收录「葬明p」", "raw": "葬明p",
             "cmd_type": "riven", "variant": "reroll0"}
        text = wm.format_reply(r)
        self.assertIn("未收录", text)
        self.assertIn("是不是想查", text)
        self.assertIn("zk 0洗 葬铭 Prime", text)
        r_item = {"served": "error", "entry": None, "error": True, "permanent": True,
                  "errorMsg": "未收录「葬名」", "raw": "葬名",
                  "cmd_type": "item"}
        self.assertIn("WM 葬铭", wm.format_reply(r_item))

    def test_item_reply_has_hint(self):
        # 物品查询成功：正文带提示（卡片路径 reply_body 同样带）
        import time
        entry = {"type": "item", "name": "Dethcube Prime Cerebrum",
                 "ts": int(time.time() * 1000), "lastUpdated": "2026-12-21",
                 "data": {"totalCount": 1, "orders": [],
                          "stats": {"ingame": 0, "online": 0}, "stats_ref": {}}}
        r = {"served": "cache", "entry": entry, "en": "Dethcube Prime Cerebrum"}
        self.assertIn("相关查法", wm.format_reply(r))
        self.assertIn("相关查法", wm.reply_body(r))


class TestBareCommandSilent(unittest.TestCase):
    """裸指令（只发指令词、没带查询名）一律返回 None，由入口静默。"""

    def test_wm_zk_translate_bare_returns_none(self):
        for s in ("wm", "zk", "紫卡", "翻译", "translate", "trans",
                  "物品", "item", "riven", "card", "/报错"):
            with self.subTest(text=s):
                self.assertIsNone(wm.parse_command(s))

    def test_normal_commands_still_parse(self):
        # 带查询名的正常指令不受裸指令规则影响
        self.assertEqual(wm.parse_command("wm Boltor")["name"], "Boltor")
        self.assertEqual(wm.parse_command("zk 凤殁")["name"], "凤殁")
        self.assertEqual(wm.parse_command("翻译 玻利托")["name"], "玻利托")
        self.assertEqual(wm.parse_command("zk凤殁")["name"], "凤殁")
        self.assertEqual(wm.parse_command("wmBoltor")["name"], "Boltor")

    def test_handler_bare_wm_returns_none(self):
        # 入口层：裸 wm / zk / 紫卡 / 翻译 不再顶替帮助菜单，直接静默
        handler = qq_common.make_handler({"G1"}, allow_all=False, groups_file=None)
        ctx = {"channel": "group", "group_id": "G1", "msg_idx": 1}
        for s in ("wm", "zk", "紫卡", "翻译"):
            with self.subTest(text=s):
                self.assertIsNone(handler(s, ctx))

    def test_handler_help_still_replies(self):
        # 帮助 / 自检 这类整句即指令的词照常回复，不被裸指令规则误伤
        handler = qq_common.make_handler({"G1"}, allow_all=False, groups_file=None)
        ctx = {"channel": "group", "group_id": "G1", "msg_idx": 1}
        for s in ("帮助", "自检"):
            with self.subTest(text=s):
                self.assertIsNotNone(handler(s, ctx))


if __name__ == "__main__":
    unittest.main()
