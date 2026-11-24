"""qq_official.broadcast_to_groups 的单元测试（mock token + 发消息通道，不联网）。"""
import os
import sys
import time
import threading
import tempfile
import unittest
from unittest.mock import patch
HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import qq_common
import qq_official
from qbot.actions import (
    heartbeat_actions,
    log_actions,
    rest_actions,
)
from qbot.common import log_store
from qbot.flows import official_flow
class TestReplyAtTag(unittest.TestCase):
    """回复 @ 回去：只在「群里 + 这条消息 @ 了机器人」时给标签。"""

    def test_no_tag_when_not_at_me(self):
        self.assertEqual(qq_official.reply_at_tag(
            {"channel": "group", "member_openid": "M1"}, "group"), "",
            "没 @ 机器人就不该 @ 回去")

    def test_no_tag_in_private(self):
        self.assertEqual(qq_official.reply_at_tag(
            {"at_me": True, "member_openid": "M1"}, "user"), "",
            "私聊不加 @ 标签")

    def test_tag_uses_member_openid(self):
        self.assertEqual(qq_official.reply_at_tag(
            {"at_me": True, "member_openid": "M1", "user_id": "U1"}, "group"),
            '<qqbot-at-user id="M1" />')

    def test_fallback_to_user_id(self):
        # 真实事件里 member_openid 偶发为空：回退 user_id，否则「@ 了机器人却不 @ 我」
        self.assertEqual(qq_official.reply_at_tag(
            {"at_me": True, "member_openid": "", "user_id": "U1"}, "group"),
            '<qqbot-at-user id="U1" />')

    def test_empty_when_no_ids(self):
        self.assertEqual(qq_official.reply_at_tag({"at_me": True}, "group"), "")
class TestMentionPlaceholder(unittest.TestCase):
    """@ 占位符四种形态：能剥干净，且只有真正 @机器人 的才点亮 at_me。"""

    def test_strip_all_forms(self):
        for raw in ("<@openid> 平原", "<@all> 平原", "<@!botid> 平原",
                    "<@//9700b570215f656ce30231ee174ed3c1/> 平原"):
            self.assertEqual(qq_official.strip_mention(raw), "平原",
                             "%r 没被剥干净" % raw)

    def test_bot_mention_forms(self):
        for raw in ("<@!botid> 平原",
                    "<@//9700b570215f656ce30231ee174ed3c1/> 平原"):
            self.assertTrue(qq_official._BOT_MENTION_RE.search(raw),
                            "%r 应判为 @机器人" % raw)

    def test_member_mention_not_bot(self):
        for raw in ("<@memberid> 平原", "<@all> 平原"):
            self.assertFalse(qq_official._BOT_MENTION_RE.search(raw),
                             "%r 不该判成 @机器人" % raw)
class TestTraceChain(unittest.TestCase):
    """链路三层记录：单独文件、逐条落盘、完整内容原样不截断。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.log_path = os.path.join(self.tmp.name, "selfcheck_trace.log")
        self.patcher = patch.object(log_actions, "TRACE_LOG_PATH", self.log_path)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        self.tmp.cleanup()

    def test_three_stages_in_order_and_raw_untouched(self):
        url = "https://cdn.example.com/card.png?v=123"
        mk = "![img #618px #900px](%s)\n\n🔧 自检三层：①收到 ②组装 ③已发送" % url
        self.assertTrue(qq_official.trace_chain(
            "收到", "昵称=小明", raw="<@//9700b570/> 平原"))
        self.assertTrue(qq_official.trace_chain(
            "组装", "准备发送 @小明", raw="@小明 平原"))
        self.assertTrue(qq_official.trace_chain(
            "已发送", "方式=Markdown(msg_type=2)", raw=mk))
        with open(self.log_path, encoding="utf-8") as f:
            text = f.read()
        pos = [text.index("| %s |" % s) for s in ("收到", "组装", "已发送")]
        self.assertEqual(pos, sorted(pos), "三层顺序必须是收到→组装→已发送")
        self.assertIn("![img #618px #900px](%s)" % url, text)
        self.assertNotIn("\\n", text, "完整内容不能被转义/处理过")
        self.assertIn("---- 完整内容（代码层原样，未渲染）----", text)

    def test_unknown_stage_does_not_write(self):
        self.assertFalse(qq_official.trace_chain("未知", "x"))
        self.assertFalse(os.path.exists(self.log_path))

    def test_mk_raw_keeps_native_content_and_template_json(self):
        self.assertEqual(qq_official._mk_raw({"content": "![img](u)"}), "![img](u)")
        md = {"custom_template_id": "T1",
              "params": [{"key": "image", "values": ["https://x/y.png"]}]}
        self.assertIn("https://x/y.png", qq_official._mk_raw(md))
class TestReplyChain(unittest.TestCase):
    """真实回复链路：收到 → 组装 → 已发送，第 3 层是完整 mk 原文。"""

    def test_markdown_reply_writes_all_three_layers(self):
        url = "https://cdn.example.com/card.png?v=123"
        mk = {"content": "![img #618px #900px](%s)\n\n🔧 自检报告" % url}
        with tempfile.TemporaryDirectory() as d:
            log_path = os.path.join(d, "selfcheck_trace.log")
            with patch.object(log_actions, "TRACE_LOG_PATH", log_path), \
                    patch.object(official_flow.qq_markdown, "enabled", return_value=True), \
                    patch.object(official_flow.qq_markdown, "send_reply") as sr:
                def fake_send_reply(*a, **kw):
                    cb = kw.get("on_built")
                    if cb:
                        cb("native", mk)
                    return True, {}, "native"

                sr.side_effect = fake_send_reply
                bot = qq_official.OfficialBot(
                    "APP", "SEC", lambda t, c: "🔧 机器人自检")
                ctx = {"channel": "group", "group_id": "G1", "raw": "dxx 自检",
                       "nickname": "小明", "event": "GROUP_AT_MESSAGE_CREATE",
                       "at_me": True, "member_openid": "M1"}
                bot._dispatch_reply("TOK", "group", "G1", "自检", ctx, "MSG1")
            with open(log_path, encoding="utf-8") as f:
                text = f.read()
            for stage in ("收到", "组装", "已发送"):
                self.assertIn("| %s |" % stage, text)
            self.assertIn("[自检] ", text, "自检消息要打标")
            self.assertIn("昵称=小明", text)
            self.assertIn("方式=Markdown(msg_type=2,native)", text)
            self.assertIn(mk["content"], text, "第 3 层必须是完整 mk 原文")
class TestGatewayHealth(unittest.TestCase):
    """网关会话健康：连续无帧/ACK 判假死、会话到期软重连、重连清掉旧心跳链。

    现场现象：进程活着、主动广播正常，但一下午收不到任何群消息。心跳 ACK
    会不断刷新 sock 读超时，服务端「只回 ACK、不推事件」时连接永久假死。
    """

    def test_stale_after_two_heartbeat_intervals(self):
        # interval=45s、factor=2 → 90s 内没有任何帧/ACK 才判假死
        self.assertFalse(qq_official.gateway_is_stale(100.0, 100.0, 189.0, 45.0, 2))
        self.assertTrue(qq_official.gateway_is_stale(100.0, 100.0, 191.0, 45.0, 2))

    def test_recent_frame_clears_stale(self):
        # 服务端还在发任意帧（含 op11 ACK）就不该误判断线
        self.assertFalse(qq_official.gateway_is_stale(200.0, 100.0, 205.0, 45.0, 2))

    def test_no_timestamp_yet_is_not_stale(self):
        self.assertFalse(qq_official.gateway_is_stale(0.0, 0.0, 999.0, 45.0, 2))

    def test_session_expired_and_switchable(self):
        self.assertFalse(qq_official.session_expired(100.0, 699.0, 600))
        self.assertTrue(qq_official.session_expired(100.0, 701.0, 600))
        self.assertFalse(qq_official.session_expired(100.0, 99999.0, 0), "0=关闭软重连")
        self.assertFalse(qq_official.session_expired(0.0, 99999.0, 600), "未开始不算")

    def test_cancel_heartbeat_stops_old_chain(self):
        bot = qq_official.OfficialBot("APP", "SEC", lambda t, c: "")

        class _Timer:
            def __init__(self):
                self.cancelled = False

            def cancel(self):
                self.cancelled = True

        t = _Timer()
        bot._hb_timer = t
        gen = bot._hb_generation
        bot._cancel_heartbeat()
        self.assertTrue(t.cancelled, "旧 Timer 要被 cancel")
        self.assertEqual(bot._hb_generation, gen + 1, "代次递增，旧链下次触发自行退出")
        self.assertIsNone(bot._hb_timer)

    def test_gateway_and_silent_stages_writable(self):
        with tempfile.TemporaryDirectory() as d:
            log_path = os.path.join(d, "selfcheck_trace.log")
            with patch.object(log_actions, "TRACE_LOG_PATH", log_path):
                self.assertTrue(qq_official.trace_chain("连接", "进程已启动"))
                self.assertTrue(qq_official.trace_chain("静默", "白名单外"))
            with open(log_path, encoding="utf-8") as f:
                text = f.read()
            self.assertIn("| 连接 | 进程已启动", text)
            self.assertIn("| 静默 | 白名单外", text)

    def test_stale_watchdog_closes_conn_and_stops_chain(self):
        bot = qq_official.OfficialBot("APP", "SEC", lambda t, c: "")

        class _Conn:
            def __init__(self):
                self.closed = False

            def send_text(self, text):
                pass

            def close(self):
                self.closed = True

        conn = _Conn()
        with patch.object(official_flow.threading, "Timer") as timer:
            bot._start_heartbeat(conn, 45.0)
            hb = timer.call_args[0][1]
            old = time.time() - 200
            bot._last_frame_at = old
            bot._last_ack_at = old
            with patch.object(log_actions, "flog"), \
                    patch.object(log_actions, "trace_chain", return_value=True):
                hb()
        self.assertTrue(conn.closed, "判假死后必须主动关掉 conn 触发重连")

    def test_heartbeat_thread_ends_expired_session_even_if_loop_stuck(self):
        bot = qq_official.OfficialBot("APP", "SEC", lambda t, c: "")

        class _Conn:
            def __init__(self):
                self.closed = False
                self.sent = []

            def send_text(self, text):
                self.sent.append(text)

            def close(self):
                self.closed = True

        conn = _Conn()
        with patch.object(official_flow.threading, "Timer") as timer:
            bot._start_heartbeat(conn, 45.0)
            hb = timer.call_args[0][1]
            now = time.time()
            bot._session_max = 600.0
            bot._session_started_at = now - 700.0
            # ACK/帧都新鲜：看门狗不触发，只有「会话到期」该触发
            bot._last_frame_at = now
            bot._last_ack_at = now
            with patch.object(log_actions, "flog"), \
                    patch.object(log_actions, "trace_chain", return_value=True):
                hb()
        self.assertTrue(conn.closed, "读循环卡住时心跳线程也要能强制重建会话")
        self.assertEqual(conn.sent, [], "到期直接断连，不再往旧连接发心跳")

    def test_session_expiry_ends_loop_on_ack(self):
        bot = qq_official.OfficialBot("APP", "SEC", lambda t, c: "")
        bot._session_max = 600.0
        bot._session_started_at = time.time() - 700.0

        class _Conn:
            def __init__(self):
                self.frames = [b'{"op": 11}']

            def recv_message(self):
                if not self.frames:
                    raise AssertionError("会话到期后不该继续读下一帧")
                return ("text", self.frames.pop(0))

            def send_close(self):
                pass

        # 服务端「只回 ACK、不推事件」：靠 ACK 触发软重连，_loop 正常返回
        with patch.object(log_actions, "flog"), \
                patch.object(log_actions, "trace_chain", return_value=True):
            bot._loop(_Conn(), "TOK")
class TestFlowLogRotation(unittest.TestCase):
    """按天归档 + 保留天数自动清理（全在临时目录，不碰真实 data/）。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.path = os.path.join(self.dir, "bot_flow.log")
        for target, name, value in ((log_store, "LOG_DIR", self.dir),
                                    (log_actions, "_LOG_PATH", self.path),
                                    (log_actions, "_flow_log_day", None)):
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.today = time.strftime("%Y-%m-%d")
        self.noon = time.mktime(
            time.strptime(self.today + " 12:00:00", "%Y-%m-%d %H:%M:%S"))

    def _write(self, name, text=""):
        with open(os.path.join(self.dir, name), "w", encoding="utf-8") as f:
            f.write(text)

    def _read(self, name="bot_flow.log"):
        with open(os.path.join(self.dir, name), encoding="utf-8") as f:
            return f.read()

    def test_archive_name_roundtrip_and_foreign_files(self):
        name = qq_official.flow_log_archive_name("2026-11-09")
        self.assertEqual(name, "bot_flow-2026-11-09.log")
        self.assertEqual(qq_official.flow_log_archived_day(name), "2026-11-09")
        for other in ("bot_flow.log", "groups.txt", "bot_flow-bad.log",
                      "bot_flow-2026-13-01.log", "bot_flow-2026-1-09.log",
                      "other-2026-11-09.log", "bot_flow-2026-11-09.txt"):
            self.assertEqual(qq_official.flow_log_archived_day(other), "")

    def test_keep_days_values(self):
        for raw, expected in (("7", 7), ("3", 3), ("1", 1), ("0", 0),
                              ("abc", 7), ("-1", 7)):
            with patch.dict(os.environ, {"WM_FLOW_LOG_DAYS": raw}):
                self.assertEqual(qq_official.flow_log_keep_days(), expected, raw)

    def test_cutoff_and_prune_only_expired_archives(self):
        self.assertEqual(qq_official.flow_log_cutoff("2026-11-09", 7), "2026-11-03")
        self.assertEqual(qq_official.flow_log_cutoff("2026-11-09", 1), "2026-11-09")
        days = ("2026-11-01", "2026-11-02", "2026-11-06",
                "2026-11-07", "2026-11-08")
        for day in days:
            self._write(qq_official.flow_log_archive_name(day))
        for name in ("bot_flow.log", "groups.txt", "bot_flow-bad.log"):
            self._write(name)
        removed = qq_official.flow_log_prune(self.dir, "2026-11-09", 3)
        self.assertEqual(removed, [
            "bot_flow-2026-11-01.log", "bot_flow-2026-11-02.log",
            "bot_flow-2026-11-06.log"])
        for name in ("bot_flow.log", "groups.txt", "bot_flow-bad.log",
                     "bot_flow-2026-11-07.log", "bot_flow-2026-11-08.log"):
            self.assertTrue(os.path.exists(os.path.join(self.dir, name)), name)
        self.assertEqual(qq_official.flow_log_prune(self.dir, "2026-11-09", 0), [])
        self.assertTrue(os.path.exists(os.path.join(self.dir, "bot_flow.log")))

    def test_same_day_restart_appends_instead_of_truncating(self):
        with patch.dict(os.environ, {"WM_FLOW_LOG_DAYS": "7"}):
            qq_official.flog("上午的记录", now=self.noon)
            log_actions._flow_log_day = None       # 模拟当天重启
            qq_official.flog("下午的记录", now=self.noon + 60)
        text = self._read()
        self.assertIn("上午的记录", text)
        self.assertIn("下午的记录", text)
        self.assertEqual(len(text.strip().splitlines()), 2)

    def test_cross_day_archives_and_prunes(self):
        yesterday = time.strftime(
            "%Y-%m-%d", time.localtime(self.noon - 86400))
        self._write("bot_flow.log", "昨天的记录\n")
        os.utime(self.path, (self.noon - 86400, self.noon - 86400))
        self._write(qq_official.flow_log_archive_name(
            time.strftime("%Y-%m-%d", time.localtime(self.noon - 10 * 86400))))
        with patch.dict(os.environ, {"WM_FLOW_LOG_DAYS": "3"}):
            qq_official.flog("今天的记录", now=self.noon)
        archive = qq_official.flow_log_archive_name(yesterday)
        self.assertIn("昨天的记录", self._read(archive))
        current = self._read()
        self.assertIn("今天的记录", current)
        self.assertNotIn("昨天的记录", current)
        self.assertFalse(os.path.exists(os.path.join(
            self.dir, qq_official.flow_log_archive_name(
                time.strftime("%Y-%m-%d", time.localtime(self.noon - 10 * 86400))))))

    def test_existing_archive_is_appended_not_overwritten(self):
        self._write("bot_flow.log", "新的一段\n")
        archive = os.path.join(self.dir,
                               qq_official.flow_log_archive_name("2026-11-08"))
        self._write(os.path.basename(archive), "旧的一段\n")
        qq_official._flow_log_archive(self.path, archive)
        text = self._read(os.path.basename(archive))
        self.assertIn("旧的一段", text)
        self.assertIn("新的一段", text)
        self.assertFalse(os.path.exists(self.path))
class TestTraceLogRotation(unittest.TestCase):
    """selfcheck_trace.log 与 bot_flow 共用保留天数，但归档前缀互相隔离。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.path = os.path.join(self.dir, "selfcheck_trace.log")
        for target, name, value in ((log_store, "LOG_DIR", self.dir),
                                    (log_actions, "TRACE_LOG_PATH", self.path),
                                    (log_actions, "_flow_log_day", None),
                                    (log_actions, "_trace_log_day", None)):
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.today = time.strftime("%Y-%m-%d")
        self.noon = time.mktime(
            time.strptime(self.today + " 12:00:00", "%Y-%m-%d %H:%M:%S"))

    def _write(self, name, text=""):
        with open(os.path.join(self.dir, name), "w", encoding="utf-8") as f:
            f.write(text)

    def _read(self, name="selfcheck_trace.log"):
        with open(os.path.join(self.dir, name), encoding="utf-8") as f:
            return f.read()

    def test_trace_prefix_is_separate_from_bot_flow(self):
        name = qq_official.flow_log_archive_name(
            "2026-11-09", qq_official.TRACE_LOG_PREFIX)
        self.assertEqual(name, "selfcheck_trace-2026-11-09.log")
        self.assertEqual(qq_official.flow_log_archived_day(
            name, qq_official.TRACE_LOG_PREFIX), "2026-11-09")
        self.assertEqual(qq_official.flow_log_archived_day(name), "")
        bot = qq_official.flow_log_archive_name("2026-11-09")
        self.assertEqual(qq_official.flow_log_archived_day(
            bot, qq_official.TRACE_LOG_PREFIX), "")

    def test_prune_trace_never_touches_bot_flow_archives(self):
        for day in ("2026-11-01", "2026-11-08"):
            self._write(qq_official.flow_log_archive_name(
                day, qq_official.TRACE_LOG_PREFIX))
            self._write(qq_official.flow_log_archive_name(day))
        removed = qq_official.flow_log_prune(
            self.dir, "2026-11-09", 3, qq_official.TRACE_LOG_PREFIX)
        self.assertEqual(removed, ["selfcheck_trace-2026-11-01.log"])
        self.assertTrue(os.path.exists(os.path.join(
            self.dir, "bot_flow-2026-11-01.log")))
        self.assertTrue(os.path.exists(os.path.join(
            self.dir, "selfcheck_trace-2026-11-08.log")))

    def test_trace_chain_same_day_appends(self):
        with patch.dict(os.environ, {"WM_FLOW_LOG_DAYS": "7"}):
            self.assertTrue(qq_official.trace_chain("收到", "第一条"))
            log_actions._trace_log_day = None     # 模拟当天重启
            self.assertTrue(qq_official.trace_chain("已发送", "第二条"))
        text = self._read()
        self.assertIn("第一条", text)
        self.assertIn("第二条", text)
        self.assertEqual(len(text.strip().splitlines()), 2)

    def test_trace_chain_cross_day_archives_and_prunes(self):
        yesterday = time.strftime(
            "%Y-%m-%d", time.localtime(self.noon - 86400))
        old = time.strftime("%Y-%m-%d", time.localtime(self.noon - 10 * 86400))
        self._write("selfcheck_trace.log", "昨天的链路\n")
        os.utime(self.path, (self.noon - 86400, self.noon - 86400))
        self._write(qq_official.flow_log_archive_name(
            old, qq_official.TRACE_LOG_PREFIX))
        with patch.dict(os.environ, {"WM_FLOW_LOG_DAYS": "3"}):
            self.assertTrue(qq_official.trace_chain(
                "已发送", "今天的链路", raw="![img](https://example.com/a.png)"))
        archive = qq_official.flow_log_archive_name(
            yesterday, qq_official.TRACE_LOG_PREFIX)
        self.assertIn("昨天的链路", self._read(archive))
        current = self._read()
        self.assertIn("今天的链路", current)
        self.assertIn("![img](https://example.com/a.png)", current)
        self.assertNotIn("昨天的链路", current)
        self.assertFalse(os.path.exists(os.path.join(
            self.dir, qq_official.flow_log_archive_name(
                old, qq_official.TRACE_LOG_PREFIX))))
class TestReplyStageLog(unittest.TestCase):
    """服务端运行日志：真实开始时刻 + 逐阶段耗时，以及上传预算配额。

    用户 2026-11-13 要求：日志不能只有「收到→发出」一个端到端总秒数，
    要写一条真实开始时间并按阶段拆开，事后看日志就知道时间花在哪。
    """

    CLOCK_RE = r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3}$"

    def test_wall_clock_has_full_date_and_milliseconds(self):
        """固定墙钟秒 → 完整日期 + 毫秒，且不依赖当前时刻。"""
        clock = qq_official.format_wall_clock(1700000000.25)
        self.assertRegex(clock, self.CLOCK_RE)
        self.assertTrue(clock.startswith(
            time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(1700000000.25))))
        self.assertTrue(clock.endswith(".250"))

    def test_upload_budget_keeps_17s_sla_with_3s_text_reserve(self):
        """B：总账 17 秒不变，文本预留定为 3 秒，上传上限 14 秒。"""
        self.assertEqual(qq_official.REPLY_SLA_SECONDS, 17.0)
        self.assertEqual(qq_official.REPLY_TEXT_RESERVE_SECONDS, 3.0)
        self.assertAlmostEqual(
            qq_official.REPLY_SLA_SECONDS - qq_official.REPLY_TEXT_RESERVE_SECONDS,
            14.0)

    def test_reply_start_and_stage_logs_real_clock(self):
        """一次回复要写「回复开始」+ 阶段日志，已发送行能对着开始时刻。"""
        events = []

        def fake_life(thread, event, **kv):
            events.append((thread, event, kv))

        bot = qq_official.OfficialBot("APP", "SEC", lambda t, c: "平原正文")
        bot._async_replies = False
        with patch.object(log_actions, "life", fake_life), \
                patch.object(log_actions, "flog"), \
                patch.object(log_actions, "trace_chain", return_value=False), \
                patch.object(rest_actions, "send_message", return_value=(True, {})), \
                patch.object(official_flow.qq_markdown, "enabled", return_value=False):
            bot._dispatch_reply("TOK", "group", "G1", "dxx平原",
                                {"recv_wall": time.time() - 0.3}, "MSG1")

        starts = [kv for _t, event, kv in events if event == "回复开始"]
        self.assertEqual(len(starts), 1)
        self.assertRegex(starts[0]["开始时刻"], self.CLOCK_RE)
        self.assertRegex(starts[0]["收到时刻"], self.CLOCK_RE)
        self.assertEqual(starts[0]["文本预留秒"], 3.0)
        self.assertGreater(starts[0]["上传预算秒"], 13.0)
        stages = [kv for _t, event, kv in events if event == "阶段"]
        self.assertGreaterEqual(len(stages), 2)
        for kv in stages:
            self.assertRegex(kv["时刻"], self.CLOCK_RE)
            self.assertIn("距开始秒", kv)
            self.assertIn("阶段耗时秒", kv)
        sent = [kv for _t, event, kv in events if event == "已发送"]
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["开始时刻"], starts[0]["开始时刻"])

    def test_no_budget_skips_second_send_reply(self):
        """A①：预算已尽时不再换 msg_id 重跑一轮必然失败的上行请求。"""
        bot = qq_official.OfficialBot("APP", "SEC", lambda t, c: "平原正文")
        bot._async_replies = False
        budgets = []

        def fake_send_reply(*a, **kw):
            budgets.append(kw.get("budget_seconds"))
            return False, "NO_BUDGET: 卡片上传超时", "native"

        with patch.object(log_actions, "flog"), \
                patch.object(log_actions, "trace_chain", return_value=False), \
                patch.object(rest_actions, "send_message", return_value=(True, {})), \
                patch.object(official_flow.qq_markdown, "enabled", return_value=True), \
                patch.object(official_flow.qq_markdown, "fallback_enabled", return_value=True), \
                patch.object(official_flow.qq_markdown, "send_reply",
                             side_effect=fake_send_reply):
            bot._dispatch_reply("TOK", "group", "G1", "dxx平原", {}, "MSG1")
        self.assertEqual(len(budgets), 1)

    def test_card_upload_keeps_image_when_queue_ate_the_sla(self):
        """排队（Doze 冻结 / 断线补发）把 SLA 吃光时，有卡片图仍补保底预算传图。

        现网实测 2026-11-23：手机冻结 12~29 秒才处理事件，上传预算算成
        1.63s / -15.45s，紫卡分析和帮助菜单都退化成纯文字——用户明确要求
        图片优先，所以有图时必须补到保底额度再上传。
        """
        bot = qq_official.OfficialBot(
            "APP", "SEC", lambda t, c: qq_common.ImageReply("平原正文", [b"png"]))
        bot._async_replies = False
        budgets = []

        def fake_send_reply(*a, **kw):
            budgets.append(kw.get("budget_seconds"))
            return False, "boom", "native"

        with patch.object(log_actions, "flog"), \
                patch.object(log_actions, "trace_chain", return_value=False), \
                patch.object(rest_actions, "send_message", return_value=(True, {})), \
                patch.object(official_flow.qq_markdown, "enabled", return_value=True), \
                patch.object(official_flow.qq_markdown, "fallback_enabled", return_value=True), \
                patch.object(official_flow.qq_markdown, "send_reply",
                             side_effect=fake_send_reply):
            bot._dispatch_reply("TOK", "group", "G1", "dxx平原",
                                {"recv_wall": time.time() - 12.0}, "MSG1")
        self.assertTrue(budgets, "有卡片图就必须尝试上传，不能直接发文字")
        for budget in budgets:
            self.assertGreaterEqual(
                budget, qq_official.REPLY_CARD_MIN_UPLOAD_SECONDS - 0.01,
                "排队超时也要补到卡片保底预算，否则又退化成纯文字")

class TestConnectionStatusNote(unittest.TestCase):
    """指令回复附带连接状态：在线时长 / 上次断线空窗 / 预计窗口。"""

    def test_unknown_session_returns_empty(self):
        # 会话时间未知（0）→ 不凭空造状态，返回空串
        self.assertEqual(
            qq_official.build_connection_status_note(2000.0, 0.0, 120.0), "")

    def test_online_seconds(self):
        # 会话建立 45 秒、无断线空窗 → 带「已在线 45.0 秒」、不带「上次断线」
        note = qq_official.build_connection_status_note(1045.0, 1000.0, 0.0)
        self.assertIn("已在线 45.0 秒", note)
        self.assertNotIn("上次断线", note)
        self.assertIn("连接状态", note)

    def test_includes_last_gap(self):
        # 上次断线空窗 150 秒（>20）→ 带「上次断线约 150.0 秒」
        note = qq_official.build_connection_status_note(1200.0, 1000.0, 150.0)
        self.assertIn("上次断线约 150.0 秒", note)
        self.assertIn("已在线 200.0 秒", note)

    def test_small_gap_ignored(self):
        # 20 秒以内的小抖动不算断线，不写「上次断线」
        note = qq_official.build_connection_status_note(1010.0, 1000.0, 12.0)
        self.assertNotIn("上次断线", note)

    def test_window_hint(self):
        # 文案带「1~2 分钟」预期，给用户"尽快发"的提示
        note = qq_official.build_connection_status_note(1010.0, 1000.0, 0.0)
        self.assertIn("1~2 分钟", note)
class TestAliveHeartbeat(unittest.TestCase):
    """存活存证：覆盖写单行、路径可覆盖、写失败不抛（APP 靠 mtime 判活）。"""

    def test_write_overwrites_single_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "sub", "bot_alive.txt")
            with patch.dict(os.environ, {qq_official.ALIVE_FILE_KEY: path}):
                first = qq_official.write_alive_heartbeat(now=1000.0)
                second = qq_official.write_alive_heartbeat(now=2000.0)
                self.assertEqual(first, path)
                self.assertEqual(second, path)
                with open(path, encoding="utf-8") as f:
                    lines = f.read().splitlines()
            # 覆盖写而不是追加：反复写也只留一行，天生不需要滚动清理
            self.assertEqual(len(lines), 1)
            self.assertTrue(lines[0].startswith("2000000 pid="))
            self.assertLess(len(lines[0]), 64)

    def test_default_path_in_log_dir(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(qq_official.ALIVE_FILE_KEY, None)
            self.assertEqual(qq_official.alive_file_path(),
                             os.path.join(qq_official.LOG_DIR, "bot_alive.txt"))
            os.environ[qq_official.ALIVE_FILE_KEY] = "  "
            # 空变量按缺省处理，避免启动脚本写了空值就把文件写到当前目录
            self.assertEqual(qq_official.alive_file_path(),
                             os.path.join(qq_official.LOG_DIR, "bot_alive.txt"))

    def test_write_failure_returns_empty(self):
        with patch.object(log_actions.os, "makedirs", side_effect=OSError("boom")):
            self.assertEqual(qq_official.write_alive_heartbeat(now=1.0), "")

    def test_heartbeat_thread_writes_immediately(self):
        # 线程起来后第一拍就写（不等 10 秒），APP 一启动就能读到文件
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "bot_alive.txt")
            with patch.dict(os.environ, {qq_official.ALIVE_FILE_KEY: path}):
                done = threading.Event()
                real = qq_official.write_alive_heartbeat

                def _once(now=None):
                    out = real(now)
                    done.set()
                    return out

                with patch.object(heartbeat_actions, "write_alive_heartbeat", side_effect=_once), \
                        patch.object(heartbeat_actions, "notify_app_alive") as ping:
                    qq_official.start_alive_heartbeat(interval_seconds=3600)
                    self.assertTrue(done.wait(2.0))
                    # 11-21 隔离后：心跳只写存证文件，不再给 APP 报到（APP 自动看门狗已拆）
                    ping.assert_not_called()
            self.assertTrue(os.path.isfile(path))

    def test_notify_app_alive_sends_command(self):
        sent = {}

        class _Sock:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def sendall(self, data):
                sent["data"] = data

            def recv(self, size):
                return b"OK ALIVE ok"

        with patch.object(heartbeat_actions.socket, "create_connection", return_value=_Sock()):
            self.assertTrue(qq_official.notify_app_alive())
        self.assertTrue(sent["data"].endswith(b" ALIVE\n"))

    def test_notify_app_alive_swallows_failure(self):
        # APP 没起 / 9877 未监听属于正常情况：返回 False，绝不抛异常
        with patch.object(heartbeat_actions.socket, "create_connection", side_effect=OSError("refused")):
            self.assertFalse(qq_official.notify_app_alive())
class TestGroupCredit(unittest.TestCase):
    """群胡萝卜余额：文件解析、判定规则、handler 门禁与热加载。"""

    def _write(self, tmpdir, text):
        """在临时目录写一份余额文件，返回路径（不碰真实 data 目录）。"""
        path = os.path.join(tmpdir, "group_credit.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path

    def test_load_accepts_dict_and_plain_number(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write(
                tmp, '{"_说明": "x", "G1": {"carrots": 5}, "G2": -1}')
            self.assertEqual(qq_common.load_group_credit(path), {"G1": 5, "G2": -1})

    def test_load_missing_or_broken_returns_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = os.path.join(tmp, "nope.json")
            self.assertEqual(qq_common.load_group_credit(missing), {})
            broken = self._write(tmp, "{不是合法 json")
            self.assertEqual(qq_common.load_group_credit(broken), {})

    def test_allows_rules(self):
        table = {"A": 0, "B": 3, "C": -1}
        self.assertFalse(qq_common.group_credit_allows(table, "A"))   # 0 = 关闭
        self.assertTrue(qq_common.group_credit_allows(table, "B"))    # >0 = 开启
        self.assertTrue(qq_common.group_credit_allows(table, "C"))    # -1 = 不限
        self.assertTrue(qq_common.group_credit_allows(table, "D"))    # 不在表里 = 不受限

    def test_handler_gates_zero_balance_with_cooldown(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write(tmp, '{"G1": 0}')
            handler = qq_common.make_handler(
                {"G1"}, allow_all=False, groups_file=None, credit_file=path)
            ctx = {"channel": "group", "group_id": "G1"}
            self.assertEqual(handler("dxx 帮助", ctx), qq_common.CREDIT_DENY_REPLY)
            # 冷却期内再发：静默，不重复刷同一句提示
            self.assertIsNone(handler("dxx 帮助", ctx))

    def test_handler_hot_reload_after_topup(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write(tmp, '{"G1": 0}')
            handler = qq_common.make_handler(
                {"G1"}, allow_all=False, groups_file=None, credit_file=path)
            ctx = {"channel": "group", "group_id": "G1"}
            self.assertEqual(handler("dxx 帮助", ctx), qq_common.CREDIT_DENY_REPLY)
            # 充值后文件变化（容量也变，确保 mtime+size 缓存失效），不重启即放行
            self._write(tmp, '{"G1": 50}')
            self.assertNotEqual(handler("dxx 帮助", ctx), qq_common.CREDIT_DENY_REPLY)

    def test_handler_without_credit_file_not_gated(self):
        # 不传 credit_file = 余额门禁未启用，行为与改造前一致
        handler = qq_common.make_handler({"G1"}, allow_all=False, groups_file=None)
        out = handler("帮助", {"channel": "group", "group_id": "G1"})
        self.assertNotEqual(out, qq_common.CREDIT_DENY_REPLY)
class TestResumeReplayWindow(unittest.TestCase):
    """断线期间遗漏的事件能被 op6 Resume 补回，闸门现值 300 秒（11-20 起 120 秒，11-23 放宽）。

    原 12 秒把 91% 的断线挡在补发之外；这里验证闸门的边界与前置条件，
    确保「能补的补回来、没会话信息的不乱补、session 失效有回退余地」。
    下面显式传 120.0 的用例测的是 can_resume/replay_is_stale 的边界逻辑，与闸门现值无关。
    """

    def test_resume_window_is_300_seconds(self):
        self.assertEqual(qq_official.REPLY_RESUME_MAX_SECONDS, 300.0)

    def test_can_resume_within_120s(self):
        # 断线 100 秒、会话信息齐全 → 允许 Resume 补发
        self.assertTrue(qq_official.can_resume("SID", 42, 1000.0, 1100.0, 120.0))

    def test_can_resume_at_boundary(self):
        self.assertTrue(qq_official.can_resume("SID", 42, 1000.0, 1120.0, 120.0))

    def test_cannot_resume_beyond_window(self):
        # 断线 121 秒 → 超窗，回退全新 Identify（消息丢失，靠恢复播报兜底）
        self.assertFalse(qq_official.can_resume("SID", 42, 1000.0, 1121.0, 120.0))

    def test_cannot_resume_without_session(self):
        # 没有 session_id / seq / 结束时刻 → 不能补发
        self.assertFalse(qq_official.can_resume("", 42, 1000.0, 1100.0, 120.0))
        self.assertFalse(qq_official.can_resume("SID", None, 1000.0, 1100.0, 120.0))
        self.assertFalse(qq_official.can_resume("SID", 42, 0.0, 1100.0, 120.0))

    def test_replay_age_within_window_is_fresh(self):
        # 补发回来的事件年龄 90 秒 < 120 → 算新鲜、要回复
        self.assertFalse(qq_official.replay_is_stale(90.0, 120.0))

    def test_replay_age_beyond_window_is_stale(self):
        self.assertTrue(qq_official.replay_is_stale(130.0, 120.0))

    def test_build_resume_payload(self):
        payload = qq_official.build_resume_payload("TOK", "SID", 42)
        self.assertEqual(payload["op"], 6)
        self.assertEqual(payload["d"]["session_id"], "SID")
        self.assertEqual(payload["d"]["seq"], 42)
        self.assertEqual(payload["d"]["token"], "QQBot TOK")
if __name__ == "__main__":
    unittest.main()
