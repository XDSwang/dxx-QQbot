#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""沉沦之地「当周奖励」抓取：有头 Chromium + Xvfb 过 Cloudflare Turnstile，
从 wiki.warframe.com/w/The_Descendia 的 This Week's Missions 表格解析当周奖励，
落盘 data/descents_rewards.json 供 weekly._fmt_descent 读取。

为什么需要浏览器：该站用 Cloudflare Turnstile，curl / 无头浏览器 / 移动 UA 一律 403，
只有带 GUI 特征的有头 Chromium 能过。手机 Termux 无 GUI，故用 Xvfb 提供虚拟显示。

运行前提（本机需装）：xorg-server-xvfb、chromium、pip 的 websocket-client。
用法：python descents_rewards_fetch.py [--out 路径] [--headless-test]
"""
import argparse
import html as html_mod
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_OUT = HERE / "data" / "descents_rewards.json"
WIKI_URL = "https://wiki.warframe.com/w/The_Descendia"
CDP_PORT = 9333
DISPLAY = ":99"
# chromium 的 profile 必须放 Termux 私有目录：sdcard 的 fuse 不支持文件锁
PROFILE_DIR = Path.home() / ".rewards_chrome_profile"

UA = ("Mozilla/5.0 (Linux; Android 13; PEXM00 Build/TKQ1.220829.002) "
      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36")


def start_xvfb(display):
    """启动 Xvfb 虚拟显示（幂等：已在跑则跳过）。

    参数 display: 显示号，如 ':99'。
    返回：Popen 对象或 None（已在跑）。
    副作用：后台常驻一个 Xvfb 进程。
    """
    # Termux 的 /tmp 只读，socket 在 $TMPDIR/.X11-unix，用 tempfile 取真实位置
    sock = Path(tempfile.gettempdir()) / ".X11-unix" / ("X" + display.lstrip(":"))
    if sock.exists():
        return None
    return subprocess.Popen(
        ["Xvfb", display, "-screen", "0", "1280x1024x24", "-nolisten", "tcp"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def start_chromium(display, port):
    """启动有头 Chromium（带反自动化检测参数）并开 CDP 端口。

    参数 display: Xvfb 显示号；port: CDP 调试端口。
    返回：Popen 对象。
    副作用：后台常驻一个 chromium 进程。
    """
    env = dict(os.environ)
    env["DISPLAY"] = display
    cmd = [
        # Termux 的 chromium 包可执行是 chromium-browser（包装脚本）
        "chromium-browser",
        "--remote-debugging-port=%d" % port,
        "--user-data-dir=%s" % PROFILE_DIR,
        "--no-first-run", "--no-default-browser-check",
        "--disable-blink-features=AutomationControlled",
        "--disable-dev-shm-usage",
        "--disable-gpu",
        "--window-size=1280,1024",
        "about:blank",
    ]
    return subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)


def cdp_connect(port):
    """连到 Chromium 的 CDP WebSocket，返回 (sock, send 函数)。

    参数 port: CDP 端口。
    返回：(websocket, send(method, params)->dict)。
    副作用：建立一个 WebSocket 连接。
    """
    import urllib.request
    import websocket
    tabs = None
    for _ in range(30):
        try:
            with urllib.request.urlopen(
                    "http://127.0.0.1:%d/json/list" % port, timeout=2) as r:
                tabs = json.load(r)
            break
        except Exception:
            time.sleep(0.5)
    if not tabs:
        raise RuntimeError("CDP 未就绪")
    page = next((t for t in tabs if t.get("type") == "page"), None)
    if not page:
        raise RuntimeError("CDP 无 page 标签")
    ws = websocket.create_connection(page["webSocketDebuggerUrl"], timeout=60)
    seq = [0]

    def send(method, params=None):
        # 同步模式：不用 on_message 回调，直接 recv 循环找匹配的 id，
        # CDP 推送的事件消息（无 id）忽略即可。
        seq[0] += 1
        myid = seq[0]
        ws.send(json.dumps({"id": myid, "method": method,
                            "params": params or {}}))
        for _ in range(200):
            raw = ws.recv()
            if not raw:
                continue
            msg = json.loads(raw)
            if msg.get("id") == myid:
                return msg
        raise TimeoutError("CDP 调用超时：%s" % method)

    return ws, send


def fetch_html(port, timeout=60):
    """导航到 wiki 并等待 Turnstile 通过，返回通过后的页面 HTML。

    参数 port: CDP 端口；timeout: 最长等待秒数。
    返回：页面 HTML 字符串。
    副作用：控制 chromium 导航与等待。
    """
    ws, send = cdp_connect(port)
    try:
        send("Page.enable")
        send("Page.navigate", {"url": WIKI_URL})
        ok_since = None
        for i in range(timeout):
            time.sleep(1)
            r = send("Runtime.evaluate", {
                "expression": "document.documentElement.outerHTML",
                "returnByValue": True})
            val = ((r.get("result") or {}).get("result") or {}).get("value") or ""
            passed = ("Week Of" in val and "请稍候" not in val
                      and "Please wait" not in val)
            if not passed:
                continue
            # 表格是流式渲染的：过了验证后再等表格行数足够（21 关）才返回，
            # 否则可能只抓到前几行。连续 3 秒行数稳定在 >=20 才算完整。
            rows = val.count("<tr")
            if ok_since is None:
                ok_since = time.time()
            if rows >= 20 and time.time() - ok_since >= 3:
                return val
        raise RuntimeError("等待 Turnstile / 表格完整 超时")
    finally:
        try:
            ws.close()
        except Exception:
            pass


def _cell_text(td):
    """把一个表格单元格的 HTML 转成纯文本。

    参数 td: <td>/<th> 的 HTML 片段。
    返回：去标签、去实体、压缩空白后的文本。
    副作用：无。
    """
    t = re.sub(r"<[^>]+>", " ", td)
    t = html_mod.unescape(t).replace("\xa0", " ")
    return re.sub(r"\s+", " ", t).strip()


def parse_rewards(page_html):
    """从页面解析当周奖励表，返回 {week_of, rewards}。

    参数 page_html: wiki 页面 HTML。
    返回：dict，week_of 为日期串，rewards 为 {层号: {normal, steel}}。
    副作用：无。
    """
    i = page_html.find("Week Of")
    if i < 0:
        raise RuntimeError("页面无 Week Of 表格（可能未过验证或改版）")
    ts = page_html.rfind("<table", 0, i)
    te = page_html.find("</table>", i)
    if ts < 0 or te < 0:
        raise RuntimeError("Week Of 表格结构异常")
    tbl = page_html[ts:te + 8]
    m = re.search(r"Week Of:\s*([\d/]+)", _cell_text(tbl))
    week_of = m.group(1) if m else ""
    rewards = {}
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", tbl, re.S):
        tds = re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.S)
        if len(tds) < 6:
            continue
        idx = _cell_text(tds[0])
        if not idx.isdigit():
            continue
        normal = _cell_text(tds[4])
        steel = _cell_text(tds[5])
        if normal or steel:
            rewards[int(idx)] = {"normal": normal, "steel": steel}
    if not rewards:
        raise RuntimeError("表格里没解析到奖励")
    return {"week_of": week_of, "fetched_at": int(time.time()),
            "rewards": rewards}


def write_json(data, out):
    """把奖励数据原子写入 JSON 文件。

    参数 data: 待写 dict；out: 目标路径。
    返回：无。
    副作用：创建/覆盖目标文件（先写 .tmp 再 replace）。
    """
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")),
                   encoding="utf-8")
    tmp.replace(out)


def main():
    """装配并运行：起 Xvfb/chromium → 抓页面 → 解析 → 落盘 → 清理进程。"""
    ap = argparse.ArgumentParser(description="抓沉沦之地当周奖励")
    ap.add_argument("--out", default=str(DEFAULT_OUT), help="输出 JSON 路径")
    ap.add_argument("--keep-browser", action="store_true", help="调试时保留浏览器")
    args = ap.parse_args()

    xvfb = start_xvfb(DISPLAY)
    chrome = start_chromium(DISPLAY, CDP_PORT)
    try:
        page = fetch_html(CDP_PORT)
        data = parse_rewards(page)
        write_json(data, args.out)
        print("OK week_of=%s 奖励层=%s -> %s"
              % (data["week_of"], sorted(data["rewards"]), args.out))
    finally:
        if not args.keep_browser:
            for p in (chrome, xvfb):
                if p:
                    try:
                        p.terminate()
                    except Exception:
                        pass


if __name__ == "__main__":
    main()
