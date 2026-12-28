#!/usr/bin/env bash
#
# run.sh -- start the local AI assistant (chat + sensor alarms).
#
#   ./tools/run.sh                       # interactive chat, real sensor if present
#   ./tools/run.sh --sim-profile hot     # force the alarm path for a demo
#   ./tools/run.sh --ask "现在几点"       # one-shot question, then exit
#   ./tools/run.sh --no-chat             # alarm-only mode
#   ./tools/run.sh --online              # 豆包云端对话（独占麦克风）
#
# Everything runs from the project venv; Ollama must be running
# (./tools/start_ollama.sh) and the model pulled once (./tools/pull_model.sh).
#
# --online 会临时停掉常驻的 pi-local-ai.service（它一直占着 voiceHAT 采集节点），
# 退出时自动重新启动；设 PI_LOCAL_AI_KEEP_SERVICE=1 可以跳过这两步。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="$ROOT/.venv/bin/python"

if [[ ! -x "$PY" ]]; then
  echo "找不到虚拟环境 $PY"
  echo "先执行: ./tools/install.sh"
  exit 1
fi

# Make the user-space Ollama install reachable without touching /usr/local.
if [[ -x "$ROOT/vendor/ollama/bin/ollama" ]]; then
  export PATH="$ROOT/vendor/ollama/bin:$PATH"
fi
export OLLAMA_MODELS="${OLLAMA_MODELS:-$ROOT/models/ollama}"
export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"

# Ollama is a user-space process (no systemd unit), so after a reboot it is down.
# Starting it here keeps "one command to run everything" true.
if ! curl -s --max-time 2 http://127.0.0.1:11434/api/version > /dev/null 2>&1; then
  echo "[run.sh] Ollama 未运行，先启动…"
  "$ROOT/tools/start_ollama.sh" || echo "[run.sh] 警告：Ollama 启动失败，文字对话不可用"
fi

# ---- --online 需要独占麦克风 --------------------------------------------------
# 常驻的告警服务会一直开着 voiceHAT 的采集 PCM；ALSA 的采集节点只给一个进程，
# 于是 PortAudio 把这张卡报成 max_input_channels=0，--online 只会失败并说
# "没有可用的 48 kHz 双向音频设备"。所以：跑之前停掉该 unit，退出时再拉起来。
UNIT="${PI_LOCAL_AI_UNIT:-pi-local-ai.service}"
SCOPE=""                 # "" = 系统管理器，"--user" = 用户管理器
RESTORE=0
ONLINE=0
for arg in "$@"; do
  [[ "$arg" == "--online" ]] && ONLINE=1
done

mic_busy() {
  local info
  for info in /proc/asound/card*/pcm*c/info; do
    [[ -r "$info" ]] || continue
    if grep -q '^subdevices_avail: 0' "$info" 2>/dev/null; then
      return 0
    fi
  done
  return 1
}

start_service_again() {
  [[ "$RESTORE" == 1 ]] || return 0
  RESTORE=0
  # shellcheck disable=SC2086
  if systemctl $SCOPE start "$UNIT" 2>/dev/null; then
    echo "[run.sh] 已重新启动常驻服务 $UNIT"
  else
    echo "[run.sh] 警告：$UNIT 恢复失败，请手动 systemctl $SCOPE start $UNIT"
  fi
}

if [[ "$ONLINE" == 1 && "${PI_LOCAL_AI_KEEP_SERVICE:-0}" != "1" ]]; then
  for scope in "" "--user"; do
    # shellcheck disable=SC2086
    if systemctl $scope is-active --quiet "$UNIT" 2>/dev/null; then
      SCOPE="$scope"
      RESTORE=1
      break
    fi
  done
  if [[ "$RESTORE" == 1 ]]; then
    echo "[run.sh] 暂停常驻服务 $UNIT${SCOPE:+（--user）}，让 --online 独占麦克风"
    trap start_service_again EXIT
    trap 'start_service_again; exit 130' INT TERM
    # shellcheck disable=SC2086
    systemctl $SCOPE stop "$UNIT" || true
    for _ in $(seq 1 50); do                     # 等 PCM 真正释放（≤5 s）
      mic_busy || break
      sleep 0.1
    done
  fi
fi

if [[ "$ONLINE" == 1 ]] && mic_busy; then
  echo "[run.sh] 警告：麦克风仍被占用，--online 可能打不开设备："
  "$PY" - "$ROOT" <<'PY' || true
import sys
sys.path.insert(0, sys.argv[1])
from assistant.duplex import capture_blockers
for line in capture_blockers():
    print(f"[run.sh]   {line}")
PY
fi

cd "$ROOT"
rc=0
"$PY" -u -m assistant.app "$@" || rc=$?
start_service_again
exit "$rc"
