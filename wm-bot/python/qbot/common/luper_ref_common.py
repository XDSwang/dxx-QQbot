"""紫卡外部评级（lupertool）公共能力：静态参考数据加载 + id 映射 + 评级 API 调用。

数据来自 warframe.lupertool.com 的 `/api/riven-analysis/reference`（647 武器 + 50 词条），
作为静态快照随代码推送，放本目录 refdata/ 下避免被 data/ 排除规则跳过。
本模块只做「参数进、返回值出」的纯能力：查映射、发请求、解析返回；不含紫卡业务判断。
"""
import hashlib
import json
import time
import urllib.request
from pathlib import Path

_REFDATA = Path(__file__).resolve().parent / "refdata" / "luper_reference.json"
_DATA_DIR = Path(__file__).resolve().parents[2] / "data"
_EVAL_CACHE = _DATA_DIR / "luper_eval_cache.json"
_EVALUATE_URL = "https://warframe.lupertool.com/api/riven-analysis/evaluate"
_TIMEOUT = 12
# 缓存有效性由评分数据版本决定（版本不变就一直复用，不看时间）；fetch_at 只用于容量淘汰。
_EVAL_CACHE_MAX_ENTRIES = 200

# 我们的 slug → luper 词条 id 的特殊映射；未列出的 slug 默认与 luper id 同名（21 个直连）。
_SLUG_TO_LUPER = {
    "base_damage": "base_damage_/_melee_damage",
    "melee_damage": "base_damage_/_melee_damage",
    "fire_rate": "fire_rate_/_attack_speed",
}

_ref_cache = None


def luper_ref_common_load():
    """作用：加载 luper 参考数据（武器列表 + 词条列表），进程内缓存复用。

    参数：无。
    返回：dict（含 weapons/attributes）；文件缺失返回 None。
    副作用：首次调用读本地 json 文件，之后用内存缓存。
    """
    global _ref_cache
    if _ref_cache is not None:
        return _ref_cache
    try:
        with open(_REFDATA, encoding="utf-8") as fh:
            _ref_cache = json.load(fh)
    except (OSError, ValueError):
        _ref_cache = None
    return _ref_cache


def luper_ref_common_weapon_id(weapon_zh, weapon_en=None):
    """作用：把武器名翻成 luper 的武器 id（需要完整 /Lotus/... 路径，中文/英文短名都不认）。

    参数：weapon_zh = 解析出的武器中文名；weapon_en = 可选的英文 slug（由 wm 词库翻译得到）。
    返回：luper 武器 id 字符串；映射不到返回 None。
    副作用：只读本地参考数据。
    """
    ref = luper_ref_common_load() or {}
    weapons = ref.get("weapons") or []
    by_zh = {w.get("name"): w.get("id") for w in weapons}
    if weapon_zh and weapon_zh in by_zh:
        return by_zh[weapon_zh]
    # 紫卡名可能是「托里德Crita-caritis」，用中文子串再试一次。
    if weapon_zh:
        for w in weapons:
            name = w.get("name") or ""
            if name and name in weapon_zh:
                return w.get("id")
    if weapon_en:
        by_en = {str(w.get("english", "")).lower(): w.get("id") for w in weapons}
        return by_en.get(str(weapon_en).lower())
    return None


def luper_ref_common_weapon_category(weapon_zh, weapon_en=None):
    """作用：查武器类型，供「射速 / 攻击速度」这类随武器类型变化的标准名使用。

    参数：weapon_zh = 解析出的武器中文名；weapon_en = 可选的英文 slug（辅助匹配）。
    返回：category 字符串（melee / pistol / rifle / shotgun / archgun）；查不到返回 None。
    副作用：只读本地参考数据，不发网络请求。
    """
    ref = luper_ref_common_load() or {}
    weapons = ref.get("weapons") or []
    by_zh = {w.get("name"): w.get("category") for w in weapons}
    if weapon_zh and weapon_zh in by_zh:
        return by_zh[weapon_zh]
    if weapon_zh:
        for w in weapons:
            name = w.get("name") or ""
            if name and name in weapon_zh:
                return w.get("category")
    if weapon_en:
        by_en = {str(w.get("english", "")).lower(): w.get("category") for w in weapons}
        return by_en.get(str(weapon_en).lower())
    return None


def luper_ref_common_attr_unit(attr_id):
    """作用：查 luper 词条的单位，用于决定数值该按几位精度发送。

    参数：attr_id = luper 词条 id（如 damage_vs_grineer / critical_chance）。
    返回：单位字符串（percent / multiply / flat / seconds / percent_hidden）；
          参考数据里没有该词条返回 None。
    副作用：只读本地参考数据。
    说明：单位是精度的判据——倍率类（multiply，如「对 Grineer 的伤害」x1.47）
          数值本身就是两位小数，截到一位会把 1.47 变成 1.5，接口按新区间位置
          算出的品质与整卡评分随之失真；百分比类截到一位无损。
    """
    if not attr_id:
        return None
    ref = luper_ref_common_load() or {}
    for a in (ref.get("attributes") or []):
        if a.get("id") == attr_id:
            return a.get("unit")
    return None


def luper_ref_common_attr_id(slug):
    """作用：把我们的词条 slug 翻成 luper 词条 id。

    参数：slug = riven_common 归一化后的词条 slug。
    返回：luper 词条 id 字符串；映射不到返回 None。
    副作用：只读本地参考数据。
    """
    if not slug:
        return None
    if slug in _SLUG_TO_LUPER:
        return _SLUG_TO_LUPER[slug]
    ref = luper_ref_common_load() or {}
    known = {a.get("id") for a in (ref.get("attributes") or [])}
    return slug if slug in known else None


def luper_ref_common_score_version():
    """作用：取当前评分口径版本（随机本地参考数据快照更新），作为缓存有效性判据。

    参数：无。
    返回：version 字符串（如 riven-76a3e34b4fd759e2）；参考数据缺失或没版本时返回空串。
    副作用：只读本地参考数据（进程内缓存复用）。
    说明：luper 的 reference / evaluate 都返回同一 version，随参考数据快照一起推送。
          版本不变说明评分口径没变，既往评分可一直复用；版本变了才需要重查接口。
    """
    ref = luper_ref_common_load() or {}
    return str(ref.get("version") or "")


def luper_ref_common_eval_cache_key(payload):
    """作用：按「武器 + 段位 + 词条集合」生成稳定缓存键，词条顺序不影响命中。

    参数：payload = luper evaluate 请求体（weapon/rank/attributes/route）。
    返回：sha256 十六进制字符串。
    副作用：无（纯函数）。
    """
    attrs = sorted(
        ({"id": a.get("id"), "value": a.get("value"), "decimals": a.get("decimals")}
         for a in (payload.get("attributes") or []) if isinstance(a, dict)),
        key=lambda item: (str(item.get("id")), str(item.get("value"))))
    body = {
        "weapon": payload.get("weapon"), "rank": payload.get("rank"),
        "route": payload.get("route"), "attributes": attrs,
    }
    canonical = json.dumps(body, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def luper_ref_common_eval_cache_load():
    """作用：读评级结果缓存全文。

    参数：无。
    返回：dict（缓存键 → {fetched_at, result}）；文件缺失 / 损坏返回空 dict。
    副作用：只读本地缓存文件。
    """
    try:
        raw = json.loads(_EVAL_CACHE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    entries = raw.get("entries") if isinstance(raw, dict) else None
    return entries if isinstance(entries, dict) else {}


def luper_ref_common_eval_cache_get(payload):
    """作用：取同一武器同一词条的既往评级结果。

    参数：payload = luper evaluate 请求体。
    返回：dict（result / fetched_at / stale）；没有缓存返回 None。stale=True 表示缓存
          记录的评分版本与当前版本不一致（接口口径已更新），调用方需重查、并仅在重查
          失败时降级标注复用。
    副作用：只读本地缓存文件。
    """
    entry = luper_ref_common_eval_cache_load().get(luper_ref_common_eval_cache_key(payload))
    if not isinstance(entry, dict) or not isinstance(entry.get("result"), dict):
        return None
    fetched_at = float(entry.get("fetched_at", 0))
    version = str(entry.get("version") or "")
    # 版本不一致（含旧缓存没记版本）才算过期；与查询时间无关。
    stale = version != luper_ref_common_score_version()
    return {"result": entry["result"], "fetched_at": fetched_at,
            "version": version, "stale": stale}


def luper_ref_common_eval_cache_put(payload, result):
    """作用：把本次评级结果按武器+词条写入缓存，记录当前评分版本；超上限按时间淘汰。

    参数：payload = luper evaluate 请求体；result = API 返回的 dict。
    返回：写入的缓存文件路径（Path）。
    副作用：写本地 data 目录缓存文件。
    """
    entries = luper_ref_common_eval_cache_load()
    entries[luper_ref_common_eval_cache_key(payload)] = {
        "fetched_at": time.time(), "version": luper_ref_common_score_version(),
        "result": result,
    }
    if len(entries) > _EVAL_CACHE_MAX_ENTRIES:
        oldest = sorted(entries, key=lambda key: float(entries[key].get("fetched_at", 0)))
        for key in oldest[:len(entries) - _EVAL_CACHE_MAX_ENTRIES]:
            del entries[key]
    _DATA_DIR.mkdir(parents=True, exist_ok=True)
    _EVAL_CACHE.write_text(
        json.dumps({"entries": entries}, ensure_ascii=False), encoding="utf-8")
    return _EVAL_CACHE


def _luper_ref_common_with_cache_note(result, version, stale):
    """作用：给复用结果打上评分版本标记，供展示层明确标注。

    参数：result = 缓存里的评级结果；version = 该结果对应的评分版本；stale = 版本是否已变。
    返回：带 cache_version / cache_stale 字段的新 dict（不改原对象）。
    副作用：无。
    """
    out = dict(result)
    out["cache_version"] = version or ""
    out["cache_stale"] = bool(stale)
    return out


def luper_ref_common_evaluate(payload):
    """作用：取评级结果——同武器同词条且评分版本未变时复用缓存，变了或未命中才重查接口。

    参数：payload = dict，含 weapon(luper id)/rank/attributes([{id,value,decimals}])/route。
    返回：评级 dict；复用结果带 cache_version / 可能 cache_stale=True，新查也带
          cache_version；重查失败且有旧缓存则降级标注旧版本；无缓存且失败返回 None。
    副作用：缓存未命中或版本变更时发外网 HTTPS 请求（超时 12 秒），成功写本地缓存；
            不抛异常，失败交给上层降级。
    """
    cached = luper_ref_common_eval_cache_get(payload)
    if cached and not cached["stale"]:
        return _luper_ref_common_with_cache_note(
            cached["result"], cached["version"], False)
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        _EVALUATE_URL, data=body,
        headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception:
        if cached:
            return _luper_ref_common_with_cache_note(
                cached["result"], cached["version"], True)
        return None
    # score 为 null 只表示 luper 拒绝对整张卡打分（如数值超出当前版本范围、要求核对），
    # 不等于接口失败：attributes 里的 range / quality 仍有效，照常缓存与展示，供降级复用。
    if not isinstance(data, dict) or not data.get("weapon") or not data.get("attributes"):
        if cached:
            return _luper_ref_common_with_cache_note(
                cached["result"], cached["version"], True)
        return None
    luper_ref_common_eval_cache_put(payload, data)
    return _luper_ref_common_with_cache_note(data, luper_ref_common_score_version(), False)
