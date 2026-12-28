#!/usr/bin/env python3
"""
yolo_detector.py -- minimal YOLOv8 ONNX detector (no torch at runtime).

Runs the exported ``yolov8n.onnx`` head with onnxruntime on the CPU and
post-processes the raw ``(1, 4+nc, N)`` tensor itself:

    * letterbox resize  (aspect preserved, grey padding)
    * optional **class whitelist** -- ``classes=[0]`` means "person only" and is
      applied to the score matrix *before* the argmax / threshold / NMS pass,
      so the 80-column COCO matrix is never scanned class-by-class and NMS only
      ever sees the surviving class (the privacy pipeline only needs humans)
    * confidence threshold
    * class-aware NMS  (cv2.dnn.NMSBoxes)
    * boxes mapped back to the original image coordinates

The model file is produced once by ``export_yolov8n_onnx.py``; nothing here
needs PyTorch, which keeps the Raspberry Pi footprint small and the import
time short.

Standalone use::

    det = YoloDetector("models/yolov8n-320.onnx", input_size=320)
    for d in det.detect(cv2.imread("bus.jpg")):
        print(d.label, round(d.score, 2), d.box)
"""
from __future__ import annotations

import os
import threading
import time
from dataclasses import asdict, dataclass
from typing import List, Optional, Sequence, Tuple

import cv2
import numpy as np

# The 80 COCO classes in the exact order YOLOv8 was trained on.
COCO_NAMES: Tuple[str, ...] = (
    "person", "bicycle", "car", "motorcycle", "airplane", "bus", "train",
    "truck", "boat", "traffic light", "fire hydrant", "stop sign",
    "parking meter", "bench", "bird", "cat", "dog", "horse", "sheep", "cow",
    "elephant", "bear", "zebra", "giraffe", "backpack", "umbrella", "handbag",
    "tie", "suitcase", "frisbee", "skis", "snowboard", "sports ball", "kite",
    "baseball bat", "baseball glove", "skateboard", "surfboard",
    "tennis racket", "bottle", "wine glass", "cup", "fork", "knife", "spoon",
    "bowl", "banana", "apple", "sandwich", "orange", "broccoli", "carrot",
    "hot dog", "pizza", "donut", "cake", "chair", "couch", "potted plant",
    "bed", "dining table", "toilet", "tv", "laptop", "mouse", "remote",
    "keyboard", "cell phone", "microwave", "oven", "toaster", "sink",
    "refrigerator", "book", "clock", "vase", "scissors", "teddy bear",
    "hair drier", "toothbrush",
)

# Deterministic, readable colours (BGR) cycled over class ids.
_PALETTE = (
    (56, 56, 255), (151, 157, 255), (31, 112, 255), (29, 178, 255),
    (49, 210, 207), (10, 249, 72), (23, 204, 146), (134, 219, 61),
    (52, 147, 26), (187, 212, 0), (168, 153, 44), (255, 194, 0),
    (147, 69, 52), (255, 115, 100), (236, 24, 0), (255, 56, 132),
    (133, 0, 82), (255, 56, 203), (200, 149, 255), (199, 55, 255),
)


def class_color(cls_id: int) -> Tuple[int, int, int]:
    return _PALETTE[cls_id % len(_PALETTE)]


@dataclass
class Detection:
    """One detected object in *original image* pixel coordinates."""

    x1: int
    y1: int
    x2: int
    y2: int
    score: float
    cls_id: int
    label: str

    @property
    def box(self) -> Tuple[int, int, int, int]:
        return (self.x1, self.y1, self.x2, self.y2)

    @property
    def width(self) -> int:
        return max(0, self.x2 - self.x1)

    @property
    def height(self) -> int:
        return max(0, self.y2 - self.y1)

    @property
    def area(self) -> int:
        return self.width * self.height

    def as_dict(self) -> dict:
        d = asdict(self)
        d["score"] = round(self.score, 3)
        return d

    def clip(self, w: int, h: int) -> "Detection":
        return Detection(max(0, min(self.x1, w - 1)),
                         max(0, min(self.y1, h - 1)),
                         max(1, min(self.x2, w)),
                         max(1, min(self.y2, h)),
                         self.score, self.cls_id, self.label)


def normalise_classes(classes: Optional[Sequence[int]],
                      num_classes: int) -> Optional[Tuple[int, ...]]:
    """``[0]`` / ``("0",)`` -> ``(0,)``; ``None`` / empty -> ``None`` (all classes).

    Raises ``ValueError`` for ids the model cannot produce, so a typo fails at
    construction time instead of silently dropping every detection.
    """
    if classes is None:
        return None
    ids = tuple(sorted({int(c) for c in classes}))
    if not ids:
        return None
    bad = [c for c in ids if c < 0 or c >= num_classes]
    if bad:
        raise ValueError(f"class ids out of range 0..{num_classes - 1}: {bad}")
    return ids


class YoloDetector:
    """Thin CPU wrapper around an exported YOLOv8 ONNX graph."""

    def __init__(
        self,
        model_path: str,
        input_size: int = 320,
        conf_thres: float = 0.35,
        iou_thres: float = 0.45,
        num_threads: int = 2,
        class_names: Optional[Sequence[str]] = None,
        max_det: int = 30,
        backend: str = "onnxruntime",
        classes: Optional[Sequence[int]] = None,
    ) -> None:
        self.model_path = model_path
        self.conf_thres = float(conf_thres)
        self.iou_thres = float(iou_thres)
        self.max_det = int(max_det)
        self.num_threads = max(1, int(num_threads))
        self.names = tuple(class_names) if class_names else COCO_NAMES
        self.backend = str(backend).lower().strip()
        if self.backend not in ("onnxruntime", "opencv"):
            raise ValueError("backend must be 'onnxruntime' or 'opencv'")

        self.session = None                 # set for the onnxruntime backend
        self._net = None                    # set for the opencv-dnn backend
        self.input_name = "images"
        # Only one inference may be in flight at a time: onnxruntime sessions
        # are not documented as safe for concurrent run() calls, and two
        # overlapping frames would only fight over the same four cores.
        self._infer_lock = threading.Lock()

        if self.backend == "opencv":
            # OpenCV's DNN graph optimiser wins on the smallest inputs.
            self._net = cv2.dnn.readNetFromONNX(model_path)
            self._net.setPreferableBackend(cv2.dnn.DNN_BACKEND_OPENCV)
            self._net.setPreferableTarget(cv2.dnn.DNN_TARGET_CPU)
            try:
                self._net.enableWinograd(True)
            except Exception:                                # noqa: BLE001
                pass
            self.dynamic_input = False
            self.input_h = self.input_w = int(input_size)
        else:
            import onnxruntime as ort    # lazy: keeps --help / import cheap

            so = ort.SessionOptions()
            so.intra_op_num_threads = self.num_threads
            so.inter_op_num_threads = 1
            so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
            so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            so.log_severity_level = 3
            # Busy-waiting worker threads steal cycles from the serial reader.
            try:
                so.add_session_config_entry("session.intra_op.allow_spinning", "0")
            except Exception:                                # noqa: BLE001
                pass

            self.session = ort.InferenceSession(
                model_path, sess_options=so,
                providers=["CPUExecutionProvider"])
            inp = self.session.get_inputs()[0]
            self.input_name = inp.name
            shape = list(inp.shape)                         # [1, 3, H, W]
            h = shape[2] if isinstance(shape[2], int) and shape[2] > 0 else None
            w = shape[3] if isinstance(shape[3], int) and shape[3] > 0 else None
            self.dynamic_input = h is None or w is None
            self.input_h = h or int(input_size)
            self.input_w = w or int(input_size)

        self.input_size = self.input_h          # reported in /status
        self.num_classes = len(self.names)
        # Person-only (or any other whitelist) filtering: see postprocess().
        self.classes = normalise_classes(classes, self.num_classes)

        # One warm-up pass: real frames should never pay the first-call cost.
        self.detect(np.zeros((self.input_h, self.input_w, 3), np.uint8))

    # ------------------------------------------------------------------ util
    def letterbox(self, img: np.ndarray) -> Tuple[np.ndarray, float, int, int]:
        """Resize preserving aspect ratio, pad to the network input size."""
        ih, iw = img.shape[:2]
        r = min(self.input_h / ih, self.input_w / iw)
        nw, nh = max(1, int(round(iw * r))), max(1, int(round(ih * r)))
        resized = cv2.resize(img, (nw, nh), interpolation=cv2.INTER_LINEAR)
        top = (self.input_h - nh) // 2
        left = (self.input_w - nw) // 2
        canvas = np.full((self.input_h, self.input_w, 3), 114, np.uint8)
        canvas[top:top + nh, left:left + nw] = resized
        return canvas, r, left, top

    # --------------------------------------------------------------- predict
    def detect(self, bgr: np.ndarray,
               timeout: Optional[float] = None) -> Optional[List[Detection]]:
        """Run inference on a BGR uint8 image; returns [] when nothing found.

        ``timeout`` controls what happens when another thread is already
        inferring:

        ``None`` (default)  wait for the lock -- the historical behaviour.
        ``0``               do not wait; return ``None`` immediately.
        ``> 0``             wait at most that many seconds, else ``None``.

        The background sampler uses ``0`` so that a slow HTTP snapshot request
        can never queue a second inference behind it and steal the CPU the
        render worker needs.
        """
        if bgr is None or bgr.size == 0:
            return None if timeout == 0 else []
        if bgr.ndim == 2:
            bgr = cv2.cvtColor(bgr, cv2.COLOR_GRAY2BGR)

        if timeout is None:
            acquired = self._infer_lock.acquire()
        elif timeout <= 0:
            acquired = self._infer_lock.acquire(blocking=False)
        else:
            acquired = self._infer_lock.acquire(timeout=timeout)
        if not acquired:
            return None

        try:
            blob, ratio, pad_x, pad_y = self.letterbox(bgr)
            raw = self._forward(blob)
        finally:
            self._infer_lock.release()
        return self.postprocess(raw, ratio, pad_x, pad_y,
                               bgr.shape[1], bgr.shape[0])

    def _forward(self, letterboxed: np.ndarray) -> np.ndarray:
        """Run the graph; returns the raw head tensor, normally (1, 4+nc, N)."""
        if self._net is not None:                        # OpenCV DNN backend
            blob = cv2.dnn.blobFromImage(letterboxed, 1 / 255.0,
                                         (self.input_w, self.input_h),
                                         swapRB=True, crop=False)
            self._net.setInput(blob)
            return self._net.forward()
        # BGR->RGB, HWC->CHW, uint8->float32 [0,1], prepend batch dim
        x = letterboxed[:, :, ::-1].transpose(2, 0, 1)[None].astype(np.float32)
        x /= 255.0
        return self.session.run(None,
                                {self.input_name: np.ascontiguousarray(x)})[0]

    def postprocess(self, raw: np.ndarray, ratio: float, pad_x: int, pad_y: int,
                    img_w: int, img_h: int) -> List[Detection]:
        preds = raw[0] if raw.ndim == 3 else raw     # (4+nc, N) or (N, 4+nc)
        if preds.ndim != 2 or preds.shape[1] < 5:
            return []
        if preds.shape[0] < preds.shape[1]:
            preds = preds.T                          # -> (N, 4+nc)

        boxes_xywh = preds[:, :4].astype(np.float32)
        scores_all = preds[:, 4:].astype(np.float32)

        # ---- class whitelist: filter *before* conf / argmax / NMS ----------
        # YOLOv8's head is class-agnostic in the box part (the regression is
        # shared by all classes), so restricting the *score* columns is exact:
        # the remaining classes are simply invisible from here on.  With
        # classes=(0,) the 80-wide COCO matrix collapses to one column, which
        # is where the CPU saving of "only look for people" actually comes
        # from -- NMS then runs over person candidates only.
        whitelist = self.classes
        if whitelist is not None:
            cols = [c for c in whitelist if c < scores_all.shape[1]]
            if not cols:
                return []
            scores_all = scores_all[:, cols]
            if len(cols) == 1:                      # person-only fast path
                cls_ids = np.zeros(scores_all.shape[0], np.intp)
                confs = scores_all[:, 0]
            else:
                cls_ids = scores_all.argmax(axis=1)
                confs = scores_all[np.arange(scores_all.shape[0]), cls_ids]
            cls_ids = np.asarray(cols, np.int32)[cls_ids]
        else:
            cls_ids = scores_all.argmax(axis=1)
            confs = scores_all[np.arange(scores_all.shape[0]), cls_ids]

        keep = confs >= self.conf_thres
        if not keep.any():
            return []
        boxes_xywh, cls_ids, confs = boxes_xywh[keep], cls_ids[keep], confs[keep]

        # cxcywh (letterboxed) -> xyxy (original image space)
        xyxy = np.empty_like(boxes_xywh)
        xyxy[:, 0] = boxes_xywh[:, 0] - boxes_xywh[:, 2] / 2.0
        xyxy[:, 1] = boxes_xywh[:, 1] - boxes_xywh[:, 3] / 2.0
        xyxy[:, 2] = boxes_xywh[:, 0] + boxes_xywh[:, 2] / 2.0
        xyxy[:, 3] = boxes_xywh[:, 1] + boxes_xywh[:, 3] / 2.0
        xyxy -= np.array([pad_x, pad_y, pad_x, pad_y], np.float32)
        xyxy /= ratio

        results: List[Detection] = []
        for cid in np.unique(cls_ids):               # class-aware NMS
            sel = np.flatnonzero(cls_ids == cid)
            if sel.size == 0:
                continue
            sub, cnf = xyxy[sel], confs[sel]
            idx = cv2.dnn.NMSBoxes(sub.tolist(), cnf.tolist(),
                                   self.conf_thres, self.iou_thres)
            if len(idx) == 0:
                continue
            label = self.names[int(cid)] if int(cid) < len(self.names) \
                else f"class{int(cid)}"
            for i in np.array(idx).reshape(-1):
                x, y = sub[i][0], sub[i][1]
                bw, bh = sub[i][2] - x, sub[i][3] - y
                results.append(Detection(
                    int(round(x)), int(round(y)),
                    int(round(x + bw)), int(round(y + bh)),
                    float(cnf[i]), int(cid), label).clip(img_w, img_h))

        results.sort(key=lambda d: d.score, reverse=True)
        return results[:self.max_det]

    # ----------------------------------------------------------------- public
    def describe(self) -> dict:
        return {
            "model": self.model_path,
            "backend": self.backend,
            "input_size": f"{self.input_w}x{self.input_h}",
            "dynamic_input": self.dynamic_input,
            "num_classes": self.num_classes,
            "classes": (list(self.classes) if self.classes is not None else None),
            "class_labels": ([self.names[c] for c in self.classes]
                             if self.classes is not None else None),
            "class_filter": ("person only" if self.classes == (0,)
                             else (f"whitelist {list(self.classes)}"
                                   if self.classes is not None else "all 80 COCO")),
            "conf_thres": self.conf_thres,
            "iou_thres": self.iou_thres,
            "providers": (self.session.get_providers() if self.session is not None
                          else ["opencv-dnn"]),
            "threads": self.num_threads if self.session is not None else None,
        }

    def timed(self, bgr: np.ndarray,
              timeout: Optional[float] = None) -> Tuple[Optional[List[Detection]], float]:
        t0 = time.perf_counter()
        dets = self.detect(bgr, timeout=timeout)
        return dets, (time.perf_counter() - t0) * 1000.0


def build_detector(model_path: str, nice: int = 10, **kwargs) -> YoloDetector:
    """Build a YoloDetector whose ORT worker pool is de-prioritised (in-process).

    ``camera_server.py`` / :class:`vision_pipeline.VisionPipeline` no longer use
    this: YOLO now runs in its own child process, which lowers its own priority
    *before* creating the session (``vision_pipeline.yield_cpu``), so the render
    worker in the parent is untouched.  The helper is kept for callers that do
    want an in-process detector (benchmarks, ad-hoc scripts): onnxruntime
    creates its intra-op pool from whichever thread constructs the session, and
    on Linux a new thread inherits its parent's nice value, so the session has
    to be built inside a thread that already lowered its own priority -- raising
    niceness after the pool exists does nothing.

    ``nice <= 0`` or a platform without ``os.nice`` falls back to a plain
    in-thread construction.
    """
    if nice <= 0 or not hasattr(os, "nice"):
        return YoloDetector(model_path, **kwargs)

    box: dict = {}
    failed: list = []

    def build() -> None:
        try:
            os.nice(nice)
        except Exception:                                      # noqa: BLE001
            pass
        try:
            box["detector"] = YoloDetector(model_path, **kwargs)
        except BaseException as exc:                           # noqa: BLE001
            failed.append(exc)

    builder = threading.Thread(target=build, name="detector-builder")
    builder.start()
    builder.join()
    if failed:
        raise failed[0]
    return box["detector"]


