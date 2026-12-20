# -*- coding: utf-8 -*-
"""仲裁整点换图的就地重算（离线单元测试）。

背景（2026-11-29 实测缺陷）：仲裁由本地轮换表推算，整点换图那一刻就能算出
下一格，但缓存要等世界状态【全量刷新】才更新，而全量刷新是别的条目到期才
触发 —— 20:00 换图那天拖到 20:06 才刷，20:05 的推送还是上一格的旧任务
（用户看到「游戏里已是挖掘、推送还在叛逃」）。修复：get_state() 读到已过
换图时刻的仲裁就地重算，纯本地表计算、绝不发请求。
"""
import os
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import worldstate as ws


def _arb(node="地球/Tikal", mtype="挖掘", delta=-60):
    """造一条仲裁数据；delta 为相对当前时刻的到期偏移（负=已过换图时刻）。"""
    return {"node": node, "type": mtype, "enemy": "Infestation",
            "level": "6-16", "expiry": time.time() + delta}


class TestArbitrationStale(unittest.TestCase):
    """_arbitration_stale：过了换图时刻 / 没有仲裁 = 需要重算。"""

    def test_future_not_stale(self):
        self.assertFalse(ws._arbitration_stale({"arbitration": _arb(delta=600)}))

    def test_past_is_stale(self):
        self.assertTrue(ws._arbitration_stale({"arbitration": _arb(delta=-600)}))

    def test_missing_is_stale(self):
        self.assertTrue(ws._arbitration_stale({}))
        self.assertTrue(ws._arbitration_stale(None))

    def test_no_expiry_is_stale(self):
        self.assertTrue(ws._arbitration_stale({"arbitration": {"node": "x"}}))


class TestGetStateRecomputes(unittest.TestCase):
    """get_state：过期就地换成新格；未过期保持原样；算不出不反复读表。"""

    def setUp(self):
        self._orig = (ws.get_cache, ws._arbi_read, ws._arbi_calc, ws._ARB_RECHECK_AT)
        ws._ARB_RECHECK_AT = 0.0

    def tearDown(self):
        ws.get_cache, ws._arbi_read, ws._arbi_calc, ws._ARB_RECHECK_AT = self._orig

    def _patch(self, arb, calc_result):
        """把缓存与本地表都换成假数据，calc_result 为轮换表算出的那一格。"""
        cache = {"schema": ws.WS_CACHE_SCHEMA, "fetched_at": time.time(),
                 "data": {"arbitration": arb}, "queue": [], "step": 0}
        ws.get_cache = lambda: cache
        ws._arbi_read = lambda: ({"seq": [0]}, {"n": {}})
        ws._arbi_calc = lambda tables, now: calc_result
        return cache

    def test_replaces_expired(self):
        new = _arb("地球/Tikal", "挖掘", -30)
        self._patch(_arb("土星/Caracol", "叛逃", -120), new)
        got = ws.get_state()["arbitration"]
        self.assertEqual(got["node"], "地球/Tikal")
        self.assertEqual(got["type"], "挖掘")

    def test_keeps_fresh(self):
        self._patch(_arb("假/本格", "防御", 600), _arb("假/新格", "挖掘", 3000))
        got = ws.get_state()["arbitration"]
        self.assertEqual(got["node"], "假/本格")

    def test_keeps_when_table_cannot_cover(self):
        """表覆盖不到当前时刻：保留原值，且 60 秒内不再重复读表（防每 10 秒读 400KB）。"""
        self._patch(_arb("假/旧格", "叛逃", -60), None)
        got = ws.get_state()["arbitration"]
        self.assertEqual(got["node"], "假/旧格")
        self.assertGreater(ws._ARB_RECHECK_AT, time.time())

    def test_no_data_returns_none(self):
        ws.get_cache = lambda: {}
        self.assertIsNone(ws.get_state())


class TestArbitrationTable(unittest.TestCase):
    """「仲裁表」指令：当前 + 未来整点轮换列表（本地表推算，零请求）。"""

    def setUp(self):
        self._orig = (ws._arbi_read, ws._arbi_state)
        # startTs 对齐到「当前小时往前数 2 个整点」：idx0=2，表长够 12 格展示
        self.start = (int(time.time()) // 3600 - 2) * 3600
        sched = {"startTs": self.start, "stepSec": 3600,
                 "nodes": ["a", "b", "c"],
                 "seq": ([0, 1, 2] * 18)[:52]}   # 52 格：够展示 48 格（当前+后 47）
        pool = {
            "a": {"systemNameZh": "地球", "nameZh": "Tikal", "missionNameZh": "挖掘",
                  "factionNameZh": "Infestation", "minEnemyLevel": 6, "maxEnemyLevel": 16},
            "b": {"systemNameZh": "土星", "nameZh": "Caracol", "missionNameZh": "叛逃",
                  "factionNameZh": "Grineer", "minEnemyLevel": 20, "maxEnemyLevel": 30},
            "c": {"systemNameZh": "火卫二", "nameZh": "Iliac", "missionNameZh": "防御",
                  "factionNameZh": "Infestation", "minEnemyLevel": 10, "maxEnemyLevel": 20},
        }
        self.tables = (sched, pool)
        ws._arbi_read = lambda: self.tables

    def tearDown(self):
        ws._arbi_read, ws._arbi_state = self._orig

    def test_parse_command(self):
        cmd = ws.parse_ws_command("仲裁表")
        self.assertEqual(cmd["action"], "query")
        self.assertEqual(cmd["types"], ["arbitration_table"])
        # 单栏「仲裁」不受影响：仍是 arbitration，不是表
        self.assertEqual(ws.parse_ws_command("仲裁")["types"], ["arbitration"])
        self.assertEqual(ws.parse_ws_command("仲裁轮换")["types"], ["arbitration_table"])

    def test_table_rows(self):
        out = ws._fmt_arbitration_table(None)
        idx0 = int(time.time()) // 3600 - 2
        # 首行 ▶ 标当前；行数 = 48（当前 + 后 47 格，表长 52 覆盖得住）
        self.assertIn("▶", out)
        self.assertIn("地球/Tikal · 挖掘", out)          # seq[2]=a，当前格
        self.assertIn("土星/Caracol · 叛逃", out)        # 下一格
        self.assertEqual(out.count("\n") + 1, 49)        # 头 1 行 + 48 数据行
        cur_hhmm = time.strftime("%H:%M", time.localtime(self.start + idx0 * 3600))
        self.assertIn(cur_hhmm, out)

    def test_table_unavailable(self):
        ws._arbi_read = lambda: None
        ws._arbi_state = lambda now=None: None
        out = ws._fmt_arbitration_table(None)
        self.assertIn("轮换表暂不可用", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
