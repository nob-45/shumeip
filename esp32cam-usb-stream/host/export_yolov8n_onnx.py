#!/usr/bin/env python3
"""
export_yolov8n_onnx.py -- one-time YOLOv8n -> ONNX export at a fixed input size.

PyTorch is only needed *here*.  The serving path uses onnxruntime only, which
keeps imports fast and the memory footprint small on a Raspberry Pi 4.

    ./.venv/bin/python host/export_yolov8n_onnx.py               # 320x320
    ./.venv/bin/python host/export_yolov8n_onnx.py --imgsz 640   # 640x640

Output: ``models/yolov8n-<imgsz>.onnx`` plus a printed sanity report
(input/output shapes and a detection run on ``tests/assets/bus.jpg``).
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--weights", default=os.path.join(ROOT, "models", "yolov8n.pt"),
                    help="source .pt checkpoint (downloaded by ultralytics if absent)")
    ap.add_argument("--format", default="onnx", choices=["onnx", "ncnn"],
                    help="onnx (onnxruntime / opencv-dnn) or ncnn (fastest on ARM)")
    ap.add_argument("--imgsz", type=int, default=320, help="square input size")
    ap.add_argument("--opset", type=int, default=12)
    ap.add_argument("--outdir", default=os.path.join(ROOT, "models"))
    ap.add_argument("--no-simplify", action="store_true",
                    help="skip onnxslim graph simplification")
    args = ap.parse_args()

    os.makedirs(args.outdir, exist_ok=True)
    if not os.path.exists(args.weights):
        print(f"[export] {args.weights} not found; ultralytics will try to fetch it")

    from ultralytics import YOLO

    print(f"[export] loading {args.weights}")
    model = YOLO(args.weights)

    if args.format == "ncnn":
        target = os.path.join(args.outdir, f"yolov8n-{args.imgsz}-ncnn")
        t0 = time.time()
        produced = model.export(format="ncnn", imgsz=args.imgsz, half=False)
        if os.path.abspath(produced) != os.path.abspath(target):
            if os.path.isdir(target):
                shutil.rmtree(target)
            shutil.move(produced, target)
        files = sorted(os.listdir(target))
        print(f"[export] wrote {target}/  ({time.time() - t0:.1f}s)  files={files}")
        return 0

    kwargs = dict(format="onnx", imgsz=args.imgsz, opset=args.opset,
                  half=False, dynamic=False, device="cpu")
    t0 = time.time()
    try:
        produced = model.export(simplify=not args.no_simplify, **kwargs)
    except Exception as exc:                            # noqa: BLE001
        print(f"[export] simplify failed ({exc}); retrying without it")
        produced = model.export(simplify=False, **kwargs)

    target = os.path.join(args.outdir, f"yolov8n-{args.imgsz}.onnx")
    if os.path.abspath(produced) != os.path.abspath(target):
        shutil.move(produced, target)
    print(f"[export] wrote {target}  "
          f"({os.path.getsize(target) / 1e6:.2f} MB, {time.time() - t0:.1f}s)")

    # ---------------------------------------------------------------- verify
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from yolo_detector import YoloDetector

    det = YoloDetector(target, input_size=args.imgsz, conf_thres=0.30)
    info = det.describe()
    print(f"[verify] input={info['input_size']} classes={info['num_classes']} "
          f"model_inputs={[i.shape for i in det.session.get_inputs()]} "
          f"model_outputs={[o.shape for o in det.session.get_outputs()]}")

    import cv2
    sample = os.path.join(ROOT, "tests", "assets", "bus.jpg")
    if not os.path.exists(sample):
        sample = "/tmp/dl/bus.jpg"
    if os.path.exists(sample):
        img = cv2.imread(sample)
        dets, ms = det.timed(img)
        print(f"[verify] {os.path.basename(sample)} {img.shape[1]}x{img.shape[0]} "
              f"-> {len(dets)} detections in {ms:.0f} ms")
        for d in dets:
            print(f"         {d.label:<12} {d.score:.2f}  box={d.box}")
        if not dets:
            print("[verify] WARNING: no detections on the sample image")
            return 2
    else:
        print(f"[verify] sample image missing ({sample}); skipping detection run")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
