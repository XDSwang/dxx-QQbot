"""纯 onnxruntime OCR 的动作层（动作层）。

每个函数只做一件事：加载模型会话 / 跑一次检测 / 跑一次识别。
依赖公共层 onnx_ocr_common 的算法，不编排流程（流程在 flows 层）。
"""

import numpy as np

from ..common import onnx_ocr_common as ocr_common


def onnx_ocr_actions_load_session(model_path, use_nnapi=False):
    """作用：加载一个 onnx 模型成 InferenceSession。
    参数：model_path —— 模型文件路径（Path/str）；use_nnapi —— 是否优先用 NNAPI 硬件加速（手机端）。
    返回：onnxruntime.InferenceSession。副作用：读模型文件、占用少量内存。
    前置：调用方已确保模型文件存在。
    """
    import onnxruntime as ort  # 延迟导入：没装 onnxruntime 时不影响其它模块 import

    providers = ["CPUExecutionProvider"]
    if use_nnapi:
        providers = ["NnapiExecutionProvider", "CPUExecutionProvider"]
    return ort.InferenceSession(str(model_path), providers=providers)


def onnx_ocr_actions_detect(session, img):
    """作用：跑 det 模型，输出原图上的文本框与得分。
    参数：session —— det 模型 InferenceSession；img —— uint8 (H,W,3) 原图。
    返回：(boxes List[(4,2)int32], scores List[float])；没有检测到文字时返回空列表。
    """
    nchw, _ratio, _resize_h, _resize_w = ocr_common.onnx_ocr_common_resize_det(img)
    if nchw is None:
        return [], []
    input_name = session.get_inputs()[0].name
    pred = session.run(None, {input_name: nchw})[0]
    return ocr_common.onnx_ocr_common_det_postprocess(pred, img.shape[:2])


def onnx_ocr_actions_recognize(session, crops, keys):
    """作用：批量跑 rec 模型，把裁剪文本框识别成文字。
    参数：session —— rec 模型 InferenceSession；crops —— List[uint8 (H,W,3)] 文本框图；
          keys —— CTC 字典列表。
    返回：List[(text, confidence)]，与 crops 一一对应。
    """
    if not crops:
        return []
    # 按宽高比排序可让同批宽度接近，减少 padding、加快推理；识别后按顺序还原。
    width_ratios = [crop.shape[1] / float(crop.shape[0]) for crop in crops]
    order = np.argsort(width_ratios)
    max_ratio = max(width_ratios)
    batch = np.concatenate(
        [
            ocr_common.onnx_ocr_common_resize_rec(crops[index], max_ratio)[np.newaxis, :]
            for index in order
        ]
    ).astype(np.float32)
    input_name = session.get_inputs()[0].name
    preds = session.run(None, {input_name: batch})[0]
    results = [("", 0.0)] * len(crops)
    for batch_index, original_index in enumerate(order):
        results[int(original_index)] = ocr_common.onnx_ocr_common_ctc_decode(preds[batch_index], keys)
    return results
