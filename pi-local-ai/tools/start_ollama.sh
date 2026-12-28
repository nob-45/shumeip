#!/usr/bin/env bash
#
# start_ollama.sh -- run the user-space Ollama server for this project.
#
# Installed without sudo (see tools/install.sh): the binary lives in
# vendor/ollama, the models go to models/ollama.  Logs: logs/ollama_serve.log
#
#   ./tools/start_ollama.sh                  # start now (idempotent)
#   ./tools/start_ollama.sh --install-autostart   # legacy: user crontab @reboot
#
# Preferred autostart is now the user-level systemd unit created by
# ./tools/install_service.sh (does not need root and covers Ollama + assistant
# + resource monitor).  --install-autostart is kept for systems without a user
# systemd session.  Remove a crontab entry with:
#   crontab -l | grep -v 'start_ollama.sh' | crontab -
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BIN="$ROOT/vendor/ollama/bin/ollama"
PIDFILE="$ROOT/logs/ollama.pid"
HOSTPORT="${OLLAMA_HOST:-127.0.0.1:11434}"

if [[ "${1:-}" == "--install-autostart" ]]; then
  # Never mix crontab @reboot with the user systemd unit: both try to bind
  # 127.0.0.1:11434 at boot, so one of them restart-loops.
  if systemctl --user is-enabled --quiet pi-local-ai-ollama.service 2>/dev/null; then
    echo "检测到 pi-local-ai-ollama.service 已启用（systemd 用户服务）。"
    echo "不要再写 crontab；两者同时启用会抢占 11434 端口。"
    echo "如需查看：systemctl --user status pi-local-ai-ollama.service"
    exit 1
  fi
  LINE="@reboot cd $ROOT && ./tools/start_ollama.sh >/dev/null 2>&1"
  if ! command -v crontab > /dev/null; then
    echo "本机没有 crontab，无法设置开机自启；每次启动后请手动运行："
    echo "  ./tools/start_ollama.sh"
  elif crontab -l 2>/dev/null | grep -qF "start_ollama.sh"; then
    echo "已存在开机自启（crontab）: $(crontab -l | grep start_ollama.sh)"
  else
    { crontab -l 2>/dev/null || true; echo "$LINE"; } | crontab -
    echo "已写入用户 crontab: $LINE"
    echo "查看: crontab -l    删除: crontab -l | grep -v start_ollama.sh | crontab -"
  fi
fi

if [[ ! -x "$BIN" ]]; then
  echo "缺少 $BIN -- 先执行 ./tools/install.sh"
  exit 1
fi
export OLLAMA_MODELS="${OLLAMA_MODELS:-$ROOT/models/ollama}"
export OLLAMA_HOST="$HOSTPORT"
# 本机 /etc/resolv.conf 同时列了 IPv4 和 IPv6 DNS。Go 自带的解析器偶尔只等
# IPv6 那台、超时后整个 pull 失败（实测拉 1.5b 时 i/o timeout）。强制走 libc
# 解析器，与 getent/curl 的行为一致，网络不稳定时也能正常拉模型。
export GODEBUG="${GODEBUG:-netdns=cgo}"
mkdir -p "$OLLAMA_MODELS" "$ROOT/logs"

if curl -s --max-time 2 "http://$HOSTPORT/api/version" > /dev/null 2>&1; then
  echo "Ollama 已在运行: $(curl -s --max-time 2 http://$HOSTPORT/api/version)"
  exit 0
fi

nohup "$BIN" serve > "$ROOT/logs/ollama_serve.log" 2>&1 &
echo $! > "$PIDFILE"
for _ in $(seq 1 30); do
  if curl -s --max-time 2 "http://$HOSTPORT/api/version" > /tmp/_ov.json 2>/dev/null; then
    echo "Ollama 已启动 (pid $(cat "$PIDFILE")): $(cat /tmp/_ov.json)"
    echo "日志: $ROOT/logs/ollama_serve.log"
    exit 0
  fi
  sleep 1
done
echo "启动超时，请看 $ROOT/logs/ollama_serve.log"
exit 1
