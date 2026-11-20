#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
qq_official.py — 把 WM 查询接入【官方 QQ 机器人】（q.qq.com，无封号风险）

与 OneBot（社区逆向方案）不同，官方机器人走腾讯正规开放平台：
  - 鉴权：POST https://bots.qq.com/app/getAppAccessToken → access_token（7200s，需自刷）
  - 网关：GET https://api.bot.qq.com/gateway → wss://api.bot.qq.com/websocket/
  - 事件（WebSocket，应用层 JSON 帧，全部属于 GROUP_AND_C2C_EVENT = 1<<25）：
      GROUP_AT_MESSAGE_CREATE  群 @机器人 消息
      GROUP_MESSAGE_CREATE     群消息全量模式（免 @，需在群资料页把
                               「机器人可获取的群聊消息范围」设为「获取群内全部消息」）
      C2C_MESSAGE_CREATE       单聊消息
      GROUP_MSG_RECEIVE / C2C_MSG_RECEIVE   群管理员 / 用户开启「主动发言」通知
      GROUP_MSG_REJECT / C2C_MSG_REJECT     关闭该通知
      GROUP_ADD_ROBOT / GROUP_DEL_ROBOT / FRIEND_ADD / FRIEND_DEL   关系变更
  - 发消息（REST）：
      POST /v2/groups/{group_openid}/messages   （群）
      POST /v2/users/{openid}/messages          （单聊）
    头：Authorization: QQBot {token}  +  X-Union-Appid: {appid}

要点：
  - group_openid 就是【普通 QQ 群】的标识（字符串形式，不是数字群号）；
    2026 年腾讯官方机器人已支持直接进普通群（群主把机器人拉进群即可，对应 GROUP_ADD_ROBOT 事件），并非只能用频道；
  - 群资料页的两个开关决定能力，且都【按群 / 按人】单独设置：
      ①「获取群内全部消息」→ 推 GROUP_MESSAGE_CREATE，群友直接发 "wm boltor" 即可，不用 @；
      ②「机器人主动在群聊内发言」→ 开启后 send_active 才能成功（否则 40034105）。
    未开 ① 时只收 @消息（GROUP_AT_MESSAGE_CREATE，content 带 "<@!bot_userid>" 前缀）；
    两种事件都走同一套 handler，strip_mention 统一剥 @占位符。
  - 发消息：@ 消息走被动回复（带 msg_id = 事件 d.id，5 分钟内有效、不占主动配额）；
    全量群消息（免 @）默认【不带 msg_id】单纯发一条普通群消息，不 @ 任何人、不显示引用
    （WM_FULLMSG_ACTIVE=0 可切回被动），这就是「wm 物品名 不用 @ 就回」的效果；
    两条通道失败互相回退，且因为每条群消息都能回，暂存监控可借任意聊天消息带出；
    event_id 仅支持 INTERACTION_CREATE / GROUP_ADD_ROBOT / GROUP_MSG_RECEIVE 等事件，
    普通群@/单聊消息误用会报 40034027「请求参数event_id对应事件不能回复消息」；
  - 主动消息频控：单关系 20 qpm、每群每天 1000 条，因此监控推送做了
    「内容不变不重发 + WS_ACTIVE_MIN_GAP 最小间隔」两道闸，别把 10 秒当发送周期；
  - 交易回复只发【一条消息】。默认走 Markdown（msg_type=2）：一张完整卡片图
    （图里已有标题 / 行情 / 排序 / 订单 / 来源）+ 图片下方英中两条可复制 /w 字符串。
    ★ 文字区绝不重复正文：markdown.content 只有图片标签 + 两行 /w；
    只有「文字 xxx」纯文字回退才输出完整正文 + /w + 来源链接。
    图片【首选】固定公网 URL + 覆盖式上传：网盘 WebDAV / R2 / GitHub / Gitee 里
    永远只有一张 card.png，每次覆盖写，URL 不变、不占免费额度、不攒过期素材，
    客户端按图片标签自动解析；没配置才退回官方【素材管理】换 qqbot-media://。
    不需要模板审核（2026/04/23 起自定义 Markdown 全量开放）。
    WM_QQ_MARKDOWN=0 时改走富媒体 msg_type=7 + content 图文混排：把 /w 指令并进
    最后一张图片消息，图上列表 + 图下可复制文字同属一条；服务端不支持混排
    （如 22006）时自动改发纯图并单独补一条文本，/w 指令绝不丢；
    WM_QQ_MIX_MESSAGE=0 可强制用两条；
  - Markdown 通道（默认开，native）：template 模式用 custom_template_id + params
    八键（后台审核过的模板才需要 ID）；Markdown 文字本身【没有颜色语法】，
    「游戏中红 / 在线蓝 / 离线灰」是卡片图里画出来的，图不出来颜色就没了。
    **图片引用拿不到就回退富媒体发图，绝不发无图纯文字**；发送失败同样回退。
    真机自检：python md_probe.py（dry-run）/ --send --group <openid> --image overwrite。
    详见 qq_markdown.py。
  - 全部纯标准库（urllib/ssl/socket/threading），桌面 / Termux / QPython 通用。

配置（统一写在同目录 data/config.txt，每行「名称 = 值」，文件内有中文注释）：
  WM_QQ_APPID            在 q.qq.com 管理端获得的 appid（必填）
  WM_QQ_SECRET           clientSecret（必填，等同账号凭证，勿外泄 / 勿提交）
  WM_QQ_API_BASE         OpenAPI 根地址（默认 https://api.bot.qq.com）
  WM_QQ_GROUPS_FILE      群白名单文件（默认：脚本同目录 data/groups.txt；相对路径也按同目录解析）
  WM_QQ_CREDIT_FILE      群胡萝卜余额文件（默认 data/group_credit.json；>0 服务开启、0 关闭、-1 不限）
  WM_QQ_ALLOW_ALL_GROUPS 0 = 只监控白名单群（正式）；1 = 临时监控所有群（仅调试，绕过余额）
  WM_QQ_INTENTS          事件订阅位掩码（默认 33554432 = 1<<25，已含上面全部事件，
                         免 @ / 主动发言是群资料页开关，不需要改这里）
  WM_FLOW_LOG_DAYS       流程日志保留天数（单位天，默认 7；可填 3 / 1，0 = 不清理）

群白名单：
  - 默认不监控任何群；只有 data/groups.txt 里写进的 group_openid 才回复；
  - 白名单群内，仅命中 WM / ZK / 世界状态 / 帮助 等指令才回复，闲聊静默不刷屏；
  - 单聊不受白名单限制。

群胡萝卜余额（data/group_credit.json，按群开关服务）：
  - {"群标识": {"carrots": 5, "note": "备注"}}；群不在文件里 = 不受限（老群行为不变）；
  - 余额 >0 或 -1 才服务；0 = 关闭，回一句「余额不足」提示（同群 10 分钟最多一次）；
  - 改完即时生效（热加载），充值不必重启；「先拉群、充值后再开」就靠它。

运行（整个文件夹拷到任意目录，配置写进 data/config.txt 后）：
  python qq_bot.py          （Windows / 手机 Termux / QPython 都一样）

凭证安全：appid/secret 从 data/config.txt 读取；本脚本不写日志落盘、不打印 secret。
"""
import os
import re
import sys
import json
import time
import ssl
import socket
import base64
import queue
import threading
import urllib.parse
import urllib.request
import urllib.error

import config as bot_config

# 复用 onebot 的 WebSocket 帧编解码 / 客户端握手（纯标准库）
from onebot import WSConn, client_handshake

import qq_common
try:                       # 可选通道：手机漏拷这个文件也不能让整个机器人起不来
    import qq_markdown
except ImportError:        # pragma: no cover - 取决于部署文件是否齐全
    qq_markdown = None
import drops
import wm

# ---------------- 按天保留的运行流程日志 ----------------
# 当天仍写固定 bot_flow.log，但改成追加（重启不再清空，下午的证据不丢）；
# 跨天把旧文件归档成 bot_flow-YYYY-MM-DD.log，超出保留天数的归档自动清理。
# 目录在【项目外层】logs/<项目名>/（见 project_log_dir），不写进项目仓库。
# 参数 WM_FLOW_LOG_DAYS：单位「天」，可填 7 / 3 / 1；0 = 永不清理；缺省 7。
# ⭐异常规范代码 | 用户：dxx | 日期：2026-11-09 | 违反：通用规范 1.3（流程日志按日期滚动生成多份） |
# 原因：用户明确要求按天保留、可设保留天数；非临时实现，同按 1.4 锁进本组函数 |
# 隔离：仅本组函数内，归档命名 / 日期判定 / 清理都由统一入口提供，不扩散到业务代码。
import datetime


def project_log_dir():
    """日志目录：项目目录的上一层 / logs / 项目名（手机 /sdcard/Download/logs/<项目>）。

    日志一律不写进项目内：项目本身是 git 仓库，日志进去会被跟踪 / 提交 / 推来推去；
    运行数据仍走各自 data/（已在 .gitignore 中排除，按私有库对账）。
    参数：无；返回日志目录绝对路径（不保证已存在，调用方 makedirs）。
    """
    here = os.path.dirname(os.path.abspath(__file__))        # <项目>/wm-bot/python
    project = os.path.dirname(os.path.dirname(here))          # <项目>
    return os.path.join(os.path.dirname(project), "logs", os.path.basename(project))


LOG_DIR = project_log_dir()
_LOG_PATH = os.path.join(LOG_DIR, "bot_flow.log")
os.makedirs(LOG_DIR, exist_ok=True)   # 外层 logs/ 可能还没建
FLOW_LOG_PREFIX = "bot_flow-"
FLOW_LOG_SUFFIX = ".log"
FLOW_LOG_KEEP_DAYS = 7
FLOW_LOG_KEEP_KEY = "WM_FLOW_LOG_DAYS"
_flow_log_lock = threading.Lock()
_flow_log_day = None


def flow_log_day(timestamp):
    """时间戳归属的本地日期串 YYYY-MM-DD。"""
    return time.strftime("%Y-%m-%d", time.localtime(timestamp))


def flow_log_archive_name(day, prefix=FLOW_LOG_PREFIX):
    """某天的归档文件名：统一入口，别处不许自己拼；prefix 区分不同日志。"""
    return "%s%s%s" % (prefix, day, FLOW_LOG_SUFFIX)


def flow_log_archived_day(name, prefix=FLOW_LOG_PREFIX):
    """从归档名取日期串；不是本程序生成的归档返回空串，避免误删别的文件。"""
    if not (name.startswith(prefix) and name.endswith(FLOW_LOG_SUFFIX)):
        return ""
    day = name[len(prefix):-len(FLOW_LOG_SUFFIX)]
    if len(day) != 10:
        return ""
    try:
        datetime.date(int(day[0:4]), int(day[5:7]), int(day[8:10]))
    except ValueError:
        return ""
    return day


def flow_log_keep_days():
    """保留天数（单位天）：非法值 / 负数回退缺省 7，0 = 不清理。"""
    try:
        days = int(str(bot_config.get(FLOW_LOG_KEEP_KEY, FLOW_LOG_KEEP_DAYS)).strip())
    except (TypeError, ValueError):
        return FLOW_LOG_KEEP_DAYS
    return days if days >= 0 else FLOW_LOG_KEEP_DAYS


def flow_log_cutoff(today, keep_days):
    """保留窗口的起始日期串（含当天），早于它的归档算超期。"""
    d = datetime.date(int(today[0:4]), int(today[5:7]), int(today[8:10]))
    return (d - datetime.timedelta(days=int(keep_days) - 1)).isoformat()


def flow_log_prune(directory, today, keep_days, prefix=FLOW_LOG_PREFIX):
    """删除超期归档，返回删掉的文件名列表；只认本组生成的对应前缀归档名。"""
    if int(keep_days) <= 0 or not os.path.isdir(directory):
        return []
    cutoff = flow_log_cutoff(today, keep_days)
    removed = []
    for name in sorted(os.listdir(directory)):
        day = flow_log_archived_day(name, prefix)
        if day and day < cutoff:
            try:
                os.remove(os.path.join(directory, name))
                removed.append(name)
            except OSError:
                pass
    return removed


def _flow_log_archive(path, archive):
    """把未归档日志并入归档文件；同名归档已存在时追加而不覆盖。"""
    try:
        if os.path.exists(archive):
            with open(path, "rb") as src, open(archive, "ab") as dst:
                dst.write(b"\n")
                dst.write(src.read())
            os.remove(path)
        else:
            os.replace(path, archive)
    except OSError:
        pass


def _flow_log_rotate(now):
    """跨天归档 + 超期清理；每次 flog 调用，同一天只做一次目录扫描。"""
    global _flow_log_day
    today = flow_log_day(now)
    with _flow_log_lock:
        if _flow_log_day == today:
            return today
        os.makedirs(LOG_DIR, exist_ok=True)
        if os.path.isfile(_LOG_PATH):
            old_day = flow_log_day(os.path.getmtime(_LOG_PATH))
            if old_day != today:
                _flow_log_archive(
                    _LOG_PATH, os.path.join(LOG_DIR, flow_log_archive_name(old_day)))
        flow_log_prune(LOG_DIR, today, flow_log_keep_days())
        _flow_log_day = today
    return today


def flog(msg, now=None):
    """写流程日志：当天追加、跨天归档；每条写完立即 flush，程序被冻结也不丢。"""
    try:
        now = time.time() if now is None else now
        _flow_log_rotate(now)
        with open(_LOG_PATH, "a", encoding="utf-8") as f:
            f.write("%s %s\n" % (time.strftime("%H:%M:%S", time.localtime(now)), msg))
            f.flush()
    except Exception:
        pass


def life(thread, event, **kv):
    """动作：写一条【线程生命周期】日志，固定「线程= / 事件=」+ key=value。

    用途：手机断电/Doze 冻结时，事后看 bot_flow.log 就能一眼分清是
      「网关接收线程断了（连事件都没收到）」还是「回复线程卡住/没发出」，
      以及「断线空窗有多久」——不用再靠猜。
    参数：thread 线程名（网关接收 / 回复 / 推送）；event 事件名（启动/会话建立/
      会话结束/重连等待/收到事件/入队/开始处理/已发送/静默/退出/异常）；
      kv 该事件的证据字段。返回：无。副作用：追加一行流程日志。
    """
    parts = " ".join("%s=%s" % (k, v) for k, v in sorted(kv.items()))
    flog("[LIFE] 线程=%s 事件=%s%s" % (thread, event,
                                     (" | " + parts) if parts else ""))


# ---------------- 存活存证（供 APP 巡查，判断 bot 有没有被系统冻住） ----------------
# 手机深度休眠会把 Termux 与 APP 一起冻住，bot 自己既发不出救援、也跑不动定时逻辑；
# 反过来让运行在另一进程的 APP 来判：bot 每 ALIVE_HEARTBEAT_SECONDS 秒覆盖写一行，
# APP 只看文件 mtime —— 超时没更新就是「bot 没被调度」，由 APP 亮屏/拉起 Termux。
# 覆盖写而非追加：文件恒定几十字节，天然不用滚动清理，也不会把 /sdcard 写爆。
ALIVE_HEARTBEAT_SECONDS = 10
ALIVE_FILE_KEY = "WM_QQ_ALIVE_FILE"
ALIVE_FILE_NAME = "bot_alive.txt"
ALIVE_COMMAND = "ALIVE"


def alive_file_path():
    """存活存证文件路径：缺省放日志目录（与 bot_flow.log 同级，APP 读同一路径）。

    参数：无。返回：绝对路径。
    副作用：无。环境变量 WM_QQ_ALIVE_FILE 可覆盖（换设备/换目录时不用改代码）；
    覆盖值为空串时按缺省处理，避免启动脚本写了空变量导致写到当前目录。
    """
    override = os.environ.get(ALIVE_FILE_KEY, "").strip()
    if override:
        return override
    return os.path.join(LOG_DIR, ALIVE_FILE_NAME)


def write_alive_heartbeat(now=None):
    """动作：覆盖写一行存活存证（毫秒时间戳 + pid），供 APP 按 mtime 判活。

    参数：now —— 墙钟秒，缺省取当前时刻。
    返回：写入的文件路径；写失败返回空串（调用方不需要处理失败）。
    副作用：truncate 后写一行并 flush，文件恒定几十字节，不需要滚动清理；
            任何异常都吞掉——心跳失败绝不能影响消息主链路。
    前置条件：任意线程可调用；本函数自己建目录，不依赖启动顺序。
    """
    path = alive_file_path()
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        stamp = int((time.time() if now is None else now) * 1000)
        with open(path, "w", encoding="utf-8") as f:
            f.write("%d pid=%d\n" % (stamp, os.getpid()))
            f.flush()
        return path
    except Exception:
        return ""


def notify_app_alive():
    """动作：向本机 APP 的指令端口发一条 ALIVE，告诉它「bot 还在被调度」。

    参数：无。
    返回：True 表示 APP 回了回执；False 表示连不上（APP 没起 / 9877 未监听）。
    副作用：一次本机回环连接（127.0.0.1，不受同域名节流限制），读一次回执即断开。
    前置条件：APP 的 9877 只在无障碍服务连上后才监听；连不上属于正常情况，
              所以本函数不写日志——否则 APP 一没起，10 秒一条会把 bot_flow.log 刷爆。
    """
    try:
        with socket.create_connection((RESCUE_HOST, RESCUE_PORT),
                                      timeout=RESCUE_TIMEOUT_SECONDS) as sock:
            seq = int(time.time() * 1000)
            sock.sendall(("%d %s\n" % (seq, ALIVE_COMMAND)).encode())
            sock.recv(128)
        return True
    except Exception:
        return False


def start_alive_heartbeat(interval_seconds=ALIVE_HEARTBEAT_SECONDS):
    """动作：起一条 daemon 线程，按间隔反复写存活存证并给 APP 报平安。

    参数：interval_seconds —— 间隔秒，缺省 ALIVE_HEARTBEAT_SECONDS（10 秒）。
    返回：已启动的线程对象。
    副作用：常驻线程，随进程退出；写盘与通知失败都只吞异常，不写日志、不影响消息主链路。
    前置条件：进程启动时调用一次即可——重复调用会起多条线程同时写同一文件。
    """
    def _loop():
        while True:
            write_alive_heartbeat()
            notify_app_alive()
            time.sleep(interval_seconds)

    thread = threading.Thread(target=_loop, name="alive-heartbeat", daemon=True)
    thread.start()
    return thread


def format_latency_seconds(elapsed):
    """动作：把耗时数值格式化成「X.X 秒」这一统一单位文本。

    参数：
      elapsed：耗时秒数；负数按 0 处理
    返回：带「秒」单位的字符串，用户端消息与服务端流程日志共用同一格式。
    副作用：无，纯计算，便于测试。
    """
    return "%.1f 秒" % max(0.0, float(elapsed))


def format_wall_clock(epoch_seconds=None):
    """动作：把墙钟秒格式化成完整日期时刻（毫秒），供流程日志写真实开始时间。

    参数：
      epoch_seconds：time.time() 秒数；None 表示取当前时刻。
    返回：本地时区的「YYYY-MM-DD HH:MM:SS.mmm」文本。
    副作用：无，纯格式化，便于测试。
    """
    now = time.time() if epoch_seconds is None else float(epoch_seconds)
    return "%s.%03d" % (
        time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
        int((now % 1.0) * 1000))


def build_reply_latency(recv_monotonic, now_monotonic):
    """动作：算本次回复已耗时，并生成随回复一起发出的秒数说明。

    参数：
      recv_monotonic：收到消息时的 time.monotonic()
      now_monotonic：调用时刻的 time.monotonic()
    返回：(已耗时秒, 说明文本)。说明只给秒数、不给收到 / 回复时刻：手机与
    服务端时钟可能不一致，统一成秒才能两边对照；时钟回拨时耗时按 0 处理。
    副作用：无，纯计算，便于测试。
    """
    elapsed = max(0.0, float(now_monotonic) - float(recv_monotonic))
    note = "\n\n⏱ 响应时间 " + format_latency_seconds(elapsed)
    return elapsed, note


def _parse_event_epoch(ts):
    """动作：把事件时间戳解析成 epoch 秒（float），解析失败返回 None。

    支持秒 / 毫秒 epoch 数字与 ISO8601 字符串；不做负数 clamp，负值原样返回，
    交给调用方判断（时钟偏移时可能是负数，不能当成 0）。
    """
    if ts is None or str(ts).strip() == "":
        return None
    try:
        text = str(ts).strip()
        if text.replace(".", "", 1).isdigit():
            value = float(text)
            if value > 1e11:          # 毫秒级 epoch
                value /= 1000.0
            return value
        parsed = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
        return parsed.timestamp()
    except (ValueError, TypeError, OverflowError):
        return None


def compute_reply_latency(ctx, now_monotonic=None, now_wall=None):
    """动作：算本次回复的真实耗时，并生成随回复发出的秒数说明。

    基准优先用服务端事件时间戳(d.timestamp)：它代表「消息被服务端接收到」的
    第一时刻，断线补发(RESUME)回来的旧事件也带原始时间戳，这样响应时间才是
    用户真正等待的时长（服务端收到 → 我们发出），而不是「补发时刻 → 发出」的
    假短值。

    冻结/挂起的容错（2026-11-13 实测修正）：手机熄屏被 Doze 冻结后，进程可能
    几分钟不被调度，恢复后才把回复发出。这段时间【是真实等待】，必须算进去。
    旧逻辑用「12 秒补发窗口 ×5 = 60 秒」当上限，把 76/107 秒当脏数据丢掉，
    再回落到 CLOCK_MONOTONIC —— 而 Android 深睡期间 monotonic 不推进，挂起
    时间被整段抹掉，于是显示 0.0 / 5.9 秒的假短值。现改为：
      ① 服务端时间戳：只要 age 在 [0, REPLY_LATENCY_MAX_SECONDS] 就采信；
      ② 本地墙钟收到时刻 recv_wall：time.time() 随真实时间推进，冻结也照走；
      ③ 本地 monotonic：仅测试 / 老路径没有上面两个基准时的最后兜底。
    """
    c = ctx or {}
    now_mono = time.monotonic() if now_monotonic is None else float(now_monotonic)
    now_w = time.time() if now_wall is None else float(now_wall)
    note_of = lambda v: "\n\n⏱ 响应时间 " + format_latency_seconds(v)
    # ① 服务端事件时间戳优先：断线补发的旧事件也带原始时间戳，按它算才不会
    #    把「重连后才分发」误当成刚收到。
    ts = c.get("event_ts")
    epoch = _parse_event_epoch(ts)
    if epoch is not None:
        age = now_w - epoch
        # 冻结几分钟是合法的长等待；只有时间戳落在未来（时钟偏移）或离谱地旧
        # 才不可信。别再用补发窗口当响应时间上限。
        if 0.0 <= age <= REPLY_LATENCY_MAX_SECONDS:
            elapsed = max(0.0, age)
            return (elapsed, note_of(elapsed), "server-ts")
    # ② 本地墙钟收到时刻：服务端时间戳缺失/解析失败/时钟偏移时用它。墙钟
    #    在深睡期间照样推进，不会把挂起时间抹成 0。
    recv_wall = c.get("recv_wall")
    if recv_wall is not None:
        elapsed = max(0.0, now_w - float(recv_wall))
        return (elapsed, note_of(elapsed), "local-wall")
    # ③ 最后兜底（不含挂起时间的时钟，仅测试 / 老路径）。
    recv = float(c.get("recv_monotonic") or now_mono)
    elapsed = max(0.0, now_mono - recv)
    return elapsed, note_of(elapsed), "local-mono"


def log_reply_latency(elapsed, way, client_seconds=None, source=None):
    """动作：把「收到 → 送达」的真实耗时追加一条流程日志（单位秒）。

    参数：
      elapsed：本次回复的真实耗时（秒），与用户端显示同源（均来自
        compute_reply_latency），保证两边对照一致；负数按 0 处理
      way：实际送达的通道名，写进日志便于区分图片 / 文本
      client_seconds：用户端消息里显示的秒数；None 表示这条回复没带注记
      source：计时基准（server-ts / local-wall / local-mono），便于事后判断
        这条秒数是按服务端时间戳还是本地时钟算的
    返回：无。
    副作用：向流程日志追加一行；写日志失败由 flog 自己吞掉。
    """
    elapsed = max(0.0, float(elapsed))
    shown = ("" if client_seconds is None
             else " 用户端显示 " + format_latency_seconds(client_seconds))
    src = (" 基准=%s" % source) if source else ""
    flog("响应耗时 %s 通道=%s%s%s"
         % (format_latency_seconds(elapsed), way, shown, src))


# ---------------- 消息链路记录（主链三层 + 网关辅助层） ----------------
# 独立于 bot_flow.log 的链路记录：手机熄屏冻结 / 进程被结束时，要能看出
# 「到底卡在哪一层」。故每条单独开写、立刻 flush + fsync，不进 logging 缓冲。
# 主链三层（收到/组装/已发送）顺序固定；「连接」「静默」是辅助诊断层：
# 网关假死时主链一条都没有，靠连接层才能区分「进程没起来」和「网关不推事件」。
# 同样按天归档成 selfcheck_trace-YYYY-MM-DD.log，与 bot_flow 共用 WM_FLOW_LOG_DAYS。
# ⭐异常规范代码 | 用户：dxx | 日期：2026-11-09 | 违反：通用规范 1.3（按日期滚动生成多份日志） |
# 原因：用户明确要求链路记录单独成文件、逐条落盘且不能无限增长；同按 1.4 锁进本组函数 |
# 隔离：仅本组函数内，归档命名 / 日期判定 / 清理都由统一入口提供。
TRACE_LOG_PATH = os.path.join(LOG_DIR, "selfcheck_trace.log")
TRACE_STAGES = ("收到", "组装", "已发送", "连接", "静默")
TRACE_LOG_PREFIX = "selfcheck_trace-"
_trace_log_day = None


def _trace_log_rotate(now):
    """链路日志跨天归档 + 超期清理：与 bot_flow 同参数、同命名规则，只换前缀。"""
    global _trace_log_day
    today = flow_log_day(now)
    with _flow_log_lock:
        if _trace_log_day == today:
            return today
        directory = os.path.dirname(TRACE_LOG_PATH)
        os.makedirs(directory, exist_ok=True)
        if os.path.isfile(TRACE_LOG_PATH):
            old_day = flow_log_day(os.path.getmtime(TRACE_LOG_PATH))
            if old_day != today:
                _flow_log_archive(TRACE_LOG_PATH, os.path.join(
                    directory, flow_log_archive_name(old_day, TRACE_LOG_PREFIX)))
        flow_log_prune(directory, today, flow_log_keep_days(), TRACE_LOG_PREFIX)
        _trace_log_day = today
    return today

# 网关会话健康（2026-11-09 手机实测：进程活着、主动广播正常，但一下午收不到
# 任何群消息；时好时坏）。根因：读循环只有 sock.settimeout(90) 兜底，而心跳
# Timer 每约 45s 发 op1、服务端回 op11 ACK —— 只要 ACK 还在，读超时永远不触发；
# 服务端「还回 ACK 但不再推事件」时连接永久假死，run.py 的 alive() 也看不出来。
# 两道自愈：① 连续 N 个心跳周期无任何帧/ACK → 主动断开重连；
#          ② 会话超过上限秒数主动软重连，兜底「只回 ACK 不推事件」。
GATEWAY_STALE_FACTOR = 2.0         # 允许连续几个心跳周期收不到 ACK / 任意帧
GATEWAY_SESSION_MAX_SECONDS = 600  # 会话最长存活秒数（软重连），WM_QQ_SESSION_MAX 可覆盖，0=关
GATEWAY_PROOF_SECONDS = 300        # 网关存活存证写入间隔（证明进程活着、网关有帧）
# 2026-11-10 手机实测：Android 熄屏冻结后 Timer 心跳子线程静默断链，进程活着、
# 每次重连都能 READY，却一条 op1 都不发，60s 后必被网关关连接。只有阻塞在
# socket 上的读循环会被网络事件唤醒，所以由它在收到任意帧时校验并补发。
GATEWAY_HEARTBEAT_GRACE = 8.0     # 间隔 + 8s 仍没发出 op1 = 心跳链断了（< 网关 60s 踢线）
# 2026-11-11 手机实测：Timer 子线程可能整条不触发（日志：Hello 后零条 op1，
# 60s 整被网关 socket closed）。读循环是主线程、一定活着，但它原先只能「收到帧」
# 时校验心跳——群里安静时永远等不到帧。故把 socket 读超时压到心跳间隔的这个倍数：
# 空闲超时本身就是一次心跳时机，由读循环亲自补发，彻底不依赖 Timer 线程。
# 读超时必须落在「距上次心跳已超过 GATEWAY_HB_MIN_GAP 个周期」之后：取 0.4 时
# 前两次 16.5s 超时都会被最小间隔挡掉，要等到 33s 才发出第一条心跳，Timer 链
# 一断就赶不上网关 60s 踢线。0.9 让每次空闲超时都能补发，频率仍贴近心跳间隔。
GATEWAY_IDLE_FACTOR = 0.9      # socket 读超时 = 心跳间隔 × 该值（比心跳来得早）
GATEWAY_HB_MIN_GAP = 0.75      # 距上次心跳不足「间隔 × 该值」就不重复补发
# 正常指令「收到事件 → 回复送达」的目标上限（秒）。卡片图走官方素材上传，
# 三步 HTTP 在网络差时能拖到 45s 以上；预算耗尽就跳过传图、直发完整文本，
# 保证用户先在时限内拿到内容。用户 2026-11-12 要求 17 秒。
REPLY_SLA_SECONDS = 17.0
# 留给最后一次文本发送的时间（秒）：剩余预算不足它就不再尝试上传图片。
# 2026-11-13 用户确认「不能再晚」：SLA 总账仍 17 秒、预算起点仍按服务端收到
# 时刻算（排队照扣），只调内部配额；11:33 用户把文本预留定为 3 秒，卡片图
# 上传上限相应为 14 秒。文本发送本身没有 deadline 参数，不受这个预留值截断。
REPLY_TEXT_RESERVE_SECONDS = 3.0
# 用户 2026-11-12 要求：断线补发只有 12 秒内还有意义，超时的旧消息不回。
# 同一闸门管两处：断线多久内才尝试 op6 Resume、补发回来的事件年龄上限。
REPLY_RESUME_MAX_SECONDS = 12.0
# 响应时间可信上限（秒）：手机熄屏被 Doze 冻结几分钟后恢复才发出，这中间的
# 等待是【真实的】，必须显示给用户（2026-11-13 实测：08:14:54 收到 →08:16:41
# 才发出，107 秒却显示 0.0 秒）。旧逻辑拿「12 秒补发窗口 ×5 = 60 秒」当上限，
# 把 76/107 秒当成时钟偏移丢掉、回落到 CLOCK_MONOTONIC（Android 深睡期间
# monotonic 不推进，挂起时间被抹掉 → 显示假短值）。补发闸门≠响应时间上限：
# 这里放宽到 1 小时，只有时间戳落在未来或离谱地旧才回落本地时钟。
REPLY_LATENCY_MAX_SECONDS = 3600.0


def gateway_is_stale(last_frame_at, last_ack_at, now, interval, factor):
    """参数进返回值出：连续 factor 个心跳周期没收到任何帧 / ACK 即判假死。

    还没收到过任何帧（时间戳为 0）时不判死，避免刚连上就被误杀。
    """
    last = max(float(last_frame_at or 0.0), float(last_ack_at or 0.0))
    return last > 0 and (now - last) > float(interval) * float(factor)


def heartbeat_overdue(last_hb_at, now, interval, grace=GATEWAY_HEARTBEAT_GRACE):
    """参数进返回值出：本次会话的心跳链是否已超时没发出 op1。

    last_hb_at 是最近一次「成功发出」心跳的时间；Hello 时会先写入会话起点，
    所以刚连上不会被误判。重连后若 Timer 仍不工作，读循环收到任意帧即可据此
    补发并重建心跳链，不再出现「连上 READY、零心跳、60s 被踢」的静默死链。
    """
    return float(last_hb_at) > 0 \
        and (now - float(last_hb_at)) > float(interval) + float(grace)


def event_age_seconds(timestamp_text, now_wall):
    """动作：算一条网关事件从产生到现在过了多少秒。

    参数：
      timestamp_text：事件 d.timestamp，ISO8601 字符串或秒 / 毫秒 epoch 数字
      now_wall：当前 time.time()
    返回：年龄秒数（float，时钟回拨按 0 算）；时间戳缺失或无法解析时返回 None。
    副作用：无，纯计算，便于测试。
    """
    if timestamp_text is None or str(timestamp_text).strip() == "":
        return None
    try:
        text = str(timestamp_text).strip()
        if text.replace(".", "", 1).isdigit():
            value = float(text)
            if value > 1e11:          # 毫秒级 epoch
                value /= 1000.0
            return max(0.0, float(now_wall) - value)
        parsed = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
        return max(0.0, float(now_wall) - parsed.timestamp())
    except (ValueError, TypeError, OverflowError):
        return None


def replay_is_stale(age_seconds, max_age=REPLY_RESUME_MAX_SECONDS):
    """动作：判断补发事件是否已经过了用户还愿意等的时限。

    参数：
      age_seconds：event_age_seconds 的结果，None 表示时间未知
      max_age：允许的最大年龄（秒），缺省用 REPLY_RESUME_MAX_SECONDS
    返回：bool；时间未知时返回 False，宁可回复也不误杀。
    副作用：无，纯判断，便于测试。
    """
    if age_seconds is None:
        return False
    return float(age_seconds) > float(max_age)


def can_resume(session_id, seq, ended_at, now_wall,
               window=REPLY_RESUME_MAX_SECONDS):
    """动作：判断本次重连能否用 op6 Resume 补发断线期间的事件。

    参数：
      session_id：上次 READY 下发的会话 ID，空串表示没建立过会话
      seq：上次已处理事件的最新序列号 s，None 表示还没有事件
      ended_at：上次会话结束的 time.time()，0 表示没有上一会话
      now_wall：当前 time.time()
      window：允许的断线时长上限（秒）
    返回：bool；会话信息齐全且断线未超窗口才为 True。
    副作用：无，纯判断，便于测试。
    """
    if not session_id or seq is None or not ended_at:
        return False
    gap = float(now_wall) - float(ended_at)
    return 0.0 <= gap <= float(window)


def build_resume_payload(token, session_id, seq):
    """动作：构造 op6 Resume 的 payload，只构造不发送。

    参数：
      token：当前 access_token（不带 QQBot 前缀）
      session_id：上次 READY 的会话 ID
      seq：上次已处理事件的最新 s
    返回：可直接 json.dumps 的 dict。
    副作用：无，纯构造，便于测试。
    """
    return {"op": 6, "d": {"token": "QQBot %s" % token,
                           "session_id": str(session_id), "seq": seq}}


def session_expired(started_at, now, max_seconds):
    """会话是否到期需要软重连；max_seconds<=0 表示该机制已关闭。"""
    return float(max_seconds) > 0 and float(started_at) > 0 \
        and (now - float(started_at)) > float(max_seconds)


def trace_chain(stage, detail, raw=None):
    """链路记录，逐条追加、立刻刷盘；异常静默返回 False，绝不卡住消息主流程。

    raw 是「代码层原样、未被客户端渲染处理」的完整内容（图片链接原样、不截断、
    不做展示层替换），单独成块写出，方便整段复制出来验证链接与拼接。
    """
    if stage not in TRACE_STAGES:
        return False
    head = "%s | %s | %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), stage, detail)
    if raw is not None:
        head += "---- 完整内容（代码层原样，未渲染）----\n" \
                + str(raw) + "\n---- 完整内容结束 ----\n"
    try:
        _trace_log_rotate(time.time())
    except Exception:
        pass                       # 归档失败也要照常写当天记录，绝不丢链路证据
    try:
        with open(TRACE_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(head)
            f.flush()
            os.fsync(f.fileno())
        return True
    except Exception:
        return False


def _mk_raw(md):
    """取 markdown 对象的代码层原文：native 直接取 content；template 取整份 JSON。"""
    if isinstance(md, dict) and "content" in md:
        return md["content"]
    return json.dumps(md, ensure_ascii=False, sort_keys=True)


DEFAULT_API_BASE = "https://api.bot.qq.com"
TOKEN_URL = "https://bots.qq.com/app/getAppAccessToken"
# 1 << 25 = GROUP_AND_C2C_EVENT：群@、群全量消息、单聊、通知开关、进退群、好友变更
# 全都在这一位里，免 @ / 主动发言是群资料页开关，不需要改 intents。
DEFAULT_INTENTS = 33554432

# 离线提示冷却：11-18 从 300 拉长到 900，断电熄屏重连极密集，5 分钟一条仍会刷屏。
# 11-19 曾定「空窗超 30 秒就补发、冷却 3 分钟」，11-20 用户恢复「确认救不活才发群」——
# 冷却值保留 180 秒不变，作为最后发群的兜底节流；真正挡重复的是 rescue_and_verify
# 的救活判定（救活了根本不走到这里）。放行时写「离线提示放行」日志供追查重复。
OFFLINE_NOTICE_MIN_GAP_SECONDS = 180
# 触发补发的空窗门槛：≥ 30 秒才发群；更短的抖动只做亮屏救援，不打扰群
OFFLINE_NOTICE_GAP_SECONDS = 30

# 断线救援：会话空窗偏大时，请本机亮屏 App 点亮屏幕并上滑解锁，把被冻的 QQ 心跳唤回。
# 目标端就是本机 127.0.0.1（自有接口，不受同域名 3~5s 节流限制）；端口与 bleadv 的亮屏服务对齐。
# 历史：11-17 实机 tap=false 曾注销点击、只发 WAKE；11-19 翻案——真因是无障碍服务被切屏销毁后
#       不重连、TCP 处理器攥着失效实例（v35 已修）；服务在线时 CLICK/SWIPE 实测 ok=true，故恢复手势。
RESCUE_HOST = "127.0.0.1"
RESCUE_PORT = 9877
# 第一条亮屏、第二条上滑解锁；两条各用独立连接（服务端每连接一线程）。
# 11-19 v36 起第二条改发 UNLOCK（不带坐标）：APP 自己按屏幕宽高比例上滑，换设备通用。
# 历史 SWIPE 绝对坐标 "SWIPE 540 1800 540 600 400" 仅本机有效，保留备查不再使用。
RESCUE_COMMAND = "WAKE"
RESCUE_UNLOCK_COMMAND = "UNLOCK"
# 11-19 用户定「优先上滑、不行就拉起 Termux」：首发第二条仍 UNLOCK（APP v38 带屏幕门禁），
# 复查判未稳住后的补发第二条改走 LAUNCH（Intent 直启 com.termux，不走手势/不依赖解锁）。
# 判定交给现有复查逻辑（verify_rescue_result 看 QQ 有没有再断），这里只负责补发换指令。
RESCUE_LAUNCH_COMMAND = "LAUNCH"
RESCUE_LAUNCH_PACKAGE = "com.termux"
RESCUE_UNLOCK_DELAY_SECONDS = 0.3
RESCUE_TIMEOUT_SECONDS = 2
RESCUE_MIN_GAP_SECONDS = 60
RESCUE_FLAG = "WM_QQ_RESCUE"
# 救援后复查：发一次亮屏后等 N 秒看本次会话有没有再断，判定写日志供次日判读（默认开）
# 11-20 用户定「确认救不活才发群」，复查间隔按用户要求取 15 秒：亮屏+解锁后每 15 秒复查一次
# 会话有没有再断，未稳住立即补发 LAUNCH 直启 Termux 再复查，撑满 RESCUE_MAX_SECONDS 仍不稳
# 才判「救不活」发群；中途复查稳住则只记日志不发群。日志文案用本常量动态生成。
# 沿革：11-18 用 10 秒、11-19 用 15 秒、11-20 一度改 90 秒（想覆盖 60~101 秒会话周期避免
# 误判「稳住」），用户 11-20 再拍板改回 15 秒——靠多轮复查 + 150 秒总超时兜底，而非单轮长窗口。
RESCUE_VERIFY_DELAY_SECONDS = 15
RESCUE_VERIFY_FLAG = "WM_QQ_RESCUE_VERIFY"
# 复查判未稳住后补发的等待：0=立即补发，节奏由上面的复查间隔控制
RESCUE_RELAY_WAIT_SECONDS = 0
# 从首发亮屏起累计超过该秒数仍不稳 → 写「救援不行」日志并判 need_notice=True（确认救不活才发群）。
# 15 秒复查可跑多轮，总超时固定 150 秒不变（用户 11-20 定）。
RESCUE_MAX_SECONDS = 150

# 主动推送失败日志的节流时间戳（只影响日志，不影响逻辑）
_active_fail_at = [0.0]
# 离线提示的节流：只挡重复广播，不参与消息主链路。
# 11-18 加：锁保证「检查冷却+更新时间戳」原子化（并发重连曾绕过节流刷屏），
#           _last_event 记住上一次提示对应的断线空窗，实现「同一 gap 只提示一次」。
_offline_notice_lock = threading.Lock()
_offline_notice_last_at = [0.0]
_offline_notice_last_gap = [None]
# 断线救援的节流时间戳：只挡连续断线时的重复触发，不参与消息主链路
_rescue_last_at = [0.0]
# 断线救援补发循环的运行标志：防多个断线事件并发起多个循环狂点（用户选"补发至稳住"）
_rescue_loop_running = [False]


# ---------------- 鉴权：access_token 获取与刷新 ----------------
class TokenManager:
    """获取并缓存 app_access_token（7200s 有效期，临近过期 60s 自动刷新）。"""

    def __init__(self, appid, secret, api_base=DEFAULT_API_BASE):
        self.appid = appid
        self.secret = secret
        self.api_base = api_base.rstrip("/")
        self._token = None
        self._expires_at = 0
        self._lock = threading.Lock()

    def get_token(self, force=False):
        with self._lock:
            now = time.time()
            if not force and self._token and now < self._expires_at - 60:
                return self._token
            data = json.dumps(
                {"appId": self.appid, "clientSecret": self.secret}
            ).encode("utf-8")
            req = urllib.request.Request(
                TOKEN_URL, data=data, method="POST",
                headers={"Content-Type": "application/json"},
            )
            try:
                with bot_config.urlopen(req, timeout=10) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                detail = e.read().decode("utf-8", "ignore")
                raise RuntimeError(f"获取 access_token 失败 HTTP {e.code}: {detail}")
            except Exception as e:
                raise RuntimeError(f"获取 access_token 失败: {e}")
            token = body.get("access_token")
            if not token:
                raise RuntimeError(f"access_token 为空: {body}")
            try:
                exp = int(body.get("expires_in", 7200))
            except (TypeError, ValueError):
                exp = 7200
            self._token = token
            self._expires_at = time.time() + exp
            return token


# ---------------- 发消息（REST） ----------------
def send_message(token, appid, api_base, target_kind, target_id, content, msg_id=None):
    """
    发送被动/主动消息。target_kind: "group"（群）| "user"（单聊）。
    被动回复带 msg_id（来自事件的 d.id）可走 5 分钟有效窗口、避开主动频控。
    注意：GROUP_AT_MESSAGE_CREATE / C2C_MESSAGE_CREATE 这类消息事件必须用 msg_id；
    event_id 仅支持 INTERACTION_CREATE / GROUP_ADD_ROBOT / GROUP_MSG_RECEIVE 等特定事件。
    返回 (ok, resp_json_or_error_str)。
    """
    if target_kind == "group":
        path = f"/v2/groups/{target_id}/messages"
    else:
        path = f"/v2/users/{target_id}/messages"
    url = api_base.rstrip("/") + path
    body = {"content": content, "msg_type": 0}
    if msg_id:
        body["msg_id"] = msg_id
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"QQBot {token}",
            "X-Union-Appid": str(appid),
        },
    )
    try:
        with bot_config.urlopen(req, timeout=10) as resp:
            return True, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}: {e.read().decode('utf-8', 'ignore')}"
    except Exception as e:
        return False, str(e)


def broadcast_to_groups(appid, secret, api_base, groups, text, kind="group"):
    """给一组授权群逐个主动推送一条纯文字系统通知（不依赖 bot_config/config 模块）。

    用于「服务端更新前/后」给所有授权群广播暂停/恢复服务。逐群发送，
    单群失败（如该群没开「机器人主动在群聊内发言」开关）只记日志、
    不中断其余群；全部失败返回 (sent, failed)。发送走与查询回复同一套
    send_message（被动窗口之外，故不带 msg_id，纯主动推送）。
    """
    if not groups:
        return 0, 0
    try:
        mgr = TokenManager(appid, secret, api_base)
        token = mgr.get_token()
    except Exception as e:
        flog(f"广播取 token 失败: {e}")
        return 0, len(groups)
    sent = 0
    failed = 0
    for gid in groups:
        ok, info = send_message(token, appid, api_base, kind, gid, text, msg_id=None)
        if ok:
            sent += 1
            flog(f"广播成功: {kind} {gid}")
        else:
            failed += 1
            flog(f"广播失败: {kind} {gid} {info}")
    return sent, failed


def select_offline_notice_groups():
    """动作：取群白名单，并按胡萝卜余额筛出「离线提示可发」的群。

    参数：无；群文件读 WM_QQ_GROUPS_FILE、余额文件读 WM_QQ_CREDIT_FILE，缺省同 qq_common 默认值。
    返回：(groups, skipped)——groups 为可发提示的群标识列表，skipped 为余额不足被剔除的群标识列表。
    副作用：只读两个文件，不改任何状态；两个文件都支持运行中热改（每次调用重新读盘）。
    前置条件：无，任意线程可调。余额文件缺失或损坏时 credit_map 为空，全部群按「不受限」放行，
              不会因为余额文件坏掉就把离线提示整体停掉。
    """
    groups_file = os.environ.get("WM_QQ_GROUPS_FILE",
                                 str(qq_common.DEFAULT_GROUPS_FILE))
    groups = qq_common.load_allowed_groups(groups_file)
    credit_file = os.environ.get("WM_QQ_CREDIT_FILE",
                                 str(qq_common.DEFAULT_CREDIT_FILE))
    credit_map = qq_common.load_group_credit(credit_file)
    if not credit_map:
        return list(groups), []
    allowed = []
    skipped = []
    for gid in groups:
        if qq_common.group_credit_allows(credit_map, gid):
            allowed.append(gid)
        else:
            skipped.append(gid)
    return allowed, skipped


def send_offline_notice(appid, secret, api_base, gap_seconds):
    """重连成功后给授权群发一条纯文字离线提示，告知断线期 @ 已被丢弃需重发。

    参数：appid / secret / api_base —— OpenAPI 凭证与根地址；
          gap_seconds —— 本次会话建立前实测的断线空窗秒数。
    返回：(sent, failed)；开关关闭、冷却期内、同一空窗已提示或无可发群时返回 (0, 0)。
    副作用：读群白名单与胡萝卜余额表，只给余额 >0（或 -1 不限）的群逐条发主动消息
            （走 broadcast_to_groups）、写流程日志（放行前一条「离线提示放行」含 gap、
            距上次秒数、上次 gap，供追查重复发送）；任何异常都只记日志，不抛回网关读循环。
    前置条件：只在 rescue_and_verify 判定「未救活」后调用；同一进程 180 秒内最多广播一次，
              同一空窗只提示一次；余额为 0 的群由 select_offline_notice_groups 剔除，
              不发提示也不占冷却窗口。
    """
    if not bot_config.flag("WM_OFFLINE_NOTICE", True):
        return 0, 0
    # 只给真有胡萝卜余额的群发：余额 0 的群连指令都不回，提示发过去也只会换回
    # HTTP 400「主动消息失败，无权限」，既扰群又白跑。
    # 放在冷却判断之前：没有可发群就不占冷却窗口，否则白白空转 180 秒。
    try:
        groups, credit_skipped = select_offline_notice_groups()
    except Exception as exc:
        flog("离线提示读群/余额异常 %s: %s" % (type(exc).__name__, exc))
        return 0, 1
    if not groups:
        flog("离线提示跳过（无可发群）gap=%.1fs 余额关闭=%s"
             % (gap_seconds, sorted(credit_skipped)))
        return 0, 0
    now = time.time()
    # 11-18：检查+更新时间戳放进锁里，并发重连时只有一个线程拿到广播资格；
    # 同时按空窗去重，避免同一 gap 的断线被多个线程各发一条刷屏。
    with _offline_notice_lock:
        last_at = _offline_notice_last_at[0]
        last_gap = _offline_notice_last_gap[0]
        since_last = now - last_at
        if last_gap is not None and abs(last_gap - gap_seconds) < 0.05:
            flog("离线提示跳过（同一空窗已提示）gap=%.1fs 上次gap=%.1fs"
                 % (gap_seconds, last_gap))
            return 0, 0
        if since_last < OFFLINE_NOTICE_MIN_GAP_SECONDS:
            flog("离线提示跳过（冷却期内）gap=%.1fs 距上次=%.1fs 需≥%d秒"
                 % (gap_seconds, since_last, OFFLINE_NOTICE_MIN_GAP_SECONDS))
            return 0, 0
        _offline_notice_last_at[0] = now
        _offline_notice_last_gap[0] = gap_seconds
    # 11-20 用户要「发消息前先记一条日志」追查重复发送：放行时写清本次 gap、
    # 距上次广播秒数、上次 gap、群数、冷却门槛。下次群里若又见重复断线提示，
    # 直接 grep「离线提示放行」即可判定是冷却没挡住、还是同 gap 去重失效。
    flog("离线提示放行 gap=%.1fs 距上次=%.1fs 上次gap=%s 群数=%d 余额关闭跳过=%d 冷却门槛=%d秒"
         % (gap_seconds, since_last, ("%.1f" % last_gap) if last_gap is not None else "无",
            len(groups), len(credit_skipped), OFFLINE_NOTICE_MIN_GAP_SECONDS))
    try:
        minutes = max(1, int(round(gap_seconds / 60)))
        text = ("⚠️ 机器人刚恢复连接（离线约 %d 分钟）。离线期间的 @/指令 "
                "QQ 不缓存、已丢失，请重发一次。" % minutes)
        sent, failed = broadcast_to_groups(appid, secret, api_base, groups, text)
        flog("离线提示广播结果 sent=%d failed=%d" % (sent, failed))
        return sent, failed
    except Exception as exc:
        flog("离线提示异常 %s: %s" % (type(exc).__name__, exc))
        return 0, 1


def send_rescue_once(gap_seconds, unlock_command=None):
    """动作：向本机亮屏 App 依次发亮屏、第二条解锁/兜底指令，不做节流判断。

    参数：
      gap_seconds —— 本次会话建立前实测的断线空窗秒数（只用于日志）。
      unlock_command —— 第二条指令，None=RESCUE_UNLOCK_COMMAND(上滑UNLOCK，首发用)；
                        补发可传 RESCUE_LAUNCH_COMMAND(直启Termux)。可带包名参数如 "LAUNCH com.termux"。
    返回：True 表示亮屏指令已送达本机端口；False 表示连接失败。
    副作用：向 127.0.0.1:9877 先发 WAKE 点亮、等 RESCUE_UNLOCK_DELAY_SECONDS 秒再发第二条
            （缺省 UNLOCK 上滑、补发可为 LAUNCH 直启；两条各用独立连接，服务端每连接一线程）、
            写流程日志；任何异常只记日志，不抛回网关读循环。
            节流由调用方负责（首次走 request_screen_rescue、补发走循环内的时间控制），本动作层不重复判断。
    """
    second = unlock_command if unlock_command else RESCUE_UNLOCK_COMMAND
    try:
        with socket.create_connection((RESCUE_HOST, RESCUE_PORT), timeout=RESCUE_TIMEOUT_SECONDS) as sock:
            seq = int(time.time() * 1000)
            sock.sendall(("%d %s\n" % (seq, RESCUE_COMMAND)).encode())
            reply = sock.recv(256).decode("utf-8", "ignore").strip()
        flog("断线救援已发送 gap=%.1fs 回执=%s" % (gap_seconds, reply[:120]))
    except Exception as exc:
        flog("断线救援连接失败 %s: %s" % (type(exc).__name__, exc))
        return False
    # 亮屏成功后等屏幕点亮，再发上滑解锁；这条失败不影响亮屏成功的判定（尽力而为）。
    try:
        time.sleep(RESCUE_UNLOCK_DELAY_SECONDS)
        with socket.create_connection((RESCUE_HOST, RESCUE_PORT), timeout=RESCUE_TIMEOUT_SECONDS) as sock:
            seq = int(time.time() * 1000)
            sock.sendall(("%d %s\n" % (seq, second)).encode())
            unlock_reply = sock.recv(256).decode("utf-8", "ignore").strip()
        flog("断线救援第二条已发送 cmd=%s 回执=%s" % (second, unlock_reply[:120]))
    except Exception as exc:
        flog("断线救援上滑解锁失败 %s: %s" % (type(exc).__name__, exc))
    return True


def request_screen_rescue(gap_seconds):
    """动作：首次断线救援——查开关 + 60秒节流后，调 send_rescue_once 发一次。

    参数：gap_seconds —— 本次会话建立前实测的断线空窗秒数（只用于日志与节流判断）。
    返回：True 表示指令已送达本机端口；False 表示开关关闭 / 冷却期内 / 连接失败。
    副作用：更新节流时间戳、写流程日志；补发不经过本函数（不受冷却限制，节奏由循环控制）。
    前置条件：只在空窗 > 20 秒时调用；开关 WM_QQ_RESCUE 默认开，60 秒内最多触发一次。
    """
    if not bot_config.flag(RESCUE_FLAG, True):
        return False
    now = time.time()
    if now - _rescue_last_at[0] < RESCUE_MIN_GAP_SECONDS:
        flog("断线救援跳过（冷却期内）gap=%.1fs" % gap_seconds)
        return False
    _rescue_last_at[0] = now
    return send_rescue_once(gap_seconds)


def verify_rescue_result(bot_client, session_started_at, gap_seconds):
    """动作：救援指令发出后等待 RESCUE_VERIFY_DELAY_SECONDS 秒，复查本次QQ会话有没有再次断线，判定写成可 grep 的日志。

    参数：
      bot_client —— QQ 网关客户端实例，只读它的 _session_started_at / _session_ended_at 会话状态；
      session_started_at —— 发救援时本次会话的建立时刻（墙钟），作为比对基线；
      gap_seconds —— 触发救援的断线空窗秒数，只用于日志。
    返回：bool 或 None——True 未稳住（期间又断）/ False 稳住 / None 复查异常或开关关闭。
    副作用：阻塞约 RESCUE_VERIFY_DELAY_SECONDS 秒（须在 daemon 线程内调用）、写一条流程日志；异常只记日志不外抛。
    前置条件：仅在救援指令已成功送达后调用；复查线程自身被冻结时，日志的「复查延迟秒」会明显偏大。
    判据：会话起始时刻 > 基线+0.5 或会话结束时刻 > 基线 => 期间又断线（救援未稳住）；否则稳住。
    历史：复查间隔几经调整（11-18 10 秒 / 11-19 15 秒 / 11-20 一度 90 秒），用户 11-20 拍板定 15 秒；
          配合多轮复查 + RESCUE_MAX_SECONDS 总超时兜底，文案一律引用常量动态生成。
    """
    if not bot_config.flag(RESCUE_VERIFY_FLAG, True):
        return
    time.sleep(RESCUE_VERIFY_DELAY_SECONDS)
    try:
        check_at = time.time()
        started_at = getattr(bot_client, "_session_started_at", 0.0)
        ended_at = getattr(bot_client, "_session_ended_at", 0.0)
        restarted = started_at > session_started_at + 0.5
        ended_after = ended_at > session_started_at
        relapsed = restarted or ended_after
        life("断线救援", "救援复查",
             触发空窗秒=round(gap_seconds, 1),
             等待秒=RESCUE_VERIFY_DELAY_SECONDS,
             复查延迟秒=round(check_at - session_started_at - RESCUE_VERIFY_DELAY_SECONDS, 1),
             会话重建="是" if restarted else "否",
             会话结束="是" if ended_after else "否",
             判定=(("未稳住(%d秒内又断线)" if relapsed else "稳住(%d秒内未再断)")
                   % RESCUE_VERIFY_DELAY_SECONDS))
        return relapsed
    except Exception as exc:
        flog("救援复查异常 %s: %s" % (type(exc).__name__, exc))
        return None


def rescue_and_verify(bot_client, session_started_at, gap_seconds):
    """组合：首发亮屏+上滑解锁→每RESCUE_VERIFY_DELAY_SECONDS秒复查→未稳住则补发直启Termux，累计RESCUE_MAX_SECONDS秒仍不行写失败日志后发群。

    11-19 用户定「优先上滑、不行就拉起 Termux」：首发第二条 UNLOCK（APP v38 屏幕门禁），
    复查判未稳住后补发第二条改 LAUNCH（Intent 直启 com.termux，不走手势、不依赖解锁）。
    判定权在现有复查逻辑 verify_rescue_result（看 QQ 有没有再断），本函数只负责按判定换指令。

    11-20 用户拍板「确认救不活才发群」：本函数返回布尔 need_notice 交给调用方决定是否发群——
      稳住 / 已有循环在处理 → False（救援起效或别处已处理，不发群，只记日志）；
      救援失败（超时/补发连接失败/复查异常）/ 未真正救援（开关关/冷却）→ True（才发群）。
    群里断线信息是最后手段：先亮屏+解锁+LAUNCH 自救，复查确认稳住就不打扰群。
    复查间隔按用户 11-20 拍板取 15 秒（多轮复查），总超时 RESCUE_MAX_SECONDS 秒兜底判「救不活」。

    参数：
      bot_client —— QQ 网关客户端实例，供复查读取会话状态；
      session_started_at —— 发救援时本次会话的建立时刻，作为首轮复查基线；
      gap_seconds —— 触发救援的断线空窗秒数，只用于日志。
    返回：need_notice（bool）——是否需要发群离线提示；语义见上。
    副作用：调 request_screen_rescue 首发 + send_rescue_once 补发（本机 TCP）、
          verify_rescue_result（每轮阻塞 RESCUE_VERIFY_DELAY_SECONDS 秒+写日志）、超时写「救援不行」日志；
          每个判定分支都写流程日志；本函数自身不发群，发群由调用方
          rescue_then_offline_notice 依返回值决定。整体在 daemon 后台线程运行，不堵网关读循环。
    补发规则：判"未稳住"→基线推进到复查时读到的最新会话时刻（否则历史断线会留下旧的 started_at，
              导致永远判未稳住）→立即补发一次→再复查。节奏由复查间隔控制（默认 15 秒一轮）。
    超时（11-20 用户定）：从首发成功起累计超过 RESCUE_MAX_SECONDS（150秒）仍未稳住 →
          写一条 `救援不行` 日志并判 need_notice=True（确认救不活，才发群）。
    防重入：_rescue_loop_running 置位，避免多个断线事件并发起多个循环同时反复亮屏；finally 兜底清零。
    退出条件：稳住 / 复查异常 / 救援总开关 WM_QQ_RESCUE 关闭 / 补发指令连接失败 / 累计150秒仍不行。
    """
    if _rescue_loop_running[0]:
        flog("断线救援循环跳过（已有循环在运行）")
        return False  # 别处已在处理，不发群避免重复
    _rescue_loop_running[0] = True
    try:
        if not request_screen_rescue(gap_seconds):
            return True  # 未真正救援（开关关/冷却），退回原逻辑让离线提示自己节流
        started_at = time.time()
        baseline = session_started_at
        relay_round = 0
        while True:
            relapsed = verify_rescue_result(bot_client, baseline, gap_seconds)
            if relapsed is not True:  # False=稳住 / None=复查异常或开关关闭 → 停止补发
                stable = (relapsed is False)
                life("断线救援", "救援循环结束", 轮次=relay_round,
                     判定=("稳住" if stable else "复查异常停止"))
                return not stable  # 稳住→False(不发群); 复查异常→True(发群)
            if not bot_config.flag(RESCUE_FLAG, True):
                life("断线救援", "救援循环结束", 轮次=relay_round, 判定="救援开关关闭停止")
                return True  # 救援中途被关，未确认稳住→发群
            # 累计超过 RESCUE_MAX_SECONDS 仍不稳：写失败日志后停止（确认救不活→发群）
            elapsed = time.time() - started_at
            if elapsed >= RESCUE_MAX_SECONDS:
                life("断线救援", "救援不行", 轮次=relay_round,
                     判定=("超过%d秒仍未稳住" % RESCUE_MAX_SECONDS), 持续秒=round(elapsed, 1),
                     触发空窗秒=round(gap_seconds, 1))
                return True  # 救援失败→发群
            # 基线推进：用复查时读到的最新会话时刻，避免旧的 started_at 让下一轮仍判未稳住
            fresh_started = getattr(bot_client, "_session_started_at", 0.0)
            if fresh_started > baseline + 0.5:
                baseline = fresh_started
            time.sleep(RESCUE_RELAY_WAIT_SECONDS)
            # 11-19 用户定：首发优先 UNLOCK（带屏幕门禁），复查判未稳住→补发改走 LAUNCH 直启 Termux。
            # 直启不走手势、不依赖解锁，绕开上滑失败；包名显式带上，不依赖 APP 侧缺省。
            relay_command = "%s %s" % (RESCUE_LAUNCH_COMMAND, RESCUE_LAUNCH_PACKAGE)
            ok = send_rescue_once(gap_seconds, unlock_command=relay_command)
            relay_round += 1
            life("断线救援", "救援补发", 轮次=relay_round,
                 判定=("已发送" if ok else "连接失败停止"), 触发空窗秒=round(gap_seconds, 1),
                 方式="LAUNCH直启Termux")
            if not ok:
                return True  # 补发连接失败，救援中断→发群
    finally:
        _rescue_loop_running[0] = False


def rescue_then_offline_notice(bot_client, session_started_at, gap_seconds,
                               appid, secret, api_base):
    """组合：所有断线空窗一律先自救+复查，只有确认救不活才发群离线提示。

    11-20 用户拍板恢复到「确认救不活才发」：撤销 11-19 的「≥30 秒直接发群」分支。
    旧分支先发一次亮屏就立刻发群、既不复查也不等结果，导致群里反复收到「断线了」
    （用户实测多次重复）。现统一走 rescue_and_verify——亮屏+解锁 → 每 15 秒复查 →
    未稳住补发 LAUNCH 直启 Termux → 再复查 → 累计 RESCUE_MAX_SECONDS 秒仍不行才判 need_notice=True。
    复查间隔按用户 11-20 拍板取 15 秒（多轮复查 + 总超时兜底，不靠单轮长窗口）；
    救活了（复查稳住）就只记日志、不发群。

    参数：
      bot_client —— QQ 网关客户端实例，供复查读取会话状态；
      session_started_at —— 发救援时本次会话的建立时刻，作为复查基线；
      gap_seconds —— 触发救援的断线空窗秒数；
      appid / secret / api_base —— OpenAPI 凭证与根地址，供发群用。
    返回：无。副作用：调 rescue_and_verify（阻塞最多约 150 秒，须在 daemon 线程内），
          确认救不活再调 send_offline_notice（自带 180 秒冷却 + 同 gap 去重）；
          每个判定分支都写流程日志（含"救援已稳住跳过发群"），异常不抛回网关读循环。
    """
    try:
        flog("断线处置开始 gap=%.1fs（统一走救援+复查，确认救不活才发群）" % gap_seconds)
        need_notice = rescue_and_verify(bot_client, session_started_at, gap_seconds)
        if need_notice:
            flog("救援未稳住/未执行，发群离线提示 gap=%.1fs" % gap_seconds)
            send_offline_notice(appid, secret, api_base, gap_seconds)
        else:
            flog("救援已确认救活，仅记录日志、不发群离线提示 gap=%.1fs" % gap_seconds)
    except Exception as exc:
        flog("救援+发群组合异常 %s: %s" % (type(exc).__name__, exc))



# ---------------- 发图片（富媒体：先上传拿 file_info，再 msg_type=7） ----------------
def _api_get(token, appid, api_base, path, timeout=10):
    """统一 GET，返回 (ok, resp_dict_or_err)。失败不抛异常（与 _api_post 对称）。"""
    url = api_base.rstrip("/") + path
    req = urllib.request.Request(
        url, method="GET",
        headers={
            "Authorization": f"QQBot {token}",
            "X-Union-Appid": str(appid),
        },
    )
    try:
        with bot_config.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "ignore")
            try:
                return True, json.loads(raw)
            except ValueError:
                return True, {"raw": raw}
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}: {e.read().decode('utf-8', 'ignore')}"
    except Exception as e:
        return False, str(e)


def _api_post(token, appid, api_base, path, body, timeout=15):
    """统一 POST，返回 (ok, resp_dict_or_err)。失败不抛异常。"""
    url = api_base.rstrip("/") + path
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"QQBot {token}",
            "X-Union-Appid": str(appid),
        },
    )
    try:
        with bot_config.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "ignore")
            try:
                return True, json.loads(raw)
            except ValueError:
                return True, {"raw": raw}
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}: {e.read().decode('utf-8', 'ignore')}"
    except Exception as e:
        return False, str(e)


def upload_image(token, appid, api_base, target_kind, target_id, png,
                 file_name="card.png"):
    """上传图片，返回 (file_info, err)。

    走「二进制直传」：官方 /files 接口的 file_data 字段，≤5MB 一次搞定，
    比分片上传（prepare → PUT → part_finish → 合并，4 次请求）省 3 次往返。
    单聊和群聊的上传接口隔离，不能混用。
    """
    path = (f"/v2/groups/{target_id}/files" if target_kind == "group"
            else f"/v2/users/{target_id}/files")
    body = {
        "file_type": 1,                       # 1=图片（png/jpg）
        "file_name": file_name,
        "file_data": base64.b64encode(png).decode("ascii"),
    }
    ok, info = _api_post(token, appid, api_base, path, body, timeout=25)
    if not ok:
        return None, info
    if isinstance(info, dict) and info.get("file_info"):
        return info["file_info"], None
    return None, str(info)[:300]


def send_image(token, appid, api_base, target_kind, target_id, file_info,
               msg_id=None, content=None):
    """用上一步的 file_info 发图片消息（msg_type=7）。

    content 非空 = 图文混排：官方 OpenAPI 允许 msg_type=7 的【图片】消息同时带
    content，客户端把文字显示在图片同属的一条消息里（其它文件类型会忽略 content）。
    这样「行情卡片 + /w 指令」就只占一条消息，而不是两条。
    """
    path = (f"/v2/groups/{target_id}/messages" if target_kind == "group"
            else f"/v2/users/{target_id}/messages")
    body = {"msg_type": 7, "media": {"file_info": file_info}}
    if msg_id:
        body["msg_id"] = msg_id
    if content:
        body["content"] = content
    return _api_post(token, appid, api_base, path, body, timeout=15)


def mixed_message_enabled():
    """WM_QQ_MIX_MESSAGE：默认开。关掉就退回「图一条 + 文本一条」的老行为。"""
    return (os.environ.get("WM_QQ_MIX_MESSAGE") or "1").strip().lower() \
        not in ("0", "false", "no", "off", "none")


class _ImageSendResult:
    """发图结果：可当 bool 用（兼容旧的 True/False 判断），另带 mixed 标记。

    mixed=True 表示 tail 已随图片一起发出，上层不用再单独补发文本。
    """

    def __init__(self, ok, mixed=False):
        self.ok = bool(ok)
        self.mixed = bool(mixed)

    def __bool__(self):
        return self.ok

    def __repr__(self):
        return f"_ImageSendResult(ok={self.ok}, mixed={self.mixed})"


# ---------------- 剥离 @ 占位符 ----------------
# 群聊 @ 占位符共四种形态（均在真实事件里出现过）：
#   <@openid>    @普通成员
#   <@all>       @全体成员
#   <@!bot_id>   @机器人（GROUP_AT_MESSAGE_CREATE）
#   <@//id/>     @机器人（GROUP_MESSAGE_CREATE 全量消息里的新形态，斜杠包裹）
# 注意 \w 匹配不到 "/"，所以 `<@//id/>` 必须单独列一支，否则既剥不掉也认不出。
# 剥离所有 @ 占位符（群 @ / 全量 @ / @全体成员）。QQ 各版本占位形态不一：
# 有的带叹号 <@!id>、有的斜杠包裹 <@//id/>、有的缺结尾斜杠 <@//id>、有的干脆
# 无斜杠无叹号 <@id>；openid 还可能含连字符等 \w 匹配不到的字符。一律用 [^>]*
# 而非 \w+，确保各种形态都能剥干净，不残留到指令文本里。
_MENTION_RE = re.compile(r"<@!?[^>]*>")
# 「这条消息 @ 的是不是机器人」：覆盖官方全部 @机器人 占位形态——
#   <@!bot_id>  /  <@//bot_openid/>  /  <@//bot_openid>（缺结尾斜杠）  /  <@bot_id>（无斜杠无叹号），
#   openid 含连字符等 \w 匹配不到的字符也兼容。误判只影响「免前缀」「是否 @ 回去」，
#   不影响白名单，危害有限；更稳的判定见 GROUP_MESSAGE_CREATE 里基于自身 openid 的精确比对。
_BOT_MENTION_RE = re.compile(r"<@//[^>]*>|<@![^>]*>")


def strip_mention(text):
    """去掉消息里的 @占位符 "<@!xxx>" / "<@xxx>" / "<@all>"。

    群@消息（GROUP_AT_MESSAGE_CREATE）content 以 "<@!机器人id>" 开头；
    群消息全量模式（GROUP_MESSAGE_CREATE）content 是纯文本，但 @某成员时会替换成
    "<@成员openid>"、@全体成员替换成 "<@all>"。统一剥掉这些占位符，剩下的才是
    真正要判定的文字。
    """
    t = _MENTION_RE.sub("", text or "")
    return t.strip()


def _text_mentions_bot(raw, bot_name):
    """开头是不是明文的「@机器人昵称」。

    官方占位符（`<@!openid>`）是标准形态，但有的客户端 / 全量消息模式下，
    「@机器人」会以纯文字「@昵称」发过来 —— 这时只能拿自己的昵称去对。
    只看开头（与 qq_common.strip_mentions 的口径一致），句中 / 句尾不算。
    """
    if not bot_name:
        return False
    t = (raw or "").lstrip()
    return t.startswith("@" + bot_name) or t.startswith("＠" + bot_name)


def _mention_hits_bot(mentions, bot_openid, bot_name, group_openid=None):
    """群消息的 mentions 字段里是否包含「机器人」本身（群 @ 的权威来源）。

    QQ 官方群里 @机器人 时，消息正文里是群作用域占位 openid（如 <@9700B570...>），
    与 GET /users/@me 返回的全局 openid（如 9481694390289337455）并不是同一个，
    单拿全局 openid 去比永远对不上 → 免前缀指令被当闲聊静默（「@ 了没反应」）。
    mentions 字段直接列出被 @ 的实体，按 type=='bot' / 展示名 / 全局 openid 任一命中即可
    确认 @的是机器人。返回 (是否命中, 命中的群作用域 openid 或 None) —— 调用方可把群作用域
    openid 记下来，供后续精确比对与「@ 回对方」使用。
    """
    for m in (mentions or []):
        if not isinstance(m, dict):
            continue
        mid = str(m.get("id") or "").strip()
        mname = str(m.get("name") or m.get("username") or "").strip()
        mtype = str(m.get("type") or "").strip().lower()
        if mtype == "bot":
            return True, mid or None
        if bot_name and mname:
            if mname == bot_name or mname.startswith(bot_name) or (
                    len(bot_name) >= 3 and bot_name.startswith(mname)):
                return True, mid or None
        if (bot_openid and mid and mid == bot_openid) or (group_openid and mid and mid == group_openid):
            return True, mid or None
    return False, None


def _is_at_bot(raw, bot_openid, bot_name, group_openid=None):
    """全量群消息里，这条消息是否 @ 了机器人（决定 at_me）。

    覆盖官方全部 @机器人 占位形态：
      <@!bot_id>  /  <@//bot_openid/>  /  <@//bot_openid>（缺结尾斜杠）  /
      <@bot_id>（无斜杠无叹号，QQ 版本差异）；openid 含连字符等 \\w 匹配不到的
      字符也兼容。bot_openid 已知时优先精确比对，绝不会误判 @普通成员（成员
      id 与机器人 id 不同）；bot_openid 未知才退到宽匹配 + 明文昵称兜底。
    """
    raw = raw or ""
    # 1) 已知自身 openid：精确比对，[<@ 与 >] 之间任意装饰（! / // / 单斜杠 / 无装饰）
    #    都认；只认机器人自身 openid，绝不误判 @普通成员（成员 id 与机器人不同）。
    #    覆盖 <@id> / <@!id> / <@//id/> / <@/id/> 等所有形态。
    for _bid in (bot_openid, group_openid):
        if _bid and re.search(r"<@[^>]*%s[^>]*>" % re.escape(_bid), raw):
            return True
    # 2) 宽匹配：官方 @机器人 占位形态（<@!id> / <@//id/>）；不含纯 <@id>（那是 @成员），
    #    避免把「@普通成员」误当「@机器人」去 @ 回。
    if _BOT_MENTION_RE.search(raw):
        return True
    # 3) 明文昵称 @（有的客户端 / 全量消息把「@机器人」发成纯文字「@昵称」）
    if _text_mentions_bot(raw, bot_name):
        return True
    return False


def _sender_ids(author):
    """发送者身份，返回 (user_openid, member_openid, 昵称)。

    群聊事件里 member_openid 才有值（user_openid 是单聊场景用的），而官方
    @ 用户标签的 id 只认 member_openid —— 取错字段就会 @ 不出去。
    昵称（username）只用来打日志，拿不到就是空串。
    """
    a = author or {}
    return (str(a.get("user_openid") or "").strip(),
            str(a.get("member_openid") or "").strip(),
            str(a.get("username") or "").strip())


def reply_at_tag(ctx, kind):
    """回复要不要 @ 回去：只在「这条消息 @ 了机器人」时给标签，其余一律不 @。

    官方 @ 用户标签形如 `<qqbot-at-user id="member_openid" />`，文档明确它
    只支持 markdown 消息（文本 / 富媒体消息塞进去会原样显示成文字），所以
    标签只在 Markdown 通道用；id 必须是群成员 member_openid。
    群聊 @ 消息（GROUP_AT_MESSAGE_CREATE）天然算「@了我」；全量消息
    （GROUP_MESSAGE_CREATE）由入站时判定 at_me 决定 —— 两者共用同一条判定线。
    """
    if kind != "group" or not (ctx or {}).get("at_me"):
        return ""
    c = ctx or {}
    # 官方 @ 标签只认 member_openid；但个别事件里它可能为空（只剩 user_openid），
    # 此时回退到入站时记下的 user_id，否则就会出现「@ 了机器人，回复却不 @ 我」。
    mid = str(c.get("member_openid") or c.get("user_id") or "").strip()
    return ('<qqbot-at-user id="%s" />' % mid) if mid else ""


# ---------------- 官方机器人主类 ----------------
class OfficialBot:
    def __init__(self, appid, secret, handler, api_base=DEFAULT_API_BASE,
                 intents=DEFAULT_INTENTS):
        self.appid = appid
        self.secret = secret
        self.api_base = api_base.rstrip("/")
        self.intents = intents
        self.handler = handler
        self.token_mgr = TokenManager(appid, secret, api_base)
        self._stop = threading.Event()
        self._seq = None
        # 断线补发状态：READY 存会话 ID、会话结束记时刻，_resuming 标记补发阶段。
        self._session_id = ""
        self._session_ended_at = 0.0
        self._resuming = False
        self._hb_timer = None
        # 网关会话健康状态（读循环单线程写、心跳线程只读；浮点赋值本身原子）
        self._hb_generation = 0       # 心跳链代次：重连后旧链按代次自行退出
        self._last_frame_at = 0.0     # 最后一次收到服务端任意帧
        self._last_ack_at = 0.0       # 最后一次收到心跳 ACK
        self._last_event_at = 0.0     # 最后一次收到 op0 dispatch 消息事件
        self._session_started_at = 0.0
        self._last_proof_at = 0.0     # 上一次写存活存证
        self._last_hb_at = 0.0        # 最近一次成功发出 op1 的时间
        self._hb_interval = 0.0       # 当前会话心跳间隔（Hello 下发）
        try:
            self._session_max = float(os.environ.get(
                "WM_QQ_SESSION_MAX", GATEWAY_SESSION_MAX_SECONDS))
        except (TypeError, ValueError):
            self._session_max = float(GATEWAY_SESSION_MAX_SECONDS)
        # 用户查询的异步处理：每个会话一条串行队列 + 一个工作线程。
        # 只有真的跑起网关主循环（_loop）时才开启；测试里直接调 _dispatch_reply
        # 仍是同步执行，断言不受影响。
        self._async_replies = False
        self._reply_queues = {}
        self._reply_threads = {}
        self._reply_qlock = threading.Lock()
        # 机器人自己的名字（GET /users/@me 自动取，失败再用 WM_QQ_BOT_NAME 兜底）；
        # 有的客户端把「@机器人」发成明文「@昵称」而不是占位符，没有它就没法判断
        # 「@ 的是不是我」。WM_QQ_BOT_NAME 让用户显式写死昵称，避免 @me 接口抽风时
        # 明文 @机器人 认不出来、免前缀指令静默（线上「@ 了没反应」的根因之一）。
        self.bot_name = os.environ.get("WM_QQ_BOT_NAME", "") or ""
        # 自身 openid（READY.user.id / /users/@me.id）：全量消息里「@机器人」还会
        # 写成不带叹号的 <@openid>，只能靠它精确比对，别把 @普通成员也当成 @我。
        self.bot_openid = ""
        # 群作用域 openid（群里 @机器人 时正文占位符 <@群作用域id> 用的就是它，
        # 与 /users/@me 的全局 openid 不是同一个）——没有它，全量模式下「@机器人 x」
        # 精确比对永远对不上、免前缀指令被当闲聊静默。值稳定，从日志占位符提取填入。
        self.bot_group_openid = os.environ.get("WM_QQ_BOT_GROUP_OPENID", "") or ""
        self._self_tries = 0

    def stop(self):
        self._stop.set()
        self._cancel_heartbeat()

    def _cancel_heartbeat(self):
        """取消当前心跳 Timer，并让旧链在下次触发时按代次自行退出。

        旧链若不收干净，会一直持有上一次连接的 conn，每 45s 往死 socket 发帧
        （异常被吞）并无限续期；重连次数越多僵尸线程越多。
        """
        self._hb_generation += 1
        t = self._hb_timer
        self._hb_timer = None
        if t is not None:
            try:
                t.cancel()
            except Exception:
                pass

    def send_active(self, kind, target_id, text, at_user=None):
        """主动推送（不带 msg_id）：用于世界状态定时监控。

        at_user：发起监控的人（member_openid，可为单个或列表）。群聊推送时在
        卡片最前面 @ 他 —— 官方 @ 标签 `<qqbot-at-user id="..." />` 只在原生
        Markdown 里生效，因此只在 Markdown 通道加；私聊 / 纯文本回退不加（会变原文）。

        前提：群管理员 / 用户在机器人资料页打开「机器人主动在群聊内发言」开关
        （对应 GROUP_MSG_RECEIVE / C2C_MSG_RECEIVE 事件），否则固定 40034105。
        结构：与 WM 交易卡片同一套单条 Markdown 通道，但把【文字标签放在图片上方】
        —— 交易卡是「图在上、字在下」，监控反过来「字在上、图在下」，一条消息搞定。
        做法：原生 Markdown（msg_type=2）内容里先写标签文字、再写图片标签即可，
        QQ 自定义 Markdown 允许文字排在图片前面（不像富媒体 caption 永远在图下），
        因此「单条消息 + 字在上」两者可同时成立，原图完全不变。
        优先单条 Markdown；Markdown 不可用 / 没拿到图片引用 / 发送失败时回退：
          两条消息（文字标签在上 + 卡片图在下，保持「字在上」意图）→ 纯文本。
        两者都失败才返回 False，由 ws_monitor 暂存、等本会话有人发消息时随回复带出。
        失败日志按 5 分钟节流。
        """
        if not target_id:
            return False
        try:
            from ws_monitor import monitor_label
            label = monitor_label(text)
        except Exception:
            label = ""
        # 推送时 @ 发起监控的人（只群聊；私聊没有 @ 概念）。at_user 可能是单个
        # member_openid 或列表（同栏目多人订阅时逐个 @）。官方 @ 标签只在原生
        # Markdown 里生效，所以只在 Markdown 通道加，纯文本回退不加（否则原文外露）。
        at_tag = ""
        if kind == "group" and at_user:
            uids = (at_user if isinstance(at_user, (list, tuple, set))
                    else [at_user])
            at_tag = "".join('<qqbot-at-user id="%s" />' % str(u).strip()
                             for u in uids if str(u).strip())
        try:
            token = self.token_mgr.get_token()
        except Exception as e:
            flog(f"主动推送取 token 失败: {e}")
            return False
        mode = (os.environ.get("WM_WS_CARD") or "always").strip().lower()
        if mode not in ("off", "0", "false", "no", "none"):
            try:
                import render_card
                pngs = render_card.render(text, title="星际战甲 · 监控推送")
            except Exception:
                pngs = None
            if pngs:
                # 单条 Markdown：文字标签在上、卡片图在下（与交易卡反过来，占一条消息）
                if self._send_active_markdown(token, kind, target_id, pngs, label,
                                              at_tag=at_tag):
                    _active_fail_at[0] = 0.0
                    flog(f"主动推送(单条Markdown·字在上)成功: {kind} {target_id} "
                         f"{label or '【监控信息如下】'} 张数={len(pngs)}")
                    print(f"[official] 主动推送 单条Markdown(字在上) {kind} {target_id} "
                          f"{label or '【监控信息如下】'}（{len(pngs)} 张）", file=sys.stderr)
                    return True
                # Markdown 没成（没图引用 / 被拒 / 关了）：回退两条消息（字在上+图在下），
                # 保证「字在上」的意图在兜底时也不丢；多页卡片图也能全部发出
                label_sent = False
                if label:
                    ok_l, _ = send_message(token, self.appid, self.api_base,
                                          kind, target_id, label, msg_id=None)
                    label_sent = ok_l
                res = self._reply_images(token, kind, target_id, pngs, None,
                                         content=None)
                if res and res.ok:
                    _active_fail_at[0] = 0.0
                    flog(f"主动推送(两条·字在上)成功: {kind} {target_id} "
                         f"{label or '【监控信息如下】'} 张数={len(pngs)}")
                    print(f"[official] 主动推送 两条(字在上) {kind} {target_id} "
                          f"{label or '【监控信息如下】'}（{len(pngs)} 张）", file=sys.stderr)
                    return True
                # 图片也没发成：补发纯文本；标签若已发出则省略，避免重复
                fb = text if label_sent else ((label + "\n\n" + text) if label else text)
                ok2, info2 = send_message(token, self.appid, self.api_base,
                                          kind, target_id, fb, msg_id=None)
                if ok2:
                    _active_fail_at[0] = 0.0
                    return True
                flog("主动推送图片与文本均失败")
        # 回退纯文本（卡片模式关 / 渲染失败 / 上面都没成功）
        body = (label + "\n\n" + text) if label else text
        ok, info = send_message(token, self.appid, self.api_base,
                                kind, target_id, body, msg_id=None)
        if not ok:
            now = time.time()
            if now - _active_fail_at[0] >= 300:
                _active_fail_at[0] = now
                flog(f"主动推送失败（转为随消息附带）: {info}")
        else:
            _active_fail_at[0] = 0.0
            flog(f"主动推送文本成功: {kind} {target_id}")
        return ok

    def _send_active_markdown(self, token, kind, target_id, pngs, label,
                              at_tag=""):
        """单条 Markdown 主动推送：文字标签在上、卡片图在下（与交易卡反过来）。

        复用 qq_markdown 的原生 Markdown 通道（msg_type=2）：内容里先写标签文字、
        再逐个写图片标签，即可实现「字在上、图在下」且只占一条消息，原图不变。
        多页卡片逐张上传并依次排在标签下方。无图引用 / Markdown 关闭 / 发送失败
        时返回 False，由 send_active 回退两条消息或纯文本。
        """
        if qq_markdown is None or not qq_markdown.enabled():
            return False
        try:
            tags = []
            for png in pngs[:4]:
                url = qq_markdown.resolve_image_url(
                    [png], token, self.appid, self.api_base)
                if not url:
                    flog("主动推送 Markdown 未取得图片引用，回退两条消息")
                    return False
                tags.append(f"![img {qq_markdown.image_markup_size([png])}]({url})")
        except Exception as e:
            flog(f"主动推送 Markdown 取图失败: {e}")
            return False
        # @ 标签在最前（原生 Markdown 生效），随后文字在上、图在下
        md = ((at_tag.strip() + "\n") if at_tag and at_tag.strip() else "") \
            + ((label.strip() + "\n\n") if label and label.strip() else "") \
            + "\n".join(tags)
        try:
            ok, info = qq_markdown.send(token, self.appid, self.api_base, kind,
                                        target_id, {"content": md}, msg_id=None)
        except Exception as e:
            flog(f"主动推送 Markdown 发送异常: {e}")
            return False
        if not ok:
            flog(f"主动推送 Markdown 发送失败({info})，回退两条消息")
        return bool(ok)

    def run_forever(self):
        # 启动即落一条追加式存证：日志里连这行都没有 = 进程没起来 / 被冻结，
        # 有这行但一直没有「收到」= 网关没推事件，两者一眼分开。
        trace_chain("连接", "进程已启动，进入 run_forever（准备连接网关）")
        life("网关接收", "启动", tid=threading.current_thread().name)
        round_no = 0
        try:
            while not self._stop.is_set():
                round_no += 1
                try:
                    self._connect_loop()
                except Exception as e:
                    print(f"[official] 连接/处理出错: {e}", file=sys.stderr)
                    flog(f"连接/处理出错，准备重连: {e}")
                    life("网关接收", "异常", 轮次=round_no,
                         原因=("%s: %s" % (type(e).__name__, str(e)[:120])))
                    trace_chain("连接", "连接异常，准备重连: %s" % str(e)[:200])
                # 代码只等 5 秒就重连；若日志里「重连等待」到下次「会话建立」
                # 相隔几分钟，那是进程被 Doze 冻结没被调度，不是重连间隔太大。
                life("网关接收", "重连等待", 轮次=round_no, 等待秒=5)
                if self._stop.wait(5):
                    break
        except KeyboardInterrupt:
            self.stop()
        finally:
            life("网关接收", "退出", 轮次=round_no)

    # ---- 连接并维持网关会话 ----
    def _connect_loop(self):
        token = self.token_mgr.get_token()
        self._fetch_self(token)
        gateway = self._get_gateway(token)
        u = urllib.parse.urlparse(gateway)
        host = u.hostname or "api.bot.qq.com"
        port = u.port or 443
        path = u.path or "/"
        if u.query:
            path += "?" + u.query
        sock = socket.create_connection((host, port), timeout=15)
        # 长连接空闲读取超时：必须 > 网关心跳间隔(约45s)，否则空闲期被误判断线→重连死循环
        sock.settimeout(90)
        if u.scheme == "wss":
            ctx = bot_config.ssl_context()   # 与 REST 共用同一套 CA / 降级策略
            sock = ctx.wrap_socket(sock, server_hostname=host)
        # 握手返回值是「101 响应之后已被读进来的剩余字节」：QQ 网关常在握手后
        # 立刻发 op10 Hello，两者可能落在同一个 TCP 段里。丢掉它会让客户端干等
        # 90 秒读超时才重连（现象：日志显示已连网关，但一直没有任何事件）。
        leftover = client_handshake(sock, host, port, path, token=None)
        conn = WSConn(sock, client_mask=True, initial=leftover)   # 客户端→服务端 发帧需掩码
        print(f"[official] 已连网关 {host}{path}", file=sys.stderr)
        flog(f"已连网关 {host}{path}")
        now = time.time()
        # 「上次会话结束 → 本次会话建立」的真实空窗：代码只等 5 秒，超出即连接
        # 曾中断（多为网络断开 / WiFi 休眠 / 手机切网；也可能进程被冻）。
        # 显式落盘，事后不用猜「重连怎么这么久」。
        gap = (now - self._session_ended_at) if self._session_ended_at else 0.0
        life("网关接收", "会话建立", host=host,
             断线空窗秒=round(gap, 1),
             判定=("空窗偏大(多为网络中断或进程未调度)" if gap > 20 else "正常重连"))
        if gap > 20:
            flog(f"⚠️ 断线空窗 {gap:.1f}s：此窗口内他人@/指令 QQ 不缓存、已丢失，"
                 f"需对方在连接恢复后重发（即「第一条没反应、第二条才成功」）")
            # 11-20 用户恢复「确认救不活才发群」：由 rescue_then_offline_notice 统一走
            # 救援+复查（亮屏/解锁→每15秒复查→未稳住补发LAUNCH→再复查→150秒仍不行才发群），
            # 救活了只记日志不发群。独立后台线程（救援可能阻塞约150秒），不堵刚握手的读循环。
            threading.Thread(target=rescue_then_offline_notice,
                             args=(self, now, gap, self.appid, self.secret, self.api_base),
                             daemon=True).start()
        self._session_started_at = now
        self._last_frame_at = now
        self._last_ack_at = now
        # 新会话不继承上一条连接的心跳节奏：否则第一帧会被旧时间戳判成「心跳链
        # 超时」，先用旧间隔发一次 op1 并建一条马上被 Hello 拆掉的 Timer 链。
        self._hb_interval = 0.0
        self._last_hb_at = 0.0
        trace_chain("连接", "已连网关 %s%s，会话开始" % (host, path))
        try:
            self._loop(conn, token)
        finally:
            # 每次会话结束都收干净：旧心跳链、旧 socket，否则重连会越堆越僵尸。
            self._cancel_heartbeat()
            try:
                conn.close()
            except Exception:
                pass
            # 记下断线时刻：重连时据此判断还在不在 12 秒补发窗口内。
            self._session_ended_at = time.time()
            life("网关接收", "会话结束",
                 存活秒=round(self._session_ended_at - self._session_started_at, 1))
            trace_chain("连接", "会话结束，准备重连")

    def _fetch_self(self, token):
        """拉一次机器人自己的资料（GET /users/@me），username 就是群里显示的昵称。

        只在启动后试（成功后不再试；失败最多 3 次，符合静默重试上限）；
        接口不可用（老应用 / 权限不足）也不报错，继续用 `<@!openid>` 占位符与
        WM_QQ_BOT_NAME 判定，不影响正常收发。
        """
        # 两个身份都拿到了才跳过；只拿到昵称（如来自 WM_QQ_BOT_NAME）时仍要
        # 去 /users/@me 取 openid（精确比对 @机器人 / @ 回去都靠它）。
        # 已失败满 3 次（或测试里显式置 3）也跳过，避免反复打接口。
        if (self.bot_openid and self.bot_name) or self._self_tries >= 3:
            return
        self._self_tries += 1
        ok, info = _api_get(token, self.appid, self.api_base, "/users/@me")
        if ok and isinstance(info, dict):
            if info.get("username") and not self.bot_name:
                self.bot_name = str(info["username"]).strip()
                bot_config.echo("[official] 自身信息：昵称=%r" % self.bot_name)
                flog(f"自身信息 昵称={self.bot_name!r}")
            if info.get("id") and not self.bot_openid:
                self.bot_openid = str(info["id"]).strip()
                flog(f"自身信息 openid={self.bot_openid!r}")
        elif not ok:
            flog(f"取自身资料失败（改用占位符/配置判定）: {info}")

    def _get_gateway(self, token):
        url = self.api_base + "/gateway"
        req = urllib.request.Request(url, headers={"Authorization": f"QQBot {token}"})
        with bot_config.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))["url"]

    # ---- 网关收发主循环 ----
    def _loop(self, conn, token):
        # 用户查询改走「每会话一条串行队列」，网关读取循环立刻回来读下一帧：
        # 这样某一问要跑网络/重试时，不会把后面的消息全堵在 socket 里
        # （那种堵法看起来就像「回复排了长队、回的是上一句」）。
        # 监控推送本来就在自己的 ws-push 线程里串行发，两边互不占线。
        self._async_replies = True
        while not self._stop.is_set():
            try:
                typ, payload = conn.recv_message()
            except (socket.timeout, TimeoutError):
                # 空闲读超时 = 该发心跳了，不是断线。由读循环主线程亲自补发，
                # 不依赖可能被冻结/未调度的 Timer 子线程，然后继续读下一帧。
                self._idle_heartbeat(conn)
                continue
            except Exception as e:
                raise RuntimeError(f"网关读取失败: {e}")
            now = time.time()
            self._last_frame_at = now      # 任意帧都算「网关还活着」的证据
            # 重连后校验心跳是否真发出：Timer 链在冻结恢复后可能没续上，
            # 收到任意帧就由主线程补一次，别让新会话又是「零心跳」。
            if self._hb_interval > 0 and heartbeat_overdue(
                    self._last_hb_at, now, self._hb_interval):
                self._kick_heartbeat(conn, now)
            if typ == "close":
                flog("收到 close 帧，关闭连接")
                trace_chain("连接", "收到 close 帧，会话结束")
                try:
                    conn.send_close()
                except Exception:
                    pass
                return
            if typ != "text":
                continue
            try:
                pkt = json.loads(payload.decode("utf-8"))
            except Exception:
                flog("收到无法解析的帧（非 JSON），已跳过")
                continue
            op = pkt.get("op")
            flog(f"收到帧 op={op} t={pkt.get('t')}")
            if op == 10:    # Hello：启动心跳 + 发送 Identify
                interval = pkt.get("d", {}).get("heartbeat_interval", 45000) / 1000.0
                flog(f"Hello：心跳间隔 {interval}s，开始心跳并登录（Resume/Identify）")
                self._start_heartbeat(conn, interval)
                self._apply_idle_timeout(conn, interval)
                # 任意帧（含服务端的 WebSocket ping / pong）到达都校验一次心跳：
                # 服务端用 ping 保活时读超时永不触发，不挂这个钩子就一条 op1 都发不出。
                conn.heartbeat_hook = lambda: self._idle_heartbeat(conn)
                self._login(conn, token)
            elif op == 11:  # Heartbeat ACK
                self._last_ack_at = now
                flog("心跳 ACK（op11）已确认")
                # 会话到期软重连：服务端「只回 ACK、不推事件」时读超时永远不触发，
                # 只有主动重建会话才能恢复收消息（否则就是一下午全静默）。
                # 特意放在 ACK 帧上判断，不拦在消息事件前面，避免正好到点时丢一条。
                if session_expired(self._session_started_at, now, self._session_max):
                    flog(f"网关会话已存活 {now - self._session_started_at:.0f}s，主动软重连")
                    trace_chain("连接", "会话到期（上限 %ds），主动断开重建会话"
                                % int(self._session_max))
                    return
            elif op == 1:   # 服务器心跳探测：必须立即回一个心跳，否则服务器可能停止推事件
                try:
                    conn.send_text(json.dumps({"op": 1, "d": self._seq}))
                    flog("收到服务器心跳探测(op1)，已立即回心跳")
                except Exception as e:
                    flog(f"回心跳失败: {e}")
            elif op == 7:   # Reconnect：断开由外层重连
                print("[official] 收到 op7 重连指令", file=sys.stderr)
                flog("收到 op7 重连指令，断开等待外层重连")
                return
            elif op == 9:   # Invalid Session：Resume 失效，清会话状态回退 Identify
                self._session_id = ""
                self._seq = None
                self._resuming = False
                print("[official] op9 invalid session", file=sys.stderr)
                flog("收到 op9 invalid session，已清会话状态，下次重连回退 Identify")
                return
            elif op == 0:   # Dispatch 事件
                self._seq = pkt.get("s")
                self._last_event_at = now
                if pkt.get("t") in ("READY", "RESUMED"):
                    trace_chain("连接", "网关 %s：会话已就绪，开始接收群消息"
                                % pkt.get("t"))
                    d0 = pkt.get("d")
                    if isinstance(d0, dict):
                        sid = str(d0.get("session_id") or "").strip()
                        if sid:
                            self._session_id = sid
                            flog("记录会话 session_id（供断线 Resume 补发）")
                        u0 = d0.get("user")
                        if isinstance(u0, dict) and u0.get("id") and not self.bot_openid:
                            self.bot_openid = str(u0["id"]).strip()
                    if pkt.get("t") == "RESUMED":
                        self._resuming = False
                        flog("断线遗漏事件补发完成（RESUMED）")
                    self._on_event(conn, pkt, token)
                    continue
                # 补发阶段：超过 12 秒的旧消息用户早走了，只记日志、不回复。
                # 正常在线的消息不走这道闸，17 秒 SLA 不受影响。
                if self._resuming and self._replay_expired(pkt):
                    continue
                if self._resuming:
                    flog("补发事件 t=%s seq=%s（进入回复分发）"
                         % (pkt.get("t"), self._seq))
                self._on_event(conn, pkt, token)

    def _start_heartbeat(self, conn, interval):
        """一条心跳链只服务本次连接：重连后旧链按代次自行退出，不再往死 socket 发帧。"""
        self._cancel_heartbeat()
        generation = self._hb_generation
        now0 = time.time()
        self._last_ack_at = now0
        self._hb_interval = float(interval)
        self._last_hb_at = now0   # 新链基线：给 Timer 一个完整周期去发第一次 op1

        def hb():
            if self._stop.is_set() or generation != self._hb_generation:
                return
            renew = True
            try:
                now = time.time()
                # ① 看门狗：连续 N 个心跳周期没收到任何帧 / ACK，主动断开让外层重连。
                # socket 的 90s 读超时只在「一个字节都没有」时触发，且没有明确证据；
                # 这里额外留下一条可查的假死记录。
                if gateway_is_stale(self._last_frame_at, self._last_ack_at, now,
                                    interval, GATEWAY_STALE_FACTOR):
                    flog(f"⚠️ 网关看门狗：{now - max(self._last_frame_at, self._last_ack_at):.0f}s "
                         f"没收到任何帧/ACK，主动断开重连")
                    trace_chain("连接", "看门狗触发：连续无帧/ACK，主动断开重连")
                    try:
                        conn.close()
                    except Exception:
                        pass
                    renew = False
                    return
                # ② 会话到期也由心跳线程兜底：读循环万一卡在 recv 里执行不到检查，
                #    这条独立线程仍能强制断连，让外层重建会话恢复收消息。
                if session_expired(self._session_started_at, now, self._session_max):
                    flog(f"心跳线程：网关会话已存活 {now - self._session_started_at:.0f}s，"
                         f"主动软重连")
                    trace_chain("连接", "心跳线程检测到会话到期，主动断开重建会话")
                    try:
                        conn.close()
                    except Exception:
                        pass
                    renew = False
                    return
                try:
                    conn.send_text(json.dumps({"op": 1, "d": self._seq}))
                    self._last_hb_at = now
                    flog(f"发送心跳(op1) seq={self._seq}")
                except Exception as e:
                    flog(f"发送心跳失败: {e}")
                # ③ 存活存证：群里安静时日志也不空，能区分「进程被冻结」和
                #    「网关还回 ACK 但就是不推消息事件」。
                if now - self._last_proof_at >= GATEWAY_PROOF_SECONDS:
                    self._last_proof_at = now
                    trace_chain("连接", "网关存活存证：心跳正常，最后帧=%.0fs前，"
                                "最后消息事件=%.0fs前" % (
                                    now - self._last_frame_at,
                                    (now - self._last_event_at) if self._last_event_at else -1))
            finally:
                # Timer 是一次性的：hb() 里只要抛一次异常（含日志 / 存证），整条链
                # 就再也不续期。用 finally 保证正常路径一定排下一个 Timer，冻结恢复
                # 后心跳链能自己接上。
                if renew and not self._stop.is_set() \
                        and generation == self._hb_generation:
                    self._hb_timer = threading.Timer(interval, hb)
                    self._hb_timer.daemon = True
                    self._hb_timer.start()

        self._hb_timer = threading.Timer(interval, hb)
        self._hb_timer.daemon = True
        self._hb_timer.start()

    def _kick_heartbeat(self, conn, now):
        """读循环兜底：校验到心跳链超时未发 op1，直接由主线程补发并重建链。

        冻结恢复后 Timer 子线程可能已静默死掉，只有被 socket 事件唤醒的读循环
        还活着；不补发就会一直「READY → 60s socket closed → 重连」循环。
        """
        try:
            conn.send_text(json.dumps({"op": 1, "d": self._seq}))
            self._last_hb_at = now
            flog(f"读循环兜底：心跳链超时未发，主线程补发 op1 seq={self._seq}")
            trace_chain("连接", "心跳链校验：Timer 超时未发 op1，读循环主线程补发并重建心跳链")
        except Exception as e:
            flog(f"读循环兜底补发心跳失败: {e}")
        self._start_heartbeat(conn, self._hb_interval)

    def _apply_idle_timeout(self, conn, interval):
        """动作：把网关 socket 的读超时压到心跳间隔的 GATEWAY_IDLE_FACTOR 倍，让「空闲超时」成为心跳触发点。

        参数：
          conn：当前网关连接（WSConn，内部持有已 TLS 包装的 socket）
          interval：Hello 下发的心跳间隔（秒）
        返回：无。
        副作用：改 socket 读超时；失败只记链路日志、沿用原超时，不影响收发。
        """
        try:
            conn.sock.settimeout(max(5.0, float(interval) * GATEWAY_IDLE_FACTOR))
            flog(f"网关读超时设为 {max(5.0, float(interval) * GATEWAY_IDLE_FACTOR):.1f}s"
                 f"（空闲即由读循环发心跳）")
        except Exception as e:
            flog(f"设置网关读超时失败（沿用原超时）: {e}")

    def _idle_heartbeat(self, conn):
        """动作：读循环空闲超时后补发一次 op1 心跳（不依赖 Timer 子线程）。

        参数：
          conn：当前网关连接
        返回：是否真的发出了心跳（离上次心跳未到 0.75 个周期则只忽略）。
        副作用：向网关发 op1、更新最近心跳时间、写流程日志。前置：Hello 已下发间隔。
        """
        now = time.time()
        interval = float(self._hb_interval or 0.0)
        if interval <= 0:
            return False
        if (now - float(self._last_hb_at or 0.0)) < interval * GATEWAY_HB_MIN_GAP:
            return False    # Timer 链还正常，别重复发
        try:
            conn.send_text(json.dumps({"op": 1, "d": self._seq}))
            self._last_hb_at = now
            flog(f"空闲心跳(op1) seq={self._seq}：由读循环主线程发送")
            return True
        except Exception as e:
            flog(f"空闲心跳发送失败: {e}")
            return False

    def _login(self, conn, token):
        """组合：调度 can_resume → build_resume_payload / _identify 完成本次登录。

        参数：
          conn：当前网关连接
          token：当前 access_token
        返回：无。
        副作用：向网关发 op6 或 op2；清 / 置会话与补发状态；写流程日志与链路日志。
        前置：已收到 op10 Hello 并设好心跳。
        """
        now_wall = time.time()
        if can_resume(self._session_id, self._seq, self._session_ended_at,
                      now_wall, REPLY_RESUME_MAX_SECONDS):
            self._resuming = True
            payload = build_resume_payload(token, self._session_id, self._seq)
            conn.send_text(json.dumps(payload, ensure_ascii=False))
            gap = max(0.0, now_wall - self._session_ended_at)
            flog("已发送 Resume(op6) seq=%s 断线 %.1fs，等待补发遗漏事件"
                 % (self._seq, gap))
            trace_chain("连接", "断线 %.1fs，改用 Resume 补发遗漏事件" % gap)
            return
        if self._session_id or self._session_ended_at:
            gap = max(0.0, now_wall - self._session_ended_at)
            flog("断线 %.1fs 超出 %.0fs 补发窗口，回退全新 Identify"
                 % (gap, REPLY_RESUME_MAX_SECONDS))
        self._resuming = False
        self._session_id = ""
        self._seq = None
        self._identify(conn, token)

    def _replay_expired(self, pkt):
        """动作：补发阶段的事件是否已超时不该回复。

        参数：pkt：网关 dispatch 包（dict）
        返回：bool，True 表示超时、调用方应跳过回复。
        副作用：超时时写一条流程日志与链路日志，不改事件包。
        前置：只在 self._resuming 为真时调用；正常在线消息不受 12 秒闸门影响。
        """
        d = pkt.get("d")
        if not isinstance(d, dict):
            return False
        age = event_age_seconds(d.get("timestamp"), time.time())
        if not replay_is_stale(age, REPLY_RESUME_MAX_SECONDS):
            return False
        flog("补发事件已超时 %.1fs（上限 %.0fs），不回复 t=%s"
             % (age, REPLY_RESUME_MAX_SECONDS, pkt.get("t")))
        trace_chain("收到", "补发事件超时 %.1fs 丢弃 t=%s"
                    % (age, pkt.get("t")))
        return True

    def _identify(self, conn, token):
        payload = {
            "op": 2,
            "d": {
                "token": f"QQBot {token}",
                "intents": self.intents,
                "shard": [0, 1],
                "properties": {
                    "$os": "linux", "$browser": "wm-bot", "$device": "wm-bot",
                },
            },
        }
        conn.send_text(json.dumps(payload, ensure_ascii=False))
        print("[official] 已发送 Identify，等待事件...", file=sys.stderr)
        flog("已发送 Identify，等待事件...")

    # ---- 事件分发 ----
    def _on_event(self, conn, pkt, token):
        t = pkt.get("t")
        d = pkt.get("d", {})
        if not isinstance(d, dict):
            # READY / RESUMED 等事件的 d 可能是空串，别让 sorted(d.keys()) 把连接搞崩
            flog(f"非字典事件 t={t} d={str(d)[:80]!r}（已忽略）")
            return
        # 第一时间记录「服务端收到」信息：本地 monistic 收到时刻 + 服务端事件
        # 时间戳(d.timestamp) + 是否断线补发。响应时间据此算，保证「服务端收到
        # → 我们发出」的真实耗时；补发回来的旧事件也带原始时间戳，不会算成假短值。
        _recv_mono = time.monotonic()
        _recv_wall = time.time()          # 墙钟会随真实时间推进，冻结挂起也照走
        _recv_ts = d.get("timestamp")
        _recv_replay = bool(self._resuming)
        # 被动回复用消息 ID（事件 d.id）。注意：event_id 仅支持特定事件类型，
        # 普通群@/全量群消息/单聊消息事件必须用 msg_id。
        msg_id = d.get("id")
        flog(f"事件分发 t={t} msg_id={msg_id} d_keys={sorted(d.keys())}")
        if t in ("GROUP_AT_MESSAGE_CREATE", "GROUP_MESSAGE_CREATE",
                 "C2C_MESSAGE_CREATE"):
            # 关键分界点：没有这行 = 消息根本没到网关事件流（断线窗口内发出，
            # QQ 不缓存 → 永久丢）；有这行但没有后面的「回复/已发送」= 回复链路卡住。
            life("网关接收", "收到事件", t=t, msg_id=msg_id,
                 补发=_recv_replay)

        # ---- 1<<25 自带的关系 / 主动消息开关事件（无需额外 intents） ----
        if t in ("GROUP_MSG_RECEIVE", "C2C_MSG_RECEIVE"):
            # 官方文档事件体：GROUP 用 group_openid（另有 op_member_openid 操作人）；
            # C2C 用 openid（不是 user_openid！取错会拿不到会话、补推不触发）。
            ch = "group" if t.startswith("GROUP") else "private"
            tid = (d.get("group_openid") if ch == "group" else
                   (d.get("openid") or d.get("user_openid")
                    or (d.get("author") or {}).get("user_openid")))
            flog(f"✅ 主动消息通知已开启 t={t} {ch}={tid} "
                 f"op={d.get('op_member_openid')} event_id={pkt.get('id')}")
            print(f"[official] {t}：{ch} {tid} 已开启主动发言，立刻补推一轮",
                  file=sys.stderr)
            if tid:
                try:
                    import ws_monitor
                    ws_monitor.notify_active_ready(ch, tid)
                except Exception as e:
                    flog(f"通知开关触发补推失败: {e}")
            return
        if t in ("GROUP_MSG_REJECT", "C2C_MSG_REJECT"):
            ch = "group" if t.startswith("GROUP") else "private"
            tid = (d.get("group_openid") if ch == "group" else
                   (d.get("openid") or d.get("user_openid")))
            flog(f"⚠️ 主动消息通知被关闭 t={t} {ch}={tid}（本会话改走随消息附带）")
            print(f"[official] {t}：{ch} {tid} 关闭了主动发言", file=sys.stderr)
            return
        if t in ("GROUP_ADD_ROBOT", "GROUP_DEL_ROBOT", "FRIEND_ADD", "FRIEND_DEL"):
            flog(f"关系变更 t={t} group_openid={d.get('group_openid')} "
                 f"user_openid={d.get('user_openid')} d_keys={sorted(d.keys())}")
            print(f"[official] 收到 {t}（机器人进退群 / 好友变更）", file=sys.stderr)
            return

        if t == "GROUP_AT_MESSAGE_CREATE":
            raw = d.get("content", "")
            text = strip_mention(raw)
            group_openid = d.get("group_openid")
            uo, mo, name = _sender_ids(d.get("author"))
            flog(f"群@消息 group_openid={group_openid} 原始内容={raw!r} 剥离后={text!r}")
            bot_config.echo("[recv] 群@ %s 用户=%s 昵称=%s 原文=%r 剥离=%r"
                            % (group_openid, mo or uo, name or "-", raw, text))
            ctx = {"channel": "group", "group_id": group_openid,
                   # 群 @ 事件：明确对着机器人说的，允许不带 dxx  前缀；
                   # member_openid 记下来，回复时用它 @ 回去、之后的监控推送也 @ 他
                   "at_me": True,
                   "user_id": mo or uo,
                   "member_openid": mo,
                   # 链路日志「收到」层要用的原始内容 / 对方昵称 / 事件类型
                   "raw": raw, "nickname": name, "event": t}
            ctx["recv_monotonic"] = _recv_mono
            ctx["recv_wall"] = _recv_wall
            ctx["event_ts"] = _recv_ts
            ctx["replay"] = _recv_replay
            self._dispatch_reply(token, "group", group_openid, text, ctx, msg_id)
        elif t == "GROUP_MESSAGE_CREATE":
            # 群消息「全量模式」：机器人在 q.qq.com 开了「接收所有消息」后，
            # 群里每条消息（不限于 @机器人）都会推此事件。content 是纯文本，
            # @某人会替换成 "<@openid>" 占位（strip_mention 统一剥掉）。
            raw = d.get("content", "")
            text = strip_mention(raw)
            group_openid = d.get("group_openid")
            uo, mo, name = _sender_ids(d.get("author"))
            flog(f"群消息(全量) group_openid={group_openid} 原始内容={raw!r} 剥离后={text!r}")
            bot_config.echo("[recv] 群 %s 用户=%s 昵称=%s 原文=%r 剥离=%r"
                            % (group_openid, mo or uo, name or "-", raw, text))
            # full_message：这条消息不是专门 @ 机器人的，回复也不要「对着某人引用」，
            # 而是单纯往群里发一条普通消息（不 @ 任何人、不带 msg_id 引用）。
            ctx = {"channel": "group", "group_id": group_openid,
                   "full_message": True,
                   "user_id": mo or uo,
                   "member_openid": mo,
                   "raw": raw, "nickname": name, "event": t}
            ctx["recv_monotonic"] = _recv_mono
            ctx["recv_wall"] = _recv_wall
            ctx["event_ts"] = _recv_ts
            ctx["replay"] = _recv_replay
            # 全量模式下「@机器人 x」也走这个事件：QQ 各版本占位形态不一（<@!id> /
            # <@//id/> / <@//id>（缺结尾斜杠）/ <@id>（无斜杠无叹号），openid 还可能
            # 含连字符。识别成 @机器人 才能走「免前缀 + @ 回对方」，否则会被当闲聊静默
            # —— 用户看到的就是「@ 了没反应」。精确命中（自身 openid / 明文昵称）才清
            # full_message；宽匹配兜底不清除，避免把 @普通成员 误当 @机器人 去 @ 回。
            hit, hit_openid = _mention_hits_bot(d.get("mentions"), self.bot_openid, self.bot_name, self.bot_group_openid)
            if _is_at_bot(raw, self.bot_openid, self.bot_name, self.bot_group_openid) or hit:
                ctx["at_me"] = True
                # 记下群作用域 openid（与 /users/@me 的全局 openid 不同），供精确比对 / @ 回使用
                if hit_openid and not self.bot_openid:
                    self.bot_openid = hit_openid
                    flog(f"记下群作用域 bot_openid={hit_openid!r}（来自 mentions）")
                bot_id = self.bot_openid or ""
                precise = bool(bot_id
                               and re.search(r"<@[^>]*%s[^>]*>" % re.escape(bot_id), raw or ""))
                if precise or _text_mentions_bot(raw, self.bot_name) or hit:
                    ctx.pop("full_message", None)
            else:
                # 兜底：全量模式下，消息里带任意 @ 标记（官方 <@...> 占位符 或 开头明文
                # @昵称），剥掉 @ 后正好是「监控 / 停止监控」这类机器人控制指令，多半就是
                # 「@机器人 监控」之类——宁可误收一条，也不能让用户「@ 了没反应」。
                # 只限监控/停止类控制指令，且【必须有 @ 标记】才点亮，确保群里没人 @
                # 直接发「监控 警报」仍静默、不会被误触发；不清除 full_message（不 @ 回普通人）。
                # 注意：<@...> 占位符各种形态（<@id>/<@!id>/<@//id/>）都算「有 @ 标记」，
                # 之前只认字面 @昵称 导致纯占位符形态漏判，@机器人 监控 直接静默。
                has_at = bool(re.search(r"<@[^>]*>", raw or "")) \
                    or (raw or "").lstrip().startswith(("@", "＠"))
                if has_at:
                    body_after_at = re.sub(
                        r"^\s*(<@[^>]*>\s*|@[^\s＠]{1,32}\s*)", "",
                        (raw or "")).strip()
                    if (body_after_at.startswith(("监控", "monitor", "停止监控",
                                                 "取消监控", "停止", "取消"))
                            or body_after_at in ("监控", "监控全部", "监控所有",
                                                 "停止监控", "取消监控",
                                                 "停止全部监控", "取消全部监控",
                                                 "主推状态")):
                        ctx["at_me"] = True
                        flog(f"兜底点亮 at_me（控制类指令 + 含@）: raw={raw!r} "
                             f"text={text!r} body={body_after_at!r}")
            self._dispatch_reply(token, "group", group_openid, text, ctx, msg_id)
        elif t == "C2C_MESSAGE_CREATE":
            raw = d.get("content", "")
            text = strip_mention(raw)
            openid, _mo, name = _sender_ids(d.get("author"))
            flog(f"单聊消息 user_openid={openid} 原始内容={raw!r} 剥离后={text!r}")
            bot_config.echo("[recv] 单聊 %s 昵称=%s 原文=%r 剥离=%r"
                            % (openid, name or "-", raw, text))
            ctx = {"channel": "private", "group_id": openid,
                   "raw": raw, "nickname": name, "event": t}
            ctx["recv_monotonic"] = _recv_mono
            ctx["recv_wall"] = _recv_wall
            ctx["event_ts"] = _recv_ts
            ctx["replay"] = _recv_replay
            self._dispatch_reply(token, "user", openid, text, ctx, msg_id)
        else:
            flog(f"未处理的事件类型 t={t}（已忽略）")

    def _dispatch_reply(self, token, kind, target_id, text, ctx, msg_id):
        """回复入口：网关循环只负责「登记」，真正的查询/发图交给工作线程。

        每会话单独一条队列 + 一个线程：同一会话仍按顺序一问一答（不会串台、
        不会乱序），不同会话之间并行，谁都别被别人的慢查询或监控推送拖住。
        """
        if not target_id:
            return
        c = ctx or {}
        ctx = c
        # 收到时刻只记 monotonic：响应时间统一按秒算，不受系统时间调整影响，
        # 服务端流程日志与用户端消息显示同一个单位，便于逐条对照。
        c.setdefault("recv_monotonic", time.monotonic())
        # 墙钟兜底：深睡冻结时 monotonic 不推进，只有 time.time() 能把挂起时长算进来
        c.setdefault("recv_wall", time.time())
        # 自检只是「一条真实样本」：打标只用于日志区分，不产生新消息，
        # 所以不会递归触发自己、也不会刷屏。
        tag = ""
        try:
            q = qq_common.strip_query_prefix(text) or text
            if qq_common.is_diagnostic(q):
                tag = "[自检] "
        except Exception:
            tag = ""
        nick = str(c.get("nickname") or "").strip() or "-"
        trace_chain("收到", "%s事件=%s 目标=%s %s msg_id=%s 昵称=%s 剥离后=%r"
                    % (tag, c.get("event") or "-", kind, target_id,
                       msg_id or "-", nick, text),
                    raw=str(c.get("raw", text)))
        # 自己的昵称交给 handler：明文「@昵称」靠它判定（取不到就退回配置/占位符）
        if self.bot_name:
            ctx.setdefault("bot_name", self.bot_name)
        if not self._async_replies:
            self._do_reply(token, kind, target_id, text, ctx, msg_id)
            return
        key = "%s:%s" % (kind, target_id)
        flog(f"用户查询入队 key={key} msg_id={msg_id} 文本={text!r}")
        life("回复", "入队", key=key, msg_id=msg_id)

        def job():
            flog(f"用户查询开始处理 key={key} msg_id={msg_id} 文本={text!r}")
            life("回复", "开始处理", key=key, msg_id=msg_id,
                 tid=threading.current_thread().name)
            try:
                tok = self.token_mgr.get_token()     # 排队久了 token 可能过期，重新取
            except Exception:
                tok = token
            mon = None
            try:
                # 查询期间给推送线程打「让行」标记：推送排队，查询不排队
                import ws_monitor as _mon
                mon = _mon
                mon.query_begin()
            except Exception:
                mon = None
            try:
                self._do_reply(tok, kind, target_id, text, ctx, msg_id)
            finally:
                if mon is not None:
                    try:
                        mon.query_end()
                    except Exception:
                        pass

        self._submit_reply(key, job)

    def _submit_reply(self, key, job):
        with self._reply_qlock:
            q = self._reply_queues.get(key)
            th = self._reply_threads.get(key)
            # 兜底：工作线程如果异常退出（不是正常空闲注销），队列还在但没有消费者，
            # 之后的任务会永远躺在队列里、用户一条回复都收不到。这里发现线程已死
            # 就补一个新消费者接着消费同一个队列（队列里排着的任务不会丢）。
            if q is None or (th is not None and not th.is_alive()):
                if q is None:
                    q = queue.Queue()
                    self._reply_queues[key] = q
                else:
                    flog(f"⚠️ 会话 {key} 的回复线程已退出，重建消费者（队列中 {q.qsize()} 条待处理）")
                th = threading.Thread(target=self._reply_worker, args=(key, q),
                                      daemon=True, name="reply-%s" % key)
                self._reply_threads[key] = th
                th.start()
                life("回复", "线程启动", key=key, tid=th.name,
                     待处理=q.qsize())
        q.put(job)

    def _reply_worker(self, key, q):
        """单会话串行执行；空闲 5 分钟自动退出并注销，避免线程越积越多。

        等待用 1 秒一轮的 get，好处是 bot.stop() 时能立刻退出（不然要等满超时）。
        """
        life("回复", "线程进入", key=key, tid=threading.current_thread().name)
        idle = 0.0
        while not self._stop.is_set():
            try:
                job = q.get(timeout=1.0)
            except queue.Empty:
                idle += 1.0
                if idle >= 300:
                    with self._reply_qlock:
                        if q.empty() and self._reply_queues.get(key) is q:
                            self._reply_queues.pop(key, None)
                            self._reply_threads.pop(key, None)
                            life("回复", "线程退出", key=key, 原因="空闲300秒")
                            return
                    idle = 0.0
                continue
            idle = 0.0
            try:
                job()
            except Exception as e:
                flog(f"用户查询处理异常 key={key}: {e}")
        with self._reply_qlock:
            if self._reply_queues.get(key) is q:
                self._reply_queues.pop(key, None)
            if self._reply_threads.get(key) is threading.current_thread():
                self._reply_threads.pop(key, None)
        life("回复", "线程退出", key=key, 原因="停止信号")

    def _do_reply(self, token, kind, target_id, text, ctx, msg_id):
        if not target_id:
            return
        c = ctx or {}
        recv_monotonic = float(c.get("recv_monotonic") or time.monotonic())
        # 响应时间基准：服务端事件时间戳优先（服务端收到 → 我们发出，断线补发也
        # 按原始时间戳算对），本地 monistic 收到时刻兜底。与流程日志同源，便于对照。
        elapsed, latency_note, _lat_src = compute_reply_latency(
            c, time.monotonic(), time.time())
        client_elapsed = elapsed
        # 只有网关事件登记过收到时刻（本地/服务端时间戳/墙钟）才回显耗时；测试 / 内部
        # 直接调用没这字段，不凭空造秒数，也不改变它们既有的回复内容。
        has_clock = ("recv_monotonic" in c or c.get("event_ts") is not None
                     or c.get("recv_wall") is not None)
        if not has_clock:
            latency_note = ""
            client_elapsed = None
        # 扣掉文本发送预留，剩下的才是卡片图上传能用的预算（按入口已耗时算，
        # 冻结久了就跳过传图直发文本，符合「先让用户拿到内容」）。
        upload_budget = REPLY_SLA_SECONDS - elapsed - REPLY_TEXT_RESERVE_SECONDS
        flog("开始回复 已耗时 %.2fs 上传预算 %.2fs" % (elapsed, upload_budget))

        lat_src = _lat_src

        # 服务端运行日志：写一条真实开始时刻 + 逐阶段耗时，事后能还原「时间
        # 花在哪」，而不是只留一个「收到→发出」的端到端总秒数（用户端注记仍
        # 按那个总秒数算，两条口径互不干扰）。
        reply_start_wall = time.time()
        reply_start_mono = time.monotonic()
        last_stage_mono = reply_start_mono
        start_clock = format_wall_clock(reply_start_wall)
        recv_clock = format_wall_clock(float(c.get("recv_wall") or reply_start_wall))
        life("回复", "回复开始", msg_id=msg_id,
             收到时刻=recv_clock, 开始时刻=start_clock,
             服务端时间戳=str(c.get("event_ts") or "-").replace(" ", "_"),
             排队秒=round(elapsed, 2), SLA秒=REPLY_SLA_SECONDS,
             文本预留秒=REPLY_TEXT_RESERVE_SECONDS,
             上传预算秒=round(upload_budget, 2))

        def stage(name, **kv):
            """动作：写一条回复阶段日志，记录真实时刻、距开始秒、本阶段耗时秒。

            参数：name 阶段常量名；kv 该阶段的附加证据字段。返回：无。
            副作用：追加一行流程日志，并推进本条回复的上次阶段时刻。
            """
            nonlocal last_stage_mono
            now_mono = time.monotonic()
            life("回复", "阶段", 阶段=name, 时刻=format_wall_clock(),
                 距开始秒=round(now_mono - reply_start_mono, 2),
                 阶段耗时秒=round(now_mono - last_stage_mono, 2), **kv)
            last_stage_mono = now_mono

        def refresh_latency():
            """动作：在【真正发出前一刻】重算响应时间注记。

            入口那次只用于上传预算；handler 查询、卡片渲染、素材上传、以及手机
            被 Doze 冻结挂起的时间都发生在入口之后。若注记沿用入口值，就会出现
            「08:14:54 收到 → 08:16:41 才发出（107 秒）却显示 0.0 秒」。这里用
            同一份 ctx 按当前时刻重算，保证用户端秒数 = 服务端收到 → 实际发出。
            副作用：刷新 elapsed / latency_note / client_elapsed / lat_src。
            """
            nonlocal elapsed, latency_note, client_elapsed, lat_src
            if not has_clock:
                return
            elapsed, latency_note, lat_src = compute_reply_latency(
                c, time.monotonic(), time.time())
            client_elapsed = elapsed
        trace_tag = ""
        try:
            q = qq_common.strip_query_prefix(text) or text
            if qq_common.is_diagnostic(q):
                trace_tag = "[自检] "
        except Exception:
            trace_tag = ""
        flog(f"进入回复分发 kind={kind} target_id={target_id} msg_id={msg_id} 文本={text!r}")
        try:
            reply = self.handler(text, ctx)
        except Exception as e:
            reply = f"⚠️ 处理出错：{e}"
            flog(f"handler 抛出异常: {e}")
        stage("handler查询完成")
        if not reply:
            flog("handler 返回空（闲聊未带 dxx  前缀 / 白名单外群静默），不回复")
            life("回复", "静默", kind=kind, target_id=target_id, msg_id=msg_id)
            bot_config.echo("[silent] %s %s 文本=%r 没命中指令或群不在白名单，不回复"
                            % (kind, target_id, text))
            # 有「收到」没「组装」时，这条能证明事件确实到了，只是被判定静默。
            trace_chain("静默", "事件已收到但 handler 返回空：%s %s 文本=%r "
                        "（白名单外 / 未命中指令 / 判定闲聊）"
                        % (kind, target_id, text))
            return
        # 全量群消息（没 @ 机器人）：优先【不带 msg_id】发一条普通群消息，
        # 不 @ 任何人、也不显示「引用某条消息」；@ 消息才走被动引用回复。
        # 两条通道互为兜底：主动没权限 / 被动窗口被拒时自动换另一条再试。
        # 想让全量消息也走被动，把 data/config.txt 的 WM_FULLMSG_ACTIVE 设为 0。
        active_first = (bool((ctx or {}).get("full_message"))
                        and (os.environ.get("WM_FULLMSG_ACTIVE") or "1").strip().lower()
                        not in ("0", "false", "no", "off", "none"))
        skip = object()          # 哨兵：区分「不重试」和「回退到不带 msg_id 的主动通道」
        if msg_id and active_first:
            mid_try, mid_fallback = None, msg_id     # 主动优先，失败回退被动
        elif msg_id:
            mid_try, mid_fallback = msg_id, None     # 被动优先，失败回退主动
        else:
            mid_try, mid_fallback = None, skip       # 没有 msg_id 就只发一次

        def _can_retry():
            return mid_fallback is not skip and mid_fallback != mid_try

        def _retry_note(info):
            way = "主动" if mid_try is None else "被动"
            back = "被动" if mid_fallback else "主动"
            flog(f"{way}发送失败({info})，改走{back}通道重试")

        def _send_text(content):
            ok, info = send_message(token, self.appid, self.api_base,
                                    kind, target_id, content, mid_try)
            if not ok and _can_retry():
                _retry_note(info)
                ok, info = send_message(token, self.appid, self.api_base,
                                        kind, target_id, content, mid_fallback)
            return ok, info

        def _send_images(png_list, content=None):
            res = self._reply_images(token, kind, target_id, png_list, mid_try,
                                     content=content)
            if not bool(res) and _can_retry():
                flog("发图失败，换另一条消息通道重试")
                res = self._reply_images(token, kind, target_id, png_list,
                                         mid_fallback, content=content)
            return res

        # 卡片 PNG + 可复制的 /w 指令字符串
        pngs = list(getattr(reply, "pngs", None) or [])
        if upload_budget <= 0:
            flog("回复预算已耗尽，跳过卡片图上传，直发完整文本")
            pngs = []
        tail = str(getattr(reply, "tail", "") or "").strip()
        # 这条消息 @ 了机器人 → 回复也 @ 回去（与 dxx  指令同一套处理，只多这一行）
        at_tag = reply_at_tag(ctx, kind)
        if (ctx or {}).get("at_me") and not at_tag:
            # 排查用：@ 了机器人却没生成 @ 回标签，说明事件里 member_openid/user_id 都是空。
            flog(f"⚠️ @ 了机器人但拿不到 @ 回标签（member_openid/user_id 均空）: "
                 f"{kind} {target_id}")
        nick = str((ctx or {}).get("nickname") or "").strip() or "-"
        composed = ("@%s %s" % (nick, str(reply))) if at_tag else str(reply)
        trace_chain("组装", "%s准备发送 昵称=%s at_tag=%r 回复类型=%s"
                    % (trace_tag, nick, at_tag, type(reply).__name__),
                    raw=composed)

        # ① 默认 Markdown 消息（msg_type=2）：图片 + 图下两条 /w（图里已有正文，不重复）
        #    config.txt: WM_QQ_MARKDOWN = native；设为 0 可关。
        #    发送失败自动回退下面的富媒体图文混排 / 纯文本。
        if (qq_markdown is not None and qq_markdown.enabled()
                and upload_budget > 0):
            # 注记在「发出前一刻」重算，把查询/渲染/冻结等待都算进响应时间
            refresh_latency()
            # 捕获组装完成、尚未交给客户端渲染的 markdown 原文，供「已发送」层落盘
            built = {}

            def _capture_mk(mode, md):
                built["mode"] = mode
                built["md"] = md

            ok_md, info_md, md_mode = qq_markdown.send_reply(
                token, self.appid, self.api_base, kind, target_id, reply,
                msg_id=mid_try, pngs=pngs, tail=tail, post=_api_post,
                at_tag=at_tag, on_built=_capture_mk,
                latency_note=latency_note, budget_seconds=upload_budget)
            # 图片没上传成功时换 msg_id 重试毫无意义（还是没图），直接回退发图通道
            no_image = str(info_md).startswith(qq_markdown.NO_IMAGE)
            no_budget = str(info_md).startswith(qq_markdown.NO_BUDGET)
            # 预算已尽时换 msg_id 重跑只会秒回 NO_BUDGET，白耗几秒还挤压
            # 排队中的下一条；只有「素材拿不到」这类与预算无关的失败才值得换通道。
            if not ok_md and _can_retry() and not no_image and not no_budget:
                flog(f"markdown 首选通道失败({info_md})，换另一条消息通道重试")
                # 重试按「收到时刻」重算剩余预算，不能又给一轮完整预算；
                # 注记同步重算，用户端秒数才对得上这一次实际发出的时刻。
                retry_budget = max(
                    0.0, REPLY_SLA_SECONDS - REPLY_TEXT_RESERVE_SECONDS
                    - (time.monotonic() - recv_monotonic))
                refresh_latency()          # 重试这一刻又过了几秒，注记/日志同步重算
                ok_md, info_md, md_mode = qq_markdown.send_reply(
                    token, self.appid, self.api_base, kind, target_id, reply,
                    msg_id=mid_fallback, pngs=pngs, tail=tail, post=_api_post,
                    at_tag=at_tag, on_built=_capture_mk,
                    latency_note=latency_note, budget_seconds=retry_budget)
            stage("Markdown通道结束", 结果=("成功" if ok_md else "失败"))
            if ok_md:
                print(f"[official] 已回复 Markdown（{md_mode}）{kind} {target_id}",
                      file=sys.stderr)
                flog(f"发送 Markdown 成功: {kind} {target_id} 模式={md_mode}")
                log_reply_latency(elapsed, "Markdown(%s)" % md_mode,
                                  client_elapsed, lat_src)
                life("回复", "已发送", 通道="Markdown", 模式=md_mode,
                     msg_id=msg_id, 耗时秒=round(elapsed, 1), 基准=lat_src,
                     开始时刻=start_clock)
                trace_chain("已发送", "%s方式=Markdown(msg_type=2,%s) 目标=%s %s 模式=%s"
                            % (trace_tag, built.get("mode", md_mode), kind,
                               target_id, md_mode),
                            raw=_mk_raw(built.get("md", {})))
                return
            flog(f"Markdown 发送失败({info_md})，回退富媒体/文本通道")
            # 上传预算用尽就别再走富媒体（又一轮三步 HTTP），直接发完整文本。
            if no_budget:
                pngs = []
                flog("回复预算用尽，跳过富媒体上传，直发完整文本")
            # 没图属于「通道拿不到素材」，不是业务发送失败：即便调试时关了
            # WM_QQ_MD_FALLBACK，也要让富媒体把卡片图发出去。
            if not qq_markdown.fallback_enabled() and not no_image and not no_budget:
                flog(f"⚠️ 回复未送达（Markdown 失败且已关闭回退）: {kind} {target_id} msg_id={msg_id}")
                return

        # ② 默认并进【同一条】图文混排消息（msg_type=7 + content）
        # 富媒体回退通道也要带响应时间：混排 content 末尾追加，纯图则让 content
        # 至少带这一行，保证「指令式 / @ 指令」每条回复用户端都看得到秒数。
        refresh_latency()              # 富媒体通道发出前一刻重算
        mix_tail = None
        if pngs and mixed_message_enabled() and (tail or latency_note):
            mix_tail = (tail + latency_note) if tail else latency_note.strip()
        img_result = _send_images(pngs, content=mix_tail) if pngs else None
        sent_img = bool(img_result)
        mixed = bool(getattr(img_result, "mixed", False))
        if sent_img:
            way = ("单条图文混排（含 /w 指令）" if (mixed and tail)
                   else "单条图文混排" if mixed else "纯图")
            print(f"[official] 已回复图片 {kind} {target_id}"
                  f"（{len(pngs)} 张，{way}）", file=sys.stderr)
            flog(f"发送图片成功: {kind} {target_id} 张数={len(pngs)} {way}")
            log_reply_latency(elapsed, "富媒体(msg_type=7)",
                              client_elapsed, lat_src)
            life("回复", "已发送", 通道="富媒体", msg_id=msg_id,
                 耗时秒=round(elapsed, 1), 基准=lat_src,
                 开始时刻=start_clock)
            if (tail or latency_note) and not mixed:
                # 混排被关掉 / 不被服务端支持：单独补一条文本，/w 指令不能丢，
                # 响应时间也并进这一条里发，不额外多一条消息。
                text_tail = ((tail + latency_note) if tail
                             else latency_note.strip())
                ok2, info2 = _send_text(text_tail)
                if ok2:
                    flog(f"图片后 /w 字符串补发成功: {kind} {target_id}")
                else:
                    print(f"[official] 图片后字符串发送失败: {info2}",
                          file=sys.stderr)
                    flog(f"图片后字符串发送失败: {info2}")
            trace_chain("已发送", "%s方式=富媒体(msg_type=7) 目标=%s %s 张数=%d %s"
                        % (trace_tag, kind, target_id, len(pngs), way),
                        raw=mix_tail if mix_tail is not None else "(纯图，无文字)")
            return
        # 图片没发成：退回完整文本；tail（/w 指令）并回正文一起发，不能丢
        refresh_latency()              # 文本通道发出前一刻重算
        text_out = str(reply) + latency_note
        if tail:
            text_out = (text_out + "\n\n" + tail) if text_out.strip() else tail
        flog(f"handler 返回回复（前80字）: {text_out[:80]!r}")
        ok, info = _send_text(text_out)
        stage("文本通道结束", 结果=("成功" if ok else "失败"))
        if not ok:
            print(f"[official] 发送失败: {info}", file=sys.stderr)
            # 明确标记「用户没收到」：QQ 侧频控/权限/网络全失败时用户看不到任何东西，
            # 只能靠这行日志定位（含 msg_id，可对着用户反馈的时间点排查）。
            flog(f"⚠️ 回复未送达（文字通道也失败）: {kind} {target_id} msg_id={msg_id} 原因={info}")
        else:
            print(f"[official] 已回复 {kind} {target_id}", file=sys.stderr)
            flog(f"发送成功: {kind} {target_id}")
            log_reply_latency(elapsed, "文本(msg_type=0)",
                              client_elapsed, lat_src)
            life("回复", "已发送", 通道="文本", msg_id=msg_id,
                 耗时秒=round(elapsed, 1), 基准=lat_src,
                 开始时刻=start_clock)
            trace_chain("已发送", "%s方式=文本(msg_type=0) 目标=%s %s"
                        % (trace_tag, kind, target_id), raw=text_out)

    def _reply_images(self, token, kind, target_id, pngs, msg_id, content=None):
        """逐张上传 + 发送；content 非空时并进【最后一张】图片消息做图文混排。

        官方富媒体 msg_type=7 + content 只对图片生效，客户端把图与文字放在同一条
        消息里，因此「行情卡片 + /w 指令」只占一条。返回 _ImageSendResult；
        混排请求若被服务端拒绝（如 22006），用同一个 file_info 重发纯图，并让
        上层单独补发 tail 文本，/w 指令绝不丢。
        """
        try:
            token = self.token_mgr.get_token()
        except Exception as e:
            flog(f"发图取 token 失败: {e}")
            return _ImageSendResult(False)
        items = list(pngs[:4])
        if not items:
            return _ImageSendResult(False)
        use_mixed = bool(content)
        last = len(items) - 1
        for i, png in enumerate(items):
            info, err = upload_image(token, self.appid, self.api_base,
                                     kind, target_id, png,
                                     file_name=f"card{i + 1}.png")
            if err:
                print(f"[official] 图片上传失败: {err}", file=sys.stderr)
                flog(f"图片上传失败: {err}")
                return _ImageSendResult(False)
            tail_here = content if (use_mixed and i == last) else None
            ok, resp = send_image(token, self.appid, self.api_base,
                                  kind, target_id, info, msg_id,
                                  content=tail_here)
            if not ok and tail_here:
                # 服务端不支持 / 拒绝图文混排：同一 file_info 改发纯图，
                # tail 交给上层用文本消息补发
                print(f"[official] 图文混排不支持，回退两条消息: {resp}",
                      file=sys.stderr)
                flog(f"图文混排被拒({resp})，改发纯图 + 单独文本")
                use_mixed = False
                ok, resp = send_image(token, self.appid, self.api_base,
                                      kind, target_id, info, msg_id)
            if not ok:
                print(f"[official] 图片发送失败: {resp}", file=sys.stderr)
                flog(f"图片发送失败: {resp}")
                return _ImageSendResult(False)
        return _ImageSendResult(True, mixed=use_mixed)


def main():
    bot_config.apply()    # 读同目录 data/config.txt；直接运行本文件时也生效
    ca = bot_config.ensure_ssl_ca()
    if ca:
        print(f"[ssl] 已启用 CA 根证书：{ca}", file=sys.stderr)
    wm.LOG_HOOK = flog    # 把缓存判定 / 刷新耗时 / 失败原因记进 bot_flow.log（项目外层 logs/）
    wm.reset_all_locks()   # 清掉上次可能残留的后台刷新锁
    appid = os.environ.get("WM_QQ_APPID")
    secret = os.environ.get("WM_QQ_SECRET")
    if not appid or not secret:
        print("[official] 缺少 WM_QQ_APPID / WM_QQ_SECRET。"
              "请把同目录 config.txt 模板复制到 data/config.txt 并填入凭证"
              "（到 https://q.qq.com 申请）。",
              file=sys.stderr)
        sys.exit(2)
    api_base = os.environ.get("WM_QQ_API_BASE", DEFAULT_API_BASE)
    try:
        intents = int(os.environ.get("WM_QQ_INTENTS", DEFAULT_INTENTS))
    except ValueError:
        intents = DEFAULT_INTENTS
    groups_file = os.environ.get("WM_QQ_GROUPS_FILE",
                                 str(qq_common.DEFAULT_GROUPS_FILE))
    # 群胡萝卜余额表：白名单内的群再按余额开关服务（充值后即时生效，无需重启）
    credit_file = os.environ.get("WM_QQ_CREDIT_FILE",
                                 str(qq_common.DEFAULT_CREDIT_FILE))
    allowed = qq_common.load_allowed_groups(groups_file)
    allow_all = bot_config.flag("WM_QQ_ALLOW_ALL_GROUPS")
    base_handler = qq_common.make_handler(allowed, allow_all=allow_all,
                                         groups_file=groups_file,
                                         credit_file=credit_file)
    # 全量群消息下任意一条消息都能作为「监控内容被动捎带」的窗口，
    # 不必非等有人发查询指令（白名单外依然严格静默）。
    handler = qq_common.make_monitor_aware_handler(base_handler)

    import ws_monitor
    # 第四参 at_user：监控推送时 @ 发起监控的人（ws_monitor 用 _sender_takes_at()
    # 探测本回调是否收这个参数；不收则推送全程不 @ 人 —— 之前只写 3 参就是这样漏的）。
    ws_monitor.set_sender(
        lambda kind, tid, text, at_user=None:
        bot.send_active(kind, tid, text, at_user=at_user))
    # 恢复上次的去重记录：重启后只要内容没变，就不再重发首轮监控（防刷屏 / 重复）
    ws_monitor.restore_last_sent()
    # 恢复主推基线：停机期间新出现的警报要能被识别成「新增」并补推；
    # 只恢复内存基线，不落盘任何「已推送」状态，所以不会把现状整份重发。
    saved_p = ws_monitor.restore_seen_priority()
    if saved_p:
        print(f"[official] 已恢复 {saved_p} 个会话的主推基线"
              "（停机期间新增的警报会补推）", file=sys.stderr)
    # 先恢复聊天指令保存的开关（「活动=开启」等），再按配置补自动注册；
    # 两者都只合并栏目，不覆盖对方 / 用户手动开的监控范围。
    saved_n = ws_monitor.load_switches()
    if saved_n:
        print(f"[official] 已恢复 {saved_n} 个会话保存的主推开关"
              "（发「主推状态」可查看）", file=sys.stderr)
    # 恢复裂缝类栏目的过滤条件（「监控 裂缝后纪中断」等），与开关各自独立存盘
    saved_f = ws_monitor.load_filters()
    if saved_f:
        print(f"[official] 已恢复 {saved_f} 个会话的裂缝过滤条件", file=sys.stderr)
    # 恢复「监控是谁开的」：官方主动消息不能 @ 人，这里只保留记录（换到 OneBot 时立刻生效）
    saved_a = ws_monitor.load_at_users()
    if saved_a:
        print(f"[official] 已恢复 {saved_a} 个会话的监控发起人", file=sys.stderr)
    # 恢复成员级订阅：群里「停止监控」只撤自己，「停止全部监控」才清全群
    saved_s = ws_monitor.load_subs()
    if saved_s:
        print(f"[official] 已恢复 {saved_s} 个会话的成员订阅", file=sys.stderr)
    # 可选：对白名单群自动注册「警报 / 活动」主推（默认关，见 WS_AUTO_PRIORITY）
    auto_n = ws_monitor.auto_start_priority(allowed if not allow_all else ())
    if auto_n:
        print(f"[official] WS_AUTO_PRIORITY 已开启：{auto_n} 个白名单群自动主推 "
              f"{ws_monitor.priority_types()}（新条目即时推送）", file=sys.stderr)
    # 遗物 / 掉落索引：后台预抓一次（首次约 30 秒），之后查询只读本地索引秒回
    drops.ensure_async()

    bot = OfficialBot(appid, secret, handler, api_base=api_base, intents=intents)
    print(f"[official] 官方 QQ 机器人启动，appid={appid}，intents={intents}",
          file=sys.stderr)
    if allow_all:
        print("[official] ⚠️ WM_QQ_ALLOW_ALL_GROUPS 已设：监控【所有群】（调试用，"
              "正式运行请勿开启）", file=sys.stderr)
    elif allowed:
        print(f"[official] 群白名单已加载 {len(allowed)} 个：{sorted(allowed)}",
              file=sys.stderr)
    else:
        print("[official] 群白名单为空（未配置）：默认不监控任何群。"
              f"请在 {groups_file} 每行写入一个 group_openid。", file=sys.stderr)
    print("[official] 群里直接发「WM <物品名>」/「ZK <武器名>」即可查询"
          "（开了全量消息可免 @，否则请 @机器人）；「帮助」看全部指令。", file=sys.stderr)
    print("[official] 两个开关都在【群资料页 → 机器人设置】按群单独开："
          "「机器人可获取的群聊消息范围 = 获取群内全部消息」(免@) / "
          "「机器人主动在群聊内发言」(定时监控推送)。intents=1<<25 无需改动。",
          file=sys.stderr)
    flog("=" * 40)
    flog(f"bot 启动 appid={appid} intents={intents} allow_all={allow_all}")
    flog(f"白名单文件={groups_file} 生效群数={len(allowed)} groups={sorted(allowed)}")
    credit_map = qq_common.load_group_credit(credit_file)
    credit_off = sorted(g for g in credit_map
                        if not qq_common.group_credit_allows(credit_map, g))
    flog(f"余额文件={credit_file} 记录群数={len(credit_map)} 余额关闭中={credit_off}")
    flog("事件支持: GROUP_AT_MESSAGE_CREATE / GROUP_MESSAGE_CREATE(全量) / "
         "C2C_MESSAGE_CREATE / *_MSG_RECEIVE|REJECT / 进退群与好友事件")
    # 存活存证：APP 只看这个文件的 mtime —— 超过阈值没更新说明 Termux 被冻住，
    # 由 APP 亮屏/拉起 Termux；bot 自己冻住时连定时线程都跑不动，只能交给外部进程判。
    flog(f"存活存证文件={alive_file_path()} 间隔={ALIVE_HEARTBEAT_SECONDS}s（供 APP 巡查）")
    start_alive_heartbeat()
    bot.run_forever()


if __name__ == "__main__":
    main()
