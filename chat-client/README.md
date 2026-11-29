# 聊天桥接 · 手机端（QQbot 客户端）

零第三方依赖的单文件客户端：白名单群里，命中原有指令就照常回复，**没命中才把这条消息提交给电脑端桥接服务**，拿回一段文本当作回复。

本目录挂在 QQ 机器人项目下，可随项目一起分发；两端合起来才是完整方案。

## 它做什么

- `chat_client.py` 提供 `make_chat_fallback()`，注入机器人的统一 handler：先过白名单和余额，再让原指令优先，然后判断私聊或 @机器人，最后做 2 秒冷却。
- 只有全部通过才发一次 `POST /chat`，带口令；白名单外、命中指令、刷屏消息都不会触发。
- `QQCHAT_ENABLED` 不为 `1` 就完全不接入，机器人原有行为一点不变——可以随时关。
- `QQCHAT_BASE` 留空时自动探查电脑：扫本机私网 `/24` 的桥接端口，只认 `/health` 自报 `service=user-memory-bridge` 的主机；结果缓存 5 分钟，IP 变了自动重扫。

## 接入步骤

1. 把 `chat_client.py` 放进机器人的 Python 目录。正式环境用机器人项目自带的 `config.py`，本目录附带的同名文件只是**独立运行用的最小兼容层**。

2. 在统一 handler 上加一个可选兜底参数，并在后端按开关注入。具体改法见 `接入说明.md`——核心是白名单判定必须在兜底之前，不能简单包一层 wrapper 绕过白名单。

3. 设环境变量（写进 Termux 的 `~/.bashrc` 或启动环境，别写进仓库文件）：

   ```sh
   export QQCHAT_ENABLED=1
   export QQCHAT_TOKEN=和电脑端一样的口令
   export QQCHAT_SCOPE=both
   ```

   `QQCHAT_BASE` 可以不填，让客户端自动探查；也可以显式填 `http://<电脑IP>:8090`，填了就不探查。

4. 正常重启机器人，启动命令不用改。

## 环境变量

| 变量 | 默认 | 含义 |
|---|---|---|
| `QQCHAT_ENABLED` | 未设（关闭） | 只有值为 `1` 时才接入 |
| `QQCHAT_BASE` | 空 | 桥接地址；**留空自动探查**，填了则优先用填的 |
| `QQCHAT_TOKEN` | 空 | 访问口令，必填 |
| `QQCHAT_SCOPE` | `both` | `private` 仅私聊 / `at` 仅@机器人 / `both` 两者 / `all` 所有消息 |
| `QQCHAT_TIMEOUT` | `200` | 读超时秒数，本地大模型慢，别调太小 |
| `QQCHAT_GAP` | `2.0` | 同一人最小请求间隔（秒），防连发刷屏 |
| `QQCHAT_PORT` | `8090` | 探查目标端口，与电脑端一致 |
| `QQCHAT_SCAN_TIMEOUT` | `0.6` | 单台主机探测超时（秒） |
| `QQCHAT_SCAN_WORKERS` | `16` | 探查并发上限（1~64） |
| `QQCHAT_CACHE_FILE` | `~/.qqchat_base.json` | 探查结果缓存路径 |

## 自检

```sh
cd 客户端目录
python chat_client.py --show-base --qq 测试QQ --text hi
```

打印探查到的桥接地址即说明网络通了；没有桥接服务时返回空、退出码 1。

直连测试（不探查）：

```sh
python chat_client.py \
  --base http://<电脑IP>:8090 \
  --token 你的口令 \
  --qq 测试QQ --text "你好"
```

返回模型回复即整条链路通。

## 目录

- `chat_client.py`：客户端主文件（配置、探查、请求、回复、scope/冷却、自检入口）
- `chat_client_运行说明.md`：详细运行说明
- `接入说明.md`：如何把兜底接进自己的 QQbot handler
- `config.py`：独立运行用的最小兼容层
- `接口速查.md`、`方案与记忆思路.md`、`部署清单.md`：配套文档

## 配套

电脑端在独立的 `聊天桥接_电脑端` 目录，提供 `/chat`、`/recall`、`/health` 服务。
