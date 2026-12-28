#!/usr/bin/env bash
#
# start_server.sh -- start the local MJPEG web viewer in the background.
#
# The server now runs the privacy heat-map + YOLOv8n detection pipeline by
# default.  YOLO runs in its own child process (nice 10), and the detector only
# reports people unless you say otherwise.  Extra arguments are forwarded
# straight to camera_server.py, so you can tune anything, e.g.:
#
#   ./tools/start_server.sh 8080 /dev/ttyUSB0 --imgsz 192 --privacy-mode thermal
#   ./tools/start_server.sh 8081 /dev/ttyUSB0 --source dir:tests/assets --no-detect
#
# Disable the vision stage entirely (raw stream only, lowest CPU):
#   VISION=off ./tools/start_server.sh
#
# The three knobs that matter most for the new detector, also as env vars:
#   CLASSES=all ./tools/start_server.sh      # old behaviour: all 80 COCO classes
#   CLASSES=person,dog ./tools/start_server.sh
#   YOLO_NICE=0 ./tools/start_server.sh      # do not de-prioritise the child
#   DETECT_INTERVAL=0.5 ./tools/start_server.sh   # sample twice per second
#   VISION_SYNC=on ./tools/start_server.sh   # strict per-frame order
#   BOX_RENDER=black MAX_FPS=40 ./tools/start_server.sh
#
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HTTP_PORT="${1:-8080}"; shift || true
SERIAL_PORT="${1:-/dev/ttyUSB0}"; shift || true
LOG="${LOG:-/tmp/cam_server.log}"
PIDFILE="${PIDFILE:-/tmp/cam_server.pid}"
PY="${PY:-$ROOT/.venv/bin/python}"

EXTRA=("$@")
if [[ "${VISION:-on}" == "off" ]]; then
  EXTRA+=(--no-vision)
fi
# Optional pass-throughs.  Empty by default, so the built-in defaults stand:
# person-only whitelist, nice 10 for the YOLO child, one sample per second.
if [[ -n "${CLASSES:-}" ]]; then
  EXTRA+=(--classes "$CLASSES")           # 0 | all | person,dog | 0,5 ...
fi
if [[ -n "${YOLO_NICE:-}" ]]; then
  EXTRA+=(--yolo-nice "$YOLO_NICE")
fi
if [[ -n "${DETECT_INTERVAL:-}" ]]; then
  EXTRA+=(--detect-interval "$DETECT_INTERVAL")
fi
if [[ "${VISION_SYNC:-off}" == "on" ]]; then
  EXTRA+=(--vision-sync)
fi
if [[ -n "${BOX_RENDER:-}" ]]; then
  EXTRA+=(--box-render "$BOX_RENDER")
fi
if [[ -n "${MAX_FPS:-}" ]]; then
  EXTRA+=(--max-fps "$MAX_FPS")
fi

if [[ -f "$PIDFILE" ]] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
  echo "already running (pid $(cat "$PIDFILE")) on http://localhost:$HTTP_PORT/"
  exit 0
fi

nohup "$PY" "$ROOT/host/camera_server.py" \
      --port "$SERIAL_PORT" --http-port "$HTTP_PORT" \
      "${EXTRA[@]}" \
      > "$LOG" 2>&1 &
echo $! > "$PIDFILE"

sleep 6
echo "pid        : $(cat "$PIDFILE")"
echo "YOLO 子进程: $(pgrep -P "$(cat "$PIDFILE")" 2>/dev/null | tr '\n' ' ' || true)(独立进程, nice 10, 见 /vision)"
echo "检测类别   : ${CLASSES:-0（默认仅 person；CLASSES=all 恢复 80 类）}"
echo "日志       : $LOG"
grep -E '^\[web\]|^\[esp32\]|^\[link\]|^\[vision\]|^\[infer\]' "$LOG" || true
echo
echo "浏览器打开 : http://localhost:$HTTP_PORT/"
echo "原始流     : http://localhost:$HTTP_PORT/stream"
echo "热力图流   : http://localhost:$HTTP_PORT/processed"
echo "状态       : http://localhost:$HTTP_PORT/status"
echo "视觉状态   : http://localhost:$HTTP_PORT/vision"
echo "自检       : $PY $ROOT/host/vision_selftest.py --url http://localhost:$HTTP_PORT"

