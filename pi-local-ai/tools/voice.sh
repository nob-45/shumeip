#!/usr/bin/env bash
# Trigger one voice turn in the background assistant (systemd user service).
#
#   ./tools/voice.sh          # record 4 s, ASR -> chat -> Piper
#   ./tools/voice.sh 6        # record 6 s
#
# The service must have been started with --control-fifo (install_service.sh
# does this) and creates /run/user/<uid>/pi-local-ai.fifo.
set -euo pipefail

FIFO="${PI_LOCAL_AI_FIFO:-${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/pi-local-ai.fifo}"
SECS="${1:-4}"

if [[ ! -p "$FIFO" ]]; then
  echo "找不到控制 FIFO: $FIFO"
  echo "后台助手是否在运行？"
  echo "  systemctl --user status pi-local-ai.service"
  echo "  ./tools/install_service.sh"
  exit 1
fi

if ! timeout 2 bash -c 'printf "voice %s\n" "$1" > "$2"' _ "$SECS" "$FIFO"; then
  echo "写入 FIFO 超时：后台助手可能未在监听（stale FIFO）。"
  echo "  systemctl --user start pi-local-ai.service"
  exit 1
fi
echo "已触发语音输入（${SECS}s）：请对着麦克风说话…"
echo "识别结果会写入 logs/run-*/events.jsonl（asr_result / voice_turn）。"
