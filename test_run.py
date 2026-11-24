#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""run.py.kill_stale_service_processes / 服务代码指纹自动重启 的单元测试（mock ps + 临时目录，不动真实进程）。"""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import run


def _ps(pid, ppid, args):
    return "%d %d %s" % (pid, ppid, args)


class TestKillStaleServiceProcesses(unittest.TestCase):
    """多实例根因：强杀 run.py 留下 qq_bot.py 孤儿 → 启动时自动 SIGTERM 清理。"""

    def setUp(self):
        self.services = [SimpleNamespace(entry="wm-bot/python/qq_bot.py")]

    def _run_kill(self, ps_out):
        with patch.object(run.subprocess, "check_output", return_value=ps_out), \
                patch.object(run.os, "kill") as kill, \
                patch.object(run.time, "sleep"):
            run.kill_stale_service_processes(self.services)
        return kill

    def test_kills_stale_service_and_skips_self_parent_and_noise(self):
        # 残留 qq_bot.py（PPID=1）要杀；自己、父进程、grep、无关 python 都跳过
        ps_out = "\n".join([
            "PID PPID ARGS",
            _ps(os.getpid(), 1, "python run.py"),            # 自己 → 脚本名不匹配
            _ps(os.getppid(), 1, "bash -c nohup python run.py"),  # 父 → 跳过
            _ps(20001, 1, "/usr/bin/python /sdcard/qq_bot.py"),   # 孤儿 → 杀
            _ps(20002, 1, "grep qq_bot.py"),                 # 无 python → 跳过
            _ps(20003, 1, "/usr/bin/python other_service.py"),    # 脚本名不匹配
        ])
        kill = self._run_kill(ps_out)
        killed = [c.args[0] for c in kill.call_args_list]
        self.assertEqual(killed, [20001])

    def test_no_match_sends_nothing(self):
        ps_out = "\n".join(["PID PPID ARGS",
                            _ps(30001, 1, "python run.py")])
        kill = self._run_kill(ps_out)
        kill.assert_not_called()

    def test_ps_failure_does_not_raise(self):
        with patch.object(run.subprocess, "check_output",
                          side_effect=OSError("no ps")), \
                patch.object(run.os, "kill") as kill, \
                patch.object(run.updater, "elog"):
            run.kill_stale_service_processes(self.services)  # 不应抛异常
        kill.assert_not_called()

    def test_already_exited_is_ignored(self):
        # 进程在 list 之后自己退出 → ProcessLookupError 属正常竞态，不抛、继续清别的
        ps_out = "\n".join(["PID PPID ARGS",
                            _ps(40001, 1, "/usr/bin/python /sdcard/qq_bot.py")])
        with patch.object(run.subprocess, "check_output", return_value=ps_out), \
                patch.object(run.os, "kill",
                             side_effect=ProcessLookupError), \
                patch.object(run.time, "sleep"):
            run.kill_stale_service_processes(self.services)  # 不应抛异常

    def test_empty_services_sends_nothing(self):
        with patch.object(run.subprocess, "check_output") as ps, \
                patch.object(run.os, "kill") as kill:
            run.kill_stale_service_processes([])
        ps.assert_not_called()
        kill.assert_not_called()


class TestCodePullEnabled(unittest.TestCase):
    """公共库代码拉取开关：UPDATER_GIT_PULL 关时代码探头不装；私有库开关独立。"""

    def test_off_values_disable_code_pull(self):
        for value in ("0", "false", "NO", " off "):
            self.assertFalse(run.code_pull_enabled({"UPDATER_GIT_PULL": value}))

    def test_missing_or_on_values_keep_code_pull(self):
        self.assertTrue(run.code_pull_enabled({}))          # 缺省仍启用（向前兼容）
        for value in ("1", "true", "yes", "on"):
            self.assertTrue(run.code_pull_enabled({"UPDATER_GIT_PULL": value}))

    def test_private_switch_does_not_affect_code_pull(self):
        # 两个开关相互独立：关私有库不影响公共库代码拉取
        self.assertTrue(run.code_pull_enabled({"UPDATER_PRIVATE_PULL": "0"}))


class TestPrivatePullEnabled(unittest.TestCase):
    """私有库数据 / 配置拉取开关：UPDATER_PRIVATE_PULL 关时走本地模式。"""

    def test_off_values_disable_private_pull(self):
        for value in ("0", "false", "NO", " off "):
            self.assertFalse(run.private_pull_enabled({"UPDATER_PRIVATE_PULL": value}))

    def test_missing_or_on_values_keep_private_pull(self):
        self.assertTrue(run.private_pull_enabled({}))       # 缺省仍启用（向前兼容）
        for value in ("1", "true", "yes", "on"):
            self.assertTrue(run.private_pull_enabled({"UPDATER_PRIVATE_PULL": value}))

    def test_code_switch_does_not_affect_private_pull(self):
        self.assertTrue(run.private_pull_enabled({"UPDATER_GIT_PULL": "0"}))


class TestOfflineSignalStore(unittest.TestCase):
    """私有库拉取关闭时信号源走本地：无 sync、不 fetch、signal 恒不更新、不联网。"""

    def test_offline_store_is_local_and_has_no_sync(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = {"UPDATER_LOCAL_DIR": tmp}
            store = run.updater.make_signal_store(cfg, service="wm-bot", offline=True)
            self.assertIsInstance(store, run.updater.LocalStore)
            self.assertFalse(hasattr(store, "sync"))       # gbase=None，主循环不发 fetch
            sig = store.signal()
            self.assertFalse(sig.need_update)              # 读不到本地 run* → 不更新

    def test_online_store_is_git_signal(self):
        cfg = {"UPDATER_DATA_REPO": "git@example.test:repo.git"}
        store = run.updater.make_signal_store(cfg, offline=False)
        self.assertIsInstance(store, run.updater.GitSignalStore)
        self.assertTrue(hasattr(store, "sync"))


class _ServiceCodeFixture(unittest.TestCase):
    """公共夹具：临时目录里造一个 services.json 风格的服务代码目录，打桩 run.HERE。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.service = SimpleNamespace(name="wm-bot", entry="wm-bot/python/qq_bot.py")
        code_dir = Path(self.tmp.name) / "wm-bot" / "python"
        code_dir.mkdir(parents=True)
        self.code_dir = code_dir
        here = patch.object(run, "HERE", Path(self.tmp.name))
        here.start()
        self.addCleanup(here.stop)

    def write_py(self, name, text):
        (self.code_dir / name).write_text(text, encoding="utf-8")


class TestServiceCodeFingerprint(_ServiceCodeFixture):
    """指纹 = 顶层 .py 的 mtime+size；scp 覆盖 .py 必变，data/ 下运行数据不算。"""

    def test_py_change_updates_fingerprint(self):
        self.write_py("qq_bot.py", "# old\n")
        before = run.service_code_fingerprint(self.service)
        self.write_py("qq_bot.py", "# new line added\n")
        self.assertNotEqual(run.service_code_fingerprint(self.service), before)

    def test_data_dir_change_keeps_fingerprint(self):
        self.write_py("qq_bot.py", "# same\n")
        before = run.service_code_fingerprint(self.service)
        (self.code_dir / "data").mkdir()
        (self.code_dir / "data" / "groups.txt").write_text("x", encoding="utf-8")
        self.assertEqual(run.service_code_fingerprint(self.service), before)

    def test_subdir_py_change_updates_fingerprint(self):
        """三层拆分后子目录 .py 变化也必须触发指纹（否则改分层代码不重启）。"""
        self.write_py("qq_bot.py", "# entry\n")
        actions = self.code_dir / "actions"
        actions.mkdir()
        (actions / "msg_action.py").write_text("# old\n", encoding="utf-8")
        before = run.service_code_fingerprint(self.service)
        (actions / "msg_action.py").write_text("# new line\n", encoding="utf-8")
        self.assertNotEqual(run.service_code_fingerprint(self.service), before)

    def test_pycache_change_keeps_fingerprint(self):
        """__pycache__ 是缓存，不该触发指纹。"""
        self.write_py("qq_bot.py", "# same\n")
        before = run.service_code_fingerprint(self.service)
        cache = self.code_dir / "__pycache__"
        cache.mkdir()
        (cache / "qq_bot.cpython-313.pyc").write_bytes(b"x")
        self.assertEqual(run.service_code_fingerprint(self.service), before)


class TestServiceCodeSyntaxOk(_ServiceCodeFixture):
    """语法自检：有语法错就不换进程，避免把跑着的 bot 换成起不来的版本。"""

    def test_valid_code_passes(self):
        self.write_py("qq_bot.py", "x = 1\n")
        self.assertTrue(run.service_code_syntax_ok(self.service))

    def test_syntax_error_blocks_restart(self):
        self.write_py("qq_bot.py", "def broken(:\n")
        with patch.object(run.updater, "elog"):
            self.assertFalse(run.service_code_syntax_ok(self.service))

    def test_subdir_syntax_error_blocks_restart(self):
        """子目录语法错也要阻断重启（防止拆出的分层代码写坏还被换上去）。"""
        self.write_py("qq_bot.py", "x = 1\n")
        flows = self.code_dir / "flows"
        flows.mkdir()
        (flows / "bad.py").write_text("def broken(:\n", encoding="utf-8")
        with patch.object(run.updater, "elog"):
            self.assertFalse(run.service_code_syntax_ok(self.service))


class TestRestartServicesOnCodeChange(_ServiceCodeFixture):
    """首次只记基线；变化才重启；语法错 / 更新过的服务跳过；基线只在成功后刷新。"""

    def setUp(self):
        super().setUp()
        self.write_py("qq_bot.py", "# same\n")
        self.bot = Mock()
        self.bots = {self.service.name: self.bot}
        self.fp = {}

    def test_first_observe_records_baseline_without_restart(self):
        run.restart_services_on_code_change([self.service], self.bots, self.fp)
        self.assertIn("wm-bot", self.fp)
        self.bot.stop.assert_not_called()
        self.bot.start.assert_not_called()

    def test_changed_code_restarts_and_refreshes_baseline(self):
        run.restart_services_on_code_change([self.service], self.bots, self.fp)
        baseline = self.fp["wm-bot"]
        self.write_py("qq_official.py", "# pushed\n")
        with patch.object(run.updater, "flog"):
            restarted = run.restart_services_on_code_change(
                [self.service], self.bots, self.fp)
        self.assertEqual(restarted, ["wm-bot"])
        self.bot.stop.assert_called_once()
        self.bot.start.assert_called_once()
        self.assertNotEqual(self.fp["wm-bot"], baseline)

    def test_syntax_error_keeps_old_process_and_baseline(self):
        run.restart_services_on_code_change([self.service], self.bots, self.fp)
        baseline = self.fp["wm-bot"]
        self.write_py("qq_official.py", "def broken(:\n")
        with patch.object(run.updater, "elog"):
            restarted = run.restart_services_on_code_change(
                [self.service], self.bots, self.fp)
        self.assertEqual(restarted, [])
        self.bot.stop.assert_not_called()
        self.assertEqual(self.fp["wm-bot"], baseline)

    def test_skip_names_updates_baseline_without_restart(self):
        run.restart_services_on_code_change([self.service], self.bots, self.fp)
        baseline = self.fp["wm-bot"]
        self.write_py("qq_official.py", "# updated by do_update\n")
        run.restart_services_on_code_change(
            [self.service], self.bots, self.fp, skip_names={"wm-bot"})
        self.bot.stop.assert_not_called()
        self.assertNotEqual(self.fp["wm-bot"], baseline)


class TestCleanLogsDaily(unittest.TestCase):
    """每天一次的日志清理：跨天才跑、同一天不重复、缺模块静默降级。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.day_file = Path(self.tmp.name) / "state" / "log_clean_day.txt"
        self.calls = []
        fake = SimpleNamespace(clean_logs_root=self._fake_clean)
        self.mod_patch = patch.dict(sys.modules, {"log_cleaner": fake})
        self.mod_patch.start()
        self.addCleanup(self.mod_patch.stop)
        self.path_patch = patch.object(run, "LOG_CLEAN_DAY_FILE", self.day_file)
        self.path_patch.start()
        self.addCleanup(self.path_patch.stop)

    def _fake_clean(self, root):
        self.calls.append(root)
        return {"dxx-QQbot": {"archived": ["a.log"], "removed": ["b.log", "c.log"]}}

    def _write_day(self, value):
        self.day_file.parent.mkdir(parents=True, exist_ok=True)
        self.day_file.write_text(value, encoding="utf-8")

    def test_first_run_clears_and_records_today(self):
        with patch.object(run.updater, "flog"), patch.object(run.updater, "elog"):
            self.assertTrue(run.clean_logs_daily())
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.day_file.read_text(encoding="utf-8").strip(),
                         time.strftime("%Y-%m-%d"))

    def test_same_day_does_not_repeat(self):
        self._write_day(time.strftime("%Y-%m-%d"))
        with patch.object(run.updater, "flog"), patch.object(run.updater, "elog"):
            self.assertFalse(run.clean_logs_daily())
        self.assertEqual(self.calls, [])

    def test_new_day_clears_again(self):
        self._write_day("2020-01-01")
        with patch.object(run.updater, "flog"), patch.object(run.updater, "elog"):
            self.assertTrue(run.clean_logs_daily())
        self.assertEqual(len(self.calls), 1)

    def test_missing_module_is_silent(self):
        # 手机副本没同步 common/ 时静默跳过：不抛异常，也不写 Error 日志
        with patch.object(run, "HERE", Path(self.tmp.name)), \
                patch.object(run.updater, "elog") as elog, \
                patch.object(run.updater, "flog"):
            self.assertFalse(run.clean_logs_daily())
        elog.assert_not_called()


if __name__ == "__main__":
    unittest.main()
