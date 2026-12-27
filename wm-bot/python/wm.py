#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
wm.py — Warframe Market 物品 / 紫卡(Riven) 查询（独立 Python 脚本，零依赖）

可直接在桌面 / Termux / QPython 运行：
    python wm.py "WM Boltor Prime"        # 查物品
    python wm.py "ZK Tigris"              # 查紫卡 Riven
    python wm.py "/报错 WM Boltor Prime"  # 强制再查一次

也可作为模块被「技能 / QQ 机器人」import 复用：
    from wm import query, format_reply, parse_command

特性：
    - 按需缓存：只缓存用户实际查过的物品（key = 类型:名称），绝不预拉全站物品清单；
    - 名称解析同样按需：只对用户输入的这【一个】名称生成少量候选 slug
      （如 Boltor Prime -> boltor_prime_set），命中结果记进 data/slug.json；
      绝不预拉 /v2/items 全站清单，每个候选请求仍逐次走 3~5 秒节流；
    - 缓存新鲜度可配置：改同目录 data/config.txt 里的 WM_CACHE_MINUTES（单位：分钟，默认 60）；
    - 用户发起查询时才更新；缓存超过间隔就【先联网刷新缓存、再回复用户】，
      绝不把几天/几个月前的旧缓存当结果发出去；刷新失败则明确报错，不拿旧数据顶包；
    - 3~5 秒礼貌限流（文件持久 data/pace.json，断开/重启仍生效）：
      每个 HTTP 请求（含订单列表）都先过 pace_gate，mock 演示也真等；
      「同一目标」= 域名 + 它解析到的 IP，同 IP 的不同域名共用一份间隔
      （实测 worldstate.wf.wiki / arbi.wf.wiki 都是 47.108.30.20）；
    - 刷新失败：用户这次只尝试 1 次并立即收到明确报错（主线程不阻塞），
      1/3/7 分钟重试（累计最多 4 次）交给后台线程继续，成功后自动写缓存；
      CLI 手动运行 python wm.py 时仍走完整阻塞重试，人工等得起；
    - 所有数据文件都在脚本同目录的 data/ 下（基于 __file__ 解析，无绝对路径、无上层路径）。
"""
import os
import re
import collections
import socket
import sys
import io
import json
import time
import random
import gzip
import calendar
import threading
import urllib.parse
import urllib.request
import urllib.error
import statistics
import zlib
from pathlib import Path

try:                      # Unix（Termux / Linux / macOS）：跨进程 flock
    import fcntl
except ImportError:       # Windows：只保证进程内互斥
    fcntl = None

import config as bot_config          # 同目录 data/config.txt（纯文本、带注释，零依赖）
bot_config.apply()                   # 补进环境变量；已存在的 env 优先、不被覆盖

# ----------------------------- 配置 -----------------------------
# 所有路径都基于「脚本自身所在目录」解析：整个文件夹拷到手机任意位置都能跑，
# 不依赖当前工作目录、不写死盘符、也不出现 ../ 上层路径。
HERE = Path(__file__).resolve().parent
DATA_DIR = HERE / "data"
CACHE_FILE = DATA_DIR / "cache.json"
PACE_FILE = DATA_DIR / "pace.json"
# 只记录「用户查过的名称 -> 命中的 WM slug」，不是全站索引；物品名固定，永久有效。
SLUG_FILE = DATA_DIR / "slug.json"

# 数据源根地址：默认官方 API。若你的网络需要走代理 / 镜像，改 data/config.txt 的 WM_API_BASE 即可。
API = (os.environ.get("WM_API_BASE") or "https://api.warframe.market").rstrip("/")
UA = "wm-bot-python/0.1 (+local Warframe Market price bot)"
HEADERS = {
    "accept": "application/json",
    "Platform": "pc",
    "Language": "zh-hans",
    "User-Agent": UA,
}
# 拍卖搜索默认批次只回 100 条且排序不定，正常价位挂单（如 65p）常被挤出；
# 固定按价格升序，保证低价在售单稳定进入这 100 条（实测 price_asc 有效，page 参数被 WM 忽略）。
RIVEN_AUCTION_SORT = "price_asc"

SOURCE = os.environ.get("WM_SOURCE", "warframe")   # warframe（真实访问） | mock（离线假数据）

# 离线 mock 故意失败次数（仅测试重试/报错路径用）：WM_MOCK_FAIL=N 让前 N 次 mock 取数抛错。
# 例：WM_MOCK_FAIL=99 模拟源一直挂 -> 走 4 次重试 -> error；WM_MOCK_FAIL=2 模拟前 2 次失败、第 3 次成功。
MOCK_FAIL = int((os.environ.get("WM_MOCK_FAIL", "0") or 0))

# ---- 时间规则（用户硬性要求，禁止用改时间的方式规避）----
# 同域名访问间隔统一 3~5 秒（用户规则：所有项目 3~5 秒）。
# 真实源 warframe：所有时间下限锁死，env 只允许「调高」（更保守），压低一律无效。
# 离线 mock：仍模拟"访问同域名"，【同样真等 3~5 秒礼貌间隔】，以演示真实行为；
#   mock 下也不允许把 WM_MIN_GAP / WM_MAX_GAP 调小（_clamp 一律锁死硬下限）。
#   即：节流间隔永不快进，只有"失败重试等待"可在 mock 下调小。
REAL = SOURCE != "mock"
HARD_MIN_GAP = 3.0                      # 同域名访问间隔下限 3 秒（用户统一规则：所有项目 3~5 秒）
HARD_MAX_GAP = 5.0                      # 同域名访问间隔上限 5 秒
# 缓存新鲜度不是硬规则，由 WM_CACHE_MINUTES（分钟）配置，见下方 CACHE_MINUTES。
HARD_MICRO_S = [60, 180, 420]           # 失败重试 1/3/7 分钟
HARD_MACRO_S = 3600                     # 4 次全失败后间隔 1 小时


def _clamp(name, default, hard, cast=float):
    """env 只能把时间调大；小于硬下限一律 clamp 回硬下限。

    真实源与 mock 演示都不例外：同域名 3~5 秒节流不可快进（演示真实才能反映上线问题）。
    只有「失败重试等待」允许在 mock 下快进（见 MICRO_WAITS），两者互不相干。
    """
    try:
        v = cast(os.environ.get(name, str(default)))
    except (ValueError, TypeError):
        v = default
    return max(v, hard)


MIN_GAP = _clamp("WM_MIN_GAP", 3, HARD_MIN_GAP)
MAX_GAP = _clamp("WM_MAX_GAP", 5, HARD_MAX_GAP)
if MAX_GAP < MIN_GAP:
    MAX_GAP = MIN_GAP
# 缓存新鲜度：单位「分钟」，默认 60；改同目录 data/config.txt 的 WM_CACHE_MINUTES 即可（如 15）。
def _env_int(name, default, lo=0):
    try:
        return max(lo, int(float(os.environ.get(name, default))))
    except (ValueError, TypeError):
        return default


CACHE_MINUTES = _env_int("WM_CACHE_MINUTES", 60)
STALE_MS = CACHE_MINUTES * 60 * 1000
# 单次 HTTP 超时（秒）。超时就立刻明确报错，绝不让机器人主线程一直挂着假死。
HTTP_TIMEOUT = _env_int("WM_HTTP_TIMEOUT", 15, lo=3)
MACRO_WAIT_MS = int(_clamp("WM_MACRO_WAIT", 3600, HARD_MACRO_S, int)) * 1000
_env_micro = os.environ.get("WM_MICRO_WAITS")
_micro = None
if _env_micro is not None:
    try:
        _micro = [int(x) for x in _env_micro.split(",")]
    except (ValueError, TypeError):
        _micro = None

if REAL:
    # 真实源 warframe：失败重试 1/3/7 分钟锁死，env 只能调高、压低无效
    MICRO_WAITS = [
        max(HARD_MICRO_S[i], (_micro[i] if (_micro and i < len(_micro)) else HARD_MICRO_S[i]))
        for i in range(len(HARD_MICRO_S))
    ]
else:
    # 离线 mock：默认快进重试等待（1/2/3 秒），只演示"4 次重试"结构、不卡 11 分钟；
    # 想看真实节奏可设 WM_MICRO_WAITS=60,180,420。注意：同域名 5~9 秒节流仍真等，不快进。
    MICRO_WAITS = _micro if (_micro and len(_micro) >= 3) else [1, 2, 3]

MAX_ATTEMPTS = 4


# ----------------------------- 小工具 -----------------------------
def load_json(p, default):
    # utf-8-sig：手机编辑器手工改过 data/*.json 时可能带 BOM，带 BOM 也要能读
    try:
        with open(p, "r", encoding="utf-8-sig") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(p, obj):
    """原子写 JSON：先写临时文件再 os.replace 替换。

    直接 open(w) 覆盖有两处风险，都会让「节流记录」失准：
    ① 写到一半进程被杀 → 文件残缺，load_json 回退默认值，节流失效；
    ② 两个进程/线程同时读改写 → 后写的覆盖先写的，丢掉刚记录的访问时刻。
    临时文件名带 pid + 线程号，避免并发互相踩。
    参数：p —— 目标路径；obj —— 要写入的对象（需可 JSON 序列化）。
    副作用：在目标同目录产生临时文件，成功后替换目标、失败残留临时文件。
    """
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = "%s.%d.%d.tmp" % (p, os.getpid(), threading.get_ident())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.flush()
        try:
            os.fsync(f.fileno())
        except Exception:
            pass
    os.replace(tmp, p)


def _entry_is_real(entry):
    """缓存条目是否来自真实源。

    离线测试产生的 MockSeller 假价格即使误写进 data/cache.json，也绝不能被
    当成有效缓存秒回给用户；视为无缓存 -> 触发真实联网刷新。
    """
    if not entry or entry.get("status") != "ok" or not entry.get("data"):
        return False
    s = str(entry.get("source", "")).lower()
    return "mock" not in s and "本地测试数据" not in s


# ----------------------------- 运行流程日志 -----------------------------
# 由 qq_official 注入 flog（写进项目外层 logs/<项目>/bot_flow.log）；CLI / 测试未注入时静默。
LOG_HOOK = None


def _log(msg):
    if LOG_HOOK:
        try:
            LOG_HOOK("WM " + str(msg))
        except Exception:
            pass


# --------------------- 礼貌限流（文件持久） ---------------------
# 所有出网（WM / 世界状态 / wiki / 词库 / 特殊任务）共用同一套节流：
#   pace_last_access(domain)  查询某目标上次访问时间（没访问过返回 0.0）
#   pace_record(domain, when) 记录某目标本次访问时间（文件不存在自动建）
#   pace_gate_ex(domain, lo, hi) 阻塞节流：查上次 → 算间隔 → 必要时 sleep → 记录本次
# pace.json 格式：扁平的 {键: 上次访问时间(epoch 秒)}，键有两种：
#   ① 域名键，如 "api.warframe.market"；
#   ② IP 键，如 "ip:47.108.30.20"（前缀 ip: 避免与域名撞键）。
# 【同 IP 的不同域名算同一目标】：实测 worldstate.wf.wiki / arbi.wf.wiki /
# todo.wf.wiki 全解析到 47.108.30.20，本质是同一台服务器；只按域名分键会让
# 三个「域名」各自计时，可能在同一秒内连打这台机器 3 次。所以每次访问同时占
# 用「域名键 + 它解析到的 IP 键」，取两者中最新的时刻算间隔。

_ipv4_re = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")
_IP_CACHE = {}               # 主机名 -> (IPv4 或 None, 解析时刻)
_IP_OK_TTL = 3600.0          # 解析成功缓存 1 小时
_IP_FAIL_TTL = 300.0         # 解析失败缓存 5 分钟（别每 3 秒重试 DNS）
_PACE_SHARDS = 8             # 节流锁分片数：不同目标落不同分片，互不排队
_pace_locks = [threading.Lock() for _ in range(_PACE_SHARDS)]


def _pace_shard_of(keys):
    """把一次访问的目标键映射到节流锁分片号（0 ~ _PACE_SHARDS-1）。

    为什么要分片：以前所有目标共用一把锁，A 目标在锁内 sleep 3~5 秒时，完全不
    相关的 B 目标也只能排队等 A 睡完，白白多等一个间隔。分片后不同目标各用各的
    锁，只有真正共享时间戳的目标才排队。

    分片依据必须【跨进程稳定】：Python 内置 hash() 对字符串带随机种子
    （PYTHONHASHSEED），两个进程对同一个域名可能算出不同分片，锁就失去互斥
    意义。所以用 zlib.crc32。

    优先取 IP 键：同 IP 的不同域名共用一份时间戳（ip: 键），必须落同一分片，
    否则它们会并发改写同一个键；解析失败（keys 里没有 ip: 前缀）时退回域名键，
    此时两者本来就不共享时间戳，各自独立是安全的。
    参数：keys —— _pace_host_keys 返回的键列表。
    返回：分片号 int（0 ~ _PACE_SHARDS-1）。
    副作用：无。
    """
    if not keys:
        return 0
    primary = next((k for k in keys if k.startswith("ip:")), keys[0])
    return zlib.crc32(primary.encode("utf-8")) % _PACE_SHARDS



def resolve_host_ip(host):
    """把主机名解析成 IPv4，供「同 IP 算同一目标」的节流使用。

    - 已经是 IPv4 字面量：原样返回，不发 DNS 查询；
    - 主机名带端口（如 "example.com:8443"）：先剥掉端口再解析；
    - 解析失败：返回 None，调用方退回「只按域名」节流，绝不因为 DNS 失败就跳过等待。
    参数：host —— 主机名或 IPv4（可带端口）。
    返回：IPv4 字符串或 None。
    副作用：首次解析会做一次 DNS 查询并缓存结果（成功 1 小时 / 失败 5 分钟）。
    """
    h = (host or "").strip().lower()
    if not h:
        return None
    if h.count(":") == 1:                    # 带端口；IPv6 字面量含多个冒号，不在这里处理
        h = h.rsplit(":", 1)[0]
    if _ipv4_re.match(h):
        return h
    now = time.time()
    hit = _IP_CACHE.get(h)
    if hit:
        ip, ts = hit
        ttl = _IP_OK_TTL if ip else _IP_FAIL_TTL
        if now - ts < ttl:
            return ip
    try:
        ip = socket.gethostbyname(h)
    except Exception:
        ip = None
    _IP_CACHE[h] = (ip, now)
    return ip


def _pace_host_keys(host):
    """一次访问要占用的全部节流键（域名键 + IP 键）。

    参数：host —— 主机名（可带端口）。
    返回：键列表；解析不到 IP 时只含域名键。
    副作用：可能触发一次 DNS 解析（由 resolve_host_ip 缓存）。
    """
    key = (host or "").strip().lower()
    if not key:
        return []
    if _ipv4_re.match(key):              # 本来就是 IP：只占 ip: 键，不重复写一份裸 IP 键
        return ["ip:" + key]
    keys = [key]
    ip = resolve_host_ip(host)
    if ip and ("ip:" + ip) not in keys:
        keys.append("ip:" + ip)
    return keys


def _pace_last_of_keys(keys):
    """取这些键里【最近一次访问时刻】（epoch 秒）。没记录 / 损坏 / 未来时间返回 0.0。"""
    data = load_json(PACE_FILE, {})
    now = time.time()
    best = 0.0
    for k in keys:
        try:
            v = float(data.get(k, 0.0) or 0)
        except (TypeError, ValueError):
            continue
        if 0 < v <= now and v > best:        # 未来时间 = 时钟回拨，按没访问过处理
            best = v
    return best


def _pace_record_keys(keys, when=None):
    """把这些键的访问时刻一起写回 pace.json，其它键原样保留。"""
    t = float(when) if when is not None else time.time()
    data = load_json(PACE_FILE, {})
    for k in keys:
        data[k] = t
    save_json(PACE_FILE, data)
    return t


def _pace_lock_path(shard=0):
    """跨进程节流锁文件的路径（放主目录，不放 data/）。

    为什么不放 data/：手机 /sdcard 是 fuse，实测两件事都不可行 ——
    ① flock 直接 OSError(38, 'Function not implemented')，跨进程锁静默失效；
    ② 退而用 mkdir 轮询抢锁时，每次 stat 目录要几百毫秒，3~5 秒的等待被拖成
      几十秒（实测 78 秒）。
    主目录（Termux 的 /data/data/.../home、桌面的用户目录）是 ext4 / NTFS，
    flock 又快又可靠，且进程被杀时内核自动释放锁，不会留残留。

    按分片拆成多个锁文件（pace.lock / pace-1.lock ... pace-7.lock）：不同目标
    各用各的文件，跨进程也能真正并行；同分片的目标才排队。分片 0 仍叫
    pace.lock，与旧版本共存时不额外留垃圾。
    可用环境变量 WM_PACE_LOCK_DIR 指定目录（多副本部署想各自独立时用）。
    参数：shard —— 分片号（0 ~ _PACE_SHARDS-1）。
    返回：Path；建不出目录时返回 None（调用方退回进程内互斥）。
    副作用：首次调用会创建锁目录。
    """
    base = (os.environ.get("WM_PACE_LOCK_DIR") or "").strip()
    d = Path(base) if base else (Path.home() / ".cache" / "wf-bot")
    name = "pace.lock" if not shard else "pace-%d.lock" % shard
    try:
        d.mkdir(parents=True, exist_ok=True)
        return d / name
    except Exception:
        return None


class _PaceGuard(object):
    """节流的互斥区间：进程内分片 threading 锁 + 跨进程分片 flock。

    必须把「读上次 → 算等待 → sleep → 写本次」整段都圈进来：否则两个调用方会
    读到同一个旧时刻、各睡同样的时长，然后同时发请求，节流形同虚设。

    锁按目标分片（见 _pace_shard_of）：只有会读写同一批节流键的目标才抢同一把
    锁，不同 IP 的目标各走各的，A 睡 3~5 秒不再拖住 B。
    flock 阻塞等锁，持有者进程被杀时内核自动释放，无残留、无需超时清理。

    已知取舍：pace.json 仍是单文件（整份原子替换）。两个不同分片的调用若恰好
    同时写盘，后写的会覆盖先写的键 —— 丢掉的是「更早的时刻」，方向是让下次等
    得更久（偏保守，不会导致请求过频）。真要彻底消除，得把数据也按分片拆文件，
    那会改动读写路径与既有 data/pace.json 的兼容性，暂不做。
    """

    def __init__(self, shard=0):
        self._shard = int(shard or 0) % _PACE_SHARDS
        self._fh = None

    def __enter__(self):
        _pace_locks[self._shard].acquire()
        self._fh = None
        path = _pace_lock_path(self._shard)
        if path is not None and fcntl is not None:
            try:
                self._fh = open(str(path), "a+")
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX)
            except Exception:
                if self._fh is not None:
                    try:
                        self._fh.close()
                    except Exception:
                        pass
                self._fh = None       # 建不了锁文件：退回进程内互斥，别影响出网
        return self

    def __exit__(self, *exc):
        if self._fh is not None:
            try:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
            try:
                self._fh.close()
            except Exception:
                pass
        _pace_locks[self._shard].release()
        return False
def pace_last_access(domain):
    """查询某目标【上次访问时间】（epoch 秒）。

    - 文件不存在 / 没有该域名记录：返回 0.0（表示没访问过）；
    - 有记录：返回该域名上次访问的真实时刻（秒，epoch）；
    - 记录损坏（非数字）/ 时钟回拨（记录的时间在未来）：也返回 0.0，
      按「没访问过」处理，避免异常久等或跳过节流。
    """
    data = load_json(PACE_FILE, {})
    try:
        last = float(data.get(domain, 0.0) or 0)
    except (TypeError, ValueError):
        return 0.0
    if last <= 0 or last > time.time():
        return 0.0
    return last


def pace_record(domain, when=None):
    """记录某域名【本次访问时间】（epoch 秒）写回 pace.json。

    - when 留空：取【真实当前时间】（time.time()），绝不写未来时间；
    - 文件 / 目录不存在：自动创建（save_json 内部已 mkdir）；
    - 其它域名的记录原样保留，只改这一个域名的键。
    用于「自己已经 sleep 过、只想登记一次访问」的场景；
    pace_gate_ex 内部用 _pace_record_keys 一起写「域名键 + IP 键」。
    注意：这里只写单个域名键、不抢 _PaceGuard（调用方通常已自行串行）；
    要连 IP 键一起登记、并参与跨进程互斥，用 pace_gate_ex。
    """
    return _pace_record_keys([domain], when)


def pace_gate_ex(domain, min_gap, max_gap):
    """通用版：可指定「间隔范围（秒）」的同类节流，写回本机真实当前时间。

    间隔对【同一目标】生效，目标的定义 = 域名，以及该域名解析到的 IP：
    同 IP 的不同域名共用一份时间戳（实测 worldstate.wf.wiki / arbi.wf.wiki /
    todo.wf.wiki 都是 47.108.30.20，本质同一台机器，不能各自计时）。
    - min_gap/max_gap：相邻两次访问该目标的最小/最大间隔（随机取值，避免对齐突刺）；
    - 没访问过（取不到上次时刻）：按完整间隔等待；
    - 时钟回拨（换新设备 / 未校时）时按完整间隔等待，不异常久等、也不跳过节流；
    - 整段「读→算→sleep→写」在 _PaceGuard 里完成，多线程 / 多进程不会同时挤过；
    - 锁按目标分片（_pace_shard_of）：不同 IP 的目标各用各的锁，互不排队。
    参数：domain —— 主机名（可带端口）；min_gap/max_gap —— 间隔下限 / 上限（秒）。
    副作用：可能 sleep 最多 max_gap 秒；写 pace.json；首次会做一次 DNS 解析。
    """
    try:
        lo = float(min_gap)
        hi = float(max_gap)
    except (TypeError, ValueError):
        lo, hi = 3.0, 5.0
    if hi < lo:
        hi = lo
    keys = _pace_host_keys(domain)
    if not keys:
        time.sleep(random.uniform(lo, hi))       # 空主机名：至少别裸奔，等一个完整间隔
        return
    with _PaceGuard(_pace_shard_of(keys)):
        last = _pace_last_of_keys(keys)          # 0.0 = 没访问过 / 回拨 → 按完整间隔等
        gap = random.uniform(lo, hi)
        elapsed = (time.time() - last) if last > 0 else 0.0
        if elapsed < 0:                          # 双保险：回拨时按完整间隔等
            elapsed = 0.0
        wait = max(0.0, gap - elapsed)
        if wait > 0:
            time.sleep(wait)
        _pace_record_keys(keys)                  # sleep 之后取真实当前时间写盘


def pace_gate(domain):
    """WM 专用：固定 3~5 秒同域名节流（保持原行为）。"""
    pace_gate_ex(domain, MIN_GAP, MAX_GAP)


# ----------------------------- HTTP -----------------------------
class ItemNotFound(RuntimeError):
    """WM 明确返回「物品不存在」（404 app.item.notFound）。

    这是确定性错误：物品名写错时重试 4 次也还是 404，不该浪费同域名请求，
    也不该启动 1/3/7 分钟后台重试；直接提示用户改用完整物品名即可。
    """


def http_get(path, params=None, timeout=None):
    """作用：请求 WM API 并解析 JSON，带同域名 3~5 秒节流。

    参数：path = API 路径；params = 查询参数 dict 或 None；timeout = 超时秒数，None 用默认 HTTP_TIMEOUT
          （拉取全量 items 等大响应时传更大的值）。
    返回：解析后的 JSON；404 app.item.notFound 抛 ItemNotFound，其它失败抛 RuntimeError。
    副作用：发网络请求、推进 api.warframe.market 的节流闸门写盘。
    """
    url = API + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    pace_gate("api.warframe.market")
    req = urllib.request.Request(url, headers=HEADERS)
    try:
        with bot_config.urlopen(req, timeout=timeout or HTTP_TIMEOUT) as resp:
            raw = resp.read()
            if resp.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
            return json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "ignore")
        if e.code == 404 and "app.item.notFound" in body:
            raise ItemNotFound(f"物品不存在 {path}")
        raise RuntimeError(f"HTTP {e.code} {body[:200]}")
    except Exception as e:
        raise RuntimeError(f"网络错误 {e}")


# ----------------------------- 离线假数据 -----------------------------
def mock_fetch(type_, name):
    global MOCK_FAIL
    if MOCK_FAIL > 0:
        MOCK_FAIL -= 1
        raise RuntimeError("mock 故意失败（剩余 %d 次）" % MOCK_FAIL)
    base = 8 if type_ == "item" else 500
    # 故意混入三种在线状态（含 1 个 45 天没登录的），演示「在线优先」排序
    orders = []
    now = time.time()
    for i in range(1, 11):
        st = "ingame" if i <= 3 else ("online" if i <= 5 else "offline")
        days = 0 if st != "offline" else (45 if i >= 9 else i)
        row = {
            "seller": f"MockSeller{i}", "price": base + i * 2,
            "quantity": (i % 3) + 1,
        }
        row.update(_status_info(
            st, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - days * 86400))))
        orders.append(row)
    orders, _ = _finish_rows(orders)
    return summarize_selected(select_cheapest_offers(select_reachable_offers(orders)), orders)


# --------------------- 中英文翻译（wiki 来源，本地缓存） ---------------------
# 来源：Warframe 官方英文 wiki（wiki.warframe.com）与灰机中文 wiki（warframe.huijiwiki.com）。
# 注意：这两个 wiki 都启用了 Cloudflare 浏览器验证，纯标准库 urllib 在桌面/手机上【无法自动抓取】；
# 因此把"查过的翻译"落成本地 data/i18n.json（首次运行用 wiki 数据内置一份 starter），
# 运行时只读写本地文件、不依赖外网；联网抓取逻辑仍保留，待网络环境可绕过时使用。
# 武器多有中文名；战甲在中文 wiki 多沿用英文名（故不单列，缺失时回退英文）。
def _i18n_path():
    return DATA_DIR / "i18n.json"

# 首次运行若无 i18n.json，写入这份内置 starter（取自灰机中文 wiki 真实中英对照，
# 武器名已用浏览器后端逐一核对；战甲在灰机用英文标题、无官方中文名，故不收录）。
# 联网抓取被 Cloudflare 挡住时会自动同步全量词库（见 sync_lexicon），亦可直接 edit 这里补条目。
_I18N_SEED = {
    # ---- 武器（灰机有官方中文名，已核对）----
    "boltor":            {"en": "Boltor", "zh": "螺钉步枪", "src": "wiki-seed"},
    "boltor prime":      {"en": "Boltor Prime", "zh": "螺钉步枪Prime", "src": "wiki-seed"},
    "braton":            {"en": "Braton", "zh": "布莱顿", "src": "wiki-seed"},
    "braton prime":      {"en": "Braton Prime", "zh": "布莱顿Prime", "src": "wiki-seed"},
    "latron":            {"en": "Latron", "zh": "拉特昂", "src": "wiki-seed"},
    "latron prime":      {"en": "Latron Prime", "zh": "拉特昂Prime", "src": "wiki-seed"},
    "paris":             {"en": "Paris", "zh": "帕里斯", "src": "wiki-seed"},
    "paris prime":       {"en": "Paris Prime", "zh": "帕里斯Prime", "src": "wiki-seed"},
    "galatine":          {"en": "Galatine", "zh": "迦伦提恩", "src": "wiki-seed"},
    "galatine prime":    {"en": "Galatine Prime", "zh": "迦伦提恩Prime", "src": "wiki-seed"},
    "orthos prime":      {"en": "Orthos Prime", "zh": "欧特鲁斯Prime", "src": "wiki-seed"},
    "tigris":            {"en": "Tigris", "zh": "猛虎", "src": "wiki-seed"},
    "tigris prime":      {"en": "Tigris Prime", "zh": "猛虎Prime", "src": "wiki-seed"},
    "hek":               {"en": "Hek", "zh": "海克", "src": "wiki-seed"},          # 已核对
    "boar":              {"en": "Boar", "zh": "野猪", "src": "wiki-seed"},          # 已核对
    "boar prime":        {"en": "Boar Prime", "zh": "野猪Prime", "src": "wiki-seed"},
    "lanka":             {"en": "Lanka", "zh": "兰卡", "src": "wiki-seed"},          # 已核对
    "lanka prime":       {"en": "Lanka Prime", "zh": "兰卡Prime", "src": "wiki-seed"},
    "rubico":            {"en": "Rubico", "zh": "绝路", "src": "wiki-seed"},         # 已核对
    "rubico prime":      {"en": "Rubico Prime", "zh": "绝路Prime", "src": "wiki-seed"},
    "gram":              {"en": "Gram", "zh": "格拉姆", "src": "wiki-seed"},         # 已核对
    "gram prime":        {"en": "Gram Prime", "zh": "格拉姆Prime", "src": "wiki-seed"},
    "furax":             {"en": "Furax", "zh": "弗拉克斯", "src": "wiki-seed"},      # 已核对
    "karak":             {"en": "Karak", "zh": "卡拉克", "src": "wiki-seed"},        # 已核对
    "dera":              {"en": "Dera", "zh": "德拉", "src": "wiki-seed"},           # 已核对
    "strun":             {"en": "Strun", "zh": "斯特朗", "src": "wiki-seed"},
    "strun prime":       {"en": "Strun Prime", "zh": "斯特朗Prime", "src": "wiki-seed"},
    "burston":           {"en": "Burston", "zh": "伯斯顿", "src": "wiki-seed"},
    "burston prime":     {"en": "Burston Prime", "zh": "伯斯顿Prime", "src": "wiki-seed"},
    "supra":             {"en": "Supra", "zh": "苏普拉", "src": "wiki-seed"},
    "stradavar":         {"en": "Stradavar", "zh": "斯特拉迪瓦", "src": "wiki-seed"},
    "stradavar prime":   {"en": "Stradavar Prime", "zh": "斯特拉迪瓦Prime", "src": "wiki-seed"},
    "sybaris":           {"en": "Sybaris", "zh": "席芭莉丝", "src": "wiki-seed"},
    "sybaris prime":     {"en": "Sybaris Prime", "zh": "席芭莉丝Prime", "src": "wiki-seed"},
    "grakata":           {"en": "Grakata", "zh": "狂鲨", "src": "wiki-seed"},
    "grakata prime":     {"en": "Grakata Prime", "zh": "狂鲨Prime", "src": "wiki-seed"},
    "gorgon":            {"en": "Gorgon", "zh": "灭杀者", "src": "wiki-seed"},
    "gorgon prime":      {"en": "Gorgon Prime", "zh": "灭杀者Prime", "src": "wiki-seed"},
    "corinth":           {"en": "Corinth", "zh": "科林斯", "src": "wiki-seed"},
    "corinth prime":     {"en": "Corinth Prime", "zh": "科林斯Prime", "src": "wiki-seed"},
    "setyr":             {"en": "Setyr", "zh": "塞多", "src": "wiki-seed"},
    "setyr prime":       {"en": "Setyr Prime", "zh": "塞多Prime", "src": "wiki-seed"},
    "drakgoon":          {"en": "Drakgoon", "zh": "碎裂者", "src": "wiki-seed"},
    "drakgoon prime":    {"en": "Drakgoon Prime", "zh": "碎裂者Prime", "src": "wiki-seed"},
    "ignis":             {"en": "Ignis", "zh": "金工火神", "src": "wiki-seed"},
    "daikyu":            {"en": "Daikyu", "zh": "大久和弓", "src": "wiki-seed"},
    "daikyu prime":      {"en": "Daikyu Prime", "zh": "大久和弓Prime", "src": "wiki-seed"},
    "cernos":            {"en": "Cernos", "zh": "西诺斯", "src": "wiki-seed"},
    "cernos prime":      {"en": "Cernos Prime", "zh": "西诺斯Prime", "src": "wiki-seed"},
    "dread":             {"en": "Dread", "zh": "恐惧", "src": "wiki-seed"},
    "bramma":            {"en": "Bramma", "zh": "布拉玛", "src": "wiki-seed"},
    "lenz":              {"en": "Lenz", "zh": "楞次弓", "src": "wiki-seed"},
    "mutalist cernos":   {"en": "Mutalist Cernos", "zh": "异融西诺斯", "src": "wiki-seed"},
    # 注意：战甲在灰机用英文标题、无官方中文名，故此处不收录战甲中文名（沿用英文）。
    # 仅收录「灰机确有官方中文名」的武器；未核实的不收录，避免编造中文名。
}

def _ensure_i18n():
    p = _i18n_path()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if p.exists():
        # 已有本地表：把代码里【新增】的 seed 条目合并进去（不覆盖用户已改/已抓的），
        # 让老用户也自动拿到扩充的翻译表，不用手动删文件。
        data = load_json(p, {"entries": {}})
        entries = data.setdefault("entries", {})
        merged = False
        for k, v in _I18N_SEED.items():
            if k not in entries:
                entries[k] = v
                merged = True
        if merged:
            save_json(p, data)
        return
    save_json(p, {"entries": dict(_I18N_SEED)})

def load_i18n():
    _ensure_i18n()
    return load_json(_i18n_path(), {"entries": {}})

def save_i18n(data):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    save_json(_i18n_path(), data)

def is_cjk(s):
    return any('\u4e00' <= ch <= '\u9fff' for ch in (s or ""))

def _whole_word_in(word, text):
    """作用：判断英文词 word 是否作为「完整词」出现在 text 中（词两边不是英文字母）。

    参数：word = 要找的英文键（可含空格 / 连字符，如 "boltor" / "dual toxocyst"）；
          text = 待查文本（小写化后的用户输入，可能夹中文，如 "毒囊双枪 cori-cronican"）。
    返回：bool，命中完整词返回 True；word 为空或只作为别的英文词的子串返回 False。
    副作用：无，纯字符串判定，不读词库不发请求。
    说明：词边判定用「非 [a-z]」——中文、数字、空格、连字符都算边界，故 "cr" 不会命中
          "cori-cronican"（c 后紧跟 o），但 "boltor" 能命中 "boltor prime set"（后跟空格）。
    """
    if not word:
        return False
    w = word.lower()
    start = 0
    while True:
        i = text.find(w, start)
        if i < 0:
            return False
        left_ok = i == 0 or not text[i - 1].isascii() or not text[i - 1].isalpha()
        j = i + len(w)
        right_ok = j == len(text) or not text[j].isascii() or not text[j].isalpha()
        if left_ok and right_ok:
            return True
        start = i + 1


# 中文规范名里的空格 / 间隔号统一归一（如「赋能·卫士」↔「赋能卫士」）
_ZH_NAME_SEP_RE = re.compile(r"[\s·]+")
_ZH_MODIFIER_MIN_COUNT = 5          # 修饰词族最低词条数，防偶发词误当修饰词
_ZH_NAME_INDEX_CACHE = {}           # 单元素缓存：词库指纹 -> (精确索引, 前置修饰词集, 后置修饰词集)


def _zh_name_index(entries):
    """作用：构建中文规范名精确索引与高频修饰词集合，按词库文件指纹缓存。

    参数：entries = load_i18n() 的 entries 字典。
    返回：(exact_map, prefix_mods, suffix_mods)；exact_map 键为去空格/间隔号的紧凑小写中文名，
          值为原翻译条目；prefix_mods / suffix_mods 为词库里高频出现在首/尾的修饰词集合。
    副作用：只读词库路径 stat 并更新进程内单元素缓存，不写盘、不发网络请求。
    """
    p = _i18n_path()
    try:
        st = p.stat()
        key = (str(p), st.st_mtime_ns, st.st_size, len(entries))
    except OSError:
        key = None
    cached = _ZH_NAME_INDEX_CACHE.get(key) if key is not None else None
    if cached is not None:
        return cached
    exact_map = {}
    lead, trail = collections.Counter(), collections.Counter()
    for v in entries.values():
        zh = (v.get("zh") or "").strip()
        if not zh:
            continue
        compact = _ZH_NAME_SEP_RE.sub("", zh.lower())
        exact_map.setdefault(compact, v)
        toks = _ZH_NAME_SEP_RE.split(zh.lower())
        if len(toks) >= 2:
            lead[toks[0]] += 1
            trail[toks[-1]] += 1
    prefix_mods = frozenset(t for t, n in lead.items()
                            if n >= _ZH_MODIFIER_MIN_COUNT and is_cjk(t))
    suffix_mods = frozenset(t for t, n in trail.items()
                            if n >= _ZH_MODIFIER_MIN_COUNT
                            and (is_cjk(t) or t in ("prime", "set")))
    index = (exact_map, prefix_mods, suffix_mods)
    if key is not None:
        _ZH_NAME_INDEX_CACHE.clear()
        _ZH_NAME_INDEX_CACHE[key] = index
    return index


def _zh_word_order_candidates(compact, prefix_mods, suffix_mods):
    """作用：按词库修饰词前/后置两族，给用户输入生成语序倒装的精确匹配候选。

    参数：compact = 去空格/间隔号的小写输入；prefix_mods = 高频前置修饰词集合；
          suffix_mods = 高频后置修饰词集合。
    返回：候选紧凑中文名列表（顺序即优先级，不含原输入本身）。
    副作用：无（纯字符串处理，只喂 lookup_i18n 做精确匹配，绝不进子串兜底）。
    """
    out = []
    for m in suffix_mods:
        if compact.startswith(m) and len(compact) > len(m) + 1:
            cand = compact[len(m):] + m
            if cand not in out:
                out.append(cand)
    if compact.startswith("primed") and len(compact) > 7:
        cand = compact[6:] + "prime"
        if cand not in out:
            out.append(cand)
    for m in prefix_mods:
        if compact.endswith(m) and len(compact) > len(m) + 1:
            cand = m + compact[:-len(m)]
            if cand not in out:
                out.append(cand)
    return out


def lookup_i18n(token):
    """按英文或中文名（可带多余词）查出翻译条目 {en,zh,src}；查不到返回 None。

    键是英文名（小写），但用户可能输入中文名 —— 这里同时做：
      1) 精确键匹配；2) 中文名精确匹配（含修饰词前/后置语序变体与间隔号归一，
         必须排在子串前，否则 Prime / 赋能等被基础名截胡）；
      3) 英文完整词匹配（词两边非英文字母，不取裸子串）；4) 中文子串匹配。
    这样 `翻译 螺钉步枪`、`翻译 螺钉步枪Prime` 与 `翻译 Boltor` 都能各命中对应条目；
    且紫卡名 `Cori-cronican` 里的 `cr` 不会被当成「星币」缩写抢走整串翻译。
    """
    token = (token or "").strip().lower()
    if not token:
        return None
    entries = load_i18n().get("entries", {})
    if token in entries:
        return entries[token]
    # 中文名精确匹配优先：「螺钉步枪Prime」必须命中 Prime 版，不能被「螺钉步枪」先截胡。
    # 词库中修饰词有前置（赋能·卫士 / 镀层 地狱弹膛）与后置（复仇者 赋能 / 压迫点 Prime /
    # 古纪 H2 遗物）两族，玩家常按英文语序倒装；只对「精确词条」做语序互认，
    # 避免「赋能复仇者」「Prime压迫点」「卫士赋能」落在子串兜底里被短词截胡。
    compact = _ZH_NAME_SEP_RE.sub("", token)
    exact_map, prefix_mods, suffix_mods = _zh_name_index(entries)
    exact_keys = [compact] + _zh_word_order_candidates(compact, prefix_mods, suffix_mods)
    for key in exact_keys:
        v = exact_map.get(key)
        if v:
            return v
    # 子串匹配取「最长命中」：避免 "Boltor Prime Set" 被 "boltor"、
    # "螺钉步枪Prime" 被 "螺钉步枪" 这类基础名截胡。
    # 英文键按「完整词」命中（词边或非字母数字），不再用裸子串：紫卡名
    # "Cori-cronican" 里的 "cr" 会被裸子串当成「星币」缩写抢走整串翻译。
    best, best_len = None, 0
    for k, v in entries.items():
        if k and len(k) > best_len and _whole_word_in(k, token):
            best, best_len = v, len(k)
    if best:
        return best
    best, best_len = None, 0
    for v in entries.values():
        zh = (v.get("zh") or "").lower()
        if zh and zh in token and len(zh) > best_len:
            best, best_len = v, len(zh)
    if best:
        return best
    # 未命中 -> 查全量词库（若已同步过）；词库只做精确匹配，避免短词误命中
    return lookup_lexicon(token)

def translate_zh_to_en(text):
    """中文输入 -> 英文（用于去 WM 查价）。返回英文或 None。"""
    if not is_cjk(text):
        return None
    v = lookup_i18n(text)
    return v.get("en") if v else None

def translate_en_to_zh(en):
    """英文 -> 中文（用于回复展示 / 中文发起指令）。没有则返回 None。"""
    if not en:
        return None
    v = lookup_i18n(en)
    return v.get("zh") if v else None

# 中文部件词 → 英文部件词候选（词库反查用；多候选覆盖战甲/守护用词差异）。
# 词库里部件条目的中文名常为空或与口语不一致（如"头部" vs "头部神经光元"），
# 整串翻译只会命中武器本名、丢掉部件，故按"主体名 + 部件词"拆开反查真实条目。
ZH_PART_WORDS = {
    "头部神经光元": ("neuroptics", "cerebrum"),
    "头部": ("neuroptics", "cerebrum"),
    "神经光元": ("neuroptics", "cerebrum"),
    "机体": ("chassis", "carapace"),
    "外壳": ("carapace", "chassis"),
    "壳甲": ("carapace", "chassis"),
    "系统": ("systems",),
    "蓝图": ("blueprint",),
    "设计图": ("blueprint",),
    "枪管": ("barrel",),
    "机匣": ("receiver",),
    "枪托": ("stock",),
    "握把": ("grip", "handle"),
    "刀刃": ("blade",),
    "剑柄": ("hilt",),
    "护手": ("guard",),
    "装饰": ("ornament",),
    "上肢体": ("upper_limb",),
    "下肢体": ("lower_limb",),
    "圆盘": ("disc",),
    "弓弦": ("string",),
    "套装": ("set",),
    "全套": ("set",),
}
# 英文部件词（供纯英文/中英混排输入按完整词识别部件）。
PART_EN_WORDS = ("cerebrum", "carapace", "chassis", "neuroptics", "systems",
                 "blueprint", "barrel", "receiver", "stock", "grip", "handle",
                 "blade", "hilt", "guard", "ornament", "upper_limb", "lower_limb",
                 "disc", "string", "set")


def resolve_item_parts_name(name):
    """作用：把"物品名 + 部件词"归一为词库里真实存在的完整部件条目英文名。

    参数：name = 用户输入（中文/英文，武器或战甲名后跟部件词，如"死亡魔方 头部"）。
    返回：(英文部件条目名, 中文展示名, None)；无部件词或词库反查不到部件条目时
          返回 (None, None, None)，由调用方回退原逻辑。
    副作用：无，只读本地 i18n 词库，不发网络请求。
    说明：中文部件词常与词库中文名不一致（"头部" vs "头部神经光元"，且守护部件
          中文名为空），整串翻译只命中武器本名丢部件；这里剥出部件词、主体翻英文，
          再按"主体英文名 + 部件英文词"在词库键上反查真实条目，查不到就回退，
          保证普通物品名（如 Torid Prime / 系统重划）零回归。
    """
    name = (name or "").strip()
    low = name.lower()
    part_ens = ()
    body = None
    # 中文部件词按长度降序取最长命中，避免"头部"抢在"头部神经光元"前
    for zh in sorted(ZH_PART_WORDS, key=len, reverse=True):
        if zh in low:
            part_ens = ZH_PART_WORDS[zh]
            body = low.replace(zh, " ", 1).strip()
            break
    if body is None:
        # 英文部件词完整词命中（如 "Dethcube Cerebrum"），避免星币 cr 那种子串误命中
        for en in PART_EN_WORDS:
            if _whole_word_in(en, low):
                part_ens = (en,)
                body = re.sub(r"\b" + re.escape(en) + r"\b", " ", low).strip()
                break
    if not body:
        return None, None, None
    # 主体翻英文（中文走词库，英文原样）；翻译不出来就回退，不臆造条目
    body_en = translate_zh_to_en(body) if is_cjk(body) else body
    if not body_en:
        return None, None, None
    base = body_en.lower().strip()
    # 词库反查：键以主体英文名打头、尾部含部件英文词（完整词），取最短（最精确）。
    # "dethcube prime cerebrum" 这类带 prime 的条目也能命中，不必手工枚举 prime 位置。
    entries = load_i18n().get("entries", {})
    best = None
    for k, v in entries.items():
        kl = k.lower()
        if not kl.startswith(base + " "):
            continue
        tail = kl[len(base) + 1:]
        if any(_whole_word_in(pe, tail) for pe in part_ens):
            if best is None or len(kl) < len(best[0]):
                best = (kl, v.get("en") or k, v.get("zh"))
    if not best:
        return None, None, None
    return best[1], best[2] or name, None


def resolve_query_name(name):
    """把用户输入的名称归一为 (英文查询名, 中文展示名, 错误信息)。
    含中文 -> 查本地翻译表翻成英文；纯英文 -> 尝试取中文展示名（无则 None）。
    先展开末尾 p/pr -> Prime 简写，物品与紫卡共用，避免「压迫点p」查成普通版。
    """
    name = normalize_riven_prime_abbrev(name)
    if is_cjk(name):
        # 部件词查询（"死亡魔方 头部"等）：先按真实部件条目反查，查不到再走原整串翻译。
        part_en, part_zh, _ = resolve_item_parts_name(name)
        if part_en:
            return part_en, part_zh, None
        en = translate_zh_to_en(name)
        if not en:
            return None, None, (
                f"未收录「{name}」的中英对照，请改用 WM 英文名查询（如 Boltor Prime），"
                f"或把中英文名加进 data/i18n.json")
        return en, name, None
    return name, translate_en_to_zh(name), None


# 玩家高频写法：把 Prime 简写成 p / pr 贴在名称后（压迫点p / 托里德 pr / torid p），
# 物品与紫卡共用同一归一；另收常见同音错字（葬名→葬铭），别名独立存 JSON，
# 且只喂提示、绝不介入查询归一（提示与执行分离）。
DEFAULT_RIVEN_TYPO_ALIASES = {"葬名": "葬铭"}
RIVEN_TYPO_ALIASES_FILE = Path(
    os.environ.get("WM_RIVEN_TYPO_ALIASES_FILE") or (DATA_DIR / "riven_typo_aliases.json"))
RIVEN_TYPO_ALIASES_MAX = 200       # 自动学习上限，防误写无限膨胀
KEYWORD_USAGE_FILE = Path(
    os.environ.get("WM_KEYWORD_USAGE_FILE") or (DATA_DIR / "keyword_usage.json"))
KEYWORD_USAGE_MAX = 5000           # 使用量条目上限，防无限膨胀
TYP_HINT_LIMIT = 20                # 关键词错误提示最多列 20 条
_RIVEN_TYPO_ALIASES_CACHE = (None, None)   # (路径, 字典)，路径变化时自动重载
_RIVEN_PRIME_ABBR_CHINESE_RE = re.compile(
    r"^(?P<base>.*[\u4e00-\u9fff])\s*(?P<abbr>pr|p)$", re.I)
_RIVEN_PRIME_ABBR_ASCII_RE = re.compile(
    r"^(?P<base>.*[a-z])\s+(?P<abbr>pr|p)$", re.I)
_RIVEN_TRAILING_PRIME_RE = re.compile(r"\s+prime$", re.I)
_RIVEN_PURE_CJK_RE = re.compile(r"^[\u4e00-\u9fff]+$")


def get_riven_typo_aliases(path=None):
    """作用：读取紫卡查询错字别名表（独立 JSON，带进程内缓存）。

    参数 path: 别名文件路径；None 表示用 RIVEN_TYPO_ALIASES_FILE。
    返回: dict，键为错字、值为正确中文名；文件缺失/损坏时回退内置默认表。
    副作用: 首次读取只读磁盘，不写文件、不发网络请求。
    """
    global _RIVEN_TYPO_ALIASES_CACHE
    p = Path(path) if path else RIVEN_TYPO_ALIASES_FILE
    cached_path, cached = _RIVEN_TYPO_ALIASES_CACHE
    if cached_path == p and cached is not None:
        return cached
    raw = load_json(p, None)
    if not isinstance(raw, dict):
        aliases = dict(DEFAULT_RIVEN_TYPO_ALIASES)
    else:
        aliases = {k: v for k, v in raw.items()
                   if isinstance(k, str) and isinstance(v, str) and k and v}
    _RIVEN_TYPO_ALIASES_CACHE = (p, aliases)
    return aliases


def save_riven_typo_alias(wrong, right, path=None):
    """作用：把一条新确认的「错字→正确名」追加进紫卡别名 JSON（原子写）。

    参数 wrong: 用户写错的中文词；right: 词库中确实存在的正确中文名；
          path: 别名文件路径，None 表示默认路径（测试可传临时路径）。
    返回: bool，True 表示本次确实新增；已存在、超上限或写失败返回 False。
    副作用: 原子覆盖别名 JSON、刷新进程内缓存；写失败只记日志、不影响主流程。
    """
    global _RIVEN_TYPO_ALIASES_CACHE
    p = Path(path) if path else RIVEN_TYPO_ALIASES_FILE
    aliases = dict(get_riven_typo_aliases(p))
    if aliases.get(wrong) == right or wrong in aliases or len(aliases) >= RIVEN_TYPO_ALIASES_MAX:
        return False
    aliases[wrong] = right
    try:
        save_json(p, aliases)
    except Exception as exc:
        _log("紫卡错字别名落盘失败：%s: %s" % (type(exc).__name__, exc))
        return False
    if p == RIVEN_TYPO_ALIASES_FILE:
        _RIVEN_TYPO_ALIASES_CACHE = (p, aliases)
    return True


def get_keyword_usage(path=None):
    """作用：读取关键词历史查询使用量（规范中文名 → 次数）。

    参数 path: 使用量文件路径；None 表示用 KEYWORD_USAGE_FILE。
    返回: dict[str, int]；文件缺失 / 损坏时返回空字典。
    副作用: 只读磁盘，不发网络请求。
    """
    p = Path(path) if path else KEYWORD_USAGE_FILE
    raw = load_json(p, {})
    if not isinstance(raw, dict):
        return {}
    return {k: int(v) for k, v in raw.items()
            if isinstance(k, str) and isinstance(v, (int, float)) and v > 0}


def record_keyword_usage(name, path=None):
    """作用：把一次成功查询的规范中文名使用量 +1。

    参数 name: 词库规范中文名（如「葬铭 Prime」「托里德」）；
          path: 使用量文件路径，None 表示默认路径（测试可传临时路径）。
    返回: int，本次累加后的次数；名称为空或写失败返回原次数（0）。
    副作用: 原子覆盖使用量 JSON；超 KEYWORD_USAGE_MAX 时淘汰次数最少的条目；
            写失败只记日志、不影响主流程。
    """
    key = (name or "").strip()
    if not key:
        return 0
    p = Path(path) if path else KEYWORD_USAGE_FILE
    usage = get_keyword_usage(p)
    count = usage.get(key, 0) + 1
    usage[key] = count
    if len(usage) > KEYWORD_USAGE_MAX:
        for old in sorted(usage, key=lambda k: (usage[k], k))[:len(usage) - KEYWORD_USAGE_MAX]:
            usage.pop(old, None)
    try:
        save_json(p, usage)
    except Exception as exc:
        _log("关键词使用量落盘失败：%s: %s" % (type(exc).__name__, exc))
        return count - 1
    return count


def auto_learn_riven_typo(seed, close, path=None):
    """作用：唯一高置信候选时，把「错字→正确名」自动记进紫卡别名表。

    参数 seed: 归一后的用户查询名（如「葬明 Prime」）；
          close: suggest_close_names 返回的候选中文名列表；
          path: 别名文件路径，None 表示默认路径（测试可传临时路径）。
    返回: (错字, 正确名) 表示本次自动记住；不满足高置信条件返回 None。
    副作用: 命中时原子追加别名 JSON；纯本地判定，不发网络请求。
    说明: 高置信判据 = 候选唯一 + 去掉 Prime 后错字与候选均为纯中文、等长、
          首字相同、仅单字替换 + 错字不是词库本体名 + 候选在词库可翻译。
    """
    if len(close) != 1:
        return None
    wrong = _RIVEN_TRAILING_PRIME_RE.sub("", (seed or "").strip()).strip()
    right = _RIVEN_TRAILING_PRIME_RE.sub("", close[0].strip()).strip()
    if not wrong or not right or wrong == right:
        return None
    if not (_RIVEN_PURE_CJK_RE.match(wrong) and _RIVEN_PURE_CJK_RE.match(right)):
        return None
    if len(wrong) < 2 or len(wrong) != len(right) or wrong[0] != right[0]:
        return None
    if sum(1 for a, b in zip(wrong, right) if a != b) != 1:
        return None
    entries = load_i18n().get("entries", {})
    if any((v.get("zh") or "").strip() == wrong for v in entries.values()):
        return None
    if not translate_zh_to_en(right):
        return None
    if save_riven_typo_alias(wrong, right, path):
        return wrong, right
    return None


def normalize_riven_prime_abbrev(name):
    """把名称末尾的 Prime 简写 p / pr 展开成 Prime（物品与紫卡共用，不替换同音错字）。

    参数 name: 用户输入的物品 / 紫卡查询名（如「压迫点p」「葬名 pr」「torid p」）。
    返回: 归一后的名称字符串；无简写时原样返回。
    副作用: 无（纯字符串处理，不发网络请求）。
    说明: 函数名沿用历史命名，现由 resolve_query_name 与 resolve_riven_weapon_name
          共同调用；简写须前接中文或由空格分隔的英文词，避免把英文词尾字母误当简写。
          同音错字只用于纠错提示（见 keyword_typo_hints），绝不在这里自动改写后
          直接执行查询——真查询必须由用户自己发正确名称才算明确意图。
    """
    text = (name or "").strip()
    m = _RIVEN_PRIME_ABBR_CHINESE_RE.match(text) or _RIVEN_PRIME_ABBR_ASCII_RE.match(text)
    if not m:
        return text
    return m.group("base").strip() + " Prime"


def resolve_riven_weapon_name(name):
    """紫卡查询专用：把「武器名+紫卡名」整体归一为武器名（紫卡名无翻译，须剥掉）。

    参数：name = 用户输入的紫卡查询名（中文武器名 / 英文武器名 / 中英混排，
          后面可能粘着无中文翻译的紫卡随机名，如 Cori-cronican / Riven / Feva-toxido，
          也可带玩家 Prime 简写 p / pr 或同音错字，如「葬名p」）。
    返回：(英文武器名, 中文展示名, 错误信息)——中文走翻译表；纯英文用完整词匹配
          提取词库命中的武器名（紫卡名无翻译被跳过），提取不到则原样返回。
    副作用：无，只查本地词库，不发网络请求。
    说明：只对紫卡路径使用——物品查询不能用它，否则 Torid Prime 这类物品名
          会被基础名截胡（紫卡按武器族归档，Prime 归到基础武器本就无害）。
    """
    name = normalize_riven_prime_abbrev(name)
    if is_cjk(name):
        return resolve_query_name(name)
    # 纯英文 / 中英混排：完整词匹配取最长的武器名。紫卡随机名不在词库、被跳过；
    # 合法多词武器名（Boltor Prime Set）本身是完整词库键，取最长命中整体保住。
    entries = load_i18n().get("entries", {})
    best_en, best_zh, best_len = None, None, 0
    for k, v in entries.items():
        if k and len(k) > best_len and _whole_word_in(k, name.lower()):
            best_en, best_zh, best_len = v.get("en"), v.get("zh"), len(k)
    if best_en:
        return best_en, best_zh, None
    return name, translate_en_to_zh(name), None


def _translate_reply(title, en, zh, note):
    """翻译指令统一回复：只给名称对照，并明确 wiki 正文（获取方式/材料）不在此提供。"""
    zh_disp = zh or "（无官方中文名，wiki 沿用英文）"
    head = f"🔤 {title}：{en}" + (f" / {zh}" if zh else "")
    u_en = urllib.parse.quote(en)
    u_zh = urllib.parse.quote(zh or en)
    return (f"{head}\n英文：{en}\n中文：{zh_disp}\n"
            f"想看获取方式 / 锻造材料等 wiki 正文，请点：\n"
            f"官方英文：https://wiki.warframe.com/w/{u_en}\n"
            f"灰机中文：https://warframe.huijiwiki.com/wiki/{u_zh}\n"
            f"（{note}；仅名称翻译，页面正文不在机器人内）")


def translate_command(name):
    """翻译 <名称>：只做中↔英【名称翻译】。

    明确边界：wiki 页面本身还有获取方式、锻造材料等大量正文，机器人抓不到
    （两站 Cloudflare + 模板化页面），所以本指令不假装在查 wiki，只给名称对照
    和两个 wiki 链接，正文请用户自己点开看。对外只有「翻译」这一个指令，没有 wiki 指令。
    """
    name = (name or "").strip()
    if not name:
        return ("用法：翻译 <英文名或中文名>，例如  翻译 Boltor  /  翻译 螺钉步枪\n"
                "作用：只做名称的中↔英翻译；之后 WM/ZK 也能直接用中文名查价。\n"
                "说明：wiki 页面的获取方式、锻造材料等正文机器人抓不到，请点回复里的链接查看。\n"
                "翻译 同步：联网拉全量中英对照词库（一次即可，之后查询不再联网）。")
    if name.lower() in ("同步", "sync", "更新", "update"):
        ok, msg = sync_lexicon()
        return msg
    data = load_i18n()
    entries = data.setdefault("entries", {})
    key = name.lower()
    # 1) 先看本地缓存（内置 starter / 用户手加 / 已抓取 / 已同步的全量词库）
    v = lookup_i18n(name)
    if v:
        en = v.get("en") or name
        return _translate_reply("名称翻译", en, v.get("zh"), f"来源：{v.get('src')}")
    # 2) 本地没有 -> 走 wiki 的 MediaWiki /api.php 机器接口取名称（住宅 IP 通常能过，机房 IP 会被 Cloudflare 拦）
    res = _wiki_fetch(name)
    if res:
        entries[key] = {"en": res["en"], "zh": res["zh"], "src": "wiki-live"}
        save_i18n(data)
        return _translate_reply("名称翻译（wiki 接口抓取并缓存）",
                                res["en"] or name, res["zh"], "已写入 data/i18n.json")
    # 3) wiki 被挡 -> 兜底：首次自动联网同步全量词库（GitHub raw，无 Cloudflare，实测可达）
    if not _lexicon_path().exists():
        ok, msg = sync_lexicon()
        if ok:
            v = lookup_lexicon(name) or lookup_i18n(name)
            if v:
                return _translate_reply("已从词库联网查到并缓存",
                                        v.get("en") or name, v.get("zh"),
                                        "来源：WFA_Lexicon 中英对照词库")
    # 4) 全失败：如实说明，不编造中文名
    return (f"⚠️ 本地翻译表与词库都没有「{name}」，且 wiki 接口被站点浏览器验证（Cloudflare）挡住，"
            f"无法自动获取名称翻译。\n可试：翻译 同步（重拉全量词库）；或把中英文名告诉我加进 data/i18n.json；"
            f"或直接用 WM 英文名查询。\n（获取方式/材料等 wiki 正文机器人不提供，请点 wiki 链接查看）")

WIKI_HEADERS = {
    "accept": "application/json, text/plain, */*",
    "accept-language": "zh-CN,zh;q=0.9,en;q=0.8",
    "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
}

def _wiki_fetch(name):
    """自动抓取 wiki 中英文对照。走灰机 MediaWiki 官方 /api.php 机器接口
    （正确做法：返回结构化 JSON，不是抓网页 HTML）；遵守同域名 3~5 秒节流。
    返回 {"en":..., "zh":...}（无官方中文名时 zh 为 None）；被挡/超时/不存在返回 None。
    流程：① 按名直查 langlinks；② 直查未命中（页面不存在）则走搜索接口找正确标题再查。
    说明：Cloudflare 会拦「机房 IP + 非浏览器」的请求（本沙箱即如此，返回 403）；
    在用户自家电脑/手机（住宅 IP）上通常能正常过，故保留为 live 兜底。"""
    try:
        r = _wiki_api_langlinks(name)
    except urllib.error.HTTPError:
        return None  # 被 Cloudflare 拦（机房 IP）
    if r is _WIKI_MISSING:
        # 直查没页面 -> 用搜索接口找近似标题（用户可能只记得碎片名，如 士顿/伯斯顿）
        cand = _wiki_api_search(name)
        if cand:
            try:
                r2 = _wiki_api_langlinks(cand)
            except urllib.error.HTTPError:
                return None
            if isinstance(r2, dict):
                return r2
        return None
    return r

_WIKI_MISSING = object()  # langlinks 查询里页面不存在的标记（区别于被挡）

def _wiki_api_langlinks(name):
    """查某标题的规范标题 + 英文 langlink。
    返回 dict {en,zh}；页面不存在返回 _WIKI_MISSING；被 Cloudflare 拦抛 HTTPError。"""
    pace_gate("warframe.huijiwiki.com")
    params = {
        "action": "query", "format": "json",
        "titles": name, "prop": "langlinks",
        "lllang": "en", "redirects": "1",
    }
    url = "https://warframe.huijiwiki.com/api.php?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers=WIKI_HEADERS)
    with bot_config.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        raw = resp.read()
        if resp.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
    data = json.loads(raw.decode("utf-8", "ignore"))
    pages = (data.get("query") or {}).get("pages") or {}
    for pid, pg in pages.items():
        if pg.get("missing") is not None or "title" not in pg:
            return _WIKI_MISSING  # 页面不存在
        canonical = pg.get("title") or name
        en = None
        for ll in (pg.get("langlinks") or []):
            if ll.get("lang") == "en":
                en = ll.get("*")
                break
        if is_cjk(canonical):
            zh = canonical
            en = en or name
        else:
            en = canonical
            zh = None  # 战甲类：wiki 沿用英文名，无官方中文名
        return {"en": en, "zh": zh}
    return _WIKI_MISSING

def _wiki_api_search(name):
    """MediaWiki 搜索接口（list=search）：用近似/碎片名找真实页面标题。
    返回最佳候选标题字符串；被挡/无结果返回 None。"""
    try:
        pace_gate("warframe.huijiwiki.com")
        params = {
            "action": "query", "format": "json",
            "list": "search", "srsearch": name, "srlimit": "5",
        }
        url = "https://warframe.huijiwiki.com/api.php?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers=WIKI_HEADERS)
        with bot_config.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            raw = resp.read()
            if resp.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
        data = json.loads(raw.decode("utf-8", "ignore"))
        hits = (data.get("query") or {}).get("search") or []
        for h in hits:
            t = h.get("title")
            if t:
                return t
    except Exception:
        return None
    return None


# --------------------- 中英对照大词库（WFA_Lexicon / GitHub raw，无 Cloudflare）---------------------
# 背景：wiki 两站都启用了 Cloudflare，机房 IP / 非浏览器请求一律 403；
# 而 GitHub raw 对标准库 urllib 直连可达（实测 200）。故引入社区维护的
# WFA_Lexicon 中英对照词库作为「100% 能联网」的兜底源。
# 首次同步后写入 data/lexicon.json，之后运行时纯本地、零外网、手机可用。
# 可用环境变量 WM_LEXICON_BASE 换成 Gitee 等镜像（国内网络不稳时）。
def _lexicon_path():
    return DATA_DIR / "lexicon.json"

LEXICON_BASE = (os.environ.get("WM_LEXICON_BASE") or
                "https://raw.githubusercontent.com/Richasy/WFA_Lexicon/master").rstrip("/")
LEXICON_DOMAIN = "raw.githubusercontent.com"
_LEXICON_FILES = ("WF_Dict.json", "WF_Sale.json")
_LEXICON_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
               "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
# WM 官方 items 全量中英对照作为社区词库的补充源（社区源缺新武器时兜底，如 凤殁=Phenmor）。
# 只在「翻译 同步」这一主动构建缓存的动作里拉一次，不在查价链路调用；走 http_get 的 3~5 秒节流。
_WFM_ITEMS_PATH = "/v2/items"
# 全量 items 响应体约数 MB（3893 条带图标字段），查价的 15s 超时不够，同步专用放宽到 40s。
_WFM_ITEMS_TIMEOUT = _env_int("WM_ITEMS_TIMEOUT", 40, lo=15)
_WFM_ITEMS_SRC = "wfm-items"
_BLUEPRINT_EN_SUFFIX = " Blueprint"
_BLUEPRINT_ZH_SUFFIX = " 蓝图"
_BLUEPRINT_SLUG_SUFFIX = "_blueprint"

def _lexicon_fetch_json(fn):
    pace_gate(LEXICON_DOMAIN)   # 同域名 3~5 秒节流（与 wiki 分开计）
    url = LEXICON_BASE + "/" + fn
    req = urllib.request.Request(url, headers={
        "User-Agent": _LEXICON_UA, "Accept": "application/json, */*"})
    with bot_config.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        raw = resp.read()
        if resp.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
    return json.loads(raw.decode("utf-8", "ignore"))

def _norm_en(s):
    s = re.sub(r"\s+", " ", (s or "").strip())
    # 词库部分条目是全大写英文（RHINO / ASH PRIME NEUROPTICS），规范成正常大小写再展示
    if s and s.isupper() and re.search(r"[A-Z]", s):
        s = s.title()
    return s

def _lexicon_build(dict_rows, sale_rows):
    """词库 -> {英文小写: {en, zh, src, slug?}}。
    规则（重要）：
      - 战甲（type=Warframe）在中文 wiki / 游戏内均无官方中文名，词库里的
        「犀牛/咖喱/毒妈」是社区俗称，一律不收，zh 置 None，避免编造中文名；
      - zh 与 en 相同（忽略大小写）视为「词库沿用英文」，同样不算中文名；
      - Dict 的中文名干净（螺钉步枪/海克），用作展示名；
      - Sale 带 search=WM 查询码，仅补 slug 与英文索引，中文名带「一套」等
        部件后缀不用于展示（其独有条目 zh 置 None）。
    """
    out = {}
    stat = {"warframe_no_zh": 0, "slugs": 0}
    for row in (dict_rows or []):
        en = _norm_en(row.get("en"))
        if not en:
            continue
        key = en.lower()
        typ = row.get("type") or ""
        zh = _norm_en(row.get("zh"))
        if typ == "Warframe":
            stat["warframe_no_zh"] += 1
            zh = ""
        elif zh and zh.lower() == en.lower():
            zh = ""
        if key not in out:
            out[key] = {"en": en, "zh": zh or None, "src": "wfa-lexicon"}
        elif zh and not out[key].get("zh"):
            out[key]["zh"] = zh
    for row in (sale_rows or []):
        en = _norm_en(row.get("en"))
        slug = _norm_en(row.get("search"))
        if not en:
            continue
        key = en.lower()
        if key in out:
            if slug and not out[key].get("slug"):
                out[key]["slug"] = slug
                stat["slugs"] += 1
        else:
            # Sale 独有条目：中文名含「一套」等后缀，不作为展示名，仅建英文/slug 索引
            out[key] = {"en": en, "zh": None, "src": "wfa-lexicon", "slug": slug or None}
            if slug:
                stat["slugs"] += 1
    return out, stat

def wm_items_fetch():
    """作用：从 WM 官方 v2/items 拉全量物品对照原始列表，供社区源缺词时兜底。

    参数：无。
    返回：items 列表（list[dict]，每条含 slug 与 i18n 中英 name）；失败抛异常。
    副作用：发一次网络请求到 api.warframe.market（经 http_get 的同域名 3~5 秒节流）。
    """
    payload = http_get(_WFM_ITEMS_PATH, timeout=_WFM_ITEMS_TIMEOUT)
    return payload.get("data") or []


def wm_items_build_entries(items):
    """作用：把 WM items 原始列表转成 英文小写->{en,zh,src,slug} 对照，蓝图条目额外补武器本体键。

    参数：items = wm_items_fetch 返回的 items 列表。
    返回：对照 dict；对「XX 蓝图 / XX Blueprint」条目额外生成去后缀的本体键（凤殁蓝图→Phenmor/凤殁），
          因为 WM 紫卡按武器本体归档，查「凤殁」必须能翻到本体名 Phenmor；已存在的键不覆盖。
    副作用：无（纯字符串转换，不读词库、不发请求、不写文件）。
    """
    entries = {}
    for row in items or []:
        i18n = row.get("i18n") or {}
        en = _norm_en((i18n.get("en") or {}).get("name"))
        zh = _norm_en((i18n.get("zh-hans") or {}).get("name"))
        slug = _norm_en(row.get("slug"))
        if not en:
            continue
        key = en.lower()
        if key not in entries:
            entries[key] = {"en": en, "zh": zh or None, "src": _WFM_ITEMS_SRC, "slug": slug or None}
        # 蓝图补本体：WM 紫卡按武器本体归档，查「凤殁」要翻到 Phenmor 而非 Phenmor Blueprint。
        if en.endswith(_BLUEPRINT_EN_SUFFIX):
            base_en = en[:-len(_BLUEPRINT_EN_SUFFIX)].strip()
            base_zh = zh[:-len(_BLUEPRINT_ZH_SUFFIX)].strip() if zh.endswith(_BLUEPRINT_ZH_SUFFIX) else None
            base_slug = slug[:-len(_BLUEPRINT_SLUG_SUFFIX)] if slug.endswith(_BLUEPRINT_SLUG_SUFFIX) else None
            base_key = base_en.lower()
            if base_key not in entries:
                entries[base_key] = {"en": base_en, "zh": base_zh,
                                     "src": _WFM_ITEMS_SRC, "slug": base_slug}
    return entries


def sync_lexicon():
    """联网拉全量词库并落盘：社区源(WFA_Lexicon) + WM 官方 items，任一成功即可。返回 (是否成功, 摘要文本)。

    参数：无。
    返回：(bool, str)——成功标志与摘要；两源各自独立，社区源(GitHub raw，国内常波动)失败时
          WM items 仍可单独完成同步，失败源在摘要里如实说明。
    副作用：发网络请求（各域名各自 3~5 秒节流）、写 data/lexicon.json 与 data/i18n.json。
    """
    entries = {}
    stat = {"warframe_no_zh": 0}
    d = s = []
    community_error = ""
    # 社区源：Dict + Sale 两次请求，中间 pace_gate 真等 3~5s。
    try:
        d = _lexicon_fetch_json(_LEXICON_FILES[0])
        s = _lexicon_fetch_json(_LEXICON_FILES[1])
        built, bstat = _lexicon_build(d, s)
        if built:
            entries.update(built)
            stat.update(bstat)
    except Exception as e:
        community_error = f"社区源失败：{e}"
    # WM 官方 items：社区源缺新武器时兜底；两源独立，任一成功就不算同步失败。
    wfm_count = 0
    wfm_added = 0
    wfm_error = ""
    try:
        wfm_items = wm_items_fetch()
        wfm_count = len(wfm_items)
        for k, v in wm_items_build_entries(wfm_items).items():
            if k not in entries:                     # 先到者优先：社区源在前则保留其对照
                entries[k] = v
                wfm_added += 1
    except Exception as e:
        wfm_error = f"WM items 失败：{e}"
    if not entries:
        return False, f"词库同步失败：两源都不可用（{community_error}；{wfm_error}）"
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    save_json(_lexicon_path(), {"entries": entries, "syncedAt": time.time(),
                             "source": LEXICON_BASE})
    # 同步结果合并进 i18n.json（不覆盖用户手工/已抓取的条目）
    data = load_i18n()
    mine = data.setdefault("entries", {})
    added = 0
    for k, v in entries.items():
        if k not in mine:
            mine[k] = {"en": v["en"], "zh": v.get("zh"), "src": v.get("src", "wfa-lexicon")}
            added += 1
    if added:
        save_i18n(data)
    return True, (f"✅ 词库同步完成：Dict {len(d)} 条 / Sale {len(s)} 条，"
                  f"WM items {wfm_count} 条补充 {wfm_added} 条；"
                  f"生成 {len(entries)} 条对照，新增写入 {added} 条；"
                  f"战甲 {stat.get('warframe_no_zh', 0)} 条按无中文名处理；"
                  f"{community_error}{wfm_error}"
                  f"已缓存到 data/lexicon.json 与 data/i18n.json，之后查询不再联网。")

def lookup_lexicon(token):
    """词库精确匹配（英文键 / 中文名 / WM slug），不做模糊，避免短词误命中。"""
    t = (token or "").strip().lower()
    if not t:
        return None
    entries = load_json(_lexicon_path(), {"entries": {}}).get("entries", {})
    if t in entries:
        return entries[t]
    for v in entries.values():
        zh = (v.get("zh") or "").lower()
        if zh and zh == t:
            return v
        slug = (v.get("slug") or "").lower()
        if slug and slug == t:
            return v
    return None


# --------------------- 名称 → slug（纯文本变换，不拉全站清单）---------------------
def slugify(name):
    """把用户输入的名称规范化成 WM 的 url_name，只做文本变换、不发任何请求。

    基础 slug 规则是「小写 + 非字母数字变下划线」：Boltor Prime -> boltor_prime。
    注意：基础 slug 不一定是可交易条目，实际请求见 item_slug_candidates() 的候选探测。
    因此不需要预先拉取 /v2/items 全量物品清单；缓存也只按用户实际查过的
    「类型:名称」建立（见 cache.json），不对全站物品做任何预取。
    """
    s = (name or "").strip().lower()
    s = re.sub(r"[^a-z0-9]+", "_", s)
    return re.sub(r"_+", "_", s).strip("_")


def item_slug(name):
    return slugify(name)


# 名称里已经带部件 / 套装词时，不再补 _set 后缀（如 "Boltor Prime Blueprint"）。
_PART_RE = re.compile(
    r"\b(?:set|blueprint|bp|systems|chassis|neuroptics|cerebrum|carapace|"
    r"barrel|receiver|stock|blade|handle|grip|hilt|guard|ornament|pouch|"
    r"link|string|upper_limb|lower_limb|head|disc|star|套装|全套)\b", re.I)


def item_slug_candidates(name):
    """只针对用户输入的这【一个】名称生成少量候选 slug，绝不拉全站物品清单。

    WM 上 Prime 战甲 / 武器的可交易条目是「套装 / 部件」，父名称
    （Boltor Prime -> boltor_prime）在订单接口里返回 404 app.item.notFound；
    真正有订单的是 boltor_prime_set。故按常见后缀做有限探测。
    每个候选都是一次独立 HTTP 请求，逐次经过 pace_gate 的 3~5 秒同域名节流。

    11-25 用户拍板：普通版武器 / 战甲在 WM 大多【不可交易】（burston、
    excalibur 等 404），用户查「伯斯顿」要能自动落到「伯斯顿P」——
    非 prime 输入补第三个候选 base_prime_set。它排在最后，正常命中
    本名 / _set 的查询不会多花任何请求；只有前面全部 404 才多发一次探测。
    """
    base = item_slug(name)
    if not base:
        return []
    low = (name or "").lower()
    if _PART_RE.search(low):
        return [base]
    if "prime" in low:
        # Prime 系列最常见是整套，优先探测可让多数查询只发 1 个请求
        cands = [base + "_set", base]
    else:
        cands = [base, base + "_set", base + "_prime_set"]
    out = []
    for c in cands:
        if c not in out:
            out.append(c)
    return out


def _save_slug(key, slug):
    """记住这次命中的 slug：以后同一物品直接发 1 个请求，不必再探测。"""
    m = load_json(SLUG_FILE, {})
    if m.get(key) != slug:
        m[key] = slug
        save_json(SLUG_FILE, m)


def riven_slug(name):
    # 紫卡按武器族归档，去掉 Prime / p 变体（Tigris Prime -> tigris）
    stripped = re.sub(r"\b(prime|p)\b", "", (name or "").lower(), flags=re.I)
    return slugify(stripped)


# --------------------- 紫卡词条筛选（ZK <武器> <词条简写>） ---------------------
# 用户只写中文简写（如「双爆多」），这里翻成 wfm 拍卖里的 url_name。
# 一个简写可对应多个词条，用「词条组」表示：组内 OR（命中任一即算该组），组间 AND。
# slug 取自 /v2/riven/attributes 实测值；基伤 / 攻速在拍卖里有新旧两套写法，同时列出兼容。
RIVEN_STAT_ALIASES = {
    # 暴击
    "双爆": [("critical_chance",), ("critical_damage",)],
    "爆率": [("critical_chance",)],
    "暴击": [("critical_chance",)],
    "爆伤": [("critical_damage",)],
    "暴击伤害": [("critical_damage",)],
    "滑暴": [("critical_chance_on_slide_attack",)],
    # 输出核心
    "多": [("multishot",)],
    "多重": [("multishot",)],
    "基伤": [("base_damage_/_melee_damage", "base_damage", "melee_damage")],
    "伤害": [("base_damage_/_melee_damage", "base_damage", "melee_damage")],
    # 手感 / 射速
    "攻速": [("fire_rate_/_attack_speed", "fire_rate", "attack_speed")],
    "射速": [("fire_rate_/_attack_speed", "fire_rate", "attack_speed")],
    "换弹": [("reload_speed",)],
    "弹匣": [("magazine_capacity",)],
    "弹药": [("ammo_maximum",)],
    "后坐": [("recoil",)],
    "范围": [("range",)],
    "穿透": [("punch_through",)],
    "弹速": [("projectile_speed",)],
    # 触发 / 持续
    "触发": [("status_chance",)],
    "触发时间": [("status_duration",)],
    # 物理 / 元素
    "切割": [("slash_damage",)],
    "冲击": [("impact_damage",)],
    "穿刺": [("puncture_damage",)],
    "火": [("heat_damage",)],
    "冰": [("cold_damage",)],
    "电": [("electric_damage",)],
    "毒": [("toxin_damage",)],
    "病毒": [("viral",)],
    "腐蚀": [("corrosive",)],
    "毒气": [("gas",)],
    "磁力": [("magnetic",)],
    "辐射": [("radiation",)],
    "爆炸": [("blast",)],
    "元素": [("heat_damage", "cold_damage", "electric_damage", "toxin_damage",
             "viral", "corrosive", "gas", "magnetic", "radiation", "blast")],
    # 对阵营
    "对G": [("damage_vs_grineer",)],
    "对C": [("damage_vs_corpus",)],
    "对I": [("damage_vs_infested",)],
    # 近战
    "处决": [("finisher_damage",)],
    "连击": [("combo_duration",)],
    "重击": [("melee_damage_on_heavy_attack",)],
}

# 拆分时按长度从长到短匹配，避免「触发」先吃掉「触发时间」。
_RIVEN_STAT_KEYS = sorted(RIVEN_STAT_ALIASES, key=len, reverse=True)


def _peel_riven_stat_aliases(token):
    """从词条串尾部反复剥最长的中文简写。

    参数：token = 末尾一段文本（如「双爆多」）。
    返回：(剩余前缀, 简写列表)；一个都剥不掉时返回 (token, [])。
    """
    rest = token or ""
    picked = []
    while rest:
        for key in _RIVEN_STAT_KEYS:
            if rest.endswith(key):
                picked.insert(0, key)
                rest = rest[:-len(key)]
                break
        else:
            break
    return rest, picked


def split_riven_stat_filter(text):
    """把「武器名 + 词条简写」拆开：ZK 布拉玛 双爆多 → 布拉玛 / 双爆多。

    参数：text = ZK 后面的整串（可空格分隔，也可连写）。
    返回：(武器名, 词条组列表, 简写标签)；没带词条时返回 (原文, [], "")。
    副作用：无，只查本地中英词库。
    安全性：剥完后武器名翻不出中文名时不拆，保持「ZK <武器名>」原有行为，
            避免把「寒冰」这类以简写字结尾的武器名误剥成词条。
    """
    raw = (text or "").strip()
    if not raw:
        return raw, [], ""
    # 注意：这里不能先用 translate_zh_to_en(整串) 判断「整串就是武器名」——
    # 它按子串最长匹配，「布拉玛 双爆多」会被翻成 Bramma，词条就永远拆不出来。
    tokens = raw.split()
    picked = []
    while tokens:
        rest, keys = _peel_riven_stat_aliases(tokens[-1])
        if not keys:
            break
        picked = keys + picked
        if rest:
            tokens[-1] = rest
            break
        tokens.pop()
    weapon = " ".join(tokens).strip()
    if not picked or not weapon:
        return raw, [], ""
    if is_cjk(weapon) and not translate_zh_to_en(weapon):
        return raw, [], ""
    groups, seen = [], set()
    for key in picked:
        for group in RIVEN_STAT_ALIASES[key]:
            if group not in seen:          # 「双爆 爆率」这类重复词条只算一次
                seen.add(group)
                groups.append(group)
    return weapon, groups, "+".join(picked)


# --------------------- 卖家在线状态：排序 / 可联系性 ---------------------
# WM 返回的每条订单 / 拍卖都带卖家状态：ingame（游戏中）、online（在线）、offline（离线）。
# 离线卖家的报价常常是几个月前挂的，号可能早已 2035（封禁）或弃坑——价格看着低却根本买不到。
# 排序规则（用户要求）：游戏中 → 在线 → 离线；同组内仍按价格从低到高；
# 离线且超过 WM_OFFLINE_STALE_DAYS 天没登录的再沉到最后（基本等于联系不上）。
STATUS_RANK = {"ingame": 0, "online": 1, "offline": 2}
RANK_UNKNOWN = 3                  # 老缓存 / 缺字段：不特殊对待，仍按价格排
STATUS_MARK = {"ingame": "🟢", "online": "🔵", "offline": "⚪"}
STATUS_TEXT = {"ingame": "游戏中", "online": "在线", "offline": "离线"}
OFFLINE_STALE_DAYS = _env_int("WM_OFFLINE_STALE_DAYS", 30)

_ISO_RE = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})[T ](\d{1,2}):(\d{2}):(\d{2})")


def _iso_ts(s):
    """WM 的 ISO 时间（...Z / +00:00 / 带毫秒）→ epoch 秒；解析不了返回 None。"""
    m = _ISO_RE.match(str(s or "").strip())
    if not m:
        return None
    try:
        y, mo, d, hh, mm, ss = (int(x) for x in m.groups())
        return calendar.timegm((y, mo, d, hh, mm, ss, 0, 0, 0))
    except (ValueError, OverflowError):
        return None


def _status_info(status, last_seen):
    """统一卖家状态：rank 越小越靠前；stale=True 表示离线且太久没登录（多半买不到）。"""
    st = (status or "").strip().lower()
    if st not in STATUS_RANK:
        st = ""
    ts = _iso_ts(last_seen)
    days = None
    if ts is not None:
        days = max(0, int((time.time() - ts) // 86400))
    stale = bool(st == "offline" and days is not None
                 and OFFLINE_STALE_DAYS > 0 and days >= OFFLINE_STALE_DAYS)
    return {"status": st, "rank": STATUS_RANK.get(st, RANK_UNKNOWN),
            "lastSeenTs": ts, "days": days, "stale": stale}


def _order_sort_key(r):
    # 先按「现在能不能联系上」分组，组内价格从低到高；离线很久没登录的沉底。
    # 紫卡里没有一口价、只有起拍价的（bidOnly）排在同组后面：起拍 1 铂金不是能直接买到的价。
    return (r.get("rank", RANK_UNKNOWN), 1 if r.get("stale") else 0,
            1 if r.get("bidOnly") else 0, r.get("price") or 0)


def _finish_rows(rows):
    """统一排序 + 汇总各状态条数（供回复概览行用）。

    参数：rows = 原始挂单列表（原地排序，含 status/stale）。
    返回：(rows, stats)——rows 按「能否联系→离线时长→能否一口价→价格」排好序，
          stats 是 ingame/online/offline/unknown/stale 各状态条数。
    副作用：原地排序入参 rows（调用方后续用的是同一列表）。
    """
    rows.sort(key=_order_sort_key)
    stats = {"ingame": 0, "online": 0, "offline": 0, "unknown": 0, "stale": 0}
    for r in rows:
        st = r.get("status") or "unknown"
        stats[st] = stats.get(st, 0) + 1
        if r.get("stale"):
            stats["stale"] += 1
    return rows, stats


def select_reachable_offers(rows):
    """挑出游戏中/在线、可联系上的报价（离线与太久没登录的一律排除）。

    参数：rows = 挂单列表（每项含 rank/status/stale，来自 _status_info）。
    返回：rank<=1 且非 stale 的报价列表（不改动入参、不改顺序）。
    副作用：无（纯筛选）。
    """
    return [r for r in rows
            if r.get("rank", RANK_UNKNOWN) <= 1 and not r.get("stale")]


def select_cheapest_offers(offers, limit=10):
    """从可联系报价里取价格最低的若干条，作为回复里列出的明细。

    参数：offers = select_reachable_offers 的结果（游戏中/在线、非 stale）；
          limit = 最多列几条（写死 10）。
    返回：按价格升序排列的最低 limit 条报价；不足 limit 条时按实有条数返回。
          仅竞价（bidOnly，起拍价不是能直接买到的价）排在同价后面，但数量不足时仍会补入。
    副作用：无（纯筛选 + 排序，不改动入参 offers）。
    """
    by_price = sorted(offers, key=lambda r: (r.get("price") or 0,
                                             1 if r.get("bidOnly") else 0))
    return by_price[:limit]


def compute_price_stats(offers):
    """按全部可联系报价算参考价：最低/中位/最多人的价/平均/最高（比单条报价更有参考意义）。

    参数：offers = select_reachable_offers 的结果（游戏中/在线、非 stale）。
    返回：dict，含 min/median/mode/mode_count/average/highest/sample_count；
          统计样本优先「能一口价买到」的报价（bidOnly=False），一条都没有才用全部报价，
          避免 1 铂金起拍价把中位/平均拉歪；offers 为空时各价为 None、计数为 0。
          众数并列时取较低价（参考价宁可保守）。
    副作用：无（纯统计）。
    """
    buyable = [r["price"] for r in offers if not r.get("bidOnly")]
    prices = buyable or [r["price"] for r in offers]
    if not prices:
        return {"min": None, "median": None, "mode": None, "mode_count": 0,
                "average": None, "highest": None, "sample_count": 0}
    freq = collections.Counter(prices)
    top = max(freq.values())
    mode = min(p for p, c in freq.items() if c == top)
    return {
        "min": min(prices),
        "median": int(statistics.median(prices)),
        "mode": mode,
        "mode_count": top,
        "average": int(sum(prices) / len(prices)),
        "highest": max(prices),
        "sample_count": len(prices),
    }


def summarize_selected(selected, full_rows):
    """把明细 10 条 + 参考价统计组装成统一的 result 数据段（物品/紫卡查询共用）。

    参数：selected = select_cheapest_offers 的结果（游戏中/在线里最低 10 条）；
          full_rows = 收窄前的完整挂单列表（stats 概览仍按它算，含离线总数）。
    返回：{"price","median","unit","count","orders","stats","totalCount",
          "stats_ref"} 的数据段字典；price 仍为默认最低可买价，
          stats_ref 为 compute_price_stats 的参考价统计（基于全部可联系报价）。
    副作用：无（纯组装）。
    """
    stats = {"ingame": 0, "online": 0, "offline": 0, "unknown": 0, "stale": 0}
    for r in full_rows:
        st = r.get("status") or "unknown"
        stats[st] = stats.get(st, 0) + 1
        if r.get("stale"):
            stats["stale"] += 1
    ref = compute_price_stats(select_reachable_offers(full_rows))
    buyable = [r["price"] for r in selected if not r.get("bidOnly")]
    prices = buyable or [r["price"] for r in selected]
    return {
        "price": prices[0] if prices else None,
        "median": ref["median"],
        "unit": "铂金",
        "count": len(selected),
        "orders": list(selected),
        "stats": stats,
        "totalCount": len(full_rows),
        "stats_ref": ref,
    }


# ----------------------------- 取数 -----------------------------
# 查询变体：群友常写「0洗」「满级」修饰词，对应 WM 订单/拍卖的筛选维度。
# variant 取值：None（不筛，默认）/ "reroll0"（紫卡 0 洗）/ "rank5"（赋能满级）/ "radiant"（遗物光辉）。
VARIANT_LABELS = {
    "reroll0": "0洗",
    "rank5": "满级",
    "radiant": "光辉(满级)",
}


def parse_variant(name):
    """从查询名里剥出变体修饰词，返回 (剩余名字, variant)。

    参数：name = 查询名（可含「0洗」「满级」前缀，如「0洗托里德」「满级 赋能」）。
    返回：(str, str|None) —— 剩余名字（已 strip）与 variant 常量；无修饰词时 variant 为 None。
    副作用：无，纯字符串处理。不判断合法物品类型，类型由调用方按 type 决定。
    """
    rest = (name or "").strip()
    for token, variant in (("0洗", "reroll0"), ("满级", "rank5")):
        if rest.lower().startswith(token):
            return rest[len(token):].strip(), variant
    return rest, None


def _order_matches_variant(order, variant, is_relic=False):
    """判断一条 WM 订单是否符合变体筛选（action 层，纯函数）。

    参数：order = WM /v2/orders/item 的单条订单 dict；
          variant = VARIANT_LABELS 里的取值或 None；is_relic = 该物品是否为遗物。
    返回：bool，符合返回 True；variant 为 None 时一律 True。
    副作用：无。
    """
    if not variant:
        return True
    # 遗物没有等级（rank 恒为 None），用户说的「满级遗物」= 精炼到光辉 radiant。
    if is_relic:
        return str(order.get("subtype") or "").lower() == "radiant"
    if variant == "rank5":
        return order.get("rank") == 5
    if variant == "radiant":
        return str(order.get("subtype") or "").lower() == "radiant"
    return True


def fetch_item(name, variant=None):
    if SOURCE == "mock":
        pace_gate("api.warframe.market")   # 离线演示也遵守同域名 3~5 秒礼貌间隔（演示真实行为）
        return mock_fetch("item", name)

    key = f"item:{name.lower()}"
    cached = load_json(SLUG_FILE, {}).get(key)
    cands = []
    if cached:
        cands.append(cached)              # 上次命中的 slug 优先，通常 1 个请求就够
    for s in item_slug_candidates(name):
        if s not in cands:
            cands.append(s)
    if not cands:
        raise ItemNotFound(f"「{name}」不是有效英文物品名，请用 WM 英文名（如 Boltor Prime Set）")

    tried = []
    for slug in cands:
        tried.append(slug)
        _log(f"尝试订单 slug={slug}（{len(tried)}/{len(cands)}）")
        try:
            # 只查用户要的这 1 个物品；http_get 内每次都先过 3~5 秒节流
            j = http_get(f"/v2/orders/item/{slug}")
        except ItemNotFound:
            continue                       # 仅「明确物品不存在」才试下一个候选；
                                           # 超时 / 5xx / 429 一律立即失败，绝不继续打源
        orders = [o for o in (j.get("data") or []) if o.get("type") == "sell"]
        _save_slug(key, slug)
        if not orders:
            raise RuntimeError(f"「{name}」(slug={slug}) 当前无在售订单")
        # 变体筛选（rank5 / radiant）：遗物走 subtype=radiant，赋能走 rank=5。
        if variant:
            is_relic = "relic" in slug.lower()
            orders = [o for o in orders if _order_matches_variant(o, variant, is_relic)]
            if not orders:
                label = "光辉" if is_relic else VARIANT_LABELS.get(variant, variant)
                raise RuntimeError(f"「{name}」当前没有「{label}」的在售订单")
        rows = []
        for o in orders:
            price = o.get("platinum")
            if price is None:
                continue
            u = o.get("user") or {}
            row = {
                "seller": u.get("ingameName", "?"),
                "price": price,
                "quantity": o.get("quantity", 1),
            }
            row.update(_status_info(u.get("status"), u.get("lastSeen")))
            rows.append(row)
        if not rows:
            raise RuntimeError(f"「{name}」(slug={slug}) 订单无有效价格")
        rows, _ = _finish_rows(rows)
        reachable = select_reachable_offers(rows)
        # 变体筛选后若可达卖家为空（稀缺品类如光辉遗物常全是离线挂单），放宽到全部订单，
        # 否则会出现「查到了却显示无数据」。价格照报，但注记说明卖家离线、可能联系不上。
        offline_fallback = bool(variant and not reachable and rows)
        picked = reachable if reachable else (rows if offline_fallback else [])
        data = summarize_selected(select_cheapest_offers(picked), rows)
        if offline_fallback:
            data["offlineOnly"] = True
        _log(f"slug 命中 {slug}，已记入局部缓存（下次只发 1 个请求）")
        # Prime 回退注记：用户输入不含 prime 但命中的是 *_prime_set，说明普通版
        # 在 WM 不可交易、已自动落到 Prime 整套——必须说清，不然用户以为查的是原词。
        if "prime" not in (name or "").lower() and slug.endswith("_prime_set"):
            data["filterNote"] = f"普通版「{name}」在 WM 上不可交易，已自动查 Prime 整套价格"
            # 交易短语必须写实际成交物（游戏里 Burston 买不了）：slug 转显示名，
            # 中文优先查词库；词库按「伯斯顿 Prime 套装」这种形态存、没有
            # "Burston Prime Set" 直译，查不到就用「中文名 + Prime 套装」拼装。
            data["fallbackEn"] = slug.replace("_", " ").title()
            zh_base = translate_en_to_zh(name) or name
            data["fallbackZh"] = (translate_en_to_zh(data["fallbackEn"])
                                  or f"{zh_base} Prime 套装")
        data["url"] = f"https://warframe.market/items/{slug}"   # WM 网页（具体物品页）
        if variant:
            label = "光辉" if "relic" in slug.lower() else VARIANT_LABELS.get(variant, variant)
            note = f"筛选：{label}"
            if data.get("offlineOnly"):
                note += "（卖家均离线，价格仅供参考，可能联系不上）"
            data["filterNote"] = (data["filterNote"] + "；" + note) if data.get("filterNote") else note
        return data
    raise ItemNotFound(
        f"「{name}」在 WM 找不到对应可交易物品（已试：{', '.join(tried)}）。"
        "请用 WM 上的完整物品名，例如 Boltor Prime Set / Boltor Prime Blueprint / Saryn Prime Systems")


def fetch_riven(name, stat_groups=None, stat_label="", variant=None):
    """拉某把武器的紫卡拍卖，可按词条组与变体筛选。

    参数：name = 武器英文名；
          stat_groups = 词条组列表（每组是 url_name 元组，组内 OR、组间 AND），
                        None / 空表示不筛词条（老行为）；
          stat_label = 用户输入的简写标签（只用于回复里展示筛选条件）；
          variant = 变体筛选常量，"reroll0" 表示只留 0 洗（re_rolls==0）的紫卡，
                    None 表示不筛（老行为）。
    返回：与 fetch_item 同结构的 dict，另含 filterNote（筛选摘要，不筛时没有该键）。
    副作用：发一次网络请求到 api.warframe.market（经同域名 3~5 秒节流）。
    """
    if SOURCE == "mock":
        pace_gate("api.warframe.market")   # 离线演示也遵守同域名 3~5 秒礼貌间隔（演示真实行为）
        return mock_fetch("riven", name)
    slug = riven_slug(name)
    if not slug:
        raise RuntimeError(f"「{name}」不是有效英文武器名，请用 WM 英文武器名（如 Tigris）")
    j = http_get("/v1/auctions/search", {"type": "riven", "weapon_url_name": slug,
                                          "sort_by": RIVEN_AUCTION_SORT})
    auctions = j.get("payload", {}).get("auctions") or []
    if not auctions:
        raise RuntimeError(f"「{name}」当前无紫卡拍卖")
    rows = []
    scanned = 0                     # 该武器有有效价格的拍卖条数（词条筛前）
    for a in auctions:
        if a.get("closed"):          # 已流拍的拍卖挂着也没意义，直接跳过
            continue
        buyout = a.get("buyout_price")
        price = buyout if buyout is not None else a.get("starting_price")
        if price is None:
            continue
        # 0 洗筛选：re_rolls==0（未洗练过的紫卡）；WM 拍卖 item 自带该字段。
        if variant == "reroll0":
            rerolls = (a.get("item") or {}).get("re_rolls")
            if rerolls is not None and rerolls != 0:
                continue
        ow = a.get("owner") or {}
        row = {
            "seller": ow.get("ingame_name", "?"),
            "price": price,
            "quantity": a.get("quantity", 1),
            "bidOnly": buyout is None,      # 只有起拍价、没有一口价：不是能直接买到的价
        }
        row.update(_status_info(ow.get("status"), ow.get("last_seen")))
        scanned += 1
        if stat_groups:
            # 拍卖词条自带 url_name，直接按简写对应的 slug 集合判命中，不依赖归一化表。
            attr_names = {str(x.get("url_name", "")).lower()
                          for x in ((a.get("item") or {}).get("attributes") or [])}
            hit = sum(1 for g in stat_groups if attr_names & set(g))
            if hit == 0:
                continue
            row["hitCount"] = hit
        rows.append(row)
    filter_note = ""
    if stat_groups:
        full = [r for r in rows if r.get("hitCount", 0) >= len(stat_groups)]
        partial = [r for r in rows if r.get("hitCount", 0) < len(stat_groups)]
        note = f"筛选：{stat_label or '指定词条'}（全命中 {len(full)} 条"
        if partial:
            cheap = ([r["price"] for r in partial if not r.get("bidOnly")]
                     or [r["price"] for r in partial])
            note += f"；部分命中 {len(partial)} 条，最低 {min(cheap)} 铂金"
        note += f"；该武器在售 {scanned} 条）"
        filter_note = note
        rows = full
        if not rows:
            # 全命中为空：宁可只报筛选摘要，也不拿「部分命中」的最低价冒充足价。
            return {
                "price": None, "median": None, "unit": "铂金", "count": 0,
                "orders": [], "stats": {},
                "url": f"https://warframe.market/auctions/riven/{slug}",
                "filterNote": filter_note,
            }
    if not rows:
        if variant == "reroll0":
            raise RuntimeError(f"「{name}」当前没有 0 洗紫卡在售（该武器 {scanned} 条拍卖均有洗练）")
        raise RuntimeError(f"「{name}」拍卖无有效价格")
    rows, _ = _finish_rows(rows)
    result = summarize_selected(select_cheapest_offers(select_reachable_offers(rows)), rows)
    result["url"] = f"https://warframe.market/auctions/riven/{slug}"   # WM 网页（紫卡拍卖页）
    if variant == "reroll0":
        extra = f"筛选：0洗（该武器在售 {scanned} 条）"
        filter_note = (filter_note + "；" + extra) if filter_note else extra
    if filter_note:
        result["filterNote"] = filter_note
    return result


def query_riven_filtered(name, stat_groups, stat_label=""):
    """ZK <武器> <词条>：带词条筛选的紫卡查询（现查，不走查询缓存）。

    参数：name = 武器名（中英均可）；stat_groups = 词条组；stat_label = 简写标签（展示用）。
    返回：与 query 同结构的 result（served=fresh / error）。
    副作用：发一次 wm 网络请求；不读写 cache.json——带词条的组合太散，缓存只会串味。
    """
    typo = typo_query_error(name, "riven")
    if typo:
        return typo
    en_name, zh_disp, err = resolve_riven_weapon_name(name)
    if err:
        return {"served": "error", "entry": None, "error": True,
                "errorMsg": err, "retrying": False, "permanent": True}
    try:
        data = fetch_riven(en_name, stat_groups, stat_label)
    except Exception as exc:
        return {"served": "error", "entry": None, "error": True,
                "errorMsg": str(exc), "retrying": False, "permanent": True}
    entry = {
        "type": "riven", "name": en_name, "zh": zh_disp, "data": data,
        "source": data.get("url") or API,
        "lastUpdated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "ts": int(time.time() * 1000), "status": "ok",
    }
    return {"served": "fresh", "entry": entry, "en": en_name, "zh": zh_disp}


def query_variant(type_, name, variant):
    """带变体筛选的查询（0洗紫卡 / 满级赋能 / 光辉遗物）：现查，不走查询缓存。

    参数：type_ = "riven" 或 "item"；name = 中文/英文物品名；variant = 变体常量。
    返回：与 query 同结构的 result（served=fresh / error）；错误时 permanent=True。
    副作用：发一次 wm 网络请求（经同域名节流）；不读写 cache.json——变体组合太散，缓存只会串味。
    """
    typo = typo_query_error(name, type_)
    if typo:
        return typo
    # 紫卡名无翻译、常粘在武器名后（Torid Riven），走专用解析剥掉；物品名保持原解析。
    resolver = resolve_riven_weapon_name if type_ == "riven" else resolve_query_name
    en_name, zh_disp, err = resolver(name)
    if err:
        return {"served": "error", "entry": None, "error": True,
                "errorMsg": err, "retrying": False, "permanent": True}
    try:
        if type_ == "riven":
            data = fetch_riven(en_name, variant=variant)
        else:
            data = fetch_item(en_name, variant=variant)
    except Exception as exc:
        return {"served": "error", "entry": None, "error": True,
                "errorMsg": str(exc), "retrying": False, "permanent": True}
    entry = {
        "type": type_, "name": en_name, "zh": zh_disp, "data": data,
        "source": data.get("url") or API,
        "lastUpdated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "ts": int(time.time() * 1000), "status": "ok",
    }
    return {"served": "fresh", "entry": entry, "en": en_name, "zh": zh_disp}


# --------------------- 后台刷新状态锁（0/1 文件） ---------------------
def lock_path(key):
    safe = "".join(c if c.isalnum() else "_" for c in key.lower())
    return DATA_DIR / f"bg_refresh_{safe}.lock"


def acquire_lock(key):
    """原子获取锁：内容非 1 则写 1 返回 True；已是 1 返回 False（已有刷新在跑）。"""
    p = lock_path(key)
    try:
        if p.read_text(encoding="utf-8").strip() == "1":
            return False
    except Exception:
        pass
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    p.write_text("1", encoding="utf-8")
    return True


def release_lock(key):
    try:
        lock_path(key).write_text("0", encoding="utf-8")
    except Exception:
        pass


def reset_all_locks():
    """进程启动时调用：清掉上次可能崩溃残留的 1（新进程没有任何后台刷新在跑）。"""
    try:
        if DATA_DIR.exists():
            for f in DATA_DIR.glob("bg_refresh_*.lock"):
                f.write_text("0", encoding="utf-8")
    except Exception:
        pass


# ----------------------------- 刷新 -----------------------------
def _write_cache(type_, name, result):
    """把一次成功的取数写进本地缓存（只写用户实际查过的「类型:名称」）。"""
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    # 来源显示为 WM 完整网址（具体物品/紫卡页面），mock 模式给本地数据标记
    src = result.get("url") or ("https://warframe.market" if SOURCE == "warframe"
                                else f"mock（{name} 本地测试数据）")
    entry = {
        "type": type_, "name": name, "zh": translate_en_to_zh(name),
        "data": result, "source": src,
        "lastUpdated": now_iso, "ts": int(time.time() * 1000), "status": "ok",
    }
    c = load_json(CACHE_FILE, {"entries": {}})
    c.setdefault("entries", {})[f"{type_}:{name.lower()}"] = entry
    save_json(CACHE_FILE, c)
    return {"served": "fresh", "entry": entry, "fresh": True}


def refresh_once(type_, name):
    """单次取数（不重试）：成功写缓存返回 fresh；失败返回 error。

    每次取数都经过 pace_gate 的 3~5 秒同域名节流（真实源与 mock 都一样）。
    失败时绝不写缓存、绝不拿旧数据顶包。
    """
    fetch = fetch_item if type_ == "item" else fetch_riven
    t0 = time.time()
    try:
        result = fetch(name)
        if not (result and (result.get("price") is not None or result.get("orders"))):
            raise RuntimeError("源站返回空数据")
        _log(f"刷新成功 type={type_} name={name} 耗时={time.time()-t0:.1f}s，已写入缓存")
        return _write_cache(type_, name, result)
    except ItemNotFound as e:
        _log(f"刷新失败（确定性：物品名不存在）type={type_} name={name} 原因={e}")
        return {"served": "error", "entry": None, "error": True,
                "errorMsg": str(e), "retrying": False, "permanent": True}
    except Exception as e:
        _log(f"刷新失败 type={type_} name={name} 耗时={time.time()-t0:.1f}s 原因={e}")
        return {"served": "error", "entry": None, "error": True,
                "errorMsg": str(e), "retrying": False}


def do_refresh(type_, name):
    """CLI 用：阻塞跑满 1/3/7 分钟重试（最多 4 次），人工等得起；机器人不调这个。"""
    last = None
    for i in range(MAX_ATTEMPTS):
        if i > 0:
            w = MICRO_WAITS[i - 1] if i - 1 < len(MICRO_WAITS) else 60
            _log(f"第 {i + 1}/{MAX_ATTEMPTS} 次重试前等待 {w}s")
            time.sleep(w)
        r = refresh_once(type_, name)
        if r.get("served") == "fresh" or r.get("permanent"):
            return r          # 物品名不对，重试 4 次也还是 404，别浪费同域名请求
        last = r
    return last or {"served": "error", "entry": None, "error": True, "errorMsg": "无数据"}


def retry_in_background(type_, name):
    """首次刷新失败后的补救：后台按 1/3/7 分钟继续重试（累计最多 4 次）。

    用户线程立即拿到明确报错，不会假死 11 分钟、也不会错过 QQ 被动回复的 5 分钟窗口；
    后台每次取数仍走 3~5 秒节流，成功后写缓存，用户稍后重发同一条指令即可秒回最新数据。
    0/1 状态锁防止同一物品被重复刷新。
    """
    key = f"{type_}:{name.lower()}"
    if not acquire_lock(key):
        _log(f"已有后台重试在跑，跳过: {key}")
        return False

    def run():
        try:
            for i in range(1, MAX_ATTEMPTS):
                w = MICRO_WAITS[i - 1] if i - 1 < len(MICRO_WAITS) else 60
                _log(f"后台重试 {i + 1}/{MAX_ATTEMPTS}：先等 {w}s（{key}）")
                time.sleep(w)
                if refresh_once(type_, name).get("served") == "fresh":
                    _log(f"后台重试成功，缓存已更新: {key}")
                    return
            _log(f"后台 {MAX_ATTEMPTS} 次全失败，{int(MACRO_WAIT_MS / 1000)}s 内不再重试: {key}")
        finally:
            release_lock(key)

    threading.Thread(target=run, daemon=True, name="wm-retry").start()
    return True


def schedule_refresh(type_, name):
    """[已停用] 早期版本的后台异步刷新，查询链路已不再调用。

    现在「刷新失败后的 1/3/7 分钟重试」走 retry_in_background()；
    0/1 状态锁与 reset_all_locks 仍被它使用，这里只保留兼容入口。
    """
    key = f"{type_}:{name.lower()}"
    if not acquire_lock(key):
        print(f"[wm] 跳过后台刷新（状态锁=1，已有刷新在运行）: {key}", file=sys.stderr)
        return

    def run():
        try:
            do_refresh(type_, name)
        except Exception:
            pass
        finally:
            release_lock(key)

    t = threading.Thread(target=run, daemon=True)
    t.start()


# ----------------------------- 查询 -----------------------------
def query(text_or_cmd, force=False):
    """统一查询入口。
    - 传字符串：按聊天指令解析（WM/ZK/物品/紫卡/报错）；
    - 传 dict {type,name}：直接查。
    返回 result dict（served: fresh/cache/error/help）。
    """
    if isinstance(text_or_cmd, dict):
        type_ = text_or_cmd["type"]
        name = text_or_cmd["name"]
        zh_disp = text_or_cmd.get("zh")
        if type_ == "translate":
            return {"served": "translate", "text": translate_command(name)}
        variant = text_or_cmd.get("variant")
        if variant:
            return query_variant(type_, name, variant)
    else:
        cmd = parse_command(text_or_cmd)
        if not cmd:
            return {"served": "help"}
        if cmd.get("stat_groups"):
            # 带词条筛选：与 QQ 侧同一实现（现查、不进缓存）
            return query_riven_filtered(cmd["name"], cmd["stat_groups"],
                                        cmd.get("stat_label", ""))
        type_ = cmd["type"]
        name = cmd["name"]
        force = bool(force) or bool(cmd.get("force"))
        zh_disp = None
        variant = cmd.get("variant")
        if variant:
            return query_variant(type_, name, variant)

    typo = typo_query_error(name, type_)
    if typo:
        return typo
    # 中文输入 -> 翻成英文再去 WM 查（我们始终以英文查 WM）
    en_name, zh_disp, err = resolve_query_name(name)
    if err:
        return {"served": "error", "entry": None, "error": True,
                "errorMsg": err, "retrying": False, "permanent": True}
    name = en_name

    key = f"{type_}:{name.lower()}"
    c = load_json(CACHE_FILE, {"entries": {}})
    entry = c.get("entries", {}).get(key)
    now = time.time() * 1000
    has_data = _entry_is_real(entry)
    age = (now - entry.get("ts", 0)) if has_data else float("inf")
    # 本机时钟早于缓存时间（换设备 / 时钟回拨）：age 为负，按过期处理，
    # 绝不把旧机器上的缓存当「新鲜数据」秒回给用户。
    if age < 0:
        age = STALE_MS
    stale = age >= STALE_MS

    if force or not has_data or stale:
        # 超间隔 / 强制 / 无数据：阻塞刷新，先更新缓存再回复（不发旧缓存）
        result = do_refresh(type_, name)
    else:
        result = {"served": "cache", "entry": entry, "fresh": False, "stale": False}
    result["en"] = name
    result["zh"] = zh_disp
    return result



def get_cached_or_refresh(type_, name, force=False, variant=None):
    """机器人统一入口：只在用户发起查询时更新。

    参数：type_ = "riven" / "item"；name = 中文/英文物品名；force = 是否强制刷新；
          variant = 变体筛选常量（0洗/满级/光辉），非 None 时现查不缓存。
    返回：result dict（served: fresh/cache/error）；刷新失败立即报错、重试交后台。
    副作用：variant 为空时读写缓存；variant 非空时只发网络请求、不读写缓存。

    - 缓存未超过 WM_CACHE_MINUTES：直接回缓存（不联网）；
    - 超间隔 / 无缓存 / /报错 强制：先做一次联网刷新，成功写缓存后再回复，
      绝不把几天、几个月前的旧缓存当结果发给用户；
    - 刷新失败：立即返回明确报错（不发旧数据），1/3/7 分钟重试交给后台线程，
      避免真实源失败时主线程卡 11 分钟、错过 QQ 被动回复的 5 分钟窗口。
    """
    typo = typo_query_error(name, type_)
    if typo:
        return typo
    # 变体筛选组合太散，不进缓存，直接现查（与词条筛选同一理由）。
    if variant:
        return query_variant(type_, name, variant)
    # 中文输入 -> 翻成英文再查（始终以英文查 WM）；纯英文 -> 取中文展示名
    en_name, zh_disp, err = resolve_query_name(name)
    if err:
        return {"served": "error", "entry": None, "error": True,
                "errorMsg": err, "retrying": False, "permanent": True}
    name = en_name
    key = f"{type_}:{name.lower()}"
    c = load_json(CACHE_FILE, {"entries": {}})
    entry = c.get("entries", {}).get(key)
    now = time.time() * 1000
    has_data = _entry_is_real(entry)
    age = (now - entry.get("ts", 0)) if has_data else float("inf")
    # 换到手机后若本机时钟早于缓存时间戳，age 为负 -> 强制联网刷新，
    # 不能因为「负数 < 间隔」就把几天前的旧缓存发出去。
    if age < 0:
        age = STALE_MS
    if has_data and age < STALE_MS and not force:
        _log(f"缓存命中 {key} 距今={age/60000:.1f}分钟 < {CACHE_MINUTES}分钟，直接回复（不联网）")
        r = {"served": "cache", "entry": entry, "fresh": False, "stale": False}
        r["en"] = name
        r["zh"] = zh_disp
        return r
    if not has_data:
        reason = "无缓存"
    elif force:
        reason = "用户 /报错 强制刷新"
    else:
        reason = f"缓存过期（距今 {age/60000:.1f}分钟 >= {CACHE_MINUTES}分钟）"
    _log(f"{key} {reason}，先联网刷新缓存再回复")
    r = refresh_once(type_, name)
    if r.get("served") == "fresh":
        r["en"] = name
        r["zh"] = zh_disp
        return r
    if r.get("permanent"):
        r["retrying"] = False   # 确定性错误：不启动 1/3/7 分钟后台重试
        _log(f"{key} 物品名不存在，直接提示用户改名，不安排后台重试")
        r["en"] = name
        r["zh"] = zh_disp
        return r
    r["retrying"] = retry_in_background(type_, name)
    r["en"] = name
    r["zh"] = zh_disp
    return r


# 兼容旧引用名；语义已改为「超间隔先刷新缓存再回复，失败立即报错、重试交后台」。
get_cached_or_schedule = get_cached_or_refresh


# ----------------------------- 指令解析 -----------------------------
# 指令触发词全集（parse_command 归类 type 用）：比 qq_common 的触发词集多收 riven/card/物品/item 别名。
# 拆分动作与 qq_common.is_wm_command 共用 wm_split_command_head，避免两处对「无空格连写」判定不一致。
_COMMAND_HEADS_ALL = ("zk", "紫卡", "riven", "card", "wm", "物品", "item", "翻译", "translate", "trans")


def wm_split_command_head(text, triggers):
    """作用：拆出指令开头的触发词与查询名，兼容「触发词紧贴名字」的无空格连写（如 zk凤殁）。

    参数：text = 指令文本（可带前导斜杠，如 "zk凤殁" / "/查询 警报"）；
          triggers = 允许的触发词集合（大小写不敏感，如 {"zk","wm","紫卡"}）。
    返回：(head, name) 二元组——head 为命中的小写触发词、name 为去掉触发词后的查询名（strip）；
          首词没命中且无连写命中时返回 (None, 原文 strip 后)。
    副作用：无（纯字符串处理，不读词库、不发网络请求、不写文件）。
    说明：连写分支按触发词长度降序匹配，避免 trans 抢先命中 translate；只放行 ASCII 缩写，
          中文触发词（紫卡/翻译/物品）紧贴中文名没有明确边界，且「紫卡分析」是独立功能，
          误拆会抢走它的查询，故中文触发词仍要求空格；有空格时按首 token 精确匹配，行为不变。
          连写剩余部分以小写 ASCII 字母开头时视为非指令（如 wmr 的 r、wmz 的 z——群友本意
          不是查询，不该被 wm 前缀吃掉当成物品查）；合法连写的名字首字母大写或为中文（如
          wmBoltor / zk凤殁）。
    """
    raw = (text or "").strip()
    low = raw.lower()
    if low.startswith("/"):
        raw = raw[1:].strip()
        low = raw.lower()
    if not raw:
        return None, ""
    parts = raw.split(None, 1)
    first = parts[0].lower()
    if first in triggers:
        return first, (parts[1].strip() if len(parts) > 1 else "")
    for head in sorted(triggers, key=len, reverse=True):
        # 仅 ASCII 缩写支持无空格连写；中文触发词必须空格分隔（见上「说明」）。
        if head.isascii() and low.startswith(head) and len(raw) > len(head):
            name = raw[len(head):].strip()
            # 剩余以小写 ASCII 字母开头 = 非指令缩写（wmr/wmz），不当连写拆。
            if name[:1].isascii() and name[:1].islower():
                continue
            return head, name
    return None, raw


def parse_command(text):
    """解析一条聊天指令。

    参数：text = 用户原始文本（可带 /报错 前缀）。
    返回：{"type": "riven|item|translate", "name": 查询名, "force": bool}；
          紫卡带词条简写时另含 stat_groups / stat_label（name 只留武器名）；
          无法解析、或只发指令词没带查询名（裸指令）时返回 None。
    """
    t = (text or "").strip()
    force = False
    low = t.lower()
    if low.startswith("/报错") or low.startswith("/report"):
        force = True
        rest = t[3:].strip()
    else:
        rest = t
    rest = rest.lstrip("/").strip()
    head, name = wm_split_command_head(rest, _COMMAND_HEADS_ALL)
    if head is None:
        # 没识别到类型词：整段当作物品名（默认物品）
        type_ = "item"
        name = rest
    elif head in ("zk", "紫卡", "riven", "card"):
        type_ = "riven"
    elif head in ("wm", "物品", "item"):
        type_ = "item"
    else:  # 翻译 / translate / trans
        # 翻译 <名称>：只做中↔英名称翻译。裸「翻译」没带名称 = 裸指令，
        # 与 riven / item 分支同一口径返回 None（入口静默），不送空名去翻译。
        if not name:
            return None
        return {"type": "translate", "name": name, "force": force}
    for p in ("紫卡", "riven", "card", "物品", "item"):
        name = re.sub(rf"^{p}\s*", "", name, flags=re.I).strip()
    # 变体修饰词（0洗 / 满级）：剥出来作为筛选条件，名字只留本体。
    name, variant = parse_variant(name)
    if not name:
        return None
    cmd = {"type": type_, "name": name, "force": force}
    if variant:
        cmd["variant"] = variant
    if type_ == "riven":
        # 词条简写只对紫卡有意义：拆出武器名与词条组，命令本身仍按武器查。
        weapon_name, stat_groups, stat_label = split_riven_stat_filter(name)
        if stat_groups:
            cmd["name"] = weapon_name
            cmd["stat_groups"] = stat_groups
            cmd["stat_label"] = stat_label
    return cmd


# 卖家状态 → 卡片里「昵称」的颜色（用户要求：游戏中红、在线蓝、离线灰）。
# 纯文字回复不受影响，只有白底卡片渲染时才用它给昵称上色。
STATUS_RGB = {
    "ingame": (198, 40, 40),      # 游戏中 → 红色昵称
    "online": (32, 92, 180),      # 在线 → 蓝色昵称
    "offline": (132, 136, 146),   # 离线 → 灰色昵称
}

# ----------------------------- 回复格式化 -----------------------------


def suggest_close_names(seed, limit=3):
    """作用：从本地 i18n 词库找与输入最接近的中文物品/武器名（错字/同音纠错提示）。

    参数 seed: 用户输入的关键词（如「葬名」「托里德普」）；limit: 最多返回几条。
    返回: 中文名列表（按接近程度排序）；无相近或输入过短返回 []。
    副作用: 无（只读本地词库，不发网络请求）。
    说明: 只在命中自有指令且查询失败时调用；用编辑距离 + 共同首字/连续两字约束
          控制误报，避免给不相干输入瞎猜；部件/蓝图条目已排除，只提示本体。
    """
    seed = (seed or "").strip().lower()
    if len(seed) < 2:
        return []
    entries = load_i18n().get("entries", {})
    part_words = ("枪管", "枪机", "蓝图", "一套", "头部", "机身",
                  "系统", "护甲", "场景", "头盔", "枪托", "握把")
    scored = []
    for v in entries.values():
        zh = (v.get("zh") or "").strip()
        en = (v.get("en") or "").strip()
        if not zh or not en or len(zh) < 2 or len(zh) > 16 or zh.lower() == seed:
            continue
        if any(p in zh for p in part_words):
            continue
        zl = zh.lower()
        if abs(len(zl) - len(seed)) > 2:
            continue
        prev = list(range(len(seed) + 1))
        for i, ch in enumerate(zl, 1):
            cur = [i]
            for j, c in enumerate(seed, 1):
                cur.append(min(prev[j] + 1, cur[j - 1] + 1,
                               prev[j - 1] + (0 if ch == c else 1)))
            prev = cur
        dist = prev[-1]
        if dist > (1 if len(seed) <= 3 else 2):
            continue
        same_head = zl[0] == seed[0]
        # 共同双字须含中文：避免靠 " Prime" 这类公共英文后缀把不相干武器拉进来
        same_bigram = any(zl[i:i + 2] == seed[j:j + 2] and is_cjk(zl[i:i + 2])
                          for i in range(len(zl) - 1) for j in range(len(seed) - 1))
        if not (same_head or same_bigram):
            continue
        scored.append((dist, abs(len(zl) - len(seed)), zh))
    scored.sort()
    out, seen = [], set()
    for _, _, zh in scored:
        if zh not in seen:
            seen.add(zh)
            out.append(zh)
        if len(out) >= limit:
            break
    return out


def is_known_zh_name(name):
    """作用：判断输入是否为 i18n 词库中精确存在的中文名。

    参数 name: 待判定名称（大小写不敏感）。
    返回: bool，精确命中返回 True。
    副作用: 无（只读本地词库，不发网络请求）。
    """
    token = (name or "").strip().lower()
    if not token:
        return False
    for v in load_i18n().get("entries", {}).values():
        if (v.get("zh") or "").strip().lower() == token:
            return True
    return False


def _typo_hint_candidate(zh, want_prime):
    """作用：按用户是否写了 Prime 简写，给出词库里确实存在的候选名。

    参数 zh: 词库中的候选中文名；want_prime: 用户输入带了 p / pr / Prime 后缀。
    返回: 候选中文名；want_prime 且「zh + Prime」在词库里存在时补 Prime，否则返回原名称。
    副作用: 无（只读本地词库）。
    """
    if not want_prime or zh.endswith(" Prime"):
        return zh
    cand = zh + " Prime"
    return cand if is_known_zh_name(cand) else zh


def keyword_typo_hints(seed, limit=TYP_HINT_LIMIT, usage=None):
    """作用：关键词写错时生成「是不是想查」候选（别名表 + 词库相近名，按使用量降序）。

    参数 seed: 用户输入的查询名（可带 0洗 前缀与 p / pr / Prime 后缀）；
          limit: 最多返回条数，默认 TYP_HINT_LIMIT(20)；
          usage: 可选使用量字典 {规范中文名: 次数}，None 时读 KEYWORD_USAGE_FILE。
    返回: 中文候选名列表（使用量高的在前；同次数按别名优先、接近程度排序）。
    副作用: 无（只读别名表、使用量 JSON 与本地词库，不发网络请求、不改写查询）。
    说明: 别名表只用于提示，绝不介入查询归一；用户必须自己发正确名称才算明确查询意图。
    """
    text = re.sub(r"^0洗\s*", "", (seed or "").strip()).strip()
    want_prime = bool(_RIVEN_PRIME_ABBR_CHINESE_RE.match(text)
                      or _RIVEN_PRIME_ABBR_ASCII_RE.match(text)
                      or _RIVEN_TRAILING_PRIME_RE.search(text))
    base = normalize_riven_prime_abbrev(text)
    core = _RIVEN_TRAILING_PRIME_RE.sub("", base).strip()
    usage = get_keyword_usage() if usage is None else usage
    cands = []
    for wrong, right in get_riven_typo_aliases().items():
        if wrong in base:
            cands.append((_typo_hint_candidate(right, want_prime), 0, len(cands)))
    # 带 Prime 与不带 Prime 两种形态都可能匹配（如「丧铭 Prime」同时贴近「丧钟 Prime」「葬铭 Prime」），
    # 合并去重后再按使用量排，避免只取一种形态漏掉候选。
    close_names = []
    for seed_form in (base, core):
        for zh in suggest_close_names(seed_form, limit=limit):
            if zh not in close_names:
                close_names.append(zh)
    for order, zh in enumerate(close_names):
        cands.append((_typo_hint_candidate(zh, want_prime), 1, order))
    cands.sort(key=lambda x: (x[1], x[2]))
    out, seen = [], set()
    for cand, priority, order in cands:
        if cand in seen or not is_known_zh_name(cand):
            continue
        seen.add(cand)
        out.append((cand, priority, order))
    out.sort(key=lambda x: (-usage.get(x[0], 0), x[1], x[2]))
    return [c[0] for c in out[:limit]]


def riven_typo_hints(seed):
    """作用：紫卡查询失败时生成「是不是想查」候选（兼容旧入口，等价于 keyword_typo_hints）。

    参数 seed: 用户输入名（如「葬名 Prime」「葬明 Prime」）。
    返回: 中文候选名列表（使用量降序，最多 TYP_HINT_LIMIT 条）。
    副作用: 无（只读别名表、使用量 JSON 与本地词库，不发网络请求、不改写查询）。
    """
    return keyword_typo_hints(seed)


def detect_keyword_typo(name, type_="item"):
    """作用：在发真实查询前拦截高置信关键词错字，避免错词被中文子串匹配误查成别的物品。

    参数 name: 用户输入的查询名（未展开 Prime 简写）；
          type_: "riven" / "item"，仅用于报错文案里标注指令类型。
    返回: 错误提示 str；确认输入无错字返回 None。
    副作用: 无（只读别名表与本地词库，不发网络请求）。
    说明: ① 命中别名表（含自动学习）即拦；② 词库精确中文名、合法部件查询、带 Prime 后缀的
          已知本体不拦；③ 其余中文输入若以词库本体名打头、只多出 1~2 个非部件中文字
          （如「托里德普」→「托里德」+「普」），判为关键词错字并只提示不代查。
    """
    text = re.sub(r"^0洗\s*", "", (name or "").strip()).strip()
    if not text or not is_cjk(text):
        return None
    expanded = normalize_riven_prime_abbrev(text)
    base = _RIVEN_TRAILING_PRIME_RE.sub("", expanded).strip()
    for wrong in get_riven_typo_aliases():
        if wrong in base:
            return "「%s」可能是%s关键词写错（%s），请发正确名称" % (text, type_, wrong)
    if is_known_zh_name(base) or is_known_zh_name(expanded):
        return None
    if resolve_item_parts_name(text)[0]:
        return None
    core = base[:-6].strip() if base.endswith(" Prime") else base
    if not core or not is_cjk(core):
        return None
    for cand in suggest_close_names(core, limit=TYP_HINT_LIMIT):
        if core.startswith(cand) and 1 <= len(core) - len(cand) <= 2:
            tail = core[len(cand):]
            if is_cjk(tail) and not any(p in tail for p in ("枪管", "枪机", "蓝图", "头部",
                                                            "机体", "系统", "一套", "Prime")):
                return "「%s」可能是%s关键词写错，请发正确名称" % (text, type_)
    return None


def typo_query_error(name, type_="item"):
    """作用：把 detect_keyword_typo 的结果包成统一 error result。

    参数 name: 用户输入的查询名；type_: "riven" / "item"。
    返回: 命中错字时返回 permanent=True 的 error result dict；否则返回 None。
    副作用: 无。
    """
    msg = detect_keyword_typo(name, type_)
    if not msg:
        return None
    return {"served": "error", "entry": None, "error": True,
            "errorMsg": msg, "retrying": False, "permanent": True}


def related_query_hints(seed):
    """作用：按名称从词库反查同主体的其他可查条目，生成"相关查法"提示行。

    参数：seed = 用户输入的物品名（中文/英文，可带部件词）；成功时也可传命中的英文名。
    返回：提示行 list[str]（首行是标题）；无相关条目返回 []。
    副作用：无，只读本地 i18n 词库，不发网络请求。
    说明：查询失败时 seed 是用户原始输入（可能拼错/中文翻不出），靠词库中文片段
          包含匹配 + 英文前缀逐级缩短定位主体，保证"查不到也有相近查法可提示"。
    """
    seed = (seed or "").strip()
    if not seed:
        return []
    entries = load_i18n().get("entries", {})
    if not entries:
        return []
    en, _, _ = resolve_query_name(seed)
    if not en:
        # 中文翻不出：取词库里被 seed 包含的最长中文名，锁定最接近的主体条目。
        best_zh = ""
        for k, v in entries.items():
            zh = v.get("zh") or ""
            if zh and zh in seed and len(zh) > len(best_zh):
                best_zh = zh
                en = v.get("en") or k
    if not en:
        return []
    toks = en.split()
    if not toks:
        return []
    # 剥末尾部件词得到主体；再逐级缩短前缀兜底（部件词拼错也能定位到主体）。
    part_set = set(PART_EN_WORDS)
    bases = []
    cut = len(toks)
    while cut > 1 and toks[cut - 1].lower() in part_set:
        cut -= 1
    bases.append(" ".join(toks[:cut]))
    for n in range(len(toks) - 1, 0, -1):
        bases.append(" ".join(toks[:n]))
    current = en.lower()
    seed_words = set(t.lower() for t in toks)
    # 当前条目的部件词（末尾被剥掉的词）：同部件的其他形态（如蓝图）相关性最高。
    cur_parts = set(t.lower() for t in toks[cut:])
    cands = []
    for base in bases:
        bl = base.lower()
        for k, v in entries.items():
            kl = k.lower()
            if not (kl == bl or kl.startswith(bl + " ")):
                continue
            ev = v.get("en") or k
            if ev.lower() == current:
                continue
            ev_words = set(ev.lower().split())
            shared = len(seed_words & ev_words)
            # 同部件优先（共享被剥掉的部件词），其次共享词多者优先，最后字母序。
            same_part = 1 if cur_parts & ev_words else 0
            cands.append((-same_part, -shared, ev, v.get("zh")))
        if cands:
            break
    if not cands:
        return []
    cands.sort(key=lambda x: (x[0], x[1], x[2].lower()))
    lines = ["── 相关查法（同一物品还能这样查）──"]
    for _, _, ev, zh in cands[:5]:
        lines.append(f"  · WM {ev}" + (f" / {zh}" if zh and zh != ev else ""))
    return lines


def _reply_en_zh(result, entry):
    en = result.get("en") or entry.get("name") or ""
    zh = result.get("zh") or entry.get("zh") or translate_en_to_zh(en)
    return en, zh


def _body_lines(result, entry):
    """回复正文（不含「发起聊天」/w 指令），返回行列表。"""
    label = "物品" if entry["type"] == "item" else "紫卡"
    en, zh = _reply_en_zh(result, entry)
    # 第一条：英文名称 + / 中文名称（有中文名才加 /，战甲等国服沿用英文名时只显示英文）
    name_line = f"【{label}】{en}" + (f" / {zh}" if zh and zh != en else "")
    d = entry["data"]
    orders = d.get("orders", [])
    st = d.get("stats") or {}
    lines = [name_line]
    if d.get("filterNote"):
        lines.append(d["filterNote"])
    if not orders and d.get("filterNote"):
        # 带词条筛选但无全命中：只回筛选摘要，不摆空列表、也不拿部分命中的低价冒充足价。
        lines.append("没有同时满足全部词条的挂单：少写一个词条再查，或用「紫卡分析」看粗略参考价")
        return lines
    total = d.get("totalCount", len(orders))
    head = f"WM 在售（共 {total} 条"
    bits = [f"{STATUS_MARK[k]}{STATUS_TEXT[k]} {st[k]}"
            for k in ("ingame", "online") if st.get(k)]
    if bits:
        head += "：" + " · ".join(bits)
    lines.append(head + "）")
    ref = d.get("stats_ref") or {}
    if ref.get("sample_count"):
        lines.append(
            f"📊 参考价（{ref['sample_count']} 条游戏中/在线报价）："
            f"最低 {ref['min']} · 中位 {ref['median']} · "
            f"最多人 {ref['mode']}（{ref['mode_count']} 人）· "
            f"平均 {ref['average']} · 最高 {ref['highest']} 铂金")
    lines.append("明细：游戏中/在线里最低 10 条报价（价低在前，离线忽略）")
    if not orders:
        lines.append("⚠️ 现在没有游戏中/在线的卖家，暂不列出离线报价（多半联系不上）。")
    for i, o in enumerate(orders[:10], 1):
        mark = STATUS_MARK.get(o.get("status") or "", "")
        pre = (mark + " ") if mark else ""
        extra = []
        if o.get("bidOnly"):
            extra.append("仅竞价")
        tail = (" · " + " · ".join(extra)) if extra else ""
        lines.append(f"{i}. {pre}{o['seller']} — {o['price']} 铂金 数量×{o.get('quantity', 1)}{tail}")
    ts = entry.get("ts", 0)
    mins = max(0, int((time.time() * 1000 - ts) / 60000)) if ts else 0
    hm = f"{mins // 60}小时{mins % 60}分" if mins >= 60 else f"{mins}分钟"
    stamp = f"🕒 数据更新于 {entry.get('lastUpdated', '')}（距今约 {hm}）"
    # 接口来源按 WM_REPLY_SOURCE 开关决定（默认关：群里不暴露我们用的接口网址）。
    # 开启时非 http 的 source（如 mock 测试数据）如实显示，绝不伪装成真实网址。
    if bot_config.flag("WM_REPLY_SOURCE", False):
        src = entry.get("source", "") or "https://warframe.market"
        stamp += f" · 来源：{src}"
    lines.append(stamp)
    # 物品查询成功后附同主体其他可查条目（部件/蓝图/成品），引导用户换关键词查。
    # 紫卡查询不附（部件提示与拍卖无关）。
    if entry.get("type") == "item":
        lines += related_query_hints(result.get("en") or entry.get("name") or "")
    return lines


def _whisper_lines(entry, en, zh):
    """英中两条 /w 发起聊天指令（不带任何来源备注 / 后缀）。

    用第 1 家卖家（排序后最优先、能直接交易的那个）；想买别家把 ID 换掉即可。
    Prime 回退命中时交易名用实际成交物（fallbackEn/fallbackZh）：
    普通版在游戏里买不了，/w 文案还写原词会导致交易失败。
    """
    d = (entry or {}).get("data") or {}
    en = d.get("fallbackEn") or en
    orders = d.get("orders") or []
    if not orders:
        return []
    top = orders[0]
    seller = top.get("seller", "")
    price = top.get("price", "")
    zh_name = d.get("fallbackZh") or (zh if (zh and zh != en) else en)
    return [
        f"英文：/w {seller} Hi! I want to buy: {en} for {price} platinum.",
        f"中文：/w {seller} 你好，我想购买 {zh_name} {price} 铂金.",
    ]


def _whisper_block(entry, en, zh):
    """纯文字回复里的完整「游戏内发起交易」区块（说明标题 + 英中指令）。"""
    lines = _whisper_lines(entry, en, zh)
    if not lines:
        return []
    d = (entry or {}).get("data") or {}
    top = d["orders"][0]
    who = STATUS_TEXT.get(top.get("status") or "", "")
    head2 = "游戏内发起交易（用第 1 家"
    if who:
        head2 += f"：{STATUS_MARK.get(top.get('status'), '')}{who}"
    head2 += "；想买别家把 ID 换掉即可）："
    return [head2] + lines


def build_whisper(result):
    """随卡片图同发的可复制字符串：只有英中两条 /w 指令。

    不压进卡片图（图里的字选不中、复制不了），由传输层与图片合成一条消息
    （官方富媒体图文混排 / OneBot 段数组），也不带 (wf.m ...) 之类的来源备注。
    """
    entry = result.get("entry")
    if not entry:
        return ""
    en, zh = _reply_en_zh(result, entry)
    return "\n".join(_whisper_lines(entry, en, zh))


def seller_colors(result):
    """返回 {卖家昵称: RGB}，供白底卡片给昵称按在线状态上色。

    游戏中 → 红，在线 → 蓝，离线 → 灰。纯文字回复不受影响。
    只覆盖实际列进回复的报价（游戏中/在线里最低的 10 条），避免误伤同名文本。
    """
    entry = result.get("entry")
    if not entry or result.get("served") in ("translate", "help", "error"):
        return {}
    out = {}
    for o in ((entry.get("data") or {}).get("orders") or [])[:15]:
        col = STATUS_RGB.get((o.get("status") or "").strip().lower())
        seller = o.get("seller")
        if col and seller:
            out[seller] = col
    return out


def reply_body(result):
    """返回卡片正文（不含「游戏内发起交易」区块），供白底图片渲染。

    /w 指令改由 build_whisper 作为随图同发的可复制文字（不进图片），能长按复制。
    翻译 / 帮助 / 报错 / 无数据等非行情分支没有 /w 指令，直接复用 format_reply 全文。
    """
    entry = result.get("entry")
    if not entry or result.get("served") in ("translate", "help", "error"):
        return format_reply(result)
    return "\n".join(_body_lines(result, entry))


def format_reply(result):
    if result.get("served") == "translate":
        return result.get("text", "")
    if result.get("served") == "help":
        return (
            "指令格式（群里 @机器人 后接指令，直接发即可）：\n"
            "  @机器人 WM <物品名>      查物品（WM 英文名如 WM Boltor Prime；也支持中文名）\n"
            "  @机器人 ZK <武器名> [词条]  查紫卡拍卖（如 ZK Tigris）；加词条简写按词条筛价\n"
            "                             例：ZK 布拉玛 双爆多 / ZK Tigris 双爆 多\n"
            "                             简写可连写，也可空格分开：\n"
            "                               暴击：双爆/爆率/爆伤/滑暴\n"
            "                               输出：多/基伤/攻速/射速/范围/穿透/弹速\n"
            "                               手感：换弹/弹匣/弹药/后坐/触发/触发时间\n"
            "                               元素：火/冰/电/毒/病毒/腐蚀/毒气/磁力/辐射/爆炸\n"
            "                               近战：切割/冲击/穿刺/处决/连击/重击；阵营：对G/对C/对I\n"
            "                             多个简写=全都要有；价格只按全命中统计\n"
            "                             明细列游戏中/在线最低 10 条，另给中位/最多人/平均/最高参考价（离线忽略）\n"
            "  @机器人 翻译 <名称>      中↔英名称翻译（如 翻译 螺钉步枪）\n"
            "  @机器人 翻译 同步        联网拉全量中英对照词库（一次即可，之后查询不再联网）\n"
            "  @机器人 报错 WM|ZK <名称>  数据有误，强制再查一次\n"
            "  注：世界状态查询（平原/警报/裂缝/计划）、监控开关、自检同样 @机器人 直接发；\n"
            "      @机器人 时回复和监控推送都会 @ 你；私聊可直接发指令、无需 @；\n"
            "      （「帮助」是例外：直接发帮助两个字就能看这份菜单）；\n"
            "      只有「机器人主动推送」的外发监控消息不受此限制；\n"
            "      wiki 页面的获取方式/锻造材料等正文机器人抓不到，回复里会给两个 wiki 链接，请自己点开看。"
        )
    if result.get("served") == "error":
        if result.get("permanent"):
            # 物品名不对：说清怎么改，不要伪装成「暂时查不到」、也别让人空等后台重试
            text = f"⚠️ {result.get('errorMsg', '物品名无法识别')}"
        else:
            tip = ("已在后台按 1/3/7 分钟自动重试，稍后重发同一条指令即可拿到最新结果。"
                   if result.get('retrying') else "请稍后重试，或发送 /报错 强制再查一次。")
            text = f"⚠️ 暂时查不到最新数据（{result.get('errorMsg', '未知错误')}）。{tip}"
        # 查不到也给提示：命中自有指令后关键词写错时优先给最接近的关键词（可复制指令），
        # 再附同主体其他相关查法；不相干输入两者都为空，不瞎猜。
        hint_seed = normalize_riven_prime_abbrev(result.get("raw") or result.get("en") or "")
        is_riven = result.get("cmd_type") == "riven"
        # 物品与紫卡同属关键词错误：统一走别名 + 相近名候选，最多 20 条、使用量高的在前。
        close = keyword_typo_hints(hint_seed, limit=TYP_HINT_LIMIT)
        learned = None
        if is_riven and len(suggest_close_names(hint_seed)) == 1:
            learned = auto_learn_riven_typo(hint_seed, suggest_close_names(hint_seed))
            if learned:
                _log("已自动记住紫卡错字别名：%s -> %s" % learned)
        hints = related_query_hints(hint_seed)
        if close:
            prefix = "zk " if is_riven else "WM "
            if result.get("variant") == "reroll0":
                prefix += "0洗 "
            typo_lines = ["── 是不是想查（关键词可能有误）──"]
            typo_lines += ["  · " + prefix + zh for zh in close]
            if learned:
                typo_lines.append("  （已自动记住「%s」→「%s」，仅用于提示，需你发正确词才会查询）" % learned)
            hints = typo_lines + hints
        return text + ("\n\n" + "\n".join(hints) if hints else "")
    entry = result.get("entry")
    if not entry:
        return "（无数据）"
    en, zh = _reply_en_zh(result, entry)
    lines = _body_lines(result, entry)
    lines += _whisper_block(entry, en, zh)
    return "\n".join(lines)


# ----------------------------- CLI -----------------------------
def main():
    reset_all_locks()
    if len(sys.argv) < 2:
        print(format_reply({"served": "help"}))
        return
    text = " ".join(sys.argv[1:])
    result = query(text)
    print(format_reply(result))


if __name__ == "__main__":
    main()
