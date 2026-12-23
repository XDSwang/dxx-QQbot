"""沉沦之地当周奖励组合线：判断每周更新窗口 → 起浏览器抓 wiki → 解析 → 与上周对比 → 落盘 → 清理。

这是「每周任务」的一条具体组合线：更新时间点用 common/weekly_schedule 的共用判断，
数据获取方式用 common/browser_session 的有头浏览器会话（强反爬页面），
解析、内容校验与落盘用 actions/descents_rewards_actions。以后其他每周任务换了数据源，
只换数据与解析那两步，时间判断这层共用不动。
"""
from ..actions import descents_rewards_actions as rewards_actions
from ..common import browser_session, weekly_schedule

WIKI_URL = "https://wiki.warframe.com/w/The_Descendia"
# 【设计依据，改前必读】沉沦塔 21 关，表格行数下限取 20（留 1 行余量），
# 低于此值说明表格还在流式渲染、没抓全，browser_session.fetch_html 会继续等。
MIN_ROWS = 20


def refresh_descents_rewards(out_path, last_fetch_at=0, now=None, url=WIKI_URL):
    """组合：到每周更新窗口才抓，抓到与上周不同的完整奖励表才落盘，无论成败都清理浏览器。

    成功判据（用户定调）：源站 Week Of 标签不可信，必须以「奖励表内容」对比为准——
      ① 空表 / 层数不足 / 无实际奖励 → 不算成功，不落盘；
      ② 与上次落盘的奖励表逐层逐项完全相同 → 判定仍是上周旧表，不算成功，不落盘；
      ③ 非空完整且与上周不同 → 算成功，原子落盘并刷新 fetched_at。
    不落盘时旧 JSON 的 fetched_at 保持过期，上层按 5 分钟间隔继续补抓，直到抓到新表。

    调度顺序：
      1. 用 weekly_schedule.is_weekly_due 判断本周是否该更新（时间点与所有每周任务共用）；
      2. 用 rewards_actions.read_rewards 读旧 JSON 作为「上周基线」；
      3. 起浏览器会话（Xvfb + chromium），抓 wiki HTML；
      4. 调 rewards_actions.parse_rewards 解析表格；
      5. 调 rewards_actions.is_valid_rewards 判空/完整性，再调 rewards_equal 与上周对比；
      6. 通过才调 rewards_actions.write_json 原子落盘；
      7. finally 里 stop_processes 清理本次起的进程，不留常驻。
    参数 out_path: 奖励 JSON 输出路径；last_fetch_at: 上次成功更新的 Unix 秒；
          now: 当前 Unix 秒（测试可注入）；url: 目标页面（测试可替换）。
    返回: (是否执行了抓取, 数据或错误信息)；未到窗口返回 (False, None)。
    副作用: 起/停浏览器进程、覆盖奖励 JSON；抓失败/空表/与上周相同都不删旧 JSON。
    前置条件: 本机装了 xorg-server-xvfb、chromium、pip 的 websocket-client。
    """
    if not weekly_schedule.is_weekly_due(last_fetch_at, now):
        return False, None
    baseline = rewards_actions.read_rewards(out_path)
    xvfb = browser_session.start_xvfb()
    chrome = browser_session.start_chromium()
    try:
        page = browser_session.fetch_html(url, min_rows=MIN_ROWS)
        data = rewards_actions.parse_rewards(page)
        if not rewards_actions.is_valid_rewards(data):
            return True, "抓到空或不完整的奖励表（%d 层），不算成功，5 分钟后重试" % len(data.get("rewards") or {})
        if rewards_actions.rewards_equal(data, baseline):
            return True, "奖励表与上周完全相同，判定源站尚未更新，不落盘，5 分钟后重试"
        rewards_actions.write_json(data, out_path)
        return True, data
    except Exception as exc:
        return True, "抓取失败：%s: %s" % (type(exc).__name__, exc)
    finally:
        browser_session.stop_processes([chrome, xvfb])
