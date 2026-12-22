"""沉沦之地当周奖励动作层：解析 wiki 表格、原子落盘（每个函数只做一件事）。"""
import html as html_mod
import json
import re
import time
from pathlib import Path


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
