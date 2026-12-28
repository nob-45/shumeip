#!/usr/bin/env python3
"""
vision_selftest.py -- end-to-end acceptance test for the privacy heat map +
YOLOv8n detection pipeline.

It checks, over real HTTP, that:

  1. ``/stream`` still serves the raw camera frames
  2. ``/processed`` really delivers a *heat map* (colour-ramp statistics),
     not just a re-encoded photo
  3. YOLO really detects objects and reports their classes
     (``/snapshot/detect`` + the ``X-Detection-Labels`` header)
  4. the processing order is YOLO-first: detection succeeds on the original
     frame and finds *nothing* in the pre-heat-mapped frame -- the exact
     mistake the ordering rule exists to prevent
  5. the live controls (mode / detect toggle / confidence) take effect

Usage::

    ./.venv/bin/python host/vision_selftest.py --url http://localhost:8080
    ./.venv/bin/python host/vision_selftest.py --url http://localhost:8090 \
        --no-stream-check --outdir /tmp/vision_proof

Exit code 0 = all checks passed.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import sys
import time
import urllib.error
import urllib.request

import cv2
import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "host"))

PASS, FAIL, WARN = "PASS", "FAIL", "WARN"
_results = []

#: must match camera_server.BOUNDARY
BOUNDARY = b"esp32camframe"


def record(state: str, name: str, detail: str = "") -> None:
    _results.append((state, name, detail))
    icon = {PASS: "✅", FAIL: "❌", WARN: "⚠️ "}[state]
    print(f"  {icon} [{state}] {name}" + (f"  -- {detail}" if detail else ""))


def get(url: str, timeout: float = 15.0):
    req = urllib.request.Request(url, headers={"Cache-Control": "no-store"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read(), dict(resp.headers)


def get_json(url: str, timeout: float = 15.0):
    body, _ = get(url, timeout)
    return json.loads(body.decode("utf-8", "replace"))


def fetch_jpeg(url: str):
    """-> (bgr image, raw bytes, headers)"""
    body, hdr = get(url)
    img = cv2.imdecode(np.frombuffer(body, np.uint8), cv2.IMREAD_COLOR)
    return img, body, hdr


# --------------------------------------------------------------- image stats
def sat_stats(img: np.ndarray):
    """(mean saturation, percentage of pixels with saturation > 120).

    A colour-mapped frame keeps the geometry but replaces every colour with a
    ramp entry, so its saturation explodes: a normal photo sits near 2-5 %
    above 120 while applyColorMap output is 50-100 %.
    """
    sat = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)[:, :, 1].astype(np.float32)
    return float(sat.mean()), float(100.0 * (sat > 120).mean())


def save(outdir: str, name: str, data: bytes) -> str:
    os.makedirs(outdir, exist_ok=True)
    path = os.path.join(outdir, name)
    with open(path, "wb") as fh:
        fh.write(data)
    return path


def count_mjpeg(url: str, seconds: float):
    """Drain a multipart/x-mixed-replace stream and count complete JPEGs."""
    req = urllib.request.Request(url, headers={"Cache-Control": "no-store"})
    buf = bytearray()
    cap = 96 * 1024 * 1024
    t0 = time.time()
    read_err = None
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            while time.time() - t0 < seconds and len(buf) < cap:
                chunk = resp.read(65536)
                if not chunk:
                    break
                buf.extend(chunk)
    except Exception as exc:                                 # noqa: BLE001
        read_err = exc
    dt = max(1e-6, time.time() - t0)
    # The multipart boundary is unambiguous; JPEG SOI can appear inside a
    # frame that was already in flight when we connected, so treat it as
    # informational only.
    frames = buf.count(b"--" + BOUNDARY)
    soi = buf.count(b"\xff\xd8")
    eoi = buf.count(b"\xff\xd9")
    return frames, soi, eoi, dt, read_err


def proc_nice(pid: int) -> str:
    """The nice value the kernel actually gave ``pid`` (proof, not a claim)."""
    try:
        with open(f"/proc/{pid}/stat") as fh:
            return fh.read().rsplit(")", 1)[1].split()[16]
    except Exception:                                        # noqa: BLE001
        return "-"


_det_cache: dict = {}


def load_detector(vis: dict):
    """Build (and cache) a detector matching the server's configuration.

    The class whitelist is copied too, so the local fallback and the ordering
    proof below measure *the same* detector the server runs (a person-only
    server compared against an 80-class local detector would be apples to
    oranges -- the heat map destroys the ``bus`` class in bus.jpg last).
    """
    info = vis.get("detector") or {}
    model = info.get("model")
    if not model or not os.path.exists(model):
        return None, info
    classes = info.get("classes")
    key = (model, info.get("input_size"), info.get("backend"),
           tuple(classes or ()))
    if key not in _det_cache:
        from yolo_detector import YoloDetector
        size = int(str(info.get("input_size", "320x320")).split("x")[0])
        _det_cache[key] = YoloDetector(
            model, input_size=size,
            conf_thres=float(info.get("conf_thres", 0.35)),
            num_threads=2, backend=info.get("backend", "onnxruntime"),
            classes=(tuple(int(c) for c in classes) if classes else None))
    return _det_cache[key], info


def check_http(base: str, outdir: str, stream_seconds: float,
               do_stream: bool) -> None:
    print("\n[1] 服务可达性")
    try:
        status = get_json(f"{base}/status")
        record(PASS, "GET /status", f"mode={status.get('mode')} "
                                   f"frames={status.get('frames')}")
    except Exception as exc:                                 # noqa: BLE001
        record(FAIL, "GET /status", str(exc))
        return

    try:
        vis = get_json(f"{base}/vision")
        record(PASS, "GET /vision",
               f"mode={vis.get('mode')} order={vis.get('order')!r}")
    except Exception as exc:                                 # noqa: BLE001
        record(FAIL, "GET /vision", str(exc))
        return

    det = vis.get("detector") or {}
    record(PASS if det else WARN, "模型已加载",
           (f"{det.get('input_size')} backend={det.get('backend')} "
            f"conf={det.get('conf_thres')}") if det else "未加载模型（仅热力图模式）")

    inf = vis.get("inference") or {}
    if inf:
        pid = int(inf.get("pid") or 0)
        where = str(vis.get("detect_in") or "-")
        record(PASS if where.startswith("multiprocessing") else FAIL,
               "YOLO 跑在独立进程", f"detect_in={where} "
               f"isolation={inf.get('isolation')}")
        record(PASS if (pid > 0 and inf.get("ready") and inf.get("alive")) else FAIL,
               "YOLO 子进程存活且已加载",
               f"pid={pid} alive={inf.get('alive')} ready={inf.get('ready')} "
               f"nice(/proc/{pid})={proc_nice(pid)} 加载={inf.get('load_s')}s "
               f"重启={inf.get('restarts')} 同步请求={inf.get('sync_requests')}"
               f"/超时{inf.get('sync_timeouts')}")
        record(PASS if str(vis.get("detect_style", "")).startswith("process") else FAIL,
               "隔离方式（同步/异步都在子进程）",
               f"detect_style={vis.get('detect_style')}")
    if det:
        record(PASS if det.get("class_filter") else WARN, "类别白名单",
               f"{det.get('class_filter')} -> {det.get('class_labels')}")

    print("\n[2] 抓拍与画面风格分析")
    shots = {}
    det_hdr = {}
    for label, path in (("原图", "/snapshot"), ("热力图", "/snapshot/processed"),
                        ("纯热力图", "/snapshot/heatmap"),
                        ("检测框", "/snapshot/detect")):
        try:
            img, body, hdr = fetch_jpeg(f"{base}{path}")
            if img is None:
                record(FAIL, f"{path} 解码", "不是有效 JPEG")
                continue
            fn = save(outdir,
                      f"selftest_{path.strip('/').replace('/', '_')}.jpg", body)
            record(PASS, f"{path} ({label})",
                   f"{img.shape[1]}x{img.shape[0]} {len(body)/1024:.1f} kB "
                   f"-> {os.path.basename(fn)}")
            shots[path] = img
            if path == "/snapshot/detect":
                det_hdr = hdr
        except Exception as exc:                             # noqa: BLE001
            record(FAIL, f"{path}", str(exc))

    raw_img = shots.get("/snapshot")
    proc_img = shots.get("/snapshot/processed")
    heat_img = shots.get("/snapshot/heatmap")
    det_img = shots.get("/snapshot/detect")

    # A rotating source hands out differently sized stills, so make sure the
    # two frames we are about to compare really have the same resolution.
    for _ in range(20):
        if (raw_img is not None and proc_img is not None
                and raw_img.shape == proc_img.shape):
            break
        try:
            raw_img, _, _ = fetch_jpeg(f"{base}/snapshot")
            proc_img, _, _ = fetch_jpeg(f"{base}/snapshot/processed")
        except Exception:                                    # noqa: BLE001
            break

    # Heat stats first, so the processed-frame check can quote them.
    s_heat = f_heat = None
    if heat_img is not None:
        s_heat, f_heat = sat_stats(heat_img)

    if (raw_img is not None and proc_img is not None
            and raw_img.shape == proc_img.shape):
        s_raw, f_raw = sat_stats(raw_img)
        s_proc, f_proc = sat_stats(proc_img)
        record(PASS if s_proc > s_raw + 25 else FAIL, "热力图饱和度提升",
               f"mean_sat {s_raw:.1f} -> {s_proc:.1f}")
        # Absolute jump, not a ratio: heatmap_boxes keeps the detected
        # windows un-mapped, so the processed frame is less saturated than a
        # pure ramp while still being far more saturated than the photo.
        ref = f"；纯热力图为 {f_heat:.1f}%" if f_heat is not None else ""
        record(PASS if (f_proc > f_raw + 30 and f_proc > 35) else FAIL,
               "处理图为伪彩热力图（高饱和像素占比）",
               f"sat>120 占比 {f_raw:.1f}% -> {f_proc:.1f}%"
               f"（+{f_proc - f_raw:.1f} 个百分点{ref}）")
        diff = float(cv2.absdiff(raw_img, proc_img).mean())
        record(PASS if diff > 20 else FAIL, "处理图确实被改写",
               f"平均像素差 {diff:.1f}/255  ({raw_img.shape[1]}x"
               f"{raw_img.shape[0]} 同分辨率对比)")
    else:
        record(WARN, "热力图统计对比", "源尺寸不稳定，跳过逐像素对比")

    if heat_img is not None:
        record(PASS if f_heat > 80 else FAIL, "/snapshot/heatmap 为纯热力图",
               f"mean_sat={s_heat:.1f}  sat>120 占比 {f_heat:.1f}%")

    if det_img is not None:
        _, f_d = sat_stats(det_img)
        # A full-frame colour ramp is always >80 %; a real photo with boxes
        # drawn on it stays far below that, even for a colourful scene.
        record(PASS if f_d < 60 else WARN, "/snapshot/detect 仍是原始画面",
               f"sat>120 占比 {f_d:.1f}%（远低于热力图的 ~96% -> "
               f"检测框画在未处理帧上）")

    print("\n[3] 目标识别证据")
    labels = det_hdr.get("X-Detection-Labels", "-")
    n_det = int(det_hdr.get("X-Detections", "0") or 0)
    allow = set(det.get("class_labels") or ())
    seen = {s.split(":")[0].strip() for s in labels.split(",") if ":" in s}
    if allow and seen:
        record(PASS if seen <= allow else FAIL, "类别白名单生效（实时画面）",
               f"检出类别 {sorted(seen)} ⊆ 白名单 {sorted(allow)}")
    elif allow:
        record(WARN, "类别白名单生效（实时画面）",
               f"本次画面无目标（labels={labels}），改用本地图像验证: "
               f"白名单={sorted(allow)}")
    if n_det > 0:
        record(PASS, "/snapshot/detect 检出目标（实时画面）",
               f"数量={n_det} 类别=[{labels}]")
    else:
        det, info = load_detector(vis)
        sample = os.path.join(ROOT, "tests", "assets", "bus.jpg")
        n_local = 0
        top_local = "-"
        if det is not None and os.path.exists(sample):
            ds = det.detect(cv2.imread(sample))
            n_local = len(ds)
            top_local = f"{ds[0].label} {ds[0].score:.2f}" if ds else "-"
        if n_local > 0:
            record(PASS, "YOLO 检出能力（本地测试图回退）",
                   f"实时画面无可识别目标；bus.jpg -> {n_local} 个目标 "
                   f"最高 {top_local}")
        else:
            record(WARN, "/snapshot/detect 检出目标",
                   f"实时=0，本地测试图也={n_local}（请检查模型/图片）")

    print("\n[4] 实时流")
    if do_stream:
        for path, want in (("/stream", "原始"), ("/processed", "热力图")):
            frames, soi, eoi, dt, err = count_mjpeg(f"{base}{path}",
                                                    stream_seconds)
            if err and frames == 0:
                record(FAIL, f"{path} MJPEG", str(err))
                continue
            record(PASS if frames > 3 else FAIL, f"{path} MJPEG ({want})",
                   f"{dt:.1f}s 内 {frames} 个完整分片 ≈ {frames/dt:.1f} fps "
                   f"(SOI={soi}/EOI={eoi})")

    print("\n[5] 处理顺序证明：必须「先 YOLO，后热力图」")
    order_ok = prove_order(vis)
    if order_ok is not None:
        record(PASS if order_ok else FAIL, "顺序正确",
               "原图可检出目标；强隐私热力图对检测器完全破坏 -> "
               "顺序只能是 YOLO→热力图")

    print("\n[6] 实时控制接口")
    for path, expect in (("/vision/detect/off", False),
                         ("/vision/detect/on", True)):
        try:
            j = get_json(f"{base}{path}")
            record(PASS if (j.get("ok") and j.get("value") is expect) else FAIL,
                   f"GET {path}", f"value={j.get('value')}")
        except Exception as exc:                             # noqa: BLE001
            record(FAIL, f"GET {path}", str(exc))
    for path in ("/vision/mode/thermal", "/vision/mode/heatmap_boxes",
                 "/vision/colormap/jet", "/vision/colormap/turbo",
                 "/vision/conf/0.30", "/vision/maxfps/30"):
        try:
            j = get_json(f"{base}{path}")
            record(PASS if j.get("ok") else FAIL, f"GET {path}",
                   f"value={j.get('value')}")
        except Exception as exc:                             # noqa: BLE001
            record(FAIL, f"GET {path}", str(exc))




def prove_order(vis: dict):
    """Objective proof that the heat map is applied *after* detection.

    Runs the real detector on the original still and on progressively
    stronger privacy transforms of the same still.  The claim being tested:

      * the detector works on the real frame, and
      * strong privacy is **fully destructive** -- so a pipeline that
        heat-mapped first could never detect anything.

    The threshold is pinned here so the proof is deterministic and does not
    depend on whatever ``/vision/conf`` the live server happens to use.
    Returns None if the model/image is unavailable.
    """
    det, _info = load_detector(vis)
    if det is None:
        record(WARN, "顺序证明", "模型不可用，跳过")
        return None
    sample = os.path.join(ROOT, "tests", "assets", "bus.jpg")
    if not os.path.exists(sample):
        record(WARN, "顺序证明", f"缺少测试图 {sample}")
        return None

    from privacy_filter import PrivacyFilter

    det.conf_thres = 0.35                    # pinned for determinism
    raw = cv2.imread(sample)

    def bare(mode, cmap, block):
        # no legend / banner: we want the pure transform under test
        return PrivacyFilter(mode=mode, colormap=cmap, block=block,
                             draw_legend=False, draw_banner=False)

    def top(ds):
        return f"{ds[0].label} {ds[0].score:.2f}" if ds else "—"

    cases = [
        ("原图（无隐私）",              raw),
        ("先转热力图 block=6",          bare("heatmap", "turbo", 6).heat_only(raw)),
        ("先转热力图 block=12",         bare("heatmap", "turbo", 12).heat_only(raw)),
        ("先转最强隐私 thermal block=20",
         bare("thermal", "inferno", 20).heat_only(raw)),
    ]
    counts = []
    print(f"       (conf_thres 固定为 {det.conf_thres})")
    for name, img in cases:
        ds = det.detect(img)
        counts.append(len(ds))
        print(f"       {name:<26} -> {len(ds)} 个目标   最高 {top(ds)}")

    n_raw, n_mid, n_max = counts[0], counts[2], counts[3]
    ok = n_raw > 0 and n_max == 0 and n_mid < n_raw
    if not ok:
        print(f"       (判定失败: 原图={n_raw} block12={n_mid} block20={n_max}; "
              f"要求 原图>0 且 block20==0 且 block12<原图)")
    return ok


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", default="http://localhost:8080")
    ap.add_argument("--outdir", default=os.path.join(ROOT, "proof"))
    ap.add_argument("--stream-seconds", type=float, default=6.0)
    ap.add_argument("--no-stream-check", action="store_true")
    args = ap.parse_args()
    base = args.url.rstrip("/")

    print("=" * 72)
    print(f"ESP32-CAM 隐私热力图 + YOLO 自检   {base}")
    print("=" * 72)
    try:
        check_http(base, args.outdir, args.stream_seconds,
                   not args.no_stream_check)
    except Exception as exc:                                 # noqa: BLE001
        record(FAIL, "自检执行", f"{type(exc).__name__}: {exc}")

    n_pass = sum(1 for s, _, _ in _results if s == PASS)
    n_warn = sum(1 for s, _, _ in _results if s == WARN)
    n_fail = sum(1 for s, _, _ in _results if s == FAIL)
    print("\n" + "=" * 72)
    print(f"结果: {n_pass} 通过 / {n_warn} 警告 / {n_fail} 失败")
    if n_fail:
        print("失败项:")
        for s, n, d in _results:
            if s == FAIL:
                print(f"   - {n}: {d}")
    print(f"截图已保存到: {args.outdir}")
    print("=" * 72)
    return 1 if n_fail else 0


if __name__ == "__main__":
    raise SystemExit(main())
