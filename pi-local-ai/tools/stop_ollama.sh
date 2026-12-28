#!/usr/bin/env bash
#
# stop_ollama.sh -- stop the user-space Ollama server started by start_ollama.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PIDFILE="$ROOT/logs/ollama.pid"

if [[ ! -f "$PIDFILE" ]]; then
  echo "没有 pidfile: $PIDFILE（可能不是用 start_ollama.sh 启动的）"
  exit 0
fi
PID="$(cat "$PIDFILE")"
if kill -0 "$PID" 2>/dev/null; then
  kill "$PID"
  sleep 1
  kill -0 "$PID" 2>/dev/null && kill -9 "$PID" 2>/dev/null || true
  echo "已停止 Ollama (pid $PID)"
else
  echo "pid $PID 已不在运行"
fi
rm -f "$PIDFILE"
