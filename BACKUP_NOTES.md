# 备份范围说明（哪些没有上传）

本仓库只保存**源码、脚本、文档和小体积资源**。旧 SD 卡（64 GB，其中 ext4 根分区 57.73 GB）上还有下列内容**不在仓库里**；清空 SD 卡后会丢失，其中大模型/二进制/依赖都可以重新获取，运行日志与聊天记录不可恢复。

## 各项目中被排除的部分

### pi-local-ai（卡上 4.00 GB / 1884 文件，仓库内约 0.9 MB / 58 文件）

| 卡上位置 | 体积 | 未上传原因 |
| --- | --- | --- |
| `vendor/ollama/` | 2.1 GB | Ollama 发行版二进制 + CUDA 运行库（`libcublasLt.so`、`libggml-cuda.so` 等），官方可重新下载 |
| `models/ollama/` | 1.3 GB | Ollama 模型 blob（`qwen2.5:0.5b` 等），`ollama pull` 可重下 |
| `models/zh_CN-huayan-medium.onnx` + json | 60 MB | Piper 中文语音模型，官方 / hf-mirror 可重下（README §3） |
| `models/asr/vosk-model-small-cn-0.22/` + zip | 约 108 MB | Vosk 中文小模型及其 zip，官方可重下 |
| `logs/` | 459 MB | 运行日志、测试录音 WAV、硬件自查记录（运行期产物） |
| `.venv/`、`__pycache__/` | — | Python 虚拟环境与字节码缓存 |
| `config/doubao.json` 原内容 | 103 B | 含真实豆包 `app_id` / `access_token`；仓库内已替换为空模板 |

### smart-home（卡上 12.5 MB，仓库内约 8–12 MB）

| 卡上位置 | 未上传原因 |
| --- | --- |
| `node_modules/` | npm 依赖，`npm install` 可恢复 |
| `certs/`（`ca.key`、`server.key`、`ca.crt`、`server.crt`、`ca.srl`） | 自签名 TLS 证书与**私钥**；原 `.gitignore` 明确“绝不入库”，用 `scripts/make-cert.sh` 重新生成 |
| `dist/` | 构建产物；原 `.gitignore` 已忽略，`npm run build` 可重新生成（仓库里保留了 `preview/` 截图） |
| `__pycache__/` | 字节码缓存 |

### esp32cam-usb-stream（卡上 99.5 MB，仓库内 55.6 MB / 75 文件）

| 卡上位置 | 未上传原因 |
| --- | --- |
| `build/`、`firmware/esp32cam_serial_stream/build/` | arduino-cli 编译中间产物（`.map`、`.elf`、`.o` 等，约 44 MB），可重新编译 |
| `.venv/`、`__pycache__/` | 虚拟环境与字节码缓存 |
| 根目录 `arduino-cli`（33 MB）、`arduino-cli.tar.gz`（15 MB） | 下载的 arduino-cli 工具本身，导出时已排除 |

保留：全部源码（`host/`、`firmware/*.ino`、`tools/`、`tests/`、`proof/`）和 `models/`（yolov8n 的 `.pt`、ONNX、NCNN 导出件，约 55 MB）。

### elderly-care-roadmap

全部导出（6 文件 / 2.1 MB），无排除。

## SD 卡上其它未备份的内容

| 卡上位置 | 说明 |
| --- | --- |
| `~/.cline/data/sessions/`（约 58 MB）及 `workspaces/` 其它目录 | AI 助手聊天记录，属私人对话且体积大 |
| `~/.cline/data/secrets.json`、`settings/*.json` | 可能含第三方凭据，未读取、未上传 |
| `~/.config/chromium/`、`~/.config/mozilla/` | 浏览器配置、Cookie、密码库、历史记录——私密数据 |
| `~/.ollama/`、`~/.cache/`、`~/.vscode-server/`、`~/.arduino15/`、`~/.local/`、`~/.npm/`、`~/.dotnet/` | 缓存 / 工具链 / 模型目录 |
| `~/.ssh/authorized_keys`、`~/.bash_history`、`~/.sudo_as_admin_successful` 等 | 登录与历史记录 |
| 整个 Linux 系统（Raspberry Pi OS、已装软件包、`/etc` 等） | 系统盘不是本次备份对象，重装系统即可 |

## 敏感信息处理记录

- `pi-local-ai/config/doubao.json`：原始 `app_id`、`access_token` **没有**提交，已替换为空字符串模板。该 token 此前以明文存于 SD 卡；清空 SD 卡后卡上不再有，但若卡曾经丢失或外借，仍建议到火山引擎控制台重置该 token。
- `smart-home/certs/*.key`：私钥未提交。
- 全量源码已用关键词扫描（`token/secret/password/api_key/private key/sk-/ghp_/AKIA/...`），除上述两处外未发现其它硬编码凭据；未发现手机号。
