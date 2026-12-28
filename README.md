# shumeip — 树莓派旧项目备份

旧 64 GB 树莓派 SD 卡（Raspberry Pi OS Trixie arm64，主机名 `raspberrypi`）上 `/home/pi` 下用户项目的源码备份，导出于 2026-12-28、清空 SD 卡之前。

原卡上的三个项目都放在 Cline 的工作目录 `~/.cline/data/workspaces/chat/<项目名>` 下（`smart-home` 除外，在 `/home/pi/smart-home`）；systemd 用户单元来自 `/home/pi/.config/systemd/user/`。

## 目录

| 目录 | 项目 | 说明 | 原卡路径 |
| --- | --- | --- | --- |
| `pi-local-ai/` | 树莓派本地 AI 语音助手「小康」 | Ollama 本地对话 + Piper 播报 + Vosk 唤醒/ASR + LD2410B 雷达 / 温湿度传感器告警 + 豆包实时语音（失败自动回退本地）。`systemd/` 是三个用户级启动单元 | `~/.cline/data/workspaces/chat/pi-local-ai` |
| `smart-home/` | 智护安康 · 智慧养老看护面板 | Vue 3 + Vite + Tailwind v4 前端（摄像头 / 传感器 / AI 对话 / 告警四页）+ Python WebSocket 服务端 | `/home/pi/smart-home` |
| `esp32cam-usb-stream/` | ESP32-CAM USB 串口实时取流 | OV3660 → USB 串口 → 树莓派 MJPEG 网页直播 + 隐私热力图 + YOLOv8n (ONNX) 人体识别；含已导出的 ONNX / NCNN 模型 | `~/.cline/data/workspaces/chat/esp32cam-usb-stream` |
| `elderly-care-roadmap/` | 养老项目技术路线图 | 申报用路线图的提示词、SVG/PNG 成品与 `render_roadmap.py` 重绘脚本 | `~/.cline/data/workspaces/chat/elderly-care-roadmap` |

各项目的详细说明、参数和排错记录见各自目录下的 `README.md`。

## 换机恢复要点

- **pi-local-ai**：`pip install -r requirements.txt`，再按 `README.md` §3 下载大文件（`vendor/ollama/` 的 Ollama 二进制与 CUDA 库、Ollama 模型 `qwen2.5:0.5b`、Piper 语音 `zh_CN-huayan-medium`、Vosk 模型 `vosk-model-small-cn-0.22`）——这些未入仓库，见 `BACKUP_NOTES.md`。模型默认路径是 `models/`，Ollama 模型目录是 `models/ollama`（启动单元里通过 `OLLAMA_MODELS` 指定）。
- **豆包在线语音凭据**：`pi-local-ai/config/doubao.json` 的 `app_id` / `access_token` 在备份时已清空，请填写自己的凭据，或 `export DOUBAO_APP_ID=... DOUBAO_ACCESS_TOKEN=...`（环境变量优先）。**原 token 曾以明文存于 SD 卡，建议到火山引擎控制台重置。**
- **smart-home**：`npm install` 后 `npm run dev` 或 `npm run build`（`dist/` 未入库）；HTTPS 证书 `certs/` 含私钥未入库，执行 `bash scripts/make-cert.sh` 重新生成。
- **esp32cam-usb-stream**：固件用 arduino-cli 编译烧录（`tools/build_and_flash.sh`），树莓派端在 `host/`；`build/` 编译产物未入库。
- **systemd 单元** 里 `WorkingDirectory` 写死为 `/home/pi/.cline/data/workspaces/chat/pi-local-ai`，换路径/换用户需相应修改。

## 没有上传的内容

模型、Ollama 二进制、运行日志、虚拟环境、依赖目录、TLS 私钥、AI 聊天记录、浏览器数据等均未上传，清单与原因见 [`BACKUP_NOTES.md`](BACKUP_NOTES.md)。清空 SD 卡后，这些内容即不可恢复。
