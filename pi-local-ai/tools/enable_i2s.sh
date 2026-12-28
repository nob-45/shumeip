#!/usr/bin/env bash
#
# enable_i2s.sh -- enable the I2S sound card for the MAX98357A amp + INMP441 mic.
#
#   sudo ./tools/enable_i2s.sh              # write config.txt, then reboot manually
#   sudo ./tools/enable_i2s.sh --reboot     # write config.txt and reboot now
#
# The googlevoicehat-soundcard overlay is exactly the pinout that is wired here:
#   BCLK=GPIO18 (Pin12), LRCLK=GPIO19 (Pin35), mic DIN=GPIO20 (Pin38),
#   speaker DOUT=GPIO21 (Pin40)  -- a stereo I2S codec on the bcm2835 I2S bus.
#
# This script needs root (it edits /boot/firmware/config.txt).  It is
# idempotent: running it twice does not duplicate the lines, and a timestamped
# backup is written before the first change.
set -euo pipefail

CONFIG=""
for cand in /boot/firmware/config.txt /boot/config.txt; do
  [[ -f "$cand" ]] && CONFIG="$cand" && break
done
[[ -n "$CONFIG" ]] || { echo "找不到 config.txt"; exit 1; }
REBOOT=0
[[ "${1:-}" == "--reboot" ]] && REBOOT=1

if [[ "$(id -u)" != "0" ]]; then
  echo "需要 root：sudo $0 $*"
  echo
  echo "它只会做两件事（可重复执行）："
  echo "  1) 在 $CONFIG 里确保有：dtparam=i2s=on"
  echo "  2) 加入：dtoverlay=googlevoicehat-soundcard"
  echo "  然后提示重启（重启后 arecord -l / aplay -l 才会出现新声卡）。"
  exit 2
fi

echo "配置文件: $CONFIG"
echo "--- 修改前相关行:"
grep -nE 'i2s|googlevoicehat|dtoverlay=audio' "$CONFIG" || true

BAK="$CONFIG.bak-$(date +%Y%m%d-%H%M%S)"
cp -a "$CONFIG" "$BAK"
echo "已备份: $BAK"

python3 - "$CONFIG" <<'PY'
import re, sys
from pathlib import Path
cfg = Path(sys.argv[1])
lines = cfg.read_text().splitlines()
BEGIN, END = "# >>> pi-local-ai I2S", "# <<< pi-local-ai I2S"
out, skipping = [], False
for line in lines:
    if line.strip() == BEGIN:
        skipping = True
        continue
    if line.strip() == END:
        skipping = False
        continue
    if skipping:
        continue
    # drop any previous (possibly commented) setting of these two keys
    if re.match(r"\s*#?\s*dtparam=i2s\s*=", line):
        continue
    if re.match(r"\s*#?\s*dtoverlay=googlevoicehat-soundcard", line):
        continue
    out.append(line)
out += ["", BEGIN,
        "# MAX98357A amp (DOUT=GPIO21) + INMP441 mic (DIN=GPIO20) on the bcm2835 I2S bus",
        "dtparam=i2s=on",
        "dtoverlay=googlevoicehat-soundcard",
        END, ""]
cfg.write_text("\n".join(out))
print("--- 修改后相关行:")
for i, line in enumerate(cfg.read_text().splitlines(), 1):
    if re.search(r"i2s|googlevoicehat", line):
        print(f"{i}: {line}")
PY

echo
echo "完成。I2S 声卡需要重启才会出现："
if [[ "$REBOOT" == "1" ]]; then
  echo "  现在重启（sudo reboot）…"
  sync
  systemctl reboot
else
  echo "  sudo reboot"
  echo "重启后运行：./tools/audio_scan.sh    # 确认卡号 + 播放/录音自检"
  echo "如需回滚：sudo cp $BAK $CONFIG && sudo reboot"
fi
