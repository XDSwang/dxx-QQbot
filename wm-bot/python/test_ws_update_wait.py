# -*- coding: utf-8 -*-
"""监控「到期必达」的离线单元测试。

背景（2026-11-29 用户要求）：所有监控任务到了监控时间要主动去拉数据，
没换新就每分钟反复拉，直到换新再推给用户，推完才结束；不能像以前那样
「到点读一次旧缓存、没变就跳过」，然后睡到下一个到期。

实现要点（本测试锁住的就是这几条）：
① _overdue_types：判据是「该栏目最后一条的结束时刻也已过去」（见 _is_overdue），
  不是「任一条过期」——列表型栏目天然残留过期条目，按任一条判会每分钟空拉。
  「结束时刻」兼容 expiry / expires / end / until 等字段名。
② _note_overdue：每分钟催一次，计数递增；超过 WS_UPDATE_WAIT_MAX 停止主动
  拉取（防数据源故障时无限请求）；换新后计数清零。
③ _compute_wake_seconds：整批到期未换新 → 返回 60 秒（不是 0，别空转）；
  已放弃催更的栏目不再靠它叫醒；无到期栏目（入侵/新闻）按固定周期醒。
"""
import os
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import worldstate as ws
from qbot.common import monitor_state as st
from qbot.flows import monitor_push_flow as pf


def _state(arb_expiry, node="地球/Tikal", mtype="挖掘"):
    """造一份只含仲裁的世界状态；arb_expiry 传过去的时刻即「已到期没换新」。"""
    return {"arbitration": {"node": node, "type": mtype, "enemy": "Infestation",
                            "level": "6-16", "expiry": arb_expiry}}


class _Base(unittest.TestCase):
    """统一保存/恢复三个内存全局，避免测试之间互相污染。"""

    def _snapshot(self):
        self._old = (dict(st._monitors), dict(st._overdue_since), dict(st._overdue_tries))

    def _restore(self):
        st._monitors.clear(), st._monitors.update(self._old[0])
        st._overdue_since.clear(), st._overdue_since.update(self._old[1])
        st._overdue_tries.clear(), st._overdue_tries.update(self._old[2])


class TestOverdueTypes(_Base):
    """到期未换新的识别：不能误报（否则每分钟空拉），也不能漏报。"""

    def setUp(self):
        self._snapshot()
        st._monitors.clear()
        st._overdue_since.clear()
        st._overdue_tries.clear()
        st._monitors[("group", "T")] = {"arbitration"}

    def tearDown(self):
        self._restore()

    def test_fresh_not_overdue(self):
        self.assertEqual(pf._overdue_types(_state(time.time() + 600)), set())

    def test_expired_is_overdue(self):
        self.assertEqual(pf._overdue_types(_state(time.time() - 60)), {"arbitration"})

    def test_no_monitor_no_overdue(self):
        st._monitors.clear()
        self.assertEqual(pf._overdue_types(_state(time.time() - 60)), set())


class TestNoteOverdue(_Base):
    """催更计数：递增 / 到上限停手 / 换新清零。"""

    def setUp(self):
        self._snapshot()
        st._overdue_since.clear()
        st._overdue_tries.clear()

    def tearDown(self):
        self._restore()

    def test_counts_up(self):
        self.assertEqual(pf._note_overdue({"arbitration"}), {"arbitration"})
        self.assertEqual(st._overdue_tries["arbitration"], 1)
        pf._note_overdue({"arbitration"})
        self.assertEqual(st._overdue_tries["arbitration"], 2)

    def test_stops_at_limit(self):
        st._overdue_tries["arbitration"] = st.WS_UPDATE_WAIT_MAX
        self.assertEqual(pf._note_overdue({"arbitration"}), set())

    def test_reset_when_updated(self):
        pf._note_overdue({"arbitration"})
        self.assertIn("arbitration", st._overdue_since)
        pf._note_overdue(set())
        self.assertNotIn("arbitration", st._overdue_since)
        self.assertNotIn("arbitration", st._overdue_tries)


class TestWakeSeconds(_Base):
    """唤醒节拍：到期没换新 → 每分钟一次；换新后按真正到期时刻睡。"""

    def setUp(self):
        self._snapshot()
        self._orig_fresh = ws.ensure_fresh
        st._monitors.clear()
        st._monitors[("group", "T")] = {"arbitration"}
        st._overdue_tries.clear()

    def tearDown(self):
        ws.ensure_fresh = self._orig_fresh
        self._restore()

    def test_overdue_wakes_every_minute(self):
        ws.ensure_fresh = lambda: _state(time.time() - 60)
        self.assertEqual(pf._compute_wake_seconds(), st.WS_UPDATE_WAIT_SECONDS)

    def test_fresh_sleeps_until_expiry(self):
        ws.ensure_fresh = lambda: _state(time.time() + 600)
        w = pf._compute_wake_seconds()
        self.assertTrue(590 <= w <= 600, w)

    def test_given_up_no_longer_wakes(self):
        ws.ensure_fresh = lambda: _state(time.time() - 60)
        st._overdue_tries["arbitration"] = st.WS_UPDATE_WAIT_MAX
        self.assertIsNone(pf._compute_wake_seconds())


class TestRefreshNowThrottle(unittest.TestCase):
    """refresh_now：缓存够新就不发请求（不重复打同一接口）。"""

    def test_fresh_cache_not_pulled(self):
        orig = ws.get_cache
        ws.get_cache = lambda: {"data": {"x": 1}, "fetched_at": time.time()}
        try:
            self.assertFalse(ws.refresh_now(min_age=3600))
        finally:
            ws.get_cache = orig


if __name__ == "__main__":
    unittest.main(verbosity=2)
