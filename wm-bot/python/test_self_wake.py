"""自唤醒链路：存活日记裁剪 + 健康/冷却判定。

三个回归点：
1. 连接健康时绝不去点屏幕（否则手机每 10 秒亮一次，电池扛不住）；
2. 不健康时按 WAKE → UNLOCK 的顺序调接口（只亮屏会停在锁屏，等于没解冻）；
3. 日记必须裁掉旧行，不能越写越大；
4. 真断网时跳过亮屏解锁（救不回网络，纯耗电），且不更新冷却基准，恢复后能立即补唤醒。
"""
import json
import os
import tempfile
import unittest
from unittest import mock

from qbot.actions import heartbeat_actions
from qbot.flows import self_wake_flow


def _probe(healthy, reason="测试"):
    """造一个固定返回的健康探针。"""
    return lambda: (healthy, reason)


class TestSelfWakeCycle(unittest.TestCase):
    """一轮自唤醒的行为：健康跳过、不健康动手、冷却期不动手。"""

    def test_healthy_skips_wake(self):
        with mock.patch.object(heartbeat_actions, "append_alive_diary") as diary, \
                mock.patch.object(heartbeat_actions, "send_app_command") as send:
            last_wake, note = self_wake_flow.run_self_wake_cycle(
                3, _probe(True), 0.0, now=1000.0)
        diary.assert_called_once()
        send.assert_not_called()
        self.assertEqual(last_wake, 0.0)
        self.assertEqual(note, "")

    def test_unhealthy_sends_wake_then_unlock(self):
        sent = []

        def fake_send(command):
            sent.append(command)
            return True, "OK %s" % command

        with mock.patch.object(heartbeat_actions, "append_alive_diary"), \
                mock.patch.object(heartbeat_actions, "send_app_command", side_effect=fake_send), \
                mock.patch.object(heartbeat_actions, "public_network_reachable", return_value=True), \
                mock.patch.object(self_wake_flow.log_actions, "flog"):
            last_wake, note = self_wake_flow.run_self_wake_cycle(
                7, _probe(False, "最后帧=120s前"), 0.0, now=2000.0)
        self.assertEqual(sent, ["WAKE", "UNLOCK"])
        self.assertEqual(last_wake, 2000.0)
        self.assertIn("seq=7", note)
        self.assertIn("最后帧=120s前", note)

    def test_offline_skips_wake_and_keeps_last_wake(self):
        """真断网时不亮屏、不更新上次唤醒时刻——网络恢复后下一轮能立即补唤醒。"""
        with mock.patch.object(heartbeat_actions, "append_alive_diary"), \
                mock.patch.object(heartbeat_actions, "send_app_command") as send, \
                mock.patch.object(heartbeat_actions, "public_network_reachable", return_value=False), \
                mock.patch.object(self_wake_flow.log_actions, "flog"):
            last_wake, note = self_wake_flow.run_self_wake_cycle(
                11, _probe(False, "最后帧=130s前"), 0.0, now=4000.0)
        send.assert_not_called()                       # 断网一律不发 WAKE/UNLOCK
        self.assertEqual(last_wake, 0.0)               # 不更新冷却基准，恢复后立即补
        self.assertIn("断网跳过", note)

    def test_first_command_fails_stops_chain(self):
        sent = []

        def fake_send(command):
            sent.append(command)
            return False, "connect_fail refused"

        with mock.patch.object(heartbeat_actions, "append_alive_diary"), \
                mock.patch.object(heartbeat_actions, "send_app_command", side_effect=fake_send), \
                mock.patch.object(heartbeat_actions, "public_network_reachable", return_value=True), \
                mock.patch.object(self_wake_flow.log_actions, "flog"):
            _, note = self_wake_flow.run_self_wake_cycle(
                8, _probe(False), 0.0, now=2100.0)
        self.assertEqual(sent, ["WAKE"])
        self.assertIn("WAKE=fail", note)

    def test_cooldown_blocks_second_wake(self):
        with mock.patch.object(heartbeat_actions, "append_alive_diary"), \
                mock.patch.object(heartbeat_actions, "send_app_command") as send, \
                mock.patch.object(self_wake_flow.log_actions, "flog"):
            last_wake, note = self_wake_flow.run_self_wake_cycle(
                9, _probe(False), 3000.0, now=3010.0)
        send.assert_not_called()
        self.assertEqual(last_wake, 3000.0)
        self.assertEqual(note, "")


class TestAliveDiary(unittest.TestCase):
    """存活日记：追加、带递增序号、超上限裁掉旧行。"""

    def test_append_and_prune(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "bot_alive.txt")
            with mock.patch.object(heartbeat_actions, "alive_file_path", return_value=path):
                heartbeat_actions.append_alive_diary(1, now=1000.0)
                heartbeat_actions.append_alive_diary(2, now=1010.0)
                with open(path, "r", encoding="utf-8") as fp:
                    lines = fp.readlines()
                self.assertEqual(len(lines), 2)
                self.assertIn("seq=1", lines[0])
                self.assertIn("seq=2", lines[1])

                for seq in range(3, heartbeat_actions.ALIVE_DIARY_MAX_LINES + 40):
                    heartbeat_actions.append_alive_diary(seq, now=1000.0 + seq)
                with open(path, "r", encoding="utf-8") as fp:
                    lines = fp.readlines()
                self.assertEqual(len(lines), heartbeat_actions.ALIVE_DIARY_MAX_LINES)
                self.assertIn("seq=%d" % (heartbeat_actions.ALIVE_DIARY_MAX_LINES + 39),
                              lines[-1])


class TestWakeConfig(unittest.TestCase):
    """看护配置：首次整套写入，二次保留手改值只对齐日记路径。"""

    def test_publish_keeps_manual_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(heartbeat_actions, "wake_config_dir", return_value=tmp), \
                    mock.patch.object(heartbeat_actions, "alive_file_path",
                                      return_value=os.path.join(tmp, "bot_alive.txt")):
                path = heartbeat_actions.publish_wake_config()
                self.assertTrue(os.path.exists(path))
                with open(path, "r", encoding="utf-8") as fp:
                    self.assertIn("qqbot", fp.read())

                with open(path, "w", encoding="utf-8") as fp:
                    fp.write('{"name": "qqbot", "stale_seconds": 15, "alive_file": "/旧路径"}')
                heartbeat_actions.publish_wake_config()
                with open(path, "r", encoding="utf-8") as fp:
                    merged = json.load(fp)
                self.assertEqual(merged["stale_seconds"], 15)               # 手改阈值保留
                self.assertEqual(merged["alive_file"], os.path.join(tmp, "bot_alive.txt"))


class TestEnabledSwitch(unittest.TestCase):
    """总闸开关：qqbot.json 的 enabled=false 时两层唤醒一起停，日记照写。"""

    def test_disabled_skips_wake_but_keeps_diary(self):
        with mock.patch.object(heartbeat_actions, "append_alive_diary") as diary, \
                mock.patch.object(heartbeat_actions, "wake_config_enabled", return_value=False), \
                mock.patch.object(heartbeat_actions, "send_app_command") as send:
            last_wake, note = self_wake_flow.run_self_wake_cycle(
                9, _probe(False, "最后帧=300s前"), 0.0, now=3000.0)
        diary.assert_called_once()                                  # 日记照写
        send.assert_not_called()                                    # 唤醒停掉
        self.assertEqual(last_wake, 0.0)
        self.assertEqual(note, "")

    def test_wake_config_enabled_defaults(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(heartbeat_actions, "wake_config_dir", return_value=tmp):
                # 文件不存在 → 缺省参与看护
                self.assertTrue(heartbeat_actions.wake_config_enabled())
                # 手写 enabled=false → 两层一起停
                path = os.path.join(tmp, heartbeat_actions.WAKE_CONFIG_FILE_NAME)
                with open(path, "w", encoding="utf-8") as fp:
                    json.dump({"name": "qqbot", "enabled": False}, fp)
                self.assertFalse(heartbeat_actions.wake_config_enabled())
                # 坏 json → 按缺省 True 处理，不至于把看护静默关死
                with open(path, "w", encoding="utf-8") as fp:
                    fp.write("not json")
                self.assertTrue(heartbeat_actions.wake_config_enabled())


if __name__ == "__main__":
    unittest.main()
