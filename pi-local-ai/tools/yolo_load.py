#!/usr/bin/env python3
"""受控 YOLO 负载发生器：复现视觉推理和语音/LLM 抢 CPU 的场景。

它直接复用 ``esp32cam-usb-stream`` 的 ``YoloDetector``（跟 smart-home 的
``Esp32CameraSource`` 是同一份推理代码、同一个 onnx 模型），按固定频率对一张
静帧反复推理，因此 CPU 占用可以调：

    # 用 esp32cam 的 venv（唯一装有 cv2 + onnxruntime 的解释器）
    /home/pi/.cline/data/workspaces/chat/esp32cam-usb-stream/.venv/bin/python \
        tools/yolo_load.py --hz 2 --imgsz 256 --seconds 30

默认参数就是 ``smart-home`` 的线上配置：256×256、2 Hz、2 线程、nice 10
（``camera.py`` 里 detect_interval=0.5s、num_threads 默认 2）。``--hz 0``
表示“能跑多快跑多快”，用来测最坏情况。

启动后在 stdout 打一行 ``READY ...``，方便上层脚本同步。
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

DEFAULT_PROJECT = Path(
    "/home/pi/.cline/data/workspaces/chat/esp32cam-usb-stream")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="YOLO CPU 负载发生器")
    ap.add_argument("--project", default=str(DEFAULT_PROJECT),
                    help="esp32cam-usb-stream 目录（提供 host/ 与 models/）")
    ap.add_argument("--model", default="",
                    help="默认 models/yolov8n-<imgsz>.onnx")
    ap.add_argument("--image", default="",
                    help="默认 tests/assets/zidane.jpg，缺图时用合成帧")
    ap.add_argument("--imgsz", type=int, default=256)
    ap.add_argument("--hz", type=float, default=2.0,
                    help="0 = 全速跑（最坏情况）")
    ap.add_argument("--threads", type=int, default=2,
                    help="onnxruntime intra-op 线程数（线上默认 2）")
    ap.add_argument("--nice", type=int, default=10,
                    help="推理进程 nice 值（<=0 表示不降级）")
    ap.add_argument("--backend", default="onnxruntime",
                    choices=("onnxruntime", "opencv"))
    ap.add_argument("--classes", default="0",
                    help='类别白名单，默认 "0"=只找 person；all=全部 80 类')
    ap.add_argument("--seconds", type=float, default=0.0,
                    help="0 = 一直跑，直到被上层脚本结束")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    project = Path(args.project).expanduser()
    host = project / "host"
    if not (host / "yolo_detector.py").is_file():
        print(f"找不到推理模块: {host / 'yolo_detector.py'}", file=sys.stderr)
        return 2
    if str(host) not in sys.path:
        sys.path.insert(0, str(host))

    import cv2                                     # noqa: PLC0415 - 延迟导入
    import numpy as np                             # noqa: PLC0415
    from yolo_detector import build_detector        # noqa: PLC0415

    model = Path(args.model) if args.model else \
        project / "models" / f"yolov8n-{args.imgsz}.onnx"
    if not model.is_file():
        print(f"模型不存在: {model}", file=sys.stderr)
        return 2
    image = Path(args.image) if args.image else \
        project / "tests" / "assets" / "zidane.jpg"
    frame = cv2.imread(str(image)) if image.is_file() else None
    if frame is None:
        frame = np.zeros((240, 320, 3), np.uint8)
        print(f"WARN 没有可用图片（{image}），改用合成帧", file=sys.stderr)
    # 线上帧是 320x240 的 VGA 子采样，这里保持同样尺寸
    frame = cv2.resize(frame, (320, 240), interpolation=cv2.INTER_LINEAR)

    classes = None if args.classes.strip().lower() in ("", "all") else \
        [int(c) for c in args.classes.replace(",", " ").split()]
    det = build_detector(str(model), nice=int(args.nice),
                         input_size=int(args.imgsz),
                         num_threads=max(1, int(args.threads)),
                         backend=args.backend, classes=classes)

    period = (1.0 / args.hz) if args.hz > 0 else 0.0
    print(f"READY {model.name} imgsz={args.imgsz} hz={args.hz or 'max'} "
          f"threads={args.threads} nice={args.nice} pid={__import__('os').getpid()}",
          flush=True)

    frames = 0
    t_start = time.perf_counter()
    next_at = t_start
    next_stats = t_start + 5.0
    try:
        while True:
            _dets, _ms = det.timed(frame)
            frames += 1
            now = time.perf_counter()
            elapsed = now - t_start
            if now >= next_stats:                  # 便于上层脚本读实际帧率
                print(f"STATS frames={frames} fps={frames / elapsed:.2f}",
                      flush=True)
                next_stats = now + 5.0
            if args.seconds and elapsed >= args.seconds:
                break
            if period:
                next_at += period
                gap = next_at - time.perf_counter()
                if gap > 0:
                    time.sleep(gap)
                else:                              # 追不上目标帧率：如实记录
                    next_at = time.perf_counter()
    except KeyboardInterrupt:
        pass
    total = time.perf_counter() - t_start
    print(f"done frames={frames} wall={total:.1f}s "
          f"fps={frames / total:.2f}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
