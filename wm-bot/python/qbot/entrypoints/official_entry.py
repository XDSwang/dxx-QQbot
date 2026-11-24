"""官方 QQ 机器人启动入口（入口层）。

入口只做装配与调用：把具体业务转交给组合层的 run_official_bot，自身不写业务细节。

内容来源：2026-11-21 重构时从 qq_official.py 拆出。
"""
from ..flows.official_flow import run_official_bot


def main():
    """运行官方 QQ 机器人（装配与调用都在组合层，这里只做转发）。"""
    run_official_bot()


if __name__ == "__main__":
    main()
