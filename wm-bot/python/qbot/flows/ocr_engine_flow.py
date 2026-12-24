"""OCR 引擎组合层：机器人紫卡识别固定用 ocr-pkg 包（onnx-ocr-lite）。

默认 V6（v6-tiny，快），V4 由外部显式传 model="v4-mobile" 选。
顶层不导入重依赖，调用时才导入 run_ocr；包加载 / 推理失败时异常直接上抛，
由上层 riven_flow_analyze 兜底成提示串；不回退旧的内嵌 OCR。
本层只做薄封装（选默认模型 + 调包），不重新实现算法。
"""

# 内置模型名：默认 V6（快），V4 由外部显式传 model="v4-mobile" 选。
_DEFAULT_MODEL = "v6-tiny"


def ocr_engine_flow_run(img, model=None, use_nnapi=False):
    """作用：用 ocr-pkg 包跑 OCR，返回按阅读顺序的文字行；失败异常上抛，不回退内嵌 OCR。
    参数：img —— PIL.Image 或 uint8 (H,W,3) 数组；model —— 内置模型名（None 用默认 v6-tiny，
          "v4-mobile" 选 V4）；use_nnapi —— 传给包侧 run_ocr 的 NNAPI 开关。
    返回：List[dict]，每项含 text/confidence/det_score/box。
    调度：调用时导入 onnx_ocr_lite.run_ocr → run_ocr(img, model=模型, use_nnapi=开关)
          → 结果原样返回；缺包或包异常不吞、直接抛出由上层兜底。
    前置条件：img 须为 PIL.Image 或 uint8 (H,W,3) 数组；真正执行 OCR 的环境须已安装
          onnx_ocr_lite，仅导入本模块不需要该依赖。
    副作用：首次调用会加载 det/rec 模型到内存（包内会话缓存复用）。
    """
    if not (hasattr(img, "convert") or (hasattr(img, "shape") and hasattr(img, "dtype"))):
        raise ValueError("img 须为 PIL.Image 或 uint8 (H,W,3) 数组")
    from onnx_ocr_lite import run_ocr

    return run_ocr(img, model=model or _DEFAULT_MODEL, use_nnapi=use_nnapi)
