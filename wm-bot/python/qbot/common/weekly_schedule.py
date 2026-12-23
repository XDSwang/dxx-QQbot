"""每周任务统一时间窗口（公共能力）：判断「是否到了每周一 08:00 后的更新窗口」。

所有每周更新任务共用这一个时间判断——更新时间点全局唯一，避免各任务各写一套
「距上次多久」导致刷新时刻不一致。本模块只做判断、不抓数据、不读文件、不写文件；
各任务「怎么拿到数据」由各自的组合线决定（浏览器抓取只是其中一种）。
"""
import datetime

# 【设计依据，改前必读】每周一 08:00 是全部每周任务的统一更新锚点：
# 周一 08:00 之前算「上一周」，之后算「本周」。玩家社区（wiki / todo 站）通常
# 在周一前后换榜，取 08:00 是因为国内玩家这个点已过夜、榜单基本稳定。
WEEKDAY_MONDAY = 0
UPDATE_HOUR = 8
FALLBACK_TTL_HOURS = 168.0  # 没有上次更新时间时的兜底：按一周算过期


def last_weekly_anchor(now=None):
    """算出「当前时刻所属那一周的周一 08:00」时间戳（周一 08:00 前算上一周）。

    参数 now: 当前 Unix 秒；None 取当前时刻（测试可注入固定时间）。
    返回: float，该周周一 08:00 的 Unix 秒。
    副作用: 无（纯计算，依赖本机时区）。
    """
    now = datetime.datetime.now() if now is None else datetime.datetime.fromtimestamp(now)
    monday = (now - datetime.timedelta(days=now.weekday())).replace(
        hour=UPDATE_HOUR, minute=0, second=0, microsecond=0)
    if now < monday:  # 周一 00:00~08:00 仍属上一周
        monday -= datetime.timedelta(days=7)
    return monday.timestamp()


def is_weekly_due(last_fetch_at, now=None):
    """判断每周任务是否到了更新窗口（共用判断：每周一 08:00 之后更新一次）。

    参数 last_fetch_at: 上次成功更新的 Unix 秒；0 / None 表示从未更新。
          now: 当前 Unix 秒；None 取当前时刻（测试可注入）。
    返回: True 表示该更新；False 表示本周已更新过、无需重复。
    副作用: 无（只读时间计算，不抓数据、不读写文件）。
    """
    anchor = last_weekly_anchor(now)
    if not last_fetch_at:
        return True
    try:
        last = float(last_fetch_at)
    except (TypeError, ValueError):
        return True
    if last < anchor:
        return True
    # last 已在本周锚点之后：只在本周窗口内不再重复抓。
    # 但跨周后 anchor 会前移，last < 新 anchor 自然再次为 True。
    now_ts = (datetime.datetime.now().timestamp() if now is None else float(now))
    return (now_ts - last) >= FALLBACK_TTL_HOURS * 3600.0


def is_current_week_week_of(week_of, now=None):
    """判断源站标出的 Week Of 日期是否已是当前周（与 last_weekly_anchor 同一锚点）。

    参数 week_of: 源站日期串，形如 '12/21/2026'（MM/DD/YYYY）；空或非法返回 False。
          now: 当前 Unix 秒；None 取当前时刻（测试可注入）。
    返回: True 表示源站已更新到本周；False 表示仍是上周数据或日期无法解析。
    副作用: 无（纯计算，依赖本机时区）。
    """
    try:
        day = datetime.datetime.strptime((week_of or "").strip(), "%m/%d/%Y")
    except (TypeError, ValueError):
        return False
    # 按该日期当天的 08:00 与本周锚点比：周一 00:00 仍归上一周，与 last_weekly_anchor 一致。
    return day.replace(hour=UPDATE_HOUR).timestamp() >= last_weekly_anchor(now)
