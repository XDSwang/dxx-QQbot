"""紫卡外部评级（lupertool）公共能力：静态参考数据加载 + id 映射 + 评级 API 调用。

数据来自 warframe.lupertool.com 的 `/api/riven-analysis/reference`（647 武器 + 50 词条），
作为静态快照随代码推送，放本目录 refdata/ 下避免被 data/ 排除规则跳过。
本模块只做「参数进、返回值出」的纯能力：查映射、发请求、解析返回；不含紫卡业务判断。
"""
import json
import urllib.request
from pathlib import Path

_REFDATA = Path(__file__).resolve().parent / "refdata" / "luper_reference.json"
_EVALUATE_URL = "https://warframe.lupertool.com/api/riven-analysis/evaluate"
_TIMEOUT = 12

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


def luper_ref_common_evaluate(payload):
    """作用：把结构化紫卡数据 POST 给 luper 评级 API，返回原始评级结果。

    参数：payload = dict，含 weapon(luper id)/rank/attributes([{id,value,decimals}])/route。
    返回：API 返回的 dict；HTTP 非 200、超时或 score 为 None（识别不全）时返回 None。
    副作用：发外网 HTTPS 请求（超时 12 秒），失败不抛异常、返回 None 交给上层降级。
    """
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        _EVALUATE_URL, data=body,
        headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict) or data.get("score") is None or not data.get("weapon"):
        return None
    return data
