"""Configuration container shared by every thread/process in the assistant."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

# 人设文案单独放在 config/persona.py：云端豆包（--online）与本地 Qwen 用同一份
# 设定，改语气只改那一个文件。注意这是**模块级**求值（不是 default_factory），
# 因为 app.py / tools/bench_*.py 直接读 `Config.system_prompt` 这个类属性。
from config.persona import local_system_prompt


@dataclass
class Config:
    """Everything the runtime needs; built from the CLI in :mod:`assistant.app`."""

    # ---------------------------------------------------------------- paths
    root: Path = field(default_factory=lambda: Path(__file__).resolve().parent.parent)
    voice_model: Path | None = None          # models/zh_CN-huayan-medium.onnx
    tts_out_dir: Path | None = None          # where synthesised WAVs land
    event_log: Path | None = None            # JSONL event stream
    run_dir: Path | None = None              # logs/run-<stamp>/

    # ------------------------------------------------------------------ llm
    ollama_host: str = "http://127.0.0.1:11434"
    model: str = "qwen2.5:1.5b"
    llm_timeout: float = 60.0
    history_turns: int = 6
    llm_max_chars: int = 90                  # spoken replies: ~1-3 short sentences
    llm_temperature: float = 0.4             # low: stable, less rambling
    llm_num_predict: int = 80                # token cap; ~60 Chinese chars
    #: Load the model into RAM right after startup.  The first request after a
    #: cold boot otherwise has to read ~1 GB from the SD card and can exceed
    #: ``llm_timeout`` (the service was caught by this once: 60 s timeout, then
    #: the next turn answered in 4 s).  Warm-up is a one-token request and runs
    #: in its own thread, so it never delays the wake listener or TTS.
    llm_warmup: bool = True
    llm_warmup_timeout: float = 120.0
    #: Ollama unloads an idle model after ``keep_alive``.  The old 30m value
    #: meant the *next* question after a quiet half hour paid the cold SD-card
    #: load again (measured: 78 s to first token).  This service is dedicated to
    #: the assistant and the 1.5B model is ~1.2 GB on an 8 GB Pi, so keep it
    #: resident for a day; ``ollama stop`` still unloads it on demand.
    llm_keep_alive: str = "24h"
    #: 适老护工人设（“小康”）。正文来自 :mod:`config.persona`
    #: （``XIAOKANG_SYSTEM_PROMPT`` + 本地小模型补充规则），云端豆包用的是同一
    #: 份人设，所以联网/断网时的说话风格一致；`--system-prompt` 仍可整体覆盖。
    system_prompt: str = local_system_prompt()

    # --------------------------------------------------------------- weather
    # 有网时用 wttr.in 查真实天气；断网时固定诚实兜底，不让小模型猜。
    weather_enabled: bool = True
    weather_city: str = "深圳"
    weather_timeout: float = 8.0

    # ------------------------------------------------------------------ tts
    speaker: int | None = None
    length_scale: float = 1.08               # >1 speaks slower/clearer
    noise_scale: float | None = None
    tts_volume: float = 0.9                  # headroom: avoids clipped peaks
    tts_timeout: float = 60.0                # per-utterance synthesis timeout
    tts_max_chars: int = 120                 # truncate absurdly long replies
    no_tts: bool = False                     # print replies, never synthesise
    tts_threads: int = 0                     # 0 = onnxruntime default; 2-3 is kinder on a Pi

    # ---------------------------------------------------------------- audio
    audio_backend: str = "auto"              # auto | aplay | pyaudio | ffplay | none
    audio_device: str = "auto"               # auto | plughw:2,0 | default | ...
    audio_prefer_i2s: bool = True            # try I2S amp cards before 3.5 mm/HDMI
    audio_candidates: tuple[str, ...] = (
        "plughw:2,0", "plughw:1,0", "plughw:0,0", "default", "sysdefault",
    )

    # ------------------------------------------------------------------ mic
    mic_device: str = "auto"                 # auto | plughw:2,0 (I2S/voiceHAT) | ...
    mic_seconds: float = 5.0                 # default capture length
    mic_rate: int = 48000                    # INMP441 feeds 48 kHz
    mic_channels: int = 2                    # capture both channels, use the left
    # voiceHAT 卡没有 ALSA 采集音量，只能软件放大。本机实测（plughw:2,0）：
    # 环境本底 RMS≈35（int16），正常说话峰值≈2000，故 3.0× 后本底≈105、
    # 说话峰值≈6000（-15 dBFS），Vosk/唤醒都够用且不削波。
    mic_gain: float = 3.0                    # software gain (3.0 = +9.5 dB)
    # I2S 卡上电瞬间有 DC 冲击：实测首块（100 ms）峰值可达 9301~28099
    # （-11~-1 dBFS），而随后环境只有 ~100。这段冲击会
    # 1) 让峰值限制把增益自动压到 ~1.1×（"音量非常小"的真正原因）；
    # 2) 误触发 VAD/唤醒。所以录到的前 150 ms 用淡入抹掉。
    mic_settle_ms: float = 150.0             # fade-in the power-on pop (0 = off)

    # ------------------------------------------------------------- playback
    # 24 kHz → 48 kHz 用多相插值（resample_poly）。插值重建的波形会比原始峰值
    # 高出一两 dB（样本间峰值），满量程的 TTS 直接送出去就会削波，听起来是
    # 发毛/电音。这里统一留一点余量（默认 1.0 dB）后再 clip，见
    # assistant/duplex.py::DuplexAudio._enqueue。
    playback_headroom_db: float = 1.0        # 0 = off (clip at full scale)

    # --------------------------------------------------------------- asr/voice
    asr_model: Path | None = None            # models/asr/vosk-model-small-cn-0.22
    asr_enabled: bool = True                 # /voice and --voice-test
    asr_rate: int = 16000                    # Vosk expects 16 kHz
    voice_seconds: float = 4.0               # default /voice capture length
    voice_min_chars: int = 1                 # ignore empty recognition
    control_fifo: str = ""                   # background trigger (systemd)

    # ------------------------------------------------------------- wake word
    wake_enabled: bool = False               # config/wake.json or --wake
    wake_words: tuple = ()                   # tuple[WakeWord], loaded from JSON
    wake_seconds: float = 4.0                # capture length after a wake hit
    wake_listen_timeout: float = 5.0         # wait for speech after "我在，请讲"
    wake_rate: int = 16000                   # Vosk spotter rate (fixed)
    wake_device: str = "auto"                # auto = same device as /voice
    wake_cooldown: float = 1.2               # pause after a turn before listening
    wake_fuzzy: float = 0.75                 # 1.0 = exact alias match only
    wake_partial_hits: int = 2               # consecutive partial hits required
    wake_vad: bool = True                    # energy gate: do not decode silence
    wake_vad_rms: int = 140                  # absolute floor (int16 RMS, after gain)
    wake_vad_factor: float = 3.0             # speech = floor * this
    wake_stats_interval: float = 10.0        # wake_stats event interval (s)
    wake_debug: bool = False                 # log every partial text Vosk hears
    wake_source: str = "auto"                # auto | file:/path.wav (tests)
    wake_source_speed: float = 1.0           # file source pacing
    wake_capture: str = ""                   # test: WAV instead of 4 s recording
    wake_config: Path | None = None          # config/wake.json
    wake_ack: bool = True                    # say the acknowledgement before listening
    wake_ack_text: str = "我在，请讲。"       # keep it SHORT: it delays the turn

    # ------------------------------------------------------- 打断（barge-in）
    # 播放期间仍然听麦克风：用户说“停下/别说了”就立刻停播并中止 LLM 生成。
    # 树莓派没有回声消除，所以这里故意保守：只认几个短口令、要求更高的能量
    # 门限（回声本身会被麦克风收到）、精确匹配不做模糊，避免自己打断自己。
    barge_in: bool = True                    # 播放中允许打断（False = 旧行为）
    barge_words: str = "停下,停一下,别说了,闭嘴,安静"
    barge_rms: int = 300                     # 播放期间能量门限（int16 RMS，含增益）
    barge_factor: float = 2.5                # 门限 = max(barge_rms, 本底 * factor)
    barge_partial_hits: int = 2              # 连续多少次中间结果命中才触发
    barge_gap: float = 0.4                   # 打断后重新聆听前的静默（秒）
    barge_linger: float = 1.0                # 句间停顿也保持麦克风打开（秒）
    barge_source: str = ""                   # file:/path.wav = 用 WAV 代替麦克风（演示/自检）
    barge_source_speed: float = 1.0          # 回放速度（1.0 = 实时）
    barge_farewell: bool = True              # 打断成功后说一句告别，再回到唤醒聆听
    barge_farewell_text: str = "好的，我先退下。"

    # ------------------------------------------- endpointing / 断句（延迟关键）
    # 用户停顿这么久就认为“这句话说完了”，立刻切断录音送去识别。
    # 0.5~0.8 s 是舒适区：太短会把一句话切成两半，太长则每句话都白等。
    vad_silence_ms: float = 600.0
    vad_onset_ms: float = 200.0              # 连续多久超过能量阈值算“开口”
    vad_max_utterance: float = 8.0           # 单句录音硬上限（秒）

    # ------------------------------------------------- 流式（降低首句延迟）
    llm_stream: bool = True                  # Ollama 流式输出：边生成边切句
    tts_sentence_stream: bool = True         # 第一句生成完立刻合成/播放
    sensor_context: bool = True              # 把实时传感器数据注入提示词

    # --------------------------------------------------------------- sensor
    sensor: str = "auto"                     # auto | sim | dht11 | file | gpio
    sensor_file: str = ""                    # for --sensor file
    dht_pin: int = 4                         # BCM pin for the DHT11 data line
    dht_model: str = "DHT11"                 # DHT11 | DHT22
    sensor_interval: float = 1.0             # seconds between samples
    sensor_nice: int = 0                     # nice for the sensor process
    verbose_sensor: bool = False             # print every sample to stdout
    # A missing/broken DHT must not turn the 1 Hz loop into a 1 Hz error log:
    # after this many consecutive failures only retry every
    # ``sensor_retry_interval`` seconds (0 disables the backoff).
    sensor_retry_after: int = 3
    sensor_retry_interval: float = 30.0
    sensor_error_log_interval: float = 60.0  # rate-limit identical sensor_error events
    #: Filled by ``app._apply_sensor_autodetect``: probe result for ``auto``.
    sensor_autodetect: str = ""

    # ------------------------------------------------- digital sensors (GPIO)
    air_pin: int = 22                        # air quality DO (idle high, active low)
    water_pin: int = 23                      # water level DO (idle high, active low)
    presence_pin: int = 17                   # LD2410B OUT (idle low, active high)
    air_active_low: bool = True
    water_active_low: bool = True
    presence_active_high: bool = True
    digital_interval: float = 0.2            # poll period for digital inputs
    digital_heartbeat: float = 1.0           # publish unchanged state at least this often
    uart_enabled: bool = True                # LD2410B UART
    uart_port: str = "/dev/serial0"           # after enable_uart=1 + disable-bt + reboot
    uart_baud: int = 256000
    presence_speak: bool = True              # one-shot "检测到有人" notification
    presence_debounce: float = 1.5           # seconds of stable level before accepting
    presence_announce_cooldown: float = 60.0  # minimum gap between presence announcements
    voice_guard: float = 0.5                 # silence amp before recording (anti-feedback)
    sim_script: str = ""                     # "t=35,h=80@s=0;t=22,h=45@s=8"
    sim_profile: str = "normal"              # normal|hot|cold|wet|dry|cycle
    sim_seed: float | None = None
    sim_jitter: float = 0.0                  # +/- noise on simulated values

    # ---------------------------------------------------------- alert rules
    temp_high: float = 32.0
    temp_low: float = 5.0
    hum_high: float = 80.0
    hum_low: float = 20.0
    hysteresis: float = 1.0                  # clear only after backing off this much
    alert_repeat: float = 5.0                # re-speak the alarm every N seconds
    alert_max_repeat: int = 0                # 0 = loop forever while abnormal
    chat_during_alert: str = "skip"          # skip | queue | play

    # ---------------------------------------------------------------- web UI
    web_enabled: bool = True                 # Flask dashboard in a daemon thread
    web_host: str = "0.0.0.0"
    web_port: int = 8000
    status_file: Path | None = None          # logs/status.json

    # ---------------------------------------------------------------- chairs
    quiet: bool = False                      # suppress console chatter
    stats_interval: float = 0.0              # >0 = periodic CPU/RSS report

    # ------------------------------------------------- 豆包实时语音（在线模式）
    # 唤醒词仍在本地识别（Vosk）；命中后才建立 WebSocket，把 16 kHz 音频
    # 实时上传，由云端做 ASR+LLM+TTS。任何一步失败都回退到本地引擎
    # （Vosk + Qwen + Piper），所以断网时功能不降级。
    online_enabled: bool = False             # --online / PI_ONLINE=1
    doubao_audio_device: str = "auto"        # auto | 1 | voicehat | ...
    doubao_fallback: bool = True             # 在线失败时用本地引擎兜底
    doubao_debug: bool = False               # 记录每个 ASR 中间结果
    doubao_probe_timeout: float = 3.0        # TCP 443 探测超时（秒）
    doubao_text_timeout: float = 90.0        # 终端文本走云端的最长等待（秒）
    # 凭据来源：环境变量优先，其次 config/doubao.json（或 .env），见
    # assistant/doubao.py:load_credential_env。凭据不写入事件日志或启动横幅。

    # ------------------------------------------------------------- helpers
    def resolve_paths(self) -> "Config":
        """Fill in every derived path and make sure the directories exist."""
        root = Path(self.root)
        if self.voice_model is None:
            self.voice_model = root / "models" / "zh_CN-huayan-medium.onnx"
        self.voice_model = Path(self.voice_model)
        if self.asr_model is None:
            self.asr_model = root / "models" / "asr" / "vosk-model-small-cn-0.22"
        self.asr_model = Path(self.asr_model)
        if self.tts_out_dir is None:
            self.tts_out_dir = (Path(self.run_dir) / "wav") if self.run_dir \
                else root / "logs" / "wav"
        self.tts_out_dir = Path(self.tts_out_dir)
        if self.event_log is None:
            self.event_log = (Path(self.run_dir) / "events.jsonl") if self.run_dir \
                else root / "logs" / "events.jsonl"
        self.event_log = Path(self.event_log)
        if self.status_file is None:
            self.status_file = root / "logs" / "status.json"
        self.status_file = Path(self.status_file)
        self.root = root
        for d in (self.tts_out_dir, self.event_log.parent, self.status_file.parent):
            d.mkdir(parents=True, exist_ok=True)
        return self

    @property
    def voice_config(self) -> Path:
        """Piper keeps its hyper-parameters next to the model."""
        assert self.voice_model is not None
        return Path(str(self.voice_model) + ".json")
