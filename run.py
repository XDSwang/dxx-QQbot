#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""run.py — 公共仓库根目录唯一运行入口（统一 RUN）。

服务端只跑这一条：python run.py

公共仓库是本体：代码 + services.json 服务清单，能放任意服务端跑。
数据后端（现在是 GitHub 私有仓库文件，代替数据库；以后可换数据库 / 第三方接口）
由根目录 update.cfg 优先配置，不进 git。

启动顺序：读 update.cfg → 装配数据后端 → 启动先同步代码（无 .git 时自举）
→ 必要时自动重启 RUN → 按 services.json 逐个拉起服务 → 每 10 秒查信号。
一次 git pull 是整仓库的，但只停 / 迁 / 启【被触发的那个服务】；
指纹、备份、进程按服务隔离，单实例锁全局一份。
"""
import atexit
import hashlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import updater

HERE = Path(__file__).resolve().parent          # 仓库根（公共仓库本体）
CFG_FILE = HERE / "update.cfg"
SERVICES_FILE = HERE / "services.json"
# 日志清理每天只做一次：这里记「上次清理的日期」，跨天才会再跑（run.py 重启读回同一份，不会重复清）
LOG_CLEAN_DAY_FILE = HERE / "data" / "log_clean_day.txt"
LOG_CLEAN_CHECK_EVERY = 30       # 每 30 轮（默认 10 秒/轮 ≈ 5 分钟）看一次是否跨天

# 广播功能（更新前后通知授权群）由 _broadcast_update 懒导入 wm-bot 的 qq_official；
# 这里提前把子目录放进 sys.path，使 supervisor 进程也能 import，而无需在启动时
# 拉起整个机器人模块栈。
sys.path.insert(0, str(HERE / "wm-bot" / "python"))

# 没传 svc 的调用（离线测试 / 单服务旧调用）仍落在 wm-bot 上
BOT_DATA_DIR = HERE / "wm-bot" / "python" / "data"
BOT_CONFIG = BOT_DATA_DIR / "config.txt"
DEFAULT_RUNTIME_FILES = (
    "ws_switches.json", "ws_filters.json", "ws_at_users.json",
    "ws_subs.json",
)
# 注意：ws_last_sent.json（按栏目去重记录）【不能】进同步列表。
# 它是每台设备的本地运行态（bot 每次成功推送后落盘、重启后恢复），
# 含时间戳、每次推送都会变；一旦被 updater 推上私有库，私有库数据指纹随之
# 变化，run.py 每轮轮询发现「数据更新」就停服重启 bot，并把私有库那份空/旧的
# 覆盖回本地 → 去重记录被清空 → 静态内容（如虚空商人）被当成「从没发过」反复重发。
# 同理 ws_seen_priority.json（主推基线）也属本地态，暂保留同步但需注意同样风险。
# 运行记录类（纯文本、条目可增删）：本地优先，同时备份到私有库 data/ 下，本地丢了能恢复。
DEFAULT_RUNTIME_TEXT_FILES = ("groups.txt",)

DEFAULTS = {
    "UPDATER_BACKEND": "local",
    # 纯 GIT 后端：私有库里「所有服务数据」的根目录（由 update.cfg 选 backend=git 启用）
    "UPDATER_GIT_PATH": "services",
    "UPDATER_LOCAL_DIR": str(HERE / "remote"),
    "UPDATER_GITHUB_REPO": "",
    "UPDATER_GITHUB_TOKEN": "",
    "UPDATER_GITHUB_PATH": "services",
    "UPDATER_GITHUB_BRANCH": "main",
    "UPDATER_GITHUB_API": updater.GITHUB_API,
    # 故障转移：主库 3 轮失败后自动切 Gitee，全失败报「数据拉取异常」
    "UPDATER_FAILOVER": "1",
    "UPDATER_GITEE_REPO": "",
    "UPDATER_GITEE_TOKEN": "",
    "UPDATER_GITEE_PATH": "services",
    "UPDATER_GITEE_BRANCH": "main",
    "UPDATER_GITEE_API": updater.GITEE_API,
    # 仓库地址一律由本机 update.cfg 提供，公开代码里不写死账号 / 仓库名
    "UPDATER_CODE_REPO": "",
    "UPDATER_CODE_REPO_BACKUP": "",
    "UPDATER_CODE_BRANCH": "main",
    "UPDATER_SYNC_ON_START": "1",
    "SERVICES_ENABLED": "",
    # 判断恒为 GIT 双源拷贝，不依赖任何发布标记文件
    # 两个私有库的 GIT 拷贝地址（SSH 不需要 token）；由 update.cfg 填自己的仓库
    "UPDATER_DATA_REPO": "",
    "UPDATER_DATA_REPO_BACKUP": "",
    "UPDATER_DATA_BRANCH": "main",
    # 同一套代码、不同授权的多台服务端各配一个，数据目录就不会撞在一起
    "UPDATER_DATA_NAMESPACE": "",
    "UPDATER_INSTANCE_ID": "default",
    "UPDATER_POLL_SECONDS": "10",
    "UPDATER_GIT_PULL": "1",
    # 私有库数据 / 配置拉取总开关：0=本地模式（信号源不 fetch、私有配置不热更、不写 error）；
    # 与 UPDATER_GIT_PULL（公共库代码）对称，填回 1 即恢复。默认 1 保持既有行为。
    "UPDATER_PRIVATE_PULL": "1",
    # 本地领先码云时自动上推（双向同步的「推」那一侧）；分叉 / 工作区脏时不推
    "UPDATER_CODE_PUSH": "1",
    "UPDATER_CONFIG_MERGE": "structure",
    # 方案 A：按公共模板对账后，只有出现新字段才把结构回写私有库（避免每轮空提交）
    "UPDATER_PUSH_CONFIG": "1",
    # 每 10 秒检测私有库 config 是否被账号本人改过，改过就按模板迁移并热重载
    "UPDATER_SYNC_PRIVATE_CONFIG": "1",
    "UPDATER_PUSH_RUNTIME": "1",
}

STOP_WAIT_SECONDS = 3       # 规范 1.2 单次等待缺省 3 秒
GIT_TIMEOUT_SECONDS = updater.GIT_SYNC_TIMEOUT
MAX_CRASH_RESTART = 3       # 规范 1.1 静默重试最多 3 次
FAILED_RETRY_SECONDS = 300          # 失败版本重新给机会的时间窗口
FAILED_MAX_ROUNDS = 3               # 一个窗口内最多 3 轮，守住规范 1.1
FAILED_LONG_PAUSE_SECONDS = 3600    # 3 轮全失败后的长退避，不无限静默轰炸
CRASH_WINDOW_SECONDS = 3600         # 崩溃重启预算的时间窗口
CODE_CHECK_EVERY = 1                # 公共库版本检查每轮都做：push 后一个轮询周期即发现
# 通知看门狗独立轮询间隔：主循环每轮要做公共库/私有库网络 git 检查，周期可能长达数分钟，
# 通知不能挂在那条链上，所以单独起线程按固定间隔看标记。
NOTIFY_POLL_SECONDS = 10
SELF_FILES = (HERE / "run.py", HERE / "updater.py", HERE / "services.json")


def _off(value):
    return str(value or "").strip().lower() in ("0", "false", "no", "off")


def code_pull_enabled(cfg):
    """公共库代码拉取是否启用（UPDATER_GIT_PULL）。

    参数：cfg —— load_cfg 读出的配置字典。
    返回：False 表示本地模式，git_pull / 启动同步 / code_signals 探头全部跳过；
    True 表示仍按远程代码同步运行。私有库数据 / 配置同步与此无关，恒照常。
    副作用：无（纯读配置）。
    """
    return not _off(cfg.get("UPDATER_GIT_PULL", "1"))


def private_pull_enabled(cfg):
    """私有库数据 / 配置拉取是否启用（UPDATER_PRIVATE_PULL）。

    参数：cfg —— load_cfg 读出的配置字典。
    返回：False 表示本地模式，私有库信号源不 fetch、私有配置不热更、不写 error；
    True 表示仍按远程私有库同步运行。与公共库代码拉取开关相互独立。
    副作用：无（纯读配置）。
    """
    return not _off(cfg.get("UPDATER_PRIVATE_PULL", "1"))


def load_cfg(path=None):
    """读根目录优先配置 update.cfg；注释行与「名称 = 值」，缺的项用缺省补齐。"""
    cfg = dict(DEFAULTS)
    p = Path(path) if path else CFG_FILE
    if not p.exists():
        updater.elog("缺少根目录 update.cfg", "照 update.cfg.example 填好数据后端后再启动")
        return cfg
    for line in p.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            cfg[k.strip()] = v.strip()
    return cfg


class Service(object):
    """services.json 里的一项；路径一律相对仓库根，解析成绝对路径。"""

    def __init__(self, raw, root):
        self.name = str(raw["name"])
        self.entry = str(raw["entry"])
        self.cwd = Path(root) / str(raw.get("cwd") or ".")
        self.data_dir = Path(root) / str(raw["data_dir"])
        self.config_file = self.data_dir / str(raw.get("config_file") or "config.txt")
        self.runtime_files = tuple(raw.get("runtime_files") or ())
        # 显式写 [] 表示「这类不做备份」，不能用 or 兜底（空列表会被误当未配置）
        self.runtime_text_files = tuple(
            raw["runtime_text_files"] if "runtime_text_files" in raw
            else DEFAULT_RUNTIME_TEXT_FILES)
        self.remote_path = str(raw.get("remote_path") or self.name)


def load_services(path=None):
    """读公共仓库本体的服务清单；以后加服务只改这个文件，不动 run.py。"""
    p = Path(path) if path else SERVICES_FILE
    if not p.exists():
        raise RuntimeError("缺少服务清单 services.json（应随公共仓库代码一起同步）")
    data = json.loads(p.read_text(encoding="utf-8"))
    items = data.get("services") or []
    if not items:
        raise RuntimeError("services.json 里没有任何服务")
    out = [Service(x, HERE) for x in items]
    names = [s.name for s in out]
    if len(set(names)) != len(names):
        raise RuntimeError("services.json 里有重名服务")
    for s in out:
        if "/" in s.name or "\\" in s.name or s.name in (".", ".."):
            raise RuntimeError("服务名不能带路径分隔符: %s" % s.name)
    return out


def enabled_services(services, cfg):
    """同一份公共仓库能放任意服务端跑，各自用自己 update.cfg 的白名单。"""
    raw = (cfg.get("SERVICES_ENABLED") or "").strip()
    if not raw:
        return services
    want = {x.strip() for x in raw.split(",") if x.strip()}
    unknown = want - {s.name for s in services}
    if unknown:
        raise RuntimeError("SERVICES_ENABLED 里有清单中不存在的服务: %s"
                           % ",".join(sorted(unknown)))
    return [s for s in services if s.name in want]


def _pid_alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except Exception:
        return False


_LOCK_HANDLE = None


def _lock_fd(f):
    """OS 级非阻塞文件锁：进程被杀 / 手机重启由系统自动释放，pid 复用不会误判。

    返回 False 表示文件系统不支持文件锁（手机共享存储 FUSE 常见），调用方降级为无锁，
    不能因此拒绝启动；返回 True 表示已拿到锁。
    """
    if os.name == "nt":
        import msvcrt
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            if e.errno not in updater.LOCK_UNSUPPORTED_ERRNOS:
                raise
            updater.elog("文件系统不支持文件锁",
                         "errno=%s，单实例锁降级为无锁" % e.errno)
            return False
    return True


def acquire_lock():
    """单实例锁：靠 OS 文件锁判定，残留锁不算有效凭证（规范 1.5）。

    旧版只写 pid，手机重启后 pid 被别的进程复用会误拒启动；现在锁由系统持有，
    进程一退出就自动释放，锁文件本身保留作握手载体、每次启动覆盖内容。
    """
    global _LOCK_HANDLE
    if _LOCK_HANDLE is not None:
        updater.elog("已有统一 RUN 在运行",
                     "本进程已持有实例锁；不要开第二个 run.py")
        return False
    updater.STATE_DIR.mkdir(parents=True, exist_ok=True)
    updater.LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    f = open(str(updater.LOCK_FILE), "a+b")
    try:
        f.seek(0, os.SEEK_END)
        if f.tell() == 0:
            f.write(b"0")
            f.flush()
        f.seek(0)
        lock_held = _lock_fd(f)
    except Exception as e:
        f.close()
        updater.elog("已有统一 RUN 在运行",
                     "文件锁被占用：%s；不要开第二个 run.py" % e)
        return False
    if lock_held is False:
        f.close()
        return True          # 降级：无锁继续，异常日志已在 _lock_fd 记下
    f.seek(0)
    f.truncate()
    f.write(str(os.getpid()).encode("ascii"))
    f.flush()
    _LOCK_HANDLE = f
    atexit.register(release_lock)
    return True


def release_lock():
    """只释放 OS 锁；文件保留，避免「删文件 + 另一个进程等锁」的竞态。"""
    global _LOCK_HANDLE
    f = _LOCK_HANDLE
    _LOCK_HANDLE = None
    if f is not None:
        try:
            f.close()
        except Exception as e:
            updater.elog("释放实例锁失败", str(e))


def kill_stale_service_processes(services):
    """拉服务前清掉上次遗留的同名服务进程，保证每个服务只有一个实例在收发。

    run.py 被强杀时 atexit 不执行、BotProcess.stop() 也没走，它 Popen 出来的
    qq_bot.py 会变成 PPID=1 的孤儿继续跑；单实例锁只锁 run.py 自己，锁不住子进程。
    于是每重启一次就多一个 qq_bot.py，同一个 @ 被多个实例各回一条 → 群里重复刷屏。
    这里在拿到实例锁之后、本次 start() 之前，按 entry 脚本名匹配并 SIGTERM 掉
    上次遗留的同名进程；本次子进程还没 Popen，不会被误杀。

    参数：services —— 本次要拉起的服务列表（只取 s.entry 的脚本名做匹配）。
    返回：无。副作用：向匹配到的残留进程发 SIGTERM、写流程日志；匹配/信号失败只记日志，
          不阻断本次启动。
    """
    scripts = {os.path.basename(s.entry) for s in services if getattr(s, "entry", "")}
    if not scripts:
        return
    my_pid = os.getpid()
    parent = os.getppid()
    try:
        out = subprocess.check_output(
            ["ps", "-eo", "pid,ppid,args"], stderr=subprocess.STDOUT,
            text=True, timeout=10)
    except Exception as e:
        updater.elog("清理残留服务进程失败：无法列出进程，跳过", str(e))
        return
    killed = 0
    for line in out.splitlines()[1:]:
        parts = line.strip().split(None, 2)
        if len(parts) < 3 or not parts[0].isdigit():
            continue
        pid, ppid, args = int(parts[0]), int(parts[1]), parts[2]
        if pid in (my_pid, parent):
            continue
        # 只匹配「python ... <脚本名>」的服务进程，别误杀 grep / 本 supervisor。
        if not any(script in args for script in scripts):
            continue
        if "python" not in args.lower():
            continue
        try:
            os.kill(pid, signal.SIGTERM)
            killed += 1
            updater.flog("清理残留服务进程 pid=%d ppid=%d args=%s"
                         % (pid, ppid, args[:120]))
        except ProcessLookupError:
            pass                      # 进程刚自己退出，属正常竞态
        except Exception as e:
            updater.elog("清理残留服务进程失败", "pid=%d %s" % (pid, e))
    if killed:
        updater.flog("已清理 %d 个残留服务进程，等待退出" % killed)
        time.sleep(1)                 # 给 SIGTERM 一点时间释放端口/WS 连接


class BotProcess(object):
    """服务子进程：正常退出 / 崩溃由主循环接管，stdout+stderr 直接继承终端。"""

    def __init__(self, service):
        if isinstance(service, str):
            service = Service({"name": "default", "entry": service, "cwd": ".",
                               "data_dir": "wm-bot/python/data",
                               "runtime_files": list(DEFAULT_RUNTIME_FILES)}, HERE)
        self.service = service
        self.p = None

    def start(self):
        cmd = [sys.executable, str(HERE / self.service.entry)]
        updater.flog("[%s] 启动服务 %s" % (self.service.name, " ".join(cmd)))
        self.p = subprocess.Popen(cmd, cwd=str(self.service.cwd))
        return self.p

    def alive(self):
        return self.p is not None and self.p.poll() is None

    def stop(self):
        if not self.alive():
            return True
        updater.flog("[%s] 停止服务（等待 %s 秒）"
                     % (self.service.name, STOP_WAIT_SECONDS))
        self.p.terminate()
        try:
            self.p.wait(timeout=STOP_WAIT_SECONDS)
            return True
        except subprocess.TimeoutExpired:
            # 无人值守场景：超时不静默跳过，明确记录后按「不再等待、继续流程」处理，
            # 强制结束是为了让迁移拿到独占的 data/，避免内存里的旧结构写回来。
            updater.elog("[%s] %s 秒未退出，强制结束"
                         % (self.service.name, STOP_WAIT_SECONDS),
                         "pid=%s 继续更新流程" % self.p.pid)
            self.p.kill()
            try:
                self.p.wait(timeout=STOP_WAIT_SECONDS)
            except Exception:
                pass
            return True


def _console(msg):
    """控制台提示 + 流程日志：配置没填、数据后端连不上这类问题必须当场看得见。"""
    print("[run] " + msg, flush=True)
    updater.flog(msg)


def mark_failed(sig, service=None):
    """失败版本落盘：同一版本一个窗口内最多 3 轮，窗口过后重新给机会。

    旧版「私有库有新提交才会重试」在无人值守下等于永久卡死：网络恢复但远端
    没有新 commit 时，每轮都会跳过，永远不会自愈。
    """
    st = updater.load_state(service)
    same = st.get("failed_signal") == sig.fingerprint
    st.update({
        "failed_signal": sig.fingerprint,
        "failed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "failed_at_epoch": time.time(),
        "failed_rounds": (int(st.get("failed_rounds") or 0) + 1) if same else 1,
    })
    updater.save_state(st, service)


def _blocked_by_failure(st, fingerprint, now=None):
    """失败版本是否仍在退避窗口内；3 轮用尽后长退避，之后重新给机会。"""
    if st.get("failed_signal") != fingerprint:
        return False
    now = time.time() if now is None else now
    last = float(st.get("failed_at_epoch") or 0)
    rounds = int(st.get("failed_rounds") or 0)
    if rounds >= FAILED_MAX_ROUNDS and now - last < FAILED_LONG_PAUSE_SECONDS:
        return True
    return (now - last) < FAILED_RETRY_SECONDS


def next_crash_budget(count, since, now, code_updated=False,
                      limit=MAX_CRASH_RESTART, window=CRASH_WINDOW_SECONDS):
    """崩溃重启预算：窗口内最多 limit 次；窗口过期或代码更新后重新给机会。"""
    if code_updated or now - since >= window:
        count, since = 0, now
    count += 1
    return count <= limit, count, since


def _git(args, timeout=GIT_TIMEOUT_SECONDS):
    """统一走公共层 git_cmd：网络指令自动过同域名闸门，不在这里另开一条路。"""
    return updater.git_cmd(args, cwd=HERE, timeout=timeout)


def preflight(cfg, store, services=None, service_stores=None,
              root_signals=None, signal_stores=None):
    """启动自检：把「数据后端没配 / 没有 git / 信号或私有目录缺文件」打到控制台。

    只提示不退出：网络抖动时服务照常运行，只是暂时不会自动更新。
    返回问题列表，便于离线测试断言。
    """
    problems = []
    private_pull = private_pull_enabled(cfg)
    backend = (cfg.get("UPDATER_BACKEND") or "local").strip().lower()
    if backend == "github":
        repo = (cfg.get("UPDATER_GITHUB_REPO") or "").strip()
        token = (cfg.get("UPDATER_GITHUB_TOKEN") or "").strip()
        if not repo or "你的账号" in repo or not token or "github_pat_xxx" in token:
            problems.append("update.cfg 的 UPDATER_GITHUB_REPO / TOKEN 还是模板占位值")
    elif backend in ("database", "http", "api"):
        problems.append("数据后端 %s 尚未实现：请按 Store 接口加适配器" % backend)
    if not SERVICES_FILE.exists():
        problems.append("缺少 services.json 服务清单（属于公共仓库本体）")
    if not _off(cfg.get("UPDATER_GIT_PULL", "1")):
        # 手机 Termux / QPython 默认没有 git 二进制：不检查的话会「看起来在跑、
        # 自动更新其实一步都走不了」。git --version 失败要先于仓库检查。
        code, _, _ = _git(["--version"])
        if code != 0:
            problems.append("当前平台没有 git 命令（Termux 需 pkg install git），自动同步不可用")
        else:
            code, _, _ = _git(["rev-parse", "--show-toplevel"])
            if code != 0:
                if (cfg.get("UPDATER_CODE_REPO") or "").strip():
                    problems.append("当前不是 git 仓库：启动时会用 UPDATER_CODE_REPO 自动自举")
                else:
                    problems.append("当前不是 git 仓库且没配 UPDATER_CODE_REPO，自动同步不可用")
    if private_pull and not (cfg.get("UPDATER_DATA_REPO") or "").strip() \
            and not (cfg.get("UPDATER_DATA_REPO_BACKUP") or "").strip():
        problems.append("GIT 双源同步没配 UPDATER_DATA_REPO / BACKUP，无法拷贝私有库")
    try:
        (root_signals or store).signal()
    except Exception as e:
        problems.append("GIT 双源同步自检失败：%s" % e)
    # 两个不同授权的服务共用同一个 data_dir = 共用 data/config.txt 和同一批运行记录，
    # 运行时必然串数据；注册表层先拦住，别等出了事再查。
    if services:
        seen = {}
        for s in services:
            key = str(s.data_dir)
            if key in seen and seen[key] != s.name:
                problems.append("[%s] 与 [%s] 共用 data_dir=%s：不同授权必须各给一份数据目录"
                                % (seen[key], s.name, key))
            else:
                seen[key] = s.name
    if not services:
        # 兼容没有服务清单的离线自检：单后端时也检查根目录下的配置 / 规则文件
        for name in (updater.CONFIG_NAME,):
            try:
                if store.read(name) is None:
                    problems.append("私有地址缺少 %s" % name)
            except Exception as e:
                problems.append("私有地址读取失败：%s" % e)
    else:
        for s in services:
            st = (service_stores or {}).get(s.name)
            sig_store = (signal_stores or {}).get(s.name) or st
            if st is None:
                continue
            try:
                sig_store.signal()
            except Exception as e:
                problems.append("[%s] GIT 双源同步自检失败：%s" % (s.name, e))
            if private_pull:
                try:
                    for name in (updater.CONFIG_NAME,):
                        if st.read(name) is None:
                            problems.append("[%s] 私有目录缺少 %s" % (s.name, name))
                except Exception as e:
                    problems.append("[%s] 私有目录读取失败：%s" % (s.name, e))
    for p in problems:
        _console("[warn] " + p)
    if not problems:
        _console("启动自检通过：数据后端与服务清单都可用")
    return problems


def self_fingerprint():
    """更新器自身文件的 mtime+size；git pull 改到它们就该重启进程。"""
    out = []
    for p in SELF_FILES:
        try:
            st = p.stat()
            out.append("%s:%s:%s" % (p.name, st.st_mtime_ns, st.st_size))
        except OSError:
            out.append(p.name + ":missing")
    return "|".join(out)


def self_syntax_ok():
    """重启前先编译自检：拉下来的新代码有语法错误就别把正在跑的服务换掉。"""
    for p in SELF_FILES:
        try:
            compile(p.read_text(encoding="utf-8"), str(p), "exec")
        except (OSError, SyntaxError) as e:
            updater.elog("更新器自身代码校验失败，保持旧进程运行", "%s %s" % (p.name, e))
            return False
    return True


# 服务代码扫描时忽略的目录：运行时数据（updater 单独迁移）与缓存，不参与指纹/自检
CODE_SCAN_EXCLUDE_DIRS = frozenset(("data", "__pycache__", "归档", "手机日志"))


def service_code_files(service):
    """列出服务代码目录下所有纳入指纹/自检的 .py（递归子目录，排除运行时与缓存）。

    参数：service —— services.json 的一项，用它的 entry 定位代码目录。
    返回：按相对路径排序的 Path 列表；目录读不到返回空列表，不抛异常。
    排除 CODE_SCAN_EXCLUDE_DIRS 中的目录（data/ 运行数据、__pycache__ 缓存等）：
    三层拆分后子目录也是代码，必须纳入，否则改子目录不触发重启。
    副作用：只读遍历，不改文件。
    """
    code_dir = (HERE / service.entry).parent
    try:
        candidates = list(code_dir.rglob("*.py"))
    except OSError:
        return []
    files = []
    for path in candidates:
        try:
            rel = path.relative_to(code_dir)
        except ValueError:
            continue
        if any(part in CODE_SCAN_EXCLUDE_DIRS for part in rel.parts[:-1]):
            continue
        files.append(path)
    return sorted(files, key=lambda p: str(p.relative_to(code_dir)))


def service_code_fingerprint(service):
    """服务代码指纹：entry 目录下所有 .py（含子目录）的 mtime_ns+size 拼接。

    参数：service —— services.json 的一项，用它的 entry 定位代码目录。
    返回：按相对路径排序拼成的指纹串；目录 / 文件读不到时记 missing，不抛异常。
    三层拆分后子目录也纳入；不碰 data/ 下的运行时数据（那些由 updater 单独迁移）。
    副作用：只读 stat，不改文件、不重启任何进程。
    """
    code_dir = (HERE / service.entry).parent
    files = service_code_files(service)
    if not files and not code_dir.is_dir():
        return "dir:missing"
    parts = []
    for path in files:
        rel = path.relative_to(code_dir)
        try:
            st = path.stat()
            parts.append("%s:%s:%s" % (rel, st.st_mtime_ns, st.st_size))
        except OSError:
            parts.append("%s:missing" % rel)
    return "|".join(parts)


def service_code_syntax_ok(service):
    """服务代码语法自检：重启前编译代码目录所有 .py（含子目录），有语法错就不换进程。

    参数：service —— services.json 的一项，用它的 entry 定位代码目录。
    返回：全部可编译 True；任一读不到 / SyntaxError False（并写异常日志）。
    副作用：只读 + compile，不改文件；失败时调用 updater.elog 写异常日志。
    """
    code_dir = (HERE / service.entry).parent
    files = service_code_files(service)
    if not files and not code_dir.is_dir():
        updater.elog("服务代码校验失败，保持旧进程运行", "代码目录读不到: %s" % service.entry)
        return False
    for path in files:
        try:
            compile(path.read_text(encoding="utf-8"), str(path.relative_to(code_dir)), "exec")
        except (OSError, SyntaxError) as e:
            updater.elog("服务代码校验失败，保持旧进程运行",
                         "%s %s" % (path.relative_to(code_dir), e))
            return False
    return True


def restart_services_on_code_change(services, bots, fingerprints, skip_names=()):
    """组合：服务代码变化就自动重启对应进程，让 scp 直写的新代码生效。

    调度：逐服务比对当前指纹与基线 → 无变化 / 首次观测跳过 → 本轮已被更新流程
    重启的只刷新基线 → 语法自检不过保持旧进程且保留基线（下轮代码稳定再试）
    → 其余 stop + start 并刷新基线。返回被重启的服务名列表交给调用方记日志。

    参数：
      services —— 本轮启用的服务清单；
      bots —— {服务名: BotProcess}，用来 stop / start 目标进程；
      fingerprints —— {服务名: 上轮指纹}，函数内就地刷新为当前值；
      skip_names —— 本轮已被 do_update 处理过的服务名集合，只刷新不重启。
    返回：本轮因代码变化被重启的服务名列表。
    副作用：重启时短暂断服；就地改 fingerprints；写流程日志 / 异常日志。
    """
    restarted = []
    for service in services:
        current = service_code_fingerprint(service)
        baseline = fingerprints.get(service.name)
        if baseline is None:
            fingerprints[service.name] = current      # 首次观测只记基线
            continue
        if current == baseline:
            continue
        if service.name in skip_names:
            fingerprints[service.name] = current      # 更新流程已重启过
            continue
        if not service_code_syntax_ok(service):
            continue                                  # 保留基线，下轮代码稳定再试
        fingerprints[service.name] = current
        updater.flog("[%s] 服务代码已更新，自动重启服务使新代码生效" % service.name)
        bots[service.name].stop()
        bots[service.name].start()
        restarted.append(service.name)
    return restarted


def _as_list(bots):
    if isinstance(bots, dict):
        return list(bots.values())
    if isinstance(bots, (list, tuple)):
        return list(bots)
    return [bots]


def _cfg_hash(text):
    """配置内容哈希：CRLF / LF 差异不算内容变化。"""
    return hashlib.md5(text.replace("\r\n", "\n").encode("utf-8")).hexdigest()


def sync_update_cfg(base, prev_hash, bots):
    """私有库根目录的 update.cfg 变了就同步到本机并重启重新装配。

    参数进、返回值出：返回新的哈希给下一轮比对；读不到 / 首次观测都不会误重启。
    读的是本轮已拷贝的 commit 版本，不额外发 GIT 网络请求。
    """
    try:
        raw = updater.read_root_file(base, updater.UPDATE_CFG_NAME)
    except Exception as e:
        updater.elog("读取私有库 update.cfg 失败", str(e))
        return prev_hash
    if raw is None:
        return prev_hash
    h = _cfg_hash(raw)
    if prev_hash is None:
        # 首次观测只记哈希、不触发重启：跟 config.txt 热更新一致，避免启动时
        # 因为本机 / 远端的历史差异或读不到的文件就空重启一次。
        return h
    if h == prev_hash:
        return h
    updater.flog("检测到私有库 update.cfg 变更，同步到本机并重启重新装配")
    updater._atomic_write(CFG_FILE, raw)
    restart_self(bots)
    return h


def _replace_process(argv):
    """换成本进程的新版本：Windows 的 execv 另起进程会脱离前台控制台，
    Ctrl+C 传不过去，所以改成前台等待新进程、保持命令行前台链不断；
    POSIX 仍用 execv 直接替换。
    """
    if os.name == "nt":
        try:
            subprocess.call(argv)
        except KeyboardInterrupt:
            pass          # 收尾交给新进程，旧进程不再重复报异常
        os._exit(0)
        return
    os.execv(argv[0], argv)


def restart_self(bots):
    """git pull 改到 run.py / updater.py 时重启本进程，让新逻辑真正生效。

    换进程后 try/finally 不会再跑，所以先停所有服务、放掉单实例锁；
    失败则补回来，继续用旧进程服务，并留下异常日志。
    """
    if not self_syntax_ok():
        return False
    _console("更新器自身代码已更新，重启 run.py 使新逻辑生效")
    group = _as_list(bots)
    for b in group:
        b.stop()
    release_lock()
    try:
        _replace_process([sys.executable, str(Path(__file__).resolve())]
                         + sys.argv[1:])
    except Exception as e:
        updater.elog("重启统一 RUN 失败，继续用当前进程运行", str(e))
        acquire_lock()
        for b in group:
            b.start()
        return False
    return True


def _code_repo_label(url, fallback):
    """按 host 给代码源起名，避免把 Gitee 写死成「GitHub」。"""
    host = updater.normalize_host(url)
    if "gitee" in host:
        return "码云(Gitee)"
    if "github" in host:
        return "GitHub"
    return fallback


def _code_push(cfg, label, sha, branch, target):
    """本地领先码云时上推：先试配置协议，失败自动试另一种（ssh⇄https）。

    参数：
      cfg：运行配置（取 UPDATER_CODE_REPO 作为上推目标，derive_alternate_url 兜底另一种协议）
      label：源名称（仅日志/提示用）
      sha：本地领先的那条提交（仅日志展示）
      branch：上推的目标分支
      target：实际 fetch 到的那个源地址（上推回同一远端，避免推错仓库）
    副作用：向码云远端 push 本地 HEAD；工作区有未提交改动时**不**上推。
    前置：调用方已确认本地领先（远端是本地祖先）。
    """
    # _git 返回 (返回码, stdout, stderr)：脏检查要的是 stdout，别把返回码(int)当文本切
    _, dirty, _ = _git(["status", "--porcelain"])
    if dirty.strip():
        updater.flog("[%s] 工作区有未提交改动，暂不自动上推（先本地提交再上推）" % label)
        return True, "本地领先码云，但工作区有未提交改动，暂不自动上推（%s）" % label
    candidates = [target]
    alt = updater.derive_alternate_url(target)
    if alt and alt != target:
        candidates.append(alt)
    last_err = ""
    for cand in candidates:
        code, out, err = _git(["push", cand, "HEAD:refs/heads/%s" % branch])
        if code == 0:
            updater.flog("[%s] 已上推本地领先提交到码云：%s" % (label, sha[:8]))
            return True, "已上推本地领先提交到码云（%s）" % label
        last_err = (err or out)[:200]
        updater.flog("[%s] 代码上推失败（%s）：%s"
                     % (label, updater.normalize_host(cand), last_err))
    return False, "%s：本地领先但上推失败 | %s" % (updater.DATA_ANOMALY, last_err)


def git_pull(cfg):
    """代码同步：GIT 指令把【单一事实源（默认码云 Gitee）】拷贝下来，按
    「本地领先则上推、落后则拉取、分叉不动」做双向同步。

    源地址由 update.cfg 的 UPDATER_CODE_REPO（主）与 UPDATER_CODE_REPO_BACKUP（备）
    提供；每个地址再经 derive_alternate_url 自动试另一种协议（ssh⇄https）兜底。
    不配置备份时只检测主源——收口后主源即码云，GitHub 两个地址不进入判定。
    本地比远端新（领先）时上推；比远端旧（落后）时 ff-only 合并拉取；分叉时保留
    本地、记告警，绝不互覆盖。
    """
    if _off(cfg.get("UPDATER_GIT_PULL", "1")):
        return True, "已关闭"
    branch = (cfg.get("UPDATER_CODE_BRANCH") or "main").strip()
    primary = (cfg.get("UPDATER_CODE_REPO") or "").strip()
    if not primary:
        # 老部署只配了 origin：把地址解析出来，节流闸门才能按 host 归一排队
        _, primary, _ = _git(["config", "--get", "remote.origin.url"])
        primary = (primary or "").strip()
    sources = [(_code_repo_label(primary, "主库"), primary or "origin")]
    backup = (cfg.get("UPDATER_CODE_REPO_BACKUP") or "").strip()
    if not _off(cfg.get("UPDATER_FAILOVER", "1")) and backup:
        sources.append((_code_repo_label(backup, "备用库"), backup))
    found = []
    failures = []
    for idx, (label, target) in enumerate(sources):
        candidates = [target]
        alt = updater.derive_alternate_url(target)
        if alt and alt != target:
            candidates.append(alt)
        ok = False
        for cand in candidates:
            code, out, err = _git(["fetch", "--no-tags", cand, branch])
            if code == 0:
                ok = True
                break
            failures.append("%s(%s): %s" % (label, updater.normalize_host(cand),
                                            (err or out)[:200]))
            updater.flog("[%s] 代码拷贝失败（%s）：%s"
                         % (label, updater.normalize_host(cand), (err or out)[:200]))
        if not ok:
            continue
        c2, sha, _ = _git(["rev-parse", "FETCH_HEAD"])
        c3, ts, _ = _git(["log", "-1", "--format=%ct", "FETCH_HEAD"])
        if c2 or c3 or not sha or not ts.isdigit():
            failures.append("%s: 读不到版本" % label)
            continue
        found.append((int(ts), -idx, label, sha, target))
    if not found:
        updater.flog("代码源 GIT 拷贝均失败")
        return False, "%s：代码源 git fetch 均失败 | %s" % (
            updater.DATA_ANOMALY, " | ".join(failures)[:300])
    ts, _, label, sha, target = max(found)
    lc, local_sha, _ = _git(["rev-parse", "HEAD"])
    if lc != 0 or not local_sha:
        return False, "%s：读不到本地 HEAD，放弃同步" % updater.DATA_ANOMALY
    if sha.strip() == local_sha.strip():
        return True, "本地版本已是最新，不回退也不上推（%s）" % label
    # 远端是本地祖先 → 本地领先 → 上推（默认开，UPDATER_CODE_PUSH 可关）
    a1, _, _ = _git(["merge-base", "--is-ancestor", sha, local_sha])
    if a1 == 0:
        if _off(cfg.get("UPDATER_CODE_PUSH", "1")):
            return True, "本地领先码云，已关闭自动上推（%s）" % label
        return _code_push(cfg, label, sha, branch, target)
    # 本地是远端祖先 → 本地落后 → ff-only 拉取
    a2, _, _ = _git(["merge-base", "--is-ancestor", local_sha, sha])
    if a2 == 0:
        code, out, err = _git(["merge", "--ff-only", sha])
        if code != 0:
            return False, "%s：%s 拷贝成功但无法快进合并 | %s" % (
                updater.DATA_ANOMALY, label, (err or out)[:300])
        return True, ("%s: " % label) + (out or ("已同步到 %s" % sha[:8]))[:200]
    # 分叉：都不动，保留本地，记告警
    updater.elog("[%s] 本地与码云分叉，保留本地未自动合并/上推" % label,
                 "远端 %s 本地 %s" % (sha[:8], local_sha[:8]))
    return True, "本地与码云分叉，保留本地（%s）" % label


def sync_code(cfg):
    """启动先同步；拷贝来的目录没有 .git 时自举，但绝不覆盖本地较新的代码。"""
    if _off(cfg.get("UPDATER_GIT_PULL", "1")):
        return True, "已关闭"
    code, _, _ = _git(["rev-parse", "--show-toplevel"])
    if code != 0:
        repo = (cfg.get("UPDATER_CODE_REPO") or "").strip()
        if not repo:
            return False, "没有 .git 且未配 UPDATER_CODE_REPO，无法自动同步"
        branch = (cfg.get("UPDATER_CODE_BRANCH") or "main").strip()
        steps = [
            ["init"],
            ["add", "-A"],
            ["-c", "user.name=wm-bot-bootstrap", "-c",
             "user.email=bootstrap@localhost", "commit", "-m",
             "bootstrap: 拷贝来的本地版本"],
            ["remote", "add", "origin", repo],
            ["fetch", repo, branch],
        ]
        for args in steps:
            c, o, e = _git(args, timeout=120)
            if c != 0:
                return False, "自举 git %s 失败：%s" % (" ".join(args), (e or o)[:200])
        updater.flog("首次运行：已把拷贝来的目录自举成 git 仓库（远端 %s）" % repo)
        # 不 checkout：拷贝来的版本可能比远端新。后续 git pull --ff-only 遇到
        # 本地领先会明确报错而不是回退，绝不会把新代码覆盖成远端旧版。
        return True, "bootstrap（本地文件保持原样）"
    return git_pull(cfg)


def _backup_files(backup_dir, names, data_dir, config_name):
    """写任何东西之前，把配置 + 所有将被覆盖的运行数据整份备份。"""
    bp = Path(backup_dir)
    bp.mkdir(parents=True, exist_ok=True)
    for name in list(names) + [config_name]:
        src = Path(data_dir) / name
        if src.exists():
            (bp / name).write_bytes(src.read_bytes())


def _restore_backup(backup_dir, data_dir):
    """更新中途失败：把已改过的运行数据 / 配置从备份还原。"""
    if not backup_dir:
        return
    p = Path(backup_dir)
    if not p.exists():
        return
    for src in p.iterdir():
        if src.is_file():
            (Path(data_dir) / src.name).write_bytes(src.read_bytes())


def _read_bot_credentials(cfg_path):
    """从 wm-bot/python/data/config.txt 解析 QQ 机器人凭证（与 bot_config 同一份文件）。

    按「名称 = 值」解析 WM_QQ_APPID / WM_QQ_SECRET / WM_QQ_API_BASE；缺字段或文件
    缺失返回 None。**绝不打印 secret**。
    """
    p = Path(cfg_path)
    if not p.exists():
        return None
    kv = {}
    try:
        for line in p.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            kv[k.strip()] = v.strip()
    except (OSError, UnicodeError):
        return None
    appid = kv.get("WM_QQ_APPID")
    secret = kv.get("WM_QQ_SECRET")
    if not appid or not secret:
        return None
    api_base = kv.get("WM_QQ_API_BASE") or "https://api.bot.qq.com"
    return appid, secret, api_base


def _read_local_config(cfg_path):
    """读本地当前运行数据文件，作为配置合并的补缺来源（私有库缺该值时才用）。

    合并顺序固定：私有库有值 > 本地运行时数据有值 > 模板默认 / 空。
    读不到 / 不存在按空串处理（合并自然只剩「私有库 > 模板默认」两档）。
    """
    try:
        p = Path(cfg_path)
        if p.exists():
            return p.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        pass
    return ""


def _broadcast_update(text, cfg_path, data_dir):
    """更新前/后给所有授权群广播一条系统通知（主动群消息，逐群发）。

    整段包 try/except：广播失败（缺模块 / 读不到凭证 / token 失败 / 群没开主动发言）
    绝不阻塞更新流程。需要每个群在群资料页开启「机器人主动在群聊内发言」。
    """
    try:
        import qq_official
        import qq_common
        creds = _read_bot_credentials(cfg_path)
        if not creds:
            updater.flog("广播跳过：读不到 QQ 机器人凭证（config.txt 缺 "
                         "WM_QQ_APPID/SECRET）")
            return
        groups_file = Path(data_dir) / "groups.txt"
        groups = sorted(qq_common.load_allowed_groups(str(groups_file)))
        if not groups:
            updater.flog("广播跳过：群白名单为空（%s）" % groups_file)
            return
        appid, secret, api_base = creds
        sent, failed = qq_official.broadcast_to_groups(
            appid, secret, api_base, groups, text)
        updater.flog("广播[%s] 成功=%d 失败=%d" % (text, sent, failed))
    except Exception as e:
        # 异常日志是覆盖式（会被下一次异常冲掉），流程日志同步留一条：
        # 以后查「群里为什么没收到两条更新消息」直接翻按天归档即可。
        updater.elog("广播异常（不影响更新）", str(e))
        updater.flog("广播异常（不影响更新）：%s" % e)


def check_notify_inbox():
    """手机侧看门狗：读 notify_inbox.json，有消息则推到授权群并删除标记。

    参数：无；返回是否处理了一条。
    副作用：读/删标记文件、触发群广播；仅在标记存在时动作，整段 try/except
    包裹，绝不影响现有同步逻辑。前置：标记由 PC 端 sync_push.py 经 SSH 写入
    BOT_DATA_DIR。
    """
    inbox = BOT_DATA_DIR / "notify_inbox.json"
    if not inbox.exists():
        return False
    try:
        payload = json.loads(inbox.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        try:
            inbox.unlink()
        except OSError:
            pass
        return False
    msg = (payload.get("message") or "").strip()
    try:
        inbox.unlink()
    except OSError:
        pass
    if not msg:
        return False
    _broadcast_update(msg, BOT_CONFIG, BOT_DATA_DIR)
    return True


def start_notify_watcher():
    """动作：起通知看门狗线程，独立轮询 notify_inbox.json 并播报。参数：无；返回已启动的 daemon 线程对象。副作用：起后台线程、每 NOTIFY_POLL_SECONDS 秒调 check_notify_inbox，随主进程退出自动结束。前置：只在 main 里调一次——多起线程会让同一标记被广播两次。"""
    def _watch_loop():
        while True:
            try:
                check_notify_inbox()
            except Exception as exc:      # 看门狗自身不能因单轮异常停掉
                updater.elog("通知看门狗本轮失败，继续下一轮", str(exc))
            time.sleep(NOTIFY_POLL_SECONDS)

    watcher = threading.Thread(target=_watch_loop, name="notify-watcher", daemon=True)
    watcher.start()
    return watcher


def do_update(cfg, store, bot, sig, svc=None, pull=True, code_updated=False,
              data_sha=None):
    """执行一个服务的一轮更新；无论成败都在 finally 里把该服务拉起来。

    svc 为空时退回单服务默认路径（离线测试 / 旧调用）；pull=False 用于全局信号
    已经统一 pull 过一次、后面多个服务只做迁移的场景。
    data_sha 是本轮私有库拷贝的 HEAD：服务 state 只记它，不记触发信号的指纹，
    否则公共库代码指纹与私有库数据指纹会互相覆盖，下一轮必然误判「内容更新」。
    """
    data_dir = Path(svc.data_dir) if svc else BOT_DATA_DIR
    cfg_path = Path(svc.config_file) if svc else BOT_CONFIG
    runtime_files = svc.runtime_files if svc else DEFAULT_RUNTIME_FILES
    service = svc.name if svc else None
    updater.flog("[%s] GIT 双源检测到内容更新 %s 版本=%s"
                 % (service or "default", sig.name, sig.fingerprint))
    backup_dir = None
    succeeded = False       # 不叫 ok：do_update 里 ok 是 git_pull / 写文件的返回值
    try:
        # code_updated：本次更新是否拉到了公共库新代码（仅此情形才给群广播）。
        #  - pull=True（单服务独立信号路径）：下方 git_pull 后比对 HEAD 自算；
        #  - pull=False（全局已统一 pull 过）：用调用方传入的 code_updated。
        # 只有公共库真有新 commit 才广播「即将更新 / 更新完成」，避免「更新完成」
        # 误导群友（因为本地代码其实没变）。
        if pull:
            pre_c, pre_sha, _ = _git(["rev-parse", "HEAD"])
            ok, info = git_pull(cfg)
            if not ok:
                updater.elog("[%s] git pull 失败，本次更新作废" % (service or "default"),
                             info)
                return False
            updater.flog("[%s] git pull: %s" % (service or "default", info or "无变更"))
            post_c, post_sha, _ = _git(["rev-parse", "HEAD"])
            code_updated = bool(pre_sha and post_sha
                                and pre_sha.strip() != post_sha.strip()
                                and pre_c == 0 and post_c == 0)
        # 仅公共库有新 commit 才广播「即将更新，暂停服务」；无新代码直接停（不广播）。
        # 广播失败绝不阻塞更新。
        if code_updated:
            _broadcast_update("即将更新，暂停服务", cfg_path, data_dir)
        if not bot.stop():
            return False

        backup_dir = str(updater.backup_root(service) /
                         (time.strftime("%Y%m%d-%H%M%S") + "-%d" % os.getpid()))
        bundle = updater.fetch_bundle_failover(store, service)
        schema = bundle["schema"]
        cloud = bundle["runtime"]
        names = set(runtime_files) | set(cloud) | set(schema.get("files") or {})
        _backup_files(backup_dir, sorted(names), data_dir, cfg_path.name)
        # ① 配置：以公共仓库模板为结构基准，私有库真实值为覆盖，安全对账
        #    （新字段留空、未知字段保留、密钥绝不被空值冲掉）
        config_report = {"skipped": "数据后端没有 config.txt"}
        template_text = updater.load_local_template()
        values_text = bundle["config"] or ""
        local_text = _read_local_config(cfg_path)
        merged, config_report = updater.reconcile_config(
            template_text, values_text, cfg.get("UPDATER_CONFIG_MERGE", "structure"),
            local_text)
        updater._atomic_write(cfg_path, merged)
        # 只有出现模板里没有的新字段时才把结构回写私有库（把空位同步回去让本人填）
        if (not _off(cfg.get("UPDATER_PUSH_CONFIG", "1"))
                and config_report.get("new_fields")):
            try:
                updater.push_config(store, merged)
            except Exception as e:
                updater.elog("[%s] 配置结构回写私有库失败（服务端本地已更新）"
                             % (service or "default"), str(e))
        # ② 运行数据：按最新结构迁移（改名 / 删字段 / 补默认）
        local, bad = updater.collect_runtime(data_dir, sorted(names))
        migrated, report = updater.migrate_runtime(local, schema, cloud)
        for name in bad:
            migrated.pop(name, None)          # 坏文件原样保留，绝不覆盖
        ok, detail = updater.write_runtime_files(migrated, data_dir, backup=False)
        if not ok:
            raise RuntimeError(detail)
        # ②-b 文本运行记录（如群白名单 groups.txt）：本地优先——本地有就保留并回写
        #      私有库（本地删掉的条目随之同步删除），本地为空则从私有库恢复备份。
        #      与模板类相反：这类文件用户会自己增删条目，本地才是最新。
        text_names = list(svc.runtime_text_files if svc
                          else DEFAULT_RUNTIME_TEXT_FILES)
        push_rt = not _off(cfg.get("UPDATER_PUSH_RUNTIME", "1"))
        if text_names:
            try:
                cloud_texts = updater.read_text_runtime(store, text_names)
                for name, txt, to_local, to_cloud in updater.merge_text_runtime(
                        data_dir, text_names, cloud_texts):
                    if txt is None:
                        continue            # 读失败：跳过，绝不覆盖本地
                    if to_local:
                        updater._atomic_write(Path(data_dir) / name, txt)
                        updater.flog("[%s] 运行记录 %s 已从私有库恢复（本地原本为空）"
                                     % (service or "default", name))
                    elif to_cloud and push_rt:
                        updater.push_text_runtime(store, name, txt)
                        updater.flog("[%s] 运行记录 %s 已回写私有库（以本地为准）"
                                     % (service or "default", name))
            except Exception as e:
                updater.elog("[%s] 运行记录同步失败（本地数据未改动）"
                             % (service or "default"), str(e))
        # ③ 回写数据后端：拿到「最新完整 + 旧数据迁移」的结果。
        #    先认领：两个不同授权的实例误指同一目录时，宁可不回写也不能互相覆盖。
        if not _off(cfg.get("UPDATER_PUSH_RUNTIME", "1")):
            instance = (cfg.get("UPDATER_INSTANCE_ID") or "default").strip()
            try:
                owned, owner = updater.claim_owner(store, instance, service)
                if not owned:
                    updater.elog("[%s] 数据目录已由实例 %s 认领，跳过回写"
                                 % (service or "default", owner),
                                 "本实例=%s；给两台服务端各配 UPDATER_DATA_NAMESPACE" % instance)
                else:
                    updater.push_runtime_failover(store, migrated, schema, service)
            except Exception as e:
                updater.elog("[%s] 运行数据回写失败（服务端本地已迁移完成）"
                             % (service or "default"), str(e))
        st = updater.load_state(service)
        # 服务级 last_signal 只认私有库本轮版本：全局/代码信号触发时传进来的 sig
        # 属于 __global__ / __code__，写进去会与服务自己派生的信号互相覆盖，
        # 下一轮必然又判成「内容更新」→ 反复停服 / 迁移 / 重启。
        st.update({"last_signal": data_sha or sig.fingerprint,
                   "signal_name": sig.name,
                   "schema_version": schema.get("version"),
                   "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                   "failed_signal": "", "failed_rounds": 0,
                   "failed_at_epoch": 0})
        updater.save_state(st, service)
        updater.flog("[%s] 更新完成：配置 新增=%d 删除=%d 保留=%d；"
                     "运行数据 改名=%d 删除=%d 补默认=%d；未解析=%s"
                     % ((service or "default"),
                        len(config_report.get("added", [])),
                        len(config_report.get("removed", [])),
                        len(config_report.get("kept", [])),
                        len(report["renamed"]), len(report["dropped"]),
                        len(report["added"]), ",".join(bad) or "-"))
        succeeded = True
        try:
            updater.prune_backups(service, keep=3)
        except Exception as e:
            updater.elog("[%s] 旧备份清理失败（不影响本次更新）"
                         % (service or "default"), str(e))
        # 仅在有新代码时才广播「更新完成，开始服务」（与停前广播成对）。
        if code_updated:
            try:
                _broadcast_update("更新完成，开始服务", cfg_path, data_dir)
            except Exception as e:
                updater.elog("[%s] 更新完成广播失败（不影响已完成的更新）"
                             % (service or "default"), str(e))
        return True
    except Exception as e:
        _restore_backup(backup_dir, data_dir)
        updater.elog("[%s] 更新失败，已还原备份并照常用旧数据启动服务"
                     % (service or "default"), str(e))
        return False
    finally:
        if not succeeded:
            # 失败信号必须落盘：否则每 10 秒轮询会把同一次失败更新重跑一遍。
            # 修好后私有库有新提交、产生新版本指纹才会再触发。
            try:
                mark_failed(sig, service)
            except Exception as e:
                updater.elog("记录失败信号失败", str(e))
        bot.start()


def sync_config(cfg, store, svc, bot):
    """配置专用同步：拉私有库真实值 → 按公共模板对账 → 写本地 → 重启机器人。

    用于「账号本人在网站 / git 改了私有库配置」后的热更新：不碰代码、不迁移运行数据。
    只有出现模板新字段才回写私有库（把空位同步回去让本人填）。返回是否应用成功。
    """
    cfg_path = Path(svc.config_file) if svc else BOT_CONFIG
    try:
        raw = store.read(updater.CONFIG_NAME)
    except Exception as e:
        updater.elog("[%s] 读私有配置失败" % (svc.name if svc else "default"), str(e))
        return False
    if raw is None:
        return False
    template_text = updater.load_local_template()
    local_text = _read_local_config(cfg_path)
    merged, rep = updater.reconcile_config(
        template_text, raw, cfg.get("UPDATER_CONFIG_MERGE", "structure"), local_text)
    updater._atomic_write(cfg_path, merged)
    if (not _off(cfg.get("UPDATER_PUSH_CONFIG", "1")) and rep.get("new_fields")):
        try:
            updater.push_config(store, merged)
        except Exception as e:
            updater.elog("[%s] 配置结构回写失败" % (svc.name if svc else "default"), str(e))
    if bot.alive():
        bot.stop()
    bot.start()
    updater.flog("[%s] 私有库配置变更已按模板迁移并热重载"
                 % (svc.name if svc else "default"))
    return True


def clean_logs_daily():
    """动作：跨天后清一次日志根（归档昨天的固定日志、删除超期归档）。

    参数：无；保留天数由 log_cleaner 自己读 WM_FLOW_LOG_DAYS（缺省 3 天，0=不清理）。
    返回：True 表示本次真的执行了清理；False 表示今天已清过、模块缺失或执行失败。
    副作用：延迟 import 上级目录 common/log_cleaner.py 调 clean_logs_root（会移动、删除日志文件）；
            把当天日期写进 LOG_CLEAN_DAY_FILE；异常只记 Error 日志，绝不抛出影响主循环。
    前置条件：HERE 的上一级存在 common/log_cleaner.py；手机副本没同步该模块时静默跳过，
              与 autostart 的降级行为一致（宁可不清，也不能因为缺模块把 run.py 弄挂）。
    """
    day = time.strftime("%Y-%m-%d")
    try:
        if LOG_CLEAN_DAY_FILE.read_text(encoding="utf-8").strip() == day:
            return False
    except OSError:
        pass                                  # 首跑没有状态文件，继续往下清
    common_dir = HERE.parent / "autostart" / "common"
    if not (common_dir / "log_cleaner.py").is_file():
        return False
    try:
        if str(common_dir) not in sys.path:
            sys.path.insert(0, str(common_dir))
        from log_cleaner import clean_logs_root
        result = clean_logs_root(str(HERE.parent / "logs"))
    except Exception as e:
        updater.elog("日志清理失败，本轮跳过", str(e))
        return False
    try:
        LOG_CLEAN_DAY_FILE.parent.mkdir(parents=True, exist_ok=True)
        LOG_CLEAN_DAY_FILE.write_text(day, encoding="utf-8")
    except OSError as e:
        # 记不下日期只影响「今天会不会重复清」，清理本身已成功，降级为 Error 不中断
        updater.elog("日志清理日期写盘失败", str(e))
    archived = sum(len(v.get("archived", [])) for v in result.values())
    removed = sum(len(v.get("removed", [])) for v in result.values())
    updater.flog("日志清理完成 目录=%d 归档=%d 删除=%d"
                 % (len(result), archived, removed))
    return True


def main():
    """统一 RUN：装配 → 自检 → 启动先同步 → 拉起所有服务 → 每 10 秒查信号。"""
    cfg = load_cfg()
    if not CFG_FILE.exists():
        _console("[fatal] 缺少根目录 update.cfg（照 update.cfg.example 填数据后端）")
        return 1
    if not acquire_lock():
        return 1
    try:
        services = enabled_services(load_services(), cfg)
        private_pull = private_pull_enabled(cfg)
        root_store = updater.make_store_chain(cfg)
        service_stores = {s.name: updater.make_store_chain(cfg, s.remote_path)
                          for s in services}
        # 信号读公共仓库本体，数据读私有后端：10 秒轮询只在真有更新时才打私有库。
        # 私有库拉取关闭时用本地信号源（不 fetch、不写 error），与公共库本地模式对称。
        root_signals = updater.make_signal_store(
            cfg, chain=root_store, offline=not private_pull)
        signal_stores = {s.name: updater.make_signal_store(
            cfg, s.remote_path, chain=service_stores[s.name],
            offline=not private_pull)
            for s in services}
        # 代码版本必须独立盯：只 push 公共库、私有库没动，也要能自动更新。
        # UPDATER_GIT_PULL=0（本地模式）时不装这个探头：否则每轮仍 git fetch 公共库、
        # 命中还会触发一次「假更新」重启，与「远程代码拉取已关闭」矛盾。
        # 私有库数据 / 配置同步走 root_signals / signal_stores，不受此开关影响。
        code_signals = (updater.make_code_signal_store(cfg)
                        if code_pull_enabled(cfg) else None)
    except Exception as e:
        _console("[fatal] 启动装配失败：%s" % e)
        updater.elog("启动装配失败", str(e))
        release_lock()
        return 1
    try:
        poll = max(3, int(cfg.get("UPDATER_POLL_SECONDS", "10")))
    except ValueError:
        poll = updater.POLL_SECONDS
    _console("统一 RUN 启动：服务=%s 数据后端=%s 轮询=%s 秒"
             % (",".join(s.name for s in services),
                cfg.get("UPDATER_BACKEND"), poll))
    # 看门狗尽早起：启动自检 / 启动同步 / 主循环都可能被网络 git 操作占住数分钟，
    # 通知不能等它们；线程只读标记文件，不依赖 bots 与装配结果。
    start_notify_watcher()
    preflight(cfg, root_store, services, service_stores,
              root_signals, signal_stores)
    before_fp = self_fingerprint()
    if not _off(cfg.get("UPDATER_SYNC_ON_START", "1")):
        ok, info = sync_code(cfg)
        _console("[sync] %s：%s" % ("成功" if ok else "失败", info))
        if not ok:
            updater.elog("启动时代码同步失败，照常用本地版本运行", info)
    if self_fingerprint() != before_fp and restart_self([]):
        return 0
    bots = {s.name: BotProcess(s) for s in services}
    # 清掉上次遗留的同名服务进程（强杀 run.py 会留下 PPID=1 的 qq_bot.py 孤儿），
    # 否则每次重启多一个实例、同一个 @ 被多个 bot 各回一条 → 群里刷屏。
    kill_stale_service_processes(services)
    for b in bots.values():
        b.start()
    # 先记一份服务代码指纹基线：启动本身不触发重启，只有之后 scp 直写 .py 才触发。
    service_code_fp = {s.name: service_code_fingerprint(s) for s in services}
    self_fp = self_fingerprint()
    crashes = {s.name: 0 for s in services}
    crash_since = {s.name: time.time() for s in services}
    applied_cfg_hash = {}        # 各服务私有库 config 的上次哈希；变了就热更新
    applied_update_cfg_hash = None   # 私有库根 update.cfg 的哈希；变了就重载装配
    tick = 0
    code_updated = False
    try:
        while True:
            time.sleep(poll)
            tick += 1
            now = time.time()
            if tick == 1 or tick % LOG_CLEAN_CHECK_EVERY == 0:
                clean_logs_daily()
            for name, b in bots.items():
                if b.alive():
                    crashes[name] = 0
                    continue
                allowed, crashes[name], crash_since[name] = next_crash_budget(
                    crashes[name], crash_since[name], now, code_updated)
                if not allowed:
                    # 规范 1.1：停下并如实提示；窗口过期 / 代码更新后会重新给机会
                    updater.elog("[%s] 连续崩溃超过 %d 次，等待下一个重试窗口"
                                 % (name, MAX_CRASH_RESTART),
                                 "代码更新或窗口过期后自动重新拉起")
                    continue
                updater.flog("[%s] 服务已退出，第 %d 次自动拉起" % (name, crashes[name]))
                b.start()
            code_updated = False
            # 本轮私有库只拷一次；各服务的信号由同一份结果派生，不再各拷一遍
            try:
                syncer = getattr(root_signals, "sync", None)
                gbase = syncer() if syncer is not None else None
                gsig = (root_signals.signal_from(gbase, "__global__")
                        if syncer is not None else root_signals.signal())
            except Exception as e:
                updater.elog("检查全局信号失败，本轮跳过", str(e))
                gbase, gsig = None, None
            # 私有库根目录的 update.cfg 也是数据：改了要同步到本机并重新装配，
            # 跟 services/wm-bot/config.txt 的热更新一个待遇。复用本轮拷贝结果，
            # 每轮检查，不额外发 GIT 网络请求。
            if gbase is not None and (tick == 1 or tick % CODE_CHECK_EVERY == 0):
                applied_update_cfg_hash = sync_update_cfg(
                    gbase, applied_update_cfg_hash, bots)
            gst = updater.load_state("__global__")
            global_hit = (gsig is not None and gsig.need_update
                          and gsig.fingerprint != gst.get("last_signal")
                          and not _blocked_by_failure(gst, gsig.fingerprint))
            # 公共库代码版本独立轮询：只 push 了代码、私有库没动也必须触发更新
            code_sig = None
            if code_signals is not None and (
                    tick == 1 or tick % CODE_CHECK_EVERY == 0):
                try:
                    csig = code_signals.signal()
                except Exception as e:
                    updater.elog("检查公共库版本失败，本轮跳过", str(e))
                    csig = None
                cst = updater.load_state("__code__")
                if (csig is not None and csig.need_update
                        and csig.fingerprint != cst.get("last_signal")
                        and not _blocked_by_failure(cst, csig.fingerprint)):
                    code_sig = csig
            plan = []
            target_key = None
            trigger_sig = None
            if global_hit:
                target_key, trigger_sig = "__global__", gsig
            elif code_sig is not None:
                target_key, trigger_sig = "__code__", code_sig
            if target_key is not None:
                # 整仓库只 pull 一次，所有服务一起迁移
                pre_c, pre_sha, _ = _git(["rev-parse", "HEAD"])
                ok, info = git_pull(cfg)
                if not ok:
                    updater.elog("全局更新 git pull 失败，本轮作废", info)
                    mark_failed(trigger_sig, target_key)
                else:
                    updater.flog("[global] git pull: %s" % (info or "无变更"))
                    post_c, post_sha, _ = _git(["rev-parse", "HEAD"])
                    # 公共库是否真拉到新 commit：决定各服务停前/成功后是否广播。
                    new_code = bool(pre_sha and post_sha
                                    and pre_sha.strip() != post_sha.strip()
                                    and pre_c == 0 and post_c == 0)
                    # 排查「没收到两条更新广播」：先确认这轮有没有跑、HEAD 有没有变。
                    updater.flog("[global] 公共库新代码=%s（仅 True 才广播两条更新消息）"
                                 % new_code)
                    data_sha = gbase["sha"] if gbase else None
                    plan = [(s, service_stores[s.name], bots[s.name],
                             trigger_sig, False, new_code, data_sha)
                            for s in services]
                    st = updater.load_state(target_key)
                    st.update({"last_signal": trigger_sig.fingerprint,
                               "failed_signal": "", "failed_rounds": 0,
                               "failed_at_epoch": 0})
                    updater.save_state(st, target_key)
                    if code_sig is not None and target_key != "__code__":
                        # 两条信号同轮命中：代码版本也要记掉，别在下一轮又触发一次
                        cst = updater.load_state("__code__")
                        cst.update({"last_signal": code_sig.fingerprint,
                                    "failed_signal": "", "failed_rounds": 0,
                                    "failed_at_epoch": 0})
                        updater.save_state(cst, "__code__")
                    code_updated = True       # 修复推上来了，崩溃预算立刻清零
                    for n in crashes:
                        crashes[n] = 0
                        crash_since[n] = now
            # 各服务独立信号：只更新被点名的那个，不惊动其他服务
            planned = {s.name for s, _, _, _, _, _, _ in plan}
            for s in services:
                if s.name in planned:
                    continue
                try:
                    sig = updater.derive_signal(signal_stores[s.name],
                                                gbase, s.name)
                except Exception as e:
                    updater.elog("[%s] 检查信号失败，本轮跳过" % s.name, str(e))
                    continue
                st = updater.load_state(s.name)
                if (not sig.need_update
                        or sig.fingerprint == st.get("last_signal")
                        or _blocked_by_failure(st, sig.fingerprint)):
                    continue
                plan.append((s, service_stores[s.name], bots[s.name], sig,
                             True, False, gbase["sha"] if gbase else None))
            for s, store, bot, sig, pull, new_code, data_sha in plan:
                do_update(cfg, store, bot, sig, svc=s, pull=pull,
                          code_updated=new_code, data_sha=data_sha)
            # scp 直写服务代码（.py）不走 git、git 信号检测不到 → 靠指纹变化补一道自动重启。
            # 排除本轮已被 do_update 处理过的服务（plan 是最终全集），避免同一轮重启两次。
            updated_names = {s.name for s, _, _, _, _, _, _ in plan}
            restart_services_on_code_change(services, bots, service_code_fp,
                                            skip_names=updated_names)
            # 私有库配置热更新（账号本人在网站 / git 改了 config）：只处理本轮没被
            # 代码更新碰过的服务，避免重复重启；检测哈希变化即按模板迁移 + 热重载。
            # 私有库拉取关闭时跳过：st_store.read 会经 GitRepoStore.refresh 联网。
            if private_pull and not _off(cfg.get("UPDATER_SYNC_PRIVATE_CONFIG", "1")):
                for s in services:
                    if s.name in planned:
                        continue
                    st_store = service_stores[s.name]
                    try:
                        raw = st_store.read(updater.CONFIG_NAME)
                    except Exception as e:
                        updater.elog("[%s] 读私有配置失败" % s.name, str(e))
                        continue
                    if raw is None:
                        continue
                    h = hashlib.md5(raw.encode("utf-8")).hexdigest()
                    prev = applied_cfg_hash.get(s.name)
                    if prev is None:
                        # 首次观测：只记哈希，不触发重启，避免把「初始状态」当成变更
                        applied_cfg_hash[s.name] = h
                    elif h != prev:
                        applied_cfg_hash[s.name] = h
                        updater.flog("[%s] 检测到私有库配置变更，按模板迁移并重载" % s.name)
                        if sync_config(cfg, st_store, s, bots[s.name]):
                            # 重新读私有库，把「服务端刚回写的结构」也记下来，避免自触发
                            try:
                                raw2 = st_store.read(updater.CONFIG_NAME)
                                if raw2 is not None:
                                    applied_cfg_hash[s.name] = hashlib.md5(
                                        raw2.encode("utf-8")).hexdigest()
                            except Exception:
                                pass
            if self_fingerprint() != self_fp:
                # 代码已 pull 到磁盘，进程必须换成新版；无论重启成败都刷新指纹，
                # 避免失败时每 10 秒反复尝试重启。
                self_fp = self_fingerprint()
                restart_self(bots)
    except KeyboardInterrupt:
        updater.flog("收到 Ctrl+C，退出统一 RUN")
    finally:
        for b in bots.values():
            b.stop()
        release_lock()
    return 0


if __name__ == "__main__":
    sys.exit(main())
