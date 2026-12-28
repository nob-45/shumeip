#!/usr/bin/env bash
#
# setup_vision.sh -- install the runtime + export dependencies for the
# privacy-heatmap / YOLO detection pipeline.
#
# Runtime (needed to serve the stream):
#     numpy, opencv-python-headless, onnxruntime
# Export only (needed once, to turn yolov8n.pt into a 320x320 ONNX):
#     torch + torchvision  **CPU-only build**  +  ultralytics
#
# The CPU-only torch index is used on purpose: the default PyPI wheel drags in
# ~2 GB of NVIDIA CUDA runtime packages that a Raspberry Pi can never use.
#
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="$ROOT/.venv/bin/pip"

echo "==> 1/3 runtime deps (numpy / opencv-headless 4.x / onnxruntime)"
"$PY" install 'opencv-python-headless<5' numpy onnxruntime

if [[ "${1:-}" == "--runtime-only" ]]; then
  echo "==> done (runtime only)"
  exit 0
fi

echo "==> 2/3 torch CPU-only build"
"$PY" install --index-url https://download.pytorch.org/whl/cpu torch torchvision

echo "==> 3/3 ultralytics (only used to export the model)"
"$PY" install --no-deps ultralytics
"$PY" install matplotlib scipy requests tqdm psutil py-cpuinfo pandas ultralytics-thop

echo
echo "==> 全部完成。下一步："
echo "    ./.venv/bin/python host/export_yolov8n_onnx.py"
