#!/usr/bin/env bash
#
# export_models.sh -- one-time model preparation for the vision pipeline.
#
# Produces the ONNX files camera_server.py expects:
#     models/yolov8n-256.onnx   (default: 8 fps inference on a Pi 4)
#     models/yolov8n-320.onnx   (4.6 fps, most accurate)
#     models/yolov8n-192.onnx   (12.7 fps, fastest)
#     models/yolov8n-320-ncnn/  (optional NCNN build, for comparison)
#
# PyTorch is only needed here; serving uses onnxruntime alone.
#
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="${PY:-$ROOT/.venv/bin/python}"

if [[ ! -x "$PY" ]]; then
  echo "虚拟环境不存在: $PY" >&2
  exit 1
fi

mkdir -p "$ROOT/models"
"$PY" -m pip install -q 'opencv-python-headless<5' numpy onnxruntime \
  || { echo "运行时依赖安装失败" >&2; exit 1; }

if [[ ! -f "$ROOT/models/yolov8n.pt" ]]; then
  echo "==> 下载 yolov8n.pt (6.3 MB, 来自 ultralytics/assets)"
  curl -L --retry 3 --retry-delay 2 -o "$ROOT/models/yolov8n.pt" \
    https://github.com/ultralytics/assets/releases/download/v8.3.0/yolov8n.pt
fi

for SZ in "${@:-192 256 320}"; do
  for S in $SZ; do
    if [[ -f "$ROOT/models/yolov8n-$S.onnx" ]]; then
      echo "==> 跳过 imgsz=$S （已存在）"
      continue
    fi
    echo "==> 导出 imgsz=$S"
    "$PY" "$ROOT/host/export_yolov8n_onnx.py" --imgsz "$S"
  done
done

echo
echo "==> 完成。可用模型:"
ls -lh "$ROOT"/models/*.onnx
echo
echo "基准测试: $PY $ROOT/host/bench_detector.py --imgsz 256"
