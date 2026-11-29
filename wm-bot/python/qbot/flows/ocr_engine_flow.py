"""OCR 引擎组合层：优先用 ocr-pkg 包（最新优化），失败自动回退到内嵌 OCR（旧 V6）。

只在紫卡识别这一条链路做双引擎适配；包不存在 / 加载失败 / 推理异常都回退，
保证机器人不因新包不可用而掉 OCR 能力。本层只调度与判断，不重新实现任一引擎的算法。
"""

from . import onnx_ocr_flow

# 内置模型名：默认 V6（快），V4 由外部显式传 model="v4-mobile" 选。
_DEFAULT_MODEL = "v6-tiny"


def ocr_engine_flow_run(img, model=None, use_nnapi=False):
    """作用：优先用 ocr-pkg 包跑 OCR，任何失败自动回退到内嵌 onnx_ocr_flow。
    参数：img —— PIL.Image 或 uint8 (H,W,3) 数组；model —— 内置模型名（None 用默认 v6-tiny，
          "v4-mobile" 可选 V4）；use_nnapi —— 传给内嵌回退链的 NNAPI 开关（包侧不用）。
    返回：List[dict]，每项含 text/confidence/det_score/box（两条链路结构一致）；两边都失败才抛异常。
    调度：try 导入 ocr-pkg → run_ocr(img, model=模型) → 成功即返回 → 任意异常回退 onnx_ocr_flow_run(img)。
    副作用：首次调用会加载模型到内存（两条链路各有自己的会话缓存）。
    """
    try:
        from onnx_ocr_lite import run_ocr

        name = model or _DEFAULT_MODEL
        lines = run_ocr(img, model=name)
        if lines is not None:
            return lines
        raise RuntimeError("ocr-pkg 返回空结果（None）")
    except Exception:
        return onnx_ocr_flow.onnx_ocr_flow_run(img, use_nnapi=use_nnapi)
