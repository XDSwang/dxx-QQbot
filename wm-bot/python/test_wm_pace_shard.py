"""节流锁分片（_pace_shard_of）回归测试。

锁住四条：
① 分片号必须【跨进程稳定】—— 用 crc32 而不是内置 hash（后者带 PYTHONHASHSEED
   随机种子，两个进程对同一域名会算出不同分片，跨进程互斥直接失效）；
② 同 IP 的不同域名必须落【同一分片】：它们共享 ip: 时间戳，分开就会并发改写；
③ 不同 IP 应落【不同分片】：A 在锁内 sleep 时不能拖住 B；
④ 分片号必须落在 0 ~ _PACE_SHARDS-1，锁文件命名不能退化成同一个。
"""

import unittest
import zlib

import wm


class TestPaceShard(unittest.TestCase):

    def test_empty_keys_goes_to_zero(self):
        self.assertEqual(wm._pace_shard_of([]), 0)
        self.assertEqual(wm._pace_shard_of(None), 0)

    def test_ip_key_decides_shard(self):
        keys = ["worldstate.wf.wiki", "ip:47.108.30.20"]
        self.assertEqual(wm._pace_shard_of(keys),
                         zlib.crc32(b"ip:47.108.30.20") % wm._PACE_SHARDS)

    def test_stable_across_calls(self):
        keys = ["arbi.wf.wiki", "ip:47.108.30.20"]
        first = wm._pace_shard_of(keys)
        self.assertEqual([wm._pace_shard_of(keys) for _ in range(5)], [first] * 5)

    def test_same_ip_domains_share_shard(self):
        a = wm._pace_shard_of(["worldstate.wf.wiki", "ip:47.108.30.20"])
        b = wm._pace_shard_of(["arbi.wf.wiki", "ip:47.108.30.20"])
        c = wm._pace_shard_of(["todo.wf.wiki", "ip:47.108.30.20"])
        self.assertEqual(a, b)
        self.assertEqual(b, c)

    def test_different_ip_domains_differ(self):
        a = wm._pace_shard_of(["x.example", "ip:47.108.30.20"])
        b = wm._pace_shard_of(["y.example", "ip:104.26.0.182"])
        self.assertNotEqual(a, b)

    def test_fallback_to_domain_when_no_ip(self):
        self.assertEqual(wm._pace_shard_of(["arbi.wf.wiki"]),
                         zlib.crc32(b"arbi.wf.wiki") % wm._PACE_SHARDS)

    def test_all_in_range(self):
        hosts = ["worldstate.wf.wiki", "arbi.wf.wiki", "todo.wf.wiki",
                 "api.warframe.market", "api.warframe.com", "content.warframe.com",
                 "raw.githubusercontent.com"]
        for h in hosts:
            s = wm._pace_shard_of([h])
            self.assertTrue(0 <= s < wm._PACE_SHARDS, "%s -> %d" % (h, s))

    def test_lock_paths_are_distinct(self):
        p0 = wm._pace_lock_path(0)
        p7 = wm._pace_lock_path(7)
        if p0 is None or p7 is None:          # 建不出锁目录（只读环境）就跳过
            self.skipTest("锁目录不可用")
        self.assertEqual(p0.name, "pace.lock")   # 分片 0 与旧版同名，不留垃圾
        self.assertEqual(p7.name, "pace-7.lock")
        self.assertNotEqual(str(p0), str(p7))

    def test_guard_shard_wraps(self):
        self.assertEqual(wm._PaceGuard(wm._PACE_SHARDS)._shard, 0)
        self.assertEqual(wm._PaceGuard(wm._PACE_SHARDS + 3)._shard, 3)
        self.assertEqual(wm._PaceGuard(None)._shard, 0)

    def test_builtin_hash_not_used(self):
        # 若实现改用内置 hash()，同一键在不同进程/不同 PYTHONHASHSEED 下会变；
        # 这里用 crc32 的确定性做锚点，同时确认结果不受 hash 随机化影响。
        key = "ip:47.108.30.20"
        expect = zlib.crc32(key.encode("utf-8")) % wm._PACE_SHARDS
        self.assertEqual(wm._pace_shard_of([key]), expect)


if __name__ == "__main__":
    unittest.main(verbosity=2)
