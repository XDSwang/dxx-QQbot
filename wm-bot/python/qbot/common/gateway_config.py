"""网关会话与回复预算的通用参数（公共能力层）。

只放纯参数常量：动作层（网关健康判定、回复耗时计算）与组合层（会话管理）共同
引用，不含业务分支，也不保存调用方状态。

内容来源：2026-11-21 重构时从 qq_official.py 原样搬移，数值不变。
"""

GATEWAY_STALE_FACTOR = 2.0


GATEWAY_SESSION_MAX_SECONDS = 600


GATEWAY_PROOF_SECONDS = 300


GATEWAY_HEARTBEAT_GRACE = 8.0


GATEWAY_IDLE_FACTOR = 0.9


GATEWAY_HB_MIN_GAP = 0.75


REPLY_SLA_SECONDS = 17.0


REPLY_TEXT_RESERVE_SECONDS = 3.0


# 卡片图上传保底预算（秒）。SLA 是按「服务端收到 → 我们发出」算的，手机 Doze
# 冻结 / 断线补发时常排队十几秒，剩余预算被吃成 0 甚至负数——此时 SLA 事实上
# 已经破了，再抠预算只会让用户拿到纯文字（现网实测：紫卡图、帮助菜单都退化成
# 文字）。只要有卡片图就至少给这段上传时间，保证「图片优先」。
REPLY_CARD_MIN_UPLOAD_SECONDS = 9.0


# 补发闸门：断线多久内恢复仍尝试 Resume 补回遗漏的 @/指令。
# 11-20 起 120 秒（对齐当时推断的 QQ 协议上限）；11-23 放宽到 300 秒做实测——
# 真机空窗常卡在 125~133 秒，超出旧闸门即回退 Identify 丢消息，需验证服务端实际缓存时长。
REPLY_RESUME_MAX_SECONDS = 300.0


REPLY_LATENCY_MAX_SECONDS = 3600.0
