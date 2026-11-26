# -*- coding: utf-8 -*-
"""独立运行兼容层：让 chat_client.py 自检时不依赖具体 QQ 机器人项目。

chat_client.py 原设计用 `config.urlopen` 和 `config.echo` 来复用机器人项目的
网络封装与日志输出。当你把 chat_client.py 拷进自己的机器人项目时，会直接用
那个项目的 config.py，本文件不参与。

只有在分享包目录里单独运行 `python chat_client.py --show-base ...` 自检时，
才会用到这里的最小实现（纯标准库）。
"""

import urllib.request


def urlopen(req, timeout=None):
    """作用：标准库 urllib.urlopen 的薄封装，签名对齐机器人项目里的同名函数。

    参数：
      req: urllib.request.Request，请求对象。
      timeout: float|None，读超时秒数。

    返回值：响应对象（上下文管理器），由调用方读取。

    副作用：发起一次网络请求；不做重试、不改全局状态。
    """
    return urllib.request.urlopen(req, timeout=timeout)


def echo(message):
    """作用：输出一行诊断信息，签名对齐机器人项目里的同名函数。

    参数：
      message: str，要打印的文本。

    返回值：无。

    副作用：向标准输出打印一行；机器人项目里的实现可能改写日志，这里保持最简单行为。
    """
    print(message)
