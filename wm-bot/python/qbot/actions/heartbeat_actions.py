"""存活存证、自唤醒与「看护配置」发布（动作层）。

手机深度休眠会把 Termux 与 APP 一起冻住，bot 自己既发不出救援、也跑不动定时逻辑；
反过来让运行在另一进程的 APP 来判：bot 每 ALIVE_HEARTBEAT_SECONDS 秒往存活日记里追加一行，
APP 只看文件 mtime —— 超时没更新就是「bot 没被调度」，由 APP 按看护配置调用接口把它唤醒。
双保险的另一半在 bot 自己：只要抢到一次调度，就主动调 APP 的 WAKE/UNLOCK 接口把自己解冻。

内容来源：2026-11-21 重构时从 qq_official.py 原样搬移，行为不变；
2026-11-22 增补追加式存活日记、通用接口调用与看护配置发布（原覆盖式心跳保留不动）。
"""

import json
import os
import socket
import threading
import time

from ..common import log_store

# 【设计依据，改前必读】2026-11-30 由 10 秒上调到 20 秒省电：真正写日记的是
# self_wake_flow.SELF_WAKE_INTERVAL_SECONDS（同值），降到 20 秒一行减少写盘与唤醒次数。
# 本常量同时是 SELF_WAKE_ESCALATE_AFTER_SECONDS 的基准（+7），两处必须同值，
# 否则升级链复查会落在「上一行刚写、下一行没写」的边界上误判停摆。
ALIVE_HEARTBEAT_SECONDS = 20
# 公网连通性探测（动作层依赖）：连公网 DNS 的 TCP 端口，通=真有网、不通=设备断网。
# 【设计依据，改前必读】自唤醒亮屏解锁只对「进程被 ColorOS 冻结、但 WiFi 还在」有效；
# 设备真断网时亮屏救不回网络，纯耗电。连 223.5.5.5:53（阿里公共 DNS，TCP 可达即外网通），
# 不依赖 DNS 解析、不访问任何业务接口（不受同域名 3~5 秒节流约束）。超时短、失败返回 False。
NET_PROBE_HOST = "223.5.5.5"
NET_PROBE_PORT = 53
NET_PROBE_TIMEOUT_SECONDS = 3


ALIVE_FILE_KEY = "WM_QQ_ALIVE_FILE"


ALIVE_FILE_NAME = "bot_alive.txt"


ALIVE_COMMAND = "ALIVE"


ALIVE_HOST = "127.0.0.1"


ALIVE_PORT = 9877


ALIVE_TIMEOUT_SECONDS = 2


# 存活日记最多保留的行数：20 秒一行，240 行约 80 分钟，超出从头裁掉，文件恒定几 KB。
ALIVE_DIARY_MAX_LINES = 240


# 自唤醒要调的 APP 接口名，按顺序发：先亮屏、再上滑解锁。
# 【设计依据，改前必读】这是 2026-11-22 实测的唯一有效组合，别替换：
# - 只 WAKE：屏幕亮但停在锁屏，ColorOS 不放行调度，Termux 照冻、会话仍 60 秒断；
# - LAUNCH：Android 10+ 禁止后台启动 Activity（ok=false），且 App 侧 11-23 已彻底移除该接口；
# - ssh/入站 TCP 包：只能叫醒几秒，没人持续发包立刻冻回去；
# - PARTIAL_WAKE_LOCK：不亮屏不解锁，照冻；
# - 无障碍没有「解锁」全局动作（只有 KEY LOCK 锁屏），上滑手势是唯一解锁手段。
# 核心规则：ColorOS 只在设备处于「解锁态」时才给 Termux 调度。
SELF_WAKE_COMMANDS = ("WAKE", "UNLOCK")


# 看护配置目录：与日志目录同级（<项目父目录>/wake），APP 侧只认这一处。
WAKE_CONFIG_DIR_NAME = "wake"


# 看护配置文件名：一个服务一份，APP 扫目录里全部 *.json。
WAKE_CONFIG_FILE_NAME = "qqbot.json"


# APP 判定「日记多少秒没更新就算 bot 停摆」：心跳 20 秒一行，45 秒 = 漏两拍余量。
# 【设计依据，改前必读】2026-11-30 由 30 秒上调到 45 秒：bot 侧心跳写入周期同步放宽到 20 秒
# （见 self_wake_flow.SELF_WAKE_INTERVAL_SECONDS），30 秒只剩一行余量，网络抖动时 APP 会误判停摆、
# 白白亮屏。45 秒仍比 bot 侧 90 秒断联阈值敏感，完全冻结时的救援速度只慢 15 秒，可接受。
# 注意：APP 实际读 qqbot.json 里的 stale_seconds（本值经 publish_wake_config 写入），
# 已存在的文件保留手改值，改本常量不会覆盖旧文件，需同步改手机上的 qqbot.json。
ALIVE_STALE_SECONDS = 45


# 两次自唤醒之间最小间隔：避免掉线重连阶段每 20 秒把屏幕点亮一次。
# 120 秒与 bot 侧自唤醒冷却同值，两层共用这个节奏；调短会频繁解锁手机，调长会拉慢救援。
SELF_WAKE_COOLDOWN_SECONDS = 120


# 方法二（第二条线）配置名：方法一「只亮屏解锁」救不回来时，APP 自己升级到这份配置。
# 【设计依据，改前必读】方法一只能让冻结的 Termux 重新拿到调度，救不了「进程已被系统回收 /
# 会话彻底断开」这类情况；方法二用「点图标把 Termux 顶成概览焦点卡片 → 甩掉这张卡片（进程随之
# 结束）→ 再点图标重新拉起」实现真正的重启。2026-11-24 真机验证：甩完 ssh 立刻 refused、
# 存活日记 pid 变化且 seq 从 1 重数、自启脚本四条全成功。
# 这份配置自身 enabled=false：只作升级目标，不参与独立扫描，避免同一时刻两套动作互相踩。
SELF_WAKE_ESCALATE_TO = "qqbot_deep"


# 方法一跑完等多少秒再上方法二：期间 APP 每秒复查存活日记，一旦恢复就收手、不做多余点击。
# 【设计依据，改前必读】必须大于心跳写入周期，否则复查正好落在「上一行刚写、下一行还没写」的
# 边界上：测得心跳是每 ALIVE_HEARTBEAT_SECONDS（20 秒）一行，若这里也取 20 秒，就可能把「下一拍
# 马上要写」误判成「还没恢复」，白白升级到方法二、把 Termux 杀掉重开一次。
# 取「周期 + 7 秒」：既跨过整个写入周期，又给恢复留出余量（实测 WAKE+UNLOCK 后 3~8 秒接上心跳）。
# 改心跳周期时这里自动跟着走，不用手改数字。
SELF_WAKE_ESCALATE_AFTER_SECONDS = ALIVE_HEARTBEAT_SECONDS + 7


def alive_file_path():
    """存活存证文件路径：缺省放日志目录（与 bot_flow.log 同级，APP 读同一路径）。

    参数：无。返回：绝对路径。
    副作用：无。环境变量 WM_QQ_ALIVE_FILE 可覆盖（换设备/换目录时不用改代码）；
    覆盖值为空串时按缺省处理，避免启动脚本写了空变量导致写到当前目录。
    """
    override = os.environ.get(ALIVE_FILE_KEY, "").strip()
    if override:
        return override
    return os.path.join(log_store.LOG_DIR, ALIVE_FILE_NAME)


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
              所以本函数不写日志——否则 APP 一没起，20 秒一条会把 bot_flow.log 刷爆。
    """
    try:
        with socket.create_connection((ALIVE_HOST, ALIVE_PORT),
                                      timeout=ALIVE_TIMEOUT_SECONDS) as sock:
            seq = int(time.time() * 1000)
            sock.sendall(("%d %s\n" % (seq, ALIVE_COMMAND)).encode())
            sock.recv(128)
        return True
    except Exception:
        return False


def start_alive_heartbeat(interval_seconds=ALIVE_HEARTBEAT_SECONDS):
    """动作：起一条 daemon 线程，按间隔反复写存活存证。

    参数：interval_seconds —— 间隔秒，缺省 ALIVE_HEARTBEAT_SECONDS（20 秒）。
    返回：已启动的线程对象。
    副作用：常驻线程，随进程退出；写盘失败只吞异常，不写日志、不影响消息主链路。
    前置条件：进程启动时调用一次即可——重复调用会起多条线程同时写同一文件。
    """
    def _loop():
        while True:
            write_alive_heartbeat()
            # 11-21 隔离：APP 侧自动看门狗已拆除，notify_app_alive() 发过去只回 ok、无动作。
            # 函数本体保留作接口；恢复条件=APP 重新启用基于 ALIVE 的自动判挂处置时，取消下面注释。
            # notify_app_alive()
            time.sleep(interval_seconds)

    thread = threading.Thread(target=_loop, name="alive-heartbeat", daemon=True)
    thread.start()
    return thread


def append_alive_diary(sequence, now=None):
    """动作：往存活日记追加一行（时间 + 单调序号 + pid），超出行数上限裁掉最旧的。

    参数：sequence —— 严格递增的轮次序号（同一个循环里每轮 +1，用于事后判断有没有漏跑）；
          now —— 墙钟秒，缺省取当前时刻。
    返回：日记文件路径；写失败返回空串（调用方不需要处理失败）。
    副作用：读旧内容 → 追加 → 超 ALIVE_DIARY_MAX_LINES 行则只留最新的一段 → 整文件覆盖写，
            因此文件恒定几十行到 240 行，不会无限增长；任何异常都吞掉，心跳失败不能影响消息主链路。
    前置条件：任意线程可调用；与覆盖式 write_alive_heartbeat 不能同时跑（两者写同一个文件）。
    """
    path = alive_file_path()
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        stamp = time.strftime("%Y-%m-%d %H:%M:%S",
                             time.localtime(time.time() if now is None else now))
        line = "%s | ALIVE | seq=%d pid=%d\n" % (stamp, int(sequence), os.getpid())
        lines = []
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
        lines.append(line)
        if len(lines) > ALIVE_DIARY_MAX_LINES:
            lines = lines[-ALIVE_DIARY_MAX_LINES:]
        with open(path, "w", encoding="utf-8") as f:
            f.writelines(lines)
            f.flush()
        return path
    except Exception:
        return ""


def send_app_command(command_text):
    """动作：向本机 APP 的指令端口发一行指令，并读一次回执（通用接口调用，不认具体命令）。

    参数：command_text —— APP 认识的接口名，如 "WAKE" / "UNLOCK"（不带序号，本函数自己加）。
    返回：(是否成功, 回执文本)；连不上返回 (False, "connect_fail ...")。
    副作用：一次本机回环连接（127.0.0.1，不受同域名节流限制），读一次回执即断开。
    前置条件：APP 的 9877 只在无障碍服务连上后才监听；连不上不算异常，由调用方决定怎么记。
    """
    try:
        with socket.create_connection((ALIVE_HOST, ALIVE_PORT),
                                      timeout=ALIVE_TIMEOUT_SECONDS) as sock:
            seq = int(time.time() * 1000)
            sock.sendall(("%d %s\n" % (seq, command_text)).encode())
            reply = sock.recv(256).decode("utf-8", "replace").strip()
        return (reply.split(" ")[0].upper() == "OK"), reply
    except Exception as e:
        return False, "connect_fail %s" % (e,)


def public_network_reachable():
    """动作：探测设备公网是否可达，供自唤醒判断「亮屏有没有用」。

    参数：无。
    返回：True 表示外网 TCP 可达（WiFi 正常，问题多半是进程被冻结，亮屏有意义）；
          False 表示真断网（亮屏救不回网络，应跳过，避免每轮白点亮一次屏幕）。
    副作用：一次到公网 DNS 的短连接（非业务域名，不受同域名节流约束），无写盘、无日志。
    前置条件：任意线程可调用；任何异常（超时/无路由/被拒）都按 False 处理，绝不外抛影响主链路。
    """
    try:
        with socket.create_connection((NET_PROBE_HOST, NET_PROBE_PORT),
                                      timeout=NET_PROBE_TIMEOUT_SECONDS):
            return True
    except Exception:
        return False


def wake_config_dir():
    """看护配置目录：<项目父目录>/wake（与 logs 并列，便于人工改配置时一眼找到）。

    参数：无。返回：绝对路径（不保证存在）。
    副作用：无。环境变量 WM_WAKE_CONFIG_DIR 可覆盖，空串按缺省处理。
    """
    override = os.environ.get("WM_WAKE_CONFIG_DIR", "").strip()
    if override:
        return override
    project_parent = os.path.dirname(os.path.dirname(log_store.LOG_DIR))
    return os.path.join(project_parent, WAKE_CONFIG_DIR_NAME)


def wake_config_enabled():
    """读看护配置里的 enabled 开关，作为 bot 侧自唤醒的总闸。

    【设计依据，改前必读】开关放在 qqbot.json 里而不是代码里，是为了让
    「暂时不需要唤醒服务」时只改一个文件、两层（APP 兜底 + bot 自唤醒）同时停，
    不用改代码、不用重新打包、不用重启进程——APP 侧每轮扫描本来就认这个标志，
    bot 侧每轮自唤醒前也来读一次，下一轮（约 20 秒）生效。
    文件不存在 / 读坏 / 没写 enabled 时按 True 处理（缺省参与看护）。
    """
    path = os.path.join(wake_config_dir(), WAKE_CONFIG_FILE_NAME)
    try:
        with open(path, "r", encoding="utf-8") as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            return bool(loaded.get("enabled", True))
    except (OSError, ValueError):
        pass
    return True


def publish_wake_config(name="qqbot", enabled=True):
    """动作：把本服务的看护配置写到 APP 扫描的目录，供 APP 判断 bot 是否停摆并唤醒。

    参数：name —— 服务标识（写进配置，APP 日志里用它区分多个被看护对象）；
          enabled —— 该目标是否参与看护。
    返回：配置文件路径；写失败返回空串。
    副作用：建目录；文件不存在则整套写入；已存在则只补缺失字段并把 alive_file 对齐
            当前存活日记路径，其它字段（阈值 / 冷却 / 接口名 / 开关）保留手改值，
            避免每次重启把调好的参数冲掉。
    前置条件：APP 需具备读取该目录的存储权限，否则它只能看到「读不到配置」。
    """
    path = os.path.join(wake_config_dir(), WAKE_CONFIG_FILE_NAME)
    defaults = {
        "name": name,
        "enabled": bool(enabled),
        "alive_file": alive_file_path(),
        "stale_seconds": ALIVE_STALE_SECONDS,
        "cooldown_seconds": SELF_WAKE_COOLDOWN_SECONDS,
        "commands": list(SELF_WAKE_COMMANDS),
        # 两条线：方法一（上面的 WAKE/UNLOCK）无效满 escalate_after_seconds 秒，
        # APP 自动升级到方法二配置（当前值 ≈ 心跳周期 + 7 秒）。
        # 缺这两个字段时旧文件也能被补齐，不会因为「文件早就存在」而丢掉第二条线。
        "escalate_to": SELF_WAKE_ESCALATE_TO,
        "escalate_after_seconds": SELF_WAKE_ESCALATE_AFTER_SECONDS,
    }
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        current = {}
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    current = loaded
            except Exception:
                current = {}
        merged = dict(defaults)
        merged.update(current)
        merged["alive_file"] = defaults["alive_file"]   # 路径跟着实际情况走，其余保留手改
        with open(path, "w", encoding="utf-8") as f:
            json.dump(merged, f, ensure_ascii=False, indent=2)
            f.write("\n")
        return path
    except Exception:
        return ""

