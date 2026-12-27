"""帮助菜单与「关闭监控」口语别名。

两个回归点：
1. 菜单漏指令：新增栏目（如九重天）后帮助没跟上，用户看不到能查什么；
2. 口语关闭：用户发「关闭监控 / 监控关闭」，以前落到不认识只回用法提示。
"""
import re
import unittest
from unittest import mock

import qq_common
import render_card
import wm
import worldstate as ws


class TestStopAlias(unittest.TestCase):
    """「关闭监控」系列应与「停止监控」等价。"""

    def test_self_forms(self):
        for text in ("监控关闭", "监控 关闭", "关闭监控", "关掉监控", "停掉监控"):
            got = ws.parse_ws_command(text)
            self.assertEqual(got, {"action": "stop", "scope": "self"}, text)

    def test_with_column(self):
        got = ws.parse_ws_command("关闭监控 警报")
        self.assertEqual(got["action"], "stop")
        self.assertEqual(got["scope"], "self")
        self.assertEqual(got["types"], ["alerts"])

    def test_monitor_then_column(self):
        got = ws.parse_ws_command("监控 关闭 九重天")
        self.assertEqual(got["action"], "stop")
        self.assertEqual(got["types"], ["railjack"])

    def test_all_scope_still_works(self):
        self.assertEqual(ws.parse_ws_command("关闭监控 全部")["scope"], "all")

    def test_normal_monitor_unaffected(self):
        got = ws.parse_ws_command("监控 裂缝")
        self.assertEqual(got["action"], "monitor")
        self.assertEqual(got["types"], ["fissures"])


class TestHelpMenu(unittest.TestCase):
    """菜单要覆盖核心指令，且不夹内部实现说明。"""

    def test_lists_core_commands(self):
        t = qq_common.build_full_help()
        for word in ("九重天", "钢铁裂缝", "裂缝", "停止监控", "监控全部",
                     "遗物", "掉落", "每周", "自检", "帮助"):
            self.assertIn(word, t, f"帮助菜单缺少「{word}」")

    def test_no_duplicated_weekly_block(self):
        # 以前把 weekly.HELP_TEXT 整份拼了两遍，「每周七项总览」出现两次
        t = qq_common.build_full_help()
        self.assertLessEqual(t.count("本周七项总览"), 1)

    def test_no_internal_details(self):
        # 请求节拍 / 同域名限速属于维护文档，不该出现在用户菜单
        t = qq_common.build_full_help()
        for word in ("2/3/5 分钟节拍", "同域名", "ensure_async"):
            self.assertNotIn(word, t)

    def test_zk_aliases_in_help_exist(self):
        """菜单里列的紫卡简写必须都是实现支持的。

        用户照着菜单抄，菜单写错一个字（如「毒汽」）就等于教错，查出来是空的。
        所以逐个拿菜单里的词回查 wm.RIVEN_STAT_ALIASES，而不是只断言「有这段文字」。
        """
        lines = qq_common.build_full_help().splitlines()
        start = next(i for i, s in enumerate(lines) if "词条简写可连写" in s)
        end = next(i for i, s in enumerate(lines) if "价格只按全命中统计" in s)
        # 分类标签不是简写本身，跳过（「元素」既是标签又是简写，保留校验）
        labels = {"输出", "手感", "近战", "阵营", "写"}
        words = []
        for tok in re.split(r"[\s/；、，：:]+", " ".join(lines[start:end])):
            if not tok or tok in labels or len(tok) > 4:
                continue
            if re.search(r"[「」=（）]", tok):
                continue
            words.append(tok)
        for w in words:
            self.assertIn(w, wm.RIVEN_STAT_ALIASES, f"帮助里的简写「{w}」实现不支持")
        self.assertGreaterEqual(len(words), 20, "帮助里的简写数量异常")


class TestHelpFlowGroups(unittest.TestCase):
    """帮助卡片走「每类型一红框、框内文字流写满」：分组解析不丢字、内容并流、调用点传 grid。"""

    def test_groups_keep_all_text(self):
        # 每一行内容（清掉 emoji 后）都要落在某个分组里，一字不丢
        groups = render_card._flow_groups(qq_common.build_full_help())
        joined = " ".join(g["title"] + " " + " ".join(g["lines"]) for g in groups)
        for word in ("九重天", "钢铁裂缝", "停止全部监控", "紫卡分析",
                     "每周", "自检", "帮助"):
            self.assertIn(word, joined, f"分组解析丢了「{word}」")

    def test_group_count_and_content(self):
        groups = render_card._flow_groups(qq_common.build_full_help())
        self.assertGreaterEqual(len(groups), 7)
        self.assertTrue(all(g["title"] and g["lines"] for g in groups))
        # 每个分组的所有指令/解释都在同一组里并成一条流
        self.assertGreater(sum(len(g["lines"]) for g in groups), 30)

    def test_short_group_stays_one_box(self):
        # 核心：「其它」组只有 2 条，它们应在「同一个框」的文字流里，
        # 不再拆成散格、也不独占一个空旷的大列
        groups = render_card._flow_groups(qq_common.build_full_help())
        other = next(g for g in groups if "其它" in g["title"])
        self.assertEqual(len(other["lines"]), 2)
        self.assertTrue(any("自检" in ln for ln in other["lines"]))
        self.assertTrue(any("帮助" in ln for ln in other["lines"]))

    def test_continuation_in_same_group(self):
        # 「平原」下的括号续行应和「平原」在同一个分组里（同一条文字流）
        groups = render_card._flow_groups(qq_common.build_full_help())
        ws = next(g for g in groups if "世界状态" in g["title"])
        blob = " ".join(ws["lines"])
        self.assertIn("平原", blob)
        self.assertIn("希图斯", blob)   # 续行并进同组

    def test_canvas_width_fixed(self):
        self.assertGreater(render_card._flow_canvas_width(), 1400)
        self.assertEqual(render_card._flow_canvas_width(),
                         render_card._flow_canvas_width())   # 固定值，无参数

    def test_help_call_uses_grid_and_no_red_text(self):
        # 拦截 finalize，确认「帮助」这条调用带 grid=True 且配色无红色字
        handler = qq_common.make_handler(allow_all=True)
        ctx = {"channel": "group", "at_me": True, "msg_idx": 1}
        with mock.patch.object(qq_common, "finalize", return_value="x") as fin:
            handler("帮助", ctx)
            self.assertTrue(fin.call_args.kwargs.get("grid"))
            colors = fin.call_args.kwargs.get("colors") or {}
            self.assertNotIn(qq_common.HELP_RED, colors.values())   # 红字已排除


class TestBareCommandSilent(unittest.TestCase):
    """裸指令（只发指令词、没带栏目）一律静默：世界状态 / 遗物 / 掉落。"""

    def test_bare_monitor_commands_are_detected(self):
        for s in ("监控", "monitor", "停止监控", "停止", "取消",
                  "停止全部监控", "关闭监控", "关掉监控"):
            with self.subTest(text=s):
                self.assertTrue(qq_common._is_bare_monitor_command(s))

    def test_normal_monitor_commands_not_bare(self):
        for s in ("监控全部", "监控 警报", "停止监控 警报", "世界", "计划",
                  "检测权限", "主推状态", "活动=开启"):
            with self.subTest(text=s):
                self.assertFalse(qq_common._is_bare_monitor_command(s))

    def test_handler_bare_monitor_returns_none(self):
        handler = qq_common.make_handler({"G1"}, allow_all=False, groups_file=None)
        ctx = {"channel": "group", "group_id": "G1", "msg_idx": 1}
        for s in ("监控", "monitor", "停止监控", "停止", "取消"):
            with self.subTest(text=s):
                self.assertIsNone(handler(s, ctx))

    def test_handler_normal_monitor_still_replies(self):
        handler = qq_common.make_handler({"G1"}, allow_all=False, groups_file=None)
        ctx = {"channel": "group", "group_id": "G1", "msg_idx": 1}
        for s in ("监控全部", "监控 警报", "世界", "帮助"):
            with self.subTest(text=s):
                self.assertIsNotNone(handler(s, ctx))

    def test_handler_bare_drop_returns_none(self):
        handler = qq_common.make_handler({"G1"}, allow_all=False, groups_file=None)
        ctx = {"channel": "group", "group_id": "G1", "msg_idx": 1}
        for s in ("遗物", "掉落"):
            with self.subTest(text=s):
                self.assertIsNone(handler(s, ctx))

    def test_handler_normal_drop_still_replies(self):
        handler = qq_common.make_handler({"G1"}, allow_all=False, groups_file=None)
        ctx = {"channel": "group", "group_id": "G1", "msg_idx": 1}
        for s in ("遗物 后纪B10", "掉落 布里斯提卡Prime蓝图"):
            with self.subTest(text=s):
                self.assertIsNotNone(handler(s, ctx))


if __name__ == "__main__":
    unittest.main()
