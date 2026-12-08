"""紫卡分析公共能力（公共层）。

提供：wfm 词条 slug ↔ 中文名映射、拍卖缓存读写、词条表自动同步。
所有函数参数进返回值出，不引用上面任何一层；被动作层与组合层共用。
"""

import json
import os
import time
from pathlib import Path

# 词库/缓存落盘位置：跟随项目 data 目录，运行时产物、版本控制忽略。
_DATA_DIR = Path(__file__).resolve().parents[2] / "data"
_AUCTION_CACHE = _DATA_DIR / "riven_auctions_cache.json"
_AUCTION_TTL_SECONDS = 1800          # 拉取新鲜度：距上次拉取超过 30 分钟才重拉
_AUCTION_ENTRY_MAX_AGE_SECONDS = 21600  # 单条拍卖在累积池里最多留 6 小时，防止无限膨胀（wfm 快照会轮换）
_WFM_RIVEN_API = "https://api.warframe.market/v1/auctions"
# 词条全量词库：wfm v2 接口 + 本地缓存，避免手动维护词库（版本更新加新词条能自动跟上）。
_ATTRS_CACHE = _DATA_DIR / "riven_attrs_cache.json"
_ATTRS_TTL_SECONDS = 7 * 24 * 3600   # 词条表新鲜度：7 天（官方很少变动，不必频繁拉）
_WFM_ATTRS_API = "https://api.warframe.market/v2/riven/attributes"
_WFM_HEADERS = {
    "accept": "application/json",
    "Platform": "pc",
    "Language": "zh-hans",
    "User-Agent": "Mozilla/5.0 (X11; Linux aarch64) wm-bot-riven/1.0",
}

# wfm v2 /riven/attributes 中文名 → slug（OCR/文本解析后的词条归一化用）。
# 全集从 v2 接口落地缓存，这里是离线兜底的高频子集。
_ATTR_ZH_TO_SLUG = {
    "暴击几率": "critical_chance", "暴击率": "critical_chance",
    "暴击伤害": "critical_damage", "暴伤": "critical_damage",
    "触发几率": "status_chance", "触发率": "status_chance",
    "触发时间": "status_duration",
    "多重射击": "multishot", "多重": "multishot",
    "伤害": "base_damage", "基伤": "base_damage",
    "近战伤害": "melee_damage",
    "射速": "fire_rate", "攻击速度": "fire_rate", "攻速": "fire_rate",
    "装填速度": "reload_speed", "装填": "reload_speed",
    "弹匣容量": "magazine_capacity", "弹匣": "magazine_capacity",
    "穿透": "punch_through", "变焦": "zoom",
    "后坐力": "recoil", "范围": "range",
    "火焰伤害": "heat_damage", "火伤": "heat_damage",
    "冰冻伤害": "cold_damage", "冰伤": "cold_damage",
    "毒素伤害": "toxin_damage", "毒伤": "toxin_damage",
    "电击伤害": "electric_damage", "电伤": "electric_damage",
    "冲击伤害": "impact_damage", "冲击": "impact_damage",
    "穿刺伤害": "puncture_damage", "穿刺": "puncture_damage",
    "切割伤害": "slash_damage", "切割": "slash_damage",
    "对Grineer伤害": "damage_vs_grineer", "对 infested 伤害": "damage_vs_infested",
    "对Corpus伤害": "damage_vs_corpus", "对 corpus 伤害": "damage_vs_corpus",
}

# 词条评级：正面词条按稀有度/通用性分档（沿用玩家社区共识：暴伤/攻速/多重/基伤为 T1）。
_TIER_T1 = {"critical_damage", "multishot", "base_damage", "melee_damage", "fire_rate"}
_TIER_T2 = {"critical_chance", "status_chance", "range", "status_duration",
            "damage_vs_corpus", "damage_vs_grineer", "damage_vs_infested",
            "heat_damage", "cold_damage", "toxin_damage", "electric_damage",
            "punch_through", "magazine_capacity"}
_TIER_GOOD_NEGATIVE = {"zoom", "impact_damage", "puncture_damage"}

# 各词条紫卡的参考满值（约社区 roll 上限，用于按数值幅度打分；未知词条回退 100）。
# 不同词条满值差异大（触发几率≈100、多重≈180），统一按 100 会高估触发、低估多重。
# 攻击范围 / 穿透 的卡面数值单位是「米」而非百分比（满 roll 约 1.6m / 2.4m），按 100 会几乎不加分。
# 对某族伤害 是「倍率」写法（卡面 x1.47，满 roll 约 1.6 倍），按百分比尺度的 120 会几乎不加分。
_ATTR_REF_VALUE = {
    "critical_chance": 110, "critical_damage": 160, "status_chance": 100,
    "status_duration": 100, "multishot": 180, "base_damage": 165,
    "melee_damage": 165, "fire_rate": 120, "reload_speed": 100,
    "magazine_capacity": 120, "punch_through": 2.4, "range": 1.6,
    "heat_damage": 180, "cold_damage": 180, "toxin_damage": 180,
    "electric_damage": 180, "impact_damage": 180, "puncture_damage": 180,
    "slash_damage": 180, "damage_vs_corpus": 1.6, "damage_vs_grineer": 1.6,
    "damage_vs_infested": 1.6, "zoom": 100, "recoil": 100,
}

# 卡面数值单位：攻击范围 / 穿透按「米」，连击持续时间按「秒」，其余按百分比。
# 带前导空格，直接拼在数值后缀（`+1.5 m` / `+12 秒` / `+93.8%`）。
_ATTR_UNIT = {"range": " m", "punch_through": " m", "combo_duration": " 秒"}

# 自动词库的语义推断规则：接口只给中文名/slug/unit/positiveOnly，没有稀有度字段，
# 新词条的评级按 slug 语义归类（有社区依据），满值按 unit 估。硬编码表已有的优先用硬编码。
# 单一元素 + 复合元素（viral/corrosive/gas/radiation/blast/magnetic）都归元素伤害档 T2。
_ELEMENT_DAMAGE_SLUGS = {
    "heat_damage", "cold_damage", "toxin_damage", "electric_damage",
    "impact_damage", "puncture_damage", "slash_damage",
    "viral", "corrosive", "gas", "radiation", "blast", "magnetic",
}
# unit → 参考满值：接口 unit 字段只有 percent / multiply / seconds / 无。
_UNIT_REF_VALUE = {"percent": 180, "multiply": 1.0, "seconds": 10}


def riven_common_fetch_attrs():
    """作用：从 wfm v2 接口拉全量词条表（中文名↔slug、unit、positiveOnly），不写缓存。

    参数：无。
    返回：(zh_to_slug, slug_meta) 二元组；zh_to_slug={中文名: slug}，
          slug_meta={slug: {"unit": str, "positive_only": bool}}；失败抛异常（不静默）。
    副作用：发网络请求到 api.warframe.market。
    """
    import urllib.request
    req = urllib.request.Request(_WFM_ATTRS_API, headers=_WFM_HEADERS)
    with urllib.request.urlopen(req, timeout=15) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    zh_to_slug, slug_meta = {}, {}
    for item in payload.get("data", []):
        if not isinstance(item, dict):
            continue
        slug = str(item.get("slug") or "")
        if not slug:
            continue
        zh = str((item.get("i18n") or {}).get("zh-hans", {}).get("name") or "").strip()
        if zh:
            zh_to_slug[zh] = slug
        slug_meta[slug] = {
            "unit": str(item.get("unit") or ""),
            "positive_only": bool(item.get("positiveOnly")),
        }
    return zh_to_slug, slug_meta


def riven_common_load_attrs(include_stale=False):
    """作用：读本地词条表缓存，供归一化 / 评级只读使用（查询入口不触发网络请求）。

    参数：include_stale = True 时忽略新鲜度仍返回旧词库（供同步合并用，不直接展示）。
    返回：(zh_to_slug, slug_meta) 二元组；缓存不存在 / 过期（且未要求旧池）/ 损坏返回 (None, None)。
    """
    try:
        raw = json.loads(_ATTRS_CACHE.read_text(encoding="utf-8"))
        fetched = float(raw.get("fetched_at", 0))
        if not include_stale and time.time() - fetched > _ATTRS_TTL_SECONDS:
            return None, None
        zh_to_slug, slug_meta = raw.get("zh_to_slug"), raw.get("slug_meta")
        if not isinstance(zh_to_slug, dict) or not isinstance(slug_meta, dict):
            return None, None
        return zh_to_slug, slug_meta
    except (OSError, ValueError, TypeError):
        return None, None


def riven_common_save_attrs(attr_map):
    """作用：把词条表写入本地缓存（一份数据源一份缓存，多群共用）。

    参数：attr_map = (zh_to_slug, slug_meta) 二元组。
    返回：写入的文件路径（Path）。
    副作用：写本地 data 目录文件。
    """
    zh_to_slug, slug_meta = attr_map
    _DATA_DIR.mkdir(parents=True, exist_ok=True)
    _ATTRS_CACHE.write_text(
        json.dumps({"fetched_at": time.time(), "zh_to_slug": zh_to_slug,
                    "slug_meta": slug_meta}, ensure_ascii=False), encoding="utf-8")
    return _ATTRS_CACHE


def riven_common_sync_attrs():
    """作用：刷新词条表——缓存新鲜直接复用（不发请求）；过期才拉取写回；失败退回旧池并标注。

    参数：无。
    返回：(zh_to_slug, slug_meta, note)；note 为空串表示缓存新鲜或新拉成功，否则是降级说明。
    副作用：缓存过期时发网络请求、写缓存文件。
    """
    fresh_zh, fresh_meta = riven_common_load_attrs(include_stale=False)
    if fresh_zh is not None:
        return fresh_zh, fresh_meta, ""
    old_zh, old_meta = riven_common_load_attrs(include_stale=True)
    try:
        zh_to_slug, slug_meta = riven_common_fetch_attrs()
        riven_common_save_attrs((zh_to_slug, slug_meta))
        return zh_to_slug, slug_meta, ""
    except Exception as exc:
        if old_zh is not None:
            return old_zh, old_meta or {}, f"（词条表刷新失败，用旧缓存：{exc}）"
        return {}, {}, f"（词条表不可用，用内置词库：{exc}）"


def riven_common_attr_ref_value(slug):
    """作用：取词条的参考满值，供评分按数值幅度归一（区别于「稀有度」评级）。

    参数：slug = wfm 词条 slug。
    返回：参考满值数值；内置表优先，新词条按接口 unit 估（percent=180 / multiply=1.0 / seconds=10），都没有返回 100。
    副作用：读本地词库缓存文件。
    """
    if slug in _ATTR_REF_VALUE:
        return _ATTR_REF_VALUE[slug]
    _, slug_meta = riven_common_load_attrs(include_stale=True)
    unit = (slug_meta or {}).get(slug, {}).get("unit", "")
    return _UNIT_REF_VALUE.get(unit, 100)


def riven_common_attr_unit(slug):
    """作用：取词条在卡面上的数值单位，供展示拼接（攻击范围按米、连击持续时间按秒、倍率类按 x）。

    参数：slug = wfm 词条 slug。
    返回：单位串——「 m」/「 秒」带前导空格、「x」表示倍率写法、其余按百分比返回「%」；
          未知 slug 回退「%」。
    副作用：读本地词库缓存文件（接口词库优先，内置表兜底）。
    说明：对某族伤害是倍率写法（卡面 x1.47），单位不是百分比；接口词库的 unit 字段
          已给出 multiply，据此判定，避免把 x1.47 展示成 +1.5%。
    """
    if slug in _ATTR_UNIT:
        return _ATTR_UNIT[slug]
    _, slug_meta = riven_common_load_attrs(include_stale=True)
    unit = (slug_meta or {}).get(slug, {}).get("unit", "")
    if unit == "multiply":
        return "x"
    return "%"


def riven_common_slug_to_zh(slug, fallback=None):
    """作用：把 wfm slug 反查成标准中文名，用于替换 OCR 错字做展示。

    参数：slug = wfm 词条 slug；fallback = 反查不到时沿用的原文（通常传 OCR 原文）。
    返回：标准中文名字符串；反查不到返回 fallback（默认 None）。
    副作用：读本地词库缓存文件（接口词库优先，内置表兜底，不发网络请求）。
    """
    if not slug:
        return fallback
    # 接口词库优先：新词条（viral / projectile_speed 等）只有这里有标准名。
    dynamic_zh, _ = riven_common_load_attrs(include_stale=True)
    for zh, s in (dynamic_zh or {}).items():
        if s == slug:
            return zh
    # 内置表兜底：同 slug 可能有简称与全称（伤害/基伤），取最长的全称展示。
    candidates = [zh for zh, s in _ATTR_ZH_TO_SLUG.items() if s == slug]
    if candidates:
        return max(candidates, key=len)
    return fallback


def riven_common_normalize_attr(name):
    """作用：把 OCR/文本里的中文词条名归一成 wfm slug（内置词库优先，接口词库补充新词条）。

    参数：name = 词条名字符串（如「多重射击」「对 Corpus 的伤害」）。
    返回：slug 字符串；认不出返回 None。
    副作用：读本地词库缓存文件（不存在/损坏时退回内置词库，不发网络请求）。
    """
    if not name:
        return None
    cleaned = str(name).strip().lower().replace("的", "").replace(" ", "")
    normalized = {zh.lower().replace(" ", "").replace("的", ""): slug
                  for zh, slug in _ATTR_ZH_TO_SLUG.items()}
    # 接口词库补充内置表没有的中文名（如「病毒伤害」「投射物速度」「爆炸伤害」等复合元素）。
    # 内置优先：同名词条沿用旧 slug，避免改变既有评分 / 比价行为。
    dynamic_zh, _ = riven_common_load_attrs(include_stale=True)
    for zh, slug in (dynamic_zh or {}).items():
        key = zh.lower().replace(" ", "").replace("的", "")
        normalized.setdefault(key, slug)
    if cleaned in normalized:
        return normalized[cleaned]
    # 长词优先，避免「对 Corpus 伤害」被短词「伤害」抢先匹配成 base_damage
    for zh in sorted(normalized, key=len, reverse=True):
        if zh in cleaned:
            return normalized[zh]
    # OCR 容错：编辑距离 ≤1 覆盖替换/漏字/多字（如「触上几率」←「触发几率」、
    # 「多重射」←「多重射击」）。只在词长 ≥3 时启用，短词容错会误判。
    # 采用带剪枝的编辑距离：长度差 >1 直接排除，避免长串 O(n*m) 无谓计算。
    if len(cleaned) >= 3:
        best, best_dist, best_prefix = None, 2, False
        for zh, slug in normalized.items():
            if len(zh) < 3 or abs(len(zh) - len(cleaned)) > 1:
                continue
            dist = _edit_distance_le_one(cleaned, zh)
            # 编辑距离打平时优先「互为前缀」的漏字匹配：
            # 如「暴击伤」既是「暴击伤害」的漏字，也与「暴击率」距 1，但语义上应是暴击伤害。
            prefix_hit = zh.startswith(cleaned) or cleaned.startswith(zh)
            if dist < best_dist or (dist == best_dist and prefix_hit and not best_prefix):
                best, best_dist, best_prefix = slug, dist, prefix_hit
                if best_dist == 0:
                    break
        if best is not None and best_dist <= 1:
            return best
    return None


def _edit_distance_le_one(a, b):
    """作用：计算两字符串编辑距离，但只区分 0/1/2+（容错只需判断 ≤1）。

    参数：a、b = 待比较字符串（调用前已保证长度差 ≤1）。
    返回：0=完全相同，1=一次替换/插入/删除可互转，2=需要更多次编辑。
    """
    if a == b:
        return 0
    if len(a) == len(b):
        diffs = sum(1 for x, y in zip(a, b) if x != y)
        return 1 if diffs == 1 else 2
    # 长度差 1：短串能否通过删除长串的一个字符得到（覆盖插入/漏字）。
    shorter, longer = (a, b) if len(a) < len(b) else (b, a)
    i = j = 0
    skipped = False
    while i < len(shorter) and j < len(longer):
        if shorter[i] == longer[j]:
            i += 1
        else:
            if skipped:
                return 2
            skipped = True
        j += 1
    return 1


def riven_common_attr_grade(slug, positive=True):
    """作用：按社区共识给单个词条评级（正面 T1/T2/其它；负面 好/一般/致命）。

    参数：slug = wfm 词条 slug；positive = 是否正面词条。
    返回：评级字符串（如「T1」「好负」「致命负」「一般」）；内置表优先，
          接口新词条按语义归类（元素伤害→T2、对某阵营伤害→T2、暴击/多重/基伤→T1）。
    """
    if not slug:
        return "未知"
    is_element = slug in _ELEMENT_DAMAGE_SLUGS
    is_faction = slug.startswith("damage_vs_")
    if positive:
        if slug in _TIER_T1:
            return "T1"
        if slug in _TIER_T2 or is_element or is_faction:
            return "T2"
        return "一般"
    if slug in _TIER_GOOD_NEGATIVE:
        return "好负"
    if slug in _TIER_T1 or slug in _TIER_T2 or is_element or is_faction:
        return "致命负"
    return "一般负"


def riven_common_load_auctions(max_age_seconds=None, include_stale=False):
    """作用：读本地累积拍卖缓存；过期/不存在返回 None（由调用方决定刷新）。

    参数：max_age_seconds = 最大新鲜度（秒），缺省用 _AUCTION_TTL_SECONDS；
          include_stale = True 时忽略新鲜度仍返回旧池（供合并新批次用，不直接展示）。
    返回：拍卖列表（list）；缓存不存在/过期（且未要求旧池）/损坏返回 None。
    """
    if max_age_seconds is None:
        max_age_seconds = _AUCTION_TTL_SECONDS
    try:
        raw = json.loads(_AUCTION_CACHE.read_text(encoding="utf-8"))
        fetched = float(raw.get("fetched_at", 0))
        if not include_stale and time.time() - fetched > max_age_seconds:
            return None
        auctions = raw.get("auctions")
        return auctions if isinstance(auctions, list) else None
    except (OSError, ValueError, TypeError):
        return None


def riven_common_merge_auctions(old_pool, new_batch):
    """作用：把新拉的一批拍卖按 id 去重合并进累积池，淘汰超龄条目。

    参数：old_pool = 旧累积池（list，可能为空）；new_batch = 本次拉取的一批（list）。
    返回：合并后的拍卖列表（每条带 first_seen 时间戳），按 first_seen 升序。
    """
    now = time.time()
    cutoff = now - _AUCTION_ENTRY_MAX_AGE_SECONDS
    by_id = {}
    for item in list(old_pool or []) + list(new_batch or []):
        if not isinstance(item, dict):
            continue
        key = str(item.get("id") or "")
        if not key:
            # 无 id 的条目无法跨批去重，用内容摘要兜底，避免新批次反复堆叠。
            key = "nocontent" if not item else str(sorted(item.items(), key=lambda kv: str(kv[0])))[:200]
        # 保留最早首次见到时间：新条目读自身的 first_seen（缺省 now），
        # 已存在的再取两者较小值，避免旧池重载时被 now 覆盖导致超龄淘汰失效。
        try:
            first_seen = float(item.get("first_seen", now))
        except (TypeError, ValueError):
            first_seen = now
        existing = by_id.get(key)
        if existing is not None:
            try:
                first_seen = min(first_seen, float(existing.get("first_seen", now)))
            except (TypeError, ValueError):
                pass
        if first_seen < cutoff:
            continue
        merged = dict(item)
        merged["id"] = key
        merged["first_seen"] = first_seen
        by_id[key] = merged
    return sorted(by_id.values(), key=lambda x: x.get("first_seen", 0))


def riven_common_save_auctions(auctions):
    """作用：把累积拍卖池写入本地缓存；写前按 first_seen 淘汰超龄条目。

    参数：auctions = 拍卖字典列表（每条可带 first_seen）。
    返回：写入的文件路径（Path）。
    副作用：写本地 data 目录文件。
    """
    cutoff = time.time() - _AUCTION_ENTRY_MAX_AGE_SECONDS
    fresh = []
    for item in auctions or []:
        if not isinstance(item, dict):
            continue
        try:
            seen = float(item.get("first_seen", time.time()))
        except (TypeError, ValueError):
            seen = time.time()
        if seen >= cutoff:
            fresh.append(item)
    _DATA_DIR.mkdir(parents=True, exist_ok=True)
    _AUCTION_CACHE.write_text(
        json.dumps({"fetched_at": time.time(), "auctions": fresh}, ensure_ascii=False),
        encoding="utf-8")
    return _AUCTION_CACHE


def riven_common_fetch_auctions():
    """作用：从 wfm 拉全量拍卖（前 100 条），不写缓存。

    参数：无。
    返回：拍卖字典列表；失败抛异常（不静默）。
    副作用：发网络请求到 api.warframe.market。
    """
    import urllib.request
    req = urllib.request.Request(_WFM_RIVEN_API, headers=_WFM_HEADERS)
    with urllib.request.urlopen(req, timeout=15) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    auctions = (payload.get("payload") or {}).get("auctions") or []
    return auctions
