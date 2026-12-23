#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""沉沦之地「当周奖励」抓取脚本入口（运行入口层，只做装配与调用）。

业务编排在 qbot/flows/descents_rewards_flow：判断每周更新窗口 → 起有头浏览器抓 wiki
→ 解析 → 落盘 → 清理。本文件只解析命令行参数、读旧 JSON 的更新时间、调组合线、打印结果。

为什么需要浏览器：该站用 Cloudflare Turnstile，curl / 无头浏览器 / 移动 UA 一律 403，
只有带 GUI 特征的有头 Chromium 能过；手机 Termux 无 GUI，故用 Xvfb 提供虚拟显示。

运行前提（本机需装）：xorg-server-xvfb、chromium、pip 的 websocket-client。
用法：python descents_rewards_fetch.py [--out 路径] [--force]
退出码：0 = 本周已更新而跳过或抓取成功；1 = 抓取失败 / 源站尚未更新本周数据（交给上层补抓）。
"""
import argparse
import json
import sys
from pathlib import Path

from qbot.flows import descents_rewards_flow

HERE = Path(__file__).resolve().parent
DEFAULT_OUT = HERE / "data" / "descents_rewards.json"


def _last_fetch_at(out):
    """读旧奖励 JSON 的 fetched_at（脚本入口装配用：判断每周窗口要传上次更新时间）。

    参数 out: 奖励 JSON 路径。
    返回: float，上次成功更新的 Unix 秒；文件缺失/损坏返回 0。
    副作用: 无（只读）。
    """
    try:
        return float(json.loads(Path(out).read_text(encoding="utf-8")).get("fetched_at") or 0)
    except (OSError, ValueError, TypeError):
        return 0.0


def main():
    """装配：解析参数 → 读上次更新时间 → 调组合线 → 打印结果（不写业务细节）。"""
    ap = argparse.ArgumentParser(description="抓沉沦之地当周奖励")
    ap.add_argument("--out", default=str(DEFAULT_OUT), help="输出 JSON 路径")
    ap.add_argument("--force", action="store_true",
                    help="忽略每周窗口强制抓（调试用；正常由 weekly 按需调度）")
    args = ap.parse_args()

    # 正常路径：读旧 JSON 的 fetched_at，按「每周一 08:00 窗口」判断，守每周一次；
    # --force 时传 0（视为从未更新）强制放行，供调试/手动补抓。
    last = 0.0 if args.force else _last_fetch_at(args.out)
    did_fetch, result = descents_rewards_flow.refresh_descents_rewards(
        args.out, last_fetch_at=last)
    if not did_fetch:
        print("本周已更新过，跳过（--force 可强制抓）")
        return 0
    if isinstance(result, str):
        print(result)
        return 1
    print("OK week_of=%s 奖励层=%s -> %s"
          % (result["week_of"], sorted(result["rewards"]), args.out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
