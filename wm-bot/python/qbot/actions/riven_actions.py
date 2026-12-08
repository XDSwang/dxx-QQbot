"""紫卡分析动作层（执行层）。

每个函数只做一件最小能力：下载图片 / OCR 识别 / 文本解析 / 生成编码 /
词条评分 / 拍卖比价。流程判断与调度在 riven_flow 组合层。
"""

import json
import re
import time
import urllib.request
from pathlib import Path

from ..common import riven_common

_RECV_DIR = Path(__file__).resolve().parents[2] / "data" / "riven_recv"


def riven_actions_download_image(image_url, seq=None):
    """作用：下载 QQ 附件图片到本地待识别目录（副作用：写本地文件）。

    参数：image_url = 事件 attachments[].url；seq = 用于文件名的序号，缺省用时间戳。
    返回：本地图片路径（Path）；失败抛异常。
    """
    _RECV_DIR.mkdir(parents=True, exist_ok=True)
    name = f"{seq or int(time.time() * 1000)}.jpg"
    dest = _RECV_DIR / name
    req = urllib.request.Request(image_url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        dest.write_bytes(resp.read())
    return dest


def riven_actions_clean_ocr_stat_line(text):
    """作用：清掉 OCR 把卡面图标误读成噪声后夹在词条数值周围的短 ASCII 碎片。

    参数：text = 单行 OCR 文本（如「6+180.3%暴击几率」「+6+127.3%多重射击」
          「+127.3%o多重射击」「锁定+127.3%多重射击」）。
    返回：可被词条正则解析的规整行 `符号+数值%词条名`；不是词条行（没有数值或
          数值与中文之间不是合法分隔符）时原样返回。
    副作用：无（纯字符串处理）。
    说明：图标噪声不只在行首，也可能落在符号与数字之间、百分号之后、甚至词条名
          中间。以「后面紧跟合法分隔符与中文词条名的数值」为锚点重建该行，只认
          数值前后的短 ASCII 噪声；中文前缀（如 OCR 直接读出「锁定」）不影响锚点，
          但武器名行没有合法数值分隔符、不会被当成词条，避免误伤。
    """
    s = text or ""
    value_runs = list(re.finditer(r"\d[\d.]*", s))
    for value_run in reversed(value_runs):
        tail = s[value_run.end():]
        # @ 也是图标噪声常见读法（如毒素图标读成「%@毒素伤害」），与 √·× 同列。
        separator_match = re.match(
            r"(?:%|m|M|米|秒|√|·|×|x|@|[.\s]|\d{1,2}|[A-Za-z]){0,10}", tail)
        separator = separator_match.group()
        attr_text = tail[len(separator):]
        if not attr_text or not re.match(r"[\u4e00-\u9fff]", attr_text):
            continue
        if re.search(r"\d+\.\d+", separator):
            continue
        before_value = s[:value_run.start()]
        sign_match = re.search(r"([+\-x×X])[0-9A-Za-z. ]{0,4}$", before_value)
        if sign_match:
            sign = sign_match.group(1)
        elif re.fullmatch(r"[0-9A-Za-z. ]{0,8}", before_value):
            sign = ""
        else:
            continue
        value_text = value_run.group().strip(".")
        try:
            float(value_text)
        except ValueError:
            continue
        # 词条名中间的短 ASCII 噪声（如「多6重射击」）不是内容，中文之间的空格
        # 加英文词（如「对 Corpus 的伤害」）超过 4 字符，不在此清理范围内。
        attr_text = re.sub(r"(?<=[\u4e00-\u9fff])[0-9A-Za-z. ]{1,4}(?=[\u4e00-\u9fff])",
                           "", attr_text)
        attr_text = re.sub(r"[0-9A-Za-z. ]{1,4}$", "", attr_text).strip()
        return "%s%s%%%s" % (sign, value_text, attr_text)
    return s


def riven_actions_weapon_zh_known(zh):
    """作用：判断中文武器名能否翻成英文（词库命中），用于多候选武器名行择优。

    参数：zh = 纯中文武器名段（≥2 连续中文）。
    返回：bool，词库能翻出英文 True；未收录 / 词库模块不可用 False。
    副作用：无（只读本地 i18n 词库缓存，不发网络请求）。
    说明：卡面图标可能被 OCR 读成含 ≥2 中文的其他行（如「锁定」），按出现顺序
          会排在真武器名前面、抢占武器名位；真武器名的中文段几乎都在词库，
          噪声词（锁定/多重/暴击等图标词）不是武器名，用词库择优可跳过噪声。
    """
    try:
        import wm
    except Exception:
        return False
    try:
        return bool(wm.translate_zh_to_en(zh))
    except Exception:
        return False


def riven_actions_looks_like_weapon_name(text):
    """作用：判断一行 OCR 文本是否像紫卡武器名，用于跳过行首图标/编号噪声。

    参数：text = 单行已 strip 的 OCR 文本。
    返回：True 表示含 ≥2 连续中文或 ≥2 连续英文字母；否则 False。
    副作用：无（纯字符串判断）。
    说明：卡面顶部单字噪声（OCR 读出的「容」「海」「y」等）不能占住武器名位，
          否则真名（如「原子矿融炮」）永远解析不到、评级请求为 None；真正武器名
          至少 2 字/2 字母，故用连续性长度判定而非「任意中文/字母」。
    """
    return bool(re.search(r"[\u4e00-\u9fff]{2,}", text)
                or re.search(r"[A-Za-z]{2,}", text))


def riven_actions_parse_text(raw_text):
    """作用：从 OCR/用户文本里解析出武器名（含紫卡前后缀）与词条数值（结构化）。

    词条按结构判定（不依赖词库）：符号(+/-/x，可省)+数字+分隔符(%/单位/噪声)+中文名，
    如 `+93.8% 触发几率`、`+2.3攻击范围`（OCR 漏单位）、`x0.59 对 Corpus 的伤害`。
    slug 认不出时为 None 仍保留词条（用 OCR 原文展示、给默认评分），绝不因词库丢弃。
    武器名多候选择优：收集所有含 ≥2 连续中文的行，按「词库能翻成英文 > 首个中文
    候选 > 首个 ≥2 字母行」择优（图标噪声「锁定」「wP」翻不出英文会被跳过）；
    「段位」行不算武器名；`-` 结尾断裂紫卡名与下一行短 ASCII 续行合并
    （如「托里德Crita-」+「caritis」）。

    参数：raw_text = 原始文本（紫卡卡面文字或手打词条）。
    返回：dict，含 weapon(str)、weapon_zh(str)、weapon_candidates(list[str]，供
          下游 slug 解析逐个兜底)、stats(list[{name,slug,value,positive}])；
          解析不到 weapon 为 None。
    """
    raw_lines = [ln.strip() for ln in (raw_text or "").splitlines() if ln.strip()]
    # OCR 常把卡面顶部紫卡名拆成两行（「托里德Crita-」+「caritis」），先把续行拼回；
    # 只在以连字符结尾的行后拼接短纯 ASCII 续行，避免吞掉下面的词条或段位行。
    lines = []
    i = 0
    while i < len(raw_lines):
        cur = raw_lines[i]
        if (i + 1 < len(raw_lines) and re.search(r"[-－—]\s*$", cur)
                and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9·\-']{1,29}", raw_lines[i + 1])):
            lines.append(cur + raw_lines[i + 1])
            i += 2
        else:
            lines.append(cur)
            i += 1
    # 卡面第一行通常是「武器名 + 紫卡前缀后缀」，如「斯特朗 Crita-hexacan」。
    # 武器名多候选收集：所有含 ≥2 连续中文的行按顺序入 zh 候选（中文客户端卡面
    # 武器名必含中文），首个 ≥2 字母行入 ASCII 回退候选。图标噪声可能读成
    # ≥2 中文（如「锁定」）或 2 个字母（如「wP」）排在真名前面，所以最后按
    # 「词库能翻成英文的中文候选 > 首个中文候选 > ASCII 回退」择优，噪声词
    # （锁定/多重等图标词）不是武器名、词库翻不出，会被自动跳过。
    # 「段位」行（带或不带数字）不算武器名，显式排除。词条行（结构匹配）不占候选位。
    weapon_zh_candidates = []
    weapon_ascii_candidate = None
    # 词条按「结构」判定，不依赖词库：符号(+/-/x/×，可省) + 数字 + 分隔符
    # (% / 单位 m·米·秒 / OCR 噪声 √· / 空白 / 1~2 位 OCR 杂数字) + 中文词条名。
    # 只要结构对就算一条，词条名认不认得出（slug 是否为 None）都不影响——新词条
    # 会越来越多，不能靠词库决定一条词条是否存在。分隔符用贪婪匹配，把「米/秒」
    # 这类中文单位也吞掉；末段 1~2 位数字专门容忍截图 OCR 把「+82.1%4电击伤害」
    # 读多一位，否则整条被丢弃、外部评级接口只收到 2 条词条会拒评。@ 是卡面图标
    # 的常见误读（如「+102.4%@毒素伤害」），不收进分隔符整条会无声消失。
    stat_re = re.compile(
        r"^([+\-x×]?\s*[\d.]+)\s*(?:%|m|M|米|秒|√|·|×|x|@|[.\s]|\d{1,2})*([\u4e00-\u9fff][^\n]*)$")
    stats = []
    for ln in lines:
        # 图标 OCR 噪声可能在行首、符号后、百分号后或词条名中间，先按结构规整，
        # 否则对应词条整行不匹配正则、无声消失；武器名判定仍用原始行。
        stat_line = riven_actions_clean_ocr_stat_line(ln)
        m = stat_re.match(stat_line)
        if m:
            pass
        elif re.match(r"^段位", ln):
            # 段位行（如「段位8」「段位十一」）不是武器名，跳过不占候选位。
            continue
        elif re.search(r"[\u4e00-\u9fff]{2,}", ln):
            weapon_zh_candidates.append(ln)
            continue
        elif (riven_actions_looks_like_weapon_name(ln)
              and weapon_ascii_candidate is None):
            weapon_ascii_candidate = ln
            continue
        else:
            continue
        value_text, attr_text = m.group(1).strip(), m.group(2).strip()
        try:
            value = float(value_text.replace("+", "").replace("×", "")
                          .replace("x", "").replace("X", ""))
        except ValueError:
            continue
        is_multiplier = value_text.lstrip().startswith(("x", "×", "X"))
        slug = riven_common.riven_common_normalize_attr(attr_text)
        # 倍率写法 x<1 是减益（如伤害×0.59），x>1 是增益；普通 +- 写法按符号判。
        positive = (value >= 1.0) if is_multiplier else (value >= 0)
        # 记录原行是否有明确正负号：OCR 常把负号读丢（如「-79.8%」读成
        # 「79.8%」），无符号时上面按 value>=0 判正，下游需据此推断修复。
        sign_explicit = bool(re.match(r"^[+\-]", value_text))
        stats.append({
            "name": attr_text, "slug": slug, "value": value,
            "positive": positive, "sign_explicit": sign_explicit,
        })
    # 多候选择优：词库能翻成英文的中文候选优先（真武器名），其次首个中文候选
    # （新武器未收录词库也不能丢），最后 ASCII 回退候选（纯噪声形态）。
    weapon = None
    for cand in weapon_zh_candidates:
        mzh = re.search(r"[\u4e00-\u9fff]{2,}", cand)
        if mzh and riven_actions_weapon_zh_known(mzh.group(0)):
            weapon = cand
            break
    if weapon is None and weapon_zh_candidates:
        weapon = weapon_zh_candidates[0]
    if weapon is None:
        weapon = weapon_ascii_candidate
    # 卡面首行常是「中文名 + 英文前后缀」（如「斯特朗 Crita-hexacan」），
    # 取纯中文段给下游做中英武器名映射（wfm 拍卖用英文 slug）。
    weapon_zh = None
    if weapon:
        mzh = re.search(r"[\u4e00-\u9fff]{2,}", weapon)
        if mzh:
            weapon_zh = mzh.group(0)
    return {"weapon": weapon, "weapon_zh": weapon_zh,
            "weapon_candidates": weapon_zh_candidates + ([weapon_ascii_candidate]
                                                         if weapon_ascii_candidate else []),
            "stats": stats, "raw": raw_text}


def riven_actions_repair_lost_minus(parsed):
    """作用：修复 OCR 把负面词条负号读丢导致的「全正」误判。

    参数：parsed = riven_actions_parse_text 的结果（会被原地修改 stats 的 value /
          positive / sign_explicit）。
    返回：bool，True 表示确实翻负了一条（调用方据此重算评分/请求）。
    副作用：原地修改传入 dict 的 stats。
    说明：紫卡必有至少一条负面词条；OCR 常把「-79.8%弹药最大值」读成「79.8%」，
          解析层按 value>=0 判正，导致 4 条全正 —— luper 规则是「2~3 正、最多 1 负」，
          全正会被拒评且连 range 都不给，品质/区间全丢。判据保守：仅当没有任何明确
          负号、且恰好一条词条符号丢失（sign_explicit=False）时，才把那一条翻负；
          多条丢失或本就有明确负号都不动，避免误伤手打文本 / 读错的正常词条。
    """
    stats = parsed.get("stats") or []
    if any(not st.get("positive", True) for st in stats):
        return False
    missing = [st for st in stats if not st.get("sign_explicit", True)]
    if len(missing) != 1:
        return False
    st = missing[0]
    st["value"] = -abs(st.get("value", 0))
    st["positive"] = False
    st["sign_explicit"] = True
    return True


def riven_actions_build_encoding(parsed, weapon_slug):
    """作用：按 RMEncoding2.0 把解析结果编码成极镜深链（备用展示用）。

    参数：parsed = riven_actions_parse_text 的结果；weapon_slug = 武器英文 slug。
    返回：极镜 URL 字符串；缺武器/词条时返回 None。
    """
    if not weapon_slug or not parsed.get("stats"):
        return None
    # 属性缩写表（RMEncoding2.0 官方表）中 slug → 单字符缩写
    code_map = {
        "critical_chance": "0", "critical_damage": "1", "status_chance": "2",
        "status_duration": "3", "heat_damage": "4", "cold_damage": "5",
        "toxin_damage": "6", "electric_damage": "7", "impact_damage": "8",
        "puncture_damage": "9", "slash_damage": "A", "damage_vs_corpus": "C",
        "damage_vs_infested": "I", "damage_vs_grineer": "G", "base_damage": "D",
        "multishot": "S", "fire_rate": "R", "magazine_capacity": "L",
        "reload_speed": "F", "punch_through": "P", "zoom": "H",
    }
    props = []
    for st in parsed["stats"]:
        code = code_map.get(st.get("slug"))
        if not code:
            continue
        val = int(round(abs(st["value"]) * 10))
        sign = "-" if st["value"] < 0 else ""
        # base62 简易编码（值通常 < 62*62，够用）
        digits = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
        s = ""
        while val:
            s = digits[val % 62] + s
            val //= 62
        props.append(code + sign + (s or "0"))
    if not props:
        return None
    body = f"{weapon_slug}|||{'.'.join(props)}"   # 无后缀/段位/重洗信息，留空占位
    import base64
    token = base64.b64encode(body.encode()).decode()
    return f"https://riven.im/riven/{token}"


def riven_actions_score(parsed, weapon_category=None):
    """作用：给整张紫卡按词条组合评分（0~100）与评级（S/A/B/C/D）。

    参数：parsed = riven_actions_parse_text 的结果；
          weapon_category = 武器类型，近战把 fire_rate 显示成「攻击速度」，枪械显示成「射速」。
    返回：dict，含 score(int)、rank(str)、lines(list[str]) 逐条评级说明。
    """
    lines = []
    score = 0.0
    for st in parsed.get("stats", []):
        slug, value = st.get("slug"), st.get("value", 0)
        positive = st.get("positive", True)
        grade = riven_common.riven_common_attr_grade(slug, positive)
        # 展示用标准中文名（反查词库），替掉 OCR 错字；反查不到沿用原文。
        shown = riven_common.riven_common_slug_to_zh(slug, st["name"])
        if weapon_category is not None and slug == "fire_rate":
            shown = "攻击速度" if weapon_category == "melee" else "射速"
        # 单位按词条走：攻击范围 / 穿透是米、连击持续时间是秒、倍率类按 x 写法，其余按百分比。
        unit = riven_common.riven_common_attr_unit(slug)
        value_text = (f"x{value:.2f}" if unit == "x" else f"{value:+.1f}{unit}")
        lines.append(f"{shown} {value_text} → {grade}")
        if positive:
            # 正面：评级基础分 × 数值幅度系数（roll 越接近满值分越高，封顶 1.2 倍）。
            base = {"T1": 22, "T2": 15, "一般": 8, "未知": 5}.get(grade, 5)
            ref = riven_common.riven_common_attr_ref_value(slug)
            ratio = min(abs(value) / ref, 1.2) if ref else 1.0
            score += base * ratio
        else:
            # 负面：好负幅度越大越好（接近满值加分），致命负幅度越大扣越多。
            base = {"好负": 12, "一般负": 3, "致命负": -12}.get(grade, 0)
            if base > 0:
                ref = riven_common.riven_common_attr_ref_value(slug)
                score += base * min(abs(value) / ref, 1.2) if ref else base
            else:
                score += base
    score = max(0, min(100, int(round(score))))
    rank = "S" if score >= 80 else "A" if score >= 60 else "B" if score >= 40 else "C" if score >= 20 else "D"
    return {"score": score, "rank": rank, "lines": lines}


def riven_actions_match_price(parsed, auctions, weapon_slug=None):
    """作用：从累积拍卖池里过滤同武器挂单，按命中词条数分级给价格参考。

    参数：parsed = 解析结果；auctions = wfm 累积拍卖池；
          weapon_slug = 武器英文 slug（由组合层用中英词库解析得到，优先用它匹配）。
    返回：dict — matched/prices/weapon_count（兼容旧字段），另含 full(全词条命中)、
          partial(部分命中) 两级各自的 count/median/low/high；无命中 matched=0。
    """
    import statistics

    weapon = (parsed.get("weapon") or "").lower()
    wanted_slugs = {s["slug"] for s in parsed.get("stats", []) if s.get("slug")}
    full_prices, partial_prices = [], []
    weapon_count = 0
    for a in auctions or []:
        item = a.get("item") or {}
        wname = str(item.get("weapon_url_name", "")).lower()
        if weapon_slug:
            if wname != weapon_slug.lower():
                continue
        elif weapon and weapon not in wname and wname not in weapon:
            continue
        weapon_count += 1
        attrs = {str(x.get("url_name", "")).lower() for x in item.get("attributes", [])}
        hit = len(wanted_slugs & attrs) if wanted_slugs else 0
        # 无目标词条时无法分级，不纳入价格参考。
        if not wanted_slugs or hit == 0:
            continue
        price = a.get("buyout_price")
        if price is None:
            price = a.get("starting_price")
        if isinstance(price, (int, float)):
            target = full_prices if hit == len(wanted_slugs) else partial_prices
            target.append(int(price))

    def _level(prices):
        if not prices:
            return {"count": 0, "median": None, "low": None, "high": None}
        prices = sorted(prices)
        return {"count": len(prices), "median": int(statistics.median(prices)),
                "low": prices[0], "high": prices[-1]}

    full, partial = _level(full_prices), _level(partial_prices)
    # 兼容字段：优先给全命中价，没有再退部分命中。
    compat = full_prices or partial_prices
    return {
        "matched": len(compat), "prices": compat[:10], "weapon_count": weapon_count,
        "full": full, "partial": partial,
    }


# 明确指令词：裸发时只认这些开头，防止别人发图带「紫卡」字样误触分析。
RIVEN_EXPLICIT_WORDS = ("紫卡分析", "紫卡识别", "riven分析", "分析紫卡", "riven analysis")


def riven_actions_is_explicit_command(text):
    """作用：判定文本是否以明确的紫卡分析指令词开头（不做模糊匹配）。

    参数：text = 用户消息正文（@ 标记与 dxx 前缀已剥掉）。
    返回：True/False；大小写不敏感，只认 RIVEN_EXPLICIT_WORDS 里的开头。
    副作用：无；不读配置、不写文件、不发网络请求。
    """
    return (text or "").strip().lower().startswith(RIVEN_EXPLICIT_WORDS)


def riven_actions_trigger_source(body, has_prefix, ctx, has_image, flags):
    """作用：按统一回复模式开关判定一条消息能否触发紫卡分析，并给出触发来源。

    参数：
      body = 消息正文（@ 标记与 dxx 前缀已剥掉）；
      has_prefix = 原消息是否带 dxx 前缀（bool，由调用方剥前缀时给出）；
      ctx = 事件上下文字典，读 channel（group / private / c2c）与 at_me；
      has_image = 本条消息是否带图片（bool）；
      flags = config.reply_mode_flags() 的返回值（键 direct / at / prefix）。
    返回：触发来源字符串（private / prefix / at / direct）；不触发返回空串。
    副作用：读传入的字典，不读配置、不写文件、不发网络请求。

    判定顺序：私聊 → dxx 前缀 → @机器人 → 裸指令。裸发只认明确指令词；
    @机器人 与私聊沿用「明确指令词 或 带图且含紫卡/分析/riven」的宽容规则。
    prefix 关闭时带 dxx 前缀的消息与其它指令一致直接静默。
    """
    text = (body or "").strip()
    if not text:
        return ""
    if has_prefix and not flags.get("prefix"):
        return ""
    if has_prefix and flags.get("prefix"):
        return "prefix" if _riven_intent(text, has_image) else ""
    if str((ctx or {}).get("channel") or "") != "group":
        return "private" if _riven_intent(text, has_image) else ""
    if (ctx or {}).get("at_me") and flags.get("at"):
        return "at" if _riven_intent(text, has_image) else ""
    if flags.get("direct") and riven_actions_is_explicit_command(text):
        return "direct"
    return ""


def _riven_intent(text, has_image):
    """作用：判定宽容模式的紫卡分析意图（明确指令词，或带图且含分析字样）。

    参数：text = 已剥 @ 与前缀的消息正文；has_image = 本条消息是否带图片。
    返回：True/False。
    副作用：无。
    """
    body = (text or "").strip().lower()
    if riven_actions_is_explicit_command(body):
        return True
    return bool(has_image and ("紫卡" in body or "分析" in body or "riven" in body))
