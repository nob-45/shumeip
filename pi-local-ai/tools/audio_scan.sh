#!/usr/bin/env bash
#
# audio_scan.sh -- enumerate every ALSA card and prove playback/capture works.
#
#   ./tools/audio_scan.sh            # tone on every card + mic probe, JSON report
#   ./tools/audio_scan.sh --no-tone  # only list devices
#
# Writes logs/audio_scan-<timestamp>.json and *.wav probes, and prints the
# --audio-device value the assistant should use.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="$ROOT/.venv/bin/python"
TS="$(date +%Y%m%d-%H%M%S)"
OUT="$ROOT/logs/audio_scan-$TS"
mkdir -p "$OUT"
TONE=1
[[ "${1:-}" == "--no-tone" ]] && TONE=0

echo "=================== ALSA cards ==================="
cat /proc/asound/cards
echo
echo "=================== playback (-l) ==================="
aplay -l
echo "=================== capture (-l) ==================="
arecord -l
echo

"$PY" - "$OUT/tone.wav" <<'PY'
import math, sys, wave
path = sys.argv[1]
rate, secs = 48000, 1.0
with wave.open(path, "wb") as wf:
    wf.setnchannels(2); wf.setsampwidth(2); wf.setframerate(rate)
    frames = bytearray()
    for i in range(int(rate * secs)):
        v = int(9000 * math.sin(2 * math.pi * 880 * i / rate))
        frames += v.to_bytes(2, "little", signed=True) * 2
    wf.writeframes(bytes(frames))
print("tone:", path)
PY

if [[ "$TONE" == "1" ]]; then
  echo "=================== playback probe (each card) ==================="
  for card in $(awk -F'[][]' '/^ ?[0-9]+ \[/{gsub(/^ +| +$/,"",$1); print $1}' /proc/asound/cards); do
    dev="plughw:$card,0"
    if timeout 20 aplay -q -D "$dev" "$OUT/tone.wav" 2>"$OUT/play-$card.err"; then
      echo "  ✅ $dev  播放成功（听得到 880Hz 提示音）"
      echo "$dev OK" >> "$OUT/playback.txt"
    else
      echo "  ❌ $dev  $(head -1 "$OUT/play-$card.err" 2>/dev/null)"
      echo "$dev FAIL $(head -1 "$OUT/play-$card.err" 2>/dev/null)" >> "$OUT/playback.txt"
    fi
  done

  echo "=================== capture probe (each card) ==================="
  for card in $(awk -F'[][]' '/^ ?[0-9]+ \[/{gsub(/^ +| +$/,"",$1); print $1}' /proc/asound/cards); do
    dev="plughw:$card,0"
    if timeout 15 arecord -D "$dev" -c2 -r48000 -f S32_LE -d 2 "$OUT/mic-$card.wav" \
         2>"$OUT/rec-$card.err"; then
      echo "  ✅ $dev  录音 2s 成功 -> mic-$card.wav"
      echo "$dev OK" >> "$OUT/capture.txt"
    else
      echo "  ❌ $dev  $(head -1 "$OUT/rec-$card.err" 2>/dev/null)"
      echo "$dev FAIL $(head -1 "$OUT/rec-$card.err" 2>/dev/null)" >> "$OUT/capture.txt"
    fi
  done
fi

echo "=================== analysis + recommendation ==================="
"$PY" - "$ROOT" "$OUT" <<'PY'
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from assistant.audio import list_alsa_cards, list_capture_devices, i2s_playback_devices
from assistant.mic import analyse

out = Path(sys.argv[2])
report = {
    "cards": list_alsa_cards(),
    "capture_devices": list_capture_devices(),
    "i2s_playback": i2s_playback_devices(),
    "playback": {}, "capture": {},
}
for name, folder in (("playback", "playback.txt"), ("capture", "capture.txt")):
    f = out / folder
    if f.exists():
        for line in f.read_text().splitlines():
            parts = line.split(None, 1)
            if parts:
                report[name][parts[0]] = parts[1] if len(parts) > 1 else "OK"
for wav in sorted(out.glob("mic-*.wav")):
    try:
        report["capture_analysis"] = report.get("capture_analysis", {})
        report["capture_analysis"][wav.name] = analyse(wav)
    except Exception as exc:
        report.setdefault("capture_analysis", {})[wav.name] = {"error": str(exc)}
(out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2))
print(json.dumps(report, ensure_ascii=False, indent=2))
print()
i2s = report["i2s_playback"]
if i2s:
    print(f"建议播放设备: --audio-device {i2s[0]}   (I2S 声卡已识别)")
else:
    print("没有识别到 I2S 声卡：overlay 未启用或未重启。")
    print("  1) sudo ./tools/enable_i2s.sh")
    print("  2) sudo reboot")
    print("  3) ./tools/audio_scan.sh    # 再来一次")
    if report["playback"]:
        print("  当前可用（回退）:", ", ".join(report["playback"]))
if not report["capture_devices"]:
    print("没有录音设备：麦克风同样要等 I2S overlay 生效（arecord -l 为空）。")
PY

echo
echo "报告: $OUT/report.json"
