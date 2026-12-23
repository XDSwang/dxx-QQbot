"""沉沦之地当周奖励动作层：解析 wiki 表格、校验内容、原子落盘（每个函数只做一件事）。"""
import html as html_mod
import json
import re
import time
from pathlib import Path

# 【设计依据，改前必读】沉沦塔当周表实测有 10 个奖励层（[2,4,6,9,11,13,16,18,20,21]），
# 少于此数说明页面只渲染了一部分或抓到空表，不能算抓到当周数据。
MIN_REWARD_ROWS = 10


def cell_text(td):
    """把一个表格单元格 HTML 转成纯文本（去标签、去实体、压缩空白）。

    参数 td: <td>/<th> 的 HTML 片段。
    返回: 去标签、去实体、压缩空白后的文本。
    副作用: 无。
    """
    text = re.sub(r"<[^>]+>", " ", td)
    text = html_mod.unescape(text).replace("\xa0", " ")
    return re.sub(r"\s+", " ", text).strip()


def parse_rewards(page_html):
    """从 wiki 页面解析当周奖励表，返回 {week_of, fetched_at, rewards}。

    参数 page_html: wiki 页面 HTML（由 browser_session.fetch_html 抓回）。
    返回: dict，week_of 为日期串，rewards 为 {层号: {normal, steel}}。
    副作用: 无。
    前置条件: page_html 必须已过 Turnstile 且表格渲染完整，否则会抛 RuntimeError。
    """
    i = page_html.find("Week Of")
    if i < 0:
        raise RuntimeError("页面无 Week Of 表格（可能未过验证或改版）")
    ts = page_html.rfind("<table", 0, i)
    te = page_html.find("</table>", i)
    if ts < 0 or te < 0:
        raise RuntimeError("Week Of 表格结构异常")
    tbl = page_html[ts:te + 8]
    m = re.search(r"Week Of:\s*([\d/]+)", cell_text(tbl))
    week_of = m.group(1) if m else ""
    rewards = {}
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", tbl, re.S):
        tds = re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.S)
        if len(tds) < 6:
            continue
        idx = cell_text(tds[0])
        if not idx.isdigit():
            continue
        normal = cell_text(tds[4])
        steel = cell_text(tds[5])
        if normal or steel:
            rewards[int(idx)] = {"normal": normal, "steel": steel}
    if not rewards:
        raise RuntimeError("表格里没解析到奖励")
    return {"week_of": week_of, "fetched_at": int(time.time()),
            "rewards": rewards}


def read_rewards(out):
    """读已落盘奖励 JSON 里的 rewards 字典，作为「上周基线」做内容对比。

    参数 out: 奖励 JSON 路径（str 或 Path）。
    返回: dict（{层号: {normal, steel}}）；文件缺失/损坏/无 rewards 返回 None。
    副作用: 无（只读）。
    """
    try:
        d = json.loads(Path(out).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    r = d.get("rewards") if isinstance(d, dict) else None
    return r if isinstance(r, dict) and r else None


def is_valid_rewards(data):
    """判断抓到的奖励数据是否非空且完整（空的 / 半截的不算成功）。

    参数 data: parse_rewards 返回的 dict。
    返回: True 表示奖励层齐全且每层有实际内容；False 表示空或不完整。
    副作用: 无（纯判断）。
    """
    if not isinstance(data, dict):
        return False
    rewards = data.get("rewards")
    if not isinstance(rewards, dict) or len(rewards) < MIN_REWARD_ROWS:
        return False
    return all(isinstance(v, dict) and (v.get("normal") or v.get("steel"))
               for v in rewards.values())


def rewards_equal(a, b):
    """比较两个奖励表内容是否完全相同（忽略 fetched_at / week_of 等元信息）。

    参数 a: 本次抓到的 rewards 字典或完整 data；b: 上周基线的 rewards 字典或完整 data。
    返回: True 表示奖励内容逐层逐项完全相同（判定为上周旧表）；False 表示不同。
         任一侧为空返回 False（无基线可对比时不拦）。
    副作用: 无（纯比较）。
    """
    ra = a.get("rewards") if isinstance(a, dict) and "rewards" in a else a
    rb = b.get("rewards") if isinstance(b, dict) and "rewards" in b else b
    if not isinstance(ra, dict) or not isinstance(rb, dict) or not ra or not rb:
        return False
    # parse_rewards 的层号键是 int，JSON 落盘后是 str，统一成 str 再比，否则永远判不同。
    return {str(k): v for k, v in ra.items()} == {str(k): v for k, v in rb.items()}


def write_json(data, out):
    """把奖励数据原子写入 JSON 文件（先写 .tmp 再 replace，避免半截文件）。

    参数 data: 待写 dict；out: 目标路径（str 或 Path）。
    返回: 无。
    副作用: 创建/覆盖目标文件及其父目录。
    """
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")),
                   encoding="utf-8")
    tmp.replace(out)
