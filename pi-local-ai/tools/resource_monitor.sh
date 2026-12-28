#!/usr/bin/env bash
# Minimal resource log for long-running (24h+) operation.
#
# Writes one compact line every RESOURCE_INTERVAL seconds (default 300) to
# logs/resources.log: timestamp, memory, load, SoC temperature and the summed
# RSS of assistant/ollama/piper processes.  Rotates at ~5 MB.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOG="$ROOT/logs/resources.log"
INTERVAL="${RESOURCE_INTERVAL:-300}"
mkdir -p "$ROOT/logs"

while true; do
  ts="$(date '+%Y-%m-%dT%H:%M:%S%z')"
  mem="$(free -m | awk '/^Mem:/{printf "total=%sMB used=%sMB avail=%sMB", $2, $3, $7}')"
  load="$(awk '{printf "load1=%s load5=%s load15=%s", $1, $2, $3}' /proc/loadavg)"
  soc="?"
  if command -v vcgencmd >/dev/null 2>&1; then
    soc="$(vcgencmd measure_temp 2>/dev/null | sed "s/temp=//;s/'C//" || true)"
    soc="${soc:-?}"
  fi
  rss="$(ps -eo rss=,args= | awk '
    /assistant\.app|ollama serve|piper/ && !/awk/ {sum += $1}
    END {printf "ai_rss=%.1fMB", sum / 1024}')"
  printf '%s %s %s soc=%sC %s\n' "$ts" "$mem" "$load" "$soc" "$rss" >> "$LOG"

  size="$(stat -c%s "$LOG" 2>/dev/null || echo 0)"
  if [ "$size" -gt 5242880 ]; then
    tail -n 5000 "$LOG" > "$LOG.tmp" && mv "$LOG.tmp" "$LOG"
  fi
  sleep "$INTERVAL"
done
