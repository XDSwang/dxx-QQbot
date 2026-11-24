# -*- coding: utf-8 -*-
"""世界状态缓存陈旧兜底的离线单元测试。

背景（2026-11-22 实测缺陷）：世界状态刷新主循环只有查询/监控指令会拉起，
重启后没人发指令就一整段不刷新，缓存里条目全过期还照着回「都已结束」。
修复两处必须有防回归：
①启动即拉起主循环（official_flow.run_official_bot 调 worldstate.ensure_active()）；
②查询前发现缓存陈旧就先同步补一次全量再渲染（worldstate._query_cache_stale）。
"""
import inspect
import os
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import worldstate as ws
from qbot.flows import official_flow


def _state():
    return {"fissures": [{"node": "地球比邻星域/克姆地带", "missionType": "前哨战",
                          "enemy": "Grineer", "tier": "古纪",
                          "expiry": time.time() + 3600}]}


class TestQueryCacheStale(unittest.TestCase):
    """_query_cache_stale：没数据 / fetched_at 超阈值 = 陈旧。"""

    def setUp(self):
        self._orig = (ws.get_cache, ws._cache_gen)

    def tearDown(self):
        ws.get_cache, ws._cache_gen = self._orig

    def _patch(self, cache):
        ws.get_cache = lambda: cache
        ws._cache_gen = lambda: float(cache.get("fetched_at") or 0)

    def test_no_data_is_stale(self):
        self._patch({})
        self.assertTrue(ws._query_cache_stale())

    def test_fresh_cache_not_stale(self):
        self._patch({"data": {"fissures": []}, "fetched_at": time.time() - 10})
        self.assertFalse(ws._query_cache_stale())

    def test_old_cache_is_stale(self):
        self._patch({"data": {"fissures": []}, "fetched_at": time.time() - 600})
        self.assertTrue(ws._query_cache_stale())

    def test_missing_fetched_at_is_stale(self):
        self._patch({"data": {"fissures": []}})
        self.assertTrue(ws._query_cache_stale())


class TestHandleQueryFallback(unittest.TestCase):
    """handle_query：陈旧时必须先同步补刷再渲染；新鲜缓存不补。"""

    def setUp(self):
        self._orig = (ws._query_cache_stale, ws._run_once, ws.get_state, ws.ensure_active)
        self.run_once_calls = []

    def tearDown(self):
        (ws._query_cache_stale, ws._run_once,
         ws.get_state, ws.ensure_active) = self._orig

    def _patch(self, stale):
        def fake_run_once():
            self.run_once_calls.append(1)
        ws._query_cache_stale = lambda: stale
        ws._run_once = fake_run_once
        ws.get_state = lambda: _state()
        ws.ensure_active = lambda: None

    def test_stale_triggers_sync_refresh(self):
        self._patch(stale=True)
        out = ws.handle_query({"types": ["railjack"]})
        self.assertEqual(len(self.run_once_calls), 1)   # 渲染前同步补了一次
        self.assertIn("地球比邻星域/克姆地带", out)        # 回的是新数据

    def test_fresh_skips_refresh(self):
        self._patch(stale=False)
        ws.handle_query({"types": ["railjack"]})
        self.assertEqual(len(self.run_once_calls), 0)   # 新鲜缓存零请求秒回


class TestStartupHook(unittest.TestCase):
    """启动即拉起主循环：run_official_bot 里必须有 worldstate.ensure_active()。"""

    def test_entry_calls_ensure_active(self):
        src = inspect.getsource(official_flow.run_official_bot)
        self.assertIn("worldstate.ensure_active()", src)


if __name__ == "__main__":
    unittest.main()
