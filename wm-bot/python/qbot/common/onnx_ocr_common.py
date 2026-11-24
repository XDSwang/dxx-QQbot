"""纯 onnxruntime OCR 的公共算法层（公共层）。

只依赖 numpy 与 Pillow，不碰 opencv/shapely/pyclipper——Termux(Android/bionic) 装不上
那三个 C++ 扩展（manylinux wheel 的 glibc 符号不兼容），故把 DBNet 后处理里用到的
findContours / minAreaRect / unclip / fillPoly 全部用 numpy 重写。
本模块函数参数进返回值出，不引用上一层任何模块。
"""

import hashlib
import math
import urllib.request
from pathlib import Path

import numpy as np
from PIL import Image

# 模型落盘位置：跟随 wm-bot/python/models/（git 跟踪、push_tree 随代码同步，不进被排除的 data/）。
_MODELS_DIR = Path(__file__).resolve().parents[2] / "models"
_DET_NAME = "ch_PP-OCRv4_det_mobile.onnx"
_REC_NAME = "ch_PP-OCRv4_rec_mobile.onnx"
_KEYS_NAME = "ppocr_keys_v1.txt"
_MODELS_BASE_URL = "https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve"
_MODEL_SHA256 = {
    _DET_NAME: "d2a7720d45a54257208b1e13e36a8479894cb74155a5efe29462512d42f49da9",
    _REC_NAME: "48fc40f24f6d2a207a2b1091d3437eb3cc3eb6b676dc3ef9c37384005483683b",
}
# 下载超时（秒）：单模型约 5~11MB， temperate 网络留足余量。
_MODEL_DOWNLOAD_TIMEOUT = 180

# det 预处理参数（对齐 PaddleOCR PP-OCRv4 配置）。
_DET_LIMIT_SIDE_LEN = 736
_DET_MEAN = np.array([0.5, 0.5, 0.5], dtype=np.float32)
_DET_STD = np.array([0.5, 0.5, 0.5], dtype=np.float32)
# rec 固定输入高 48，字典类别数 6625（ppocr_keys_v1 共 6622 字符 + blank + 保留位）。
_REC_IMG_HEIGHT = 48
_REC_MEAN = 0.5
_REC_STD = 0.5

# DBNet 后处理参数（对齐 rapidocr 默认配置）。
_DB_THRESH = 0.3
_DB_BOX_THRESH = 0.5
_DB_MAX_CANDIDATES = 1000
_DB_UNCLIP_RATIO = 1.6
_DB_MIN_SIZE = 3


def onnx_ocr_common_models_dir():
    """作用：给出模型文件所在目录。参数：无。返回：Path（目录，可能尚不存在）。"""
    return _MODELS_DIR


def onnx_ocr_common_model_paths():
    """作用：给出 det/rec 模型与字典的完整路径。参数：无。返回：(det_path, rec_path, keys_path) 三个 Path。"""
    return _MODELS_DIR / _DET_NAME, _MODELS_DIR / _REC_NAME, _MODELS_DIR / _KEYS_NAME


def onnx_ocr_common_load_keys():
    """作用：读取 CTC 字典并按 PaddleOCR 约定插入特殊符号，返回 token id → 字符表。
    参数：无。返回：List[str]，索引即 CTC token id。
    实现：原版 CTCLabelDecode 在字典开头插 blank(index 0)、末尾插空格，模型输出类别即按此编号；
          直接用文件行当 keys 会让所有 token 错位、识别成乱码。
    前置：onnx_ocr_common_ensure_models() 已调用。
    """
    keys_path = onnx_ocr_common_model_paths()[2]
    with open(keys_path, "r", encoding="utf-8") as handle:
        characters = [line.rstrip("\r\n") for line in handle]
    characters.append(" ")       # 空格放末尾，与 PaddleOCR insert_special_char 一致
    characters.insert(0, "blank")  # blank 必须是 index 0，CTC 解码据此忽略
    return characters


def onnx_ocr_common_ensure_models(progress=None):
    """作用：确保三个模型文件存在且 SHA256 正确，缺失或损坏则从 ModelScope 下载。
    参数：progress —— 可选回调 fn(message)，用于把下载进度报给调用方；None 表示不报。
    返回：None。副作用：可能在网络上下载并写入 models/ 目录（约 16MB）；仅首次或校验失败时发生。
    """
    _MODELS_DIR.mkdir(parents=True, exist_ok=True)
    det_path, rec_path, keys_path = onnx_ocr_common_model_paths()
    targets = (
        (det_path, _DET_NAME, "onnx/PP-OCRv4/det", "v3.10.0"),
        (rec_path, _REC_NAME, "onnx/PP-OCRv4/rec", "v3.10.0"),
        (keys_path, _KEYS_NAME, "paddle/PP-OCRv4/rec/ch_PP-OCRv4_rec_infer", "v2.0.7"),
    )
    for path, name, sub_dir, version in targets:
        if path.exists() and _sha256_ok(path, name):
            continue
        if progress:
            progress("下载 OCR 模型 " + name + " ...")
        url = "%s/%s/%s/%s" % (_MODELS_BASE_URL, version, sub_dir, name)
        tmp_path = path.with_suffix(path.suffix + ".part")
        with urllib.request.urlopen(url, timeout=_MODEL_DOWNLOAD_TIMEOUT) as response:
            with open(tmp_path, "wb") as target:
                while True:
                    chunk = response.read(1 << 20)
                    if not chunk:
                        break
                    target.write(chunk)
        if name in _MODEL_SHA256 and not _sha256_ok(tmp_path, name):
            tmp_path.unlink(missing_ok=True)
            raise RuntimeError("OCR 模型 %s 校验失败（SHA256 不匹配）" % name)
        tmp_path.replace(path)


def _sha256_ok(path, name):
    """作用：校验文件 SHA256（仅对登记过的模型文件，字典无校验则视为通过）。
    参数：path —— 待校验 Path；name —— 文件名。返回：bool。
    """
    expected = _MODEL_SHA256.get(name)
    if expected is None:
        return True
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest() == expected


def onnx_ocr_common_pil_to_array(image):
    """作用：把 Pillow 图像转 RGB numpy 数组（H,W,3）。
    参数：image —— PIL.Image。返回：np.ndarray（uint8）。
    """
    return np.asarray(image.convert("RGB"), dtype=np.uint8)


def onnx_ocr_common_resize_det(img, limit_side_len=_DET_LIMIT_SIDE_LEN):
    """作用：det 输入预处理——按比例缩放使短边达标并取整到 32 的倍数，再归一化转置成 NCHW。
    参数：img —— uint8 (H,W,3)；limit_side_len —— 短边目标长度。
    返回：(nchw, ratio, resized_h, resized_w)；nchw 为 float32 (1,3,H',W')。
    """
    height, width = img.shape[:2]
    ratio = float(limit_side_len) / min(height, width) if min(height, width) < limit_side_len else 1.0
    resize_h = int(round(height * ratio / 32) * 32)
    resize_w = int(round(width * ratio / 32) * 32)
    if resize_h <= 0 or resize_w <= 0:
        return None, ratio, 0, 0
    pil = Image.fromarray(img).resize((resize_w, resize_h), Image.Resampling.BILINEAR)
    resized = np.asarray(pil, dtype=np.float32)
    normalized = (resized / 255.0 - _DET_MEAN) / _DET_STD
    nchw = normalized.transpose((2, 0, 1))[np.newaxis, :].astype(np.float32)
    return nchw, ratio, resize_h, resize_w


def onnx_ocr_common_resize_rec(img, max_wh_ratio):
    """作用：rec 输入预处理——按固定高 48 等比缩放，宽度向 max_wh_ratio 对齐后归一化转置。
    参数：img —— uint8 (H,W,3)；max_wh_ratio —— 本批最大宽高比。
    返回：float32 (3,48,W')。
    """
    target_width = max(1, int(_REC_IMG_HEIGHT * max_wh_ratio))
    height, width = img.shape[:2]
    ratio = width / float(height)
    desired_w = int(math.ceil(_REC_IMG_HEIGHT * ratio))
    resized_w = target_width if desired_w > target_width else desired_w
    resized_w = max(resized_w, 1)
    pil = Image.fromarray(img).resize((resized_w, _REC_IMG_HEIGHT), Image.Resampling.BILINEAR)
    arr = np.asarray(pil, dtype=np.float32).transpose((2, 0, 1)) / 255.0
    arr = (arr - _REC_MEAN) / _REC_STD
    # 右侧补 0 到统一宽度：同批不同宽度的 crop 必须 pad 到同一尺寸才能 concatenate。
    padded = np.zeros((3, _REC_IMG_HEIGHT, target_width), dtype=np.float32)
    padded[:, :, :resized_w] = arr[:, :, :target_width]
    return padded


def onnx_ocr_common_ctc_decode(pred, keys, ignored_tokens=None):
    """作用：CTC 贪心解码——取每步最大概率 token，折叠连续重复、去掉 blank，映射成文字。
    参数：pred —— float32 (T,类别数) 单条识别输出；keys —— 字典列表；
          ignored_tokens —— 需忽略的 token 集合（一般是 blank=0 与保留位）。
    返回：(text, confidence)。
    """
    if ignored_tokens is None:
        ignored_tokens = {0}
    token_indices = np.argmax(pred, axis=1)
    probs = np.max(pred, axis=1)
    selected = []
    selected_probs = []
    prev = None
    for index, token in enumerate(token_indices):
        token = int(token)
        if token in ignored_tokens:
            prev = token
            continue
        if token == prev:  # 折叠连续重复
            continue
        selected.append(token)
        selected_probs.append(float(probs[index]))
        prev = token
    text = "".join(keys[t] for t in selected if 0 <= t < len(keys))
    confidence = float(np.mean(selected_probs)) if selected_probs else 0.0
    return text, round(confidence, 5)


def onnx_ocr_common_connected_components(mask):
    """作用：对二值 mask 做 4 邻域连通域标记，替代 cv2.findContours 的轮廓提取。
    参数：mask —— bool/uint8 (H,W)，True/非零为前景。
    返回：List[np.ndarray]，每个元素是某连通域的 (N,2) 坐标点集 [x,y]。
    """
    foreground = mask.astype(bool)
    height, width = foreground.shape
    visited = np.zeros((height, width), dtype=bool)
    components = []
    # 逐行扫描 + 栈式 flood fill；用 list 当栈避免递归爆栈。
    ys, xs = np.nonzero(foreground)
    for seed_y, seed_x in zip(ys, xs):
        if visited[seed_y, seed_x]:
            continue
        stack = [(int(seed_y), int(seed_x))]
        visited[seed_y, seed_x] = True
        points = []
        while stack:
            cy, cx = stack.pop()
            points.append((cx, cy))
            for ny, nx in ((cy - 1, cx), (cy + 1, cx), (cy, cx - 1), (cy, cx + 1)):
                if 0 <= ny < height and 0 <= nx < width and foreground[ny, nx] and not visited[ny, nx]:
                    visited[ny, nx] = True
                    stack.append((ny, nx))
        if len(points) >= 2:
            components.append(np.asarray(points, dtype=np.float32))
    return components


def onnx_ocr_common_convex_hull(points):
    """作用：Andrew monotone chain 求凸包，替代 cv2.minAreaRect 的输入准备。
    参数：points —— (N,2) 点集。返回：(M,2) 凸包顶点（逆时针，无重复首尾）。
    """
    pts = sorted(set(map(tuple, points)))
    if len(pts) <= 1:
        return np.asarray(pts, dtype=np.float32)

    def cross(origin, a, b):
        return (a[0] - origin[0]) * (b[1] - origin[1]) - (a[1] - origin[1]) * (b[0] - origin[0])

    lower = []
    for point in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], point) <= 0:
            lower.pop()
        lower.append(point)
    upper = []
    for point in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], point) <= 0:
            upper.pop()
        upper.append(point)
    return np.asarray(lower[:-1] + upper[:-1], dtype=np.float32)


def onnx_ocr_common_min_area_rect(points):
    """作用：对点集求最小旋转矩形的四个角点，替代 cv2.minAreaRect + boxPoints。
    参数：points —— (N,2) 点集。返回：box (4,2) float32（顺时针左上起），short_side 短边长。
    实现：先取凸包，再对每条凸包边作为候选方向，投影求最小覆盖矩形面积。
    """
    hull = onnx_ocr_common_convex_hull(points)
    if len(hull) < 3:
        xs, ys = points[:, 0], points[:, 1]
        x0, x1, y0, y1 = xs.min(), xs.max(), ys.min(), ys.max()
        box = np.asarray([[x0, y0], [x1, y0], [x1, y1], [x0, y1]], dtype=np.float32)
        return box, float(min(x1 - x0, y1 - y0))

    best_area = float("inf")
    best_box = None
    edge_count = len(hull)
    for i in range(edge_count):
        p0 = hull[i]
        p1 = hull[(i + 1) % edge_count]
        dx, dy = p1[0] - p0[0], p1[1] - p0[1]
        norm = math.hypot(dx, dy)
        if norm < 1e-6:
            continue
        ux, uy = dx / norm, dy / norm
        vx, vy = -uy, ux
        proj_u = hull[:, 0] * ux + hull[:, 1] * uy
        proj_v = hull[:, 0] * vx + hull[:, 1] * vy
        min_u, max_u = proj_u.min(), proj_u.max()
        min_v, max_v = proj_v.min(), proj_v.max()
        area = (max_u - min_u) * (max_v - min_v)
        if area < best_area:
            best_area = area
            corners = (
                (min_u, min_v), (max_u, min_v), (max_u, max_v), (min_u, max_v)
            )
            best_box = np.asarray(
                [(u * ux + v * vx, u * uy + v * vy) for u, v in corners], dtype=np.float32
            )
    if best_box is None:
        return onnx_ocr_common_min_area_rect_fallback(points)
    # 短边按最优框两条邻边的实际长度算（循环里的 min_u/max_u 是残留值，不能用）。
    dx = best_box[1][0] - best_box[0][0]
    dy = best_box[1][1] - best_box[0][1]
    dx2 = best_box[3][0] - best_box[0][0]
    dy2 = best_box[3][1] - best_box[0][1]
    short_side = float(min(math.hypot(dx, dy), math.hypot(dx2, dy2)))
    return best_box, short_side


def onnx_ocr_common_min_area_rect_fallback(points):
    """作用：min_area_rect 的轴对齐兜底（凸包退化时）。参数：points —— (N,2)。返回：(box, short_side)。"""
    xs, ys = points[:, 0], points[:, 1]
    x0, x1, y0, y1 = xs.min(), xs.max(), ys.min(), ys.max()
    box = np.asarray([[x0, y0], [x1, y0], [x1, y1], [x0, y1]], dtype=np.float32)
    return box, float(min(x1 - x0, y1 - y0))


def onnx_ocr_common_order_clockwise(box):
    """作用：把四点框排成 [左上, 右上, 右下, 左下] 顺时针序。
    参数：box —— (4,2)。返回：(4,2) float32。
    """
    x_sorted = box[np.argsort(box[:, 0])]
    left = x_sorted[:2][np.argsort(x_sorted[:2, 1])]
    right = x_sorted[2:][np.argsort(x_sorted[2:, 1])]
    tl, bl = left[0], left[1]
    tr, br = right[0], right[1]
    return np.asarray([tl, tr, br, bl], dtype=np.float32)


def onnx_ocr_common_unclip(box, ratio=_DB_UNCLIP_RATIO):
    """作用：把文本框按比例向外扩张，替代 shapely.area/length + pyclipper 的 offset。
    参数：box —— (4,2) 顺时针点序；ratio —— 外扩系数。返回：(4,2) float32。
    实现：按面积/周长得外扩距离，再对每个顶点按两条邻边的外法线角平分线（miter）外推。
          不能用「质心→顶点」方向：细长文本框该方向近乎水平，上下边扩不到，会把字裁掉。
    """
    pts = np.asarray(box, dtype=np.float32).reshape(4, 2)
    area = abs(_polygon_area(pts))
    perimeter = float(sum(math.hypot(*(pts[(i + 1) % 4] - pts[i])) for i in range(4)))
    if perimeter < 1e-6:
        return pts
    distance = area * ratio / perimeter
    expanded = np.empty_like(pts)
    for i in range(4):
        prev_edge = pts[i] - pts[(i - 1) % 4]   # 指向当前顶点的入边
        next_edge = pts[(i + 1) % 4] - pts[i]   # 离开当前顶点的出边
        # 顺时针多边形的外法线 = 边向量右转 90°：(dx,dy) -> (dy,-dx)
        normals = []
        for edge in (prev_edge, next_edge):
            norm = math.hypot(edge[0], edge[1])
            if norm < 1e-6:
                normals.append(np.array([0.0, 0.0]))
            else:
                normals.append(np.array([edge[1] / norm, -edge[0] / norm]))
        bisector = normals[0] + normals[1]
        bisector_norm = math.hypot(bisector[0], bisector[1])
        if bisector_norm < 1e-6:
            expanded[i] = pts[i]
            continue
        bisector = bisector / bisector_norm
        # miter 长度补偿：让角平分线方向外推后，到两条边的垂直距离都等于 distance
        cos_half = float(np.dot(bisector, normals[0]))
        miter = min(distance / max(cos_half, 0.1), distance * 4)
        expanded[i] = pts[i] + bisector * miter
    return expanded.astype(np.float32)


def _polygon_area(pts):
    """作用：鞋带公式算多边形有向面积。参数：pts —— (N,2)。返回：float。"""
    x = pts[:, 0]
    y = pts[:, 1]
    return float(np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1))) / 2.0


def onnx_ocr_common_box_score(pred, box):
    """作用：算文本框在概率图里的平均得分，替代 cv2.fillPoly + cv2.mean。
    参数：pred —— float32 (H,W) 单通道概率图；box —— (4,2) 框（原图坐标系，需外部换算到 pred 比例）。
    返回：float 分数。
    """
    height, width = pred.shape[:2]
    xs = np.clip(box[:, 0], 0, width - 1)
    ys = np.clip(box[:, 1], 0, height - 1)
    x0, x1 = int(np.floor(xs.min())), int(np.ceil(xs.max()))
    y0, y1 = int(np.floor(ys.min())), int(np.ceil(ys.max()))
    if x1 <= x0 or y1 <= y0:
        return 0.0
    # 用点在多边形内判断构造 mask（射线法），无需 cv2.fillPoly。
    grid_x, grid_y = np.meshgrid(np.arange(x0, x1 + 1), np.arange(y0, y1 + 1))
    inside = _points_in_polygon(grid_x.ravel(), grid_y.ravel(), xs, ys).reshape(grid_x.shape)
    region = pred[y0:y1 + 1, x0:x1 + 1]
    if inside.sum() == 0:
        return 0.0
    return float((region * inside).sum() / inside.sum())


def _points_in_polygon(px, py, poly_x, poly_y):
    """作用：射线法判断点是否在多边形内。参数：px/py —— 点坐标数组；poly_x/poly_y —— 多边形顶点。
    返回：bool 数组。
    """
    inside = np.zeros(len(px), dtype=bool)
    n = len(poly_x)
    for i in range(n):
        j = (i + 1) % n
        yi, yj = float(poly_y[i]), float(poly_y[j])  # 显式转标量，否则与数组 py 比较会触发 numpy 广播歧义
        if yi == yj:
            continue
        # 只处理跨越当前扫描线 y 的边：先用标量条件筛选出候选点，避免整数组参与分支判断。
        cross_mask = ((py > min(yi, yj)) & (py <= max(yi, yj)))
        if not cross_mask.any():
            continue
        x_cross = (float(poly_x[j]) - float(poly_x[i])) * (py - yi) / (yj - yi) + float(poly_x[i])
        inside ^= (cross_mask & (px < x_cross))
    return inside


def onnx_ocr_common_det_postprocess(pred, ori_shape, thresh=_DB_THRESH, box_thresh=_DB_BOX_THRESH):
    """作用：DBNet 输出概率图 → 文本框列表，纯 numpy 替代 cv2/shapely/pyclipper 版后处理。
    参数：pred —— float32 (1,1,H,W) 模型输出；ori_shape —— (原图H,原图W)；
          thresh —— 二值化阈值；box_thresh —— 框得分阈值。
    返回：(boxes List[(4,2)int32], scores List[float])，坐标在原图尺寸。
    """
    ori_h, ori_w = ori_shape
    probability = pred[0, 0]
    bitmap = probability > thresh
    components = onnx_ocr_common_connected_components(bitmap)
    components = components[:_DB_MAX_CANDIDATES]
    height, width = probability.shape
    boxes, scores = [], []
    for points in components:
        box, short_side = onnx_ocr_common_min_area_rect(points)
        if short_side < _DB_MIN_SIZE:
            continue
        score = onnx_ocr_common_box_score(probability, box)
        if score < box_thresh:
            continue
        expanded = onnx_ocr_common_unclip(box)
        box, short_side = onnx_ocr_common_min_area_rect(expanded)
        if short_side < _DB_MIN_SIZE + 2:
            continue
        box = onnx_ocr_common_order_clockwise(box)
        box[:, 0] = np.clip(np.round(box[:, 0] / width * ori_w), 0, ori_w)
        box[:, 1] = np.clip(np.round(box[:, 1] / height * ori_h), 0, ori_h)
        boxes.append(box.astype(np.int32))
        scores.append(score)
    return boxes, scores


def onnx_ocr_common_crop_box(img, box):
    """作用：按四边形框从原图裁出文本框（轴对齐外接矩形），供 rec 识别。
    参数：img —— uint8 (H,W,3)；box —— (4,2) 框。返回：uint8 裁剪图。
    """
    xs, ys = box[:, 0], box[:, 1]
    x0, x1 = int(max(0, xs.min())), int(min(img.shape[1], xs.max()))
    y0, y1 = int(max(0, ys.min())), int(min(img.shape[0], ys.max()))
    if x1 <= x0 or y1 <= y0:
        return np.zeros((1, 1, 3), dtype=np.uint8)
    return img[y0:y1, x0:x1]


def onnx_ocr_common_sort_boxes(boxes, scores, attachments=None, y_threshold=10):
    """作用：文本框按「先按行（y）从上到下、行内按 x 从左到右」排序，附带数据一起重排。
    参数：boxes —— List[(4,2)]；scores —— List[float]；
          attachments —— 可选，与 boxes 等长的任意列表（如识别结果），会跟着一起排序；
          y_threshold —— 同行的 y 容差（像素）。
    返回：(boxes, scores, attachments) 三者同步排序后；attachments 为 None 时原样返回 None。
    """
    if not boxes:
        return boxes, scores, attachments
    if attachments is None:
        attachments = [None] * len(boxes)
    triples = list(zip(boxes, scores, attachments))
    triples.sort(key=lambda triple: (triple[0][0][1], triple[0][0][0]))
    # 行分组：按 y 聚类后行内按 x 排，避免相邻行 y 接近时上下错乱。
    rows = []
    for box, score, attach in triples:
        y = float(box[0][1])
        placed = False
        for row in rows:
            if abs(row[0] - y) <= y_threshold:
                row[1].append((box, score, attach))
                placed = True
                break
        if not placed:
            rows.append([y, [(box, score, attach)]])
    ordered = []
    for _, row in rows:
        row.sort(key=lambda triple: triple[0][0][0])
        ordered.extend(row)
    return [b for b, _, _ in ordered], [s for _, s, _ in ordered], [a for _, _, a in ordered]
