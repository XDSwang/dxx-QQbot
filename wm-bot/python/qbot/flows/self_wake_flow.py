"""自唤醒组合层：bot 自己写存活日记，并在连接不健康时调 APP 接口把自己解冻。

背景：手机锁屏后 ColorOS 会冻结整个 Termux 进程组，连网关心跳都发不出去，网关
60 秒收不到 op1 就关连接。只要 bot 还能抢到哪怕一次调度，就主动让 APP 亮屏解锁，
把设备拉回 interactive 态，Termux 随之恢复调度——这就是「自己唤醒自己」。

顺序与条件（每轮）：
1. 先 append_alive_diary 追加一行存活日记（严格递增序号），APP 侧靠文件 mtime 判 bot 有没有被调度；
2. 再调 health_probe() 拿 (是否健康, 说明)，健康就直接进入下一轮，绝不去点屏幕；
3. 不健康时先探公网：真断网就跳过本轮（亮屏救不回网络，纯耗电），只有外网可达才继续；
4. 满足上一步且距上次唤醒超过 SELF_WAKE_COOLDOWN_SECONDS，才按 SELF_WAKE_COMMANDS
   的顺序依次调 APP 接口（先 WAKE 亮屏、再 UNLOCK 上滑解锁）——只亮屏会停在锁屏，等于没解冻。
"""

import threading
import time

from ..actions import heartbeat_actions, log_actions

# 【设计依据，改前必读】2026-11-30 由 10 秒上调到 20 秒省电：这是存活日记写入 + 自唤醒巡检
# 的周期，与 heartbeat_actions.ALIVE_HEARTBEAT_SECONDS 同值。APP 侧 stale_seconds 已同步到 45 秒
# （= 两拍余量）；单独改本值不改那个会误报停摆。
SELF_WAKE_INTERVAL_SECONDS = 20


# 多久没收到网关任何帧 / 心跳 ACK 就算「不健康」。
# 【设计依据，改前必读】90 秒 ≈ 两拍心跳（间隔 41.25s），是有意放宽的，别调小：
# - 普通网络抖动的空窗只有 5~20 秒（日志多次实测 5.3/5.4s），抖一下就亮屏解锁手机，一天几十次没人受得了；
# - 90 秒内的断联只安静重连、不碰屏幕；超过才判定「不对劲」出手；
# - bot 被完全冻结的场景轮不到这层（自己发现自己不了），由 APP 侧看日记停更 45 秒兜底（ALIVE_STALE_SECONDS）。
# 三层分工：抖动几秒→都不动；活着但断联 90s+ 且外网可达→bot 自己解锁；完全冻住→APP 45 秒兜底。
SELF_WAKE_UNHEALTHY_SECONDS = 90


# 启动宽限：刚起来的头 30 秒还没连上属于正常，别每重启一次就解一次锁。
SELF_WAKE_STARTUP_GRACE_SECONDS = 30


SELF_WAKE_COOLDOWN_SECONDS = heartbeat_actions.SELF_WAKE_COOLDOWN_SECONDS


SELF_WAKE_COMMANDS = heartbeat_actions.SELF_WAKE_COMMANDS


def run_self_wake_cycle(sequence, health_probe, last_wake_at, now=None):
    """组合：写一轮存活日记 → 问连接健康度 → 不健康且过冷却就调 APP 接口唤醒。

    参数：sequence —— 本轮序号（每轮 +1，写进日记供事后判定有没有漏跑）；
          health_probe —— 无参可调用对象，返回 (是否健康, 说明)；
          last_wake_at —— 上次真正发出唤醒的墙钟秒，0 表示还没唤醒过；
          now —— 墙钟秒，缺省取当前时刻。
    返回：(本轮的 last_wake_at, 本轮说明)；说明为空串表示这一轮什么都没做。
    副作用：写存活日记文件；可能建立若干次本机回环连接；唤醒时写一条流程日志。
    前置条件：health_probe 不得抛异常（抛了由本函数的调用方兜住，本轮唤醒会被跳过）。
    """
    now = time.time() if now is None else now
    heartbeat_actions.append_alive_diary(sequence, now)
    # 总闸：qqbot.json 里 enabled=false 时两层唤醒一起停（日记照写，
    # 这样改回 true 恢复时 APP 侧立刻有新鲜 mtime 可判，不会误报停摆）。
    if not heartbeat_actions.wake_config_enabled():
        return last_wake_at, ""
    healthy, reason = health_probe()
    if healthy:
        return last_wake_at, ""
    if now - float(last_wake_at or 0.0) < SELF_WAKE_COOLDOWN_SECONDS:
        return last_wake_at, ""
    # 断网门禁：真断网时亮屏+解锁救不回网络，只会白白点亮屏幕耗电。
    # 这里已经过健康判定和冷却，只在「真的准备唤醒了」才探一次公网（3 秒超时，非业务接口不受节流）。
    # 探不通则跳过本轮、不更新 last_wake_at，网络恢复后下一轮会立即补上唤醒。
    if not heartbeat_actions.public_network_reachable():
        note = "自唤醒 seq=%d 断网跳过（外网不可达）原因=%s" % (int(sequence), reason)
        log_actions.flog(note)
        return last_wake_at, note
    results = []
    for command in SELF_WAKE_COMMANDS:
        ok, reply = heartbeat_actions.send_app_command(command)
        results.append("%s=%s" % (command, "ok" if ok else "fail"))
        if not ok:
            break
    note = "自唤醒 seq=%d 接口=%s 原因=%s" % (int(sequence), " ".join(results), reason)
    log_actions.flog(note)
    return now, note


def start_self_wake_loop(health_probe, interval_seconds=SELF_WAKE_INTERVAL_SECONDS):
    """组合：起一条 daemon 线程，按间隔反复跑 run_self_wake_cycle。

    参数：health_probe —— 无参可调用对象，返回 (是否健康, 说明)；
          interval_seconds —— 间隔秒，缺省 SELF_WAKE_INTERVAL_SECONDS（20 秒）。
    返回：已启动的线程对象。
    副作用：常驻线程随进程退出；单轮异常只吞掉并继续下一轮（否则一次探测失败会把整条保活链带走）。
    前置条件：进程启动时调用一次即可；重复调用会起多条线程写同一个日记文件。
    """
    def _loop():
        sequence = 0
        last_wake_at = 0.0
        while True:
            sequence += 1
            try:
                last_wake_at, _ = run_self_wake_cycle(sequence, health_probe, last_wake_at)
            except Exception:
                pass
            time.sleep(interval_seconds)

    thread = threading.Thread(target=_loop, name="self-wake", daemon=True)
    thread.start()
    return thread
