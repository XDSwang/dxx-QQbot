#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""rescue_line.py — 断线救援专线（11-20 从 qq_official.py 隔离出来的独立一条线）。

隔离背景（用户 11-20 拍板）：WAKE/UNLOCK 亮屏自救已证明救不活被 ColorOS cgroup
冻结的 QQ 网关进程——会话恢复总在救援指令之后、之后仍 101 秒一断。故整条救援线
从主服务里独立出来，RESCUE_ENABLED 默认关（断线不再起救援线程）。本文件整体即为
"隔离出去的救援线"：以后确认完全不需要，直接删除本文件（连同 test_rescue_line.py）
即可，qq_official.py 的正常服务一行都不用改。

对外接口（qq_official.py 只用这两个）：
  - rescue_is_enabled() —— 总闸开关，断线时据此决定是否启动救援线程；
  - rescue_then_offline_notice(bot, session_started_at, gap, appid, secret, api_base)
    —— 后台线程入口，做亮屏/解锁自救，不主动发群。
其余函数（send_rescue_once / request_screen_rescue / verify_rescue_result /
rescue_and_verify）只在本模块内部与测试中使用。

依赖方向（单向、不循环）：本模块 import 标准库 time/socket 与 config；日志 flog/life
由主模块经 bind_logger() 注入（不 import qq_official，避免循环依赖）。参数进返回值出，
不读写主模块状态。
"""
import time
import socket

import config as bot_config

# 由 qq_official 启动时注入的日志能力（本模块不 import 主模块，避免循环依赖）。
# bind_logger 之前默认空实现，保证单测不注入时也不报错。
def _noop_flog(msg, now=None):
    pass


def _noop_life(thread, event, **kv):
    pass


flog = _noop_flog
life = _noop_life


def bind_logger(log_fn, life_fn):
    """动作：把主模块的流程日志能力注入本救援线（启动时调用一次）。

    参数：log_fn —— 主模块的 flog(msg, now=None)；life_fn —— 主模块的 life(thread, event, **kv)。
    返回：无。副作用：替换本模块级 flog/life 引用，使救援日志写进同一个 bot_flow.log。
    """
    global flog, life
    flog = log_fn
    life = life_fn


# ---------------- 断线救援常量（整块搬自 qq_official.py，供本专线独占） ----------------
# 目标端就是本机 127.0.0.1（自有接口，不受同域名 3~5s 节流限制）；端口与 bleadv 的亮屏服务对齐。
# 历史：11-17 实机 tap=false 曾注销点击、只发 WAKE；11-19 翻案——真因是无障碍服务被切屏销毁后
#       不重连、TCP 处理器攥着失效实例（v35 已修）；服务在线时 CLICK/SWIPE 实测 ok=true，故恢复手势。
RESCUE_HOST = "127.0.0.1"
RESCUE_PORT = 9877
# 第一条亮屏、第二条上滑解锁；两条各用独立连接（服务端每连接一线程）。
# 11-19 v36 起第二条改发 UNLOCK（不带坐标）：APP 自己按屏幕宽高比例上滑，换设备通用。
# 历史 SWIPE 绝对坐标 "SWIPE 540 1800 540 600 400" 仅本机有效，保留备查不再使用。
# 11-23 移除 LAUNCH（拉起 Termux）接口：App 侧已彻底删除该指令，补发统一用 UNLOCK 上滑解锁。
RESCUE_COMMAND = "WAKE"
RESCUE_UNLOCK_COMMAND = "UNLOCK"
RESCUE_UNLOCK_DELAY_SECONDS = 0.3
RESCUE_TIMEOUT_SECONDS = 2
RESCUE_MIN_GAP_SECONDS = 60
RESCUE_FLAG = "WM_QQ_RESCUE"
# 11-20 用户拍板「隔离断线救援」：WAKE/UNLOCK 亮屏自救已证明救不活被冻结的进程
# （恢复总在救援指令之后、会话仍 101 秒一断），故总开关默认关——断线时不再启动
# rescue_then_offline_notice 线程。代码与细分开关全保留，改回 True 即恢复原行为。
# 注意：只关救援动作，不影响主服务的断线事实日志与 _last_gap_seconds（指令回复的连接状态说明要用）。
RESCUE_ENABLED = False
# 救援后复查：发一次亮屏后等 N 秒看本次会话有没有再断，判定写日志供次日判读（默认开）
# 沿革：11-18 用 10 秒、11-19 用 15 秒、11-20 一度改 90 秒（想覆盖 60~101 秒会话周期避免
# 误判「稳住」），用户 11-20 再拍板改回 15 秒——靠多轮复查 + 150 秒总超时兜底，而非单轮长窗口。
RESCUE_VERIFY_DELAY_SECONDS = 15
RESCUE_VERIFY_FLAG = "WM_QQ_RESCUE_VERIFY"
# 复查判未稳住后补发的等待：0=立即补发，节奏由上面的复查间隔控制
RESCUE_RELAY_WAIT_SECONDS = 0
# 从首发亮屏起累计超过该秒数仍不稳 → 写「救援不行」日志（确认救不活）。15 秒复查可跑多轮。
RESCUE_MAX_SECONDS = 150

# 断线救援的节流时间戳：只挡连续断线时的重复触发，不参与消息主链路
_rescue_last_at = [0.0]
# 断线救援补发循环的运行标志：防多个断线事件并发起多个循环狂点（用户选"补发至稳住"）
_rescue_loop_running = [False]


def rescue_is_enabled():
    """判定：断线时是否启动亮屏/解锁救援线程（总开关，供调用点与测试读取）。

    参数：无。
    返回：bool——RESCUE_ENABLED 为真才启动；11-20 起默认 False（隔离救援）。
    副作用：无（纯读取常量）。细分开关 RESCUE_FLAG / RESCUE_VERIFY_FLAG 仍在各动作内部，
            本函数只管「要不要起线程」这一层总闸，不改它们的语义。
    """
    return bool(RESCUE_ENABLED)


def send_rescue_once(gap_seconds, unlock_command=None):
    """动作：向本机亮屏 App 依次发亮屏、第二条解锁/兜底指令，不做节流判断。

    参数：
      gap_seconds —— 本次会话建立前实测的断线空窗秒数（只用于日志）。
      unlock_command —— 第二条指令，None=RESCUE_UNLOCK_COMMAND(上滑UNLOCK)；传其它值须为 App 仍支持的指令。
    返回：True 表示亮屏指令已送达本机端口；False 表示连接失败。
    副作用：向 127.0.0.1:9877 先发 WAKE 点亮、等 RESCUE_UNLOCK_DELAY_SECONDS 秒再发第二条
            （缺省 UNLOCK 上滑；两条各用独立连接，服务端每连接一线程）、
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
    """
    if not bot_config.flag(RESCUE_VERIFY_FLAG, True):
        return None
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
    """组合：首发亮屏+上滑解锁→每RESCUE_VERIFY_DELAY_SECONDS秒复查→未稳住则补发上滑解锁，累计RESCUE_MAX_SECONDS秒仍不行写失败日志。

    调 send_rescue_once（首发与补发均为 UNLOCK 上滑解锁）+ verify_rescue_result
    （每轮阻塞 RESCUE_VERIFY_DELAY_SECONDS 秒）。判定权在 verify_rescue_result，本函数按判定决定是否补发。

    参数：
      bot_client —— QQ 网关客户端实例，供复查读取会话状态；
      session_started_at —— 发救援时本次会话的建立时刻，作为首轮复查基线；
      gap_seconds —— 触发救援的断线空窗秒数，只用于日志。
    返回：need_notice（bool）——是否需要发群；隔离后调用方已不用该返回值，保留供判读/测试。
    副作用：调 request_screen_rescue + send_rescue_once（本机 TCP）、verify_rescue_result、
          超时写「救援不行」日志；整体在 daemon 后台线程运行。
    防重入：_rescue_loop_running 置位；finally 兜底清零。
    退出条件：稳住 / 复查异常 / 救援总开关 WM_QQ_RESCUE 关闭 / 补发指令连接失败 / 累计150秒仍不行。
    """
    if _rescue_loop_running[0]:
        flog("断线救援循环跳过（已有循环在运行）")
        return False
    _rescue_loop_running[0] = True
    try:
        if not request_screen_rescue(gap_seconds):
            return True
        started_at = time.time()
        baseline = session_started_at
        relay_round = 0
        while True:
            relapsed = verify_rescue_result(bot_client, baseline, gap_seconds)
            if relapsed is not True:
                stable = (relapsed is False)
                life("断线救援", "救援循环结束", 轮次=relay_round,
                     判定=("稳住" if stable else "复查异常停止"))
                return not stable
            if not bot_config.flag(RESCUE_FLAG, True):
                life("断线救援", "救援循环结束", 轮次=relay_round, 判定="救援开关关闭停止")
                return True
            elapsed = time.time() - started_at
            if elapsed >= RESCUE_MAX_SECONDS:
                life("断线救援", "救援不行", 轮次=relay_round,
                     判定=("超过%d秒仍未稳住" % RESCUE_MAX_SECONDS), 持续秒=round(elapsed, 1),
                     触发空窗秒=round(gap_seconds, 1))
                return True
            fresh_started = getattr(bot_client, "_session_started_at", 0.0)
            if fresh_started > baseline + 0.5:
                baseline = fresh_started
            time.sleep(RESCUE_RELAY_WAIT_SECONDS)
            ok = send_rescue_once(gap_seconds, unlock_command=RESCUE_UNLOCK_COMMAND)
            relay_round += 1
            life("断线救援", "救援补发", 轮次=relay_round,
                 判定=("已发送" if ok else "连接失败停止"), 触发空窗秒=round(gap_seconds, 1),
                 方式="UNLOCK上滑解锁")
            if not ok:
                return True
    finally:
        _rescue_loop_running[0] = False


def rescue_then_offline_notice(bot_client, session_started_at, gap_seconds,
                               appid, secret, api_base):
    """后台线程入口：断线重连后只做亮屏/解锁自救，不主动发群（状态挂指令回复）。

    参数：
      bot_client —— QQ 网关客户端实例，供救援复查读取会话状态；
      session_started_at —— 发救援时本次会话的建立时刻，作为复查基线；
      gap_seconds —— 触发救援的断线空窗秒数（只用于日志）；
      appid / secret / api_base —— 保留参数兼容调用点，当前不使用（播报已撤销）。
    返回：无。副作用：调 rescue_and_verify（阻塞最多约 150 秒，须在 daemon 线程内），
          异常只记日志、不抛回网关读循环。
    """
    try:
        flog("断线处置开始 gap=%.1fs（仅自救不主动发群，状态挂在指令回复上）" % gap_seconds)
        rescue_and_verify(bot_client, session_started_at, gap_seconds)
    except Exception as exc:
        flog("断线自救异常 %s: %s" % (type(exc).__name__, exc))
