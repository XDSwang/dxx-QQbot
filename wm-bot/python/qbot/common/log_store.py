"""流程日志目录与归档命名的通用能力（公共能力层）。

只做路径计算、文件名拼装 / 判定与超期清理：参数进返回值出，不写日志正文、
不留调用方状态，因此动作层（日志写入、存活存证）可以共同引用。

内容来源：2026-11-21 重构时从 qq_official.py 原样搬移，行为不变。
"""
import datetime
import os
import time

import config as bot_config

# 归档文件名约定：不同日志用 prefix 区分，避免互相误删。
FLOW_LOG_PREFIX = "bot_flow-"
FLOW_LOG_SUFFIX = ".log"
FLOW_LOG_KEEP_DAYS = 7
FLOW_LOG_KEEP_KEY = "WM_FLOW_LOG_DAYS"


def project_log_dir():
    """日志目录：项目目录的上一层 / logs / 项目名（手机 /sdcard/Download/logs/<项目>）。

    日志一律不写进项目内：项目本身是 git 仓库，日志进去会被跟踪 / 提交 / 推来推去；
    运行数据仍走各自 data/（已在 .gitignore 中排除，按私有库对账）。
    参数：无；返回日志目录绝对路径（不保证已存在，调用方 makedirs）。
    """
    # 项目根锚点用 config.HERE（<项目>/wm-bot/python）向上两级，不写死本文件的层数。
    project = bot_config.HERE.parent.parent                   # <项目>
    return os.path.join(os.path.dirname(project), "logs", os.path.basename(project))


LOG_DIR = project_log_dir()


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


os.makedirs(LOG_DIR, exist_ok=True)   # 外层 logs/ 可能还没建
