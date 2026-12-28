# 树莓派本地 AI 语音助手（Ollama 对话 + Piper 播报 + 传感器告警）

在树莓派 4 上完全**本地离线**运行的两件事：

1. **对话**：文字或语音输入 → **Ollama**（`qwen2.5:1.5b`，temperature 0.4，看护人设“小康”）生成回复 → **Piper** 合成中文语音 → 扬声器播放；问天气时联网查 wttr.in，断网则诚实说明；
2. **主动告警**：**独立进程**持续读温湿度（DHT11 或模拟/文件），一旦越过阈值就立刻用 Piper
   合成告警语音并循环播报，**直到数值回到安全范围**为止。

**状态：文本/语音双向对话、I2S 播放、真实 DHT11 告警、Vosk ASR、**唤醒词免按键对话**全部验证通过（55 通过 / 0 失败 / 0 跳过，共 55 项）；用户级 systemd 自启已启用（enabled + Linger=yes，stop/start 验证通过）**。
语音输出、语音输入（`/voice`）、唤醒词触发、告警优先/抢占（含唤醒监听暂停/恢复）、真实传感器告警、后台 FIFO 触发、systemd 用户服务全部通过。
本次新增 Vosk 流式唤醒词监听（独立线程，`config/wake.json` 可配、`wake_stop/wake_start` 可暂停），并保留原有 `/voice` 手动触发。
**本轮新增声控打断（barge-in）**：播放回答时另开一路 `arecord` 只听短口令，命中后**开口→音箱安静中位 646 ms**
停播、丢弃未合成队列、关闭 LLM 流（§4.2.3 / §6.3）。

| 项目 | 实测值 |
|---|---|
| 硬件 / 系统 | Raspberry Pi 4 Model B Rev 1.4，4 核，7.8 GB RAM，Debian 13 + Python 3.13.5 |
| LLM | Ollama 0.40.4 + `qwen2.5:1.5b`（986 MB，temperature 0.4）。下表及 §6.3 的延迟数字是历史 **0.5b** 实测；1.5b 更稳、更会按“小康”人设回答，延迟略高 |
| TTS | Piper `zh_CN-huayan-medium`（60 MB）；模型加载 **7.3 ~ 9.0 s**（进程启动一次），此后 **RTF 0.34 ~ 0.38**（2.2 s 合成 0.8 s 语音） |
| ASR | Vosk 0.3.45 + `vosk-model-small-cn-0.22`（66 MB）；模型加载 **0.97 ~ 1.09 s**；识别首次约 **2.8 s**（Kaldi 首次解码初始化），复用缓存 recognizer + 预热后 **0.4 ~ 1.1 s**；Piper 合成 3 句测试语音 **3/3 全对**，置信度 0.988~1.0 |
| 语音闭环 | `/voice` 录音 4 s → ASR ~0.4~1.1 s（首次 ~2.8 s）→ LLM ~1.1 s → Piper ~0.9 s → I2S 播放 ~2.6 s；首次需等 Piper 模型加载 |
| 唤醒词 | Vosk 流式关键字检测（与 `/voice` 共用同一模型，不额外占内存）；长句在音频 **1.6 s** 处提前命中（整段 2.8 s），短句约 1.1 s；唤醒后 4 s 录音 → ASR → LLM → Piper → 播放，实测回合 **2.0~4.3 s**（不含 4 s 录音与播放，随首次解码/LLM 负载波动） |
| 唤醒 CPU | 静音时 VAD 不送 Vosk：**0.5% 单核 / 179 MB RSS**（树莓派 4）；解码语音时约 **30~100% 单核**（短句含 Kaldi 初始化更高），只在有人说话时发生；开流/预热一次性尖峰约 0.3~2.5 s |
| 播放 | **I2S / MAX98357A 出声**；1.01 s 测试音实测 1.01 s，Piper 语音 2.06 s 播完。**卡号会随枚举变化**：2026-12-01 开机为 `plughw:3,0`（`2` 是 3.5 mm 耳机口），历史日志里的 `plughw:2,0` 属于早先的枚举顺序；代码按卡名识别，日常用 `--audio-device auto`，详见 §7.1.1 ⑨ |
| 告警链路 | 超阈值 → 触发 **0.2 s** 内；`--alert-repeat 4` 时循环播报；恢复正常后**立即打断**当前播报，并取消尚未合成完的残留告警 |
| 告警抢占 | 正在播放的对话语音在 **3.80 s** 处被告警打断；告警期间 `/voice` 会被拒绝 |
| 打断（barge-in） | 播放中说“停下/停一下/别说了/闭嘴/安静”：开口→命中 **中位 642 ms**、命中→停播 **0~11 ms**，**开口→音箱安静中位 646 ms**（目标 <1 s）；首次（预热后）1.17 s，未预热 4.1 s；断流后不再产生 token |
| 资源占用 | 空闲主进程 **30.2 MB / 0.8% CPU**；加载 Vosk 后主进程 **178~182 MB**；TTS 进程 347 MB；Ollama 常驻 35 MB；**可用内存 4.4~5.0 GB**；SoC **42~54 °C** |
| 采样实时性 | AI 合成/说话期间，传感器进程采样间隔最大 **1.0 s**（设定 1.0 s） |
| 开机自启 | 用户级 systemd 三 unit 已 `enabled`，`Linger=yes`；`stop` 实测 **2.4~9.6 s**（修复信号死锁前会卡到 90 s 超时） |
| 硬件 | I2S 声卡 ✅、功放 ✅、Piper→I2S ✅；**INMP441 左声道 ✅ 2026-11-22 二次复测恢复正常**（说话 RMS -30.9 / 峰值 -1.4；安静 -54.6 / -20.6；放音回声峰值 RMS 8621、0 削波），详见 §7.3；**真实 DHT11 ✅**（BCM4，checksum 通过；读数在 **26~52 °C / 44~90%** 间波动，注意远离热源） |
| 麦克风输入 | 16 kHz **stereo 取左声道 + 3.0× 软件增益**（+9.5 dB，前 150 ms 淡入抹掉上电冲击）；同一段扬声器回放：左声道 RMS **-39.8 → -31.3 dBFS**、峰值 **-17.3 → -11.1 dBFS**；VAD 阈值 140（×2.5 本底）；ASR 置信度 **0.81 → 0.94**（同一段） |

---

## 1. 架构：为什么告警不会被 AI 卡住

```
                     ┌────────────────────────── 主进程（对话 + 编排） ──────────────────────────┐
  stdin ─ 你说话 ──▶ │  REPL 线程 ──▶ Ollama HTTP ──▶ 回复文本 ──┐                              │
                     │                                          │                              │
                     │  ┌──────────── alert-monitor 线程 ────────┴──────────────┐                │
                     │  │ 读传感器队列 → 阈值/迟滞判定 → 告警文本 → TTS 队列     │                │
                     │  └───────┬────────────────────────────────┬──────────────┘                │
                     │          │ 高优先级(告警) 低优先级(对话)     │                              │
                     │  ┌───────▼────────────────┐      ┌─────────▼──────────┐                    │
                     │  │ audio-player 线程      │◀─────┤ tts-reader 线程     │                   │
                     │  │ 优先级队列 + 可打断播放 │ wav  │ (收子进程结果)      │                   │
                     │  └───────┬────────────────┘      └─────────▲──────────┘                    │
                     └──────────┼──────────────────────────────────┼───────────────────────────┘
                                │ aplay (子进程)                    │ WAV 路径 / 文本
                     ┌──────────▼──────────┐            ┌──────────┴──────────────────┐
                     │ ALSA 3.5mm / HDMI   │            │ piper-tts 子进程             │
                     └─────────────────────┘            │ PiperVoice 常驻（加载一次）  │
                     ┌─────────────────────┐            └──────────────────────────────┘
                     │ sensor 子进程        │  ── 读数 ──▶ (队列) ──▶ alert-monitor
                     │ DHT11/sim/file 1 Hz │
                     └─────────────────────┘
```

**两个子进程 + 多个线程**，各自的职责互不干扰：

| 单元 | 类型 | 职责 | 为什么必须独立 |
|---|---|---|---|
| `sensor` | **进程** | 1 Hz 采样，读数投进队列（队列满则丢最旧，永不阻塞） | 无论 LLM 生成还是 Piper 合成，采样计时器都不受影响（实测最大间隔 1.0 s） |
| `piper-tts` | **进程** | 常驻加载 Piper 模型（7~8 s），按队列合成 WAV | 8 s 模型加载 + onnxruntime 线程池都不该拖慢对话/传感器 |
| `alert-monitor` | 线程 | 阈值 + 迟滞判定、循环播报、异常解除立刻打断并取消残留 | 与对话线程并发 |
| `audio-player` | 线程 | 优先级队列（**告警 0 / 对话 1**），告警可**抢占**正在播放的对话语音 | 告警必须能插队 |
| `wake-listener` | 线程 | 空闲时持有麦克风：`arecord` 16k mono 流 → 能量 VAD → Vosk 流式识别 → 命中唤醒词 → 释放麦克风并进入多轮会话 | 与告警/播放/传感器完全解耦；每 100 ms 检查告警门控，告警期间立即关闭麦克风 |
| `barge-watcher` | 线程 | **播放对话语音时**临时持有麦克风，只听 5 个短口令；命中后停播 + 丢队列 + 关掉 LLM 流 + 告别并回到唤醒聆听 | 用户必须能“说话打断”，但不能和唤醒监听抢设备（`_mic_busy()` 串行化） |
| REPL（主线程） | 线程 | 读取输入 → （`/voice` 时 Vosk 识别）→ Ollama → TTS | — |
| `control-fifo` | 线程 | 后台监听 FIFO：`voice` / `ask` / `wake_start` / `wake_stop` / `wake_status` / `wake_trigger` / `temp` / `status` / `stop` / `quit` | systemd 模式没有终端，也能触发语音/暂停唤醒 |
| Vosk ASR | 主线程/唤醒线程，按需 | `/voice` 与唤醒检测共用**同一个模型对象**；识别器缓存 + 静音预热，避免每次 2~3 s 的首次解码开销 | 惰性加载，不占常驻内存 |

> 语音对话产生的 TTS 仍使用 `kind="chat"`（优先级 1），告警始终是 `kind="alert"`（优先级 0）。
> 因此新增 `/voice` **没有改变**告警优先/抢占逻辑；告警期间的 `/voice` 会被拒绝或跳过对话。
>
> 唤醒监听同样遵守这条规则：`wake-listener` 每 100 ms 检查 `alert-monitor` 的 `active`；
> 告警一出现就关闭 `arecord` 并进入 `paused(alert)`，告警解除且播放结束后才重新打开麦克风。
> 唤醒回合本身也走 `voice_turn()`，录音前/识别后各有一次告警检查，告警期间不会调用 Ollama。

数据流一律「**只保留最新值**」：
* 传感器 → 主进程：`multiprocessing.Queue(maxsize=16)`，满了丢最旧；
* 合成结果 → 播放器：`heapq` 优先级队列，告警插队 + 被打断的语音立刻 `terminate()`；
* 合成任务：**双队列**（`hi`=告警 / `lo`=对话），告警先出；告警触发时还会丢弃**尚在排队**的对话文本。

> 已知限制：Piper 的合成调用是原生的，无法在**半句中间**打断；如果告警恰好在合成一段很长的
> 对话文本时到来，它最多等这段合成结束（本机约 1~2 s）。排队中的对话文本会被丢弃，用
> `--tts-max-chars`（默认 120 字）可以进一步压缩这个窗口。

---

## 2. 目录结构

```
pi-local-ai/
├── assistant/
│   ├── app.py         # 入口：CLI、进程/线程编排、REPL、/voice、/status、FIFO 控制
│   ├── config.py      # 所有配置项与路径解析
│   ├── events.py      # JSONL 事件日志（同时也是自检的证据来源）
│   ├── sensors.py     # 传感器**进程**：sim / dht11 / file（DHT bit-bang 已修正）
│   ├── alerts.py      # 阈值 + 迟滞 + 循环播报 + 解除取消残留
│   ├── tts.py         # Piper **常驻子进程** + 双队列客户端
│   ├── asr.py         # Vosk 离线 ASR（识别器缓存+预热）
│   ├── wake.py        # 唤醒词：能量 VAD + Vosk 流式检测 + 监听线程
│   ├── barge.py       # 打断：播放期间听短口令 → 停播/丢队列/取消 LLM
│   ├── digital.py     # 数字量：GPIO22/23/17 + LD2410B UART 解析（独立进程）
│   ├── mic.py         # arecord 录音 + 电平分析 + ASR 专用 16k 录音
│   ├── audio.py       # 播放后端（aplay / pyaudio / ffplay）+ 设备探测 + 优先级播放器
│   ├── llm.py         # Ollama HTTP 客户端（/api/chat，keep_alive 常驻）
│   ├── textnorm.py    # 朗读文本清洗：去 Markdown/URL/emoji、单位与标点口语化
│   └── sysinfo.py     # /proc 采样的 CPU / RSS / 负载 / SoC 温度
├── config/
│   └── wake.json      # 唤醒词、同音别名、录音时长、VAD/模糊阈值
├── tools/
│   ├── install.sh     # 一键安装：venv + Piper + Vosk 模型 + Ollama（无需 sudo）
│   ├── install_service.sh  # 用户级 systemd 自启（Ollama/助手/资源监控）
│   ├── voice.sh       # 通过 FIFO 触发后台 /voice
│   ├── wake.sh        # 唤醒状态/暂停/恢复/模拟触发/离线校准
│   ├── resource_monitor.sh # 每 5 分钟写 logs/resources.log
│   ├── start_ollama.sh / stop_ollama.sh
│   ├── run.sh         # 启动助手
│   ├── bench_barge.py # 打断延迟基准：离线合成 / 真麦克风自激检查
│   ├── mic_level.py   # 双声道实时 RMS 电平表（判断“喊话没反应”是电平还是唤醒问题）
│   └── selftest.py    # 验收自检（阶段 A~H，含唤醒词/免按键闭环）
├── test_do_sensors.py # GPIO22/23/17 + LD2410B UART 实时测试
├── models/            # Piper 语音 + Vosk ASR + Ollama 模型（安装脚本下载）
├── vendor/ollama/     # 用户态 Ollama（不写 /usr/local）
├── logs/              # run-*/、selftest-*/、resources.log、events.jsonl
└── requirements.txt
```

---

## 3. 安装（一键，无需 sudo）

```bash
cd ~/.cline/data/workspaces/chat/pi-local-ai
./tools/install.sh                # venv + Piper + Vosk + Ollama + 模型
```

脚本会做 7 件事，并且**可重复执行**（已满足的步骤自动跳过）：

1. 依赖自检（python / aplay / curl / zstd / unzip / libportaudio）；
2. 建 `.venv` 并安装 `piper-tts`、`vosk`、`requests`（会顺带装 onnxruntime、numpy）；
3. 下载 Piper 中文语音 `zh_CN-huayan-medium`（onnx 60 MB + json）；
4. 下载 Vosk 中文小模型 `vosk-model-small-cn-0.22`（zip 42 MB → `models/asr/`，解压 66 MB）；
5. **用户态**安装 Ollama 0.40.4（下载 `ollama-linux-arm64.tar.zst` 1.5 GB → `vendor/ollama/`，2.1 GB）；
6. 启动 Ollama（`OLLAMA_MODELS=models/ollama`）并 `pull qwen2.5:1.5b`（986 MB）；
7. 打印环境自检报告（Ollama 连通性、piper/vosk 可导入、可用 ALSA 设备）。

单独控制 Ollama：

```bash
./tools/start_ollama.sh    # 后台启动（日志 logs/ollama_serve.log）
./tools/stop_ollama.sh
curl -s http://127.0.0.1:11434/api/tags | head -c 200
```

> **开机自启**用用户级 systemd（不需要 root 建系统服务）：
> `./tools/install_service.sh` 会创建 Ollama、助手后台进程、资源监控三个 unit。
> 详见 §4.4。旧版的 `./tools/start_ollama.sh --install-autostart`（用户 crontab）只用于
> 没有用户级 systemd 的系统；`install_service.sh` 会顺手删除这条旧 crontab，且
> `start_ollama.sh --install-autostart` 在检测到 systemd unit 已启用时会拒绝写入，
> 避免两者抢占 11434 端口。

### 3.1 本机环境的三个特殊处理（否则会踩坑）

| 现象 | 原因 | 本项目的处理 |
|---|---|---|
| `ollama` 命令不存在 / 不想污染系统 | 本机没有系统级 Ollama | 解压官方 arm64 包到 `vendor/ollama/`，用户态运行（systemd 用户服务），模型存 `models/ollama` |
| `huggingface.co` 连不上（DNS 被解析到 199.59.148.15，无响应） | 网络对 HF 做了拦截 | 语音模型改从镜像 `hf-mirror.com` 拉取（官方 piper-voices 仓库，同一份文件） |
| 播放报 `audio open error: Unknown error 524` | 无 HDMI 时 ALSA `default` 设备打不开 | `audio.py` 会**依次探测** `plughw:2,0`（3.5 mm）→ `plughw:1,0` → `plughw:0,0` → `default`，选中第一个能开的设备（本机 = `plughw:2,0`）；也可 `--audio-device` 指定 |
| `pyaudio` 装不上 | 缺 `portaudio19-dev` 头文件，且没有 sudo | 播放默认走 **`aplay`**（ALSA 命令行，Pi OS 自带、无需编译）；若你的环境能 `sudo apt install python3-pyaudio`，`--audio-backend auto` 会自动优先用 pyaudio |

---

## 4. 使用

### 4.1 交互对话（推荐）

```bash
./tools/run.sh
```

```
你> 今天天气怎么样
  AI 我无法联网查询天气，但可以说说本地的温度和湿度。   (llm 1.4s, 12 tok)
  🔊 speak_done <chat> (3.3s)
你> /temp 45 90
  🔴 [ 12.0s] alert_raise temperature_high 45.0 越过阈值 32.0
  🔊 speak_start <alert> '警告，温度过高，当前温度 45.0 摄氏度…'
你> /status
  ── 状态 ─────────────────────────────────────────────
  传感器: 源=inject 最近=45.0°C / 90.0%  采样=12 次
  告警  : 当前=['temperature_high', 'humidity_high']  触发=2 解除=0 ...
  TTS   : pid=5843 就绪=True 合成=3 错误=0 模型加载=7.4s
  音频  : 后端=aplay 设备=plughw:2,0 播放=1 累计=5.3s 失败=0
  资源  : main pid=5839 RSS=30.1MB CPU=0.6% 线程=6
  ─────────────────────────────────────────────────────
```

REPL 命令：`/help` `/status` `/temp 45 [湿度] [次数]`（注入超阈值读数，走**真实**告警链路）
`/voice [秒]`（录音→Vosk 识别→对话→播报）`/say 文本`（只做语音合成+播放）
`/mic [秒]`（只看麦克风电平）`/stop`（立即静音）`/reset`（清空对话历史）`/quit`。

### 4.2 语音对话（半双工，`/voice`）

```bash
./tools/run.sh
```

```
你> /voice 4
  🎙 录音 4s -> 16k_stereo_s16（来源=manual）
  🗣 识别: '你好今天天气怎么样' (置信度=0.988, 2789ms)
  你 你好今天天气怎么样
  AI 天气不错，今天阳光明媚。  (llm 1.1s, 8 tok)
  🔊 speak_done <chat> '天气不错，今天阳光明媚。' (2.6s)
```

- `/voice` 默认录 **4 秒**，可写 `/voice 6`；录音结束才开始识别，属于**半双工**。
- `/voice file /path/test.wav` 用已有 WAV 测试完整闭环（不需要现场说话）。
- `--voice-test /path/test.wav` 启动后直接跑一次闭环并退出（自检用）。
- 告警进行中会拒绝新的 `/voice`，保证告警优先；识别/思考期间若告警触发，也会跳过本次对话。
- 后台服务模式用 `./tools/voice.sh 4` 通过 FIFO 触发（见 §4.4）。

### 4.2.1 免按键：唤醒词 / 持续聆听（本轮新增）

启动时加 `--wake`（后台 service 已默认加上），或把 `config/wake.json` 的 `enabled` 改成 `true`：

```bash
./tools/run.sh --wake                 # 交互模式，同时保留 /voice
./tools/run.sh --wake --wake-seconds 4
```

对着麦克风说 **“小康 小康”**（当前唯一唤醒词），系统会先播报“我在，请讲。”（`config/wake.json` 的 `ack_text` 可改，
`ack=false` 可关闭），播报结束才打开麦克风等待你说话；然后走原有的 `Vosk → Ollama → Piper → I2S` 闭环；
说完后回到聆听状态，说“停下来/别说了”会立即停播并回到唤醒聆听。说其它内容时保持安静，只有识别文本命中唤醒词才会触发。

**配置：`config/wake.json`（不需要改代码）**

```json
{
  "enabled": true,
  "words": [
    {"phrase": "小康 小康", "aliases": ["小康小康", "小抗小康", "小抗小抗"]}
  ],
  "ack": true,
  "ack_text": "我在，请讲。",
  "seconds": 4.0,
  "cooldown": 1.2,
  "fuzzy": 0.75,
  "partial_hits": 2,
  "vad": true,
  "vad_rms": 140,
  "vad_factor": 2.5,
  "stats_interval": 10.0
}
```

* `words`：唤醒词；当前只保留 **“小康 小康”**，`aliases` 是 Vosk 实际可能输出的同音写法。
  如果 Vosk 把“小康”识别成其他同音写法，用
  `./tools/wake.sh test 你的录音.wav`（或 `./.venv/bin/python -m assistant.app --wake-test x.wav`）
  检查；加 `--wake-debug` 可在 `events.jsonl` 里看到 `wake_heard`。
* `ack` / `ack_text`：唤醒后先播报的应答（默认“我在，请讲。”）；播报结束才打开麦克风。
  最多等待 **5 秒**（`--wake-listen-timeout`）。有语音时按 VAD 停顿自动结束录音，同一次唤醒内可以连续追问；
  5 秒无人说话或用户说“再见/结束/拜拜/不用了”时，播报超时提示并清空会话历史。
* `seconds`：旧的固定录音路径用于自检；正常唤醒会话使用 VAD 端点检测。
* `fuzzy`：模糊阈值（1.0 = 只认别名精确匹配）；`partial_hits`：连续多少次中间结果命中才触发，
  默认 2，用来压掉一次性的误识别。
* `vad` / `vad_rms`：能量门控。**静音不送 Vosk**，这是空闲 CPU 只有 0.5% 的关键；
  `vad_rms` 是绝对能量下限（默认 **140**，已按 3× 麦克风增益调整），房间噪声大时调高。
* 麦克风输入默认是 **16 kHz stereo 取左声道 + 3.0× 软件增益**（+9.5 dB）；INMP441 只驱动
  左声道，用 `plughw` 录 mono 会平均掉右声道的静音、损失约 6 dB，所以这里不用 mono。
  录到的前 **150 ms** 会淡入（`--mic-settle`）：voiceHAT 卡上电瞬间有一个 DC 冲击，
  实测首块峰值可达 **32767（已削波）、RMS 5892**，而房间本底只有 RMS≈70；
  这段冲击会让峰值限制把增益悄悄压到 ~1.1×（“录出来声音很小”的真正原因），
  也会误触发 VAD。淡入后首块是 **峰值 225 / RMS 68** 的正常本底。
  觉得仍偏小可 `--mic-gain 4~5`（上限 16，`>6` 明显失真）；增益内置峰值限制 + 硬限幅，不会回绕。
* 优先级：`config/wake.json` < 环境变量 `PI_WAKE_*` < 命令行 `--wake-*`。
* 环境变量示例：`PI_WAKE_ENABLED=1 PI_WAKE_WORDS=小康 小康 ./tools/run.sh`
  （环境变量只给“词”，别名仍以文件为准）。

**暂停 / 恢复 / 查看（后台服务）**

```bash
./tools/wake.sh status     # 状态、词、触发/丢弃次数、该线程 CPU；同时写 logs/wake-state.json
./tools/wake.sh stop       # 等价 wake_stop：立即关闭麦克风，空闲 CPU ≈ 0，/voice 仍可用
./tools/wake.sh start      # 等价 wake_start：重新打开麦克风
./tools/wake.sh trigger    # 模拟一次命中（不喊唤醒词），走完整唤醒对话
./tools/wake.sh test x.wav # 离线校准：这个 WAV 会不会命中
```

交互模式还可用 `/wake on`、`/wake off`、`/wake status`、`/wake trigger`。
FIFO 直接写也可以：

```bash
printf 'wake_stop\n'  > /run/user/$(id -u)/pi-local-ai.fifo
printf 'wake_status\n' > /run/user/$(id -u)/pi-local-ai.fifo
```

**行为与优先级**

1. 唤醒监听在独立线程 `wake-listener` 中；麦克风由它持有，传感器/告警/TTS/播放器都不受影响。
2. 命中后先关闭 `arecord` 再录音，避免同一 ALSA 设备被打开两次；录音结束才识别（仍是半双工）。
3. 唤醒后 5 秒内没有语音或识别为空 → `voice_empty` + `wake_discarded`，**不会调用 Ollama**。
4. 录音/识别期间告警触发 → 跳过本次对话；告警监听期间 `wake-listener` 进入 `paused(alert)`，
   告警解除且播放结束后自动恢复。正在播放任何语音时也不会打开麦克风（防止自触发）。
5. 原有 `/voice`、`/voice file`、`voice.sh` 完全保留；手动触发和唤醒触发用同一把录音锁串行化。
6. 唤醒路径的录音前静音保护缩短为 **0.15 s**，并在 Vosk 首次初始化前增加 **0.15 s**
   稳定延时，给 `arecord`/ALSA 留出启动时间，避免丢掉唤醒后的首段音节。
7. 空闲聆听实测 **0.5% 单核 / 179 MB RSS**；有人在说话、Vosk 解码时约占 **30~100% 单核**；
   一次唤醒回合的 ASR 实测 **0.43~1.1 s CPU**（首次含 Kaldi 初始化会接近 2~3 s）。
   不需要时执行 `wake_stop` 可把这段 CPU 降到约 0。

> **本机注意**：当前真实 DHT11 靠近热源时读数会到 **50 °C 以上**，高于默认阈值 32 °C，
> 告警会一直处于 active，唤醒监听会**正确地**保持 `paused(alert)`。调试唤醒时先把
> `--temp-high` 设到实际读数之上，或先用 `--sensor sim`；这不是唤醒失灵。

### 4.2.2 口语化回答与 TTS 文本清洗（本轮新增）

* **LLM 语音专用提示词**：人设正文在 `config/persona.py`（`XIAOKANG_SYSTEM_PROMPT`），
  `Config.system_prompt` 在其后追加本地小模型规则，要求 1~3 句、总共不超过 60 字、先给结论，
  禁止 Markdown/标题/列表/代码/表情/链接，不要重复问题或客套开场；信息不足时用一句话反问。
  `temperature=0.4`、`num_predict=80`，减少跑题和长篇输出。云端豆包注入的是同一段人设
  （见 §4.2.4「人设注入」），所以联网与断网时是同一个“小康”。
* **两层清洗**：`assistant/textnorm.py` 的 `normalize_for_speech()` 先清洗 LLM 回复
  （同时写入对话历史，避免模型继续模仿 Markdown），TTS 的 `speak()` 再清洗一次，覆盖唤醒应答
  和告警文本。清洗内容包括：代码块/行内代码、Markdown 标记、列表符号、链接/URL、HTML、emoji；
  ASCII 标点转中文标点；`80%`、`26.5℃`、`km/cm/kg/ml` 等单位和百分比口语化；合并重复标点；
  超过 `--tts-max-chars` 时优先在句号/问号/逗号处截断。
* **可听日志**：`chat_reply` 同时记录 `text`（实际朗读）和 `raw_text`（模型原文）；
  `tts_normalize` 记录 TTS 前的二次清洗；`speak_request` 的 `raw_text` 仅在有变化时出现。
* **更清楚的默认音色**：`--length-scale 1.08`（略慢）、`--tts-volume 0.9`（预留峰值余量，
  避免削波），仍使用 `zh_CN-huayan-medium`，输出采样率 22.05 kHz，由 `aplay` 自动重采样到
  `plughw:3,0` / I2S 声卡。

### 4.2.3 打断（barge-in）：说话就能让助手闭嘴（本轮新增）

播放回答期间，`barge-watcher` 线程临时接管麦克风，只听 5 个短口令
（默认 `停下 / 停一下 / 别说了 / 闭嘴 / 安静`，`--barge-words` 可改）。命中后立刻做五件事：

1. 杀掉 `aplay`（`speak_stopped`；回调内停播调用实测 **0~11 ms**，端到端见下表）；
2. 丢弃 TTS 队列里还没合成的句子（`tts.drop_pending`）；
3. 关闭正在生成的 LLM 流（`llm_cancelled`，HTTP 连接直接断掉，不再白算 token）；
4. 抬高 TTS 的 sid 下限：晚到的合成回调只记 `speak_skipped`，**不会**再念半句
   （否则会出现“已经打断了，两秒后又诈尸念一句”）；
5. 播报一句简短告别（默认“好的，我先退下。”，`--barge-farewell-text` 可改，
   `--no-barge-farewell` 可关），播放完自动回到唤醒聆听（`wake_barge_exit` → `wake_listening`）。

被打断的播放会计入播放器的 `stopped` 计数（`summary.audio.stopped`，与 `played` 分开），
所以 `--ask`/脚本模式不会因为**第一句就被打断**而一直等“播完”（修复：之前会卡到超时）。

**没有回声消除，所以判据必须保守**（详见 `assistant/barge.py` 顶部说明）：

* **只做精确匹配**（`fuzzy=1.0`：口令必须原样出现在 Vosk 的中间结果里）。
  两字动词做模糊匹配会天天误触发；`停下来`、`别说了吧` 这种带尾巴的照样命中，
  因为判据是“包含”。
* **能量门更高**：`--barge-rms 300`（唤醒是 140），且 `max(300, 本底 × 2.5)`。
  同一张卡的音箱回声通常只有 100~200，用户凑近说话能到 2000~9000。
* **只在播放时占麦克风**：播放结束再守 `--barge-linger 1.0` 秒就释放（句间停顿不丢窗口），
  之后唤醒监听 / `/voice` 立刻能拿回设备。`Assistant._mic_busy()` 把这段 linger 也算作忙，
  否则唤醒监听会和 `arecord` 抢同一设备（ALSA 报 `Device or resource busy`）。
* **启动即预热**：`barge_spotter` 在开机时加载识别器并喂 1 s 噪声，把 Kaldi “第一次真实
  解码”的代价（Pi 4 约 2 s）提前付掉。不预热时第一条回答的打断会慢到 4.1 s，
  预热后首次 1.17 s、稳态 0.64 s。

**实测**（`tools/bench_barge.py`：口令用 **WAV 代替麦克风**馈入，真 Vosk 解码、
真 `AudioPlayer` + `aplay` 播放回复、真回调顺序；Pi 4，3 次。声学回声由
`--echo-check` 单独验证，见 §6.2）：

| 指标 | 3 次（ms） | 说明 |
|---|---|---|
| 开口 → 命中 | 633 / 642 / 1189（中位 **642**） | 两个字 + Vosk 中间结果；第 1 次含进程内首次解码 |
| 命中 → 停播 | 0~1（`--backend silent`）；真 `aplay` 下 **5~11** | 杀播放 + 丢弃队列 |
| **开口 → 音箱安静** | 637 / 646 / 1192（中位 **646**） | 目标 <1 s ✅ |
| 首次（未预热 / 预热后） | 4124 / 1173 | 只影响开机后第一句 |

`--barge-partial-hits 1` 和默认 2 的延迟一样（646 vs 642 ms）：命中发生在同一个中间结果里，
所以保留 2（更抗回声）。

> 注意：基准里“麦克风”是 WAV 文件（否则无法重复），`--backend` 只决定**播放**是真 `aplay`
> 还是无声（`silent`）。真麦克风 + 真放音的自激/回声检查是 `--echo-check`，两者不能互相替代。

**命令行 / 演示**

```bash
./tools/run.sh --no-barge                      # 关掉打断，回到旧行为
./tools/run.sh --barge-rms 420 --barge-linger 0.5
./.venv/bin/python tools/bench_barge.py                    # 3 次测量（口令 WAV 代替麦克风，真放音）
./.venv/bin/python tools/bench_barge.py --echo-check 8     # 真麦克风 + 真放音，看会不会自激
# 没有可用麦克风也能复现整条链路（用录音代替麦克风）：
./tools/run.sh --barge-source file:logs/bench-barge/stop_pad.wav
```

调参只看 `barge_level` 事件里的 `peak_rms`：它是播放期间麦克风听到的峰值。

**本机回声实测（2026-11-22，`tools/bench_barge.py --echo-check 8`，真麦克风 + 真放音、
无人说话）**：`peak_rms` **8621**（门限 300）；逐 100 ms 块在 **300~11000** 之间，
最大瞬时峰值 **27669（-1.5 dBFS）**，**0 个削波样本**；`误触发=0`。

这说明一件重要的事：**能量门限不是回声消除**。播放期间回声远高于 `barge_rms`，
VAD 必然一直“开着”，Vosk 一直在解码自己的回声；不误触发靠的是**精确口令匹配**
（回声里没有“停下”这个词）。所以：

* 人喊“停下来”能不能打断，取决于**人声是否盖过音箱回声**——靠近麦克风、
  或把 `--tts-volume` 降到 0.6~0.7（回声按比例下降），比调门限有效得多；
* 如果出现“自己把自己打断”（TTS 内容里恰好有口令），正确做法是**降低 `--tts-volume`**
  或换更长的口令（`--barge-words 停一下别说了`），而不是抬高 `--barge-rms`
  （回声 8621 远高于任何合理门限，抬门限只会连人声一起挡掉）。

**人工验收（唯一必须由人做的一步：喊口令）**

```bash
# 1) 先热身：让 ollama/TTS 把模型读进内存（否则首句要等 30 s+）
./tools/run.sh --ask "你好" --no-barge

# 2) 正式测试：回复较长，留出喊话时间；音量默认 0.9，喊不住就降到 0.7
./tools/run.sh --ask "请用五句话介绍树莓派" --tts-volume 0.8

# 3) 另开一个终端盯事件（可选；控制台本身也会打印 barge_* 事件）
tail -f "$(ls -td logs/run-* | head -1)/events.jsonl" | grep -E 'barge_|speak_done'
```

在它开始念的时候，**对着麦克风大声喊“停下来”**（离 INMP441 20~30 cm，正常偏大音量即可）。
期望看到顺序：`barge_heard('停下来')` → `barge_in(cancelled=true, farewell_id>0)` → `barge_farewell`
→ `barge_stopped` → `speak_done(interrupted=true)` → `speak_skipped` → 告别语播完后
`wake_listening`。延迟看 `barge_in` 里的
`latency_ms`（命中→停播，目标 < 20 ms）与 `barge_heard.at_s`（开口→命中，实测 0.6~1.2 s）。
没有命中时按顺序排查：`barge_level.peak_rms` 有没有升到几千（没人声=麦克风没收到）→
`barge_heard` 里的 `heard` 实际识别成什么（Vosk 听成了别的词）→ 提高音量重喊/换
`--barge-words 停一下`（三个字更容易被小模型识别）。

### 4.2.4 在线语音：豆包实时对话 + 自动回退本地（本轮新增）

`--online` 把语音链路切成**混合模式**：唤醒词仍然 100% 本地识别（Vosk，不上传任何音频），
命中后才建立 WebSocket 把音频实时送到豆包做「识别 + 对话 + 合成」，一句话没说完就能开始回答；
云端不可用（断网 / 凭据错 / 服务端报错）时，**同一次唤醒**立刻回退到本地引擎
（Vosk + Qwen + Piper），功能和音色都不断档。

```bash
# 1) 凭据放配置文件（一次写入，之后不用每次 export；权限自动 0600）
./.venv/bin/python tools/doubao_creds.py --app-id "你的 App ID" \
    --token "你的 Access Token"
#    等价于手工编辑 config/doubao.json：{"app_id": "...", "access_token": "..."}
#    环境变量仍然优先（临时换账号时 export 一下即可），也可以
#    DOUBAO_CONFIG=/path/other.json 指向别的文件。
#    查看当前生效的凭据（打码）：tools/doubao_creds.py --show

# 2) 混合模式启动（其余参数与本地模式完全一致）
./tools/run.sh --online --wake

# 3) 只验证云端链路（录音 3 秒 → 上传 → 播放回答 → 打印识别结果）
./.venv/bin/python test_doubao_ws.py --seconds 3

# 4) 不联网自检全双工音频（帧数 / RMS / 播一段 660 Hz）；出问题先跑这个
./.venv/bin/python tools/duplex_check.py --seconds 2 --tone

# 5) 没有凭据也能验证云端协议：本地假服务端 + 同一个测试脚本
./.venv/bin/python tools/fake_doubao_server.py --serve --seconds 60 &
DOUBAO_APP_ID=fake DOUBAO_ACCESS_TOKEN=fake DOUBAO_WS_URL=ws://127.0.0.1:18765 \
    ./.venv/bin/python test_doubao_ws.py --text 你好 --no-play --trace
./.venv/bin/python tools/fake_doubao_server.py    # 不加 --serve = 一次性自检 DoubaoClient

# 6) 终端文本是否真的走云端 + 云端会话期间本地唤醒词是否完全静默
#    + 回答文本帧（真机 550 片段 / 351 整句，模拟端 500 / 350）合并是否正确
./.venv/bin/python tools/cloud_text_check.py      # 声卡被占用时自动用 NullDuplex
```

> 退出码：`0` 成功（拿到了回答语音）、`2` 连上了但没收到音频、`1` 失败（缺凭据 / 网络 / 服务端报错）。
> 录音结束会打印 `RMS`（`<100` 说明麦克风没收到声音），回答另存到 `logs/doubao-test.wav`
> （24 kHz 单声道，可以直接拷到电脑上听）。只测云端对话不测麦克风：`--text "你好"`。

**状态机（单线程，任何时刻只有一套音频流持有声卡）**

| 状态 | 做什么 |
|---|---|
| `IDLE` | 48 kHz 全双工采集 → 3:1 抽取成 16 kHz → Vosk 只在本地找唤醒词，**不联网** |
| `ACK` | 用本地 Piper 播“我在，请讲。”；必须播完再连云端，否则应答会被当成用户提问 |
| `CONNECTING` | TCP 443 探测 → WebSocket 握手 → `StartSession`（模型/音色/人设/端点检测） |
| `STREAMING` | 每 20 ms 发一个 640 字节的 16 kHz 帧（没录到也发静音，喂饱服务端 VAD）；**本地 Vosk 完全不参与** |
| `SPEAKING` | 收到 24 kHz PCM 立即 2 倍上采样到 48 kHz 排队播放，播放缓冲排空后回到 `STREAMING` |
| `FINISHING` | 静默满 10 秒 / 超过单次会话上限 / 终端来了文字 → `FinishSession` 后关闭连接 |

**行为细节**

1. **插话（barge-in）只由云端 VAD 决定**：服务端 `ASRInfo` 一到达就丢弃本地未播音频；
   `enable_conversation_truncate` 同时让云端把“没被听到的回答”从上下文里截掉，下一轮不会接着念。
2. **本地唤醒词不再打断云端**：`STREAMING`/`SPEAKING` 期间根本不喂 Vosk（`spotter.feed`
   调用次数为 0），所以“小康小康”不会触发 `FinishSession`。想打断云端播报就直接说话——
   云端 VAD 会停掉 TTS（日志 `doubao_cloud_barge_in`），这是唯一入口。
3. **终端文字也走云端**：`--online` 下在 REPL 输入的文字转成 `ChatTextQuery`（501）发给豆包，
   云端返回的 `TTSResponse` 用同一条 48 kHz 输出流播放，终端打印 `小康> …`；
   只有云端真的失败（`ok=False`）才回退本地 Qwen，并打印一行原因。
   语音会话进行中收到文字会先结束当前语音回合（`doubao_text_preempt`），再回答文字。
4. **空闲关会话**：连续 `DOUBAO_IDLE_TIMEOUT`（默认 10 s）没有识别/合成活动就主动结束会话，
   不白占云端并发额度；`DOUBAO_MAX_SESSION`（默认 120 s）是单次会话硬上限。
5. **回退判定**：连不上、握手失败、`SessionFailed`、断流、超时都算失败；回退时不再重复播唤醒应答，
   直接进入本地 `record → Vosk → Ollama → Piper`，并写 `doubao_fallback` 事件标注原因。
6. **告警优先级不变**：会话期间告警线程被挂起（`alarm_suspended`），`exit_voice()` 后恢复；
   告警正在响时唤醒监听照旧 `paused(alert)`。
7. **本地播放/云端播放互斥**：云端播放用 PortAudio 输出流，会话结束立刻 `close_output()` 把
   ALSA 节点还给 `aplay`（告警、`/say`、`/voice` 都不受影响）。

**凭据来源（`assistant/doubao.py:DoubaoConfig.from_env`）**

优先级：真实环境变量 > `$DOUBAO_CONFIG` > `config/doubao.json` > `.env`。
`config/doubao.json` 里可以写短键（`app_id` / `access_token` / `secret_key`）或完整变量名
（`DOUBAO_WS_URL`、`DOUBAO_MODEL` …）；`.env` 写法（`export DOUBAO_APP_ID=...`）也认。
写入用 `tools/doubao_creds.py`，文件权限 0600，令牌只在日志里出现 `mask_token()` 形式。

| 变量 | 默认 | 说明 |
|---|---|---|
| `DOUBAO_APP_ID` / `DOUBAO_ACCESS_TOKEN` | — | **必填**（环境变量或 `config/doubao.json`）；缺失时 `--online` 打印警告，并自动回到本地唤醒词 + 本地引擎（等同不加 `--online`） |
| `DOUBAO_CONFIG` | 空 | 指向另一个凭据文件（不设时用 `config/doubao.json`，没有则看 `.env`） |
| `DOUBAO_SECRET_KEY` | 空 | 仅保存，不参与握手 |
| `DOUBAO_MODEL` | `1.2.1.1` | 端到端模型版本（控制台里的版本号，不匹配会直接报错） |
| `DOUBAO_SPEAKER` | `zh_female_vv_jupiter_bigtts` | 音色 |
| `DOUBAO_SYSTEM_ROLE` / `DOUBAO_SPEAKING_STYLE` | `config/persona.py` 的“小康” / `温和、语速慢` | 人设 / 说话风格；**显式置空**（`DOUBAO_SYSTEM_ROLE=`）＝不注入，交给控制台配置 |
| `DOUBAO_CHARACTER_MANIFEST` | 空 | 仅 SC 版本模型使用的人设字段（留空时用 `DOUBAO_SYSTEM_ROLE` 的值） |
| `DOUBAO_BOT_NAME` | `小康` | 助手自称 |
| `DOUBAO_CITY` | 空 | 会话上下文里的城市（天气类问题用） |
| `DOUBAO_IDLE_TIMEOUT` | `10` | 静默多少秒后结束会话（最小 3） |
| `DOUBAO_MAX_SESSION` | `120` | 单次会话上限（秒） |
| `DOUBAO_END_WINDOW_MS` | `1200` | 服务端判定“说完了”的静音窗口 |
| `DOUBAO_TRUNCATE` | `true` | 打断后丢弃未播文本（`enable_conversation_truncate`） |
| `DOUBAO_CONNECT_TIMEOUT` | `8` | 握手超时（秒） |
| `DOUBAO_WS_URL` / `DOUBAO_RESOURCE_ID` / `DOUBAO_APP_KEY` | 官方默认 | 一般不用改 |

> 令牌不写日志、不进启动横幅：`doubao_router_start` 里只出现 `mask_token()` 后的前 4 位。

**人设注入（云端与本地共用同一份“小康”）**

人设正文只有一份，放在 `config/persona.py`（`XIAOKANG_SYSTEM_PROMPT`，201 字），两条链路都从这里取：

| 链路 | 注入位置 | 说明 |
|---|---|---|
| 本地 Qwen（断网/无凭据） | Ollama `messages[0]`，`role="system"` | 内容 = 人设 + `LOCAL_EXTRA_RULES`（本地小模型的 60 字/禁 Markdown/数据使用规则），见 `assistant/config.py:Config.system_prompt` → `assistant/llm.py:_messages` |
| 云端豆包（O 版本，`DOUBAO_MODEL=1.2.1.1`/`O`） | `StartSession.dialog.system_role` | 另加 `bot_name="小康"`、`speaking_style="温和、语速慢"` |
| 云端豆包（SC 版本，`DOUBAO_MODEL=SC_…`） | `StartSession.dialog.character_manifest` | SC 版本不认 `system_role`，两套字段同时出现会被服务端判参数错误，所以按模型名二选一（`config/persona.py:doubao_dialog`） |

* **实时传感器数据仍然只进当轮 user 消息**（`【实时环境数据】…`），system 人设逐轮字节不变——
  这是 Ollama prompt cache 命中的前提（改了 system 提示词，每轮都要重新评估 ~360 token，本机实测 +20 s）。
  `tools/cloud_text_check.py` 的第 1 步会断言这个分工（system 里不许出现传感器数值）。
* **改完人设怎么验证**：`./.venv/bin/python tools/cloud_text_check.py`（离线，含 5 项检查：
  本地 system/云端 dialog/SC 分支/关闭开关/假服务端收到的线上载荷），
  `./.venv/bin/python tools/fake_doubao_server.py`（自检会打印 `StartSession dialog: bot_name='小康' system_role=201字 …`）。
* **日志怎么看**：`doubao_session_start` / `doubao_text_query` 事件里带
  `bot_name`、`persona_field`（`system_role` 或 `character_manifest`）、`persona_chars`（0 = 未注入）。
* **想临时关掉人设**：本地 `--system-prompt=""`（连 system 消息都不发，实测回答变回
  “我是来自阿里云的大规模语言模型，我叫通义千问”），云端 `DOUBAO_SYSTEM_ROLE=`（显式置空）。
  `--system-prompt` 的默认值不在 `--help` 里展开（511 字会把帮助刷屏），只在帮助文字里点名
  `config/persona.py`。

**`--doubao-audio-device` 怎么解析**（PortAudio 里根本没有 `plughw:` 这个名字）

| 写法 | 解析成 | 说明 |
|---|---|---|
| `auto`（默认） | 名字含 `voicehat` 且真的能开 48 kHz 单声道双向的设备 | 本机实测两次都不一样：ALSA 卡 2 → PortAudio **索引 0**（11-30）、ALSA 卡 3 → 索引 **1**（12-01）。所以别记索引，用 `auto` 或 `plughw:<卡号>,0` |
| `plughw:2,0` / `hw:2,0` | 名字里含 `(hw:2,0)` 的那一项 | `arecord -l` 的卡号可直接抄过来；`plughw:` 不会被 PortAudio 列出，只能这样翻译 |
| `voicehat` | 名字片段，不区分大小写 | 与 `googlevoice`、I2S 卡名都能命中 |
| `2` | 先当 PortAudio 索引；开不了再当 **ALSA 卡号** 2 找 `(hw:2,0)` | 报错会同时说明两种解释为什么失败 |
| `default` / `pulse` / `sysdefault` | 等同 `auto` | PortAudio 从不列出这些伪设备 |

**排错（只列实测遇到的）**

| 现象 | 原因与处理 |
|---|---|
| `打开麦克风失败 … Invalid sample rate` | voiceHAT 只接受 **48 kHz**（`paInvalidSampleRate`），不要改 `duplex.RATE`；换设备用 `--doubao-audio-device` |
| `没有可用的 48 kHz 双向音频设备（card 2 的采集 PCM 被 pid … arecord … 占用）` | 麦克风被独占：常驻的 `pi-local-ai.service`（或手动 `arecord`）开着采集节点，PortAudio 就把这张卡报成 `max_input_channels=0`。`./tools/run.sh --online` 会先 `systemctl --user stop` 该 unit、退出时再 `start`；手动跑 `assistant.app` 时先 `systemctl --user stop pi-local-ai`。不想让它动服务：`PI_LOCAL_AI_KEEP_SERVICE=1`（unit 名不同用 `PI_LOCAL_AI_UNIT=xxx.service`） |
| `ALSA 设备 hw:2,0 不可用（PortAudio 没有列出这张卡）` | 卡号变了或卡没加载：`arecord -l` 看真实卡号，再用 `--doubao-audio-device plughw:<卡号>,0`；也可以写名字片段 `voicehat` |
| PortAudio 索引和 `arecord -l` 的卡号对不上 | 正常：PortAudio 只列“能打开”的设备，而且卡号会随启动顺序变化（本机 11-30 卡 2 = 索引 0，12-01 卡 3 = 索引 1）。所以要把卡号交给 `plughw:2,0` 这种写法（`hw:N,M` 会被翻译成名字里的 `(hw:N,M)`），别用裸数字 |
| `采集 0 帧` / `RMS < 100` | 先跑 `./.venv/bin/python tools/duplex_check.py --seconds 2 --tone`：帧数对 → 麦克风被别处占用（正在跑的 `arecord`、浏览器）或没插好，`fuser -v /dev/snd/*` 看谁占着 |
| 连上后一帧都收不到、之后流就死了 | 音频回调里做重活会把 ALSA 环缓冲顶爆。numpy/scipy 与 polyphase 滤波器已在 `open_input()` / `open_output()` 里预热，**不要在回调里 import** |
| `error code 401/403` 或 `SessionFailed` | `DOUBAO_APP_ID` / `DOUBAO_ACCESS_TOKEN` 错或过期；控制台重新生成后重启进程 |
| 唤醒后云端把应答当提问 | 本地应答必须在 WebSocket 打开**之前**播完（`AudioRouter` 的 `ack` 阶段；回退路径带 `ack=False`，不会重复播） |
| 说完话 1.2 s 才结束识别 | 服务端 VAD 窗口 `DOUBAO_END_WINDOW_MS`，说快时容易截断，调到 `1500` 更稳 |
| `NameError: name 'asyncio' is not defined`（`doubao.py`） | 旧版 `assistant/doubao.py` 漏了 `import asyncio`（`router.py` 自己 import 过，所以只有直接跑 `test_doubao_ws.py` 才暴露）；已修，更新代码后重跑 |
| `--trace` 里 `ASR 最终: ''`、识别明明是空的 | 旧版 `_first_text()` 只认顶层 `text`，而服务端 ASR 事件是 `{"results":[{"text":…}]}`；现在会遍历 `results` / `utterances` 等列表 |
| 云端播报说一半突然没了、日志里 `doubao_wake_interrupt` | 旧版在 `STREAMING`/`SPEAKING` 时还喂 Vosk，误命中唤醒词就发 `FinishSession`。现在会话内**不再调用本地 spotter**，打断只由云端 VAD 负责；`tools/cloud_text_check.py` 会断言 `spotter.feed` 调用次数为 0 |
| `云端文本回答: ''`、终端只显示“（云端语音回答，无文本）” | 真实服务端的回答文本走 **550**（`payload_msg.content`，一句拆成很多片段）+ **351**（整句），旧版只认 500/350，所以文本一直是空的。现在 550 逐片合并、351 补全整句，终端会打印 `云端文本回答: '你好，有什么想聊的吗？'`；`test_doubao_ws.py --trace` 能看到 `回答片段` / `整句` |
| `--online` 下终端输入很慢（十几秒） | 旧版 REPL 直接走本地 Qwen；现在 `Assistant.ask()` 把文字转成 `ChatTextQuery`（501）发给云端并播放云端 TTS，只有云端失败才回退本地。用 `tools/cloud_text_check.py` 可离线复现 |
| 联网后不像“小康”（或断网后又变了个助手） | 人设现在由 `config/persona.py` 统一注入：本地是 `messages[0]` 的 system 消息，云端是 `StartSession.dialog.system_role`（SC 模型走 `character_manifest`）。查 `doubao_session_start` 里的 `persona_chars`：0 说明 `DOUBAO_SYSTEM_ROLE` 被显式置空，或者控制台的“智能体/人设”配置覆盖了请求里的设定；`./.venv/bin/python tools/cloud_text_check.py` 一次性核对两边 |

**本机已实测的部分（无凭据可复现）**

| 验证 | 方法 | 结果 |
|---|---|---|
| 全双工采集 | `tools/duplex_check.py --seconds 2 --tone` | 113 帧 × 640 B（正好 20 ms/帧）、唤醒块 22 个、`RMS≈250`、回调错误 0、`DUPLEX_OK`（`auto` 选中**索引 0** voiceHAT） |
| ALSA 别名解析 | `tools/duplex_check.py --seconds 2 --device plughw:2,0` | 同样打开**索引 0**、113 帧 × 640 B，`RMS≈327`，`DUPLEX_OK`（`hw:2,0` 与 `plughw:2,0` 结果一致，都命中 `(hw:2,0)` 名字） |
| 设备名解析用例 | `parse_alsa_alias` / `find_duplex_device`（8 + 7 个用例） | `plughw:9,0`/`hw:9,0`/`1` 都给出可读错误（含 `hw:9,0` 或“索引 1 无采集通道”），`auto`/`voicehat`/`plughw:2,0`/`2` 全部 → 索引 0 |
| 麦克风被占用时的诊断 | `arecord -D plughw:2,0` 占住采集，再调用 `find_duplex_device` | 报错点名 `card 2 的采集 PCM 被 pid … arecord … 占用`，并提示 `systemctl --user stop pi-local-ai`；PortAudio 的 `Expression 'ret' failed` 噪声已屏蔽 |
| 占用释放后自愈 | 同上，杀掉 `arecord` 后同一进程再解析 | `auto` → 索引 0（`refresh_portaudio()` 重新枚举，不需要重启进程） |
| `--online` 独占麦克风 | 常驻服务 active（`subdevices_avail: 0`）时 `./tools/run.sh --online` | 打印“暂停常驻服务 pi-local-ai.service（--user）”→ 打开 `设备 0`（48 kHz 采集+播放）→ 退出时“已重新启动常驻服务”，`systemctl --user is-active` 回到 `active` |
| 24 kHz 播放 | `play_pcm24k()` 送 0.6 s 正弦波 | 上采样到 48 kHz 排队 57600 B，`wait_idle()` 播完返回 `True` |
| 唤醒状态机 | `AudioRouter` 跑 4 s（本地 Vosk，未联网） | `STOPPED → IDLE`，`doubao_listen` 打出唤醒词；`pause(用户)` → `paused`；`stop()` 后线程退出、状态 `STOPPED` |
| 自动回退 | 强制 `_probe_network()=False` 触发一次唤醒 | `ACK → OFFLINE`，`doubao_fallback(no network)` → 本地回合 → 双工音频重新打开，`offline=1` |
| 缺凭据启动 | `./tools/run.sh --online --ask 你好` | 打印警告后自动启用**本地唤醒监听**（唤醒词照常可用），问答与 TTS 正常，退出码 0 |
| 云端协议（离线） | `tools/fake_doubao_server.py --serve` + `test_doubao_ws.py -s 2 --no-play --trace` | connect / StartSession / ASR 文本 / TTS 音频 / 保存 WAV 全通，`rc=0`，`ASR 最终='你好'` |
| 云端会话不被本地打断 | `tools/cloud_text_check.py`（假服务端 + `spotter.feed` 计数） | 会话 `idle 3s` 正常结束，`spotter.feed` 调用 **0** 次，无 `doubao_wake_interrupt`，`interrupts=0` |
| 终端文本走云端 | 同上，`ask_text('你是谁')` | `ChatTextQuery` → `doubao_text_reply='你好呀'`、`pcm_kb=5.0`、`logid` 已解析，`CLOUD_TEXT_OK` |
| **真实云端 + 全双工** | `./tools/run.sh --online`，终端输入「你好」 | 设备 0 打开 → `终端文本 → 云端`（logid=2026113019013542…）→ `云端文本回答: '你好，有什么想聊的吗？'`（84.3 KB）→ `小康> 你好，有什么想聊的吗？`，`online=1 text_turns=1`，退出后服务已恢复 |
| 真实云端回答文本 | `test_doubao_ws.py --text '你是谁' --no-play --trace`（真实凭据 + 真卡） | 依次打印 `回答片段: '我' … 聊天！'`（550 × 6~7）、`开始合成: ''`（350 空）、`整句: '我是你的好朋友小康呀，随时都能陪你聊天！'`（351），`TTSEnded` 167.8 / 178.2 KB，两次都 `rc=0` |
| 550/351 帧合并（离线） | `tools/cloud_text_check.py` 第 3 步 + 3 个边界用例 | `550×6 + 351` → 整句一字不差、逐条日志 **0** 条；`500 + 351` 重复不翻倍；`350` 与 `351` 同文本只记 1 条；重复的 `550` 片段自动去重、`500` 之后 `350` 拆分句子也不翻倍 → `FRAME_EDGE_OK` |
| **真实 `--online` 带文本（2026-12-01，卡号变化后）** | `( echo 你好; sleep 32; echo /quit ) \| ./tools/run.sh --online --no-web` | 卡号变成 **3** 时 `auto` 自动选 **索引 1**（`hw:3,0`）→ `doubao_text_query`（logid=20261201092819…）→ `云端文本回答: '你好呀，今天有什么想聊的吗？'`（111.4 KB）→ `events.jsonl` 里 `doubao_text_reply.text` 非空 → 退出后常驻服务回到 `active` |
| 凭据文件 | `tools/doubao_creds.py` 写入临时文件 + `DOUBAO_CONFIG=…` 启动 | 路由启动成功、`app_id` 从文件读到、`events.jsonl` 里只有 `SECR…ABCD` 打码形式 |
| **人设注入（本地 + 云端）** | `./.venv/bin/python tools/cloud_text_check.py`（第 1、5 步）+ `tools/fake_doubao_server.py` | 本地 `messages[0]` 是 511 字 system（人设 201 字），传感器 `22.5℃` 只出现在 user 消息；云端 `dialog` = `bot_name='小康' system_role=201字 speaking_style='温和、语速慢'`；SC 模型改用 `character_manifest`；`DOUBAO_SYSTEM_ROLE=` 置空后两边都不注入 → `CLOUD_TEXT_OK` / `FAKE_DOUBAO_OK` |
| 传感器自动降级 | `./.venv/bin/python -m assistant.app --sensor auto --no-chat --run-seconds 5` | 启动打印“未检测到 DHT11…已自动降级为模拟数据”，`sensor_autodetect` 1 条，`sensor_error` **0** 条，采样源 `sim` |

> 云端链路的真实事件顺序（实测 `v3/realtime/dialogue`）：
> `553` 问题号 → 若干个 `550`（`payload.content`，逐片回答文本）→ `350`（`text` 为空）
> → `559` → `352` TTS 音频 → `154` usage → `351`（整句文本）→ `359`。
> 也就是说回答正文只能从 `550` 拼、整句只能从 `351` 取；`500`/`350` 只在小部分
> 模拟服务端出现。验证方式：导出凭据后 `./.venv/bin/python test_doubao_ws.py -s 5 --trace`，
> 脚本里每个事件都会打时间戳。

**已修的一个坑**：早先版本在 PortAudio 回调里首次 `import scipy`，在 Pi 上要 ~1 s，
直接把 ALSA 环缓冲顶爆 —— 流只回调一次就静默死掉（表现为“录音 0 帧”）。
现在 numpy/scipy 与 polyphase 滤波器都在 `open_input()` / `open_output()` 里预热，
回调本身只做查表和队列投递。

### 4.3 常用启动参数

```bash
# 模拟传感器：先"高温"15 秒，再回到正常（演示告警与自动解除）
./tools/run.sh --sensor sim --sim-script "t=40,h=85@s=0;t=24,h=48@s=15"

# 问一句就退出（脚本化/验收用）；文字走完整链路并播放语音
./tools/run.sh --ask "用一句话介绍你自己"

# 只做告警，不进对话（最适合当"看门狗"常驻）
./tools/run.sh --no-chat

# 真机 DHT11：数据线接 BCM4（物理脚 7），3.3V + GND，DATA 与 3.3V 之间 10kΩ 上拉
./tools/run.sh --sensor dht11 --dht-pin 4 --dht-model DHT11

# 默认 --sensor auto：启动时真读一次 DHT11；读不到就直接用模拟数据（不再每秒刷错误）
./tools/run.sh --no-chat                       # 没接传感器时日志里只有一条 sensor_autodetect

# 外部程序写文件驱动：每行 "温度,湿度"
./tools/run.sh --sensor file --sensor-file /tmp/sensor.txt

# 免按键：持续聆听唤醒词（详见 §4.2.1）
./tools/run.sh --wake

# 在线优先：唤醒词本地识别 → 豆包实时对话，失败自动回退本地（详见 §4.2.4）
./.venv/bin/python tools/doubao_creds.py --app-id "..." --token "..."   # 只需一次
./tools/run.sh --online --wake

# 只走云端、不允许回退（调云端链路时用）
./tools/run.sh --online --wake --no-doubao-fallback

# 不联网验证：终端文字走云端 / 云端会话不被本地唤醒词打断（假服务端）
./.venv/bin/python tools/cloud_text_check.py

# 全双工设备不是默认声卡时手动指定（PortAudio 索引 / 名字片段 / ALSA 卡号写法）
./tools/run.sh --online --wake --doubao-audio-device voicehat
./tools/run.sh --online --wake --doubao-audio-device plughw:2,0

# 麦克风偏弱：提高软件增益（默认 3.0 = +9.5 dB；>6 明显失真）
./tools/run.sh --wake --mic-gain 4

# 上电冲击大的卡：加长淡入（默认 150 ms；0 = 关闭）
./tools/run.sh --mic-settle 250

# 离线校准一个 WAV 会不会命中唤醒词（不启动助手/不占麦克风）
./.venv/bin/python -m assistant.app --wake-test /path/record.wav
```

关键参数（完整列表 `./.venv/bin/python -m assistant.app --help`）：

| 参数 | 默认 | 说明 |
|---|---|---|
| `--temp-high` / `--temp-low` | 32 / 5 | 温度上下限（°C） |
| `--hum-high` / `--hum-low` | 80 / 20 | 湿度上下限（%） |
| `--hysteresis` | 1.0 | 迟滞：回到限值内侧这么多才解除，防止边界抖动 |
| `--alert-repeat` | 5.0 | 未解除时每隔几秒重播一次；`--alert-max-repeat 0` = 一直循环 |
| `--chat-during-alert` | skip | 告警期间对话语音：`skip` / `queue` / `play` |
| `--no-llm-warmup` | 关 | 启动时不后台预热 Ollama 模型；默认预热，避免冷启动首句 60 s 超时 |
| `--llm-warmup-timeout` | 120 | 模型预热超时（秒）；SD 卡冷启动约 60 s，首次拉入内存时不要调太小 |
| `--llm-keep-alive` | 24h | Ollama 模型驻留时长；旧值 30m 会在空闲后再次冷加载（实测首 token 78 s） |
| `--sensor-interval` | 1.0 | 采样周期（秒） |
| `--air-pin` / `--water-pin` / `--presence-pin` | 22 / 23 / 17 | 数字量 BCM 引脚 |
| `--air-active-high` / `--water-active-high` | 关 | 模块高电平触发时使用（默认低电平） |
| `--presence-active-low` | 关 | LD2410B OUT 低电平表示有人时使用 |
| `--uart-port` / `--uart-baud` | `/dev/serial0` / 256000 | LD2410B 串口 |
| `--no-uart` | 关 | 只使用 GPIO17，不打开串口 |
| `--digital-interval` | 0.2 | 数字量轮询周期 |
| `--presence-debounce` | 1.5 | OUT 稳定多久才认可（防抖） |
| `--presence-cooldown` | 60 | 两次 presence 播报的最小间隔 |
| `--voice-guard` | 0.5 | 录音前静音等待（防自激） |
| `--verbose-sensor` | 关 | 终端逐秒打印传感器；默认只打印基线/突变（≥2°C / 5%）/告警，`events.jsonl` 始终逐秒完整 |
| `--tts-threads` | 2 | 合成进程的 ORT 线程数（0=默认；2 更省 CPU） |
| `--length-scale` | 1.08 | 语速：0.85 更快，1.2 更慢；默认略慢以提升吐字清晰度 |
| `--tts-volume` | 0.9 | Piper 音量倍数（0.1~1.0）；留 10% 余量避免峰值削波 |
| `--tts-max-chars` | 120 | 单次朗读上限，超长在句子边界截断 |
| `--audio-device` | auto | `plughw:2,0` 等；`auto` 自动探测 |
| `--playback-headroom-db` | 1.0 | 云端 24k→48k 插值前的余量 dB（插值重建会比原峰值高 1~2 dB，0=不衰减；削波会记 `audio_clip`） |
| `--asr-model` | `models/asr/vosk-model-small-cn-0.22` | Vosk 中文模型目录 |
| `--voice-seconds` | 4.0 | `/voice` 默认录音秒数（1~10） |
| `--voice-min-chars` | 1 | 少于该字数视为未识别 |
| `--mic-gain` | 3.0 | 麦克风软件增益（3.0=+9.5 dB）；INMP441 左声道偏弱时调大，>6 明显失真 |
| `--mic-settle` | 150 | 录音开头 N 毫秒淡入，抹掉 I2S 上电 DC 冲击（0=关闭） |
| `--no-asr` | 关 | 禁用 `/voice` 语音输入 |
| `--wake` | 关 | 启动唤醒词持续聆听（也可 `config/wake.json` 的 `enabled=true`） |
| `--wake-config` | `config/wake.json` | 唤醒词/别名/阈值配置文件 |
| `--wake-word` | 空 | 逗号分隔唤醒词，覆盖文件里的词（别名仍在文件里） |
| `--wake-seconds` | 4.0 | 唤醒后录音秒数（1~15） |
| `--wake-fuzzy` | 0.75 | 模糊匹配阈值，1.0 = 只认精确别名 |
| `--wake-partial-hits` | 2 | 连续中间结果命中多少次才触发（防误触发） |
| `--wake-cooldown` | 1.2 | 一次对话结束后暂停聆听的秒数 |
| `--wake-vad-rms` | 140 | VAD 能量下限（int16 RMS，已按 3× 增益调整） |
| `--online` | 关 | 唤醒后走豆包实时语音（需 `DOUBAO_APP_ID` / `DOUBAO_ACCESS_TOKEN`） |
| `--doubao-audio-device` | auto | 全双工 48 kHz 设备：`auto` / 索引 `1` / 名字片段 `voicehat` / ALSA 写法 `plughw:2,0`（解析规则见 §4.2.4） |
| `--no-doubao-fallback` | 关 | 在线失败时不回退本地引擎（默认回退） |
| `--doubao-debug` | 关 | 记录云端 ASR 中间结果（`doubao_asr_partial`） |
| `--no-wake-vad` | 关 | 关闭能量门控（静音也送 Vosk，CPU 明显升高） |
| `--wake-debug` | 关 | 记录 Vosk 每次听到的文本（校准唤醒词） |
| `--wake-source` | auto | `file:/path.wav` 用 WAV 代替麦克风（测试/演示） |
| `--wake-capture` | 空 | 自检用：唤醒后用该 WAV 代替现场录音 |
| `--no-barge` | 关 | 关闭打断（播放时不听口令，回到旧行为） |
| `--barge-words` | `停下,停一下,别说了,闭嘴,安静` | 打断口令（逗号分隔，精确包含匹配） |
| `--barge-rms` | 300 | 播放期间的能量门限（int16 RMS，含增益；回声实测 8621，它只用于“静音不解码”，不是 AEC） |
| `--barge-factor` | 2.5 | 门限 = `max(barge_rms, 本底 × factor)` |
| `--barge-partial-hits` | 2 | 连续多少次中间结果命中才认（1 = 略快但更易误触发，实测差别 <10 ms） |
| `--barge-gap` | 0.4 | 打断后重新聆听前的静默秒数 |
| `--barge-linger` | 1.0 | 播放结束/句间停顿仍保持麦克风打开的秒数 |
| `--barge-source` | 空 | `file:/path.wav` 用录音代替麦克风（演示/自检，不占声卡） |
| `--barge-source-speed` | 1.0 | 上述录音的回放速度（2.0 = 快放，缩短演示时间） |
| `--no-barge-farewell` | 关 | 打断后不播报告别语（默认播报后回到唤醒聆听） |
| `--barge-farewell-text` | `好的，我先退下。` | 打断成功后播报的告别语（`--no-barge-farewell` 时忽略） |
| `--sensor-retry-after` | 3 | 连续失败多少次后放慢重试（0 = 每秒都重试） |
| `--sensor-retry-interval` | 30 | 降级后每次重试的间隔秒数（至少 1） |
| `--sensor-error-log-interval` | 60 | 相同 `sensor_error` 事件的最小记录间隔秒数（0 = 不限制） |
| `--control-fifo` | 空 | 后台控制 FIFO（systemd 模式） |
| `--run-seconds` | 0 | >0 时到点自动退出（脚本/自检用） |
| `--stats-interval` | 0 | >0 时周期性把 CPU/内存写进事件日志 |
| `--run-dir` | logs/run-<时间> | 本次运行的日志目录（`events.jsonl` + `wav/`） |

> **冷启动首句不再超时（本轮修复）**：启动后 `llm-warmup` 线程立即发一次
> `num_predict=1` 的 `/api/chat`，把 1.2 GB 模型从 SD 卡拉进内存；对话线程在
> `llm_warmup` 完成前只等待（事件 `llm_wait_warmup`），不会拿冷模型去撞 60 s
> 请求超时。本机实测冷启动预热 **约 60–65 s**（权重加载约 30 s + 262 token
> 首次预填约 30–33 s）；预热完成后第一句“你好”只需重算 **1 个 token**（空闲时
> `prompt_eval_ms` 约 0.3–0.4 s；Piper 模型同时加载、CPU 争用时约 1.5–5 s），
> 首句 **0.6 s** 就绪（负载高时约 2–5 s），不再出现 60 s 超时或首轮卡死。
> 开机时 Ollama 可能已经能回答 `/api/version`，但 llama.cpp runner 还没准备好，
> 第一次 `/api/chat` 会返回 500（本机冷启动实测）。预热因此会最多尝试 3 次
> （间隔 2 s、4 s）；中间失败记为 `llm_warmup_retry`，最终结果仍只记一条
> `llm_warmup`（带 `attempts`），不会把一次瞬时 500 留给第一句语音去承担。
> 模型驻留由 `--llm-keep-alive 24h` 维持（旧值 30m 空闲后会再次冷加载，实测
> 首 token 78 s）。
>
> 注意：预热消除的是**冷加载和全量预填**；1.5B 模型在这台 Pi 4 上生成速度约
> 1–3 token/s（VS Code/唤醒聆听同时占 CPU 时可低到 0.5 token/s），整段回复仍可能
> 要十几秒。首句是流式送 TTS 的，所以“开口”很快，但不必把整段 `llm_ms` 当成
> 预热失败。
>
> **提示缓存（prompt cache）**：Ollama 0.40 只有在**新请求的 token 序列是上一次
> 的精确前缀**时才复用 KV cache；系统提示里带“约 N 秒前”会让每一轮都变成全新
> 提示（实测 362 token、23.9 s）。因此人设/规则固定为**不变的 system prompt**，
> 实时传感器和天气数据只追加到**当前 user 消息**，历史里保存**实际发送的原文**
> 与模型**原始输出**。这样多轮对话只评估新增 token；问候语没有环境数据块，
> 与启动预热使用同一句“你好”，可直接命中缓存。`chat_reply`/`llm_warmup`
> 新增 `prompt_eval_count`、`prompt_eval_ms`。注意：Ollama 的
> `prompt_eval_count` 是**完整提示的 token 数**（本例 262），不是本次重算的
> token 数；缓存命中时 `prompt_eval_ms` 只对应新增的 1 个 token（本机空闲
> 0.3–0.4 s，Piper 加载/其他进程争用 CPU 时 1.5–5 s）。服务端日志里的
> `cached n_tokens = 261` / `prompt eval time ... / 1 tokens` 可直接确认命中。

### 4.3.1 终端输出：传感器不再刷屏

传感器仍然是 1 Hz 采样、`events.jsonl` 仍然**每秒一条完整的 `sensor_reading`**；
只是终端控制台默认做了过滤：

- 启动后打印一次**基线**（带 `基线` 标记）；
- 温度变化 **≥ 2 °C** 或湿度变化 **≥ 5%** 时打印，并标注 `Δ温度/Δ湿度`；
- `alert_raise` / `alert_clear` 始终打印；
- 其它每秒读数只写 `events.jsonl`，不上屏。

调试时恢复逐秒打印：

```bash
./tools/run.sh --verbose-sensor
```

`--quiet`（后台 service 使用）仍然完全静默，优先级高于 `--verbose-sensor`。
唤醒命中、识别、AI 回答与播报有独立前缀，不会再被传感器数据淹没：

```text
🎧 唤醒聆听中 plughw:2,0 16k_stereo_s16->left（VAD=True）
🎤 唤醒命中 '小康 小康'（别名=小拍小拍，partial，@1.6s，来源=mic）
🎙 录音 4s -> 16k_stereo_s16（来源=wake）
🗣 识别: '今天天气怎么样' (置信度=0.98, 1050ms)
你 今天天气怎么样
AI 今天天气不错，适合出门。  (llm 1.1s, 8 tok)
🎙 唤醒回合完成 ok=True ...
🔊 speak_start <chat> '今天天气不错，适合出门。'
```

### 4.4 开机自启（用户级 systemd）与后台触发

```bash
./tools/install_service.sh          # 创建并启用 3 个用户级 unit
systemctl --user status pi-local-ai.service
journalctl --user -u pi-local-ai.service -f
```

`install_service.sh` 会创建：

| Unit | 作用 |
|---|---|
| `pi-local-ai-ollama.service` | 用户态 `vendor/ollama/bin/ollama serve`，`Restart=always` |
| `pi-local-ai.service` | 助手后台模式：GPIO22/23/17 数字量 + LD2410B UART + 唤醒词 + 控制 FIFO |
| `pi-local-ai-monitor.service` | 每 5 分钟写 `logs/resources.log`（内存/负载/SoC 温度/AI 进程 RSS） |

后台触发一次语音对话：

```bash
./tools/voice.sh 4
# 等价于往 /run/user/1000/pi-local-ai.fifo 写 "voice 4"
```

后台服务默认已经带 `--wake`，所以直接对麦克风说“小康 小康”即可；不需要时：

```bash
./tools/wake.sh status      # 查看状态/触发次数/CPU
./tools/wake.sh stop        # 暂停唤醒（释放麦克风）
./tools/wake.sh start       # 恢复
```

FIFO 还支持 `ask 你好`、`wake_start`、`wake_stop`、`wake_status`、`wake_trigger`、
`temp 45 90 3`、`status`、`stop`、`quit`：

```bash
printf 'status\n' > /run/user/$(id -u)/pi-local-ai.fifo
printf 'wake_status\n' > /run/user/$(id -u)/pi-local-ai.fifo
```

> **开机自启需要 lingering**：脚本会尝试 `loginctl enable-linger $USER`；
> 如果 polkit 要求认证，执行一次 `sudo loginctl enable-linger $USER` 即可。
> 之后无需登录，用户级服务也会在开机时拉起。
> 卸载：`./tools/install_service.sh --uninstall`。
>
> 本次交付验证了 `enabled` + `Linger=yes` + `systemctl --user stop/start`；
> **物理冷启动 `sudo reboot` 未在本次会话执行**（会中断当前连接）。你执行后可用
> `systemctl --user status pi-local-ai.service` 和 `ls -l /run/user/$(id -u)/pi-local-ai.fifo`
> 确认已自动拉起。

> **`--online` 与常驻服务抢麦克风**：ALSA 的采集节点只给一个进程，服务在跑时
> PortAudio 会把 voiceHAT 报成“没有采集通道”。`./tools/run.sh --online` 因此会先
> `systemctl --user stop pi-local-ai.service`（日志里是“暂停常驻服务 …”），
> 进程退出（含 Ctrl-C / 超时）时自动 `start` 回来；unit 名不是 `pi-local-ai.service`
> 时用 `PI_LOCAL_AI_UNIT=xxx.service`，想让服务一直开着就设
> `PI_LOCAL_AI_KEEP_SERVICE=1`（这时要自己保证麦克风空闲，否则启动会直接报占用者）。

---

### 4.5 数字量传感器与 LD2410B（当前硬件）

当前硬件不再使用模拟量/ADS1115；只读 **GPIO 数字量 + LD2410B UART**：

| 传感器 | 连接 | 默认有效电平 | 说明 |
|---|---|---|---|
| LD2410B TX | GPIO15 / Pin 10 | — | 接 Pi RX |
| LD2410B RX | GPIO14 / Pin 8 | — | 接 Pi TX |
| LD2410B OUT | GPIO17 / Pin 11 | **高 = 有人** | UART 不可用时也能判断 presence |
| 空气质量 DO | GPIO22 / Pin 15 | **低 = 空气差** | 空闲高；短接 GND 触发 |
| 水位 DO | GPIO23 / Pin 16 | **低 = 水满** | 空闲高；短接 GND 触发 |
| I2S 音频 | GPIO18/19/20/21 | — | **不要占用**，与麦克风/功放冲突 |

#### UART 配置（LD2410B）

已在 `/boot/firmware/config.txt` 末尾加入：

```text
[all]
enable_uart=1
dtoverlay=disable-bt
```

这两项**需要重启**才会生成 `/dev/serial0`；重启后确认：

```bash
# UART 是独占的：测试前先停服务
systemctl --user stop pi-local-ai.service
ls -l /dev/serial0
./.venv/bin/python test_do_sensors.py --seconds 10
# 测试完恢复
systemctl --user start pi-local-ai.service
```

如果 `test_do_sensors.py` 提示“串口不存在”，说明还没重启或 `disable-bt` 未生效。

另外，内核控制台必须让出串口；`/boot/firmware/cmdline.txt` 中不要保留
`console=serial0,115200`（只保留 `console=tty1`），并确认：

```bash
systemctl status serial-getty@ttyAMA0.service
sudo fuser -v /dev/ttyAMA0
```

两者都不应占用串口，否则会与雷达数据竞争，表现为收不到数据。

LD2410B 的数据帧和命令帧是两套协议，程序已按官方格式解析：

```text
数据帧: F4 F3 F2 F1 | 长度(2, LE) | 状态/距离/能量(9+) | F8 F7 F6 F5
命令帧: FD FC FB FA | 长度(2, LE) | 命令(2)+数据 | 04 03 02 01
```

13 字节工程帧的载荷前两字节为 `02 AA`，状态字段从第 3 字节开始；
9 字节基础帧没有这个前缀。状态值：

```text
0=无人  1=运动  2=静止  3=运动+静止
```

测试脚本会打印 `bytes/frames/bad`，可区分“完全没收到字节”和“收到字节但
帧格式错误”。需要主动探测雷达 RX 时可以运行：

```bash
./.venv/bin/python test_do_sensors.py --send-init --seconds 10
```

它会发送使能配置、读固件、使能工程模式、退出配置命令；正常模块会返回
`FD FC FB FA` 开头的 ACK。若 `bytes=0` 且 `--send-init` 也全部 `(none)`，
先用万用表确认雷达 VCC-GND 为 5V、GND 与 Pi 共地，并检查 TX 是否真的有
3.3V 空闲电平；这属于接线/供电问题，不是解析器问题。

如果怀疑 Pi 的 RX 引脚，可临时拔掉雷达的 TX/RX，把 **Pin 8 与 Pin 10
短接**，然后运行：

```bash
./.venv/bin/python test_do_sensors.py --loopback --seconds 3
# 应看到 LOOPBACK: PASS ...；测完立即移除短接线
```

#### LD2410B 工程模式与距离门校准

串口是独占的，先停服务，再运行工程模式脚本：

```bash
systemctl --user stop pi-local-ai.service
./.venv/bin/python tools/radar_gate_test.py --seconds 10 --raw
```

输出每个距离门（Gate 0-8）的运动/静止能量：

```text
state=2 dist=62cm moving_gate_energy=[ 8 18 ...] static_gate_energy=[ 0 0 100 ...]
```

正式采集空场/有人基线：

```bash
# 清空雷达前方，保持无人、无移动物体 8 秒
./.venv/bin/python tools/radar_gate_test.py --seconds 8 --record empty
# 站到探测区域，保持 8 秒
./.venv/bin/python tools/radar_gate_test.py --seconds 8 --record present
# 计算阈值并写入 config/radar_calibration.json
./.venv/bin/python tools/radar_gate_test.py --suggest \
    logs/radar-empty.json logs/radar-present.json
# 写入雷达（会设置每门灵敏度 + 2 秒无人延时）
./.venv/bin/python tools/radar_gate_test.py --apply config/radar_calibration.json
systemctl --user start pi-local-ai.service
```

脚本会按 `enable_config → enable_engineering → end_config` 的顺序操作；
如果只使能工程模式但不退出配置态，雷达会停止输出数据帧。

主程序的 **presence 防抖默认 1.5 秒**；雷达自身再设置 **2 秒无人延时**，
可过滤瞬时误报。若空场仍有目标，优先检查雷达前方是否有静止物体/墙面，
并用 `--record empty` 重新建立基线。

#### 数字量实时测试

```bash
./.venv/bin/python test_do_sensors.py
./.venv/bin/python test_do_sensors.py --seconds 20
```

它会持续打印：

```text
[09:00:00.123] raw(A=1,W=1,P=0) air_bad=False water_full=False presence=False  UART: ...
```

用跳线模拟（注意只碰 GPIO22/23，不要碰 I2S 的 18/19/20/21）：

- **空气差**：把 **GPIO22（Pin 15）短接到 GND**（Pin 6/9/14/20/25 等）。
  终端应看到 `raw(A=0) air_bad=True`；松开恢复 `A=1, air_bad=False`。
- **水满**：把 **GPIO23（Pin 16）短接到 GND**。
  终端应看到 `raw(W=0) water_full=True`；松开恢复。
- **有人**：LD2410B 的 OUT/GPIO17 为高；也可以在主程序里用
  `pin presence 1` 模拟（见下）。

#### 主程序

```bash
# 当前服务已经使用：
./tools/run.sh --sensor gpio --uart-port /dev/serial0 --uart-baud 256000
```

活跃电平可以按模块实际输出调整：

```bash
# 如果模块是“高电平触发”，加对应参数
./tools/run.sh --sensor gpio --air-active-high --water-active-high
# OUT 低电平表示有人
./tools/run.sh --sensor gpio --presence-active-low
# 不读 UART，只用 GPIO17
./tools/run.sh --sensor gpio --no-uart
```

行为：

- **空气差**、**水满**：进入持续告警，循环播报直到电平恢复；
- **有人**：OUT 需稳定 `--presence-debounce`（默认 1 s）才认可；上升沿播报一次，
  两次播报至少间隔 `--presence-cooldown`（默认 60 s），避免 LD2410B 边缘抖动导致连续播报；
  下降沿只记录 `presence_cleared`；
- **语音打断**：报警播放中执行 `./tools/voice.sh 5`，系统立即停止报警，
  `--voice-guard 0.5` 静音等待后录音；回答播放结束后，如果空气/水仍然触发，
  自动继续报警；
- **测试注入**（不需要跳线）：

  ```text
  pin air 0       # 模拟 GPIO22 短接 GND（空气差）
  pin air 1       # 恢复
  pin water 0     # 模拟 GPIO23 短接 GND（水满）
  pin water 1
  pin presence 1  # 模拟有人
  pin presence 0
  pin air auto    # 清除覆盖，恢复真实 GPIO
  ```

  这些命令可以写 FIFO：

  ```bash
  printf 'pin air 0\n' > /run/user/$(id -u)/pi-local-ai.fifo
  printf 'pin air 1\n' > /run/user/$(id -u)/pi-local-ai.fifo
  ```

- 手动用 WAV 验证“语音打断报警”而不喊话：

  ```bash
  printf 'voice file /path/question.wav\n' > /run/user/$(id -u)/pi-local-ai.fifo
  ```

  事件日志应出现：`alarm_suspended` → `speak_stopped`（报警被打断）→
  `voice_record`/`asr_result`/`chat_reply` → `speak_done <chat>` →
  `alert_speak`/`speak_start <alert>`（仍在报警时恢复）。

> 声卡编号可能随重启变化（本机曾出现 card 2/card 3 互换）；程序会通过
> `arecord -l`/`aplay -l` 自动探测。手动 `arecord`/`aplay` 前先运行
> `arecord -l`，或使用 `plughw:` 对应的 card 号。唤醒监听运行时请先
> `./tools/wake.sh stop` 再手动录音，避免抢麦克风。


每次运行都会在 `--run-dir` 写 `events.jsonl`（一行一个 JSON）和 `wav/`（合成出来的语音）。
控制台也是同一份事件的摘要，例如：

```json
{"ts":..., "t":8.0, "kind":"sensor_reading", "temperature":45.0, "humidity":90.0, "source":"inject", "abnormal":true}
{"ts":..., "t":8.0, "kind":"alert_raise", "rule":"temperature_high", "value":45.0, "threshold":32.0}
{"ts":..., "t":9.5, "kind":"tts_done", "speak_kind":"alert", "tts_ms":1694.3, "audio_s":5.31, "rtf":0.32}
{"ts":..., "t":9.6, "kind":"speak_start", "speak_kind":"alert", "text":"警告，温度过高…"}
{"ts":..., "t":12.0,"kind":"alert_clear", "rule":"temperature_high", "detail":"已回到安全范围"}
{"ts":..., "t":12.0,"kind":"speak_done", "speak_kind":"alert", "seconds":0.7, "interrupted":true}
```

事件类型：`start` `sensor_spawn` `tts_spawn` `tts_ready` `sensor_source` `sensor_autodetect` `sensor_reading`
`sensor_error` `sensor_recovered` `sensor_inject` `alert_raise` `alert_repeat` `alert_clear` `alarm_off`
`doubao_text_query` `doubao_text_reply` `doubao_text_preempt` `doubao_text_error`
`doubao_tts_sentence`（整句文本，来自 351/350/500）`doubao_tts_end`（`pcm_kb`）
`doubao_cloud_barge_in`（云端 VAD 打断）`doubao_barge_in`
`speak_request` `speak_queued` `speak_start` `speak_done` `speak_stopped` `speak_dropped`
`tts_normalize`（TTS 前清洗，含 `text` 实际朗读文本与 `raw_text` 原文）
`chat_ask` `chat_reply`（`text`=实际朗读文本，`raw_text`=模型原始输出）
`llm_normalize`（LLM 回复清洗）`tts_done` `llm_health` `llm_warmup`
`llm_warmup_retry`（瞬时 500 后的重试，带 `attempt`/`delay_s`）`llm_wait_warmup` `resources` `summary`。
`llm_warmup` / `chat_reply` 都带 `prompt_eval_count`、`prompt_eval_ms`：前者是
完整提示的 token 数，后者是本次实际重算耗时（缓存命中时只算新增 token，本机
空闲约 0.3–0.4 s）；`llm_warmup` 还带 `attempts`；`llm_wait_warmup` 的
`timeout_s` 是对话等待预热的上限。

唤醒相关：`wake_start` `wake_state` `wake_paused` `wake_resumed` `wake_control`
`wake_listening` `wake_detected` `wake_ack` `wake_speak` `wake_barge_exit`
`wake_turn_done` `wake_discarded` `wake_skipped`
`wake_stats`（含该线程 `cpu_pct/cpu_s/wall_s/vad_open/decoded_s/skipped_s/rss_mb`）
`wake_cpu` `wake_error` `wake_heard`（仅 `--wake-debug`）`wake_summary`。
`wake_detected` 的 `source` 为 `mic`（真麦克风）、`file`（测试 WAV）或 `manual`
（`wake_trigger` 模拟）；`asr_result` / `voice_turn` 的 `source` 为 `wake` 时
表示这一轮由唤醒词触发。

打断相关：`barge_start`（`barge.py` 启动参数）`barge_spotter`（含 `prime_ms`）
`barge_listening` `barge_source_error` `barge_level`（回声电平，1 s 一条）
`barge_heard`（`phrase`/`heard`/`kind`/`at_s`/`rms`）`barge_in`（`latency_ms`/`dropped`/`cancelled`/`ceiling_sid`）
`barge_farewell`（`text`/`id`/`return_to=wake_listening`）
`barge_done`（`ok`/`ms`/`stopped_s`）`barge_stopped` `barge_summary` `barge_error`。
被拦下的东西不再用新事件名：丢弃队列/迟到的合成结果统一是
`speak_skipped`（`reason=已被用户打断` 或 `missing wav`），LLM 流被关闭是 `llm_cancelled`。
调 `--barge-rms` 时看 `barge_level` 的 `peak_rms`（播放期间麦克风听到的最响回声）。

### 4.6 Web 状态面板

主程序会在后台线程启动 Flask 面板，不会阻塞语音、唤醒或告警：

```bash
# 交互模式，默认端口 8000
./tools/run.sh --web-port 8000

# 后台服务已经默认带 --web-host 0.0.0.0 --web-port 8000
systemctl --user restart pi-local-ai.service
```

访问：

```text
http://<树莓派局域网IP>:8000/
```

接口：

```text
GET /api/status   JSON 快照，供前端每秒 fetch
GET /            深色赛博朋克风面板
```

主进程每 0.25 秒把传感器、告警、唤醒、AI 状态和最近 5 轮聊天写入
`logs/status.json`（原子替换），Flask 只读该文件，因此与语音/告警完全解耦。
脚本里加 `--no-web` 可以关闭面板；`--status-file` 可以改变 JSON 路径。

面板显示：空气质量、水位、人体存在、雷达距离、AI 监听/录音/播报状态，
以及最近 5 轮用户识别文本和 AI 回复。页面使用 `setInterval(..., 1000)` 自动刷新。

硬件清单在项目根目录 `bom.txt`。

---

## 6. 验收自检

### 6.1 一键自检

```bash
./.venv/bin/python tools/selftest.py          # 全部阶段 A~H，约 7 分钟
./.venv/bin/python tools/selftest.py --only B # 只跑告警阶段
./.venv/bin/python tools/selftest.py --only F # 只跑硬件（I2S/麦克风/DHT11/端到端）
./.venv/bin/python tools/selftest.py --only G # 只跑 ASR + 语音闭环
./.venv/bin/python tools/selftest.py --only H # 只跑唤醒词/免按键（约 2.5 分钟）
./.venv/bin/python tools/selftest.py --quick  # 跳过对话阶段（省 1 分钟）
```

阶段：**A** 环境 · **B** 告警 · **C** 告警抢占 · **D** 对话 · **E** 资源 · **F** 硬件 ·
**G** ASR/语音闭环 · **H** 唤醒词/免按键。
需要本机没有的硬件/权限的项目会记为 **`SKIP` 并写明原因**，绝不算作通过
（`SKIP` 不影响退出码，`FAIL` 才返回非 0）。硬件/ASR/唤醒结果另外写进
`logs/selftest-<时间>/hardware.json`、`asr/asr.json` 和 `wake/wake.json`。

自检**不是**“打印一些日志就算过”——它把助手当子进程启动、喂 stdin、然后读 `events.jsonl`
断言事件序列（例如“必须出现 `alert_raise` → `speak_start` → `alert_repeat` → `alert_clear`
→ `speak_done(interrupted=true)`”），并检查 WAV 是否真有语音（峰值振幅），最后打印一张
PASS/FAIL 表。本机实测输出（下面是一次真实运行；耗时/帧率会随场景小幅波动）：

```
[A] 环境 / 依赖
  ✅ PASS  Ollama 服务可达  -- http://127.0.0.1:11434 模型=['qwen2.5:0.5b']
  ✅ PASS  模型已拉取  -- qwen2.5:0.5b
  ✅ PASS  Piper 语音模型存在  -- zh_CN-huayan-medium.onnx 60MB
  ✅ PASS  Piper 语音配置存在
[B] 告警触发 / 循环播放 / 异常解除
  ✅ PASS  传感器进程在采样  -- 30 次读数
  ✅ PASS  超阈值即触发告警  -- 2 条规则: ['humidity_high', 'temperature_high']
  ✅ PASS  告警语音被合成并播放  -- 开始播放 1 段，完整/被打断 1 段
  ✅ PASS  异常未解除时循环播报  -- 重复 2 次
  ✅ PASS  恢复正常后自动解除  -- 2 条
  ✅ PASS  解除后停止告警音
  ✅ PASS  解除后不再播放残留告警  -- 无残留
  ✅ PASS  解除时立即打断告警音  -- 1 段被打断（不必等念完）
[C] 告警抢占正在播放的对话语音
  ✅ PASS  对话语音开始播放  -- '这是一段很长的对话播报，用来确认'
  ✅ PASS  注入超阈值读数触发告警  -- 45.0 > 32.0
  ✅ PASS  告警打断已播放的对话语音  -- 播放 3.45s 后被打断
  ✅ PASS  告警语音接续播放
[D] 对话链路：文字 -> Ollama -> Piper -> 播放
  ✅ PASS  Ollama 给出回复  -- '我是运行在树莓派上的本地语音助手。' (1605.6ms, 12 tok)
  ✅ PASS  Piper 合成语音  -- 3.08s 语音 / 1114.1ms 合成 (rtf=0.36)
  ✅ PASS  WAV 内容非静音  -- 峰值=[32767]
  ✅ PASS  语音播放成功  -- 3.16s, backend=aplay
[E] 资源占用（树莓派稳定性）
  ✅ PASS  各进程常驻内存合理  -- main=30.3MB, ollama=34.0MB
  ✅ PASS  全部进程内存合计 < 2GB  -- 合计 64MB
  ✅ PASS  系统内存仍有余量  -- 可用 4540.9MB / 共 7819.7MB
  ✅ PASS  SoC 温度正常  -- 44.3°C
  ✅ PASS  负载可接受  -- load1=1.04
  ✅ PASS  采样间隔不被 AI 拖慢（独立进程）  -- 最大间隔 1.0s（设定 1.0s）

[F] 硬件：I2S 功放 / 麦克风 / 真实 DHT11
  ✅ PASS  麦克风分析算法（合成信号单测）  -- tools/test_mic_analysis.py
  ✅ PASS  I2S 功放播放测试音  -- plughw:2,0 播放 1.01s
  ✅ PASS  I2S 麦克风录音（左声道有信号）  -- plughw:2,0 3.0s, RMS=-53.5dBFS, 峰值=-19.6dBFS, 过载=0
  ✅ PASS  真实 DHT11 读数（5 次）  -- T=26.0~52.0°C, H=44.0~90.0%, 单次读取 22.2ms, backend=rpi-gpio-bitbang
  ✅ PASS  真实数据触发告警（阈值设在实际温度下方 3°C）  -- 温度≈26.0°C > 阈值 23.0°C，触发 1 次，解除 0 次，告警播出 2 段

[F5] 端到端：文字 → Ollama → Piper → 实际输出设备
  ✅ PASS  端到端对话播放  -- 回复 14 字，播放 2.66s，设备=plughw:2,0
  ✅ PASS  对话语音走的是 I2S 声卡  -- plughw:2,0

[G] 语音输入 / ASR（Vosk 离线识别）
  ✅ PASS  Vosk 模型完整并可加载  -- vosk-model-small-cn-0.22, 加载 1.0s
  ✅ PASS  Piper 生成 ASR 测试语音（3 句）  -- 3/3 句
  ✅ PASS  Vosk 识别成功率（3 句 Piper 语音）  -- 3/3 通过；你好今天天气怎么样→你好今天天气怎么样(1.00)；请介绍一下你自己→请介绍一下你自己(1.00)；现在几点了→现在几点了(1.00)
  ✅ PASS  语音对话闭环：识别文字 → Ollama 回复  -- 识别=你好今天天气怎么样，回答=天气不错，适合出门。
  ✅ PASS  语音对话闭环：Piper 播报  -- 2.02s，后端=aplay

[H] 唤醒词 / 免按键语音（Vosk 流式关键字检测）
  ✅ PASS  唤醒词配置可读（config/wake.json）  -- wake.json: 2 个词 ['小康 小康', '小康 小康'], 唤醒后录音 4s
  ✅ PASS  优先级：config/wake.json < PI_WAKE_* < 命令行  -- fuzzy=0.8, words=['测试词'], enabled=True
  ✅ PASS  唤醒词匹配（Vosk 空格 / 同音别名 / 模糊窗口）  -- 6 个正例；3 个负例未触发
  ✅ PASS  Piper 生成唤醒测试语音  -- '小康 小康' + 长句 + 3 句非唤醒词
  ✅ PASS  Vosk 模型可用于唤醒检测  -- 加载 0.96s，预热 1.89s
  ✅ PASS  唤醒词检测（单词短句，Vosk 流式）  -- 命中=小康 小康 别名=小拍小拍 @1.16s
  ✅ PASS  唤醒词检测（句中提前命中，无需等整句）  -- @1.6s / 整段 2.79s
  ✅ PASS  非唤醒词不触发（3 句）  -- 3 句均未触发
  ✅ PASS  唤醒后自动录音→识别→Ollama→Piper→播放  -- 识别=你好请用一句话介绍你自己，播放 3.26s
  ✅ PASS  唤醒后无有效文本→丢弃（不调用 Ollama）  -- chat_ask/chat_reply 事件=0；turn_ok=False
  ✅ PASS  真实麦克风 16k 流式聆听（无需先录音）  -- plughw:2,0 16k_stereo_s16->left, VAD=True
  ✅ PASS  空闲聆听 CPU（VAD 关闭时不解码静音）  -- 0.5/0.5/0.5% 中位数 0.5%，RSS 179.3MB
  ✅ PASS  wake_stop 暂停聆听（释放麦克风，/voice 仍可用）  -- state=paused(user)
  ✅ PASS  wake_start 恢复聆听  -- state=listening
  ✅ PASS  唤醒回合识别 CPU 可测（空文本仍丢弃，不调 Ollama）  -- ASR CPU 0.43s / 436ms
  ✅ PASS  告警期间暂停唤醒、解除后自动恢复  -- pause=paused(alert) → resume=listening
  ✅ PASS  唤醒监听内存合理（进程 RSS）  -- 194.9MB

 结果: 55 通过 / 0 失败 / 0 跳过（共 55 项）
```

> 这次完整自检 **55/55 全部 PASS**：I2S 播放、INMP441 左声道、真实 DHT11、
> 真实数据告警、端到端文字对话、Vosk ASR 3/3 句、语音闭环、唤醒词检测/免按键闭环、
> 空文本丢弃、wake_stop/wake_start、告警暂停/恢复都走真实链路。
> 原始数据在 `logs/selftest-*/hardware.json`、`asr/asr.json` 和 `wake/wake.json`。
>
> 注：F3 依赖真实 DHT11。若传感器当前返回 >100% 的无效湿度（硬件/接线异常），F3 会
> 如实 FAIL，其余阶段仍可用 `--only A/B/C/D/E/G/H` 单独复跑；这不影响控制台过滤和唤醒功能。

### 6.2 手动复现（六条，最直观）

**(a) 传感器异常 → 自动语音播报（无需真实传感器）**

```bash
./tools/run.sh --no-chat --sensor sim --sim-script "t=40,h=85@s=0;t=24,h=48@s=14" \
               --alert-repeat 4 --stats-interval 6 --run-seconds 24
```
预期：开场即 `alert_raise`（温度 40 ≥ 32、湿度 85 ≥ 80）→ 听到中文告警 → 每 4 s 重播一次
→ 第 14 s 数值恢复正常 → `alert_clear`/`alarm_off`，**正在念的告警被立刻切断**。
或交互式：`./tools/run.sh` 然后输入 `/temp 45 90`（注入 4 次超阈值读数，之后自动回落到真实值）。

**(b) 文字对话 → Ollama 回复 → Piper 播放**

```bash
./tools/run.sh                     # 交互：输入 "你好"，听回复
./tools/run.sh --ask "你好，请用一句话介绍你自己"   # 非交互，跑完自动退出
```
预期：先打印 `你> …`，随后 `AI> …`（附 LLM 耗时/token 数），1~2 s 后扬声器放出合成语音。

**(c) 语音输入 → Vosk 识别 → 对话 → Piper 播报**

```bash
./tools/run.sh
你> /voice 4          # 看到“录音 4s”提示后，对着 INMP441 说一句话
```

或不用现场说话，用已有 WAV 跑完整闭环：

```bash
./tools/run.sh --voice-test /tmp/piper_asr_test.wav
```

预期：`asr_result`/`识别: '…'` → `chat_reply` → `speak_start/speak_done <chat>`。
后台服务模式：`./tools/voice.sh 4`（FIFO 触发）。
实测 Piper 合成 3 句 → Vosk **3/3 全对**；真实麦克风声学回环（播放测试语音同时录音）
也识别为“你好今天天气怎么样”，置信度 0.991。

**(d) CPU / 内存占用**

```bash
./tools/run.sh --stats-interval 5      # 每 5 s 打印/记录一次资源占用
./.venv/bin/python tools/selftest.py --only E   # 直接给出推理阈值结论
```
或用 `/status` 随时查看：主进程空闲 30 MB（首次 `/voice` 加载 Vosk 后约 180 MB）、
传感器 22 MB、TTS 347 MB（合成瞬间约 320% CPU，即 4 核短暂跑满）、Ollama 34 MB，
系统仍余 4.4~5.0 GB 内存、SoC 42~54 °C。

**(e) 唤醒词 / 免按键（最直观）**

```bash
./tools/run.sh --wake --wake-stats-interval 5
# 对着麦克风说“小康 小康”，然后说“今天天气怎么样”
# 预期：wake_detected → 录音 4s → asr_result(source=wake) → chat_reply → speak_done <chat>
```

不喊唤醒词、只验证“唤醒后的闭环”：

```bash
# 后台服务运行时
./tools/wake.sh trigger
# 接下来最多 5 秒对着麦克风说话；没有语音会看到 wake_timeout，不会调用 Ollama
```

离线校准（不需要麦克风/不启动助手）：

```bash
./tools/wake.sh test /tmp/wake-phrase.wav
# 或
./.venv/bin/python -m assistant.app --wake-test /tmp/wake-phrase.wav
```

暂停/恢复：

```bash
./tools/wake.sh stop      # 日志出现 wake_paused reason=user，麦克风释放
./tools/wake.sh start     # 日志出现 wake_resumed，状态回到 listening
./tools/wake.sh status    # 同时输出 logs/wake-state.json（状态/触发/CPU）
```

预期事件：`wake_listening`（`plughw:2,0`, `16k_stereo_s16->left`）→ `wake_detected` →
`voice_record(source=wake)` → `asr_result(source=wake)` → `chat_reply` →
`speak_done <chat>` → `wake_turn_done`。非唤醒词只产生 `wake_stats`（VAD/CPU），不产生对话事件。

**(f) 打断（barge-in）**

```bash
# 1) 口令延迟：口令 WAV 代替麦克风，真 Vosk + 真 aplay 播放回复（无声卡用 --backend silent）
./.venv/bin/python tools/bench_barge.py --trials 3
# 2) 自激检查：真麦克风 + 真放音，没人说话，看会不会被自己的回声触发
./.venv/bin/python tools/bench_barge.py --echo-check 8
# 3) 整条链路（含 app 的取消/丢弃/播放器）——用口令 WAV 代替麦克风，可重复：
./tools/run.sh --barge-source file:logs/bench-barge/stop_pad.wav --sensor sim
你> 请详细介绍一下树莓派能做什么，多说几句
```

预期：`speak_start <chat>` 之后出现 `barge_listening device=…`（只在播放时占用麦克风）→
`barge_heard`（`at_s≈0.8`）→ `speak_stopped` → `barge_in`（`latency_ms` 是个位数毫秒，
`cancelled=True`）→ `barge_done` → `barge_stopped`；`AI>` 行会标注“已打断”。
晚到的合成结果只记 `speak_skipped`，不会再念出来。**实测：开口 → 音箱安静中位 646 ms**。
运行结束看 `barge_summary`：`barges=N errors=0`，且唤醒监听那条 `错误=0`
（说明 linger 期间没有和 `arecord` 抢设备）。

### 6.3 本轮实测：延迟 / 争用 / 打断报告

环境：Pi 4B（4 核）、Ollama `qwen2.5:0.5b`（热模型）、Piper `zh_CN-huayan-medium`、
Vosk `vosk-model-small-cn-0.22`、`plughw:2,0` 同卡放音+录音。

**(a) 纯文本链路（无视觉争用，6 轮中位，6/6 成功）**

| 指标 | 中位 |
|---|---|
| TTFT（首个 token） | **508 ms**（负载停掉后再测为 526 ms） |
| 整段生成完毕 | **2771 ms**（复测 3062 ms） |
| 生成速度 | **9.1 tok/s**（复测 8.5） |
| 首句可播（流式 TTS 第一句） | **2.09 s** |
| 极端慢轮（冷模型/抖动） | TTFT 1361 ms、整段 13.6 s（6 轮里 1 轮） |

**(b) YOLO 争用（`imgsz=256`、2 fps、同一块 Pi）**

| 配置 | TTFT | 整段 | 生成速度 |
|---|---|---|---|
| 无负载 | 508 ms | 2771 ms | 9.1 tok/s |
| 默认（2 线程, nice 10） | 833 ms (**+64%**) | 6581 ms (**+138%**) | 5.3 (**−42%**) |
| 温和（1 线程, nice 19） | 1059 ms (+106%) | 4373 ms (+66%) | 4.5 (−51%) |
| 停掉负载后 | 526 ms (+3%) | 3062 ms (+11%) | 8.5 (−7%) |

结论：`nice` 并不能救实时性（nice 19 + 1 线程的 TTFT 反而更差，因为 Ollama 也要等
调度），**2 线程 + nice 10 的默认档反而更好**；负载停掉后 30 s 内延迟回到 +3%。
视觉推理应与对话错峰（例如只在没人说话时跑），而不是压缩 nice。

**(c) 打断延迟（`tools/bench_barge.py`：口令 WAV 代替麦克风，真 Vosk + 真播放器，3 次）**

| 指标 | 中位 | 目标 |
|---|---|---|
| 开口 → 命中 | **642 ms**（633 / 642 / 1189） | — |
| 命中 → 停播 | **0~1 ms**（真 `aplay` 下 5~11 ms） | — |
| **开口 → 音箱安静** | **646 ms**（637 / 646 / 1192） | < 1 s ✅ |
| 首次（未预热 / 预热后） | 4124 / 1173 ms | 只影响开机第一句 |

3/3 成功，识别结果都是 `停下来`（说“停下”时 Vosk 补了个“来”，包含匹配照样命中）。
误差主要来自 Vosk 的中间结果节奏（0.1 s 一帧），不是回调开销。

**(d) 打断期间的开销**：`barge-watcher` 只在播放时运行，Vosk 解码约占 **10~25% 单核**；
播放结束 + `linger` 后线程关闭 `arecord`，麦克风归还唤醒监听。打断后 LLM 连接被关闭，
不再产生 token（`llm_cancelled` 的 `tok=0`）。

**(e) 麦克风增益修复（2026-11-22，麦克风恢复后）**

| 指标 | 修复前 | 修复后 |
|---|---|---|
| `MicSource` 第一块（16 kHz，3× 增益） | 峰值 **32767（削波）/ RMS 5892** | 峰值 **225 / RMS 68** |
| 请求 3.0× 实际生效 | **~1.14×**（被上电冲击否决） | **3.00×** |
| 5 s `mic_test.py` 峰值（安静房间） | -13.4 dBFS（原始值，其实是爆音） | -20.6 dBFS（3× 增益后，真实本底） |
| `barge_summary.peak_rms` | 0（数字静音那轮）/ 5892（爆音） | **182**（安静自检）、**8621**（播放回声） |
| 回声削波 | — | **0 个样本**（峰值 27669 = -1.5 dBFS） |

---

## 7. 真实硬件接入（I2S 功放 + 麦克风 + DHT11）

### 7.1 接线（与 `googlevoicehat-soundcard` overlay 的引脚定义一致）

| 信号 | 物理引脚 | BCM | 接到 |
|---|---|---|---|
| I2S BCLK | Pin12 | GPIO18 | 功放 BCLK **和** 麦克风 SCK |
| I2S LRCLK | Pin35 | GPIO19 | 功放 LRC **和** 麦克风 WS |
| 数据（麦克风→Pi） | Pin38 | GPIO20 | INMP441 **SD/DOUT** |
| 数据（Pi→功放） | Pin40 | GPIO21 | MAX98357A **DIN** |
| 电源 | 3.3V / 5V | — | INMP441 VDD=3.3V；MAX98357A VIN=5V；GND 共地 |
| 声道 | — | — | INMP441 **L/R → GND**（左声道） |
| DHT11 | Pin7 | GPIO4 | DATA + **10 kΩ 上拉到 3.3V**；VDD=3.3V；GND 共地 |

> MAX98357A 的 `GAIN`/`SD` 悬空 = 默认增益 + 常开，可以直接出声；声音偏小可把 GAIN 接 GND
> （GAIN→GND = 15 dB，悬空 = 9 dB，GAIN→VDD = 12 dB，100 kΩ 到 VDD/GND = 6/3 dB）。

### 7.1.1 完整接线图（整机，11 根信号线）

```text
                                  ┌───────────────────────────┐
   5 V / 2.5 A ─────────────────► │  Raspberry Pi 4B  40-pin  │
                                  └───────────────────────────┘
        │
        │  （5 V 同时给功放 MAX98357A 和雷达 LD2410B 供电）
        │
        ├── I2S 播放  GPIO18/19/21 ──► MAX98357A ──► 4–8 Ω 喇叭
        ├── I2S 录音  GPIO18/19/20 ◄── INMP441
        ├── 雷达      GPIO14/15/17 ──► HLK-LD2410B
        ├── 温湿度    GPIO4        ──► DHT11（+10 kΩ 上拉）
        └── 数字量    GPIO22/23    ◄── 空气质量 DO / 水位 DO
```

**① I2S 总线：功放和麦克风共用时钟，两根数据线方向相反**

```text
   Pin12  GPIO18  PCM_CLK  ──┬──► 功放 BCLK
                             └──► 麦克风 SCK      ← 同一根线并联两个负载（Pi 输出）
   Pin35  GPIO19  PCM_FS   ──┬──► 功放 LRC
                             └──► 麦克风 WS       ← 同上
   Pin40  GPIO21  PCM_DOUT ────► 功放 DIN         ← 单向：Pi → 功放
   Pin38  GPIO20  PCM_DIN  ◄──── 麦克风 SD        ← 单向：麦克风 → Pi
   Pin1/17               3V3 ──► 麦克风 VDD       ← 1.8–3.3 V，勿接 5 V
   Pin2/4                  5V ──► 功放 VIN        ← 3.3 V 也能响，但音量小
   Pin6/9/14/20/25…      GND ──► 功放 GND + 麦克风 GND  ← 必须共地
   —                    GAIN/SD 悬空 ──► 功放默认增益、常开
   —                    L/R → GND   ──► 麦克风只输出左声道
```

> BCLK 和 LRCLK 是**一根线并联两个人**（Pi 输出 → 功放 + 麦克风同时接）；
> 数据线是**两条独立的单向线**：`GPIO21` 只往功放发，`GPIO20` 只从麦克风收。
> 把这两根接反是最常见的"能播放但录不到"或"能录但没声音"。

**② 喇叭：BTL 差分输出，只能接在 `+ / −` 两端**

```text
   MAX98357A  OUT+ ──┐
                     ├──► 4 Ω / 8 Ω 喇叭（3 W 以内）
   MAX98357A  OUT− ──┘        ⚠ 两端都不能接 GND，也不能接 3.5 mm 插座的公共地
```

**③ DHT11（温湿度，BCM4）**

```text
   3V3  ──┬── DHT11 VDD(1)
          │
          └── 10 kΩ ──┬── DHT11 DATA(2) ──► Pin7  GPIO4
                      │
   GND  ──────────────┴── DHT11 GND(4)          （DATA 与 3.3 V 之间必须有一个上拉）
```

> 上拉一定接 **3.3 V**，不要接 5 V：DHT11 允许 5 V 供电，但 DATA 上拉到 5 V 会把 GPIO4 顶到 5 V。
> 实物若是 3 脚模块（VDD/DATA/GND，板载上拉），照模块丝印接即可，不用外加上拉。

**④ 人体存在雷达 HLK-LD2410B（UART0 + OUT）**

```text
   5V   ──► VCC        ⚠ 模块自带 LDO，VCC 给 5 V 最稳；逻辑电平仍是 3.3 V
   GND  ──► GND        （与 Pi 共地，否则串口收到的都是垃圾字节）
   Pin8   GPIO14  TXD0  ──► 雷达 RX     （Pi 发 → 雷达收）
   Pin10  GPIO15  RXD0  ◄── 雷达 TX     （雷达发 → Pi 收；默认 256000 bps）
   Pin11  GPIO17        ◄── 雷达 OUT    （高 = 有人；UART 挂了也能判 presence）
```

> TX/RX **必须交叉**：Pi 的 TXD 接雷达的 RX，反之亦然。雷达是 3.3 V 逻辑，别把它接到
> 5 V 的 TTL 上；`/dev/serial0` 已通过 `dtoverlay=disable-bt` 指向真串口 PL011（`ttyAMA0`）。
> 只想用 OUT、不想读串口时用 `--no-uart`。

**⑤ 两个数字量 DO 传感器（空气质量 / 水位）**

```text
   3V3  ──► VCC           ⚠ 优先 3.3 V：很多 DO 模块开漏输出的上拉是接到自身 VCC 的，
                           用 5 V 供电会把 5 V 送到 GPIO22/23
   GND  ──► GND
   Pin15  GPIO22  ◄── 空气质量 DO   （空闲高，低 = 空气差）
   Pin16  GPIO23  ◄── 水位 DO       （空闲高，低 = 水满）
```

> **上拉归属**：代码只在 `--sensor gpio` 启动数字量进程时才打开内部上拉
> （`GPIO22/23 = PUD_UP`、`GPIO17 = PUD_DOWN`）；其他模式（`--online --wake` 等）不会碰这些引脚，
> 引脚停留在启动默认的**下拉**状态（实测 `pinctrl get 22,23` → `ip pd`）。所以：
> **DO 输出若是开漏，必须在模块侧或引脚侧自己加 10 kΩ 到 3.3 V**，否则"空闲高"会读成低、一直误报。

**⑥ 40 针排针占用表（本机 2026-12-01 实测）**

| Pin | BCM | 用途 | Pin | BCM | 用途 |
|---|---|---|---|---|---|
| 1 | 3V3 | → INMP441 VDD / DHT11 / DO 模块 VCC | 2 | 5V | → MAX98357A VIN |
| 3 | GPIO2 | I2C-1 SDA（`i2c_arm=on`，当前无设备） | 4 | 5V | → LD2410B VCC |
| 5 | GPIO3 | I2C-1 SCL（同上） | 6 | GND | **公共地** |
| 7 | GPIO4 | DHT11 DATA（+10 kΩ 上拉到 3.3 V） | 8 | GPIO14 | UART0 TXD → 雷达 RX |
| 9 | GND | 公共地 | 10 | GPIO15 | UART0 RXD ← 雷达 TX |
| 11 | GPIO17 | 雷达 OUT（高 = 有人） | 12 | GPIO18 | **I2S BCLK ⛔ 勿占用** |
| 13 | GPIO27 | 空闲 | 14 | GND | 公共地 |
| 15 | GPIO22 | 空气质量 DO | 16 | GPIO23 | 水位 DO |
| 17 | 3V3 | 备用 3.3 V | 18 | GPIO24 | 空闲 |
| 19 | GPIO10 | 空闲（SPI 未开） | 20 | GND | 公共地 |
| 21 | GPIO9 | 空闲 | 22 | GPIO25 | 空闲 |
| 23 | GPIO11 | 空闲 | 24 | GPIO8 | 空闲 |
| 25 | GND | 公共地 | 26 | GPIO7 | 空闲 |
| 27 | GPIO0 | **ID_SD ⛔ HAT EEPROM 专用** | 28 | GPIO1 | **ID_SC ⛔ 同上** |
| 29 | GPIO5 | 空闲 | 30 | GND | 公共地 |
| 31 | GPIO6 | 空闲 | 32 | GPIO12 | 空闲 |
| 33 | GPIO13 | 空闲 | 34 | GND | 公共地 |
| 35 | GPIO19 | **I2S LRCLK ⛔ 勿占用** | 36 | GPIO16 | 空闲 |
| 37 | GPIO26 | 空闲 | 38 | GPIO20 | **I2S DIN（麦→Pi）⛔** |
| 39 | GND | 公共地 | 40 | GPIO21 | **I2S DOUT（Pi→功放）⛔** |

**⑦ 供电与布线规则**

1. **一个 5 V / 2.5 A 以上的电源**：MAX98357A 在 5 V/4 Ω 满功率时峰值 ~3 W，加上 Pi 自己
   峰值 1.2 A，用手机充电头容易在音量最大时掉电重启（表现为"播到高潮突然重启/爆音"）。
2. **所有模块必须共地**：Pi 的 GND、功放 GND、麦克风 GND、雷达 GND、DO 模块 GND 全部连一起；
   只连信号不连地，是最常见的"波形乱跳/串口乱码"。
3. **I2S 五根线尽量短**（< 20 cm），BCLK 是 2.4 MHz 方波；杜邦线过长会出现周期性咔哒声。
4. **3.3 V 只给逻辑和麦克风**：INMP441 VDD 绝不能接 5 V（会立刻烧）；DO 模块优先 3.3 V。
5. **别碰 GPIO18/19/20/21**，也别忘了 `dtoverlay=googlevoicehat-soundcard` 已经把这四个脚
   复用到 PCM 功能（`pinctrl get` 显示 `a0`），此时它们不能当普通 GPIO 用。
6. 3.5 mm 耳机口（`bcm2835 Headphones`）与 I2S 是**两张独立的卡**，可以同时存在；
   I2S 出声不受耳机口插拔影响。

**⑧ 本机实测自证（2026-12-01）**

| 项目 | 实测输出 |
|---|---|
| `config.txt` | `dtparam=i2s=on` + `dtoverlay=googlevoicehat-soundcard`（在 `# >>> pi-local-ai I2S` 注释块内）；`enable_uart=1` + `dtoverlay=disable-bt` |
| 声卡枚举 | `aplay -l` → card 0 `vc4-hdmi-0`、1 `vc4-hdmi-1`、2 `Headphones`（3.5 mm）、**3 `sndrpigooglevoi`** |
| I2S 引脚 | `pinctrl get 18,19,20,21` → 全部 `a0`：`GPIO18=PCM_CLK`、`19=PCM_FS`、`20=PCM_DIN`、`21=PCM_DOUT` |
| 其他引脚 | `4: ip pu hi`（DHT 上拉有效）、`14: a0 pn hi` / `15: a0 pu hi`（串口）、`17: ip pd hi`（雷达 OUT=有人）、`22/23: ip pd hi`（DO 空闲高） |
| 串口 | `/dev/serial0 -> ttyAMA0`（PL011 rev3）；`cmdline.txt` **没有** `console=serial0`，串口可被应用独占 |
| 录音中 | 12 次采样：`GPIO18/19` 在 hi/lo 翻转（时钟正常）、`GPIO20` 恒 `lo` → 麦克风没往 SD 线送数据（见 §7.4） |

**⑨ 最容易接错的九处（每一条都对应一个症状）**

| 接错 | 症状 | 一眼确认 |
|---|---|---|
| 麦克风 SD 接到 GPIO21（功放 DIN） | 播放正常但**录不到** | `pinctrl get 20` 录音中恒 `lo` |
| 功放 DIN 接到 GPIO20 | 既录不到也放不出 | 同上，且播放时 GPIO20 被 Pi 驱动 |
| INMP441 的 L/R 悬空 | 数据落在右声道 | `mic_level.py`：左 0、右有信号 |
| INMP441 VDD 接 5 V | 模块立刻发热报废 | 万用表量 VDD 应为 3.3 V |
| 两根 I2S 时钟只接了功放 | 麦克风无时钟 → 恒 `lo` | `GPIO18/19` 录音中不翻转 |
| 雷达 TX/RX 没交叉 | 串口零字节、CRC 全错 | `python test_do_sensors.py` 打印的字节数恒 0 |
| 雷达与 Pi 没共地 | 串口乱码、偶发掉线 | 量雷达 GND 与 Pi GND 应导通 |
| DO 模块用 5 V 供电且上拉到 5 V | 读数恒高、永远不报警 | 量 GPIO22/23 静态电压应 3.3 V |
| 喇叭一端接 GND | 功放发热、声音失真/保护 | BTL 输出两端对地都不该短路 |

**⚠ 卡号会变：`plughw:2,0` 现在不是 I2S 了**：本次开机 `2` 是 3.5 mm 耳机口、`3` 才是 I2S。
照老文档写 `aplay -D plughw:2,0` 会打到没接喇叭的耳机口 → "完全没声音"，很容易误判成功放坏了。
一律用 `--audio-device auto`（按卡名识别）或先 `--list-audio` 看清楚，接好线后的验证顺序：

```bash
aplay -l                                  # 找到 sndrpigooglevoi 的卡号
pinctrl get 18,19,20,21                   # 四个脚必须是 a0；录音时 18/19 会翻转
./tools/hw_check.sh                       # config + 声卡 + 播放 + 录音分析 + DHT + 自检 F
./.venv/bin/python tools/mic_level.py --pins   # 录音中 GPIO20 有没有在翻转（判麦克风死活）
```

### 7.2 启用 I2S 声卡

```bash
sudo ./tools/enable_i2s.sh     # 备份 config.txt，幂等写入：
                               #   dtparam=i2s=on
                               #   dtoverlay=googlevoicehat-soundcard
```

**本机实测：不需要重启就生效了**（overlay 可以运行时加载）：

```bash
sudo modprobe snd_soc_simple_card
sudo dtoverlay googlevoicehat-soundcard
aplay -l ; arecord -l     # 立刻出现新的 I2S 卡（本机 2026-11-30 为 card 2，2026-12-01 为 card 3）
```

```
card 2: sndrpigooglevoi [snd_rpi_googlevoicehat_soundcar], device 0:
        Google voiceHAT SoundCard HiFi voicehat-hifi-0 ...
```
同时 `pinctrl get 18..21` 变成 `a0`：GPIO18=PCM_CLK、19=PCM_FS、20=PCM_DIN、21=PCM_DOUT，
`/proc/device-tree/soc/i2s@7e203000/status` = `okay`。config.txt 里的两行也已写入，
**以后每次开机自动生效**（重启后卡号可能变化，所以代码按卡名识别而不是写死卡号）。

`audio_scan.sh` 会把每张卡的播放/录音结果与录音信号分析写进
`logs/audio_scan-<时间>/report.json`，并直接告诉你该用 `--audio-device plughw:N,0`。

**接好硬件/重启后只要一条命令**：

```bash
./tools/hw_check.sh     # config.txt + 声卡列表 + 播放探测 + 麦克风录音分析 + DHT 引脚扫描 + 自检 F
```

结果全部落在 `logs/hw_check-<时间>/hw_check.log`（以及 `selftest-*/hardware.json`）。

**卡号不写死**：卡号由内核枚举顺序决定。`audio.py` 按卡名识别 I2S
（`voicehat`/`i2s`/`simple`/`max98357`/`hifiberry`…），`--audio-device auto` 先试 I2S，
再回退 3.5 mm（2026-12-01 为 `plughw:2,0`；11-30 那次是 `plughw:3,0`，两张卡刚好对调过）→ HDMI → `default`，每个候选都真正打开一次才采用。
可用 `--list-audio` 查看识别结果，或 `--audio-device plughw:2,0` 强制指定。

### 7.3 当前实测状态（本机，如实记录）

| 项目 | 结果 | 证据 |
|---|---|---|
| I2S 声卡 | ✅ 有 `sndrpigooglevoi`（播放+录音都出现）。**卡号会随启动顺序变化**：11-30 为 card 2，12-01 为 **card 3** | `aplay -l` / `arecord -l`；`/proc/asound/cards` |
| I2S 引脚 | ✅ 已复用：18=PCM_CLK 19=PCM_FS 20=PCM_DIN 21=PCM_DOUT | `pinctrl get 18..21` |
| 功放播放（ALSA 层） | ✅ speaker-test rc=0；48k 测试音 1.01 s 用时 1.01 s；Piper 语音 **2.06 s** 播完 | `selftest` F1/F5 |
| Piper → I2S | ✅ `auto` 选中 I2S 卡（11-30 日志为 `plughw:2,0`，12-01 为 `plughw:3,0`——同一个“按卡名识别”逻辑） | `hardware.json` 的 `e2e.device` |
| 麦克风录音 | ✅ **2026-11-22 二次复测：已恢复正常**（重新接线/换到 `plughw:2,0` 后）。左声道环境 RMS≈**-57 dBFS**、放音回声峰值 RMS **8621**（含 3× 增益），0 削波；`barge_summary.peak_rms` 从 0 → **182** | `mic_test.py`、`bench_barge.py --echo-check 8` |
| 麦克风录音（2026-10-20） | ✅ **左声道有信号**（RMS -54.6 dBFS / 峰值 -20.6 dBFS；说话时 RMS 可达 -30.9 / 峰值 -1.4）；右声道静音 = L/R 接 GND 的正常现象 | `mic_test.py --meter`、`selftest` F2 |
| I2S 引脚复用 | ✅ `18=a0 PCM_CLK 19=a0 PCM_FS 20=a0 PCM_DIN 21=a0 PCM_DOUT`，`PCM_DIN` 现在读回 **hi**（麦克风在驱动数据；此前恒为 lo） | `pinctrl get 18..21` |
| 真实 DHT11 | ✅ **BCM4 checksum 通过**（单次 ~22 ms）；读数会波动：**26.0~52.0 °C / 44.0~90.0%**。注意远离 Pi/功放热源，勿用单次读数判断环境 | `dht_scan.py`、`selftest` F3/F4 |
| 3.5 mm 回退 | ✅ 仍可用，未受 I2S 影响。**卡号与 I2S 恰好对调**：12-01 耳机口是 `plughw:2,0`、I2S 是 `plughw:3,0`（11-30 反之） | `audio_scan.sh` |

**两项历史问题都已解决**：INMP441 的接线/供电已正常，左声道能录到有效信号；
真实 DHT11 也已接通，并修复了 bit-bang 驱动的位读取顺序错误（原来把 50 µs 低电平
当成高电平，所有 bit 都读成 1）。现在 I2S 总线和传感器链路都完整工作。

> **2026-11-22 更新（如实记录）**：上午麦克风曾变成**数字静音**（48 kHz S32_LE 与
> 16 kHz S16_LE 两种格式录 3 s 样本全为 0，`PCM_DIN` 恒 lo）；**当天下午重新接线、
> 统一用 `plughw:2,0` 后恢复**：左声道有信号、`PCM_DIN` 读回 hi、`--echo-check` 峰值
> RMS 8621。上午那轮因此只能用 `--barge-source file:口令.wav`（录音代替麦克风）验收，
> 见 §4.2.3 / §6.3。
>
> **同时修掉“音量很小”的真正原因**（与增益数值无关）：voiceHAT 卡每次打开录音都有
> 一段**上电 DC 冲击**，实测第一块 100 ms 峰值 **32767（削波）/ RMS 5892**，
> 而房间本底只有 **≈70**。`apply_gain_wav()` 的峰值限制看到 32767 就把请求的 3.0×
> 自动降到 ~1.1×，于是“加了增益还是很小”。现在：
>
> * `--mic-settle 150`（默认）：录音开头 150 ms 淡入，冲击被抹平（首块变成峰值 225 / RMS 68）；
> * 限制系数改用 **99.9 分位“语音峰值”** 而不是绝对最大值，单个爆音不再否决增益；
>   超出满量程的样本硬限幅（`np.clip`），**永不回绕**；
> * 默认 `--mic-gain` 2.0 → **3.0**（+9.5 dB），`wake_vad_rms` 180 → **140**、
>   `barge_rms` 320 → **300**（按新增益重新标定）。
>
> 效果：`MicSource` 第一块从 **峰值 32767 / RMS 5892** 变成 **峰值 225 / RMS 68**；
> `microphone` 增益实测 **3.00× 全额生效**（此前被压到 ~1.14×）。
> 仍需人工验证的只剩“**人喊停下来**”这一步（机器不能代替人发声），做法见 §9。

### 7.4 麦克风（INMP441）单独验证

```bash
arecord -l                                                   # 重启后应出现采集设备
arecord -D plughw:<卡号>,0 -c2 -r48000 -f S32_LE -d 5 /tmp/test.wav
./.venv/bin/python tools/mic_test.py --seconds 5 --meter     # 边录边看电平条
./.venv/bin/python tools/mic_test.py --seconds 5 --play      # 录完回放（放大后的副本）
./.venv/bin/python tools/mic_test.py --seconds 5 --gain 4    # 试更大的增益
```

`mic_test.py` 现在会**同时打印两套电平**：录音原始值，以及套用 `--mic-gain`（默认 3.0×）
+ `--mic-settle`（默认 150 ms 淡入）之后的值——**后者才是 Vosk / 唤醒 / 打断真正看到的信号**。
判据看“峰值 dBFS”：**≈ -10 dBFS 最理想**；< -30 dBFS 说明还偏小（加 `--gain`），
> -1 dBFS 说明太响（自动限幅，降 `--gain`）。`--play` 用的副本会**额外补到 ≈ -1 dBFS**
> （只影响回放，识别用的数据不动），否则安静房间里 3× 之后听着还是很小声。

`/mic 5 play` 也会回放；它使用 `--mic-gain`（默认 3.0×）+ 淡入后播放，原始诊断 WAV 不变。

`--meter` 会打印每 ~200 ms 的峰值条：**全是 -120/-187 dBFS 就是没有任何数据**，
有声音时会出现 `####` 条。判据：左声道峰值 > -50 dBFS 即说明麦克风有信号；安静环境
RMS 可能低于 -45 dBFS，不代表硬件坏（自检按峰值/非静音判断）。

**双声道实时电平表（先排查“喊话没反应”到底卡在哪一环）**：

```bash
systemctl --user stop pi-local-ai            # 麦克风是独占的，先让常驻服务放手
./.venv/bin/python tools/mic_level.py --pins # 10 s：左右声道 RMS + PCM_DIN(GPIO20) 采样
./.venv/bin/python tools/mic_level.py --seconds 20 --gain 4
systemctl --user start pi-local-ai           # 测完恢复
```

它每 100 ms 打一块 `L |████····| -38.2 dBFS  R |········| -120.0 dBFS`，跑完给结论：

| 现象 | 结论 |
|---|---|
| 两声道都是**纯 0**（不是底噪） | 麦克风没输出数据：`--pins` 再采样 `PCM_DIN(GPIO20)`，**录音中**恒为 `lo` 就是 SD 线没接对/VDD 没电，与增益、唤醒词、设备号无关 |
| 左声道纯 0、右声道有信号 | **L/R 引脚悬空**，把 L/R 接 GND（数据才会出现在左声道） |
| 左声道有数据但最响块 < -60 dBFS | 线路/供电问题，或线太长；先 `--gain 4` 试，>6 明显失真 |
| 左声道正常 | 打印 3× 之后的峰值，`≈ -10 dBFS` 最理想；此时还在“喊话没反应”就查唤醒词/阈值（`--wake-debug`） |

`--pins` 会在**录音开始前**（空闲态）和**录音进行中**各采样一次 GPIO20——只有后者有意义：
麦克风要等 I2S 时钟跑起来才会驱动 SD 线，空闲时 `lo` 是正常的。结论里会把两行都打出来，
所以“两声道全 0 但录音中 PCM_DIN 在翻转”能被明确区分成**读取侧**问题，而不是接线问题。

> **本机实测（2026-12-01）**：`arecord -D plughw:3,0` 用 `S16_LE/48k`、`S32_LE/48k`、
> `S16_LE/16k` 各录 2 s，**左右声道全是 0**；同一时刻录音中采样 `pinctrl get 18/19/20`
> 12 次：**GPIO18(PCM_CLK)、GPIO19(PCM_FS) 都在 hi/lo 翻转**（SoC 时钟正常），
> 而 **GPIO20(PCM_DIN) 12 次全 `lo`** —— 声卡和时钟都没问题，是 INMP441 没有往 SD 线
> 送数据（供电/GND/SD 接线/L-R 悬空）。这种“全 0”任何软件参数都救不回来。

结论里还会把“增益后峰值”和 VAD 下限 `--wake-vad-rms`（默认 140）一起打印，
可以直接看出“有电平但过不了 VAD”这种情况。设备被别的进程占用时它不会硬闯，而是打印
占用者的 pid 和命令，并提示先 `systemctl --user stop pi-local-ai`。

**本机实测（2026-10-20 复测）**：`plughw:2,0` 能录满 5 s，左声道说话时
**RMS -30.9 dBFS / 峰值 -1.4 dBFS**，安静时 **-54.6 / -20.6**；右声道静音是
L/R 接 GND 的正常现象。此前两个声道全静音是接线/供电问题，现已解决。

**2026-11-22 灵敏度/增益修订（复测）**：`--mic-settle 150` + `--mic-gain 3.0` 下，
48 kHz S32 左声道安静时 **RMS -47.8 dBFS / 峰值 -20.6 dBFS**（原始文件 -45.5 / -13.4，
峰值其实就是上电冲击）；**真麦克风流（`MicSource`）第一块从峰值 32767 / RMS 5892
降到峰值 225 / RMS 68**，请求的 3.0× 也**全额生效**（不再被压到 ~1.14×）。
上电冲击是本机“音量很小”的真凶：`apply_gain_wav()` 用绝对峰值做限幅系数，
一块 100 ms 的爆音就足以否决整个文件的增益；现在改用 99.9 分位语音峰值 + 硬限幅。
**上限**：`--mic-gain` 最大 16，`>6` 会明显失真；声卡本身没有采集音量控件
（`amixer -c 2 scontrols` 为空），所以只能软件放大。若仍无信号，按顺序检查：

1. **VDD 必须 3.3V**（接 5V 可能已损坏 INMP441；它不支持 5V）；
2. **GND 与 Pi 共地**；
3. **SCK→Pin12(GPIO18)、WS→Pin35(GPIO19)、SD→Pin38(GPIO20)**，
   注意别把 SD 接到 Pin40(GPIO21)（那里是功放 DIN，且是 Pi 的输出方向）；
4. **L/R → GND**（左声道）；悬空时数据位置不确定；
5. 线长 < 15 cm，SCK/WS 与 SD 分开走线，避免串扰；
6. 用 `./tools/hw_check.sh` 复查（它会打印声道电平与结论）。

分析算法本身有单测（不需要麦克风）：

```bash
./.venv/bin/python tools/test_mic_analysis.py   # 合成 normal/silent/clipped 三种 WAV 并断言
```

> ✅ **语音输入已接入**：`/voice` → `record_asr`（16 kHz stereo 取左声道 + 2× 软件增益）
> → Vosk 中文小模型 → `Assistant.chat_turn()` → Piper。模型由 `tools/install.sh` 自动下载到
> `models/asr/vosk-model-small-cn-0.22`；详见 §4.2 和自检 G 阶段。

### 7.5 真实 DHT11

```bash
./.venv/bin/python tools/gpio_probe.py                    # 先看引脚上到底有没有东西
./.venv/bin/python tools/gpio_probe.py --contact --pins 4 --rounds 5 --samples 20
./.venv/bin/python tools/gpio_probe.py --watch --pins 4   # 边动线边看，接通立刻提示
./.venv/bin/python tools/dht_scan.py                      # 不确定引脚时先扫
./tools/run.sh --sensor dht11 --dht-pin 4 --no-chat --run-seconds 20
# 真实数据触发告警（阈值设在实际温度下方，不用加热）
./tools/run.sh --sensor dht11 --dht-pin 4 --no-chat --temp-high 20 --run-seconds 20
```

`gpio_probe.py` 是判断「线到底接上没有」的最快办法：它分别用内部下拉/上拉各读 N 次。

| 读数（下拉/上拉） | 含义 |
|---|---|
| `11111/11111` | 引脚上有**外部上拉**（DHT 的 10 kΩ 在线上）——接线正确 |
| `00000/11111` | 引脚**悬空**，只受内部上下拉影响——DATA 没接到这个脚 |
| `00000/00000` | 被拉低/GND 短路 |
| 同一设置下 0/1 混合 | **接触不良**（面包板孔松、杜邦线虚接）——`--contact` 会直接指出 |

**本机实测（2026-10-20）**：BCM4 已接通，`gpio_probe.py --contact` 连续 3 轮都是
`20/20` 高、外部上拉在线；`dht_scan.py --pins 4` 读到 **50.0 °C / 86.0%**，
连续 10 次成功。后续自检/服务运行中读数在 **26.0~52.0 °C / 44.0~90.0%** 间波动
（checksum 仍通过，单次约 22 ms）。

> 读数波动很大时，优先检查传感器是否靠近 Pi、功放或其它热源，或是否被手/呼吸影响。
> 如果室温稳定而读数仍大幅跳动，可能是兼容型号或供电/上拉质量一般；换 DHT22 或
> I2C SHT31 更稳。不要用单次读数判断环境温度。

> 🐞 **本次修复的驱动 bug**：`_bitbang()` 里两个 `wait_level()` 的等待顺序反了——
> 它测到的是 50 µs 低电平而不是高电平，所有 bit 都被判成 1，checksum 必然失败。
> 另外 DHT 第 40 bit 之后没有下降沿可测，改为读前 39 bit，再用 checksum 反推最后一位。
> 修复后 `dht_scan.py` 和 `selftest` 都能读到数据（checksum 稳定通过；数值仍可能波动）。

> ⚠️ **不要接在 GPIO21（物理 Pin40）**：那是 I2S 功放的 DIN，由 I2S 外设驱动输出，
> DHT 永远读不到。用 BCM4/Pin7 或其它空闲脚（17/27/22）。

**读不到数**的排查顺序（`dht_scan.py` 会逐条对照）：

1. **供电**：VDD 必须 3.3V，GND 与 Pi 共地；
2. **DATA 引脚**：物理 Pin7 = BCM4（插在 Pin11/12 上读不到）；
3. **上拉**：DATA↔3.3V 之间 10 kΩ，没有上拉时线浮空，扫描全是「无应答」；
4. **型号**：DHT22/AM2302 用 `--model DHT22`；
5. **引脚冲突**：被 I2S/串口/1-wire 占用时无应答，换空闲 GPIO；
6. **损坏/供电不足**：换传感器或换 USB 供电；
7. **权限**：读 `/dev/gpiomem` 需 `gpio` 组（`sudo usermod -aG gpio $USER` 后重新登录）；
   本项目 venv 已含 `RPi.GPIO`，无需额外 apt 包。

### 7.6 硬件排错表

| 现象 | 处理 |
|---|---|
| 重启后 `aplay -l` 仍无新卡 | `dmesg \| grep -i i2s` 看 `simple-card` 报错；`grep -E 'i2s\|googlevoicehat' /boot/firmware/config.txt` 确认两行都在；重跑 `enable_i2s.sh` 再重启 |
| 有卡但没声音 | `speaker-test -D plughw:<卡号>,0 -c2 -t sine -f 440 -l1`；MAX98357A：VIN=5V、GND 共地、SD 悬空=开；喇叭接 `+/-` 两端（不要接地） |
| 声音小/失真 | GAIN 接 GND；`--length-scale 0.9`；确认素材 44.1/48 kHz（I2S 卡通常只支持这两个） |
| `auto` 没选 I2S 卡 | 卡名不含关键词时识别不到：`--list-audio` 看建议，用 `--audio-device plughw:<卡号>,0` |
| 录音全静音 | INMP441：VDD=3.3V、**L/R 接 GND**（否则数据在右声道）、SD→GPIO20；`./.venv/bin/python tools/mic_level.py --pins` 会分别打印左右声道 RMS，并在两个声道都是**纯 0** 时告诉你**录音中** `PCM_DIN(GPIO20)` 有没有波形（`pinctrl get 20` 恒为 `lo` = 麦克风没在输出，只能查线/供电；判断方法见 §7.4） |
| 录音底噪大/削波 | 电源纹波（用 Pi 3.3V 引脚或独立 LDO）、线太长、I2S 时钟受 WiFi/HDMI 干扰 |
| 放音有“滋滋”/电音/电流声 | 云端 TTS 是 24 kHz 分块到达的，早期版本对**每个分块单独** `resample_poly`，滤波器两头被零填充，块边界处波形被压到 0（实测跳变 5560~6053 LSB，而波形自身最大斜率只有 691），每秒几十次 → 宽带咔哒串。现由 `assistant/duplex.py::StreamResampler` 跨块保留滤波器上下文（跳变 ≤ 理想斜率，已无点击），并给 24k→48k 插值留 1 dB 余量（`--playback-headroom-db`）后 `np.clip`。仍听到噪声时看 `logs/events.jsonl` 里的 `audio_params`（协商格式 vs 卡的原生格式）和 `audio_clip`（真的削波了才记） |
| DHT 偶发 checksum | 线上拉不足/太长；`--sensor-interval` 不要小于 1 s |


---

## 8. 排错

| 现象 | 原因 / 处理 |
|---|---|
| 启动时提示 `Ollama 不可达` | 没启动：`./tools/start_ollama.sh`；看 `logs/ollama_serve.log` |
| 提示模型未拉取 | `OLLAMA_MODELS=models/ollama ./vendor/ollama/bin/ollama pull qwen2.5:1.5b` |
| 完全没有声音，日志里 `audio_backend backend=none` | 没有能打开的 ALSA 设备：`aplay -l` 看编号，然后 `--audio-device plughw:2,0` 明确指定 |
| `aplay: audio open error: Unknown error 524` | `default` 设备在无 HDMI 时打不开 —— 用 `--audio-device plughw:2,0`（3.5 mm）或 `plughw:0,0`（HDMI） |
| 说话有咔嗒声/太快太慢 | `--length-scale 0.85`（更快）或 `1.2`（更慢）；`--tts-threads 0` 用满核（更快但更吃 CPU） |
| 首次对话要等 7~8 s | Piper 模型加载（一次性）＋ Ollama 首次加载模型；之后每次约 1.4 s + 1.2 s。想彻底避免：常驻运行（`--no-chat` 或一直开着 REPL） |
| 告警来得比对话慢半拍 | 若告警恰好在合成一段长对话文本时到来，会等这段合成结束；把 `--tts-max-chars` 调小（如 80）可缩短 |
| 告警一直响不解除 | 检查阈值/迟滞：`--hysteresis` 越大越难解除；`/status` 的“当前”会列出仍生效的规则 |
| 传感器读数为空 / `sensor_error` | 没有 DHT 驱动或没接传感器时，`--sensor auto` 在启动时真读一次，失败就**直接降级为 `sim`**（事件 `sensor_autodetect`，横幅里也是 `sim`），不再每秒报错；接了传感器但读数不稳时用 `--sensor dht11 --dht-pin N` 保留重试 |
| DHT 一直 timeout / checksum | 数据线必须接 **BCM 引脚号**（不是物理脚号）；DHT11 需要 **10 kΩ 上拉**；`--sensor-interval` 不要小于 1 s（DHT11 采样率上限 1 Hz） |
| 想换英文/其它语音 | 从 `hf-mirror.com/rhasspy/piper-voices` 下载任意 `<lang>/<voice>.onnx(.json)` 到 `models/`，然后 `--voice models/xxx.onnx` |

---

## 9. 已知限制与可以继续做的

* **INMP441 已正常**：左声道说话时 RMS **-30.9 dBFS** / 峰值 **-1.4 dBFS**，
  安静时 -54.6 / -20.6；右声道静音是 L/R 接 GND 的正常现象。`mic_test.py --meter`、
  `/mic`、分析单测均已验证，自检按“非静音 + 峰值 > -50 dBFS”判断硬件是否有信号。
* **真实 DHT11 已接通但读数会波动**：BCM4 的 checksum 通过，单次约 22 ms；实测在
  **26~52 °C / 44~90%** 之间变化。若室温没有这么高，优先检查传感器是否靠近 Pi/功放热源、
  是否被手/呼吸影响；需要更稳可换 DHT22 或 I2C SHT31。不要用单次读数判断环境温度。
  实测偶发 `DHT timeout`（约每分钟 1 次），传感器进程会继续重试并保留最近一帧。
  连续失败 3 次后会退避到每 30 秒重试一次（`--sensor-retry-after` / `--sensor-retry-interval`），
  相同 `sensor_error` 最多每 60 秒记一条（`--sensor-error-log-interval`），恢复时记
  `sensor_recovered`（含被合并的条数），不会再把 1 Hz 失败刷满 `events.jsonl`。
  **如果湿度出现 >100%（例如 114~118%）**，这是传感器/供电/上拉或接线异常的无效读数，
  F3 会如实 FAIL（不是控制台改动导致的）；请检查 3.3V/GND、10 kΩ 上拉和杜邦线，必要时更换传感器。
* **Vosk 小模型限制**：`vosk-model-small-cn-0.22` 只有 66 MB，安静环境下对 Piper 合成语音
  3/3 全对，但真实人声、口音、噪声下会有错字；录音仍是**半双工**（录完才识别）。
  要更高准确率可换更大的中文 Vosk 模型或 whisper.cpp，
  接口仍是 `record_asr()` + `VoskASR.transcribe()`。
* **打断（barge-in）只认短口令，不是真“边听边懂”**：播放期间另开一条 `arecord` 流送 Vosk，
  命中 `停下/停一下/别说了/闭嘴/安静` 才停；**没有回声消除**，所以用“精确包含匹配 + 高能量门”
  换取不误触发——说“等一下”“稍等”不会打断，长句里恰好含“停下”会（罕见）。
  实测延迟 **中位 646 ms**（开口→音箱安静），首次（预热后）1.17 s；
  代价是播放期间多 **10~25% 单核**。真机声学闭环（2026-11-22 麦克风恢复后）：
  `--echo-check 8` 实测回声 `peak_rms` **8621**、**误触发 0**、0 削波——「不会自己打断自己」
  已验收；剩下的「**人喊停下来**」必须由人完成，按 §4.2.3 的“人工验收”命令跑一遍即可。
* **打断的作用范围**：会停播放、丢队列、关 LLM 流；但已经合成到一半的 WAV 无法“半句”撤回
  （`speak_skipped` 只会丢掉尚未开始播放的结果）。
* **唤醒词准确率取决于“词表 + 同音别名”**：小模型可能把“小康”识别成“小抗”等，
  把“助手”识别成“住手/猪手/出手”。`config/wake.json` 的 `aliases` 就是为此存在的，
  **不是可选项**；换唤醒词后请用 `./tools/wake.sh test 你的录音.wav` 校准，必要时加
  `--wake-debug` 看 `wake_heard`。默认 `fuzzy=0.75` + `partial_hits=2` 的代价是：
  与唤醒词只差一个字的短句也可能命中；把 `fuzzy` 调到 1.0 可只认精确别名，但漏触发会增加。
* **唤醒延迟**：从说完唤醒词到开始录音约 **0.2~0.5 s**（中间结果命中），随后固定录 4 s，
  再做 ASR（复用识别器后 **0.4~1.1 s**，进程内第一次真实解码约 2~3 s）、LLM（~0.9~1.6 s）、
  Piper（~1~2 s）和播放。也就是“说完问题后约 6~10 s 听到回答”，不是即时应答；
  想更快可减小 `seconds`、换更小的 LLM 或缩短 system prompt。
* **持续聆听的 CPU 不是零**：静音时能量 VAD 不送 Vosk，实测 **0.5% 单核**；一旦有人说话，
  Vosk 解码约占 **30~100% 单核**（Pi 4；短句含初始化更高），持续说话越久占用越高。开流/预热有一次性
  0.3~2.5 s 尖峰（模型/解码器初始化）。不需要时用 `wake_stop` 暂停，CPU 降到约 0。
* **首次解码初始化**：Kaldi 在“第一次真实语音”上要初始化解码器，约 2~3 s（静音预热只能
  部分缓解）；之后复用同一个 recognizer，2 s 问题约 0.4~1.1 s。`VoskASR` 现在缓存并预热
  recognizer，`/voice` 也受益；但进程重启后的第一轮仍会慢一些。
* **麦克风是独占的**：唤醒监听、`/voice` 录音、外部 `arecord` 不能同时打开同一 `plughw`。
  本实现会在录音前暂停并关闭唤醒流，录音结束后再打开；如果外部程序占用麦克风，
  日志会出现 `wake_error: Device or resource busy`，每 3 s 重试，释放后自动恢复。
* **同卡播放会短暂影响采集**：I2S 功放和麦克风在同一张声卡上，告警/对话播放期间唤醒监听
  本来就处于 `paused(playback)`；实测个别时候 `arecord` 流会在播放时结束，监听线程会
  自动重开（`wake_listening` 再次出现），不影响告警和对话。
* **测试旁路**：`--wake-source file:<wav>` 用 WAV 代替麦克风（自检/演示，播完不循环），
  `--wake-capture <wav>` 用 WAV 代替唤醒后的 4 s 现场录音（自检用）。两者都只用于
  可重复测试，不改变生产路径；真实使用时不要加这两个参数。
* **systemd 停止耗时 2.4~9.6 s**：空闲时约 2.4 s；有 TTS/告警队列时约 9.6 s（含 TTS 子进程
  5 s join + 传感器 3 s join）。仍远低于 systemd 默认 90 s 超时。用户级服务需
  `Linger=yes` 才会在未登录时开机启动；本次验证了 enable/linger + stop/start，物理 reboot 未执行。
* **合成不可半句打断**：Piper 一次调用合成一整句（原生代码），告警最多等当前句合成完
  （排队中的对话文本已被丢弃）。彻底解决需要把长文本切句后逐句合成。
* **DHT11 精度**：温度 ±2 °C、湿度 ±5%，最快 1 Hz；更准可换 DHT22（`--dht-model DHT22`）
  或 I2C 的 SHT31（`sensors.py` 的接口就是 `read() -> (t, h)`）。
* **pyaudio 未安装**：缺 `portaudio19-dev` 且无 sudo；播放走 `aplay`，功能等价。
  有管理员权限后 `sudo apt install portaudio19-dev python3-pyaudio` 即可切换。
* **LLM 与 TTS 争 CPU**：Piper 合成会短暂占满多核，期间 LLM 延迟约翻倍（2–3 s → 4–6 s）。
  想更稳可用 `--tts-threads 1`，或把 `--length-scale` 调大（说得慢但合成更快）。
