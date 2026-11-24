"""纯 onnxruntime OCR 的组合层（组合层）。

编排顺序：确保模型 → 加载 det/rec 会话（缓存复用）→ 检测文本框 → 按框切图 →
批量识别 → 按阅读顺序排序 → 返回。会话缓存只在本模块内，不污染公共层。
"""

from ..actions import onnx_ocr_actions as ocr_actions
from ..common import onnx_ocr_common as ocr_common

# 会话缓存：模型加载一次约数百毫秒，常驻进程里复用。key 为是否用 NNAPI。
_session_cache = {}
# 文本框数量上限：整屏聊天截图会检出海量文字框，rec 逐个跑会拖垮进程（实测跑飞）。
_MAX_TEXT_BOXES = 60


def onnx_ocr_flow_load(use_nnapi=False, progress=None):
    """作用：准备 OCR 所需的全部资源（下载模型 + 加载会话），可提前调用预热。
    参数：use_nnapi —— 是否用 NNAPI 硬件加速；progress —— 可选下载进度回调 fn(message)。
    返回：None。副作用：可能下载模型文件、加载模型到内存。
    """
    ocr_common.onnx_ocr_common_ensure_models(progress=progress)
    if use_nnapi in _session_cache:
        return
    det_path, rec_path, _keys_path = ocr_common.onnx_ocr_common_model_paths()
    det_session = ocr_actions.onnx_ocr_actions_load_session(det_path, use_nnapi=use_nnapi)
    rec_session = ocr_actions.onnx_ocr_actions_load_session(rec_path, use_nnapi=use_nnapi)
    _session_cache[use_nnapi] = (det_session, rec_session)


def onnx_ocr_flow_run(img, use_nnapi=False):
    """作用：对一张图跑完整 OCR，返回按阅读顺序排列的文字行。
    参数：img —— PIL.Image 或 uint8 (H,W,3) 数组；use_nnapi —— 是否用 NNAPI 加速。
    返回：List[dict]，每项含 text/confidence/box（box 为 (4,2) 坐标），识别失败返回空列表。
    前置：会自行确保模型与会话（首次调用稍慢）。
    """
    if use_nnapi not in _session_cache:
        onnx_ocr_flow_load(use_nnapi=use_nnapi)
    det_session, rec_session = _session_cache[use_nnapi]
    image_array = ocr_common.onnx_ocr_common_pil_to_array(img) if hasattr(img, "convert") else img
    boxes, scores = ocr_actions.onnx_ocr_actions_detect(det_session, image_array)
    if not boxes:
        return []
    # 框数上限：按检测得分降序保留前 N 个，避免复杂整图把 rec 拖垮。
    if len(boxes) > _MAX_TEXT_BOXES:
        ranked = sorted(range(len(boxes)), key=lambda i: scores[i], reverse=True)
        keep = sorted(ranked[:_MAX_TEXT_BOXES])
        boxes = [boxes[i] for i in keep]
        scores = [scores[i] for i in keep]
    crops = [ocr_common.onnx_ocr_common_crop_box(image_array, box) for box in boxes]
    keys = ocr_common.onnx_ocr_common_load_keys()
    texts = ocr_actions.onnx_ocr_actions_recognize(rec_session, crops, keys)
    # 把 (text, confidence) 作为附加数据交给排序函数，框与识别结果同步重排。
    ordered_boxes, ordered_scores, ordered_texts = ocr_common.onnx_ocr_common_sort_boxes(
        boxes, scores, attachments=texts
    )
    lines = []
    for box, score, (text, confidence) in zip(ordered_boxes, ordered_scores, ordered_texts):
        if not text:
            continue
        lines.append(
            {
                "text": text,
                "confidence": confidence,
                "det_score": round(float(score), 5),
                "box": box.tolist(),
            }
        )
    return lines
