#!/usr/bin/env bash
#
# install_service.sh -- user-level systemd autostart (no global sudo service).
#
# Creates three units in ~/.config/systemd/user/:
#   pi-local-ai-ollama.service   Ollama server (vendor/ollama)
#   pi-local-ai.service          assistant in background mode + control FIFO
#   pi-local-ai-monitor.service  compact resource log (logs/resources.log)
#
#   ./tools/install_service.sh
#   ./tools/install_service.sh --uninstall
#
# To start at boot without an interactive login, systemd user lingering must be
# enabled.  This script tries `loginctl enable-linger $USER`; if polkit asks for
# authentication, run the printed sudo command once.  It never creates a
# system-wide unit.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="$ROOT/.venv/bin/python"
OLLAMA="$ROOT/vendor/ollama/bin/ollama"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
export XDG_RUNTIME_DIR="$RUNTIME_DIR"
ASR_DIR="$ROOT/models/asr/vosk-model-small-cn-0.22"
# 默认用模拟传感器，保证没有接 DHT/GPIO 的机器也能开机即用；
# 真机可执行：PI_SENSOR=gpio ./tools/install_service.sh
SENSOR="${PI_SENSOR:-sim}"

if [[ "${1:-}" == "--uninstall" ]]; then
  systemctl --user disable --now pi-local-ai.service \
    pi-local-ai-ollama.service pi-local-ai-monitor.service 2>/dev/null || true
  rm -f "$UNIT_DIR/pi-local-ai.service" \
        "$UNIT_DIR/pi-local-ai-ollama.service" \
        "$UNIT_DIR/pi-local-ai-monitor.service"
  systemctl --user daemon-reload 2>/dev/null || true
  echo "已停止并删除用户级服务。项目文件与模型未删除。"
  exit 0
fi

if [[ ! -x "$PY" ]]; then
  echo "缺少 $PY，先运行 ./tools/install.sh"
  exit 1
fi
if [[ ! -x "$OLLAMA" ]]; then
  echo "缺少 $OLLAMA，先运行 ./tools/install.sh（Ollama 用户态安装）"
  exit 1
fi
if [[ ! -f "$ASR_DIR/am/final.mdl" ]]; then
  echo "⚠ Vosk 模型不完整: $ASR_DIR"
  echo "  先运行 ./tools/install.sh 下载 vosk-model-small-cn-0.22"
fi

mkdir -p "$UNIT_DIR" "$ROOT/logs"

cat > "$UNIT_DIR/pi-local-ai-ollama.service" <<EOF
[Unit]
Description=Ollama server for pi-local-ai (user)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=$ROOT
Environment=OLLAMA_MODELS=$ROOT/models/ollama
Environment=OLLAMA_HOST=127.0.0.1:11434
Environment=GODEBUG=netdns=cgo
ExecStart=$OLLAMA serve
Restart=always
RestartSec=3
StandardOutput=append:$ROOT/logs/ollama-service.log
StandardError=append:$ROOT/logs/ollama-service.log

[Install]
WantedBy=default.target
EOF

cat > "$UNIT_DIR/pi-local-ai.service" <<EOF
[Unit]
Description=Pi local AI assistant (alerts + wake word + voice control FIFO)
After=network-online.target pi-local-ai-ollama.service
Wants=pi-local-ai-ollama.service

[Service]
Type=simple
WorkingDirectory=$ROOT
Environment=PYTHONUNBUFFERED=1
Environment=OLLAMA_HOST=127.0.0.1:11434
Environment=OLLAMA_MODELS=$ROOT/models/ollama
ExecStart=$PY -u -m assistant.app --sensor $SENSOR --air-pin 22 --water-pin 23 --presence-pin 17 --uart-port /dev/serial0 --uart-baud 256000 --presence-debounce 1.5 --llm-timeout 180 --llm-keep-alive 24h --no-chat --wake --wake-seconds 4 --control-fifo %t/pi-local-ai.fifo --stats-interval 300 --web-host 0.0.0.0 --web-port 8000 --quiet
Restart=on-failure
RestartSec=5
StandardOutput=append:$ROOT/logs/assistant-service.log
StandardError=append:$ROOT/logs/assistant-service.log

[Install]
WantedBy=default.target
EOF

cat > "$UNIT_DIR/pi-local-ai-monitor.service" <<EOF
[Unit]
Description=Pi local AI resource log
After=pi-local-ai.service
Wants=pi-local-ai.service

[Service]
Type=simple
WorkingDirectory=$ROOT
ExecStart=$ROOT/tools/resource_monitor.sh
Restart=always
RestartSec=10
StandardOutput=append:$ROOT/logs/monitor-service.log
StandardError=append:$ROOT/logs/monitor-service.log

[Install]
WantedBy=default.target
EOF

chmod +x "$ROOT/tools/voice.sh" "$ROOT/tools/wake.sh" "$ROOT/tools/resource_monitor.sh"
systemctl --user daemon-reload

# 旧版 `start_ollama.sh --install-autostart` 会写一条 crontab @reboot。它和
# 用户级 systemd 同时启动 Ollama，会抢占 127.0.0.1:11434，使本服务反复重启。
# 现在以 systemd 为准，安装时顺手清掉这条旧自启（不动其他 crontab 条目）。
if command -v crontab >/dev/null 2>&1 && crontab -l 2>/dev/null | grep -qF 'start_ollama.sh'; then
  # grep 在删掉最后一行时返回 1；用 `|| true` 防止 set -e 让安装提前中断。
  { crontab -l 2>/dev/null | grep -vF 'start_ollama.sh' || true; } | crontab -
  echo "已移除旧版 crontab 自启（改由 systemd 用户服务管理）"
fi

# A manually started Ollama would keep port 11434 and make the unit fail/loop.
if ! systemctl --user is-active --quiet pi-local-ai-ollama.service; then
  if curl -s --max-time 2 http://127.0.0.1:11434/api/version >/dev/null 2>&1; then
    echo "检测到手动 Ollama 正在运行，先停止以避免端口冲突…"
    "$ROOT/tools/stop_ollama.sh" || true
    sleep 1
  fi
fi

systemctl --user enable --now pi-local-ai-ollama.service \
  pi-local-ai.service pi-local-ai-monitor.service

echo
echo "用户级服务已启用："
systemctl --user --no-pager --lines=0 status \
  pi-local-ai-ollama.service pi-local-ai.service pi-local-ai-monitor.service \
  2>/dev/null || true

echo
echo "开机自启（无需登录）需要 linger："
if loginctl show-user "$USER" -p Linger 2>/dev/null | grep -q 'Linger=yes'; then
  echo "  ✅ 已启用 linger"
else
  if loginctl enable-linger "$USER" 2>/dev/null; then
    echo "  ✅ 已启用 linger"
  else
    echo "  ⚠ 未能自动启用，请执行一次："
    echo "     sudo loginctl enable-linger $USER"
  fi
fi

cat <<EOF

常用命令：
  systemctl --user status pi-local-ai.service
  journalctl --user -u pi-local-ai.service -f
  systemctl --user restart pi-local-ai.service
  ./tools/voice.sh 4          # 后台触发一次语音对话（4 秒）
  ./tools/wake.sh status      # 唤醒状态 / 触发次数 / CPU
  ./tools/wake.sh stop|start  # 暂停/恢复唤醒聆听
  ./tools/wake.sh test x.wav  # 离线检查某个 WAV 会不会触发唤醒词
  tail -f logs/resources.log  # 资源监控（每 5 分钟一行）

控制 FIFO: $RUNTIME_DIR/pi-local-ai.fifo
日志: logs/assistant-service.log, logs/ollama-service.log, logs/resources.log
卸载: ./tools/install_service.sh --uninstall
EOF
