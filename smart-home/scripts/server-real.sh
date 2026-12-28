#!/usr/bin/env bash
# 以“真实硬件”模式启动：自动挑选带 cv2/onnxruntime 的解释器。
#
#   npm run server:real                 # 构建后的 dist + 8080 网页 + 8000 推流
#   bash scripts/server-real.sh --no-water --source synthetic
#
# 若存在 certs/server.crt + certs/server.key（先跑一次 scripts/make-cert.sh），
# 页面会切到 https（默认 8443，可用 ZHK_HTTPS_PORT 改），明文 8080 不再监听；
# 这样「使用本机（电脑）摄像头」才有安全上下文；没有证书则保持明文 8080。
#
# 查找顺序：$ZHK_PYTHON → $ZHK_ESP32_DIR/.venv/bin/python →
#          ~/esp32cam-usb-stream/.venv/bin/python → 系统 python3
set -euo pipefail
cd "$(dirname "$0")/.."

ESP32_DIR="${ZHK_ESP32_DIR:-/home/pi/.cline/data/workspaces/chat/esp32cam-usb-stream}"
PY="${ZHK_PYTHON:-}"
if [ -z "$PY" ]; then
  for cand in "$ESP32_DIR/.venv/bin/python" "$HOME/esp32cam-usb-stream/.venv/bin/python"; do
    if [ -x "$cand" ]; then PY="$cand"; break; fi
  done
fi
if [ -z "$PY" ]; then PY="$(command -v python3)"; fi

TLS_ARGS=()
if [ -f certs/server.crt ] && [ -f certs/server.key ]; then
  TLS_ARGS=(--https-port "${ZHK_HTTPS_PORT:-8443}"
            --tls-cert certs/server.crt --tls-key certs/server.key)
  echo "[server-real] 已找到证书：额外提供 https://<IP>:${ZHK_HTTPS_PORT:-8443}/"
fi

echo "[server-real] 解释器: $PY"
exec "$PY" -m server --real "${TLS_ARGS[@]}" "$@"
