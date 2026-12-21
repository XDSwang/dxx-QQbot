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
        # 精度按词条单位定：倍率类（对 Grineer 的伤害 x1.47）数值本身是两位小数，
        # 截到一位会把 1.47 变成 1.5，接口按新区间位置算出的品质与整卡评分随之失真
        # （实测该词条品质 14→44、整卡 46→56 分）；百分比类截到一位无损。
        unit = luper_ref_common.luper_ref_common_attr_unit(attr_id)
        if unit == "multiply":
            sent_value = round(value, 3)
            decimals = 3
        else:
            sent_value = round(value, 1)
            decimals = 1
        attrs.append({"id": attr_id, "value": sent_value, "decimals": decimals})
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
        # 倍率类词条（对某族伤害，卡面写法 x1.47）不是百分比：数值按 x 写、
        # 区间给三位小数，避免截成 x1.5 后与接口区间对不上。
        unit = attr.get("unit") or luper_ref_common.luper_ref_common_attr_unit(attr_id)
        is_multiply = (unit == "multiply")
        value_text = (f"x{value:.2f}" if is_multiply else f"{value:+.1f}%")
        parts = [value_text]
        if quality_attr is not None:
            parts.append(f"品质 {quality_attr}")
        if len(rng) == 2:
            if is_multiply:
                parts.append(f"区间 {rng[0]:.3f}~{rng[1]:.3f}")
            else:
                parts.append(f"区间 {rng[0]:.1f}~{rng[1]:.1f}")
        lines.append("%s %s" % (name, "，".join(parts)))
    cache_version = result.get("cache_version")
    if cache_version:
        suffix = "，评分口径已更新仅供参考" if result.get("cache_stale") else ""
        lines.append(f"评分版本：{cache_version}（同武器同词条复用{suffix}）")
    notes = result.get("notes") or []
    score = quality if isinstance(quality, (int, float)) else our_score.get("score", 0)
    rank = "S" if score >= 90 else "A" if score >= 75 else "B" if score >= 55 else "C" if score >= 35 else "D"
    return {"score": score, "rank": rank, "lines": lines,
            "verdict": verdict, "notes": notes}


def luper_actions_render_rich(result, our_score, weapon_category=None):
    """作用：把 luper evaluate 的完整返回渲染成贴近官方分析页的分区文本（空行分块、
    每块首行为分区标题），交给渲染层出卡片；展示只取接口真实字段，不臆造市场分 / 配卡图。

    参数：
      result = luper evaluate 返回的 dict（含 report/assessment/guidance 等原始字段）；
      our_score = 我们自己的评分 dict（接口无数值品质时取它的 score 兜底）；
      weapon_category = 武器类型，近战把 fire_rate 显示成「攻击速度」、枪械显示成「射速」。
    返回：dict，含 score(int)、rank(str)、lines(list[str]，已分好区，空行分隔)；
          接口字段不全时对应分区不输出，整条仍可用。
    副作用：无（纯字段读取与字符串拼装，不发请求、不写文件）。
    说明：数值分析的「区间下限/均值/偏离/区间上限」取自 report.rows[].theory
          （接口实测与官方分析页一致）；偏离% 是当前值相对均值的差，偏低写「低」、
          偏高写「高」，与官方页同口径。综合评分取 assessment 的 quality(数值品质)/
          fit(适配度)/negativeCost(负面代价)；接口没给市场分与配卡方案，故不输出这两项，
          避免编造误导。
    """
    weapon = (result.get("weapon") or {})
    wname = weapon.get("name") or ""
    wen = weapon.get("english") or ""
    blocks = []

    # ① 数值分析：每条词条的实测值 + 理论均值/区间 + 在区间中的位置。
    rows = ((result.get("report") or {}).get("rows") or [])
    stat_lines = []
    for row in rows:
        name = row.get("name") or row.get("id") or ""
        rid = row.get("id") or ""
        if weapon_category is not None and (
                rid == "fire_rate_/_attack_speed" or "射速" in str(name)
                or "攻击速度" in str(name)):
            name = "攻击速度" if weapon_category == "melee" else "射速"
        unit = row.get("unit") or ""
        original = (row.get("original") or {}).get("value")
        theory = row.get("theory") or {}
        lo, mid, hi = theory.get("min"), theory.get("mid"), theory.get("max")
        if original is None:
            continue
        if unit == "multiply":
            val_txt = "x%.2f" % float(original)
            rng_txt = "x%.2f 均值 x%.2f" % (float(lo), float(mid)) if None not in (lo, mid) else ""
            max_txt = "x%.2f" % float(hi) if hi is not None else ""
        else:
            val_txt = "%+.1f%%" % float(original)
            # 图片口径：区间下限 均值 区间中位 偏离% 区间上限；偏离% 是当前值
            # 相对均值的差（当前偏低写「低」、偏高写「高」），不是区间边界绝对值。
            rng_txt = "%.1f%% 均值 %.1f%%" % (float(lo), float(mid)) if None not in (lo, mid) else ""
            max_txt = "%.1f%%" % float(hi) if hi is not None else ""
        if None not in (lo, mid) and mid:
            delta = (float(original) - float(mid)) / float(mid) * 100
            word = "高" if delta >= 0 else "低"
            rng_txt += " %s %.1f%%" % (word, abs(delta))
        if max_txt:
            rng_txt += " " + max_txt
        line = "%s %s" % (name, val_txt)
        if rng_txt:
            line += " | " + rng_txt
        stat_lines.append(line)
    if stat_lines:
        head = "紫卡数值分析"
        if wname or wen:
            head += " · " + "/".join(x for x in (wname, wen) if x)
        blocks.append(head)
        blocks.extend(stat_lines)
        blocks.append("")  # 空行分块，渲染层据此切分区

    # ② 综合评分：只取接口给的维度，缺哪项不显示哪项。
    assess = result.get("assessment") or {}
    q = assess.get("quality")
    fit = assess.get("fit")
    neg = assess.get("negativeCost")
    grade = assess.get("grade")
    parts = []
    if isinstance(q, (int, float)):
        parts.append("数值品质 %s" % int(q))
    if isinstance(fit, (int, float)):
        parts.append("适配度 %s" % int(fit))
    if isinstance(neg, (int, float)):
        parts.append("负面代价 %s" % int(neg))
    overall = q if isinstance(q, (int, float)) else result.get("score")
    if overall is None:
        overall = our_score.get("score", 0)
    rank = grade if grade else (
        "S" if overall >= 90 else "A" if overall >= 75 else "B" if overall >= 55
        else "C" if overall >= 35 else "D")
    parts.append("综合 %s（%s）" % (rank, int(overall)))
    score_lines = ["  " + " / ".join(parts)]
    headline = assess.get("headline")
    if headline:
        score_lines.append("  " + str(headline))
    blocks.append("紫卡综合评分")
    blocks.extend(score_lines)
    blocks.append("")

    # ③ 洗卡建议：只取接口 reroll 的保留/补齐/建议，不臆造配卡图。
    reroll = (result.get("guidance") or {}).get("reroll") or {}
    keep = reroll.get("keep") or []
    missing = reroll.get("missing") or []
    improve = reroll.get("improve") or ""
    advice = []
    if keep:
        advice.append("  建议保留：" + "、".join(str(x) for x in keep))
    if missing:
        advice.append("  可补词条：" + "、".join(str(x) for x in missing))
    if improve:
        advice.append("  " + str(improve))
    if advice:
        blocks.append("洗卡建议")
        blocks.extend(advice)
        blocks.append("")

    # ④ 提示：接口明确「不是强度/市场价值」的口径，写清避免误读。
    note = result.get("scoreNote")
    if note:
        blocks.append("  " + str(note))
        blocks.append("")

    score = overall if isinstance(overall, (int, float)) else 0
    rank = str(rank)
    # 去掉末尾空行，避免渲染层多出空块。
    while blocks and blocks[-1] == "":
        blocks.pop()
    return {"score": int(score), "rank": rank, "lines": blocks}
