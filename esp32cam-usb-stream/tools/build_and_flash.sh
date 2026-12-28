#!/usr/bin/env bash
#
# build_and_flash.sh -- compile and flash the ESP32-CAM serial-stream firmware.
#
#   ./tools/build_and_flash.sh                 # uses /dev/ttyUSB0
#   ./tools/build_and_flash.sh /dev/ttyUSB0    # explicit port
#   PORT=/dev/ttyUSB0 ./tools/build_and_flash.sh
#
# The CH340 adapter on this board is wired for auto-reset (RTS->EN,
# DTR->GPIO0), so no manual GPIO0-to-GND jumper is needed.
#
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PORT="${1:-${PORT:-/dev/ttyUSB0}}"
FQBN="${FQBN:-esp32:esp32:esp32cam}"
SKETCH="$ROOT/firmware/esp32cam_serial_stream"
CLI="${ARDUINO_CLI:-$ROOT/arduino-cli}"
PY="${PY:-$ROOT/.venv/bin/python}"

if [[ ! -x "$CLI" ]]; then
  echo "arduino-cli not found at $CLI (set ARDUINO_CLI=...)" >&2
  exit 1
fi

mkdir -p "$ROOT/build"

echo "==> [1/3] 编译  sketch=$SKETCH  fqbn=$FQBN"
"$CLI" compile --fqbn "$FQBN" --output-dir "$ROOT/build" "$SKETCH"

echo "==> [2/3] 烧录  端口=$PORT"
"$CLI" upload --fqbn "$FQBN" --port "$PORT" --input-dir "$ROOT/build" "$SKETCH"

echo "==> [3/3] 完成。串口自检："
echo "    $PY $ROOT/host/probe_serial.py -p $PORT -n 5"
