#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""当周奖励后台补抓回归：失败退避重试、成功后退出、静默最多 3 轮。"""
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

    def test_retry_until_success(self):
        # 断网 / 源站延迟导致前两次失败：按退避间隔补抓，第三次成功即退出
        with mock.patch.object(weekly, "_rewards_stale", return_value=True), \
             mock.patch.object(weekly, "_fetch_rewards",
                               side_effect=[False, False, True]) as fetch, \
             mock.patch.object(weekly.time, "sleep") as sleep:
            t = weekly.rewards_ensure_async()
            t.join(timeout=5)
        self.assertFalse(t.is_alive())
        self.assertEqual(fetch.call_count, 3)
        self.assertEqual([c.args[0] for c in sleep.call_args_list],
                         list(weekly.REWARDS_RETRY_WAIT_SECONDS))

    def test_retry_cap_three_attempts(self):
        # 一直失败：总尝试 3 轮即停并写明暂停原因，不无限重试
        with mock.patch.object(weekly, "_rewards_stale", return_value=True), \
             mock.patch.object(weekly, "_fetch_rewards", return_value=False) as fetch, \
             mock.patch.object(weekly, "_log") as log, \
             mock.patch.object(weekly.time, "sleep") as sleep:
            t = weekly.rewards_ensure_async()
            t.join(timeout=5)
        self.assertFalse(t.is_alive())
        self.assertEqual(fetch.call_count, 3)
        self.assertEqual(sleep.call_count, 2)
        self.assertTrue(any("暂停" in str(c.args[0]) for c in log.call_args_list))

    def test_not_stale_skips_thread(self):
        # 本周已更新过：不启线程、不抓
        with mock.patch.object(weekly, "_rewards_stale", return_value=False), \
             mock.patch.object(weekly, "_fetch_rewards") as fetch:
            self.assertIsNone(weekly.rewards_ensure_async())
        fetch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
