"""紫卡外部评级动作层：把我们解析出的紫卡转成 luper 评级请求，并把返回渲染成中文行。

每个函数只做一件最小能力；流程判断在 riven_flow 组合层。
"""
from ..common import luper_ref_common


def luper_actions_build_payload(parsed, weapon_en=None):
    """作用：把 riven_actions_parse_text 的结果转成 luper evaluate API 的请求体。

    参数：parsed = 解析结果(dict)；weapon_en = 可选的武器英文 slug（辅助映射武器 id）。
    返回：可直接 POST 的 dict；武器或有效词条映射不全时返回 None（上层降级）。
    副作用：只读本地参考数据做 id 映射。
    """
    weapon_id = luper_ref_common.luper_ref_common_weapon_id(
        parsed.get("weapon_zh") or parsed.get("weapon"), weapon_en)
    if not weapon_id:
        return None
    attrs = []
    for st in parsed.get("stats", []):
        attr_id = luper_ref_common.luper_ref_common_attr_id(st.get("slug"))
        if not attr_id:
            continue
        value = st.get("value", 0)
        # luper 用带符号数值表示正/负；倍数/米制写法数值本身已是绝对值。
        attrs.append({"id": attr_id, "value": round(value, 1), "decimals": 1})
    # luper API 要求至少 2 条有效词条，单词条/映射不足会返回 422。
    if len(attrs) < 2:
        return None
    try:
        rank = int(parsed.get("rank") or 8)
    except (TypeError, ValueError):
        rank = 8
    return {"weapon": weapon_id, "rank": rank, "attributes": attrs, "route": "auto"}


def luper_actions_attr_quality(value, rng, stated=None):
    """作用：算单个词条的品质值（0~100），口径与 luper 一致。

    参数：value = 词条数值；rng = luper 给的 [下限, 上限] 理论区间；
          stated = luper 直接给的品质值（score 非 null 时才有）。
    返回：int 品质值；优先用 stated，缺失时按数值在区间内位置线性算（低于下限 0、
          高于上限 100），rng 无效返回 None。
    副作用：无（纯计算）。
    """
    if stated is not None:
        return int(stated)
    if not isinstance(rng, (list, tuple)) or len(rng) != 2:
        return None
    try:
        low, high = float(rng[0]), float(rng[1])
        if high <= low:
            return None
        return max(0, min(100, int(round((float(value) - low) / (high - low) * 100))))
    except (TypeError, ValueError):
        return None


def luper_actions_render(result, our_score, weapon_category=None):
    """作用：把 luper 评级 API 返回渲染成可发送的中文评级文本（替代我们的评分行）。

    参数：result = luper evaluate 返回的 dict（可能带 cache_version/cache_stale）；
          our_score = 我们自己的评分 dict（取 rank/score 兜底展示）；
          weapon_category = 武器类型，近战用「攻击速度」、枪械用「射速」。
    返回：dict，含 score(luper 数值品质或 our_score 兜底)、rank、lines(list[str])。
    副作用：无。
    """
    verdict = result.get("verdict") or ""
    quality = result.get("score")
    lines = []
    for attr in result.get("attributes") or []:
        name = attr.get("name") or attr.get("id")
        attr_id = attr.get("id") or ""
        if weapon_category is not None and (
                attr_id == "fire_rate_/_attack_speed"
                or "射速" in str(name) or "攻击速度" in str(name)):
            name = "攻击速度" if weapon_category == "melee" else "射速"
        value = attr.get("value", 0)
        rng = attr.get("range") or []
        # score=null 时 luper 不给 quality，但给了 range；按同一口径算品质，
        # 保证降级/复用时也显示「品质 + 区间」，不再退回内置的 T1 档位。
        quality_attr = luper_actions_attr_quality(value, rng, attr.get("quality"))
        tail = f"，品质 {quality_attr}" if quality_attr is not None else ""
        if len(rng) == 2:
            tail += f"，区间 {rng[0]:.1f}~{rng[1]:.1f}"
        lines.append(f"{name} {value:+.1f}%{tail}")
    cache_version = result.get("cache_version")
    if cache_version:
        suffix = "，评分口径已更新仅供参考" if result.get("cache_stale") else ""
        lines.append(f"评分版本：{cache_version}（同武器同词条复用{suffix}）")
    notes = result.get("notes") or []
    score = quality if isinstance(quality, (int, float)) else our_score.get("score", 0)
    rank = "S" if score >= 90 else "A" if score >= 75 else "B" if score >= 55 else "C" if score >= 35 else "D"
    return {"score": score, "rank": rank, "lines": lines,
            "verdict": verdict, "notes": notes}
