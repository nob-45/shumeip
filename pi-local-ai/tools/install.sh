#!/usr/bin/env bash
#
# install.sh -- one-shot, sudo-free setup for the Pi local AI assistant.
#
#   ./tools/install.sh              # venv + Piper + voice + Vosk + Ollama + model
#   ./tools/install.sh --skip-ollama
#   ./tools/install.sh --skip-asr
#   ./tools/install.sh --with-pyaudio
#
# Everything lands inside this project directory:
#   .venv/                python env (piper-tts, vosk, requests, onnxruntime)
#   models/               Piper voice + Vosk ASR + Ollama model blobs
#   vendor/ollama/        user-space Ollama (no systemd, no /usr/local)
#
# It is safe to re-run: each step is skipped when it is already satisfied.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="${PY:-/usr/bin/python3}"
VENV="$ROOT/.venv"
VENDOR="$ROOT/vendor/ollama"
MODELS="$ROOT/models"
OLLAMA_MODEL="${OLLAMA_MODEL:-qwen2.5:1.5b}"
VOICE_BASE="${VOICE_BASE:-https://hf-mirror.com/rhasspy/piper-voices/resolve/main/zh/zh_CN/huayan/medium}"
VOICE="zh_CN-huayan-medium"
ASR_MODEL_NAME="${ASR_MODEL_NAME:-vosk-model-small-cn-0.22}"
ASR_DIR="$MODELS/asr"
ASR_URL="${ASR_URL:-https://alphacephei.com/vosk/models/$ASR_MODEL_NAME.zip}"
OLLAMA_URL="${OLLAMA_URL:-https://github.com/ollama/ollama/releases/download/v0.40.4/ollama-linux-arm64.tar.zst}"
SKIP_OLLAMA=0
SKIP_ASR=0
WITH_PYAUDIO=0
for arg in "$@"; do
  case "$arg" in
    --skip-ollama) SKIP_OLLAMA=1 ;;
    --skip-asr) SKIP_ASR=1 ;;
    --with-pyaudio) WITH_PYAUDIO=1 ;;
    *) echo "未知参数: $arg"; exit 2 ;;
  esac
done

step() { printf '\n\033[1m== %s\033[0m\n' "$*"; }
mkdir -p "$MODELS" "$ROOT/logs" "$ROOT/vendor"

step "1/7 依赖自检"
printf '  %-16s %s\n' "python" "$($PY -V 2>&1)"
for tool in aplay curl zstd tar unzip; do
  printf '  %-16s %s\n' "$tool" "$(command -v "$tool" || echo '缺失(!)')"
done
if ! command -v aplay > /dev/null; then
  echo "  提示: 没有 aplay（alsa-utils）就无法播放语音，请让管理员安装："
  echo "        sudo apt install alsa-utils"
fi
if ldconfig -p 2>/dev/null | grep -q portaudio; then
  printf '  %-16s %s\n' "libportaudio" "已安装"
else
  printf '  %-16s %s\n' "libportaudio" "缺失（pyaudio 需要它；本机默认用 aplay 后端）"
fi

step "2/7 Python 虚拟环境 + Piper + Vosk"
if [ ! -x "$VENV/bin/python" ]; then
  "$PY" -m venv "$VENV"
fi
"$VENV/bin/pip" install -q -U pip wheel
"$VENV/bin/pip" install -q -r "$ROOT/requirements.txt"
"$VENV/bin/python" - <<'PY'
import piper, onnxruntime, requests
print(f"  piper-tts    : {getattr(piper, '__version__', 'ok')}")
print(f"  onnxruntime  : {onnxruntime.__version__}")
print(f"  requests     : {requests.__version__}")
try:
    import vosk
    print(f"  vosk         : {getattr(vosk, '__version__', 'ok')}")
except Exception as exc:
    print(f"  vosk         : 不可用 ({exc})")
try:
    import pyaudio
    print(f"  pyaudio      : {pyaudio.__version__} (可用)")
except Exception:
    print("  pyaudio      : 未安装（不影响使用；播放走 aplay 后端）")
PY

if [ "$WITH_PYAUDIO" = "1" ]; then
  step "2b/7 尝试安装 pyaudio"
  if "$VENV/bin/pip" install pyaudio 2>&1 | tail -3; then
    echo "  pyaudio 安装完成"
  else
    echo "  pyaudio 需要 portaudio 头文件，本机可能缺少开发包（需 sudo）："
    echo "    sudo apt install portaudio19-dev python3-pyaudio"
  fi
fi

step "3/7 Piper 中文语音模型"
if [ ! -f "$MODELS/$VOICE.onnx" ]; then
  echo "  下载 $VOICE.onnx（约 60MB，走 hf-mirror）"
  curl -fL --retry 3 -C - -o "$MODELS/$VOICE.onnx" "$VOICE_BASE/$VOICE.onnx"
else
  echo "  已存在 $VOICE.onnx"
fi
if [ ! -f "$MODELS/$VOICE.onnx.json" ]; then
  curl -fL --retry 3 -C - -o "$MODELS/$VOICE.onnx.json" "$VOICE_BASE/$VOICE.onnx.json"
else
  echo "  已存在 $VOICE.onnx.json"
fi
ls -lh "$MODELS"/"$VOICE".onnx* | awk '{print "  " $9 "  " $5}'

if [ "$SKIP_ASR" = "1" ]; then
  step "4/7 跳过 Vosk ASR 模型（--skip-asr）"
else
  step "4/7 Vosk 中文 ASR 模型（vosk-model-small-cn-0.22）"
  ASR_TARGET="$ASR_DIR/$ASR_MODEL_NAME"
  if [ -f "$ASR_TARGET/am/final.mdl" ]; then
    echo "  已存在 $ASR_TARGET"
  else
    mkdir -p "$ASR_DIR"
    if [ ! -f "$ASR_DIR/$ASR_MODEL_NAME.zip" ]; then
      echo "  下载 $ASR_MODEL_NAME.zip（约 42MB，可断点续传）"
    else
      echo "  继续/复用已有 $ASR_MODEL_NAME.zip"
    fi
    curl -fL --retry 3 -C - -o "$ASR_DIR/$ASR_MODEL_NAME.zip" "$ASR_URL"
    echo "  解压到 $ASR_DIR"
    unzip -q -o "$ASR_DIR/$ASR_MODEL_NAME.zip" -d "$ASR_DIR"
    missing=0
    for f in am/final.mdl conf/model.conf graph/HCLr.fst ivector/final.ie; do
      if [ ! -f "$ASR_TARGET/$f" ]; then
        echo "  ❌ 模型缺少 $f"
        missing=1
      fi
    done
    if [ "$missing" != "0" ]; then
      echo "  Vosk 模型下载/解压不完整，请删除 $ASR_DIR/$ASR_MODEL_NAME.zip 后重试"
      exit 1
    fi
    rm -f "$ASR_DIR/$ASR_MODEL_NAME.zip"
  fi
  du -sh "$ASR_TARGET" | awk '{print "  " $1 "  " $2}'
fi

if [ "$SKIP_OLLAMA" = "1" ]; then
  step "5/7 跳过 Ollama 安装（--skip-ollama）"
else
  step "5/7 Ollama（用户态安装，不需要 sudo / systemd）"
  if [ -x "$VENDOR/bin/ollama" ]; then
    echo "  已存在 $VENDOR/bin/ollama -> $("$VENDOR/bin/ollama" --version 2>&1 | tail -1)"
  else
    mkdir -p "$VENDOR"
    echo "  下载 ollama-linux-arm64.tar.zst（约 1.5GB，可断点续传）"
    curl -fL --retry 3 -C - -o "$ROOT/vendor/ollama-linux-arm64.tar.zst" "$OLLAMA_URL"
    echo "  解压到 $VENDOR（约 2.1GB）"
    zstd -d -c "$ROOT/vendor/ollama-linux-arm64.tar.zst" | tar -xf - -C "$VENDOR"
    rm -f "$ROOT/vendor/ollama-linux-arm64.tar.zst"
    "$VENDOR/bin/ollama" --version 2>&1 | tail -1
  fi
fi

step "6/7 启动 Ollama 并拉取模型 $OLLAMA_MODEL"
export OLLAMA_MODELS="$MODELS/ollama"
"$ROOT/tools/start_ollama.sh" || echo "  启动失败，请看 logs/ollama_serve.log"
if [ "$SKIP_OLLAMA" = "0" ]; then
  if "$VENDOR/bin/ollama" list 2>/dev/null | awk 'NR > 1 {print $1}' | grep -qxF "$OLLAMA_MODEL"; then
    echo "  模型已存在: $OLLAMA_MODEL"
  else
    echo "  拉取 $OLLAMA_MODEL（约 1GB）"
    "$VENDOR/bin/ollama" pull "$OLLAMA_MODEL"
  fi
  "$VENDOR/bin/ollama" list
fi

step "7/7 环境自检报告"
"$VENV/bin/python" - <<'PY'
import json, shutil, subprocess, sys, urllib.request, wave
from pathlib import Path
ok = lambda b: "✅" if b else "❌"
print(f"  {ok(sys.version_info >= (3, 10))} Python {sys.version.split()[0]}")
try:
    with urllib.request.urlopen("http://127.0.0.1:11434/api/tags", timeout=5) as fh:
        names = [m["name"] for m in json.load(fh).get("models", [])]
    print(f"  {ok(bool(names))} Ollama 在线，模型: {names}")
except Exception as exc:
    print(f"  ❌ Ollama 不可达: {exc}")
try:
    import piper  # noqa: F401
    print("  ✅ piper-tts 可导入")
except Exception as exc:
    print(f"  ❌ piper-tts: {exc}")
try:
    import vosk  # noqa: F401
    from importlib.metadata import version as pkg_version
    try:
        vosk_ver = pkg_version("vosk")
    except Exception:
        vosk_ver = "ok"
    asr_model = Path("models/asr/vosk-model-small-cn-0.22")
    ready = (asr_model / "am/final.mdl").exists()
    print(f"  {ok(ready)} Vosk ASR: {vosk_ver} / {asr_model}")
except Exception as exc:
    print(f"  ❌ Vosk: {exc}")
aplay = shutil.which("aplay")
print(f"  {ok(aplay)} aplay 播放器: {aplay or '缺失（sudo apt install alsa-utils）'}")
probe = Path("logs/.probe.wav")
probe.parent.mkdir(exist_ok=True)
with wave.open(str(probe), "wb") as wf:
    wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(22050)
    wf.writeframes(b"\x00\x00" * 1764)
dev = None
errors = []
if aplay:
    for cand in ("plughw:2,0", "plughw:3,0", "plughw:1,0",
                 "plughw:0,0", "default"):
        try:
            p = subprocess.run([aplay, "-q", "-D", cand, str(probe)],
                               capture_output=True, timeout=10)
            if p.returncode == 0:
                dev = cand
                break
            errors.append((cand, (p.stderr or b"").decode("utf-8", "replace")))
        except Exception as exc:
            errors.append((cand, str(exc)))
if dev:
    print(f"  ✅ 可用 ALSA 输出设备: {dev}")
else:
    busy = any("busy" in err.lower() for _, err in errors)
    hint = ("（设备可能正被助手/告警占用；先 systemctl --user stop "
            "pi-local-ai.service 再测）" if busy
            else "（用 --audio-device 指定）")
    print(f"  ⚠ 可用 ALSA 输出设备: 未找到 {hint}")
try:
    import pyaudio  # noqa: F401
    pyaudio_note = "已安装"
except Exception:
    pyaudio_note = "未安装（可选；播放走 aplay）"
print(f"  ℹ  pyaudio: {pyaudio_note}")
PY

cat <<EOF

安装完成。接下来：
  1) 启动 Ollama（若已停）: ./tools/start_ollama.sh
  2) 交互使用             : ./tools/run.sh     然后输入 /voice 4
  3) 一键验收自检         : ./.venv/bin/python tools/selftest.py
  4) 开机自启（用户级）   : ./tools/install_service.sh
                             （后台触发：./tools/voice.sh 4）

硬件（I2S 功放 MAX98357A / 麦克风 INMP441 / DHT11）:
  I2S 需要 root 写 config.txt 并重启：
     sudo ./tools/enable_i2s.sh          # 写入 dtparam=i2s=on + googlevoicehat overlay
     sudo reboot
     ./tools/audio_scan.sh               # 确认卡号、播放与录音自检
  DHT11（BCM4 / 物理 Pin7，10kΩ 上拉）:
     ./.venv/bin/python tools/dht_scan.py     # 不确定接在哪个引脚时先扫一遍
     ./tools/run.sh --sensor dht11 --dht-pin 4 --no-chat
  麦克风 / 语音对话（Vosk 离线识别）:
     ./.venv/bin/python tools/mic_test.py --seconds 5 --play   # 只看电平
     ./tools/run.sh                                            # 然后 /voice 4
     ./tools/run.sh --voice-test /tmp/voice.wav                # 用 WAV 跑闭环
     ./tools/install_service.sh && ./tools/voice.sh 4          # 后台服务触发
EOF
