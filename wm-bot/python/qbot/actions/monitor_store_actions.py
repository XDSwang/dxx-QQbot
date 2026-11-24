"""动作层：监控数据的落盘与恢复。

内容来源：2026-11-21 从 ws_monitor.py 机械搬迁，函数体逻辑未改。
"""

import json
import os

from ..common import monitor_state as st, monitor_config as config, monitor_log as mlog


def _save_at_users():
    """原子写盘「监控发起人」；磁盘不可写时静默降级为本次运行有效。"""
    p = config.at_file()
    tmp = p.with_name(p.name + ".tmp")
    payload = {"version": 1,
               "sessions": {"%s|%s" % (ch, tid): str(uid)
                            for (ch, tid), uid in st._at_users.items() if uid}}
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8")
        os.replace(str(tmp), str(p))
        return True
    except Exception:
        try:
            tmp.unlink()
        except Exception:
            pass
        return False

def _save_subs():
    """原子写盘成员级订阅；磁盘不可写时静默降级为本次运行有效。

    只写「谁订阅了哪个栏目」，键带 channel，天然按会话隔离：
    一个群 / 一个私聊的清理动作永远只碰自己那一行。
    """
    p = config.sub_file()
    tmp = p.with_name(p.name + ".tmp")
    payload = {"version": 1,
               "sessions": {"%s|%s" % (ch, tid):
                            {t: sorted(u for u in us if u)
                             for t, us in sorted(cols.items()) if us}
                            for (ch, tid), cols in st._subs.items() if cols}}
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8")
        os.replace(str(tmp), str(p))
        return True
    except Exception:
        try:
            tmp.unlink()
        except Exception:
            pass
        return False

def _save_last_sent():
    """把按栏目去重记录落盘（原子写），重启后能续上，避免把稳定内容再刷一遍。"""
    try:
        with st._lock:
            data = {}
            for (ch, tid), m in st._last_sent.items():
                data["%s|%s" % (ch, tid)] = {
                    t: [sig, round(float(ts), 3)]
                    for t, (sig, ts) in m.items()
                }
        st.LAST_SENT_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = st.LAST_SENT_FILE.with_name(st.LAST_SENT_FILE.name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, st.LAST_SENT_FILE)
    except Exception as e:
        mlog._flog("去重记录落盘失败（忽略）: %s" % e)

def _save_switches():
    """原子写盘（临时文件 + os.replace），磁盘不可写时静默降级为本次运行有效。"""
    if not st._on("WS_SWITCH_PERSIST", True):
        return False
    p = config.switch_file()
    tmp = p.with_name(p.name + ".tmp")
    payload = {"version": 1,
               "sessions": {"%s|%s" % (ch, tid):
                            {t: bool(v) for t, v in sorted(sw.items())}
                            for (ch, tid), sw in st._switches.items() if sw}}
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8")
        os.replace(str(tmp), str(p))
        return True
    except Exception:
        try:
            tmp.unlink()
        except Exception:
            pass
        return False

def _save_filters():
    """原子写盘裂缝维度过滤；磁盘不可写时静默降级为本次运行有效。"""
    p = config.filter_file()
    tmp = p.with_name(p.name + ".tmp")
    payload = {"version": 1,
               "sessions": {"%s|%s" % (ch, tid):
                            {c: list(toks) for c, toks in f.items() if toks}
                            for (ch, tid), f in st._fissure_filters.items() if f}}
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8")
        os.replace(str(tmp), str(p))
        return True
    except Exception:
        try:
            tmp.unlink()
        except Exception:
            pass
        return False

def _save_seen_priority():
    """把主推基线落盘（原子写，内容没变就不写）。

    以前 `st._seen_priority` 只在内存里：重启后一律清空，首轮又把当前所有条目
    当「基线」重新记一遍 —— 停机期间新出现的警报就这么被静默吞掉了，
    用户看到的就是「警报数据早就更新了，却一条都没推」。落盘后重启能续上：
    停机期间没变的照旧不推，真正新增的仍会被识别为「新增」并推送。
    """
    try:
        with st._lock:
            data = {"%s|%s" % (ch, tid): {t: sorted(keys) for t, keys in m.items()}
                    for (ch, tid), m in st._seen_priority.items() if m}
        raw = json.dumps(data, ensure_ascii=False, sort_keys=True)
        if raw == st._seen_saved[0]:
            return
        st.SEEN_PRIORITY_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = st.SEEN_PRIORITY_FILE.with_name(st.SEEN_PRIORITY_FILE.name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(raw)
        os.replace(tmp, st.SEEN_PRIORITY_FILE)
        st._seen_saved[0] = raw
    except Exception as e:
        mlog._flog("主推基线落盘失败（忽略）: %s" % e)

