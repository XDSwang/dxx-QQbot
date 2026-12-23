#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""每周一 08:00 共用时间窗口 + 沉沦奖励组合线回归（不起真浏览器）。"""
import datetime
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from qbot.common import weekly_schedule
from qbot.flows import descents_rewards_flow


def ts(year, month, day, hour=0, minute=0):
    """构造本地时间戳（测试辅助）。"""
    return datetime.datetime(year, month, day, hour, minute).timestamp()


class TestWeeklySchedule(unittest.TestCase):
    def test_monday_before_8_belongs_last_week(self):
        # 周一 07:59 算上一周：锚点是上周一 08:00
        now = ts(2026, 12, 21, 7, 59)
        anchor = weekly_schedule.last_weekly_anchor(now)
        self.assertAlmostEqual(anchor, ts(2026, 12, 14, 8))

    def test_monday_after_8_belongs_this_week(self):
        now = ts(2026, 12, 21, 8, 0)
        anchor = weekly_schedule.last_weekly_anchor(now)
        self.assertAlmostEqual(anchor, ts(2026, 12, 21, 8))

    def test_due_when_never_fetched(self):
        self.assertTrue(weekly_schedule.is_weekly_due(0, ts(2026, 12, 22, 10)))

    def test_due_after_monday_8(self):
        # 上周日抓过，本周一 09:00 该更新
        last = ts(2026, 12, 20, 20)
        self.assertTrue(weekly_schedule.is_weekly_due(last, ts(2026, 12, 21, 9)))

    def test_not_due_same_week(self):
        # 本周一 09:00 抓过，本周三 10:00 不再抓
        last = ts(2026, 12, 21, 9)
        self.assertFalse(weekly_schedule.is_weekly_due(last, ts(2026, 12, 23, 10)))

    def test_before_monday_8_not_due(self):
        # 周一 07:00 还没到窗口：上周日抓过也不该抓
        last = ts(2026, 12, 20, 20)
        self.assertFalse(weekly_schedule.is_weekly_due(last, ts(2026, 12, 21, 7)))

    def test_broken_last_treated_as_never(self):
        self.assertTrue(weekly_schedule.is_weekly_due("bad", ts(2026, 12, 22, 10)))

    def test_week_of_current_week(self):
        # 周二抓到 Week Of 12/21/2026（本周一）算源站已更新
        self.assertTrue(weekly_schedule.is_current_week_week_of(
            "12/21/2026", ts(2026, 12, 22, 10)))

    def test_week_of_last_week(self):
        # 周二抓到 Week Of 12/14/2026（上周一）说明源站延迟，还没更新
        self.assertFalse(weekly_schedule.is_current_week_week_of(
            "12/14/2026", ts(2026, 12, 22, 10)))

    def test_week_of_invalid(self):
        self.assertFalse(weekly_schedule.is_current_week_week_of("", ts(2026, 12, 22, 10)))
        self.assertFalse(weekly_schedule.is_current_week_week_of("bad", ts(2026, 12, 22, 10)))


class TestDescentsFlow(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name) / "rewards.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_skip_when_not_due_no_browser(self):
        # 本周已抓过：组合线直接返回 False，且绝不启动浏览器
        last = ts(2026, 12, 21, 9)
        now = ts(2026, 12, 23, 10)
        with mock.patch.object(descents_rewards_flow.browser_session, "start_xvfb") as sx, \
             mock.patch.object(descents_rewards_flow.browser_session, "start_chromium") as sc:
            did, data = descents_rewards_flow.refresh_descents_rewards(
                str(self.out), last_fetch_at=last, now=now)
        self.assertFalse(did)
        self.assertIsNone(data)
        sx.assert_not_called()
        sc.assert_not_called()
        self.assertFalse(self.out.exists())

    def test_fetch_parse_write_and_cleanup(self):
        # 该更新：抓 HTML -> 解析 -> 落盘 -> 清理进程，全程 mock 掉浏览器
        page = ("<html><table><tr><td>Week Of: 12/21/2026</td></tr>"
                "<tr><th>关</th><th>x</th><th>y</th><th>z</th><th>普</th><th>钢</th></tr>"
                "<tr><td>2</td><td>a</td><td>b</td><td>c</td><td>50x Vosfor</td>"
                "<td>Arcane Fury</td></tr></table></html>")
        xvfb, chrome = mock.Mock(), mock.Mock()
        with mock.patch.object(descents_rewards_flow.browser_session, "start_xvfb", return_value=xvfb), \
             mock.patch.object(descents_rewards_flow.browser_session, "start_chromium", return_value=chrome), \
             mock.patch.object(descents_rewards_flow.browser_session, "fetch_html", return_value=page), \
             mock.patch.object(descents_rewards_flow.browser_session, "stop_processes") as stop:
            did, data = descents_rewards_flow.refresh_descents_rewards(
                str(self.out), last_fetch_at=0, now=ts(2026, 12, 22, 10))
        self.assertTrue(did)
        self.assertEqual(data["week_of"], "12/21/2026")
        self.assertEqual(data["rewards"][2]["normal"], "50x Vosfor")
        self.assertTrue(self.out.exists())
        stop.assert_called_once_with([chrome, xvfb])

    def test_xvfb_socket_leftover_still_starts(self):
        # 进程被强杀后 socket 残留：_xvfb_running 必须返回 False，start_xvfb 才会重启。
        with mock.patch.object(descents_rewards_flow.browser_session.subprocess, "run") as run:
            run.return_value = mock.Mock(stdout="sh -c ps -A -o args\n")
            self.assertFalse(descents_rewards_flow.browser_session._xvfb_running(":99"))
        with mock.patch.object(descents_rewards_flow.browser_session, "_xvfb_running", return_value=False), \
             mock.patch.object(descents_rewards_flow.browser_session.subprocess, "Popen") as popen:
            descents_rewards_flow.browser_session.start_xvfb(":99")
            popen.assert_called_once()

    def test_source_not_updated_keeps_old_json_and_cleans_up(self):
        # 源站延迟：抓到上周表时不落盘、返回提示、仍清理浏览器进程
        page = ("<html><table><tr><td>Week Of: 12/14/2026</td></tr>"
                "<tr><th>关</th><th>x</th><th>y</th><th>z</th><th>普</th><th>钢</th></tr>"
                "<tr><td>2</td><td>a</td><td>b</td><td>c</td><td>50x Vosfor</td>"
                "<td>Arcane Fury</td></tr></table></html>")
        xvfb, chrome = mock.Mock(), mock.Mock()
        with mock.patch.object(descents_rewards_flow.browser_session, "start_xvfb", return_value=xvfb), \
             mock.patch.object(descents_rewards_flow.browser_session, "start_chromium", return_value=chrome), \
             mock.patch.object(descents_rewards_flow.browser_session, "fetch_html", return_value=page), \
             mock.patch.object(descents_rewards_flow.browser_session, "stop_processes") as stop:
            did, data = descents_rewards_flow.refresh_descents_rewards(
                str(self.out), last_fetch_at=0, now=ts(2026, 12, 22, 10))
        self.assertTrue(did)
        self.assertIn("源站尚未更新本周数据", data)
        self.assertFalse(self.out.exists())
        stop.assert_called_once_with([chrome, xvfb])

    def test_cleanup_even_on_fetch_error(self):
        # 抓页面抛异常：返回错误信息，但仍要清理浏览器进程
        xvfb, chrome = mock.Mock(), mock.Mock()
        with mock.patch.object(descents_rewards_flow.browser_session, "start_xvfb", return_value=xvfb), \
             mock.patch.object(descents_rewards_flow.browser_session, "start_chromium", return_value=chrome), \
             mock.patch.object(descents_rewards_flow.browser_session, "fetch_html",
                               side_effect=RuntimeError("boom")), \
             mock.patch.object(descents_rewards_flow.browser_session, "stop_processes") as stop:
            did, data = descents_rewards_flow.refresh_descents_rewards(
                str(self.out), last_fetch_at=0, now=ts(2026, 12, 22, 10))
        self.assertTrue(did)
        self.assertIn("抓取失败", data)
        stop.assert_called_once_with([chrome, xvfb])
        self.assertFalse(self.out.exists())

    def test_fetch_script_returns_nonzero_on_failure(self):
        # 脚本失败必须非零退出，weekly 才能据此判失败并补抓
        import descents_rewards_fetch
        with mock.patch.object(sys, "argv", ["descents_rewards_fetch.py"]), \
             mock.patch.object(descents_rewards_fetch.descents_rewards_flow,
                               "refresh_descents_rewards", return_value=(True, "抓取失败：boom")):
            self.assertEqual(descents_rewards_fetch.main(), 1)


if __name__ == "__main__":
    unittest.main()
