"""紫卡分析触发模式回归测试：裸发 / @机器人 / dxx 前缀 / 私聊四条来源。"""

import unittest

from qbot.actions import riven_actions
from qbot.flows import official_flow


def _flags(direct=True, at=True, prefix=False):
    return {"direct": direct, "at": at, "prefix": prefix}


def _group(at_me=False):
    return {"channel": "group", "at_me": at_me}


class TestRivenTriggerSource(unittest.TestCase):
    def test_direct_bare_explicit_command_with_image(self):
        got = riven_actions.riven_actions_trigger_source(
            "紫卡分析", False, _group(), True, _flags())
        self.assertEqual(got, "direct")

    def test_direct_bare_explicit_command_without_image(self):
        got = riven_actions.riven_actions_trigger_source(
            "紫卡分析", False, _group(), False, _flags())
        self.assertEqual(got, "direct")

    def test_direct_bare_vague_text_does_not_trigger(self):
        got = riven_actions.riven_actions_trigger_source(
            "帮我看看这张紫卡", False, _group(), True, _flags())
        self.assertEqual(got, "")

    def test_direct_disabled_goes_silent(self):
        got = riven_actions.riven_actions_trigger_source(
            "紫卡分析", False, _group(), True, _flags(direct=False))
        self.assertEqual(got, "")

    def test_at_command_uses_tolerant_match(self):
        got = riven_actions.riven_actions_trigger_source(
            "帮我分析这张紫卡", False, _group(at_me=True), True, _flags())
        self.assertEqual(got, "at")

    def test_at_disabled_falls_back_to_direct(self):
        got = riven_actions.riven_actions_trigger_source(
            "紫卡分析", False, _group(at_me=True), True, _flags(at=False))
        self.assertEqual(got, "direct")

    def test_prefix_enabled(self):
        got = riven_actions.riven_actions_trigger_source(
            "紫卡分析", True, _group(), True, _flags(prefix=True))
        self.assertEqual(got, "prefix")

    def test_prefix_disabled_goes_silent_even_if_direct_on(self):
        got = riven_actions.riven_actions_trigger_source(
            "紫卡分析", True, _group(), True, _flags())
        self.assertEqual(got, "")

    def test_private_allows_tolerant_match_with_all_flags_off(self):
        got = riven_actions.riven_actions_trigger_source(
            "帮我分析这张紫卡", False, {"channel": "private"}, True,
            _flags(direct=False, at=False, prefix=False))
        self.assertEqual(got, "private")

    def test_c2c_allows_explicit_command_with_all_flags_off(self):
        got = riven_actions.riven_actions_trigger_source(
            "紫卡分析", False, {"channel": "c2c"}, False,
            _flags(direct=False, at=False, prefix=False))
        self.assertEqual(got, "private")

    def test_empty_body_does_not_trigger(self):
        got = riven_actions.riven_actions_trigger_source(
            "", False, _group(), True, _flags())
        self.assertEqual(got, "")


class TestRivenExplicitCommand(unittest.TestCase):
    def test_all_explicit_words(self):
        for word in riven_actions.RIVEN_EXPLICIT_WORDS:
            with self.subTest(word=word):
                self.assertTrue(riven_actions.riven_actions_is_explicit_command(word))

    def test_case_insensitive(self):
        self.assertTrue(riven_actions.riven_actions_is_explicit_command("Riven Analysis"))

    def test_vague_text_is_not_explicit(self):
        self.assertFalse(riven_actions.riven_actions_is_explicit_command("帮我分析这张紫卡"))

    def test_combined_intent_still_uses_shared_word_list(self):
        self.assertTrue(official_flow._is_riven_analyze_command("紫卡分析", False))
        self.assertFalse(official_flow._is_riven_analyze_command("紫卡 Tigris", False))


if __name__ == "__main__":
    unittest.main()
