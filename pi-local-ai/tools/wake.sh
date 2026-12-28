#!/usr/bin/env bash
# Wake-word control for the background assistant (systemd user service).
#
#   ./tools/wake.sh status      # state, words, triggers, CPU (also in logs/wake-state.json)
#   ./tools/wake.sh stop        # stop listening (wake_stop): saves CPU, mic released
#   ./tools/wake.sh start       # resume listening (wake_start)
#   ./tools/wake.sh trigger     # simulate a detection, run one voice turn
#   ./tools/wake.sh test foo.wav  # offline: would this WAV trigger? (no mic/service)
#
# The service must have been started with --control-fifo (install_service.sh
# does this) and must have a wake listener; --wake is in the generated unit.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
FIFO="${PI_LOCAL_AI_FIFO:-${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/pi-local-ai.fifo}"
STATE="$ROOT/logs/wake-state.json"
PY="$ROOT/.venv/bin/python"

ACTION="${1:-status}"
case "$ACTION" in
  start|on|resume)   CMD="wake_start" ;;
  stop|off|pause)    CMD="wake_stop" ;;
  status)            CMD="wake_status" ;;
  trigger|test-turn) CMD="wake_trigger" ;;
  test|detect)
    WAV="${2:-}"
    if [[ -z "$WAV" ]]; then
      echo "用法: ./tools/wake.sh test <wav>"
      exit 1
    fi
    cd "$ROOT"
    exec "$PY" -m assistant.app --wake-test "$WAV"
    ;;
  help|-h|--help)
    sed -n '2,14p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit 0
    ;;
  *)
    echo "未知操作: $ACTION"
    echo "用法: ./tools/wake.sh start|stop|status|trigger|test <wav>"
    exit 1
    ;;
esac

if [[ ! -p "$FIFO" ]]; then
  echo "找不到控制 FIFO: $FIFO"
  echo "后台助手是否在运行？"
  echo "  systemctl --user status pi-local-ai.service"
  echo "  ./tools/install_service.sh"
  exit 1
fi

if ! timeout 2 bash -c 'printf "%s\n" "$1" > "$2"' _ "$CMD" "$FIFO"; then
  echo "写入 FIFO 超时：后台助手可能未在监听（stale FIFO）。"
  echo "  systemctl --user start pi-local-ai.service"
  exit 1
fi

case "$CMD" in
  wake_stop)  echo "已请求暂停唤醒聆听（麦克风将释放；/voice 仍可用）" ;;
  wake_start) echo "已请求恢复唤醒聆听" ;;
  wake_trigger)
    echo "已请求模拟一次唤醒：接下来 4 秒请说话（默认 4s，见 config/wake.json）"
    ;;
  wake_status)
    sleep 0.5
    if [[ -f "$STATE" ]]; then
      echo "最新状态（$STATE）："
      cat "$STATE"
      echo
    fi
    echo "详细状态也会写入服务日志：journalctl --user -u pi-local-ai.service -n 20"
    ;;
esac
