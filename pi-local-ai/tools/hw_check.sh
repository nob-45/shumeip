#!/usr/bin/env bash
#
# hw_check.sh -- one command to verify the real hardware after wiring + reboot.
#
#   ./tools/hw_check.sh
#
# It runs, in order:
#   1. config.txt + `aplay -l` / `arecord -l` (did the I2S card appear?)
#   2. tools/audio_scan.sh        (tone on every card, capture probe, analysis)
#   3. tools/mic_test.py          (record 5 s, analyse the INMP441, play back)
#   4. tools/dht_scan.py          (full 40-bit frames on the likely pins)
#   5. tools/selftest.py --only F (I2S/mic/DHT11/real-alarm/end-to-end)
#
# Everything is also written to logs/hw_check-<timestamp>/hw_check.log.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="$ROOT/.venv/bin/python"
OUT="$ROOT/logs/hw_check-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$OUT"
CFG=/boot/firmware/config.txt
[[ -f "$CFG" ]] || CFG=/boot/config.txt

{
  echo "############ 1/5 config.txt + ALSA 设备 ############"
  grep -nE 'dtparam=i2s|googlevoicehat' "$CFG" || echo "（config.txt 里没有 i2s 行）"
  echo "--- aplay -l";   aplay -l
  echo "--- arecord -l"; arecord -l

  echo
  echo "############ 2/5 播放/录音探测 ############"
  "$ROOT/tools/audio_scan.sh" | tail -45

  echo
  echo "############ 3/5 麦克风录音 + 分析 ############"
  "$PY" "$ROOT/tools/mic_test.py" --seconds 5 --play
  echo "mic_test rc=$?"

  echo
  echo "############ 4/5 DHT11 引脚扫描（完整帧） ############"
  "$PY" "$ROOT/tools/dht_scan.py" --pins 4,17,27,22,6,16,5
  echo "dht_scan rc=$?"

  echo
  echo "############ 5/5 自检硬件阶段 ############"
  "$PY" -u "$ROOT/tools/selftest.py" --only F
  echo "selftest rc=$?"
} 2>&1 | tee "$OUT/hw_check.log"

echo
echo "完整日志: $OUT/hw_check.log"
