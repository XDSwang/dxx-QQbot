"""纯 onnxruntime OCR 命令行入口（运行入口）。

用法：
    python ocr_cli.py <图片路径> [--nnapi]
只做装配：加载图片 → 调 onnx_ocr_flow 识别 → 打印结果，不含业务细节。
首次运行会自动下载模型（约 16MB）到 qbot/../models/ 目录。
"""

import argparse
import sys
import time
from pathlib import Path

from PIL import Image

from qbot.flows import onnx_ocr_flow


def _progress(message):
    """作用：把下载进度打到标准输出。参数：message —— 进度文本。返回：None。"""
    print("[OCR]", message, flush=True)


def main():
    """作用：命令行入口，解析参数、读图、跑 OCR、打印结果。参数：无（从 sys.argv）。返回：退出码 int。"""
    parser = argparse.ArgumentParser(description="纯 onnxruntime OCR（Termux 可用，无 opencv/torch）")
    parser.add_argument("image", help="待识别图片路径")
    parser.add_argument("--nnapi", action="store_true", help="手机端用 NNAPI 硬件加速（PC 端不用）")
    args = parser.parse_args()

    image_path = Path(args.image)
    if not image_path.exists():
        print("图片不存在：%s" % image_path, file=sys.stderr)
        return 2

    started = time.perf_counter()
    try:
        onnx_ocr_flow.onnx_ocr_flow_load(use_nnapi=args.nnapi, progress=_progress)
        print("[OCR] 模型就绪，耗时 %.2fs" % (time.perf_counter() - started), flush=True)
        image = Image.open(image_path)
        lines = onnx_ocr_flow.onnx_ocr_flow_run(image, use_nnapi=args.nnapi)
    except Exception as exc:
        print("OCR 失败：%s: %s" % (type(exc).__name__, exc), file=sys.stderr)
        return 1

    print("识别到 %d 行，总耗时 %.2fs" % (len(lines), time.perf_counter() - started))
    for index, line in enumerate(lines):
        print(
            "%2d. %-40s conf=%.3f det=%.3f"
            % (index + 1, line["text"], line["confidence"], line["det_score"])
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
