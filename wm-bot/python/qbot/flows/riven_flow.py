"""紫卡分析组合层（编排）。

调度顺序：图片下载→OCR（固定用 ocr-pkg 包，或直接用文本）→解析→评分→拍卖累积池（合并新批次）→分级比价→组回复。
动作在 riven_actions，公共能力在 riven_common，OCR 包封装在 ocr_engine_flow；本层只调度不重新实现。
"""

import wm
from PIL import Image

from ..actions import luper_actions, riven_actions
from ..common import luper_ref_common, riven_common
from . import ocr_engine_flow


def _ocr_image_to_text(img_path):
    """作用：把本地图片用纯 onnx OCR 识别成按行拼接的文本，供 riven_actions_parse_text 解析。

    调度：PIL 打开图片 → ocr_engine_flow_run 识别（固定用 ocr-pkg 包，
    返回按阅读顺序的行 dict）→ 取每行 text 用换行拼成整段文本；本函数只做胶水，不重新实现 OCR 算法。
    参数：img_path = 本地图片路径（Path/str）。
    返回：识别文本字符串；OCR 失败抛异常，由上层 riven_flow_analyze 兜底成提示串。
    副作用：首次调用会加载 det/rec 模型到内存（包内会话缓存复用）。
    """
    with Image.open(img_path) as img:
        lines = ocr_engine_flow.ocr_engine_flow_run(img)
    return "\n".join(line["text"] for line in lines if line.get("text"))


def _resolve_weapon_slug(parsed):
    """把解析出的武器名翻成 wfm 英文 slug（组合层借用 wm 的中英词库能力）。

    依次尝试 weapon_zh / weapon / weapon_candidates（解析层收集的全部武器名
    候选行）：图标噪声（如「锁定」「wP」）翻不出英文会被自动跳过，真名靠后也能兜住。

    参数：parsed = riven_actions_parse_text 的结果。
    返回：英文 slug 字符串或 None。
    """
    candidates = [parsed.get("weapon_zh"), parsed.get("weapon")]
    candidates.extend(parsed.get("weapon_candidates") or [])
    for candidate in candidates:
        if not candidate:
            continue
        try:
            en = wm.translate_zh_to_en(candidate)
            if en:
                return wm.riven_slug(en)
        except Exception:
            continue
    return None


def _grade_with_luper(parsed, our_score, weapon_en, weapon_category=None):
    """作用：优先用 lupertool 外部评级，失败降级到我们自己的评分，并给出降级标记。

    调度：组装请求 → 调 evaluate（内部先查同武器同词条缓存）→ 渲染评级行；任一步失败
    （含映射不全、网络错、API 返回不完整）就用 our_score 兜底。本层只调度，不重新实现。

    参数：parsed = 解析结果；our_score = riven_actions_score 的结果（降级用）；
          weapon_en = 武器英文 slug（辅助 luper 武器 id 映射）；
          weapon_category = 武器类型，供「射速 / 攻击速度」按武器类型显示。
    返回：(grade_dict, degraded) — grade_dict 含 score/rank/lines/verdict/notes；
          degraded=True 表示用了内置评级，入口需加提醒。
    副作用：缓存未命中时发外网 HTTPS 请求（luper evaluate）。
    """
    try:
        payload = luper_actions.luper_actions_build_payload(parsed, weapon_en)
        if not payload:
            return our_score, True
        result = luper_ref_common.luper_ref_common_evaluate(payload)
        if not result:
            return our_score, True
        grade = luper_actions.luper_actions_render(result, our_score, weapon_category)
        # 富渲染：用接口完整字段生成分区分析行，挂在 grade 上供入口优先展示；
        # 渲染失败不影响已有的简版评级，按降级处理只回简版。
        try:
            rich = luper_actions.luper_actions_render_rich(
                result, our_score, weapon_category)
            if rich.get("lines"):
                grade["rich_lines"] = rich["lines"]
        except Exception:
            pass
        return grade, False
    except Exception:
        return our_score, True


def riven_flow_analyze(ctx, text, image_url=None):
    """作用：完成一次紫卡分析——取图/文本、解析、评分、比价，返回可发送的回复文本。

    参数：ctx = 事件上下文（用于拿序号）；text = 用户文本；image_url = QQ 附件图片 URL（可选）。
    返回：回复字符串；失败时返回带原因的提示串（不抛异常给入口）；
          只发指令词、没带任何内容也没带图时返回空串（入口按「静默」处理，不回复）。
    副作用：可能写本地图片文件 / 缓存文件 / 发 wfm 网络请求。
    """
    # 词库同步：缓存新鲜直接复用，过期才拉 w2 全量词条表写回；失败退回旧池/内置表，
    # 不影响本次分析。必须在解析前调，因为 normalize 依赖词库缓存。
    try:
        riven_common.riven_common_sync_attrs()
    except Exception:
        pass
    raw_text = ""
    source_note = ""
    if image_url:
        try:
            img_path = riven_actions.riven_actions_download_image(
                image_url, seq=ctx.get("msg_idx"))
            raw_text = _ocr_image_to_text(img_path)
            source_note = "（图片 OCR，识别可能有误，可补发文字纠正）"
        except Exception as exc:
            return f"紫卡识别失败：{exc}。可以改用文字发词条（武器名 + 每行一条属性）"
    else:
        raw_text = text

    parsed = riven_actions.riven_actions_parse_text(raw_text)
    if not parsed.get("stats"):
        # 只发指令词、没带内容也没带图 = 裸指令：静默，不回复。
        # 带图却读不出词条属于「发了但没识别出来」，仍要给出格式提示。
        if not image_url:
            return ""
        return ("没读出紫卡词条。请发图片，或按这种格式发文字：\n"
                "武器名\n+93.8% 触发几率\n+110.1% 暴击几率\n+122.8% 多重射击\n-59% 对 Corpus 的伤害\n"
                "（攻击范围 / 穿透用米：+1.5m 攻击范围；连击持续时间用秒：+12秒 连击持续时间）")
    # 图片 OCR 才修负号：紫卡必有负面词条，OCR 读丢负号会让全部词条判正、luper
    # 按「最多 1 负」拒评且不给区间；手打文本尊重用户原符号，不做推断。
    if image_url:
        riven_actions.riven_actions_repair_lost_minus(parsed)
    weapon = parsed.get("weapon") or "未识别武器"
    weapon_slug = _resolve_weapon_slug(parsed)
    weapon_category = luper_ref_common.luper_ref_common_weapon_category(
        parsed.get("weapon_zh"), weapon_slug)
    our_score = riven_actions.riven_actions_score(parsed, weapon_category)
    # 评级：优先外部 luper API，失败降级内置评级并标记（入口加一行小字提醒）。
    score, degraded = _grade_with_luper(parsed, our_score, weapon_slug, weapon_category)

    # 拍卖缓存：新鲜则直接读累积池；过期才拉新批并与旧池按 id 合并写回。
    # wfm 全量接口固定 100 条且快照轮换，累积多批可覆盖更多武器；刷新失败不影响词条分析。
    auctions = riven_common.riven_common_load_auctions()
    price_note = ""
    if auctions is None:
        try:
            new_batch = riven_common.riven_common_fetch_auctions()
            old_pool = riven_common.riven_common_load_auctions(include_stale=True) or []
            auctions = riven_common.riven_common_merge_auctions(old_pool, new_batch)
            riven_common.riven_common_save_auctions(auctions)
        except Exception:
            auctions = riven_common.riven_common_load_auctions(include_stale=True) or []
            price_note = "（wfm 价格源暂时不可用，用历史缓存参考）" if auctions else "（wfm 价格源暂时不可用，本次只有词条分析）"
    price = riven_actions.riven_actions_match_price(parsed, auctions, weapon_slug=weapon_slug)

    rich = score.get("rich_lines")
    if rich:
        # 接口数据完整：用官方分析页同款分区行（数值分析 / 综合评分 / 洗卡建议）。
        lines = [f"🌸 紫卡分析 · {weapon} {source_note}"]
        lines.extend(rich)
    else:
        # 降级：接口不可用或字段不全，沿用原来的简版评级文本。
        lines = [
            f"🌸 紫卡分析 · {weapon} {source_note}",
            f"综合评分：{score['rank']}（{score['score']}/100）",
            "词条评级：",
        ]
        lines.extend("  " + s for s in score["lines"])
        if score.get("verdict"):
            lines.append(f"评价：{score['verdict']}")
        for note in (score.get("notes") or [])[:2]:
            lines.append(f"· {note}")
    full, partial = price["full"], price["partial"]
    price_lines = []
    if full["count"]:
        if full["count"] == 1:
            price_lines.append(f"wfm 精确参考：同武器+全部词条命中 1 条，{full['median']} platinum")
        else:
            price_lines.append(f"wfm 精确参考：同武器+全部词条命中 {full['count']} 条，"
                               f"中位 {full['median']}，区间 {full['low']}~{full['high']} platinum")
    if partial["count"]:
        price_lines.append(f"wfm 粗略参考：同武器+部分词条命中 {partial['count']} 条，"
                           f"中位 {partial['median']}，区间 {partial['low']}~{partial['high']} platinum")
    if not full["count"] and not partial["count"]:
        if price["weapon_count"]:
            price_lines.append(f"wfm 累积池有 {price['weapon_count']} 张同武器，但词条都不匹配，暂无参考价")
        else:
            price_lines.append("wfm 累积池里还没抽到这把武器（全量接口每批 100 条、快照轮换，多用几次会积累更多）")
    if price_note:
        price_lines.append(price_note)
    if price_lines:
        if rich:
            lines.append("")
            lines.append("价格参考")
            lines.extend("  " + x for x in price_lines)
        else:
            lines.extend(price_lines)
    lines.append("价格仅供参考，挂单价不等于成交价")
    if rich:
        # 指令引导只用我们真实存在的 zk / WM，不搬别人机器人的「洗卡推荐/配卡指南」。
        lines.append("")
        lines.append("继续查询")
        lines.append(f"  ZK {weapon}：查这把紫卡拍卖")
        # WM 查的是物品（成品/部件/机体）；紫卡名（如 Cori-cronican）不是物品名，
        # 带上会被 resolve_query_name 剥掉、实际仍查武器本体，反让人以为能查到那张
        # 紫卡，故 WM 行只用武器本体名 weapon_zh（无中文名时回退到 weapon）。
        lines.append(f"  WM {parsed.get('weapon_zh') or weapon}：查成品/部件价格")
    if degraded:
        lines.append("（ℹ️ 外部评级源暂不可用，本次用内置评级）")
    return "\n".join(lines)
