#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
test_official.py — 官方 QQ 机器人对接离线测试（不依赖真实 QQ / 真实网络）

覆盖：
  1) strip_mention：剥离 "<@!bot>" / "<@bot>" 前缀；
  2) TokenManager：mock urlopen 解析 access_token 与过期时间、临近过期自动刷新；
  3) OfficialBot._on_event：群@消息 / 单聊 / 白名单 / 触发词判定（mock send_message）；
  4) 连接+Identify 端到端：起本地 mock gateway（用 onebot 服务端组件），验证
     OfficialBot 完成握手、发出 Identify（鉴权 token 格式正确）；
  5) send_message 请求体：被动回复带 msg_id（事件 d.id）、不带 event_id；
  6) 图文混排：msg_type=7 + content 把卡片图与 /w 指令合成一条消息、
     多图只最后一张带文字、混排被拒/开关关闭时自动回退两条且 /w 不丢。
"""
import os
import sys
import io
import json
import time
import socket
import threading
import queue
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["WM_SOURCE"] = "mock"   # 必须在 import wm 之前：离线测试不发 HTTP
# 本文件测的是原来的富媒体通道（msg_type=7）。Markdown 通道默认开，
# 这里显式关掉做隔离；它的用例在 test_qq_markdown.py 单独覆盖。
os.environ["WM_QQ_MARKDOWN"] = "0"
import onebot
import qq_official
import qq_common
import wm

# 隔离：离线测试用 mock 假价格，绝不能写进真实 data/cache.json，
# 否则下次启动机器人会把 MockSeller 当真实价格秒回给用户。
import tempfile
from pathlib import Path
_TEST_DATA = tempfile.TemporaryDirectory()
wm.DATA_DIR = Path(_TEST_DATA.name)
wm.CACHE_FILE = wm.DATA_DIR / "cache.json"
wm.PACE_FILE = wm.DATA_DIR / "pace.json"
wm.SLUG_FILE = wm.DATA_DIR / "slug.json"


class TestStripMention(unittest.TestCase):
    def test_strip(self):
        self.assertEqual(qq_official.strip_mention("<@!123> wm boltor"), "wm boltor")
        self.assertEqual(qq_official.strip_mention("<@123> zk tigris"), "zk tigris")
        self.assertEqual(qq_official.strip_mention("wm boltor"), "wm boltor")
        self.assertEqual(qq_official.strip_mention("  <@!9>   WM x "), "WM x")
        # 多个 @
        self.assertEqual(qq_official.strip_mention("<@!1><@!2> wm x"), "wm x")


class TestReplyAtTag(unittest.TestCase):
    """@ 了机器人才 @ 回去：群聊用 member_openid 生成官方标签，其余一律不带。

    官方文档：群聊 @ 用户只支持 markdown 消息，标签 `<qqbot-at-user id="..." />`
    的 id 填【群成员 member_openid】（不是 user_openid）。
    """

    def test_group_at_me_gets_tag(self):
        self.assertEqual(
            qq_official.reply_at_tag({"at_me": True, "member_openid": "MO1"}, "group"),
            '<qqbot-at-user id="MO1" />')

    def test_plain_prefix_command_no_tag(self):
        # 带 dxx  的普通指令（没人 @ 机器人）：不 @，与原来一致
        self.assertEqual(
            qq_official.reply_at_tag({"member_openid": "MO1"}, "group"), "")

    def test_no_member_openid_no_tag(self):
        # 取不到 member_openid 就别乱发标签，否则服务端会拒绝整条消息
        self.assertEqual(qq_official.reply_at_tag({"at_me": True}, "group"), "")
        self.assertEqual(qq_official.reply_at_tag(None, "group"), "")

    def test_private_no_tag(self):
        self.assertEqual(
            qq_official.reply_at_tag({"at_me": True, "member_openid": "MO1"}, "user"), "")


class TestTokenManager(unittest.TestCase):
    def _fake_urlopen(self, token, expires_in=7200):
        def fake(req, timeout=10):
            body = json.dumps({"access_token": token, "expires_in": str(expires_in)})
            return io.BytesIO(body.encode("utf-8"))
        return fake

    def test_parse_token(self):
        orig = qq_official.urllib.request.urlopen
        qq_official.urllib.request.urlopen = self._fake_urlopen("TOK123")
        try:
            mgr = qq_official.TokenManager("app", "sec")
            tok = mgr.get_token()
            self.assertEqual(tok, "TOK123")
            self.assertGreater(mgr._expires_at, 0)
            # 重复获取应命中缓存（不重新请求）
            tok2 = mgr.get_token()
            self.assertEqual(tok2, "TOK123")
        finally:
            qq_official.urllib.request.urlopen = orig


class TestSendMessageBody(unittest.TestCase):
    """被动回复请求体校验：必须用 msg_id，且绝不带 event_id（用错会报 40034027）。"""
    def _capture(self):
        captured = {}
        def fake_urlopen(req, timeout=10):
            captured["body"] = json.loads(req.data.decode("utf-8"))
            return io.BytesIO(b'{"id":"ok"}')
        return captured, fake_urlopen

    def _run(self, msg_id=None):
        orig = qq_official.urllib.request.urlopen
        captured, fake = self._capture()
        qq_official.urllib.request.urlopen = fake
        try:
            ok, _ = qq_official.send_message(
                "TOK", "APP", "https://api.bot.qq.com",
                "group", "G1", "hi", msg_id)
        finally:
            qq_official.urllib.request.urlopen = orig
        return ok, captured["body"]

    def test_body_uses_msg_id(self):
        ok, body = self._run("MSG123")
        self.assertTrue(ok)
        self.assertEqual(body.get("msg_id"), "MSG123")
        self.assertNotIn("event_id", body)

    def test_body_without_msg_id(self):
        ok, body = self._run(None)
        self.assertTrue(ok)
        self.assertNotIn("msg_id", body)
        self.assertNotIn("event_id", body)

    def _capture_image_body(self, content=None):
        captured = {}
        orig = qq_official.urllib.request.urlopen

        def fake(req, timeout=15):
            captured["body"] = json.loads(req.data.decode("utf-8"))
            return io.BytesIO(b'{"id":"ok"}')

        qq_official.urllib.request.urlopen = fake
        try:
            ok, _ = qq_official.send_image(
                "TOK", "APP", "https://api.bot.qq.com",
                "group", "G1", "FI123", "M1", content=content)
        finally:
            qq_official.urllib.request.urlopen = orig
        return ok, captured["body"]

    def test_send_image_mixed_body(self):
        """msg_type=7 + media + content = 官方支持的图文混排（仅图片生效）。"""
        ok, body = self._capture_image_body("/w Seller Hi! I want to buy: X for 5 platinum.")
        self.assertTrue(ok)
        self.assertEqual(body["msg_type"], 7)
        self.assertEqual(body["media"], {"file_info": "FI123"})
        self.assertEqual(body["msg_id"], "M1")
        self.assertEqual(body["content"],
                         "/w Seller Hi! I want to buy: X for 5 platinum.")

    def test_send_image_plain_body_has_no_content(self):
        ok, body = self._capture_image_body()
        self.assertTrue(ok)
        self.assertEqual(body["msg_type"], 7)
        self.assertNotIn("content", body)


class TestMixedImageMessage(unittest.TestCase):
    """官方通道：卡片图 + /w 指令合成【一条】图文混排消息。

    走真实 _reply_images（只 mock 上传 / 发图 / 发文本三个网络动作），
    验证消息条数、content 归属，以及混排被拒时的自动回退。
    """

    TAIL = ("英文：/w Seller Hi! I want to buy: Tigris for 800 platinum.\n"
            "中文：/w Seller 你好，我想购买 猛虎 800 铂金.")

    def setUp(self):
        self.bot = qq_official.OfficialBot("app", "sec", lambda t, c: "x")
        self.bot.token_mgr.get_token = lambda *a, **k: "TOK"
        self._orig = (qq_official.upload_image, qq_official.send_image,
                      qq_official.send_message)
        self.image_calls = []
        self.text_calls = []
        qq_official.upload_image = lambda *a, **k: ("FI123", None)
        qq_official.send_image = self._fake_image_ok
        qq_official.send_message = self._fake_text

    def tearDown(self):
        # 异步用例会留工作线程：先叫停，等它们退出，再还原被 monkeypatch 的函数，
        # 否则上一轮的在途发送会落到下一组用例的假 send_message 上（串扰）。
        self.bot._stop.set()
        self._wait_for(lambda: not self.bot._reply_queues, timeout=2.0)
        time.sleep(0.1)
        (qq_official.upload_image, qq_official.send_image,
         qq_official.send_message) = self._orig

    def _fake_image_ok(self, token, appid, api_base, kind, tid, file_info,
                       msg_id=None, content=None):
        self.image_calls.append((file_info, msg_id, content))
        return True, {"id": "ok"}

    def _fake_text(self, token, appid, api_base, kind, target_id, content,
                   msg_id=None):
        self.text_calls.append((content, msg_id))
        return True, {"id": "ok"}

    def _reply(self, pngs=None, tail=None, ctx=None, msg_id="M1"):
        if tail is None:
            tail = self.TAIL
        reply = qq_common.ImageReply("价格列表正文", pngs or [b"\x89PNG"])
        reply.tail = tail
        self.bot.handler = lambda t, c: reply
        self.bot._dispatch_reply("TOK", "group", "G1", "wm boltor",
                                 ctx or {}, msg_id)

    def test_one_message_with_tail(self):
        """默认：1 条图文混排消息带 /w 指令，末尾附响应时间（单位秒）。"""
        self._reply()
        self.assertEqual(len(self.image_calls), 1)
        self.assertTrue(self.image_calls[0][2].startswith(self.TAIL))
        self.assertRegex(self.image_calls[0][2], r"⏱ 响应时间 \d+\.\d 秒$")
        self.assertEqual(self.text_calls, [], "不能再有第二条文本消息")
        self.assertNotIn("wf.m", self.image_calls[0][2])
        self.assertNotIn("RabbitBot", self.image_calls[0][2])

    def test_full_message_also_one_plain_message(self):
        """免 @ 全量消息：一条普通群消息（不带 msg_id），仍是图 + 文字同条。"""
        self._reply(ctx={"channel": "group", "group_id": "G1",
                         "full_message": True})
        self.assertEqual(len(self.image_calls), 1)
        self.assertIsNone(self.image_calls[0][1], "不引用、不 @ 人")
        self.assertTrue(self.image_calls[0][2].startswith(self.TAIL))
        self.assertIn(" 秒", self.image_calls[0][2])
        self.assertEqual(self.text_calls, [])

    def test_no_tail_is_single_image(self):
        """没有 /w（帮助 / 世界状态等）时仍是同一条图文消息，只带响应时间。"""
        self._reply(tail="")
        self.assertEqual(len(self.image_calls), 1)
        self.assertRegex(self.image_calls[0][2] or "",
                         r"^⏱ 响应时间 \d+\.\d 秒$")
        self.assertEqual(self.text_calls, [])

    def test_switch_off_sends_two_messages(self):
        """WM_QQ_MIX_MESSAGE=0：退回「图一条 + 字符串一条」的老行为。"""
        with patch.dict(os.environ, {"WM_QQ_MIX_MESSAGE": "0"}, clear=False):
            self._reply()
        self.assertEqual(len(self.image_calls), 1)
        self.assertIsNone(self.image_calls[0][2])
        self.assertEqual(len(self.text_calls), 1)
        self.assertTrue(self.text_calls[0][0].startswith(self.TAIL))
        self.assertRegex(self.text_calls[0][0], r"⏱ 响应时间 \d+\.\d 秒$")

    def test_mixed_rejected_falls_back_without_losing_whisper(self):
        """服务端拒绝混排（22006）：同一个 file_info 重发纯图 + 单独补文本。"""
        def fake_image(token, appid, api_base, kind, tid, file_info,
                       msg_id=None, content=None):
            self.image_calls.append((file_info, msg_id, content))
            if content:
                return False, "HTTP 400: 22006 消息类型与内容不匹配"
            return True, {"id": "ok"}

        qq_official.send_image = fake_image
        self._reply()
        self.assertEqual(len(self.image_calls), 2, "混排失败后用同一 file_info 重发纯图")
        self.assertEqual(self.image_calls[1][0], "FI123")
        self.assertIsNone(self.image_calls[1][2])
        self.assertEqual(len(self.text_calls), 1)
        self.assertTrue(self.text_calls[0][0].startswith(self.TAIL),
                        "/w 指令不能丢")
        self.assertRegex(self.text_calls[0][0], r"⏱ 响应时间 \d+\.\d 秒$")

    def test_tail_only_on_last_image(self):
        """多张卡片时只把 /w 并进最后一张，前面几张是纯图。"""
        self._reply(pngs=[b"1", b"2", b"3"])
        self.assertEqual(len(self.image_calls), 3)
        self.assertIsNone(self.image_calls[0][2])
        self.assertIsNone(self.image_calls[1][2])
        self.assertTrue(self.image_calls[2][2].startswith(self.TAIL))
        self.assertRegex(self.image_calls[2][2], r"⏱ 响应时间 \d+\.\d 秒$")
        self.assertEqual(self.text_calls, [])

    def test_image_failure_falls_back_to_full_text(self):
        """整条发图都失败：正文 + /w 指令合成一段纯文本发出。"""
        qq_official.send_image = lambda *a, **k: (False, "上传失败")
        self._reply()
        self.assertEqual(len(self.text_calls), 1)
        self.assertIn("价格列表正文", self.text_calls[0][0])
        self.assertIn("/w Seller", self.text_calls[0][0])

    # ---- 用户查询不排队：网关循环只登记，处理交给每会话串行工作线程 ----
    def _wait_for(self, cond, timeout=5.0):
        end = time.time() + timeout
        while time.time() < end:
            if cond():
                return True
            time.sleep(0.02)
        return False

    def test_async_dead_worker_revived(self):
        """工作线程异常退出后，新任务不能烂在队列里：应自动补一个新消费者。"""
        self.bot._async_replies = True
        seen = []

        def h(t, c):
            seen.append(t)
            return qq_common.ImageReply(t, [b"\x89PNG"])

        self.bot.handler = h
        key = "group:G9"
        q = queue.Queue()
        dead = threading.Thread(target=lambda: None)
        dead.start()
        dead.join()
        self.bot._reply_queues[key] = q
        self.bot._reply_threads[key] = dead   # 现场：队列还在，消费者已死

        self.bot._dispatch_reply("TOK", "group", "G9", "hello", {}, "M9")
        self.assertTrue(self._wait_for(lambda: seen == ["hello"]),
                        "线程已死时新任务必须被新消费者接手")
        self.assertTrue(self._wait_for(lambda: len(self.image_calls) == 1))

    def test_async_dispatch_returns_at_once(self):
        """_dispatch_reply 在异步模式下必须立刻返回，别把网关读取循环堵住。"""
        gate = threading.Event()
        started = threading.Event()

        def slow(t, c):
            started.set()
            gate.wait(5)
            return qq_common.ImageReply("价格列表正文", [b"\x89PNG"])

        self.assertFalse(self.bot._async_replies, "默认同步，老测试不受影响")
        self.bot._async_replies = True
        self.bot.handler = slow
        t0 = time.time()
        self.bot._dispatch_reply("TOK", "group", "G1", "wm boltor", {}, "M1")
        self.assertLess(time.time() - t0, 1.0, "登记后应立即返回")
        self.assertTrue(started.wait(5), "查询应已在别的线程里开跑")
        self.assertEqual(self.image_calls, [], "还在处理中，尚未发送")
        gate.set()
        self.assertTrue(self._wait_for(lambda: len(self.image_calls) == 1))

    def test_async_same_conversation_keeps_order(self):
        """同一会话仍一问一答按顺序来，不会因为并行而串台/乱序。"""
        self.bot._async_replies = True
        seen = []

        def h(t, c):
            seen.append(t)
            time.sleep(0.05)
            return qq_common.ImageReply(t, [b"\x89PNG"])

        self.bot.handler = h
        for i in range(3):
            self.bot._dispatch_reply("TOK", "group", "G1", "q%d" % i, {}, "M%d" % i)
        self.assertTrue(self._wait_for(lambda: len(seen) == 3))
        self.assertEqual(seen, ["q0", "q1", "q2"], "同会话必须串行且有序")

    def test_async_other_conversation_not_blocked(self):
        """一个会话的慢查询不能拖住另一个会话（各跑各的线程）。"""
        self.bot._async_replies = True
        gate = threading.Event()

        def h(t, c):
            if t == "slow":
                gate.wait(5)
            return qq_common.ImageReply(t, [b"\x89PNG"])

        self.bot.handler = h
        self.bot._dispatch_reply("TOK", "group", "G1", "slow", {}, "M1")
        self.bot._dispatch_reply("TOK", "group", "G2", "fast", {}, "M2")
        self.assertTrue(self._wait_for(lambda: len(self.image_calls) == 1),
                        "另一会话不该等慢查询")
        gate.set()
        self.assertTrue(self._wait_for(lambda: len(self.image_calls) == 2))



class TestOnEvent(unittest.TestCase):
    def setUp(self):
        os.environ["WM_SOURCE"] = "mock"
        self.calls = []
        self.msg_ids = []

        # 替换全局 send_message 为记录调用
        self._orig_send = qq_official.send_message
        qq_official.send_message = self._fake_send
        # 白名单仅含 "G1"
        self.bot = qq_official.OfficialBot(
            "app", "sec",
            qq_common.make_handler({"G1"}, allow_all=False),
        )

    def tearDown(self):
        qq_official.send_message = self._orig_send

    def _fake_send(self, token, appid, api_base, kind, target_id, content, msg_id=None):
        self.calls.append((kind, target_id, content))
        self.msg_ids.append(msg_id)
        return True, {"id": "ok"}

    def _pkt_group(self, content, gid="G1", mid="M1"):
        return {"op": 0, "t": "GROUP_AT_MESSAGE_CREATE",
                "d": {"group_openid": gid, "content": content, "id": mid}}

    def _pkt_group_full(self, content, gid="G1", mid="M1"):
        """群消息全量模式（免 @）：content 是纯文本，@某人会带 <@openid> 占位。"""
        return {"op": 0, "t": "GROUP_MESSAGE_CREATE",
                "d": {"group_openid": gid, "content": content, "id": mid}}

    def _pkt_c2c(self, content, openid="U1", mid="M2"):
        return {"op": 0, "t": "C2C_MESSAGE_CREATE",
                "d": {"author": {"user_openid": openid}, "content": content, "id": mid}}

    def test_group_whitelisted_trigger(self):
        self.bot._on_event(None, self._pkt_group("<@!bot> dxx wm boltor prime"), "TOK")
        self.assertEqual(len(self.calls), 1)
        kind, gid, content = self.calls[0]
        self.assertEqual(kind, "group")
        self.assertEqual(gid, "G1")
        self.assertIn("boltor prime", content.lower())
        self.assertIn("铂金", content)

    def test_group_not_whitelisted_silent(self):
        self.bot._on_event(None, self._pkt_group("<@!bot> dxx wm boltor", gid="GX"), "TOK")
        self.assertEqual(self.calls, [])

    def test_group_non_trigger_silent(self):
        self.bot._on_event(None, self._pkt_group("<@!bot> 你好啊"), "TOK")
        self.assertEqual(self.calls, [])

    def test_c2c_not_limited(self):
        # 单聊不受白名单限制（WM 查询需带 dxx  前缀）
        self.bot._on_event(None, self._pkt_c2c("dxx zk tigris"), "TOK")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][0], "user")
        self.assertIn("tigris", self.calls[0][2].lower())

    def test_passive_msg_id(self):
        pkt = self._pkt_group("<@!bot> dxx wm boltor", mid="EVENT999")
        self.bot._on_event(None, pkt, "TOK")
        # 被动回复须把事件 d.id 作为 msg_id 传入（不是 event_id）
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][1], "G1")
        self.assertEqual(self.msg_ids[0], "EVENT999")

    def test_group_full_message_no_mention(self):
        # 群消息全量模式：不用 @，直接 "dxx wm boltor" 也要能触发（白名单内）
        self.bot._on_event(None, self._pkt_group_full("dxx wm boltor"), "TOK")
        self.assertEqual(len(self.calls), 1)
        kind, gid, content = self.calls[0]
        self.assertEqual(kind, "group")
        self.assertEqual(gid, "G1")
        self.assertIn("boltor", content.lower())

    def test_group_full_message_mention_placeholder(self):
        # 全量模式里 @某人会变成 <@openid> 占位，剥掉后仍能命中 dxx  前缀 + 触发词
        self.bot._on_event(None, self._pkt_group_full("dxx wm boltor <@7A3B9C1D>"), "TOK")
        self.assertEqual(len(self.calls), 1)
        self.assertIn("boltor", self.calls[0][2].lower())
        self.assertNotIn("<@", self.calls[0][2])

    def test_group_full_message_not_whitelisted_silent(self):
        self.bot._on_event(None, self._pkt_group_full("dxx wm boltor", gid="GX"), "TOK")
        self.assertEqual(self.calls, [])

    def test_group_at_ctx_keeps_member_openid(self):
        """群@消息把 member_openid 记进 ctx：回复要靠它 @ 回去，监控推送也靠它 @ 人。

        官方群聊 author 的 user_openid 是空的（那是单聊字段），以前取错字段 → 一直是
        None，表现出来就是「回复没有 @ 对方、监控也 @ 不到发起人」。
        """
        seen = {}
        self.bot.handler = lambda text, ctx: seen.update(ctx) or None
        pkt = {"op": 0, "t": "GROUP_AT_MESSAGE_CREATE",
               "d": {"group_openid": "G1", "content": "<@!bot> 你好", "id": "M1",
                     "author": {"member_openid": "MO9", "user_openid": "",
                                "username": "阿明"}}}
        self.bot._on_event(None, pkt, "TOK")
        self.assertEqual(seen.get("member_openid"), "MO9")
        self.assertEqual(seen.get("user_id"), "MO9")
        self.assertTrue(seen.get("at_me"))

    def test_group_full_message_at_bot_allows_prefixless(self):
        """全量模式里「@机器人 自检」也走这个事件：带叹号的占位符要认成 at_me，
        否则免前缀的 @ 指令会被当闲聊静默（线上故障：@ 了没反应，带 dxx  才有）。"""
        self.bot._on_event(None, self._pkt_group_full("<@!bot_openid> 自检"), "TOK")
        self.assertEqual(len(self.calls), 1)
        self.assertIn("出图模式", self.calls[0][2])

    def test_group_full_message_at_member_still_silent(self):
        """@ 的是普通成员（占位符没有叹号）：不算对着机器人说，免前缀仍静默。"""
        self.bot._on_event(None, self._pkt_group_full("<@7A3B9C1D> 自检"), "TOK")
        self.assertEqual(self.calls, [])

    def test_group_full_message_at_bot_plain_openid(self):
        """线上真实样本：全量消息里 QQ 把 @机器人 写成不带叹号的
        <@机器人openid>；用自身 openid 精确比对后，免前缀自检不能静默。"""
        self.bot.bot_openid = "9700B570215F656CE30231EE174ED3C1"
        self.bot._on_event(None, self._pkt_group_full(
            "<@9700B570215F656CE30231EE174ED3C1> 自检"), "TOK")
        self.assertEqual(len(self.calls), 1)
        self.assertIn("出图模式", self.calls[0][2])

    def test_group_full_message_at_other_openid_still_silent(self):
        """自身 openid 已知时，@ 别的成员（无叹号占位符）依旧静默，不抢话。"""
        self.bot.bot_openid = "9700B570215F656CE30231EE174ED3C1"
        self.bot._on_event(None, self._pkt_group_full("<@7A3B9C1D> 自检"), "TOK")
        self.assertEqual(self.calls, [])

    def test_group_full_message_plain_text_at_bot(self):
        """有的客户端把「@机器人」发成明文「@昵称」（没有 <@!openid> 占位符）：
        自动取到昵称后要认出 at_me，免前缀指令不能静默。"""
        self.bot.bot_name = "自动化服务查询_D/XX/"
        for content in ("@自动化服务查询_D/XX/  自检", "@自动化服务查询_D/XX/自检"):
            self.calls = []
            self.bot._on_event(None, self._pkt_group_full(content), "TOK")
            self.assertEqual(len(self.calls), 1, content)
            self.assertIn("出图模式", self.calls[0][2])

    def test_group_full_message_plain_text_at_other_silent(self):
        """明文 @ 的是别人（昵称对不上）：依旧静默，不抢话。"""
        self.bot.bot_name = "自动化服务查询_D/XX/"
        self.bot._on_event(None, self._pkt_group_full("@小明 自检"), "TOK")
        self.assertEqual(self.calls, [])

    def test_group_full_message_at_bot_slash_no_trailing_slash(self):
        """线上故障根因回归：全量消息里 QQ 把 @机器人 写成 <@//openid>（缺结尾斜杠）。
        旧正则要求 '/>'，漏掉这种形态 → at_me 不亮，免前缀的 @指令静默（@ 了没反应）。"""
        self.bot.bot_openid = "9700B570215F656CE30231EE174ED3C1"
        self.bot._on_event(None, self._pkt_group_full(
            "<@//9700B570215F656CE30231EE174ED3C1> 监控"), "TOK")
        self.assertEqual(len(self.calls), 1)
        self.assertIn("监控", self.calls[0][2])

    def test_group_full_message_at_bot_slash_fallback_unknown_openid(self):
        """bot_openid 还没取到时，斜杠包裹的 @机器人 占位也要兜底认成 at_me。"""
        self.bot.bot_openid = ""
        self.bot._on_event(None, self._pkt_group_full(
            "<@//9700B570215F656CE30231EE174ED3C1> 监控"), "TOK")
        self.assertEqual(len(self.calls), 1)

    def test_is_at_bot_forms(self):
        """_is_at_bot 覆盖官方全部 @机器人 占位形态，且不误判 @普通成员。"""
        bid = "9700B570215F656CE30231EE174ED3C1"
        for raw in ("<@!%s> 监控" % bid,
                    "<@//%s/> 监控" % bid,
                    "<@//%s> 监控" % bid,
                    "<@%s> 监控" % bid):
            self.assertTrue(qq_official._is_at_bot(raw, bid, ""), raw)
        # 不同 id（@普通成员）不应误认（bot_openid 已知时）
        self.assertFalse(qq_official._is_at_bot("<@7A3B9C1D> 监控", bid, ""))
        # 明文 @昵称
        self.assertTrue(qq_official._is_at_bot(
            "@自动化服务查询_D/XX/ 监控", "", "自动化服务查询_D/XX/"))
        self.assertFalse(qq_official._is_at_bot(
            "@小明 监控", "", "自动化服务查询_D/XX/"))

    def test_is_at_bot_openid_with_hyphen(self):
        """openid 含连字符（\\w 匹配不到）时，正则也要认得出 @机器人 占位。"""
        bid = "ABC-123-XYZ"
        self.assertTrue(qq_official._is_at_bot("<@!%s> 监控" % bid, bid, ""))
        self.assertTrue(qq_official._is_at_bot("<@//%s/> 监控" % bid, bid, ""))

    def test_mention_hits_bot_by_name(self):
        """群 @机器人：正文是群作用域占位 openid（与全局 openid 不同），但 mentions
        字段里按展示名能认出机器人；不误认 @普通成员。"""
        mentions_bot = [{"type": "member", "id": "9700B570215F656CE30231EE174ED3C1",
                         "name": "自动化服务查询_D/XX/"}]
        mentions_member = [{"type": "member", "id": "7A3B9C1D", "name": "小明"}]
        # 全局 openid 与占位不同，单比仍 False；靠 mentions 名命中
        hit, oid = qq_official._mention_hits_bot(
            mentions_bot, "9481694390289337455", "自动化服务查询_D/XX/")
        self.assertTrue(hit)
        self.assertEqual(oid, "9700B570215F656CE30231EE174ED3C1")
        # @普通成员不应误认
        hit2, _ = qq_official._mention_hits_bot(
            mentions_member, "9481694390289337455", "自动化服务查询_D/XX/")
        self.assertFalse(hit2)

    def test_full_message_at_bot_literal_nickname_unknown_identity(self):
        """线上故障回归：全量模式里 @机器人 是明文「@昵称」，而 bot_openid / bot_name
        都没拿到（/_users/@me 失败 / 时机未到）——旧的昵称兜底直接失效，免前缀的监控
        指令被当闲聊静默（@ 了没反应）。监控类指令 + 含@ 的兜底要保证仍能触发。"""
        self.bot.bot_openid = ""
        self.bot.bot_name = ""
        for content in ("@自动化服务查询_D/XX/ 监控",
                        "@自动化服务查询_D/XX/ 监控全部",
                        "@自动化服务查询_D/XX/ 监控警报"):
            self.calls = []
            self.bot._on_event(None, self._pkt_group_full(content), "TOK")
            self.assertEqual(len(self.calls), 1, content)
            self.assertIn("监控", self.calls[0][2])

    def test_full_message_at_bot_env_nickname_fallback(self):
        """bot_name 没从 @me 拿到、但 WM_QQ_BOT_NAME 配了昵称：明文 @昵称 也要认出 at_me。"""
        self.bot.bot_openid = ""
        self.bot.bot_name = "自动化服务查询_D/XX/"

    def test_full_message_at_bot_plain_openid_unknown_fallback(self):
        """线上真实缺口回归：全量消息里 @机器人 写成纯 <@botid>（无 ! 无 //），
        且 bot_openid 还没取到（/_users/@me 失败 / 时机未到）。旧代码宽匹配只认
        <@!>/<@//>，这种形态漏掉 → at_me 不亮 → @机器人 监控 静默。监控类指令 +
        含 <@> 占位的兜底要保证仍能触发，并回「我的监控」卡片。"""
        self.bot.bot_openid = ""
        self.bot.bot_name = ""
        pkt = {"op": 0, "t": "GROUP_MESSAGE_CREATE",
               "d": {"group_openid": "G1", "id": "M1",
                     "content": "<@9700B570215F656CE30231EE174ED3C1> 监控",
                     "author": {"member_openid": "MO9", "user_openid": "",
                                "username": "阿明"}}}
        self.bot._on_event(None, pkt, "TOK")
        self.assertGreaterEqual(len(self.calls), 1, "纯<@botid>占位 + 监控指令 必须回卡片")
        # 应回「我的监控」卡片（没订阅时如实写「你还没有开启任何监控」）。
        # 出图时卡片会被拆成「图片 + 文字」两条，所以只要任一调用含该正文即可。
        joined = "\n".join(c[2] for c in self.calls)
        self.assertIn("你还没有开启任何监控", joined)

    def test_full_message_at_bot_env_nickname_fallback(self):
        """bot_name 没从 @me 拿到、但 WM_QQ_BOT_NAME 配了昵称：明文 @昵称 也要认出 at_me。"""
        self.bot.bot_openid = ""
        self.bot.bot_name = "自动化服务查询_D/XX/"
        self.bot._on_event(None, self._pkt_group_full(
            "@自动化服务查询_D/XX/ 监控"), "TOK")
        self.assertEqual(len(self.calls), 1)
        self.assertIn("监控", self.calls[0][2])

    def test_fetch_self_fills_bot_name(self):
        """GET /users/@me 的 username 就是群里显示的昵称；只试一次。"""
        orig = qq_official._api_get
        qq_official._api_get = lambda *a, **k: (True, {"id": "1", "username": "自动化服务查询_D/XX/"})
        try:
            self.bot._fetch_self("TOK")
            self.assertEqual(self.bot.bot_name, "自动化服务查询_D/XX/")
            qq_official._api_get = lambda *a, **k: (True, {"username": "改过的名字"})
            self.bot._fetch_self("TOK")
            self.assertEqual(self.bot.bot_name, "自动化服务查询_D/XX/", "只拉一次")
        finally:
            qq_official._api_get = orig

    def test_fetch_self_fills_bot_openid(self):
        """GET /users/@me 的 id 即机器人自身 openid，供 <@openid> 精确比对。"""
        orig = qq_official._api_get
        qq_official._api_get = lambda *a, **k: (
            True, {"id": "9700B570215F656CE30231EE174ED3C1",
                   "username": "自动化服务查询_D/XX/"})
        try:
            self.bot._fetch_self("TOK")
            self.assertEqual(self.bot.bot_openid,
                             "9700B570215F656CE30231EE174ED3C1")
        finally:
            qq_official._api_get = orig

    def test_ready_fills_bot_openid(self):
        """READY.user.id 是自身 openid 的兜底来源（/users/@me 没给 id 时）。"""
        class FakeConn:
            def __init__(self, frames):
                self.frames = list(frames)

            def recv_message(self):
                if self.frames:
                    return self.frames.pop(0)
                raise RuntimeError("no more frames")

        frame = ("text", json.dumps({
            "op": 0, "t": "READY", "s": 1,
            "d": {"user": {"id": "9700B570215F656CE30231EE174ED3C1"},
                  "session_id": "S1", "shard": [0, 1], "version": "1"},
        }).encode("utf-8"))
        with self.assertRaises(RuntimeError):
            self.bot._loop(FakeConn([frame]), "TOK")
        self.assertEqual(self.bot.bot_openid,
                         "9700B570215F656CE30231EE174ED3C1")

    def test_image_reply_sends_tail_in_same_message(self):
        """WM 回复：图片 + /w 字符串合成一条图文混排消息，且不带 (wf.m ...) 备注。"""
        calls = []
        reply = qq_common.ImageReply("【物品】Boltor Prime\n1. 🟢 InGame — 10 铂金",
                                     [b"\x89PNG"])
        reply.tail = ("英文：/w InGame Hi! I want to buy: Boltor Prime for 10 platinum.\n"
                      "中文：/w InGame 你好，我想购买 螺钉步枪Prime 10 铂金.")

        def fake_images(self, token, kind, target_id, pngs, msg_id, content=None):
            calls.append(("image", len(pngs), content))
            # 模拟真实发图结果：content 随图发出 → mixed=True
            return qq_official._ImageSendResult(True, mixed=bool(content))

        def fake_send(token, appid, api_base, kind, target_id, content, msg_id=None):
            calls.append(("text", content))
            return True, {"id": "ok"}

        self.bot.handler = lambda text, ctx: reply
        with patch.object(qq_official.OfficialBot, "_reply_images", fake_images), \
             patch.object(qq_official, "send_message", fake_send):
            self.bot._dispatch_reply("TOK", "group", "G1", "wm boltor", {}, "M1")
        self.assertEqual(len(calls), 1, "只发一条消息：图 + /w 文字，不再拆两条")
        self.assertEqual(calls[0][0], "image")
        tail = calls[0][2]
        self.assertIn("/w InGame", tail)
        self.assertNotIn("wf.m", tail)
        self.assertNotIn("RabbitBot", tail)

    def test_text_fallback_keeps_tail(self):
        """发图失败回退纯文本时，/w 指令必须并回去，不能丢。"""
        reply = qq_common.ImageReply("价格列表正文", [b"\x89PNG"])
        reply.tail = "英文：/w Seller Hi! I want to buy: X for 5 platinum."
        self.bot.handler = lambda text, ctx: reply
        with patch.object(qq_official.OfficialBot, "_reply_images",
                          lambda *a, **kw: False):
            self.bot._dispatch_reply("TOK", "group", "G1", "wm boltor", {}, "M1")
        self.assertEqual(len(self.calls), 1)
        content = self.calls[0][2]
        self.assertIn("价格列表正文", content)
        self.assertIn("/w Seller", content, "回退时 /w 指令不能丢")


class TestNotifySwitchAndActivePush(unittest.TestCase):
    """群资料页两个开关对应的事件 / 主动推送（依据官方 1<<25 事件文档）。"""

    def setUp(self):
        self.bot = qq_official.OfficialBot("app", "sec", lambda t, c: "x")
        self.bot.token_mgr.get_token = lambda *a, **k: "TOK"

    def _pkt(self, event, d, eid="EV1"):
        return {"op": 0, "t": event, "id": eid, "d": d}

    def test_group_msg_receive_uses_group_openid(self):
        # 事件体：timestamp / group_openid / op_member_openid
        pkt = self._pkt("GROUP_MSG_RECEIVE",
                        {"timestamp": 1784276800, "group_openid": "G1",
                         "op_member_openid": "OP1"})
        with patch("ws_monitor.notify_active_ready") as fake:
            self.bot._on_event(None, pkt, "TOK")
        fake.assert_called_once_with("group", "G1")

    def test_c2c_msg_receive_uses_openid(self):
        # 单聊事件体是 openid，不是 user_openid（取错就补推不到人）
        pkt = self._pkt("C2C_MSG_RECEIVE",
                        {"timestamp": 1784570617, "openid": "U1"})
        with patch("ws_monitor.notify_active_ready") as fake:
            self.bot._on_event(None, pkt, "TOK")
        fake.assert_called_once_with("private", "U1")

    def test_reject_event_does_not_trigger_push(self):
        with patch("ws_monitor.notify_active_ready") as fake:
            self.bot._on_event(None, self._pkt("GROUP_MSG_REJECT",
                                               {"group_openid": "G1"}), "TOK")
        fake.assert_not_called()

    def test_resumed_with_string_d_is_safe(self):
        # RESUMED 的 d 是空串，不能让 sorted(d.keys()) 把连接搞崩
        self.bot._on_event(None, {"op": 0, "t": "RESUMED", "d": ""}, "TOK")

    def test_send_active_prefers_single_markdown(self):
        # 默认走单条 Markdown：文字标签在上、卡片图在下，只占一条 msg_type=2 消息
        sent = {}

        def fake_md(tok, appid, api_base, kind, tid, md_obj, msg_id=None):
            sent["kind"] = kind
            sent["tid"] = tid
            sent["msg_id"] = msg_id
            sent["content"] = md_obj.get("content", "")
            sent["msg_type"] = 2
            return (True, {})

        import qq_markdown as qmd
        with patch("render_card.render", lambda *a, **k: [b"\x89PNG", b"\x89PNG"]), \
             patch.object(qmd, "enabled", lambda: True), \
             patch.object(qmd, "resolve_image_url",
                          lambda pngs, *a, **k: "https://x/card.png"), \
             patch.object(qmd, "image_markup_size",
                          lambda pngs: "#618px #900px"), \
             patch.object(qmd, "send", fake_md):
            ok = self.bot.send_active("group", "G1", "虚空裂隙\n中断事件")
        self.assertTrue(ok)
        # 一条 msg_type=2 Markdown 消息，且文字标签（字在上）排在图片标签之前
        self.assertEqual(sent.get("msg_type"), 2, "应走单条 Markdown")
        self.assertIsNone(sent.get("msg_id"), "主动消息不能带 msg_id")
        content = sent.get("content", "")
        self.assertIn("裂缝监控信息如下", content, "文字标签应在内容里")
        img_pos = content.find("![img")
        label_pos = content.find("裂缝监控信息如下")
        self.assertLess(label_pos, img_pos, "文字标签必须在图片之前（字在上）")
        self.assertEqual(content.count("![img"), 2, "两页卡片都应排在标签下方")

    def test_send_active_falls_back_to_two_messages(self):
        # Markdown 不可用（被拒/没图引用）时回退两条消息：文字在上、图在下
        seq = []   # 记录发送：文字标签(在上) 先于 图片(在下)

        def fake_text(*a, **k):
            seq.append(("text", a[5]))
            return (True, {})

        def fake_reply(self, tok, kind, tid, pngs, mid, content=None):
            seq.append(("image", len(pngs), mid))
            return qq_official._ImageSendResult(True, mixed=False)

        import qq_markdown as qmd
        # resolve_image_url 返回空串 → Markdown 拿不到图引用 → 走两条消息兜底
        with patch("render_card.render", lambda *a, **k: [b"\x89PNG"]), \
             patch.object(qmd, "enabled", lambda: True), \
             patch.object(qmd, "resolve_image_url", lambda pngs, *a, **k: ""), \
             patch.object(qmd, "send", lambda *a, **k: (False, "no image")), \
             patch.object(qq_official.OfficialBot, "_reply_images", fake_reply), \
             patch.object(qq_official, "send_message", fake_text):
            ok = self.bot.send_active("group", "G1", "警报\n任务A")
        self.assertTrue(ok)
        self.assertEqual(seq[0][0], "text", "回退时仍先发文字标签（字在上）")
        self.assertIn("监控信息如下", seq[0][1], "文字标签应为监控来源提示")
        self.assertEqual(seq[1][0], "image", "后发图片")
        self.assertEqual(seq[1][1:], (1, None),
                         "主动发图不能带 msg_id")

    def test_send_active_falls_back_to_text(self):
        calls = []
        with patch("render_card.render", lambda *a, **k: None), \
             patch.object(qq_official, "send_message",
                          lambda *a, **k: calls.append(k.get("msg_id")) or (True, {})):
            ok = self.bot.send_active("group", "G1", "监控内容")
        self.assertTrue(ok)

    def test_send_active_at_tag_in_markdown(self):
        """主动推送要 @ 发起监控的人：群聊 Markdown 最前面带 <qqbot-at-user>，
        多人订阅时逐个 @。线上故障：推送卡片不 @ 人（只有首条确认回复 @ 了）。"""
        sent = {}

        def fake_md(tok, appid, api_base, kind, tid, md_obj, msg_id=None):
            sent["content"] = md_obj.get("content", "")
            return (True, {})

        import qq_markdown as qmd
        with patch("render_card.render", lambda *a, **k: [b"\x89PNG"]), \
             patch.object(qmd, "enabled", lambda: True), \
             patch.object(qmd, "resolve_image_url",
                          lambda pngs, *a, **k: "https://x/card.png"), \
             patch.object(qmd, "image_markup_size", lambda pngs: "#600px #800px"), \
             patch.object(qmd, "send", fake_md):
            ok = self.bot.send_active("group", "G1", "警报\n任务A",
                                      at_user=["MO1", "MO2"])
        self.assertTrue(ok)
        content = sent.get("content", "")
        self.assertIn('<qqbot-at-user id="MO1" />', content)
        self.assertIn('<qqbot-at-user id="MO2" />', content)
        # @ 标签必须在最前面（在文字标签之前）
        self.assertTrue(content.startswith('<qqbot-at-user id="MO1" />'), content)
        img_pos = content.find("![img")
        self.assertLess(content.find("MO1"), img_pos, "@ 标签应在图片之前")

    def test_send_active_no_at_for_private(self):
        """私聊推送不加 @ 标签（私聊没有 @ 概念，加了会原文外露）。"""
        sent = {}

        def fake_md(tok, appid, api_base, kind, tid, md_obj, msg_id=None):
            sent["content"] = md_obj.get("content", "")
            return (True, {})

        import qq_markdown as qmd
        with patch("render_card.render", lambda *a, **k: [b"\x89PNG"]), \
             patch.object(qmd, "enabled", lambda: True), \
             patch.object(qmd, "resolve_image_url",
                          lambda pngs, *a, **k: "https://x/card.png"), \
             patch.object(qmd, "image_markup_size", lambda pngs: "#600px #800px"), \
             patch.object(qmd, "send", fake_md):
            ok = self.bot.send_active("user", "U1", "警报\n任务A",
                                      at_user=["MO1"])
        self.assertTrue(ok)
        self.assertNotIn("qqbot-at-user", sent.get("content", ""))

    def test_sender_lambda_takes_at(self):
        """注入的 sender 回调必须收 at_user 第四参，否则 _sender_takes_at 判 False，
        推送就不 @ 人（线上根因：set_sender 的 lambda 只写了 3 参）。"""
        import ws_monitor
        saved = (ws_monitor._sender, ws_monitor._sender_at[0])
        try:
            ws_monitor._sender = lambda kind, tid, text, at_user=None: True
            ws_monitor._sender_at[0] = None
            self.assertTrue(ws_monitor._sender_takes_at(), "带 at_user 的回调应判 True")
            ws_monitor._sender = lambda kind, tid, text: True
            ws_monitor._sender_at[0] = None
            self.assertFalse(ws_monitor._sender_takes_at(), "3 参旧回调应判 False")
        finally:
            ws_monitor._sender, ws_monitor._sender_at[0] = saved

    def test_passive_failure_retries_without_msg_id(self):
        """@ 消息被动回复若被拒，自动去掉 msg_id 走主动通道。"""
        calls = []

        def fake_send(token, appid, api_base, kind, target_id, content, msg_id=None):
            calls.append(msg_id)
            return (False, "被动窗口不可用") if msg_id else (True, {"id": "ok"})

        self.bot.handler = lambda t, c: "正文"
        with patch.object(qq_official.OfficialBot, "_reply_images",
                          lambda *a, **kw: False), \
             patch.object(qq_official, "send_message", fake_send):
            self.bot._dispatch_reply("TOK", "group", "G1", "wm x", {}, "M1")
        self.assertEqual(calls, ["M1", None])

    def test_full_message_sends_plain_group_message(self):
        """免 @ 全量消息：单纯发一条普通群消息，不 @ 人、不引用某条消息。"""
        calls = []

        def fake_send(token, appid, api_base, kind, target_id, content, msg_id=None):
            calls.append((msg_id, content))
            return True, {"id": "ok"}

        self.bot.handler = lambda t, c: "正文内容"
        ctx = {"channel": "group", "group_id": "G1", "full_message": True}
        with patch.object(qq_official.OfficialBot, "_reply_images",
                          lambda *a, **kw: False), \
             patch.object(qq_official, "send_message", fake_send):
            self.bot._dispatch_reply("TOK", "group", "G1", "wm boltor", ctx, "M1")
        self.assertEqual(len(calls), 1)
        self.assertIsNone(calls[0][0], "免 @ 消息不该带 msg_id（否则变成引用回复）")
        self.assertNotIn("<@", calls[0][1], "回复内容里不能 @ 任何人")

    def test_full_message_active_failure_falls_back_to_passive(self):
        calls = []

        def fake_send(token, appid, api_base, kind, target_id, content, msg_id=None):
            calls.append(msg_id)
            return (False, "40034105 无权限") if msg_id is None else (True, {"id": "ok"})

        self.bot.handler = lambda t, c: "正文"
        ctx = {"channel": "group", "group_id": "G1", "full_message": True}
        with patch.object(qq_official.OfficialBot, "_reply_images",
                          lambda *a, **kw: False), \
             patch.object(qq_official, "send_message", fake_send):
            self.bot._dispatch_reply("TOK", "group", "G1", "wm x", ctx, "M1")
        self.assertEqual(calls, [None, "M1"], "主动发不出去要回退到被动引用")

    def test_at_message_keeps_passive_msg_id(self):
        calls = []

        def fake_send(token, appid, api_base, kind, target_id, content, msg_id=None):
            calls.append(msg_id)
            return True, {"id": "ok"}

        self.bot.handler = lambda t, c: "正文"
        with patch.object(qq_official.OfficialBot, "_reply_images",
                          lambda *a, **kw: False), \
             patch.object(qq_official, "send_message", fake_send):
            self.bot._dispatch_reply("TOK", "group", "G1", "wm x", {}, "M1")
        self.assertEqual(calls, ["M1"], "@ 消息仍走被动窗口，不消耗主动配额")

    def test_fullmsg_active_switch_off(self):
        """WM_FULLMSG_ACTIVE=0 可切回「全量消息也走被动」。"""
        calls = []

        def fake_send(token, appid, api_base, kind, target_id, content, msg_id=None):
            calls.append(msg_id)
            return True, {"id": "ok"}

        self.bot.handler = lambda t, c: "正文"
        ctx = {"channel": "group", "group_id": "G1", "full_message": True}
        with patch.dict(os.environ, {"WM_FULLMSG_ACTIVE": "0"}, clear=False), \
             patch.object(qq_official.OfficialBot, "_reply_images",
                          lambda *a, **kw: False), \
             patch.object(qq_official, "send_message", fake_send):
            self.bot._dispatch_reply("TOK", "group", "G1", "wm x", ctx, "M1")
        self.assertEqual(calls, ["M1"])


class TestConnectIdentify(unittest.TestCase):
    """起本地 mock gateway，验证 OfficialBot 完成握手并发出 Identify。"""

    def test_handshake_and_identify(self):
        # 主线程先绑定「系统分配的空闲端口」并 listen，再交给子线程 accept。
        # 旧版写死 18700：端口被占用 / listen 竞态时客户端会空等 90s 读取超时（偶发 FAIL）。
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        srv.settimeout(5.0)
        port = srv.getsockname()[1]
        got = {}

        def gateway():
            conn = None
            try:
                conn, _ = srv.accept()
            except Exception as e:
                got["err"] = "accept: %s" % e
            try:
                if conn is not None:
                    onebot.server_handshake(conn)
                    ws = onebot.WSConn(conn, client_mask=False)   # 服务端发不掩码
                    ws.send_text(json.dumps({"op": 10, "d": {"heartbeat_interval": 45000}}))
                    typ, payload = ws.recv_message()
                    msg = json.loads(payload.decode("utf-8"))
                    got["op"] = msg.get("op")
                    got["token"] = msg.get("d", {}).get("token")
                    got["intents"] = msg.get("d", {}).get("intents")
                    ws.send_close()
            except Exception as e:
                got["err"] = str(e)
            finally:
                # accept 失败（超时）时也必须关掉监听：否则客户端后面连上来会
                # 被内核 backlog 接住、却没人 accept/回包，只能空等 90s 读超时。
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                try:
                    srv.close()
                except Exception:
                    pass

        th = threading.Thread(target=gateway, daemon=True)
        th.start()

        bot = qq_official.OfficialBot(
            "myapp", "mysecret",
            qq_common.make_handler(set(), allow_all=True),
            api_base="http://127.0.0.1:%d" % port,
        )
        bot.token_mgr.get_token = lambda *a, **k: "FAKETOKEN"
        bot._get_gateway = lambda token: "ws://127.0.0.1:%d" % port
        # 本用例只验证握手/Identify：跳过 /users/@me（否则会打到本地假网关）
        bot._self_tries = 3
        try:
            bot._connect_loop()
        except Exception as e:
            got.setdefault("err", str(e))

        self.assertEqual(got.get("op"), 2,
                         "应收到 Identify(op=2)：%s" % got.get("err", ""))
        self.assertTrue(str(got.get("token", "")).startswith("QQBot "),
                        "Identify token 格式应为 'QQBot <token>'")
        self.assertEqual(got.get("intents"), qq_official.DEFAULT_INTENTS)


class TestHeartbeatGuard(unittest.TestCase):
    """2026-11-10 手机冻结实测回归：Timer 心跳链静默断掉时由读循环兜底。"""

    @staticmethod
    def _bot():
        bot = qq_official.OfficialBot("appid", "secret", lambda *a, **k: None)
        bot._session_max = 0.0      # 关掉会话到期软重连，隔离本用例
        return bot

    def test_overdue_baseline_not_sent_yet(self):
        self.assertFalse(qq_official.heartbeat_overdue(0.0, 1000.0, 45.0))

    def test_overdue_within_grace(self):
        self.assertFalse(qq_official.heartbeat_overdue(1000.0, 1052.0, 45.0))

    def test_overdue_after_grace(self):
        self.assertTrue(qq_official.heartbeat_overdue(1000.0, 1060.0, 45.0))

    def test_read_loop_kicks_heartbeat_when_timer_dead(self):
        class FakeConn:
            def __init__(self):
                self.frames = [("text", b'{"op": 11}')]
                self.sent = []

            def recv_message(self):
                if not self.frames:
                    raise RuntimeError("end-of-frames")
                return self.frames.pop(0)

            def send_text(self, text):
                self.sent.append(json.loads(text))

            def send_close(self):
                pass

            def close(self):
                pass

        bot = self._bot()
        conn = FakeConn()
        bot._hb_interval = 45.0
        bot._last_hb_at = time.time() - 120.0   # Timer 链已死：两分钟没发过 op1
        with patch.object(qq_official, "trace_chain", return_value=False), \
             patch.object(qq_official, "flog"), \
             patch.object(bot, "_start_heartbeat") as restart:
            with self.assertRaises(RuntimeError):
                bot._loop(conn, "FAKETOKEN")
        self.assertTrue(any(p.get("op") == 1 for p in conn.sent),
                        "读循环必须自己补发一次 op1")
        self.assertTrue(restart.called, "补发后要重建心跳链")
        self.assertAlmostEqual(bot._last_hb_at, time.time(), delta=2.0)

    def test_heartbeat_chain_renews_after_exception(self):
        """hb() 里任何未捕获异常都不能让一次性 Timer 整条链断掉。"""
        bot = self._bot()
        funcs = []

        class FakeTimer:
            def __init__(self, interval, fn):
                self.fn = fn
                self.daemon = False

            def start(self):
                funcs.append(self.fn)

            def cancel(self):
                pass

        with patch.object(qq_official.threading, "Timer", FakeTimer), \
             patch.object(qq_official, "gateway_is_stale",
                          side_effect=ValueError("boom")), \
             patch.object(qq_official, "flog"), \
             patch.object(qq_official, "trace_chain", return_value=False):
            bot._start_heartbeat(object(), 45.0)
            self.assertEqual(len(funcs), 1)
            with self.assertRaises(ValueError):
                funcs[0]()
        self.assertEqual(len(funcs), 2, "hb 抛异常也必须排下一个 Timer")


class TestReplyLatencySeconds(unittest.TestCase):
    """响应时间统一用秒：用户端说明与服务端流程日志同单位，不带收到 / 回复时刻。"""

    def test_note_is_seconds_only(self):
        elapsed, note = qq_official.build_reply_latency(10.0, 13.5)
        self.assertAlmostEqual(elapsed, 3.5)
        self.assertEqual(note, "\n\n⏱ 响应时间 3.5 秒")
        self.assertNotIn("收到", note)
        self.assertNotIn(":", note)

    def test_clock_rollback_is_zero(self):
        elapsed, note = qq_official.build_reply_latency(20.0, 18.0)
        self.assertEqual(elapsed, 0.0)
        self.assertEqual(note, "\n\n⏱ 响应时间 0.0 秒")

    def test_server_log_uses_same_seconds_unit(self):
        with patch.object(qq_official, "flog") as fake_log:
            qq_official.log_reply_latency(10.0, "文本(msg_type=0)", 3.5)
        line = fake_log.call_args[0][0]
        self.assertIn(" 秒", line)
        self.assertIn("用户端显示 3.5 秒", line)
        self.assertIn("通道=文本(msg_type=0)", line)

    def test_at_command_reply_shows_seconds(self):
        """@ 指令走文本通道也要带秒数，不能只有普通指令带。"""
        bot = qq_official.OfficialBot("app", "sec", lambda t, c: "平原 3 条")
        sent = []

        def fake_send(token, appid, api_base, kind, target_id, content,
                      msg_id=None):
            sent.append(content)
            return True, {"id": "ok"}

        with patch.object(qq_official, "send_message", fake_send), \
             patch.object(qq_official, "trace_chain", return_value=False), \
             patch.object(qq_official, "flog"):
            bot._dispatch_reply("TOK", "group", "G1", "dxx平原",
                                {"at_me": True, "member_openid": "U1"}, "M1")
        self.assertEqual(len(sent), 1)
        self.assertRegex(sent[0], r"⏱ 响应时间 \d+\.\d 秒$")


    def test_idle_timeout_can_repair_dead_heartbeat_chain(self):
        """读超时必须晚于心跳最小间隔，否则 Timer 断链时空闲补发会被挡掉。"""
        self.assertGreater(qq_official.GATEWAY_IDLE_FACTOR,
                           qq_official.GATEWAY_HB_MIN_GAP,
                           "空闲超时小于最小间隔时，读循环永远补不出第一条心跳")

    def test_idle_heartbeat_fires_after_one_idle_timeout(self):
        """Timer 断链后，一次空闲读超时的间隔就足以补发 op1 心跳。"""
        bot = qq_official.OfficialBot("app", "sec", lambda t, c: None)
        bot._hb_interval = 41.25
        bot._last_hb_at = (time.time()
                           - 41.25 * qq_official.GATEWAY_IDLE_FACTOR)
        sent = []

        class FakeConn:
            def send_text(self, text):
                sent.append(text)

        with patch.object(qq_official, "flog"):
            fired = bot._idle_heartbeat(FakeConn())
        self.assertTrue(fired, "一次空闲超时就该补发心跳，不能等到第二轮")
        self.assertEqual(len(sent), 1)
        self.assertIn('"op": 1', sent[0])


class TestGatewayResume(unittest.TestCase):
    """断线补发：12 秒时效闸门、op6 Resume、超时旧消息不回。"""

    def _bot(self):
        return qq_official.OfficialBot("app", "sec", lambda t, c: None)

    def test_age_from_iso_timestamp(self):
        now = time.time()
        text = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now - 5))
        self.assertAlmostEqual(
            qq_official.event_age_seconds(text, now), 5.0, delta=1.5)

    def test_age_from_epoch_seconds_and_millis(self):
        self.assertAlmostEqual(qq_official.event_age_seconds(1000, 1005.0), 5.0)
        self.assertAlmostEqual(
            qq_official.event_age_seconds(1700000000000, 1700000005.0), 5.0)

    def test_age_unknown_returns_none(self):
        self.assertIsNone(qq_official.event_age_seconds("", 1000.0))
        self.assertIsNone(qq_official.event_age_seconds(None, 1000.0))
        self.assertIsNone(qq_official.event_age_seconds("不是时间", 1000.0))

    def test_stale_gate_is_12_seconds(self):
        self.assertFalse(qq_official.replay_is_stale(12.0))
        self.assertTrue(qq_official.replay_is_stale(12.1))
        self.assertFalse(qq_official.replay_is_stale(None), "时间未知不误杀")

    def test_can_resume_requires_full_session(self):
        self.assertFalse(qq_official.can_resume("", 7, 100.0, 105.0))
        self.assertFalse(qq_official.can_resume("SID", None, 100.0, 105.0))
        self.assertFalse(qq_official.can_resume("SID", 7, 0.0, 105.0))

    def test_can_resume_within_12s_window(self):
        self.assertTrue(qq_official.can_resume("SID", 7, 100.0, 111.9))
        self.assertFalse(qq_official.can_resume("SID", 7, 100.0, 112.1))
        self.assertFalse(qq_official.can_resume("SID", 7, 200.0, 105.0),
                         "时钟回拨不补发")

    def test_resume_payload_shape(self):
        p = qq_official.build_resume_payload("TOK", "SID", 7)
        self.assertEqual(p["op"], 6)
        self.assertEqual(p["d"]["token"], "QQBot TOK")
        self.assertEqual(p["d"]["session_id"], "SID")
        self.assertEqual(p["d"]["seq"], 7)

    def test_login_sends_resume_when_session_fresh(self):
        bot = self._bot()
        bot._session_id = "SID"
        bot._seq = 7
        bot._session_ended_at = time.time() - 3.0
        sent = []

        class FakeConn:
            def send_text(self, text):
                sent.append(json.loads(text))

        with patch.object(qq_official, "flog"), \
             patch.object(qq_official, "trace_chain", return_value=False):
            bot._login(FakeConn(), "TOK")
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["op"], 6)
        self.assertTrue(bot._resuming)

    def test_login_falls_back_to_identify_when_expired(self):
        bot = self._bot()
        bot._session_id = "SID"
        bot._seq = 7
        bot._session_ended_at = time.time() - 30.0
        sent = []

        class FakeConn:
            def send_text(self, text):
                sent.append(json.loads(text))

        with patch.object(qq_official, "flog"), \
             patch.object(qq_official, "trace_chain", return_value=False):
            bot._login(FakeConn(), "TOK")
        self.assertEqual(sent[0]["op"], 2)
        self.assertEqual(bot._session_id, "")
        self.assertIsNone(bot._seq)
        self.assertFalse(bot._resuming)

    def test_replay_expired_drops_old_event(self):
        bot = self._bot()
        now = time.time()
        old = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now - 20))
        fresh = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now - 3))
        with patch.object(qq_official, "flog"), \
             patch.object(qq_official, "trace_chain", return_value=False):
            self.assertTrue(bot._replay_expired(
                {"t": "GROUP_MESSAGE_CREATE", "d": {"timestamp": old}}))
            self.assertFalse(bot._replay_expired(
                {"t": "GROUP_MESSAGE_CREATE", "d": {"timestamp": fresh}}))
            self.assertFalse(bot._replay_expired(
                {"t": "GROUP_MESSAGE_CREATE", "d": {}}), "没时间戳不误杀")

    def test_ready_stores_session_id_and_resumed_ends_replay(self):
        bot = self._bot()
        frames = [
            ("text", json.dumps({"op": 0, "s": 1, "t": "READY",
                                 "d": {"session_id": "SID-1", "user": {}}}).encode()),
            ("text", json.dumps({"op": 0, "s": 2, "t": "RESUMED",
                                 "d": ""}).encode()),
        ]

        class FakeConn:
            def __init__(self):
                self.frames = list(frames)

            def recv_message(self):
                if not self.frames:
                    raise RuntimeError("end-of-frames")
                return self.frames.pop(0)

        bot._resuming = True
        with patch.object(qq_official, "flog"), \
             patch.object(qq_official, "trace_chain", return_value=False), \
             patch.object(bot, "_on_event"):
            with self.assertRaises(RuntimeError):
                bot._loop(FakeConn(), "TOK")
        self.assertEqual(bot._session_id, "SID-1")
        self.assertFalse(bot._resuming)

    def test_stale_replay_event_never_reaches_dispatch(self):
        bot = self._bot()
        old = time.strftime("%Y-%m-%dT%H:%M:%S",
                            time.localtime(time.time() - 30))
        pkt = {"op": 0, "s": 9, "t": "GROUP_MESSAGE_CREATE",
               "d": {"timestamp": old, "content": "wm boltor"}}

        class FakeConn:
            def __init__(self):
                self.frames = [("text", json.dumps(pkt).encode())]

            def recv_message(self):
                if not self.frames:
                    raise RuntimeError("end-of-frames")
                return self.frames.pop(0)

        bot._resuming = True
        with patch.object(qq_official, "flog"), \
             patch.object(qq_official, "trace_chain", return_value=False), \
             patch.object(bot, "_on_event") as dispatch:
            with self.assertRaises(RuntimeError):
                bot._loop(FakeConn(), "TOK")
        dispatch.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
