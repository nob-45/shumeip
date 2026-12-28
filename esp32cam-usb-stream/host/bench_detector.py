#!/usr/bin/env python3
"""
bench_detector.py -- pick the fastest inference backend for this Raspberry Pi.

Compares every available YOLOv8n-320 execution path on the same input and
prints ms/frame plus the effective frame rate.  Run it after exporting the
model to decide which backend ``camera_server.py --backend`` should use.

    ./.venv/bin/python host/bench_detector.py
    ./.venv/bin/python host/bench_detector.py --imgsz 320 --runs 12 --image tests/assets/bus.jpg
"""
from __future__ import annotations

import argparse
import os
import sys
import time

import cv2
import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "host"))


def letterbox(img, size):
    ih, iw = img.shape[:2]
    r = min(size / ih, size / iw)
    nw, nh = max(1, int(round(iw * r))), max(1, int(round(ih * r)))
    out = np.full((size, size, 3), 114, np.uint8)
    top, left = (size - nh) // 2, (size - nw) // 2
    out[top:top + nh, left:left + nw] = cv2.resize(img, (nw, nh))
    return out


def timeit(fn, warmup=2, runs=10):
    for _ in range(warmup):
        fn()
    ts = []
    for _ in range(runs):
        t0 = time.perf_counter()
        fn()
        ts.append(time.perf_counter() - t0)
    return min(ts) * 1000.0, sum(ts) / len(ts) * 1000.0


def bench_onnxruntime(model, square, runs, threads):
    import onnxruntime as ort
    so = ort.SessionOptions()
    so.intra_op_num_threads = threads
    so.inter_op_num_threads = 1
    so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    so.log_severity_level = 3
    sess = ort.InferenceSession(model, sess_options=so,
                                providers=["CPUExecutionProvider"])
    name = sess.get_inputs()[0].name
    x = np.ascontiguousarray(
        square[:, :, ::-1].transpose(2, 0, 1)[None].astype(np.float32) / 255.0)
    best, avg = timeit(lambda: sess.run(None, {name: x}), runs=runs)
    return best, avg, ["CPUExecutionProvider"]


def bench_opencv_dnn(model, square, runs, target=cv2.dnn.DNN_TARGET_CPU):
    net = cv2.dnn.readNetFromONNX(model)
    net.setPreferableBackend(cv2.dnn.DNN_BACKEND_OPENCV)
    net.setPreferableTarget(target)
    try:
        net.enableWinograd(True)
    except Exception:                                    # noqa: BLE001
        pass
    blob = cv2.dnn.blobFromImage(square, 1 / 255.0, (square.shape[0],
                                                     square.shape[1]),
                                 swapRB=True, crop=False)
    net.setInput(blob)
    best, avg = timeit(lambda: net.forward(), runs=runs)
    return best, avg, [f"opencv-dnn/{target}"]


def bench_ncnn(ncnn_dir, square, runs):
    """ncnn via its Python bindings, if the wheel and the export are present."""
    try:
        import ncnn
    except ImportError:
        return None
    param = os.path.join(ncnn_dir, "model.ncnn.param")
    binp = os.path.join(ncnn_dir, "model.ncnn.bin")
    if not (os.path.exists(param) and os.path.exists(binp)):
        return None
    net = ncnn.Net()
    net.opt.num_threads = 4
    net.opt.use_vulkan_compute = False
    if net.load_param(param) != 0 or net.load_model(binp) != 0:
        return None
    mat_in = ncnn.Mat.from_pixels(square, ncnn.Mat.PixelType.PIXEL_BGR2RGB,
                                  square.shape[1], square.shape[0])
    mat_in.substract_mean_normalize([], [1 / 255.0] * 3)

    def run():
        ex = net.create_extractor()
        ex.input("in0", mat_in)
        ex.extract("out0")

    best, avg = timeit(run, runs=runs)
    return best, avg, ["ncnn"]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--model", default=None,
                    help="default: models/yolov8n-<imgsz>.onnx")
    ap.add_argument("--image", default=os.path.join(ROOT, "tests", "assets", "bus.jpg"))
    ap.add_argument("--imgsz", type=int, default=320)
    ap.add_argument("--runs", type=int, default=10)
    ap.add_argument("--threads", type=int, default=4)
    args = ap.parse_args()
    if args.model is None:
        args.model = os.path.join(ROOT, "models", f"yolov8n-{args.imgsz}.onnx")

    if not os.path.exists(args.model):
        print(f"model not found: {args.model}\n"
              f"run: host/export_yolov8n_onnx.py --imgsz {args.imgsz}")
        return 1
    img = cv2.imread(args.image)
    if img is None:
        print(f"image not found: {args.image}")
        return 1
    square = letterbox(img, args.imgsz)
    print(f"model   : {args.model} ({os.path.getsize(args.model)/1e6:.2f} MB)")
    print(f"image   : {args.image} {img.shape[1]}x{img.shape[0]} "
          f"-> letterboxed {args.imgsz}x{args.imgsz}")
    print(f"runs    : {args.runs}\n")
    print(f"{'backend':<28} {'best ms':>9} {'avg ms':>9} {'fps(best)':>10}")

    results = []
    for threads in sorted({args.threads, max(1, args.threads // 2)}):
        best, avg, prov = bench_onnxruntime(args.model, square, args.runs, threads)
        name = f"onnxruntime x{threads}thr"
        results.append((name, best, avg, prov))
        print(f"{name:<28} {best:9.1f} {avg:9.1f} {1000.0/best:10.2f}")

    best, avg, prov = bench_opencv_dnn(args.model, square, args.runs)
    results.append(("opencv-dnn/CPU", best, avg, prov))
    print(f"{'opencv-dnn/CPU':<28} {best:9.1f} {avg:9.1f} {1000.0/best:10.2f}")

    ncnn_res = bench_ncnn(os.path.join(ROOT, "models",
                                       f"yolov8n-{args.imgsz}-ncnn"),
                          square, args.runs)
    if ncnn_res:
        best, avg, prov = ncnn_res
        results.append(("ncnn", best, avg, prov))
        print(f"{'ncnn':<28} {best:9.1f} {avg:9.1f} {1000.0/best:10.2f}")
    else:
        print(f"{'ncnn':<28} {'not installed (pip install --no-deps ncnn)':>28}")

    if results:
        name, best, _, _ = min(results, key=lambda r: r[1])
        print(f"\nfastest: {name}  {best:.1f} ms  ({1000.0/best:.2f} fps)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
