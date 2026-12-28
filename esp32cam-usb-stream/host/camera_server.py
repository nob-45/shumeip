#!/usr/bin/env python3
"""
camera_server.py -- local web viewer for the ESP32-CAM USB-serial stream,
now with privacy heat-mapping and YOLOv8n object detection.

Endpoints
---------
    http://localhost:8080/                     control page (2 live views)
    http://localhost:8080/stream               raw MJPEG (unchanged)
    http://localhost:8080/processed            privacy heat map + boxes MJPEG
    http://localhost:8080/snapshot             one raw JPEG
    http://localhost:8080/snapshot/processed   one heat-map JPEG
    http://localhost:8080/snapshot/heatmap     heat map without carve-outs
    http://localhost:8080/snapshot/detect      raw frame + boxes (fresh YOLO)
    http://localhost:8080/status               JSON stats (serial + vision)
    http://localhost:8080/vision               JSON vision settings/detections

    /vision/mode/<mode>        heatmap|heatmap_boxes|heatmap_clear|thermal|
                               pixelate|blur|off
    /vision/colormap/<name>    turbo|jet|rainbow|inferno|magma|hot|bone|...
    /vision/boxrender/<name>   blur|clear|heat|black
    /vision/detect/<on|off>    enable/disable the detector
    /vision/conf/<0.05-0.95>   confidence threshold
    /vision/interval/<sec>     minimum seconds between two inference runs
    /vision/boxttl/<sec>       how long a cached detection set stays drawn
                               0 = keep it until the next run
    /vision/maxfps/<fps>       cap the processed stream (0 = unlimited)
    /cmd/<c>                   firmware command
                               (start|stop|single|next_size|reset)

Processing order is always **YOLO on the original frame first**, then the
privacy heat map -- see ``host/vision_pipeline.py``.

Run::

    # normal operation (serial camera, heat map + detection)
    python3 camera_server.py --baud 921600 --http-port 8080

    # replay a folder of still images through the very same pipeline
    python3 camera_server.py --source image:tests/assets
"""
from __future__ import annotations

import argparse
import io
import logging
import os
import sys
import time
from typing import List, Optional

from flask import Flask, Response, jsonify, render_template_string

from esp32cam_link import (
    CMD_NEXT_SIZE,
    CMD_RESET,
    CMD_SINGLE,
    CMD_START,
    CMD_STOP,
    Esp32CamLink,
    candidate_ports,
    find_port,
)
from privacy_filter import BOX_RENDERS, COLORMAPS, MODES, PrivacyFilter
from vision_pipeline import (
    FileFrameSource,
    InferenceUnavailable,
    VisionPipeline,
    encode_jpeg,
)
from yolo_detector import COCO_NAMES

BOUNDARY = b"esp32camframe"

app = Flask(__name__)
link = None                          # Esp32CamLink, or None in file-replay mode
file_source = None                   # FileFrameSource, or None in serial mode
vision: VisionPipeline = None        # type: ignore[assignment]
logging.getLogger("werkzeug").setLevel(logging.WARNING)


def _source():
    """The active frame source: the serial link or the file replayer."""
    return link if link is not None else file_source


def _port_label() -> str:
    if link is not None:
        return link.port or "?"
    if file_source is not None:
        n = len(getattr(file_source, "paths", []) or [])
        return f"file-replay ({n} images)"
    return "?"

COMMANDS = {
    "start": CMD_START,
    "stop": CMD_STOP,
    "single": CMD_SINGLE,
    "next_size": CMD_NEXT_SIZE,
    "reset": CMD_RESET,
}


def _part(jpeg: bytes) -> bytes:
    return (b"--" + BOUNDARY + b"\r\n"
            b"Content-Type: image/jpeg\r\n"
            b"Content-Length: " + str(len(jpeg)).encode() + b"\r\n\r\n"
            + jpeg + b"\r\n")


def mjpeg_generator(source):
    """Yield ``multipart/x-mixed-replace`` parts, one per new raw JPEG frame.

    ``source`` is the ESP32 serial link or a file replayer -- both expose
    ``latest()`` and ``wait_frame()``.
    """
    seq, _ = source.latest()
    while True:
        got = source.wait_frame(seq, timeout=5.0)
        if got is None:
            # No new frame (device offline). Keep the socket alive; the
            # browser keeps displaying the last image it received.
            continue
        seq, jpeg = got
        yield _part(jpeg)


def processed_mjpeg_generator():
    """Yield the heat-mapped / annotated frames produced by the vision worker."""
    last = 0
    while True:
        got = vision.render.slot.wait_newer(last, timeout=5.0)
        if got is None:
            continue
        last, frame = got
        if frame is None or not getattr(frame, "jpeg", None):
            continue
        yield _part(frame.jpeg)


VISION_OFF = "vision pipeline disabled (started with --no-vision)"


def _stream_response(generator):
    return Response(
        generator,
        mimetype="multipart/x-mixed-replace; boundary=" + BOUNDARY.decode(),
        headers={"Cache-Control": "no-store, no-cache, must-revalidate",
                 "Pragma": "no-cache",
                 "X-Accel-Buffering": "no"},
    )


def _jpeg_response(jpeg: bytes, frameseq=None, extra=None):
    headers = {"Cache-Control": "no-store"}
    if frameseq is not None:
        headers["X-Frame-Index"] = str(frameseq)
    if extra:
        headers.update(extra)
    return Response(jpeg, mimetype="image/jpeg", headers=headers)


@app.route("/")
def index():
    return render_template_string(
        PAGE, port=_port_label(), modes=MODES, colormaps=list(COLORMAPS),
        boxrenders=BOX_RENDERS)


@app.route("/stream")
def stream():
    return _stream_response(mjpeg_generator(_source()))


@app.route("/processed")
def processed():
    """The privacy heat map with YOLO boxes -- the new default view."""
    if vision is None:
        return Response(VISION_OFF, status=503, mimetype="text/plain")
    return _stream_response(processed_mjpeg_generator())


@app.route("/snapshot")
@app.route("/snapshot/raw")
def snapshot():
    """Return the newest frame, proving the JPEG really decodes server-side."""
    src = _source()
    seq, jpeg = src.latest()
    if jpeg is None:
        return Response("no frame yet", status=503, mimetype="text/plain")
    try:
        # Round-trip through Pillow: a real decode -> encode of the payload.
        from PIL import Image
        with Image.open(io.BytesIO(jpeg)) as img:
            buf = io.BytesIO()
            img.convert("RGB").save(buf, format="JPEG", quality=90)
        jpeg = buf.getvalue()
    except Exception:                                    # noqa: BLE001
        pass
    return _jpeg_response(jpeg, seq, {"X-Frame-Bytes": str(len(jpeg))})


def parse_classes(spec) -> Optional[List[int]]:
    """``"0"`` -> ``[0]``, ``"0,5"``/``"person,bus"`` -> ids, ``"all"`` -> None.

    Person-only (``--classes 0``, the default) is not just a visual filter: the
    score matrix is restricted before NMS, so the 80-class COCO head is never
    scanned class by class.  See ``yolo_detector.YoloDetector.postprocess``.
    """
    text = str(spec if spec is not None else "").strip().lower()
    if text in ("", "all", "*", "none", "any"):
        return None
    ids: List[int] = []
    for part in text.replace(" ", "").split(","):
        if not part:
            continue
        if part.lstrip("-").isdigit():
            ids.append(int(part))
        elif part in COCO_NAMES:
            ids.append(COCO_NAMES.index(part))
        else:
            raise SystemExit(f"[web] 错误: 未知类别 {part!r}"
                             f"（用 id 0-{len(COCO_NAMES) - 1} 或英文类名）")
    return ids or None


def _vision_snapshot(kind: str):
    """Render one processed frame on demand and report what was detected."""
    if vision is None:
        return Response(VISION_OFF, status=503, mimetype="text/plain")
    try:
        img, dets = vision.snapshot(kind=kind, fresh=True)
    except InferenceUnavailable as exc:
        # The detector lives in its own process: answer "unavailable" instead
        # of an empty detection list that would look like a clean frame.
        return Response(f"yolo unavailable: {exc}", status=503,
                        mimetype="text/plain")
    if img is None:
        return Response("no frame yet", status=503, mimetype="text/plain")
    labels = ",".join(f"{d.label}:{d.score:.2f}" for d in dets)
    seq, _ = _source().latest()
    return _jpeg_response(encode_jpeg(img, 90), seq, {
        "X-Snapshot-Kind": kind,
        "X-Detections": str(len(dets)),
        "X-Detection-Labels": labels or "-",
    })


@app.route("/snapshot/processed")
def snapshot_processed():
    """Heat map + detection boxes, rendered with a fresh YOLO pass."""
    return _vision_snapshot("processed")


@app.route("/snapshot/heatmap")
def snapshot_heatmap():
    """Pure privacy heat map, without the detection carve-outs."""
    return _vision_snapshot("heatmap")


@app.route("/snapshot/detect")
def snapshot_detect():
    """Original frame plus YOLO boxes -- proof the detector sees the scene."""
    return _vision_snapshot("detect")


@app.route("/status")
def status():
    if link is not None:
        st = link.stats.as_dict()
        st["port"] = link.port
        st["baud"] = link.baud
        st["mode"] = "serial"
    else:
        st = dict(file_source.stats.as_dict()) if file_source else {"frames": 0}
        st["port"] = _port_label()
        st["baud"] = None
        st["connected"] = bool(file_source and file_source.stats.frames)
        st["mode"] = "file-replay"
    st["framesizes"] = ["QVGA 320x240", "HVGA 480x320", "VGA 640x480",
                        "CIF 400x296", "QQVGA 160x120"]
    st["vision"] = vision.stats() if vision is not None else None
    return jsonify(st)


@app.route("/vision")
def vision_state():
    """Everything about the vision stage: settings, timings, last detections."""
    if vision is None:
        return jsonify(enabled=False, error="vision pipeline not started"), 503
    return jsonify(vision.stats())


@app.route("/vision/<key>/<value>")
def vision_set(key: str, value: str):
    """Live-tune the pipeline without restarting the stream."""
    if vision is None:
        return jsonify(ok=False, error="vision pipeline not started"), 503
    try:
        if key == "mode":
            if value not in MODES:
                return jsonify(ok=False, error=f"mode must be one of {list(MODES)}"), 400
            applied = vision.set_mode(value)
        elif key == "colormap":
            applied = vision.set_colormap(value)
        elif key == "boxrender":
            if value not in BOX_RENDERS:
                return jsonify(ok=False,
                               error=f"boxrender must be one of {list(BOX_RENDERS)}"), 400
            applied = vision.set_box_render(value)
        elif key == "detect":
            applied = vision.set_detect_enabled(value.lower() in ("1", "on", "true", "yes"))
        elif key == "conf":
            applied = vision.set_confidence(float(value))
        elif key == "interval":
            applied = vision.set_detect_interval(float(value))
        elif key == "boxttl":
            applied = vision.set_box_ttl(float(value))
        elif key == "maxfps":
            applied = vision.set_max_fps(float(value))
        elif key == "quality":
            applied = vision.set_quality(int(float(value)))
        elif key == "render":
            applied = vision.set_render_enabled(
                value.lower() in ("1", "on", "true", "yes"))
        elif key == "detect_enabled":
            applied = vision.set_detect_enabled(
                value.lower() in ("1", "on", "true", "yes"))
        else:
            return jsonify(ok=False, error=f"unknown key {key!r}",
                           known=["mode", "colormap", "boxrender", "detect",
                                  "conf", "interval", "boxttl", "maxfps",
                                  "quality", "render", "detect_enabled"]), 400
    except (ValueError, TypeError) as exc:
        return jsonify(ok=False, error=str(exc)), 400
    return jsonify(ok=True, key=key, value=applied, settings=vision.stats())


@app.route("/cmd/<name>")
def command(name: str):
    cmd = COMMANDS.get(name)
    if cmd is None:
        return jsonify(ok=False, error=f"unknown command {name!r}",
                       known=sorted(COMMANDS)), 400
    if link is None:
        return jsonify(ok=False, error="no serial link in file-replay mode"), 503
    try:
        link.send(cmd)
    except Exception as exc:                            # noqa: BLE001
        return jsonify(ok=False, error=str(exc)), 503
    return jsonify(ok=True, sent=name)


PAGE = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>ESP32-CAM · 隐私热力图 + YOLO 目标识别</title>
<style>
  :root { color-scheme: dark; }
  body { margin:0; background:#12151b; color:#e6e9ef;
         font-family:system-ui,"Noto Sans CJK SC",sans-serif; }
  .wrap { max-width:1400px; margin:0 auto; padding:18px; }
  h1 { font-size:18px; font-weight:600; margin:0 0 12px; }
  .bar { display:flex; align-items:center; gap:8px; font-size:13px;
         color:#9aa4b2; margin-bottom:10px; flex-wrap:wrap; }
  .dot { width:10px; height:10px; border-radius:50%; background:#b04; }
  .dot.on { background:#2ecc71; box-shadow:0 0 8px #2ecc71; }
  .grid { display:grid; grid-template-columns:1fr 1fr; gap:12px; }
  @media (max-width:900px) { .grid { grid-template-columns:1fr; } }
  .cap { font-size:12px; color:#9aa4b2; margin:0 0 6px; }
  .tag { background:#1d232e; border:1px solid #333c4d; border-radius:4px;
         padding:1px 6px; font-size:11px; color:#7fd1a0; }
  .stage { background:#000; border:1px solid #262b36; border-radius:8px;
           overflow:hidden; display:flex; justify-content:center; }
  .stage img { width:100%; display:block; }
  .panel { border:1px solid #262b36; border-radius:8px; background:#161a21;
           padding:10px 12px; margin:12px 0; }
  .row { display:flex; gap:10px; flex-wrap:wrap; align-items:center;
         margin:6px 0; font-size:13px; }
  .row label { color:#9aa4b2; }
  input[type=range] { width:150px; }
  button, .lnk, select { background:#232a36; color:#e6e9ef;
                 border:1px solid #333c4d; border-radius:6px;
                 padding:6px 11px; font-size:13px; cursor:pointer;
                 text-decoration:none; }
  button:hover, .lnk:hover, select:hover { background:#2c3543; }
  pre { background:#0e1116; border:1px solid #262b36; border-radius:6px;
        padding:10px; font-size:12px; max-height:170px; overflow:auto;
        white-space:pre-wrap; color:#8fd3a0; }
</style>
</head>
<body>
<div class="wrap">
  <h1>ESP32-CAM（OV3660）· USB 串口 · 隐私热力图 + YOLOv8n 目标识别</h1>
  <div class="bar">
    <span id="dot" class="dot"></span>
    <span id="info">连接中…（{{ port }}）</span>
  </div>

  <div class="grid">
    <div>
      <div class="cap">① 原始画面 <span class="tag">/stream</span></div>
      <div class="stage"><img id="raw" src="/stream" alt="raw"></div>
    </div>
    <div>
      <div class="cap">② 隐私热力图 + 检测框 <span class="tag">/processed</span></div>
      <div class="stage"><img id="proc" src="/processed" alt="processed"></div>
    </div>
  </div>

  <div class="panel">
    <div class="row">
      <label>隐私模式</label>
      <select id="mode" onchange="vset('mode', this.value)">
        {% for m in modes %}<option value="{{ m }}">{{ m }}</option>{% endfor %}
      </select>
      <label>配色</label>
      <select id="colormap" onchange="vset('colormap', this.value)">
        {% for c in colormaps %}<option value="{{ c }}">{{ c }}</option>{% endfor %}
      </select>
      <label>检测框内</label>
      <select id="boxrender" onchange="vset('boxrender', this.value)">
        {% for b in boxrenders %}<option value="{{ b }}">{{ b }}</option>{% endfor %}
      </select>
    </div>
    <div class="row">
      <label>置信度阈值 <b id="confv">0.35</b></label>
      <input type="range" id="conf" min="0.05" max="0.90" step="0.05" value="0.35">
      <label>推理间隔 <b id="intervalv">1.00</b> s</label>
      <input type="range" id="interval" min="0" max="3" step="0.05" value="1"
             title="两次 YOLO 推理之间的间隔；YOLO 只是后台采样，热力图不依赖它">
      <label>输出上限 <b id="maxfpsv">0</b> fps（0 = 不限）</label>
      <input type="range" id="maxfps" min="0" max="30" step="1" value="0"
             title="0 = 不限速。别设成接近链路速率的值（如 20）：串口帧到达是突发式的，这个闸门会丢掉每两帧中的一帧，右窗只剩一半帧率">
    </div>
    <div class="row">
      <button onclick="vset('detect','on')">开启目标检测</button>
      <button onclick="vset('detect','off')">关闭目标检测</button>
      <button onclick="vset('render','on')">开启热力图</button>
      <button onclick="vset('render','off')">关闭热力图</button>
    </div>
    <div class="row">
      <button onclick="cmd('start')">开始推流</button>
      <button onclick="cmd('stop')">暂停</button>
      <button onclick="cmd('single')">拍单帧</button>
      <button onclick="cmd('next_size')">切换分辨率</button>
      <button onclick="cmd('reset')">重启摄像头</button>
      <a class="lnk" href="/snapshot" target="_blank">原图</a>
      <a class="lnk" href="/snapshot/processed" target="_blank">热力图</a>
      <a class="lnk" href="/snapshot/detect" target="_blank">检测框</a>
      <a class="lnk" href="/vision" target="_blank">JSON 状态</a>
    </div>
  </div>

  <pre id="log">等待第一帧…</pre>
  <pre id="det">等待检测结果…</pre>
</div>
<script>
const $ = id => document.getElementById(id);
const NL = String.fromCharCode(10);

async function vset(k, v){
  try{
    const r = await fetch('/vision/' + k + '/' + v, {cache:'no-store'});
    const j = await r.json();
    if (!j.ok) console.warn('vision set failed', j);
  }catch(e){ console.warn(e); }
  setTimeout(tick, 350);
}

function bindRange(id, key, digits){
  const el = $(id), out = $(id + 'v');
  const show = () => { out.textContent = Number(el.value).toFixed(digits); };
  el.addEventListener('input', show);
  el.addEventListener('change', () => { show(); vset(key, el.value); });
  show();
}

async function tick(){
  try{
    const s = await (await fetch('/status', {cache:'no-store'})).json();
    const v = s.vision || {};
    const live = s.connected && s.age !== null && s.age < 3;
    $('dot').className = 'dot' + (live ? ' on' : '');

    let t = (s.mode === 'serial') ? (s.port + ' @ ' + s.baud + ' baud') : s.port;
    if (s.last_width) t += ' · ' + s.last_width + 'x' + s.last_height;
    if (s.last_size)  t += ' · ' + (s.last_size/1024).toFixed(1) + ' kB';
    t += ' · 串口 ' + s.fps + ' fps · 累计 ' + s.frames + ' 帧 / 坏帧 ' + s.bad_frames;
    $('info').textContent = t;

    const rd = v.render || {}, inf = v.inference || {}, det = v.detector || {};
    const L = [];
    L.push('处理输出  : ' + (rd.fps|0) + ' fps · 平均 ' + (rd.avg_ms|0) + ' ms/帧'
           + '   [解码 ' + (rd.decode_ms||0) + ' + 检测 ' + (rd.detect_ms||0)
           + ' + 热力图 ' + (rd.privacy_ms||0) + ' + 编码 ' + (rd.encode_ms||0) + ' ms]');
    L.push('YOLO 推理 : ' + (inf.fps||0) + ' fps · 平均 ' + (inf.avg_ms||0) + ' ms/帧'
           + ' (最快 ' + (inf.min_ms||0) + ' / 最慢 ' + (inf.max_ms||0) + ')'
           + ' · 累计 ' + (inf.runs||0) + ' 次 / 检出 ' + (inf.total_detections||0) + ' 个');
    if (inf.pid) L.push('进程隔离  : YOLO pid ' + inf.pid + ' · Web pid ' + inf.parent_pid
           + ' · ' + (inf.isolation||'-') + ' · ' + (inf.ready ? '已就绪' : '加载中')
           + ' · nice ' + (inf.cpu_priority||'-')
           + (inf.restarts ? (' · 已重启 ' + inf.restarts) : '')
           + (inf.last_error ? (' · ' + inf.last_error) : ''));
    L.push('当前配置  : 模式 ' + (v.mode||'-') + ' · 配色 ' + (v.colormap||'-')
           + ' · 框内 ' + (v.box_render||'-')
           + ' · 检测 ' + (v.detect_enabled ? '开' : '关')
           + ' (' + (v.detect_style||'-') + ')'
           + ' · 类别 ' + (det.class_filter||'-')
           + ' · 模型 ' + (det.input_size||'-') + ' @ ' + (det.backend||'-'));
    L.push('处理顺序  : ' + (v.order||'-'));
    if (s.banner) L.push('固件日志  : ' + s.banner);
    if (s.last_error) L.push('[串口错误] ' + s.last_error);
    $('log').textContent = L.join(NL);

    const ds = v.detections || [];
    $('det').textContent = ds.length
      ? ds.map(d => '  ' + d.label + '  ' + Number(d.score).toFixed(2)
                    + '  [' + d.x1 + ', ' + d.y1 + ', ' + d.x2 + ', ' + d.y2 + ']')
          .join(NL)
      : '  （当前帧未检出目标）';
  }catch(e){
    $('info').textContent = '状态获取失败: ' + e;
  }
}

async function cmd(n){
  try{ await fetch('/cmd/' + n); }catch(e){}
  setTimeout(tick, 400);
}

bindRange('conf', 'conf', 2);
bindRange('interval', 'interval', 2);
bindRange('maxfps', 'maxfps', 0);
setInterval(tick, 1000); tick();
</script>
</body>
</html>
"""


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    # ---- transport / HTTP -------------------------------------------------
    ap.add_argument("--port", default=None,
                    help="serial port, default: auto-detect /dev/ttyUSB0")
    ap.add_argument("--baud", type=int, default=921600)
    ap.add_argument("--http-port", type=int, default=8080)
    ap.add_argument("--bind", default="0.0.0.0")
    ap.add_argument("--no-decode", action="store_true",
                    help="skip the Pillow decode step (lower CPU)")
    ap.add_argument("--list-ports", action="store_true")
    ap.add_argument("--source", default="serial",
                    help="serial (default) | image:<file> | dir:<folder> -- "
                         "the file modes replay stills through the real pipeline")
    ap.add_argument("--source-fps", type=float, default=12.0,
                    help="playback rate for image/dir sources")

    # ---- vision ----------------------------------------------------------
    ap.add_argument("--no-vision", action="store_true",
                    help="disable the heat-map / detection pipeline entirely")
    ap.add_argument("--no-detect", action="store_true",
                    help="heat map only, do not load YOLO")
    ap.add_argument("--model", default=None,
                    help="ONNX model; default models/yolov8n-<imgsz>.onnx")
    ap.add_argument("--imgsz", type=int, default=256,
                    help="detector input size (256 = 8 fps, 320 = 4.6 fps, "
                         "192 = 12.7 fps on a Pi 4)")
    ap.add_argument("--backend", default="onnxruntime",
                    choices=["onnxruntime", "opencv"])
    ap.add_argument("--yolo-threads", type=int, default=2,
                    help="ORT intra-op threads; 2 beats 4 on a Pi 4")
    ap.add_argument("--conf", type=float, default=0.35,
                    help="confidence threshold")
    ap.add_argument("--classes", default="0",
                    help="COCO class whitelist, comma separated ids or names. "
                         "Default '0' = person only, which is also the cheapest "
                         "because the filter runs before NMS; 'all' restores the "
                         "full 80-class head")
    ap.add_argument("--vision-sync", action="store_true",
                    help="strict per-frame order: every /processed frame waits "
                         "for the boxes of *that* frame (served by the same "
                         "YOLO child process; slower, still process-isolated). "
                         "Default is the async sampler")
    ap.add_argument("--detect-interval", type=float, default=1.0,
                    help="seconds between two inference runs (default 1.0). "
                         "YOLO is a background sampler: the heat-map stream is "
                         "never gated by it. 0 = run flat out, which "
                         "stalls /processed")
    ap.add_argument("--yolo-nice", type=int, default=10,
                    help="nice value for the whole YOLO child process (its ORT "
                         "worker pool inherits it), so the render thread always "
                         "wins the CPU (0 disables the de-prioritisation)")
    ap.add_argument("--detect-load-timeout", type=float, default=60.0,
                    help="how long to wait for the YOLO child process to report "
                         "a loaded model before starting anyway (the heat map "
                         "never waits for it)")
    ap.add_argument("--box-ttl", type=float, default=4.0,
                    help="drop cached boxes after this many seconds, so a "
                         "stalled detector cannot freeze a stale overlay "
                         "(0 = keep them until the next run)")
    ap.add_argument("--privacy-mode", default="heatmap_boxes",
                    choices=list(MODES))
    ap.add_argument("--colormap", default="turbo", choices=list(COLORMAPS))
    ap.add_argument("--box-render", default="blur", choices=list(BOX_RENDERS),
                    help="how the detected window is drawn")
    ap.add_argument("--block", type=int, default=6,
                    help="heat-map mosaic block size (bigger = more private)")
    ap.add_argument("--max-fps", type=float, default=0.0,
                    help="cap the /processed stream; 0 (default) = unlimited, "
                         "i.e. render as fast as frames arrive.  Do NOT set this "
                         "near the link rate: the gate is 'skip the frame if the "
                         "last render was < 1/max_fps ago', and a bursty 18 fps "
                         "serial link (p50 gap ~50 ms) then loses every second "
                         "frame -- max_fps=20 measured 9.8 fps on /processed "
                         "while max_fps=0 measured 18.6 fps")
    ap.add_argument("--jpeg-quality", type=int, default=80)
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)

    if args.list_ports:
        ports = candidate_ports()
        print("\n".join(ports) if ports else "no serial ports found")
        return 0

    global link, file_source, vision

    # ---------------------------------------------------------- frame source
    if args.source == "serial":
        link = Esp32CamLink(port=args.port, baud=args.baud,
                            decode=not args.no_decode)
        link.start()
    else:
        spec = args.source.split(":", 1)
        paths = FileFrameSource.expand(spec[1] if len(spec) > 1 else spec[0])
        if not paths:
            print(f"[web] 错误: --source {args.source!r} 未找到可用图片")
            return 2
        file_source = FileFrameSource(paths, fps=args.source_fps, loop=True)
        file_source.start()
        print(f"[web] 文件重放模式: {len(paths)} 张图片 @ {args.source_fps} fps")

    source = _source()

    # -------------------------------------------------------- vision stage
    if not args.no_vision:
        model = None
        if not args.no_detect:
            model = args.model or os.path.normpath(os.path.join(
                os.path.dirname(os.path.abspath(__file__)), "..", "models",
                f"yolov8n-{args.imgsz}.onnx"))
            if not os.path.exists(model):
                print(f"[web] 警告: 找不到模型 {model} -> 只做热力图")
                print(f"[web]       请先运行: host/export_yolov8n_onnx.py "
                      f"--imgsz {args.imgsz}")
                model = None

        privacy = PrivacyFilter(mode=args.privacy_mode, colormap=args.colormap,
                                box_render=args.box_render, block=args.block)
        # The model is *not* loaded here: the child process created inside
        # VisionPipeline() owns the ONNX session, so this process stays clean
        # (and the fork never clones a live thread pool).
        vision = VisionPipeline(
            source, model=model, privacy=privacy,
            imgsz=args.imgsz, conf_thres=args.conf, backend=args.backend,
            yolo_threads=args.yolo_threads, classes=parse_classes(args.classes),
            detect_enabled=not args.no_detect,
            detect_interval=args.detect_interval,
            detect_nice=args.yolo_nice,
            box_ttl=args.box_ttl,
            inline_detect=args.vision_sync,
            quality=args.jpeg_quality, max_fps=args.max_fps,
            ready_timeout=args.detect_load_timeout)
        vision.start()

        if model is not None:
            inf = vision.inference
            t0 = time.time()
            ok = vision.wait_ready(args.detect_load_timeout)
            det = (vision.inference.describe() or {}) if vision.inference else {}
            if ok:
                print(f"[web] YOLO   : {os.path.basename(model)} "
                      f"imgsz={det.get('input_size')} "
                      f"backend={det.get('backend')} "
                      f"threads={det.get('threads')} "
                      f"classes={det.get('class_filter')} "
                      f"(加载 {inf.stats.load_s:.1f}s)")
                print(f"[web] 进程隔离: YOLO 跑在独立进程 pid={inf.pid()}，"
                      f"Web/串口在 pid={os.getpid()} "
                      f"(nice +{args.yolo_nice}，CPU 记在各自的 /proc/<pid>)")
                print(f"[web] 推理节奏: 每 {args.detect_interval:g}s 一帧 "
                      f"| 框过期 {args.box_ttl:g}s "
                      f"| {'严格逐帧(同步)' if args.vision_sync else '异步采样'} "
                      f"-> 热力图不受推理拖累")
            else:
                print(f"[web] 警告: YOLO 子进程 {time.time() - t0:.1f}s 内未就绪 "
                      f"({inf.stats.last_error or '仍在加载'}) -> "
                      f"暂时只输出热力图")

    # ------------------------------------------------------------- announce
    base = f"http://localhost:{args.http_port}"
    print(f"[web] 控制页面    {base}/")
    print(f"[web] 原始流      {base}/stream")
    if vision is not None:
        print(f"[web] 热力图流    {base}/processed")
        print(f"[web] 快照        {base}/snapshot  |  /snapshot/processed"
              f"  |  /snapshot/detect")
    print(f"[web] 状态        {base}/status  |  {base}/vision")

    deadline = time.time() + 10.0
    while time.time() < deadline and getattr(source.stats, "frames", 0) == 0:
        time.sleep(0.25)
    if getattr(source.stats, "frames", 0):
        st = source.stats
        # LinkStats exposes last_width/last_height; FileFrameSource a (w, h).
        w, h = getattr(st, "last_width", 0), getattr(st, "last_height", 0)
        if not w:
            sz = getattr(st, "last_size", None)
            if isinstance(sz, tuple) and len(sz) == 2:
                w, h = sz
        print(f"[web] 已收到第一帧: {w}x{h}")
    else:
        print("[web] 警告: 10 秒内未收到图像帧，仍会启动服务（页面稍后自动恢复）")

    try:
        app.run(host=args.bind, port=args.http_port, threaded=True,
                debug=False, use_reloader=False)
    except KeyboardInterrupt:
        print("\n[web] 停止")
    finally:
        if vision is not None:
            vision.shutdown()
        if link is not None:
            link.shutdown()
        if file_source is not None:
            file_source.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
