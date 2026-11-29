#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""回复模式开关与来源显示的防回归测试（零网络、零真实时间依赖）。"""
import os
import unittest
from unittest.mock import patch

import config
import qq_common

_MODE_KEYS = (
    "WM_REPLY_DIRECT", "WM_REPLY_AT", "WM_REPLY_PREFIX", "WM_REPLY_SOURCE")

_FLAGS = {
    "direct": True, "at": True, "prefix": False, "source": False,
}


def _env_without_modes():
    """返回一个不含四个模式键的环境副本，用于验证「未配置=默认值」。"""
    return {k: v for k, v in os.environ.items() if k not in _MODE_KEYS}


class TestResolveCommandText(unittest.TestCase):
    """三种触发渠道 + 裸帮助词的解析规则。"""

    def test_bare_command_when_direct_on(self):
        text = qq_common.resolve_command_text("wm Boltor", False, _FLAGS)
        self.assertEqual(text, "wm Boltor")

    def test_bare_command_when_direct_off(self):
        flags = dict(_FLAGS, direct=False)
        text = qq_common.resolve_command_text("wm Boltor", False, flags)
        self.assertIsNone(text)

    def test_at_message_when_at_off(self):
        # at 与 direct 都关，才是「只认 @」模式里的 at 单独失效。
        flags = dict(_FLAGS, direct=False, at=False)
        text = qq_common.resolve_command_text("wm Boltor", True, flags)
        self.assertIsNone(text)

    def test_at_message_works_when_direct_off(self):
        flags = dict(_FLAGS, direct=False)
        text = qq_common.resolve_command_text("wm Boltor", True, flags)
        self.assertEqual(text, "wm Boltor")

    def test_prefix_message_when_prefix_off(self):
        text = qq_common.resolve_command_text("dxx wm Boltor", False, _FLAGS)
        self.assertIsNone(text)

    def test_prefix_message_when_prefix_on(self):
        flags = dict(_FLAGS, prefix=True)
        text = qq_common.resolve_command_text("dxx wm Boltor", False, flags)
        self.assertEqual(text, "wm Boltor")

    def test_help_always_allowed(self):
        flags = {"direct": False, "at": False, "prefix": False, "source": False}
        text = qq_common.resolve_command_text("帮助", False, flags)
        self.assertEqual(text, "帮助")

    def test_empty_body_never_triggers(self):
        text = qq_common.resolve_command_text("  ", True, _FLAGS)
        self.assertIsNone(text)

    def test_slash_command_keeps_slash(self):
        text = qq_common.resolve_command_text("/查询", False, _FLAGS)
        self.assertEqual(text, "/查询")


class TestReplyModeFlags(unittest.TestCase):
    """四个开关的默认值与配置覆盖，环境变量退出后自动还原。"""

    def test_defaults(self):
        with patch.dict(os.environ, _env_without_modes(), clear=True):
            flags = config.reply_mode_flags()
        self.assertTrue(flags["direct"])
        self.assertTrue(flags["at"])
        self.assertFalse(flags["prefix"])
        self.assertFalse(flags["source"])

    def test_env_override(self):
        env = _env_without_modes()
        env.update(WM_REPLY_DIRECT="0", WM_REPLY_AT="1",
                   WM_REPLY_PREFIX="1", WM_REPLY_SOURCE="1")
        with patch.dict(os.environ, env, clear=True):
            flags = config.reply_mode_flags()
        self.assertFalse(flags["direct"])
        self.assertTrue(flags["at"])
        self.assertTrue(flags["prefix"])
        self.assertTrue(flags["source"])


class TestSourceHidden(unittest.TestCase):
    """接口来源默认不出现在正文行与最终消息里。"""

    @staticmethod
    def _entry():
        return {
            "type": "item", "name": "Boltor", "zh": "玻利托",
            "data": {"orders": [], "stats": {}, "totalCount": 0},
            "source": "https://warframe.market/items/boltor",
            "lastUpdated": "2026-01-01T00:00:00Z", "ts": 0,
        }

    def test_body_line_hides_source_by_default(self):
        entry = self._entry()
        with patch.dict(os.environ, _env_without_modes(), clear=True):
            lines = qq_common.wm._body_lines(
                {"served": "fresh", "entry": entry}, entry)
        self.assertTrue(any("数据更新于" in ln for ln in lines))
        self.assertFalse(any("来源" in ln for ln in lines))

    def test_body_line_shows_source_when_on(self):
        entry = self._entry()
        env = _env_without_modes()
        env["WM_REPLY_SOURCE"] = "1"
        with patch.dict(os.environ, env, clear=True):
            lines = qq_common.wm._body_lines(
                {"served": "fresh", "entry": entry}, entry)
        self.assertTrue(any("warframe.market" in ln for ln in lines))

    def test_markdown_has_no_source_link_by_default(self):
        import qq_markdown
        env = _env_without_modes()
        env["WM_QQ_MARKDOWN"] = "native"
        with patch.dict(os.environ, env, clear=True):
            reply = "【物品】Boltor\n🕒 数据更新于 2026-01-01（距今约 1分钟）· 来源：https://warframe.market/items/boltor"
            mode, obj, _ = qq_markdown.build_markdown(reply)
        self.assertEqual(mode, "native")
        self.assertNotIn("warframe.market", obj["content"])


if __name__ == "__main__":
    unittest.main()
