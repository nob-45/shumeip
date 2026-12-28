#!/usr/bin/env bash
#
# stop_server.sh -- stop the background web viewer started by start_server.sh
#
# The YOLO detector now lives in a child process of the server, so this also
# verifies that the child is gone (the parent reaps it on SIGTERM) and cleans
# up a stray orphan if the parent died first.
set -euo pipefail

PIDFILE="${PIDFILE:-/tmp/cam_server.pid}"

if [[ ! -f "$PIDFILE" ]]; then
  echo "no pidfile at $PIDFILE"
  exit 0
fi

PID="$(cat "$PIDFILE")"
CHILDREN="$(pgrep -P "$PID" 2>/dev/null || true)"

if kill -0 "$PID" 2>/dev/null; then
  kill "$PID"
  echo "sent SIGTERM to $PID (children: ${CHILDREN:-none})"
  for _ in $(seq 1 25); do                     # up to ~5 s
    kill -0 "$PID" 2>/dev/null || break
    sleep 0.2
  done
  if kill -0 "$PID" 2>/dev/null; then
    echo "still alive after 5s -> SIGKILL"
    kill -9 "$PID" 2>/dev/null || true
    sleep 0.3
  fi
else
  echo "pid $PID is not running"
fi

sleep 0.5
LEFT=""
for child in $CHILDREN; do
  if kill -0 "$child" 2>/dev/null; then
    echo "warning: YOLO child $child still alive -> killing"
    kill "$child" 2>/dev/null || true
    LEFT="$LEFT $child"
  fi
done
if [[ -z "$LEFT" ]]; then
  echo "YOLO child process: reaped"
fi
rm -f "$PIDFILE"
