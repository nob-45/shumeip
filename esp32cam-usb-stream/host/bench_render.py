#!/usr/bin/env python3
"""
bench_render.py -- measure the *render* cadence in-process, with and without
YOLO, so "the right pane stutters while detection runs" can be checked without
a browser, a serial link or Flask in the way.

It records the timestamp the render worker itself stamps on the frame it
publishes (``ProcessedFrame.ts``), so the reported gaps are real producer gaps
and cannot be inflated by the reader's own wake-up latency.  CPU is read from
``/proc`` for **both processes**: this one's threads (``/proc/self/task/*``)
and the YOLO child (``/proc/<pid>/stat``), so "the GIL is no longer shared" is
a number per phase rather than a belief.

    ./.venv/bin/python host/bench_render.py                      # current defaults
    ./.venv/bin/python host/bench_render.py --detect-interval 0 --yolo-nice 0
    ./.venv/bin/python host/bench_render.py --secs 20 --fps 12 --label run2

Flag names mirror ``camera_server.py`` so an A/B pair can be copy-pasted.

What was tried and *did not* help (measured, see ``proof/``): lowering
``sys.setswitchinterval`` to 1 ms, cheaper box overlays (``--box-render
black``) and halving the detection rate (``--detect-interval 2.0``) all left
the residual p95 penalty in the same +18..27 ms band, which is this
measurement's noise floor (the detect=off p95 itself moves between 135 and
142 ms).  ``--yolo-nice`` plus a sane ``--detect-interval`` removed the bulk of
it (extra CPU +182% -> +44%, render p95 penalty +58 ms -> ~+20 ms).  The last
step is structural: with the detector in its own process this script should
report a flat render p95 across the two phases while ``yolo_cpu`` shows the
work really happened.
"""
from __future__ import annotations

import argparse
import glob
import os
import sys
import threading
import time
from typing import Callable, Dict, List

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "host"))

from privacy_filter import BOX_RENDERS, PrivacyFilter           # noqa: E402
from vision_pipeline import FileFrameSource, VisionPipeline  # noqa: E402

CLK_TCK = os.sysconf("SC_CLK_TCK")


class Tap(threading.Thread):
    """Time-stamps every item published to a slot (producer clock)."""

    def __init__(self, name: str, slot) -> None:
        super().__init__(name=name, daemon=True)
        self.slot = slot
        self.times: List[float] = []
        self.seq = 0
        self._stop = threading.Event()

    def reset(self) -> None:
        self.times = []

    def run(self) -> None:
        while not self._stop.is_set():
            got = self.slot.wait_newer(self.seq, timeout=1.0)
            if got is None:
                continue
            self.seq = got[0]
            value = got[1]
            if value is None:
                continue
            ts = getattr(value, "ts", 0.0)
            self.times.append(ts if ts else time.time())

    def stop(self) -> None:
        self._stop.set()


class SourceTap:
    """FileFrameSource through the ``wait_newer`` interface (no timestamps)."""

    def __init__(self, source: FileFrameSource) -> None:
        self.source = source

    def wait_newer(self, last_seq: int, timeout: float = 1.0):
        return self.source.wait_frame(last_seq, timeout=timeout)


def thread_sample() -> Dict[str, tuple]:
    """{thread name: (cpu ticks, nice values)} for every thread of this process.

    ``nice`` is read straight from /proc.  Since the detector moved into its
    own process the ONNX pool no longer appears here at all -- which is exactly
    the point; :func:`child_sample` covers the child's slices.
    """
    out: Dict[str, tuple] = {}
    for path in glob.glob("/proc/self/task/*"):
        try:
            raw = open(path + "/stat").read()
            comm = raw.split("(", 1)[1].rsplit(")", 1)[0]
            fields = raw.rsplit(")", 1)[1].split()
            ticks = int(fields[11]) + int(fields[12])
            nice = int(fields[16])
            total, nices = out.get(comm, (0, set()))
            out[comm] = (total + ticks, nices | {nice})
        except Exception:                                    # noqa: BLE001
            pass
    return out


def child_sample(pid: int) -> float:
    """CPU seconds (utime + stime) the YOLO child process has burned so far."""
    if not pid:
        return 0.0
    try:
        fields = open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()
        return (int(fields[11]) + int(fields[12])) / CLK_TCK
    except Exception:                                        # noqa: BLE001
        return 0.0


def child_nice(pid: int) -> str:
    """The child's own nice value, straight from /proc (proof it was applied)."""
    if not pid:
        return "-"
    try:
        return open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()[16]
    except Exception:                                        # noqa: BLE001
        return "-"


def gaps(times: List[float]) -> dict:
    """Inter-arrival summary in ms (the number that decides perceived jitter)."""
    if len(times) < 3:
        return {"frames": len(times), "fps": 0.0, "p50": 0.0, "p95": 0.0,
                "p99": 0.0, "max": 0.0}
    ordered = sorted((b - a) * 1000.0 for a, b in zip(times, times[1:]))
    span = max(1e-6, times[-1] - times[0])
    n = len(ordered)

    def pct(p: float) -> float:
        return round(ordered[min(n - 1, int(round(p / 100.0 * (n - 1))))], 1)

    return {"frames": n + 1, "fps": round(n / span, 2), "p50": pct(50),
            "p95": pct(95), "p99": pct(99), "max": round(ordered[-1], 1)}


def cpu_percent(before: Dict[str, tuple], after: Dict[str, tuple],
                seconds: float) -> Dict[str, str]:
    """{thread name: "cpu% (nice N,M)"} for every thread that did real work."""
    busy: Dict[str, str] = {}
    for name in sorted(set(before) | set(after)):
        used = ((after.get(name, (0, set()))[0]
                 - before.get(name, (0, set()))[0]) / CLK_TCK)
        share = used / max(1e-6, seconds) * 100.0
        if share > 1.0:
            nices = sorted(before.get(name, (0, set()))[1]
                           | after.get(name, (0, set()))[1])
            busy[name] = f"{share:5.1f}% nice={','.join(map(str, nices))}"
    return busy


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--label", default="bench")
    ap.add_argument("--source", default=os.path.join(ROOT, "tests", "assets"),
                    help="file/dir/glob replayed as the camera")
    ap.add_argument("--fps", type=float, default=12.0,
                    help="replay rate of the file source (default: 12)")
    ap.add_argument("--detect-interval", type=float, default=1.0,
                    help="seconds between YOLO runs (0 = back-to-back)")
    ap.add_argument("--yolo-nice", type=int, default=10,
                    help="nice value for the ONNX pool + inference thread")
    ap.add_argument("--box-ttl", type=float, default=4.0,
                    help="how long cached boxes may still be drawn")
    ap.add_argument("--imgsz", type=int, default=256)
    ap.add_argument("--threads", type=int, default=2)
    ap.add_argument("--classes", default="0",
                    help="COCO class whitelist, e.g. '0' (person only, default) "
                         "or 'all' for the full 80-class head")
    ap.add_argument("--box-render", default="blur", choices=list(BOX_RENDERS),
                    help="blur costs CPU on every frame a box is visible")
    ap.add_argument("--quality", type=int, default=80)
    ap.add_argument("--max-fps", type=float, default=0.0)
    ap.add_argument("--secs", type=float, default=12.0)
    ap.add_argument("--warmup", type=float, default=6.0)
    args = ap.parse_args()

    paths = FileFrameSource.expand(args.source)
    if not paths:
        print(f"no images under {args.source}")
        return 1
    model = os.path.join(ROOT, "models", f"yolov8n-{args.imgsz}.onnx")
    if not os.path.exists(model):
        print(f"model not found: {model}\n"
              f"run: host/export_yolov8n_onnx.py --imgsz {args.imgsz}")
        return 1

    quiet: Callable[[str], None] = lambda _msg: None
    source = FileFrameSource(paths, fps=args.fps, loop=True, logger=quiet)
    source.start()
    whitelist = ([int(c) for c in args.classes.replace(" ", "").split(",") if c]
                 if args.classes.strip().lower() not in ("", "all", "*") else None)
    vision = VisionPipeline(
        source, model=model,
        privacy=PrivacyFilter(mode="heatmap_boxes", box_render=args.box_render),
        imgsz=args.imgsz, yolo_threads=args.threads, classes=whitelist,
        detect_interval=args.detect_interval, detect_nice=args.yolo_nice,
        box_ttl=args.box_ttl, quality=args.quality, max_fps=args.max_fps,
        logger=quiet)
    vision.start()
    ready = vision.wait_ready(90.0)
    yolo_pid = vision.inference.pid() if vision.inference else 0
    print(f"# yolo child pid={yolo_pid} ready={ready} "
          f"nice(from /proc)={child_nice(yolo_pid)} "
          f"classes={whitelist} (this process pid={os.getpid()}, "
          f"nice={child_nice(os.getpid())})")
    time.sleep(args.warmup)                      # let the thread pools settle

    src_tap = Tap("src", SourceTap(source))
    ren_tap = Tap("ren", vision.render.slot)
    src_tap.start()
    ren_tap.start()

    print(f"# {args.label}: interval={args.detect_interval}s "
          f"nice={args.yolo_nice} box={args.box_render} source={args.fps} fps "
          f"({len(paths)} images, {args.secs}s/phase)")
    settle = max(1.0, args.box_ttl + 0.5)        # let stale boxes expire first

    summary = {}
    child_before = child_sample(yolo_pid)
    for phase in ("off", "on"):
        vision.inference.set_enabled(phase == "on")
        time.sleep(settle)                       # let the phase settle
        src_tap.reset()
        ren_tap.reset()
        before = thread_sample()
        child_t0 = child_sample(yolo_pid)
        t0 = time.time()
        time.sleep(args.secs)
        dt = time.time() - t0
        after = thread_sample()
        child_dt = child_sample(yolo_pid) - child_t0

        src, ren = gaps(src_tap.times), gaps(ren_tap.times)
        summary[phase] = ren
        rs, inf = vision.render.stats, vision.inference.stats
        print(f"detect={phase:<3}  source {src}")
        print(f"detect={phase:<3}  render {ren}")
        print(f"detect={phase:<3}  render_ms avg={rs.avg_ms} decode={rs.decode_ms} "
              f"detect={rs.detect_ms} privacy={rs.privacy_ms} encode={rs.encode_ms}")
        print(f"detect={phase:<3}  infer    runs={inf.runs} fps={inf.fps} "
              f"avg_ms={inf.avg_ms} skipped={inf.skipped_frames} "
              f"prio={inf.cpu_priority}")
        print(f"detect={phase:<3}  cpu%     {cpu_percent(before, after, dt)}")
        print(f"detect={phase:<3}  yolo_cpu {child_dt / max(1e-6, dt) * 100.0:5.1f}% "
              f"of one core of pid {yolo_pid} "
              f"(total {child_sample(yolo_pid) - child_before:.1f}s)")

    off, on = summary["off"], summary["on"]
    print(f"# delta  p95 {off['p95']} -> {on['p95']} ms   "
          f"max {off['max']} -> {on['max']} ms   "
          f"fps {off['fps']} -> {on['fps']}")
    if off["p95"] and on["p95"] <= off["p95"] * 1.10:
        print("# verdict: detection does NOT degrade the render cadence "
              "(within 10% of detect=off p95)")
    else:
        print("# verdict: render cadence still degrades with detection on")

    ren_tap.stop()
    src_tap.stop()
    vision.shutdown()
    source.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
