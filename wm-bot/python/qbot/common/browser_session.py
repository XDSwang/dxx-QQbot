"""有头浏览器会话（公共能力）：起 Xvfb + chromium 过 Cloudflare Turnstile，抓页面 HTML，抓完即清理。

这是一套「数据获取方式」：wiki.warframe.com 用 Turnstile，curl / 无头 / 移动 UA 一律 403，
只有带 GUI 特征的有头 Chromium 能过；手机 Termux 无 GUI，故用 Xvfb 提供虚拟显示。
任何每周任务需要抓这类强反爬页面，都可复用本模块，不必各写一套浏览器编排。

设计原则：会话即用即起、用完即清——不保留常驻 Xvfb / chromium 进程（省电、避免残留）。
"""
import json
import os
import subprocess
import tempfile
import time
from pathlib import Path

# 【设计依据，改前必读】chromium 的 profile 必须放 Termux 私有目录：
# sdcard 的 fuse 不支持文件锁（ SingletonLock 会报错导致浏览器起不来）。
PROFILE_DIR = Path.home() / ".rewards_chrome_profile"
DISPLAY = ":99"
CDP_PORT = 9333
UA = ("Mozilla/5.0 (Linux; Android 13; PEXM00 Build/TKQ1.220829.002) "
      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36")


def _xvfb_socket(display):
    """取 Xvfb 的 unix socket 路径（动作辅助：Termux 的 /tmp 只读，socket 在 $TMPDIR）。

    参数 display: 显示号，如 ':99'。
    返回: Path，socket 路径。
    副作用: 无（只读 tempfile 目录）。
    """
    return Path(tempfile.gettempdir()) / ".X11-unix" / ("X" + display.lstrip(":"))


def _xvfb_running(display):
    """确认 Xvfb 进程真的在跑（按 DISPLAY 号匹配进程，不只看 socket 文件）。

    参数 display: 显示号，如 ':99'。
    返回: True 表示该显示号的 Xvfb 进程活着；False 表示没跑。
    副作用: 无（只读进程表）。
    """
    try:
        out = subprocess.run(["ps", "-A", "-o", "args"],
                             capture_output=True, text=True, timeout=5).stdout or ""
    except Exception:
        return False
    for line in out.splitlines():
        parts = line.split()
        # 命中「/Xvfb :99 ...」且确实是 Xvfb 可执行（排除 grep 自身 / 本行）。
        if len(parts) >= 2 and parts[0].endswith("Xvfb") and parts[1] == display:
            return True
    return False


def start_xvfb(display=DISPLAY):
    """启动 Xvfb 虚拟显示（幂等：进程真在跑才复用，不只看残留 socket）。

    参数 display: 显示号，如 ':99'。
    返回: Popen 对象（本次新起）；已在跑返回 None。
    副作用: 后台起一个 Xvfb 进程；socket 文件由 Xvfb 自己创建。
    前置条件: 进程被强杀后 socket 文件会残留，必须按进程判定，不能只信 socket 存在。
    """
    if _xvfb_running(display):
        return None
    # 进程没跑但 socket 残留：Xvfb 启动时自己会清理同名 socket，这里不手动删（避免误删在用的）。
    return subprocess.Popen(
        ["Xvfb", display, "-screen", "0", "1280x1024x24", "-nolisten", "tcp"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def start_chromium(display=DISPLAY, port=CDP_PORT):
    """启动有头 Chromium（带反自动化检测参数）并开 CDP 调试端口。

    参数 display: Xvfb 显示号；port: CDP 调试端口。
    返回: Popen 对象。
    前置条件: display 对应的 Xvfb 已就绪（先调 start_xvfb）。
    副作用: 后台起一个 chromium 进程、占用 port 端口。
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
        "--disable-dev-shm-usage", "--disable-gpu",
        "--window-size=1280,1024", "about:blank",
    ]
    return subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)


def cdp_connect(port=CDP_PORT):
    """连到 Chromium 的 CDP WebSocket，返回 (sock, send 函数)。

    参数 port: CDP 端口。
    返回: (websocket, send(method, params)->dict)。
    前置条件: chromium 已起来且 CDP 端口可访问（内部最多等 15 秒）。
    副作用: 建立一个 WebSocket 连接，调用方负责 close。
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
        # 同步 recv 匹配 id，忽略 CDP 推来的无 id 事件消息（不走回调，避免回调与 recv 抢流）。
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


def fetch_html(url, port=CDP_PORT, timeout=60, min_rows=20):
    """导航到目标页并等 Turnstile 通过、表格渲染完整，返回页面 HTML。

    参数 url: 目标网址；port: CDP 端口；timeout: 最长等待秒数；
          min_rows: 判定表格渲染完整的行数下限（沉沦塔 21 关取 20）。
    返回: 通过验证后的页面 HTML 字符串。
    前置条件: chromium + CDP 已就绪（start_chromium / cdp_connect）。
    副作用: 控制 chromium 导航、等待；建立一个 WebSocket（用完即关）。
    """
    ws, send = cdp_connect(port)
    try:
        send("Page.enable")
        send("Page.navigate", {"url": url})
        ok_since = None
        for _ in range(timeout):
            time.sleep(1)
            r = send("Runtime.evaluate", {
                "expression": "document.documentElement.outerHTML",
                "returnByValue": True})
            val = ((r.get("result") or {}).get("result") or {}).get("value") or ""
            passed = ("Week Of" in val and "请稍候" not in val
                      and "Please wait" not in val)
            if not passed:
                continue
            # 表格流式渲染：过验证后再等行数齐全且稳定 3 秒，否则只抓到前几行。
            rows = val.count("<tr")
            if ok_since is None:
                ok_since = time.time()
            if rows >= min_rows and time.time() - ok_since >= 3:
                return val
        raise RuntimeError("等待 Turnstile / 表格完整 超时")
    finally:
        try:
            ws.close()
        except Exception:
            pass


def stop_processes(procs):
    """清理本次会话启动的浏览器进程（只清本次起的，不动复用的 Xvfb）。

    参数 procs: 进程对象列表（可为 None 元素）。
    返回: 无。
    副作用: 终止列表里的进程；不动调用方之外启动的进程。
    """
    for p in procs:
        if p:
            try:
                p.terminate()
            except Exception:
                pass
