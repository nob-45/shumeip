#!/usr/bin/env python3
"""
vision_pipeline.py -- YOLO detection + privacy heat map running *alongside*
the serial reader, without ever blocking it.

    +----------------+      +---------------------+      +-----------------+
    | serial reader  |      | YOLO **process**    |      | render worker   |
    | (unchanged)    | ---> | multiprocessing:    | ---> | heat map + boxes|
    |  ~18 fps QVGA  |      | own GIL, own nice   |      | own pace        |
    +----------------+      +---------------------+      +-----------------+
             |                   ^          |                    |
             |     frames (1-deep mailbox)  | detections         v
             +------------------------------------------+ /processed (MJPEG)
                                                          /stream  (raw MJPEG)

Why a *process* and not a thread
--------------------------------
Isolating YOLO in a thread is not enough, because a thread cannot be isolated
from the GIL.  Measured on the Pi 4 with the threaded worker: the render
thread's own heat-map step ran **2.7x slower** while an inference was in
flight (``privacy_ms`` 10.2 -> 27.8 ms), which is exactly the stuttering right
pane.  ``--detect-interval`` (YOLO as a sampler) and ``--yolo-nice`` softened
it but cannot remove it: they decide how *often* the GIL is taken, not
*whether*.

So the detector lives in a child process:

* the render thread never shares a bytecode lock with YOLO any more, and
* the child is forked **before** any onnxruntime session exists in the parent,
  so ``fork`` never clones a live thread pool.  The parent holds no YOLO at
  all -- the model's memory and CPU belong to the child process alone
  (``/vision`` reports its pid; ``/proc/<pid>`` shows its own nice value and
  its own CPU time).

Two small channels cross the process boundary:

``frames``   parent -> child, a one-slot mailbox.  The feeder thread only reads
             the serial source and pickles ~4 kB of JPEG (the child decodes).
             A frame that arrives while the child is busy *replaces* the
             previous one, so a slow detector can never build a backlog.
``control``  parent -> child commands (interval / conf / on-off / sync request)
``results``  child -> parent batches.  The render thread only ever *peeks* at
             the newest one: no lock, no wait, not even a millisecond.

Order guarantee
---------------
Detection always runs on the **original** frame; the heat map is built
afterwards from that same frame.  ``heatmap(original)`` is never the input of
the detector.  Two flavours:

``async`` (default)  the child samples frames at its own pace
                     (``--detect-interval``); the render loop reuses the newest
                     detection set.  Highest output frame rate, boxes may lag
                     one cycle.
``sync``             (``--vision-sync``) the render loop hands each frame to the
                     child and waits for *that* frame's boxes, so every emitted
                     frame carries boxes computed from that exact frame.
                     Strictly ordered, lower frame rate -- and still fully
                     process-isolated.

Class filter
------------
The detector is built with ``classes=(0,)`` (``--classes 0``): only COCO class
0 (person) survives.  The filter is applied to the score matrix *before* the
confidence/argmax/NMS pass, so the 80-column COCO matrix is never scanned and
NMS only ever sees people -- see ``yolo_detector.YoloDetector.postprocess``.

CPU budget (why the heat map no longer stutters)
-----------------------------------------------
1. YOLO is a **sampler**, not a pipeline stage: the default interval is 1 s, so
   the detector owns a slice of the CPU instead of all of it.  If a run is
   skipped because a ``/snapshot/detect`` request is being served, nothing is
   lost.
2. The whole child process runs at ``--yolo-nice`` (default +10) and the ONNX
   session is created *inside* it, so the worker pool inherits the nice value
   without the parent de-prioritising any of its own threads.
3. ``--box-ttl`` keeps a stalled detector from freezing a stale overlay: boxes
   older than the TTL are simply not drawn, and the heat map keeps flowing
   regardless.
"""
from __future__ import annotations

import glob
import multiprocessing as mp
import os
import queue as _queue
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import cv2
import numpy as np

from privacy_filter import BOX_RENDERS, COLORMAPS, MODES, PrivacyFilter
from yolo_detector import Detection, YoloDetector

SOI, EOI = b"\xff\xd8", b"\xff\xd9"

#: Fork is preferred on Linux/Pi: instant start, and the parent owns no ONNX
#: session yet, so there is no half-initialised state to clone.  Anywhere else
#: the platform default is used -- the child target is a module-level function
#: and everything it receives is picklable.
MP_CTX = (mp.get_context("fork") if "fork" in mp.get_all_start_methods()
          else mp.get_context())

#: How long a synchronous detection (``/snapshot/detect``, ``--vision-sync``)
#: may wait for the child.  Generous on purpose: one 256px run costs ~130 ms on
#: a Pi 4 and a request can land behind the sampled run already in flight.
SYNC_TIMEOUT = 20.0


class LatestSlot:
    """A one-element mailbox: writers overwrite, readers never queue up."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._seq = 0
        self._value: Any = None
        self._ts = 0.0

    def put(self, value: Any) -> int:
        with self._cond:
            self._seq += 1
            self._value = value
            self._ts = time.time()
            self._cond.notify_all()
            return self._seq

    def peek(self) -> Tuple[int, Any, float]:
        with self._cond:
            return self._seq, self._value, self._ts

    def wait_newer(self, last_seq: int,
                   timeout: float = 1.0) -> Optional[Tuple[int, Any]]:
        deadline = time.monotonic() + timeout
        with self._cond:
            while self._seq <= last_seq:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._cond.wait(remaining)
            return self._seq, self._value


def decode_jpeg(jpeg: Optional[bytes]) -> Optional[np.ndarray]:
    """bytes -> BGR ndarray (None when the payload is not decodable)."""
    if not jpeg:
        return None
    try:
        return cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8),
                            cv2.IMREAD_COLOR)
    except Exception:                                    # noqa: BLE001
        return None


def encode_jpeg(bgr: np.ndarray, quality: int = 80) -> bytes:
    ok, buf = cv2.imencode(".jpg", bgr,
                           [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)])
    if not ok:                                           # pragma: no cover
        raise RuntimeError("cv2.imencode failed")
    return buf.tobytes()


@dataclass
class SourceStats:
    name: str = "?"
    frames: int = 0
    fps: float = 0.0
    last_size: Tuple[int, int] = (0, 0)
    last_ts: float = 0.0

    # Mirror the LinkStats field names so both source types look the same to
    # the web UI and to camera_server.main().
    @property
    def last_width(self) -> int:
        return self.last_size[0] if isinstance(self.last_size, tuple) else 0

    @property
    def last_height(self) -> int:
        return self.last_size[1] if isinstance(self.last_size, tuple) else 0

    def as_dict(self) -> dict:
        d = dict(self.__dict__)
        d["last_width"] = self.last_width
        d["last_height"] = self.last_height
        d["age"] = round(time.time() - self.last_ts, 2) if self.last_ts else None
        return d


class FileFrameSource(threading.Thread):
    """Replay JPEG/PNG files as if they arrived from the camera.

    Used to exercise the *real* pipeline (and the real HTTP endpoints) with
    known images such as ``bus.jpg`` when no physical object can be held in
    front of the lens.  Same ``latest`` / ``wait_frame`` interface as
    :class:`esp32cam_link.Esp32CamLink`.
    """

    def __init__(self, paths: Sequence[str], fps: float = 12.0,
                 loop: bool = True, logger: Callable[[str], None] = print) -> None:
        super().__init__(name="file-source", daemon=True)
        self.paths = list(paths)
        self.fps = max(0.5, float(fps))
        self.loop = bool(loop)
        self.log = logger
        self._stop = threading.Event()
        self._cond = threading.Condition()
        self._jpeg: Optional[bytes] = None
        self._seq = 0
        self._idx = 0
        self.stats = SourceStats(name="file")

    @staticmethod
    def expand(spec: str) -> List[str]:
        """``a.jpg`` / ``dir`` / ``dir/*.jpg`` -> sorted list of image paths."""
        exts = (".jpg", ".jpeg", ".png", ".bmp")
        if os.path.isdir(spec):
            return sorted(p for p in glob.glob(os.path.join(spec, "*"))
                          if p.lower().endswith(exts))
        if any(ch in spec for ch in "*?["):
            return sorted(p for p in glob.glob(spec)
                          if p.lower().endswith(exts))
        return [spec] if os.path.exists(spec) else []

    def latest(self) -> Tuple[int, Optional[bytes]]:
        with self._cond:
            return self._seq, self._jpeg

    def wait_frame(self, last_seq: int,
                   timeout: float = 2.0) -> Optional[Tuple[int, bytes]]:
        deadline = time.monotonic() + timeout
        with self._cond:
            while self._seq == last_seq and not self._stop.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._cond.wait(remaining)
            if self._seq == last_seq or self._jpeg is None:
                return None
            return self._seq, self._jpeg

    def run(self) -> None:
        period = 1.0 / self.fps
        while not self._stop.is_set() and self._idx < len(self.paths):
            path = self.paths[self._idx]
            try:
                raw = open(path, "rb").read()
                img = decode_jpeg(raw)
                if img is None:
                    raise ValueError("not decodable as an image")
                jpeg = raw if raw[:2] == SOI else encode_jpeg(img, 90)
            except Exception as exc:                     # noqa: BLE001
                self.log(f"[file-source] skip {os.path.basename(path)}: {exc}")
                self._idx += 1
                continue

            with self._cond:
                self._seq += 1
                self._jpeg = jpeg
                self.stats.frames += 1
                self.stats.last_size = (int(img.shape[1]), int(img.shape[0]))
                self.stats.last_ts = time.time()
                self._cond.notify_all()
            self._idx += 1
            if self._idx >= len(self.paths):
                if not self.loop:
                    break
                self._idx = 0
            self._stop.wait(period)
        self.log(f"[file-source] stopped after {self.stats.frames} frames")

    def shutdown(self) -> None:
        self._stop.set()
        with self._cond:
            self._cond.notify_all()
        self.join(timeout=1.5)


def yield_cpu(nice: int = 10) -> str:
    """Best-effort de-prioritisation of the *calling* process/thread.

    Called at the very start of the YOLO **child process**, so the nice value
    covers that whole process: its main loop, its IPC work and -- because the
    ONNX session is built afterwards -- the onnxruntime worker pool threads it
    creates.  The parent (serial reader, render worker, Flask) stays at nice 0
    and wins every scheduler decision, even mid-inference.
    """
    if nice <= 0 or not hasattr(os, "nice"):
        return "default priority"
    try:
        applied = os.nice(int(nice))
    except Exception as exc:                               # noqa: BLE001
        return f"nice unavailable ({exc})"
    return f"nice={applied} (yields to render/serial threads)"


@dataclass
class DetectionBatch:
    """Result of one inference run, published through a :class:`LatestSlot`."""

    dets: List[Detection]
    frame_seq: int
    infer_ms: float
    width: int
    height: int
    ts: float = 0.0

    @property
    def age(self) -> float:
        return time.time() - self.ts if self.ts else float("inf")

    def labels(self) -> List[str]:
        return [f"{d.label}:{d.score:.2f}" for d in self.dets]


@dataclass
class InferenceStats:
    """Mirror of the child's counters plus the parent-side IPC health.

    Everything up to ``last_labels`` is produced *inside the YOLO process* and
    copied here; the fields below ``last_labels`` describe the isolation itself
    (pid, liveness, pipe counters) and are what ``/vision`` uses to prove that
    inference really runs somewhere else.
    """

    runs: int = 0
    fps: float = 0.0
    last_ms: float = 0.0
    avg_ms: float = 0.0
    min_ms: float = 0.0
    max_ms: float = 0.0
    detected: int = 0
    total_detections: int = 0
    skipped_frames: int = 0
    errors: int = 0
    enabled: bool = True
    interval_s: float = 0.0
    cpu_priority: str = "default priority"
    last_labels: List[str] = field(default_factory=list)
    # ---- isolation / IPC ---------------------------------------------------
    isolation: str = "multiprocessing.Process"
    pid: int = 0
    parent_pid: int = 0
    alive: bool = False
    ready: bool = False
    load_s: float = 0.0
    restarts: int = 0
    sampling: bool = True
    frames_sent: int = 0
    frames_superseded: int = 0
    sync_requests: int = 0
    sync_timeouts: int = 0
    last_error: str = ""

    def as_dict(self) -> dict:
        return dict(self.__dict__)


class InferenceUnavailable(RuntimeError):
    """A synchronous detection was asked for, but the child could not answer.

    Raised instead of silently returning "no persons": an HTTP snapshot that
    reports "0 detections" must never be confused with "detector is down".
    """


def _send(q, msg: dict, timeout: float = 2.0) -> bool:
    """Best-effort send into a pipe whose far end may be full or dead."""
    try:
        q.put(msg, timeout=timeout)
        return True
    except Exception:                                       # noqa: BLE001
        return False


def _recv(q, timeout: float = 0.0):
    """Receive a message or ``None``; never raises, never blocks for long."""
    try:
        if timeout <= 0.0:
            return q.get_nowait()
        return q.get(timeout=timeout)
    except Exception:                                       # noqa: BLE001
        return None


def _count_run(stats: dict, dets: Optional[List[Detection]], ms: float,
               win: List[float]) -> None:
    """Update the run counters; ``win`` is the child's [window_start, runs]."""
    stats["runs"] += 1
    runs = stats["runs"]
    stats["last_ms"] = round(ms, 2)
    stats["avg_ms"] = round((stats["avg_ms"] * (runs - 1) + ms) / runs, 2)
    stats["min_ms"] = (round(ms, 2) if runs == 1
                       else round(min(stats["min_ms"], ms), 2))
    stats["max_ms"] = round(max(stats["max_ms"], ms), 2)
    stats["detected"] = len(dets or [])
    stats["total_detections"] += len(dets or [])
    now = time.monotonic()
    if now - win[0] >= 1.0:
        stats["fps"] = round((runs - win[1]) / (now - win[0]), 2)
        win[0], win[1] = now, runs


def inference_child_main(cfg: dict, ctrl_q, frame_q, res_q) -> None:
    """Entry point of the YOLO child process -- the only place YOLO ever runs.

    The child is deliberately small: one detector, one newest-frame mailbox and
    one result pipe.  It can never stall the parent, because every send is
    best-effort and every receive is bounded.  A model that fails to load
    reports ``error`` and exits; the parent then restarts it or keeps serving
    the heat map without boxes.
    """
    parent_pid = int(cfg.get("parent_pid") or os.getppid())
    cpu_priority = yield_cpu(int(cfg.get("nice", 0)))
    interval = max(0.0, float(cfg.get("interval", 0.0)))
    stats: Dict[str, Any] = {
        "runs": 0, "fps": 0.0, "last_ms": 0.0, "avg_ms": 0.0, "min_ms": 0.0,
        "max_ms": 0.0, "detected": 0, "total_detections": 0,
        "skipped_frames": 0, "errors": 0,
        "enabled": bool(cfg.get("enabled", True)), "interval_s": interval,
    }
    win = [time.monotonic(), 0]

    def publish(kind: str, payload: Optional[dict] = None) -> None:
        msg = dict(payload or {})
        msg["type"] = kind
        msg["stats"] = dict(stats)
        _send(res_q, msg, 1.0)

    try:
        t0 = time.time()
        det = YoloDetector(cfg["model"], input_size=int(cfg["imgsz"]),
                           conf_thres=float(cfg["conf"]),
                           num_threads=int(cfg["threads"]),
                           backend=str(cfg["backend"]),
                           classes=cfg.get("classes"))
        load_s = time.time() - t0
    except BaseException as exc:                            # noqa: BLE001
        _send(res_q, {"type": "error", "where": "load",
                      "error": f"{type(exc).__name__}: {exc}"}, 2.0)
        return

    _send(res_q, {"type": "ready", "pid": os.getpid(),
                  "parent_pid": parent_pid, "load_s": round(load_s, 2),
                  "cpu_priority": cpu_priority, "describe": det.describe(),
                  "stats": dict(stats)})
    print(f"[infer] child pid={os.getpid()} loaded "
          f"{os.path.basename(str(cfg['model']))} imgsz={det.input_size} "
          f"backend={det.backend} classes={det.classes} "
          f"({load_s:.1f}s, {cpu_priority})", flush=True)

    pending: Optional[dict] = None          # newest frame; exactly one slot
    next_run = 0.0
    last_touch = 0.0

    while True:
        # --- 1. commands outrank frames: they are tiny and stateful --------
        while True:
            cmd = _recv(ctrl_q)
            if cmd is None:
                break
            kind = cmd.get("cmd")
            if kind == "stop":
                _send(res_q, {"type": "goodbye", "pid": os.getpid()}, 1.0)
                return
            if kind == "sync":
                img = decode_jpeg(cmd.get("jpeg"))
                out: Dict[str, Any] = {"type": "sync_result",
                                       "id": cmd.get("id")}
                if img is None:
                    out.update(dets=[], infer_ms=0.0, error="undecodable frame")
                else:
                    try:
                        dets, ms = det.timed(img)
                    except BaseException as exc:            # noqa: BLE001
                        stats["errors"] += 1
                        out.update(dets=[], infer_ms=0.0,
                                   error=f"{type(exc).__name__}: {exc}")
                    else:
                        dets = dets or []
                        _count_run(stats, dets, ms, win)
                        out.update(dets=dets, infer_ms=round(ms, 2),
                                   stats=dict(stats))
                _send(res_q, out, 5.0)
                continue
            if kind == "interval":
                interval = max(0.0, float(cmd.get("value") or 0.0))
                stats["interval_s"] = interval
            elif kind == "conf":
                det.conf_thres = max(0.05, min(0.95,
                                               float(cmd.get("value") or 0.05)))
            elif kind == "enabled":
                stats["enabled"] = bool(cmd.get("value"))

        # --- 2. an orphaned child must not linger --------------------------
        if os.getppid() != parent_pid:
            return

        # --- 3. keep the newest frame only: a backlog is impossible --------
        while True:
            frame = _recv(frame_q)
            if frame is None:
                break
            if pending is not None:
                stats["skipped_frames"] += 1
            pending = frame

        if pending is None or not stats["enabled"]:
            if time.monotonic() - last_touch > 2.0:          # liveness mirror
                publish("idle")
                last_touch = time.monotonic()
            time.sleep(0.02)
            continue

        now = time.monotonic()
        if now < next_run:                                   # sampler pace
            time.sleep(min(0.05, next_run - now))
            continue

        frame, pending = pending, None
        img = decode_jpeg(frame.get("jpeg"))
        if img is None:
            stats["errors"] += 1
            continue
        try:
            dets, ms = det.timed(img)
        except BaseException as exc:                        # noqa: BLE001
            stats["errors"] += 1
            _send(res_q, {"type": "error", "where": "run",
                          "error": f"{type(exc).__name__}: {exc}"}, 1.0)
            continue
        dets = dets or []
        _count_run(stats, dets, ms, win)
        next_run = now + interval                # start-to-start, like before
        publish("batch", {"seq": int(frame.get("seq") or 0), "ts": time.time(),
                          "width": int(img.shape[1]), "height": int(img.shape[0]),
                          "infer_ms": round(ms, 2), "dets": dets})


class InferenceWorker:
    """Parent-side front-end for the isolated YOLO child process.

    The public surface deliberately mirrors the old thread-based worker
    (``stats``, ``enabled``, ``latest_batch``, ``set_*``), so the render worker,
    the HTTP layer and the benchmarks do not care *where* inference runs.
    """

    #: child-side counters copied into :attr:`stats` on every message
    _MIRROR = ("runs", "fps", "last_ms", "avg_ms", "min_ms", "max_ms",
               "detected", "total_detections", "skipped_frames")

    def __init__(
        self,
        source: Any,
        model: str,
        imgsz: int = 256,
        conf_thres: float = 0.35,
        num_threads: int = 2,
        backend: str = "onnxruntime",
        classes: Optional[Sequence[int]] = (0,),
        interval: float = 1.0,
        nice: int = 10,
        enabled: bool = True,
        sample: bool = True,
        max_restarts: int = 3,
        ready_timeout: float = 90.0,
        logger: Callable[[str], None] = print,
    ) -> None:
        self.source = source
        self.model = str(model)
        self.imgsz = int(imgsz)
        self.conf_thres = float(conf_thres)
        self.num_threads = int(num_threads)
        self.backend = str(backend)
        self.classes = tuple(int(c) for c in classes) if classes else None
        self.interval = max(0.0, float(interval))
        self.nice = max(0, int(nice))
        #: ``False`` for ``--vision-sync``: only per-frame requests are served.
        self.sample = bool(sample)
        self.max_restarts = int(max_restarts)
        self.ready_timeout = float(ready_timeout)
        self.log = logger

        self.slot: LatestSlot = LatestSlot()
        self.stats = InferenceStats(
            enabled=bool(enabled), interval_s=self.interval,
            isolation=f"multiprocessing.Process ({MP_CTX.get_start_method()})",
            parent_pid=os.getpid(), sampling=self.sample)
        self._enabled = bool(enabled)
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._ready = threading.Event()
        self._describe: Optional[dict] = None
        self._sync: Dict[int, dict] = {}
        self._sync_id = 0
        self._proc = None
        self._ctrl_q = self._frame_q = self._res_q = None
        self._feeder: Optional[threading.Thread] = None
        self._pump: Optional[threading.Thread] = None
        self._spawn()

    # ------------------------------------------------------------- lifecycle
    @property
    def enabled(self) -> bool:
        return self._enabled

    def pid(self) -> int:
        """PID of the YOLO child process (0 before the first spawn).

        Formatting a missing pid as ``-`` is the caller's job; here it is always
        a number, so ``/proc/<pid>`` can be read for proof.
        """
        proc = self._proc
        if proc is not None and proc.pid:
            return int(proc.pid)
        return int(self.stats.pid)

    def wait_ready(self, timeout: Optional[float] = None) -> bool:
        """Block until the child reports a loaded model (or a load failure)."""
        limit = self.ready_timeout if timeout is None else max(0.0, float(timeout))
        self._ready.wait(limit)
        return bool(self.stats.ready)

    def describe(self) -> Optional[dict]:
        """The child's own detector description (``None`` until it is ready)."""
        return self._describe

    def set_enabled(self, enabled: bool) -> None:
        enabled = bool(enabled)
        self._enabled = enabled
        self.stats.enabled = enabled
        _send(self._ctrl_q, {"cmd": "enabled", "value": enabled}, 0.5)

    def set_interval(self, seconds: float) -> None:
        with self._lock:
            self.interval = max(0.0, float(seconds))
            self.stats.interval_s = self.interval
        _send(self._ctrl_q, {"cmd": "interval", "value": self.interval}, 0.5)

    def set_confidence(self, value: float) -> float:
        with self._lock:
            self.conf_thres = max(0.05, min(0.95, float(value)))
        _send(self._ctrl_q, {"cmd": "conf", "value": self.conf_thres}, 0.5)
        return self.conf_thres

    def latest_batch(self) -> Optional[DetectionBatch]:
        """Newest detected set -- never blocks, never waits, never copies."""
        return self.slot.peek()[1]

    def latest_detections(self) -> List[Detection]:
        batch = self.latest_batch()
        return list(batch.dets) if batch else []

    def detect_now(self, jpeg: Optional[bytes],
                   timeout: float = SYNC_TIMEOUT) -> DetectionBatch:
        """Run one inference in the child and return *this frame's* boxes.

        A synchronous render loop and ``/snapshot/detect`` both go through
        here.  Raises :class:`InferenceUnavailable` instead of reporting an
        empty list when the child cannot answer.
        """
        if not jpeg:
            raise InferenceUnavailable("no frame to detect on")
        proc = self._proc
        if proc is None or not proc.is_alive() or not self.stats.ready:
            raise InferenceUnavailable(
                f"YOLO child unavailable (alive={self.stats.alive}, "
                f"ready={self.stats.ready}, "
                f"last_error={self.stats.last_error or '-'})")
        with self._lock:
            self._sync_id += 1
            rid = self._sync_id
            self._sync[rid] = box = {"event": threading.Event(),
                                     "dets": None, "ms": 0.0, "error": ""}
            self.stats.sync_requests += 1
        if not _send(self._ctrl_q, {"cmd": "sync", "id": rid, "jpeg": jpeg}, 1.0):
            with self._lock:
                self._sync.pop(rid, None)
            raise InferenceUnavailable("control pipe refused the request")
        if not box["event"].wait(max(0.05, float(timeout))):
            with self._lock:
                self._sync.pop(rid, None)
            self.stats.sync_timeouts += 1
            raise InferenceUnavailable(f"child did not answer within {timeout:g}s")
        with self._lock:
            self._sync.pop(rid, None)
        if box["error"]:
            raise InferenceUnavailable(str(box["error"]))
        return DetectionBatch(list(box["dets"] or []), 0, float(box["ms"]),
                              0, 0, time.time())

    def shutdown(self) -> None:
        self._stop.set()
        _send(self._ctrl_q, {"cmd": "stop"}, 0.5)
        proc = self._proc
        if proc is not None:
            proc.join(timeout=3.0)
            for kill in (proc.terminate, proc.kill):
                if proc.is_alive():
                    kill()
                    proc.join(timeout=2.0)
        for thread in (self._feeder, self._pump):
            if thread is not None and thread.is_alive():
                thread.join(timeout=2.0)
        self.stats.alive = False
        self.stats.ready = False
        with self._lock:
            pending = list(self._sync.values())
            self._sync.clear()
        for box in pending:                             # unblock the waiter
            box["error"] = "worker shut down"
            box["event"].set()
        self.slot.put(None)

    # ---------------------------------------------------------------- private
    def start(self) -> None:
        """Start the frame feeder (the pump runs as soon as the child is up)."""
        if self.sample and (self._feeder is None or not self._feeder.is_alive()):
            self._feeder = threading.Thread(target=self._feed,
                                            name="vision-infer-feed",
                                            daemon=True)
            self._feeder.start()

    def _spawn(self) -> None:
        """(Re-)create the three pipes and the child process."""
        self._ctrl_q = MP_CTX.Queue()
        self._frame_q = MP_CTX.Queue(maxsize=1)
        self._res_q = MP_CTX.Queue(maxsize=16)
        cfg = {"model": self.model, "imgsz": self.imgsz, "conf": self.conf_thres,
               "threads": self.num_threads, "backend": self.backend,
               "classes": self.classes, "interval": self.interval,
               "nice": self.nice, "enabled": self._enabled,
               "parent_pid": os.getpid()}
        self._ready.clear()
        self.stats.ready = False
        self._proc = MP_CTX.Process(target=inference_child_main,
                                    name="vision-yolo",
                                    args=(cfg, self._ctrl_q, self._frame_q,
                                          self._res_q), daemon=True)
        self._proc.start()
        self.stats.pid = int(self._proc.pid or 0)
        self.stats.alive = True
        if self._pump is None or not self._pump.is_alive():
            self._pump = threading.Thread(target=self._pump_results,
                                          name="vision-infer-ipc", daemon=True)
            self._pump.start()

    def _feed(self) -> None:
        """Copy the newest source frame into the child's one-slot mailbox.

        Detection switched off means the child would only count the frame as
        ``skipped``, so the pickling/copying cost across the process boundary
        is not paid at all until it is switched back on.
        """
        last_seq = 0
        while not self._stop.is_set():
            got = self.source.wait_frame(last_seq, timeout=0.5)
            if got is None:
                continue
            last_seq, jpeg = got
            if not self._enabled:
                continue
            msg = {"seq": int(last_seq), "jpeg": jpeg, "ts": time.time()}
            q = self._frame_q
            try:
                q.put_nowait(msg)
            except _queue.Full:
                try:                                    # stale frame: drop it
                    q.get_nowait()
                    self.stats.frames_superseded += 1
                except _queue.Empty:
                    pass
                try:
                    q.put_nowait(msg)
                except _queue.Full:
                    pass
            self.stats.frames_sent += 1

    def _pump_results(self) -> None:
        """Drain child -> parent messages and keep the process health updated."""
        while not self._stop.is_set():
            msg = _recv(self._res_q, 0.2)
            if msg is not None:
                try:
                    self._handle(msg)
                except Exception as exc:                    # noqa: BLE001
                    self.log(f"[infer] result dropped: {exc}")
            proc = self._proc
            self.stats.alive = bool(proc is not None and proc.is_alive())
            if not self.stats.alive:
                self._on_child_exit()

    def _on_child_exit(self) -> None:
        """Restart a crashed child, or give up loudly after ``max_restarts``."""
        if self.stats.restarts >= self.max_restarts:
            if not self.stats.last_error:
                self.stats.last_error = "child process exited"
            self._stop.wait(0.5)                            # no hot loop
            return
        self.stats.restarts += 1
        self.log(f"[infer] child exited -> restart "
                 f"{self.stats.restarts}/{self.max_restarts}")
        self._spawn()

    def _handle(self, msg: dict) -> None:
        kind = msg.get("type")
        if kind == "ready":
            self._describe = msg.get("describe") or self._describe
            self.stats.pid = int(msg.get("pid") or self.stats.pid)
            self.stats.load_s = float(msg.get("load_s") or 0.0)
            if msg.get("cpu_priority"):
                self.stats.cpu_priority = str(msg["cpu_priority"])
            self.stats.ready = True
            self._ready.set()
        elif kind == "batch":
            batch = DetectionBatch(list(msg.get("dets") or []),
                                   int(msg.get("seq") or 0),
                                   float(msg.get("infer_ms") or 0.0),
                                   int(msg.get("width") or 0),
                                   int(msg.get("height") or 0),
                                   float(msg.get("ts") or time.time()))
            self.stats.last_labels = batch.labels()
            self.slot.put(batch)
        elif kind == "sync_result":
            with self._lock:
                box = self._sync.get(int(msg.get("id") or 0))
            if box is not None:
                box["dets"] = list(msg.get("dets") or [])
                box["ms"] = float(msg.get("infer_ms") or 0.0)
                box["error"] = str(msg.get("error") or "")
                box["event"].set()
        elif kind == "error":
            self.stats.errors += 1
            self.stats.last_error = str(msg.get("error") or "child error")
            self.log(f"[infer] child error ({msg.get('where')}): "
                     f"{self.stats.last_error}")
            if msg.get("where") == "load":
                # No usable model in the child: do not pretend it works.
                self.stats.ready = False
                self.stats.enabled = False
                self._enabled = False
                self._ready.set()
        child_stats = msg.get("stats")
        if isinstance(child_stats, dict):           # child -> parent mirror
            for key in self._MIRROR:
                if key in child_stats:
                    setattr(self.stats, key, child_stats[key])


@dataclass
class ProcessedFrame:
    """One fully rendered frame (heat map + boxes) ready for HTTP output."""

    seq: int
    jpeg: bytes
    dets: List[Detection]
    total_ms: float
    width: int
    height: int
    passthrough: bool = False
    ts: float = 0.0
    batch: Optional[DetectionBatch] = None


@dataclass
class RenderStats:
    frames: int = 0
    fps: float = 0.0
    last_ms: float = 0.0
    avg_ms: float = 0.0
    decode_ms: float = 0.0
    detect_ms: float = 0.0
    privacy_ms: float = 0.0
    encode_ms: float = 0.0
    passthrough_frames: int = 0
    errors: int = 0
    enabled: bool = True
    inline_detect: bool = False
    max_fps: float = 0.0
    box_ttl: float = 0.0
    size: Tuple[int, int] = (0, 0)
    mode: str = "?"

    def as_dict(self) -> dict:
        return dict(self.__dict__)


class RenderWorker(threading.Thread):
    """Decode -> (optionally detect) -> heat map -> encode, on newest frame."""

    def __init__(
        self,
        source: Any,
        privacy: PrivacyFilter,
        inference: Optional[InferenceWorker] = None,
        inline_detect: bool = False,
        quality: int = 80,
        max_fps: float = 0.0,
        box_ttl: float = 4.0,
        enabled: bool = True,
        logger: Callable[[str], None] = print,
    ) -> None:
        super().__init__(name="vision-render", daemon=True)
        self.source = source
        self.privacy = privacy
        #: YOLO lives in another *process*: this thread only ever peeks at the
        #: newest batch (async) or waits for its own frame's batch (sync).  It
        #: never runs the detector itself.
        self.inference = inference
        self.inline_detect = bool(inline_detect and inference is not None)
        self.quality = int(quality)
        self.max_fps = max(0.0, float(max_fps))
        self.box_ttl = max(0.0, float(box_ttl))
        self.log = logger
        self.slot = LatestSlot()
        self.stats = RenderStats(enabled=enabled,
                                 inline_detect=self.inline_detect,
                                 max_fps=self.max_fps,
                                 box_ttl=self.box_ttl,
                                 mode=privacy.mode)
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._last_batch: Optional[DetectionBatch] = None
        self._window_start = time.monotonic()
        self._window_frames = 0

    # ---------------------------------------------------------------- control
    def set_enabled(self, enabled: bool) -> None:
        with self._lock:
            self.stats.enabled = bool(enabled)

    def set_max_fps(self, max_fps: float) -> None:
        with self._lock:
            self.max_fps = max(0.0, float(max_fps))
            self.stats.max_fps = self.max_fps

    def set_quality(self, quality: int) -> None:
        with self._lock:
            self.quality = max(20, min(95, int(quality)))

    def set_box_ttl(self, seconds: float) -> float:
        """0 disables expiry (boxes then persist until the next batch)."""
        with self._lock:
            self.box_ttl = max(0.0, float(seconds))
            self.stats.box_ttl = self.box_ttl
            return self.box_ttl

    def latest_batch(self) -> Optional[DetectionBatch]:
        with self._lock:
            return self._last_batch

    @property
    def enabled(self) -> bool:
        return self.stats.enabled



    # ------------------------------------------------------------------- run
    def run(self) -> None:
        last_seq = 0
        last_render = 0.0
        while not self._stop.is_set():
            got = self.source.wait_frame(last_seq, timeout=1.0)
            if got is None:
                continue
            last_seq, jpeg = got

            with self._lock:
                enabled, max_fps, quality = (self.stats.enabled, self.max_fps,
                                             self.quality)
                inline = self.inline_detect
                detect_on = self.inference.enabled if self.inference else True

            if max_fps > 0.0:               # frame dropping, never queueing
                now = time.monotonic()
                if now - last_render < (1.0 / max_fps):
                    continue
                last_render = now

            t0 = time.perf_counter()

            if not enabled:                 # privacy pipeline switched off
                self._publish(ProcessedFrame(last_seq, jpeg, [], 0.0, 0, 0,
                                             True, time.time(), None))
                continue

            img = decode_jpeg(jpeg)
            if img is None:
                self.stats.errors += 1
                continue
            t_dec = time.perf_counter()

            # --- step 1: detection on the ORIGINAL frame --------------------
            if inline and detect_on and self.inference is not None:
                # Strict order: *this* frame's boxes, computed in the YOLO
                # child process.  Waiting here is what --vision-sync buys; the
                # detector itself still never runs in this process, so the
                # serial reader keeps its slice of the CPU.
                try:
                    batch = self.inference.detect_now(jpeg)
                except InferenceUnavailable as exc:
                    self.stats.errors += 1
                    self.log(f"[render] sync detect: {exc}")
                    batch = None
                if batch is None:
                    batch = DetectionBatch([], last_seq, 0.0, int(img.shape[1]),
                                           int(img.shape[0]), time.time())
                dets = list(batch.dets)
                with self._lock:
                    self._last_batch = batch
            elif detect_on and self.inference is not None:
                batch = self.inference.latest_batch()
                if batch is not None and 0.0 < self.box_ttl < batch.age:
                    # Stale overlay: fade the boxes out rather than freezing a
                    # long-dead detection onto a live heat map.  The heat map
                    # itself is never gated by the detector.
                    batch = None
                dets = list(batch.dets) if batch else []
                with self._lock:                 # keep latest_batch() truthful
                    self._last_batch = batch
            else:
                batch, dets = None, []
            t_det = time.perf_counter()

            # --- step 2: heat map / privacy filter on the SAME frame --------
            out = self.privacy.apply(img, dets)
            t_pri = time.perf_counter()

            enc = encode_jpeg(out, quality)
            t_enc = time.perf_counter()
            total_ms = (t_enc - t0) * 1000.0

            self._publish(ProcessedFrame(
                last_seq, enc, dets, total_ms, int(out.shape[1]),
                int(out.shape[0]), False, time.time(), batch))

            s = self.stats
            s.frames += 1
            s.last_ms = round(total_ms, 2)
            s.avg_ms = round((s.avg_ms * (s.frames - 1) + total_ms) / s.frames, 2)
            s.decode_ms = round((t_dec - t0) * 1000.0, 2)
            s.detect_ms = round((t_det - t_dec) * 1000.0, 2)
            s.privacy_ms = round((t_pri - t_det) * 1000.0, 2)
            s.encode_ms = round((t_enc - t_pri) * 1000.0, 2)
            s.size = (int(out.shape[1]), int(out.shape[0]))
            s.mode = self.privacy.mode

            now = time.monotonic()
            if now - self._window_start >= 1.0:
                s.fps = round((s.frames - self._window_frames)
                              / (now - self._window_start), 2)
                self._window_start, self._window_frames = now, s.frames

    # --------------------------------------------------------------- plumbing
    def _publish(self, frame: ProcessedFrame) -> None:
        self.slot.put(frame)
        if frame.passthrough:
            self.stats.passthrough_frames += 1

    def latest_frame(self) -> Optional[ProcessedFrame]:
        _, frame, _ = self.slot.peek()
        return frame

    def wait_frame(self, last_seq: int,
                   timeout: float = 1.0) -> Optional[ProcessedFrame]:
        got = self.slot.wait_newer(last_seq, timeout)
        return got[1] if got else None

    def shutdown(self) -> None:
        self._stop.set()
        self.slot.put(None)
        self.join(timeout=3.0)


class VisionPipeline:
    """Owns the workers and exposes one small control surface to Flask."""

    def __init__(
        self,
        source: Any,
        model: Optional[str] = None,
        privacy: Optional[PrivacyFilter] = None,
        imgsz: int = 256,
        conf_thres: float = 0.35,
        backend: str = "onnxruntime",
        yolo_threads: int = 2,
        classes: Optional[Sequence[int]] = (0,),
        detect_enabled: bool = True,
        detect_interval: float = 0.0,
        detect_nice: int = 10,
        box_ttl: float = 4.0,
        inline_detect: bool = False,
        quality: int = 80,
        max_fps: float = 0.0,
        render_enabled: bool = True,
        ready_timeout: float = 90.0,
        logger: Callable[[str], None] = print,
    ) -> None:
        self.source = source
        self.log = logger
        self.privacy = privacy or PrivacyFilter()
        self.model = model
        self.inline_detect = bool(inline_detect and model)
        self.sync_detect_enabled = bool(detect_enabled)

        # The detector always runs in its own process.  As an async sampler it
        # works on its own clock; in sync mode it only answers per-frame
        # requests (sample=False), so no CPU is spent on frames nobody waits
        # for.  The child is forked here, before any ONNX session exists.
        self.inference: Optional[InferenceWorker] = None
        if model:
            self.inference = InferenceWorker(
                source, model, imgsz=imgsz, conf_thres=conf_thres,
                num_threads=yolo_threads, backend=backend, classes=classes,
                interval=detect_interval, nice=detect_nice,
                enabled=detect_enabled, sample=not self.inline_detect,
                ready_timeout=ready_timeout, logger=logger)

        self.render = RenderWorker(
            source, self.privacy, inference=self.inference,
            inline_detect=self.inline_detect, quality=quality,
            max_fps=max_fps, box_ttl=box_ttl, enabled=render_enabled,
            logger=logger)
        self._started = False

    # ------------------------------------------------------------- lifecycle
    def start(self) -> None:
        if self._started:
            return
        if self.inference is not None:
            self.inference.start()
        self.render.start()
        self._started = True
        self.log(f"[vision] started  mode={self.privacy.mode}  "
                 f"order=YOLO->heatmap  "
                 f"detect={'sync' if self.inline_detect else 'async'}  "
                 f"yolo_pid={self.inference.pid() if self.inference else '-'}")

    def wait_ready(self, timeout: Optional[float] = None) -> bool:
        """True once the YOLO child process has its model loaded."""
        if self.inference is None:
            return False
        return self.inference.wait_ready(timeout)

    def shutdown(self) -> None:
        if not self._started:
            return
        self.render.shutdown()
        if self.inference is not None:
            self.inference.shutdown()
        self._started = False
        self.log("[vision] stopped")

    @property
    def detect_enabled(self) -> bool:
        if self.inference is not None:
            return self.inference.enabled
        return self.sync_detect_enabled

    # --------------------------------------------------------------- products
    def latest_frame(self) -> Optional[ProcessedFrame]:
        return self.render.latest_frame()

    def wait_frame(self, last_seq: int,
                   timeout: float = 1.0) -> Optional[ProcessedFrame]:
        return self.render.wait_frame(last_seq, timeout)

    def latest_batch(self) -> Optional[DetectionBatch]:
        if self.inference is not None and self.inference.sample:
            return self.inference.latest_batch()
        return self.render.latest_batch()

    def latest_detections(self) -> List[Detection]:
        batch = self.latest_batch()
        return list(batch.dets) if batch else []

    # ---------------------------------------------------------------- control
    def set_mode(self, mode: str) -> str:
        self.privacy.mode = self.privacy._check(mode, MODES, "mode")
        self.render.stats.mode = self.privacy.mode
        return self.privacy.mode

    def set_colormap(self, name: str) -> str:
        self.privacy.colormap = self.privacy._check(name, tuple(COLORMAPS),
                                                    "colormap")
        return self.privacy.colormap

    def set_box_render(self, name: str) -> str:
        self.privacy.box_render = self.privacy._check(name, BOX_RENDERS,
                                                      "box_render")
        return self.privacy.box_render

    def set_detect_enabled(self, enabled: bool) -> bool:
        self.sync_detect_enabled = bool(enabled)
        if self.inference is not None:
            self.inference.set_enabled(enabled)
        return self.detect_enabled

    def set_confidence(self, value: float) -> float:
        value = max(0.05, min(0.95, float(value)))
        if self.inference is not None:
            self.inference.set_confidence(value)
        return value

    def set_detect_interval(self, seconds: float) -> float:
        seconds = max(0.0, float(seconds))
        if self.inference is not None:
            self.inference.set_interval(seconds)
        return seconds

    def set_render_enabled(self, enabled: bool) -> bool:
        self.render.set_enabled(enabled)
        return self.render.enabled

    def set_max_fps(self, fps: float) -> float:
        self.render.set_max_fps(fps)
        return self.render.max_fps

    def set_quality(self, quality: int) -> int:
        self.render.set_quality(quality)
        return self.render.quality

    def set_box_ttl(self, seconds: float) -> float:
        """How long a cached detection set may still be drawn (0 = forever)."""
        return self.render.set_box_ttl(seconds)

    # ------------------------------------------------------------ on-demand
    def snapshot(self, kind: str = "processed",
                 fresh: bool = False) -> Tuple[Optional[np.ndarray], List[Detection]]:
        """Render one frame on demand and return ``(bgr, detections)``.

        ``fresh=True`` runs the detector on this very frame *inside the YOLO
        child process* (blocking, bounded by ``SYNC_TIMEOUT``), which is what
        the ``/snapshot/detect`` endpoint uses as proof that detection works.
        """
        _, jpeg = self.source.latest()
        img = decode_jpeg(jpeg)
        if img is None:
            return None, []
        if fresh and self.inference is not None:
            dets = list(self.inference.detect_now(jpeg).dets)
        else:
            dets = self.latest_detections()

        if kind == "raw":
            return img, dets
        if kind == "detect":
            return self.privacy.detect_only(img, dets), dets
        if kind == "heatmap":
            return self.privacy.heat_only(img), dets
        return self.privacy.apply(img, dets), dets

    def render_once(self, jpeg: Optional[bytes] = None, kind: str = "processed",
                    fresh: bool = False) -> Optional[np.ndarray]:
        """Single rendered BGR image (thin wrapper around :meth:`snapshot`)."""
        if jpeg is None:
            return self.snapshot(kind=kind, fresh=fresh)[0]
        img = decode_jpeg(jpeg)
        if img is None:
            return None
        dets = (list(self.inference.detect_now(jpeg).dets)
                if (fresh and self.inference is not None)
                else self.latest_detections())
        if kind == "raw":
            return img
        if kind == "detect":
            return self.privacy.detect_only(img, dets)
        if kind == "heatmap":
            return self.privacy.heat_only(img)
        return self.privacy.apply(img, dets)

    # ---------------------------------------------------------------- status
    def stats(self) -> dict:
        batch = self.latest_batch()
        return {
            "order": "1) YOLO on original  2) privacy heat map",
            "mode": self.privacy.mode,
            "colormap": self.privacy.colormap,
            "box_render": self.privacy.box_render,
            "detect_enabled": self.detect_enabled,
            "detect_style": ("process/sync" if self.inline_detect
                             else "process/async"),
            "detect_in": ("multiprocessing.Process" if self.inference is not None
                          else "off (no model)"),
            "render": self.render.stats.as_dict(),
            "privacy": self.privacy.describe(),
            "inference": (self.inference.stats.as_dict()
                          if self.inference is not None else None),
            "detector": (self.inference.describe()
                         if self.inference is not None else None),
            "detections": [d.as_dict() for d in (batch.dets if batch else [])],
            "detection_age_s": (round(batch.age, 3) if batch else None),
        }



