"""沉沦之地当周奖励组合线：判断每周更新窗口 → 起浏览器抓 wiki → 解析 → 落盘 → 清理。

这是「每周任务」的一条具体组合线：更新时间点用 common/weekly_schedule 的共用判断，
数据获取方式用 common/browser_session 的有头浏览器会话（强反爬页面），
解析与落盘用 actions/descents_rewards_actions。以后其他每周任务换了数据源，
只换数据与解析那两步，时间判断这层共用不动。
"""
import time

from ..actions import descents_rewards_actions as rewards_actions
from ..common import browser_session, weekly_schedule

WIKI_URL = "https://wiki.warframe.com/w/The_Descendia"
# 【设计依据，改前必读】沉沦塔 21 关，表格行数下限取 20（留 1 行余量），
# 低于此值说明表格还在流式渲染、没抓全，browser_session.fetch_html 会继续等。
MIN_ROWS = 20


def refresh_descents_rewards(out_path, last_fetch_at=0, now=None, url=WIKI_URL):
    """组合：到每周更新窗口才抓，抓当周奖励表并落盘，无论成败都清理浏览器进程。

    调度顺序与判断：
      1. 用 weekly_schedule.is_weekly_due 判断本周是否该更新（时间点与所有每周任务共用）；
         不该更新直接返回 False，不起浏览器、不读旧数据；
      2. 起浏览器会话（Xvfb + chromium），抓 wiki HTML；
      3. 调 descents_rewards_actions.parse_rewards 解析表格；
      4. 用 weekly_schedule.is_current_week_week_of 校验源站 Week Of 是否已是本周：
         源站更新延迟（仍是上周表）时返回提示、不落盘，让上层按窗口继续补抓；
      5. 调 descents_rewards_actions.write_json 原子落盘；
      6. finally 里 stop_processes 清理本次起的进程，不留常驻。
    参数 out_path: 奖励 JSON 输出路径；last_fetch_at: 上次成功更新的 Unix 秒；
          now: 当前 Unix 秒（测试可注入）；url: 目标页面（测试可替换）。
    返回: (是否执行了抓取, 数据或错误信息)；未到窗口返回 (False, None)。
    副作用: 起/停浏览器进程、覆盖奖励 JSON；抓失败或源站未更新都不删旧 JSON（保留上次数据）。
    前置条件: 本机装了 xorg-server-xvfb、chromium、pip 的 websocket-client。
    """
    if not weekly_schedule.is_weekly_due(last_fetch_at, now):
        return False, None
    xvfb = browser_session.start_xvfb()
    chrome = browser_session.start_chromium()
    try:
        page = browser_session.fetch_html(url, min_rows=MIN_ROWS)
        data = rewards_actions.parse_rewards(page)
        if not weekly_schedule.is_current_week_week_of(data.get("week_of"), now):
            return True, "源站尚未更新本周数据（Week Of=%s），保留旧数据待补抓" % data.get("week_of")
        rewards_actions.write_json(data, out_path)
        return True, data
    except Exception as exc:
        return True, "抓取失败：%s: %s" % (type(exc).__name__, exc)
    finally:
        browser_session.stop_processes([chrome, xvfb])
