#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""当周奖励后台补抓回归：固定 5 分钟间隔、抓到与上周不同为止、超过 3 轮给明确提示。"""
import unittest
from unittest import mock

import weekly


class TestWeeklyRewardsRetry(unittest.TestCase):
    def test_success_stops_without_retry(self):
        # 首抓成功：线程立即结束，不等待、不补抓
        with mock.patch.object(weekly, "_rewards_stale", return_value=True), \
             mock.patch.object(weekly, "_fetch_rewards", return_value=True) as fetch, \
             mock.patch.object(weekly.time, "sleep") as sleep:
            t = weekly.rewards_ensure_async()
            t.join(timeout=5)
        self.assertFalse(t.is_alive())
        fetch.assert_called_once()
        sleep.assert_not_called()

    def test_retry_until_success_past_three_rounds(self):
        # 连续 4 轮失败（断网/源站延迟）：每轮固定 5 分钟补抓，第 5 轮成功即退出
        with mock.patch.object(weekly, "_rewards_stale", return_value=True), \
             mock.patch.object(weekly, "_fetch_rewards",
                               side_effect=[False, False, False, False, True]) as fetch, \
             mock.patch.object(weekly.time, "sleep") as sleep:
            t = weekly.rewards_ensure_async()
            t.join(timeout=5)
        self.assertFalse(t.is_alive())
        self.assertEqual(fetch.call_count, 5)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [300] * 4)

    def test_explicit_notice_after_three_rounds_and_keeps_going(self):
        # 超过 3 轮不再是静默重试：写明确提示，但仍继续补抓直到成功
        with mock.patch.object(weekly, "_rewards_stale", return_value=True), \
             mock.patch.object(weekly, "_fetch_rewards",
                               side_effect=[False, False, False, False, True]), \
             mock.patch.object(weekly, "_log") as log, \
             mock.patch.object(weekly.time, "sleep") as sleep:
            t = weekly.rewards_ensure_async()
            t.join(timeout=5)
        self.assertFalse(t.is_alive())
        self.assertEqual(sleep.call_count, 4)
        self.assertTrue(any("继续每 5 分钟补抓" in str(c.args[0]) for c in log.call_args_list))
        self.assertEqual(sum(1 for c in log.call_args_list if "未取到本周新表" in str(c.args[0])), 4)

    def test_not_stale_skips_thread(self):
        # 本周已更新过：不启线程、不抓
        with mock.patch.object(weekly, "_rewards_stale", return_value=False), \
             mock.patch.object(weekly, "_fetch_rewards") as fetch:
            self.assertIsNone(weekly.rewards_ensure_async())
        fetch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
