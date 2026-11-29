# chat_client 运行说明（局域网聊天桥接）

## 作用

把"本地 27B + user-memory（用户记忆）技能"接到 QQ 机器人上。手机侧只负责发一条 HTTP 请求，记忆召回、预算裁剪、模型调用全在电脑侧完成。

**原有指令完全不受影响**：所有 `/wm`、世界状态、监控开关等先走原 handler；只有"已过群白名单/余额、但没命中任何指令"时才尝试聊天。白名单外的群、余额不足的群，**不会**触发聊天。

## 电脑侧（一次性）

在装有 27B 的电脑上：

```bat
set QQMEM_TOKEN=自定义长口令
cd <电脑端-记忆桥接目录>
python entrypoints\memory_http.py
```

确认模型服务已启动（桥接只转发，不负责启动模型）。手机浏览器打开 `http://<电脑局域网IP>:8090/health` 应返回 `{"ok":true,...}`。

## 手机侧环境变量（Termux）

```sh
export QQCHAT_ENABLED=1
export QQCHAT_TOKEN=和电脑侧一样的口令
export QQCHAT_SCOPE=both
# QQCHAT_BASE 可不填：留空时手机会在本机私网自动探查电脑的 8090
```

然后正常启动机器人即可，不用改启动命令。参数说明：

| 变量 | 默认 | 含义 |
|---|---|---|
| `QQCHAT_ENABLED` | 未设（关闭） | 只有值为 `1` 时才接入 |
| `QQCHAT_BASE` | 空 | 电脑侧桥接地址；**留空自动探查**，填了则优先用填的、不探查 |
| `QQCHAT_TOKEN` | 空 | 访问口令，必填 |
| `QQCHAT_SCOPE` | `both` | `private` 仅私聊 / `at` 仅@机器人 / `both` 两者 / `all` 所有消息 |
| `QQCHAT_TIMEOUT` | `200` | 读超时秒数，27B 慢，别调太小 |
| `QQCHAT_GAP` | `2.0` | 同一人最小请求间隔（秒），防连发刷屏 |
| `QQCHAT_PORT` | `8090` | 探查目标端口，与电脑侧一致 |
| `QQCHAT_SCAN_TIMEOUT` | `0.6` | 单台主机探测超时（秒） |
| `QQCHAT_SCAN_WORKERS` | `16` | 探查并发上限（1~64） |
| `QQCHAT_CACHE_FILE` | `~/.qqchat_base.json` | 探查结果缓存路径 |

建议写进 Termux 的 `~/.bashrc` 或机器人自带的启动环境，别直接写进仓库文件。

## 自动探查地址（IP 会变时）

`QQCHAT_BASE` 留空时的工作方式：

1. 取本机所在私网 `/24`（如 `192.168.x.0/24`），并发扫每台主机的 `QQCHAT_PORT`。
2. 只认 `/health` 返回 `"service":"user-memory-bridge","ok":true` 的主机，避免连到别人家的 8090。
3. 探到的地址写入 `~/.qqchat_base.json` 缓存，5 分钟内直接用；过期后先轻量校验一次，IP 没变就刷新缓存继续用，**IP 变了自动重扫**。
4. 显式设了 `QQCHAT_BASE` 时以上全部跳过——手动配置永远优先。

手机关 WiFi / 走 adb forward 时，手动设 `QQCHAT_BASE=http://127.0.0.1:8090`，不要靠探查。

## 自检

手机侧直接打一次桥接：

先看自动探查到了谁（`--show-base` 只打印地址、不发消息）：

```sh
cd <你的QQ机器人项目>/python
python chat_client.py --show-base --qq 123456 --text "hi"
```

再打一次真实请求（`--base` 留空即走探查；也可显式指定）：

```sh
python chat_client.py \
  --token 你的口令 \
  --qq 123456 --text "你好"
```

通了会打印模型回复。不通会提示检查地址、口令与服务状态。

## 涉及文件

| 文件 | 改动 |
|---|---|
| `chat_client.py` | 新增：配置读取、请求构造、回复解析、scope/冷却判定、地址自动探查（网段枚举/并发探测/健康检查/缓存/失效重扫）、fallback 工厂、自检入口 |
| `qq_common.py` | `make_handler()` 增加可选参数 `chat_fallback`，并在两处"无匹配指令"的静默点调用它 |
| `qq_bot.py` | OneBot 后端按 `QQCHAT_ENABLED` 注入 fallback |
| `qbot/flows/official_flow.py` | 官方后端按同一开关注入 fallback |

`chat_fallback` 是可选参数，老调用方不传时行为完全不变。

## 注意

- 群聊默认只在 `@机器人` 时回；私聊直接回。想更激进用 `QQCHAT_SCOPE=all`，但会明显增加 27B 负载。
- 生成速度约 13 tok/s，256 token 约 18 秒；手机侧超时必须给足，否则会静默无回复。
- 聊天回复**不会写回记忆**。要沉淀新事实，仍需在电脑上用 user-memory 的 tidy 流程整理。
- 桥接服务不暴露模型端口，模型仍只绑 `127.0.0.1:8080`；防火墙只需放桥接端口（默认 8090）。
- 自动探查只扫本机私网，不碰公网；`/health` 免鉴权所以探查阶段不需要口令，真正 `/chat` 才带 `X-QQMemory-Token`。
- 探查只在 `QQCHAT_BASE` 留空时发生；跨网段或关网场景请手动设地址，别依赖探查。
- 断线时机器人静默、不报错给用户；诊断看手机的 `[chat]` 日志和电脑侧 `Error.log`。
