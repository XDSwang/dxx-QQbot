# -*- coding: utf-8 -*-
"""「到期」判据的口径测试。

背景（2026-11-29 用户指出两点）：
① 主动拉取必须遵守同域名访问间隔规则；
② 有的栏目只有结束日期，有的确实完全没有时间字段。

对应结论（本测试锁住的）：
- 结束时刻兼容 expiry / expires / expire / end / ends / endTime / expireAt / until；
  start / activation 是开始时刻，拿来当到期会提前误催，必须不认。
- 「到点没换新」= 该栏目整批都过了结束时刻（max(expiry) <= now - 容差）。
  列表型栏目天然残留已过期条目（手机实测：裂缝 26 条含 1 条过期、钢铁 11 条
  含 1 条过期），按「任一条过期」判会每分钟白拉一次全量、连拉 30 分钟。
- 入侵 / 新闻没有任何时间字段 → 不存在「到点」，按 WS_NO_EXPIRY_POLL_SECONDS
  （默认 300 秒）醒来查内容变化。
- 同一栏目被多个订阅引用（如裂缝 + 九重天都映射到 fissures）只算一次。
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
from qbot.common import monitor_text as text
from qbot.flows import monitor_push_flow as pf


class _Base(unittest.TestCase):
    def setUp(self):
        self._old = (dict(st._monitors), dict(st._overdue_since), dict(st._overdue_tries))
        self._orig_fresh = ws.ensure_fresh
        st._monitors.clear()
        st._overdue_since.clear()
        st._overdue_tries.clear()

    def tearDown(self):
        st._monitors.clear(), st._monitors.update(self._old[0])
        st._overdue_since.clear(), st._overdue_since.update(self._old[1])
        st._overdue_tries.clear(), st._overdue_tries.update(self._old[2])
        ws.ensure_fresh = self._orig_fresh

    def sub(self, *types):
        st._monitors.clear()
        st._monitors[("group", "T")] = set(types)


class TestExpiryFields(unittest.TestCase):
    """结束时刻的字段口径：结束类认，开始类不认，非时间戳不认。"""

    def test_end_field_family(self):
        now = time.time()
        for key in ("expiry", "expires", "expire", "end", "ends", "endTime", "until"):
            self.assertEqual(text._expiries_from({key: now + 60}), [now + 60], key)

    def test_start_not_treated_as_expiry(self):
        now = time.time()
        self.assertEqual(text._expiries_from({"activation": now - 60}), [])
        self.assertEqual(text._expiries_from({"start": now - 60}), [])

    def test_non_timestamp_ignored(self):
        self.assertEqual(text._expiries_from({"end": 30}), [])          # 小数字
        self.assertEqual(text._expiries_from({"end": "2026-11-29"}), [])  # 字符串
        self.assertEqual(text._expiries_from({"end": True}), [])        # bool

    def test_nested_structures(self):
        now = time.time()
        self.assertEqual(sorted(text._expiries_from({"a": {"end": now + 10}})), [now + 10])
        self.assertEqual(sorted(text._expiries_from({"a": [{"end": now + 10}]})), [now + 10])
        self.assertEqual(sorted(text._expiries_from([{"expires": now + 20}])), [now + 20])


class TestOverdueScope(_Base):
    """整批过期才算到期：残留旧条目不算，容差内的刚到点也不算。"""

    def _fissures(self, offsets):
        now = time.time()
        return {"fissures": [{"expiry": now + o} for o in offsets]}

    def test_residual_expired_does_not_trigger(self):
        # 手机真实形状：一批里 1 条刚过期、其余未过期 → 只是残留，不该催更
        self.sub("fissures")
        self.assertEqual(pf._overdue_types(self._fissures([-30, 300, 900, 1500])), set())

    def test_whole_batch_expired_triggers(self):
        self.sub("fissures")
        self.assertEqual(pf._overdue_types(self._fissures([-300, -120, -60])), {"fissures"})

    def test_just_expired_within_grace(self):
        # 刚到点 10 秒（容差 30 秒内）：给数据源留换新时间，不催
        self.sub("arbitration")
        s = {"arbitration": {"node": "地球/Tikal", "type": "挖掘",
                             "expiry": time.time() - 10}}
        self.assertEqual(pf._overdue_types(s), set())

    def test_empty_list_not_overdue(self):
        self.sub("events")
        self.assertEqual(pf._overdue_types({"events": []}), set())

    def test_multi_subscription_same_source(self):
        # 裂缝与九重天都映射 fissures，只算一次、不重复催
        self.sub("fissures", "railjack")
        out = pf._overdue_types(self._fissures([-300, -120]))
        self.assertIn("fissures", out)
        self.assertIn("railjack", out)


class TestNoExpiryPoll(_Base):
    """没有时间字段的栏目：按固定周期醒，不判「到期」。"""

    def test_invasions_polls_by_cycle(self):
        self.sub("invasions")
        ws.ensure_fresh = lambda: {"invasions": [{"completion": 50}]}
        self.assertEqual(pf._overdue_types({"invasions": [{"completion": 50}]}), set())
        self.assertEqual(pf._compute_wake_seconds(), st.WS_NO_EXPIRY_POLL_SECONDS)

    def test_news_polls_by_cycle(self):
        self.sub("news")
        ws.ensure_fresh = lambda: {"news": [{"message": "x"}]}
        self.assertEqual(pf._compute_wake_seconds(), st.WS_NO_EXPIRY_POLL_SECONDS)

    def test_cycle_capped_by_real_expiry(self):
        # 同时订阅新闻与仲裁：按更早的仲裁到期醒，不被 300 秒拖后
        self.sub("news", "arbitration")
        st_now = time.time()
        ws.ensure_fresh = lambda: {"news": [{"message": "x"}],
                                   "arbitration": {"expiry": st_now + 60}}
        w = pf._compute_wake_seconds()
        self.assertTrue(55 <= w <= 65, w)

    def test_poll_floor_applies_when_expiry_far(self):
        # 仲裁还有 2 小时才到期，新闻订阅把唤醒压到 300 秒
        self.sub("news", "arbitration")
        ws.ensure_fresh = lambda: {"news": [{"message": "x"}],
                                   "arbitration": {"expiry": time.time() + 7200}}
        self.assertTrue(295 <= pf._compute_wake_seconds() <= 305)


if __name__ == "__main__":
    unittest.main(verbosity=2)
