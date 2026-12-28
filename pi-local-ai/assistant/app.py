"""Entry point: wires the sensor process, the TTS process and the chat/alert threads.

Process/thread layout (the point of the exercise)
-------------------------------------------------
::

    pi-local-ai  (main process = chat + orchestration)
    ├── piper-tts        child PROCESS  -- Piper synthesis, model loaded once
    ├── sensor           child PROCESS  -- 1 Hz sampling, never blocks
    ├── audio-player     thread         -- preemptible playback (alarm first)
    ├── alert-monitor    thread         -- thresholds, hysteresis, looping alarm
    └── stdin REPL       main thread    -- text -> Ollama -> Piper -> speaker

Both child processes are forked *before* any thread starts and before any big
library is imported, so nothing gets cloned into them by accident.

Usage::

    ./tools/run.sh                                  # interactive chat + alarms
    ./.venv/bin/python -m assistant.app --ask "你好"  # one turn, then exit
    ./.venv/bin/python -m assistant.app --sim-script "t=40,h=85@s=0;t=24,h=48@s=12"
"""

from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import os
import queue
import signal
import sys
import threading
import time
from pathlib import Path

from . import __version__
from .alerts import AlertManager, RULE_LABEL
from .audio import AudioPlayer, make_backend
from .config import Config
from .events import EventLog
from .llm import LLMError, OllamaClient
from .sensors import Reading, sensor_main
from .status import StatusStore
from .sysinfo import CpuMeter, snapshot, thread_cpu_seconds
from .tts import TTSWorker

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent

#: Ollama can answer ``/api/version`` and ``/api/tags`` before its chat runner is
#: ready to page in weights; a cold boot then returns HTTP 500 for the first
#: one-token request (observed on this Pi).  Retry with a short backoff so the
#: service still ends up with a resident model instead of waiting for the first
#: voice turn.  The last attempt is always logged as ``llm_warmup``.
WARMUP_ATTEMPTS = 3
WARMUP_RETRY_S = 2.0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="pi-local-ai",
        description="树莓派本地语音助手：Ollama 对话 + Piper 语音 + 传感器告警（多进程/多线程）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    ap.add_argument("--version", action="version", version=f"pi-local-ai {__version__}")

    g = ap.add_argument_group("LLM (Ollama)")
    g.add_argument("--ollama-host", default="http://127.0.0.1:11434")
    g.add_argument("--model", default=Config.model)
    g.add_argument("--llm-timeout", type=float, default=Config.llm_timeout)
    g.add_argument("--llm-temperature", type=float,
                   default=Config.llm_temperature)
    g.add_argument("--history-turns", type=int, default=Config.history_turns)
    # 默认值不直接挂在 argparse 上：人设正文 511 字，ArgumentDefaultsHelpFormatter
    # 会把它整段打印出来，`--help` 会多出一屏废话。SUPPRESS 连 "(default: None)"
    # 都不打印，由 :func:`config_from_args` 回填 ``Config.system_prompt``；
    # 显式传 ''（``--system-prompt=""``）仍表示“不要 system 消息”。
    g.add_argument("--system-prompt", default=argparse.SUPPRESS, metavar="PROMPT",
                   help="会话人设（默认=config/persona.py 的“小康”，与云端豆包共用"
                        "同一段文字；传空串则关闭）")
    g.add_argument("--no-llm-warmup", action="store_true",
                   help="启动时不预热 Ollama 模型（默认预热，避免冷启动首句超时）")
    g.add_argument("--llm-warmup-timeout", type=float,
                   default=Config.llm_warmup_timeout,
                   help="模型预热超时（秒，默认 120）")
    g.add_argument("--llm-keep-alive", default=Config.llm_keep_alive,
                   help="Ollama 模型驻留时长；默认 24h，避免空闲后再次冷加载")
    g.add_argument("--ask", default=None, help="问一句就退出（脚本/自检用）")

    g = ap.add_argument_group("天气（有网查询，断网诚实兜底）")
    g.add_argument("--no-weather", action="store_true", help="禁止联网查天气")
    g.add_argument("--weather-city", default=Config.weather_city,
                   help="默认城市（用户说“北京天气”时会被覆盖）")
    g.add_argument("--weather-timeout", type=float,
                   default=Config.weather_timeout,
                   help="wttr.in 请求超时（秒）")

    g = ap.add_argument_group("TTS (Piper)")
    g.add_argument("--voice", default=str(ROOT / "models" / "zh_CN-huayan-medium.onnx"))
    g.add_argument("--length-scale", type=float, default=1.08,
                   help="语速：<1 更快，>1 更慢更清楚")
    g.add_argument("--tts-volume", type=float, default=0.9,
                   help="Piper 音量倍数（0.1-1.0；留余量可避免削波）")
    g.add_argument("--speaker", type=int, default=None)
    g.add_argument("--tts-max-chars", type=int, default=120)
    g.add_argument("--tts-threads", type=int, default=2,
                   help="onnxruntime 线程数（0=默认；2 更省 CPU，合成略慢）")
    g.add_argument("--no-tts", action="store_true", help="只打印不合成语音")

    g = ap.add_argument_group("音频输出")
    g.add_argument("--audio-backend", default="auto",
                   choices=["auto", "aplay", "pyaudio", "ffplay", "none"])
    g.add_argument("--audio-device", default="auto",
                   help="auto | plughw:3,0（I2S 声卡）| plughw:2,0（3.5mm）| default | ...")
    g.add_argument("--no-prefer-i2s", action="store_true",
                   help="auto 时不要优先挑 I2S 声卡")
    g.add_argument("--audio-test", action="store_true", help="启动时播一句自检语音")
    g.add_argument("--list-audio", action="store_true",
                   help="列出所有 ALSA 声卡/录音设备并给出建议后退出")

    g = ap.add_argument_group("麦克风 / 录音")
    g.add_argument("--mic-device", default="auto", help="auto | plughw:N,0")
    g.add_argument("--mic-seconds", type=float, default=5.0)
    g.add_argument("--mic-rate", type=int, default=48000, help="INMP441 用 48kHz")
    g.add_argument("--mic-channels", type=int, default=2)
    g.add_argument("--mic-gain", type=float, default=3.0,
                   help="录音软件增益（线性倍数，3.0=+9.5dB；INMP441 偏弱时调大，"
                        ">6 会压缩）")
    g.add_argument("--mic-settle", type=float, default=None,
                   help="录到的前 N 毫秒淡入，抹掉 I2S 上电冲击（默认 150ms，0=关闭）")
    g.add_argument("--voice-guard", type=float, default=0.5,
                   help="录音前静音等待秒数（防麦克风录到喇叭自己的声音）")
    g.add_argument("--mic-playback", action="store_true", help="/mic 录完回放")
    g.add_argument("--playback-headroom-db", type=float, default=None,
                   help="24k→48k 插值前的余量 dB（默认 1.0，0=不衰减；插值重建的"
                        "波形会比原始峰值高一点，留余量避免削波）")

    g = ap.add_argument_group("语音输入 / ASR (Vosk)")
    g.add_argument("--asr-model", default=str(ROOT / "models" / "asr" /
                                              "vosk-model-small-cn-0.22"))
    g.add_argument("--asr-rate", type=int, default=16000)
    g.add_argument("--voice-seconds", type=float, default=4.0)
    g.add_argument("--voice-min-chars", type=int, default=1)
    g.add_argument("--no-asr", action="store_true", help="禁用 /voice 语音输入")
    g.add_argument("--voice-test", default="",
                   help="对指定 WAV 跑 ASR→对话→播报后退出（自检用）")
    g.add_argument("--control-fifo", default="",
                   help="后台控制 FIFO，例如 /run/user/1000/pi-local-ai.fifo")

    g = ap.add_argument_group("唤醒词 / 免按键语音 (Vosk)")
    g.add_argument("--wake", action="store_const", const=True, default=None,
                   help="启动后持续聆听唤醒词（也可在 config/wake.json 里 enabled=true）")
    g.add_argument("--wake-word", default=None,
                   help="逗号分隔唤醒词，覆盖 config/wake.json（别名仍写在文件里）")
    g.add_argument("--wake-config", default=str(ROOT / "config" / "wake.json"),
                   help="唤醒词配置文件")
    g.add_argument("--wake-seconds", type=float, default=None,
                   help="唤醒后录音时长（默认 4 秒）")
    g.add_argument("--wake-listen-timeout", type=float, default=5.0,
                   help="唤醒应答后等待用户开口的秒数")
    g.add_argument("--wake-device", default=None, help="auto | plughw:N,0")
    g.add_argument("--wake-fuzzy", type=float, default=None,
                   help="模糊匹配阈值 0.5-1.0（1.0 = 只认别名精确匹配）")
    g.add_argument("--wake-partial-hits", type=int, default=None,
                   help="连续命中多少次中间结果才触发（防误触发，默认 2）")
    g.add_argument("--wake-cooldown", type=float, default=None,
                   help="一次对话结束后暂停聆听的秒数")
    g.add_argument("--wake-stats-interval", type=float, default=None,
                   help="wake_stats 事件（CPU 观测）间隔")
    g.add_argument("--wake-vad-rms", type=int, default=None,
                   help="VAD 绝对能量下限（int16 RMS，默认 140，已按麦克风增益调整）")
    g.add_argument("--no-wake-vad", action="store_const", const=True, default=None,
                   help="关闭能量门控（静音也交给 Vosk 解码，CPU 更高）")
    g.add_argument("--wake-debug", action="store_const", const=True, default=None,
                   help="记录 Vosk 每次听到的文本（校准唤醒词）")
    g.add_argument("--wake-source", default=None,
                   help="auto | file:/path.wav（测试/演示，不占用麦克风）")
    g.add_argument("--wake-source-speed", type=float, default=None)
    g.add_argument("--wake-capture", default=None,
                   help="自检用：唤醒后用该 WAV 代替现场录音")
    g.add_argument("--wake-test", default=None, metavar="WAV",
                   help="只对 WAV 做一次唤醒词检测并退出（校准用）")

    g = ap.add_argument_group("在线语音 (豆包实时对话 + 本地兜底)")
    g.add_argument("--online", action="store_const", const=True, default=None,
                   help="唤醒词命中后走豆包实时语音（需环境变量 DOUBAO_APP_ID / "
                        "DOUBAO_ACCESS_TOKEN；失败自动回退本地引擎）")
    g.add_argument("--doubao-audio-device", default=None,
                   help="全双工 48kHz 设备：auto | 1 | voicehat | plughw:3,0")
    g.add_argument("--no-doubao-fallback", action="store_true",
                   help="在线失败时不回退本地引擎（默认回退）")
    g.add_argument("--doubao-debug", action="store_true",
                   help="记录云端 ASR 中间结果（校准用）")

    g = ap.add_argument_group("打断（barge-in）")
    g.add_argument("--no-barge", action="store_const", const=True, default=None,
                   help="播放时不听口令打断（关闭打断，回到旧行为）")
    g.add_argument("--barge-words", default=None,
                   help="打断口令，逗号分隔（默认 停下,停一下,别说了,闭嘴,安静）")
    g.add_argument("--barge-rms", type=int, default=None,
                   help="播放期间的能量门限（int16 RMS，含回声，默认 300）")
    g.add_argument("--barge-factor", type=float, default=None,
                   help="门限 = max(barge_rms, 本底 × factor)，默认 2.5")
    g.add_argument("--barge-partial-hits", type=int, default=None,
                   help="连续多少次中间结果命中才认（默认 2 = 更抗回声；1 = 略快）")
    g.add_argument("--barge-gap", type=float, default=None,
                   help="打断后重新聆听前的静默秒数（默认 0.4）")
    g.add_argument("--barge-linger", type=float, default=None,
                   help="句间停顿也保持麦克风打开的秒数（默认 1.0）")
    g.add_argument("--barge-source", default=None,
                   help="file:/path.wav = 用录音代替麦克风（演示/自检，不占用声卡）")
    g.add_argument("--barge-source-speed", type=float, default=None,
                   help="录音回放速度（1.0 = 实时）")
    g.add_argument("--no-barge-farewell", action="store_const", const=True, default=None,
                   help="打断后不播报告别语（默认播报后回到唤醒聆听）")
    g.add_argument("--barge-farewell-text", default=Config.barge_farewell_text,
                   help="打断成功后播报的告别语")

    g = ap.add_argument_group("传感器")
    g.add_argument("--sensor", default="auto", choices=["auto", "sim", "dht11", "file", "gpio"])
    g.add_argument("--sensor-file", default="")
    g.add_argument("--dht-pin", type=int, default=4, help="BCM 引脚")
    g.add_argument("--dht-model", default="DHT11", choices=["DHT11", "DHT22"])
    g.add_argument("--air-pin", type=int, default=22, help="空气质量 DO（BCM，默认 22）")
    g.add_argument("--water-pin", type=int, default=23, help="水位 DO（BCM，默认 23）")
    g.add_argument("--presence-pin", type=int, default=17, help="LD2410B OUT（BCM，默认 17）")
    g.add_argument("--air-active-high", action="store_const", const=True, default=None,
                   help="空气质量 DO 高电平为触发（默认低电平触发）")
    g.add_argument("--water-active-high", action="store_const", const=True, default=None,
                   help="水位 DO 高电平为触发（默认低电平触发）")
    g.add_argument("--presence-active-low", action="store_const", const=True, default=None,
                   help="LD2410B OUT 低电平表示有人（默认高电平表示有人）")
    g.add_argument("--digital-interval", type=float, default=0.2,
                   help="数字量轮询周期（秒）")
    g.add_argument("--digital-heartbeat", type=float, default=1.0,
                   help="数字量状态不变时至少多久上报一次（秒）")
    g.add_argument("--uart-port", default="/dev/serial0",
                   help="LD2410B 串口（重启后通常是 /dev/serial0）")
    g.add_argument("--uart-baud", type=int, default=256000)
    g.add_argument("--no-uart", action="store_true", help="不读 LD2410B 串口，只用 GPIO17")
    g.add_argument("--no-presence-speak", action="store_true",
                   help="检测到有人时不主动播报")
    g.add_argument("--presence-debounce", type=float, default=1.5,
                   help="LD2410B OUT 稳定多久才认可（秒，防抖）")
    g.add_argument("--presence-cooldown", type=float, default=60.0,
                   help="两次“检测到有人”播报的最小间隔（秒）")
    g.add_argument("--sensor-interval", type=float, default=1.0)
    g.add_argument("--sensor-retry-after", type=int,
                   default=Config.sensor_retry_after,
                   help="连续失败多少次后放慢重试（0=每秒都重试）")
    g.add_argument("--sensor-retry-interval", type=float,
                   default=Config.sensor_retry_interval,
                   help="降级后每次重试的间隔（秒，至少 1）")
    g.add_argument("--sensor-error-log-interval", type=float,
                   default=Config.sensor_error_log_interval,
                   help="相同 sensor_error 事件的最小记录间隔（秒，0=不限制）")
    g.add_argument("--verbose-sensor", action="store_true",
                   help="终端逐秒打印传感器读数（默认只打印基线/突变/告警；events.jsonl 始终完整）")
    g.add_argument("--sim-profile", default="normal",
                   choices=["normal", "hot", "cold", "wet", "dry", "cycle"])
    g.add_argument("--sim-script", default="", help='如 "t=40,h=85@s=0;t=24,h=48@s=12"')
    g.add_argument("--sim-jitter", type=float, default=0.0)
    g.add_argument("--sim-seed", type=float, default=None)

    g = ap.add_argument_group("告警阈值")
    g.add_argument("--temp-high", type=float, default=32.0)
    g.add_argument("--temp-low", type=float, default=5.0)
    g.add_argument("--hum-high", type=float, default=80.0)
    g.add_argument("--hum-low", type=float, default=20.0)
    g.add_argument("--hysteresis", type=float, default=1.0)
    g.add_argument("--alert-repeat", type=float, default=5.0, help="重复播报间隔（秒）")
    g.add_argument("--alert-max-repeat", type=int, default=0, help="0 = 一直循环")
    g.add_argument("--chat-during-alert", default="skip",
                   choices=["skip", "queue", "play"])

    g = ap.add_argument_group("Web 面板")
    g.add_argument("--web-host", default="0.0.0.0",
                   help="监控面板监听地址（0.0.0.0 = 局域网可访问）")
    g.add_argument("--web-port", type=int, default=8000,
                   help="监控面板端口")
    g.add_argument("--no-web", action="store_true", help="不启动 Flask 监控面板")
    g.add_argument("--status-file", default="",
                   help="状态 JSON 路径（默认 logs/status.json）")

    g = ap.add_argument_group("运行")
    g.add_argument("--no-chat", action="store_true", help="只做传感器告警，不进入对话")
    g.add_argument("--run-seconds", type=float, default=0.0, help=">0 时自动退出")
    g.add_argument("--stats-interval", type=float, default=0.0,
                   help=">0 时周期性打印 CPU/内存")
    g.add_argument("--run-dir", default="", help="日志目录（默认 logs/run-<时间>）")
    g.add_argument("--quiet", action="store_true")
    return ap


class Assistant:
    """Owns every process/thread and the shared queues between them."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.log = EventLog(cfg.event_log, quiet=cfg.quiet,
                            verbose_sensor=cfg.verbose_sensor)
        self._ctx = mp.get_context("fork" if "fork" in mp.get_all_start_methods()
                                   else "spawn")
        self._stop_ev = self._ctx.Event()
        self.sensor_q = self._ctx.Queue(maxsize=16)
        self.sensor_ctrl_q = self._ctx.Queue(maxsize=16)
        self.sensor_proc: mp.process.BaseProcess | None = None
        self.tts: TTSWorker | None = None
        self.player: AudioPlayer | None = None
        self.alerts: AlertManager | None = None
        self.asr = None                                # lazy VoskASR
        self._asr_lock = threading.Lock()
        self._voice_lock = threading.Lock()            # one recorder at a time
        self.wake = None                               # lazy WakeListener
        self.router = None                             # lazy AudioRouter (在线)
        self.llm = OllamaClient(cfg, self.log)
        #: set while a chat turn must wait for the startup model warm-up
        self._llm_warm_ev = threading.Event()
        self._llm_warm_ev.set()
        self.wavs: list[str] = []
        self.audio_device = ""
        self._meters: dict[str, CpuMeter] = {}
        self._last_stats = 0.0
        status_path = cfg.status_file or (Path(cfg.root) / "logs" / "status.json")
        self.status = StatusStore(status_path)
        self._status_stop = threading.Event()
        self._status_thread: threading.Thread | None = None
        self._voice_active = False
        self.barge = None                              # lazy BargeWatcher
        self._chat_cancel: threading.Event | None = None
        self._last_chat_sid = 0                        # last TTS id queued by chat
        self._chat_sid_floor = 0                       # ids <= this were barged out
        self._barge_ev = threading.Event()             # current turn was barged out
        self._web_thread: threading.Thread | None = None

    # ------------------------------------------------------------- startup
    def start(self) -> None:
        cfg = self.cfg
        if getattr(cfg, "llm_warmup", False):
            # Gate chat from the moment the wake listener becomes reachable.
            self._llm_warm_ev.clear()
        self.log.emit("start", version=__version__, root=str(cfg.root),
                      run_dir=str(cfg.event_log.parent),
                      python=sys.version.split()[0], pid=os.getpid(),
                      summary=f"pid {os.getpid()}")

        # 1) child processes first: no threads exist yet, so fork is trivial
        if cfg.sensor == "gpio":
            from .digital import digital_main
            sensor_target = digital_main
        else:
            sensor_target = sensor_main
        self.sensor_proc = self._ctx.Process(
            target=sensor_target,
            args=(cfg, self.sensor_q, self._stop_ev, self.sensor_ctrl_q),
            name="sensor", daemon=True)
        self.sensor_proc.start()
        if getattr(cfg, "sensor_autodetect", ""):
            self.log.emit("sensor_autodetect", requested="auto",
                          source=cfg.sensor, note=cfg.sensor_autodetect,
                          summary=(f"auto → {cfg.sensor}"
                                   f"（{cfg.sensor_autodetect}）"))
        self.log.emit("sensor_spawn", pid=self.sensor_proc.pid,
                      source=cfg.sensor,
                      summary=f"(传感器进程 pid {self.sensor_proc.pid}, {cfg.sensor})")

        self.tts = TTSWorker(cfg, self.log, on_ready=self._on_wav_ready)
        self.tts.start()

        # 2) playback backend + player thread
        backend = make_backend(cfg, self.log)
        self.audio_device = getattr(backend, "device", "") if backend else ""
        self.player = AudioPlayer(cfg, backend, self.log)
        self.player.start()

        # 3) alert evaluator thread
        self.alerts = AlertManager(cfg, self.log, self.tts, self.player,
                                   self.sensor_q)
        self.alerts.start()

        # 4) audio ownership: the online router takes the mic, otherwise the
        #    classic local wake listener + barge watcher pair.
        online_ok = (cfg.asr_enabled
                     and bool(getattr(cfg, "online_enabled", False))
                     and self._start_router())
        if cfg.asr_enabled and not online_ok:
            from .wake import WakeListener
            self.wake = WakeListener(
                cfg, self.log,
                get_model=self._wake_model,
                on_wake=self._on_wake_hit,
                is_alert_active=self._alert_active,
                is_busy=self._mic_busy,
                stop_event=self._stop_ev,
                state_path=cfg.root / "logs" / "wake-state.json")
            self.wake.start()
            self.log.emit(
                "wake_start", enabled=cfg.wake_enabled,
                words=[w.phrase for w in cfg.wake_words],
                aliases=[a for w in cfg.wake_words for a in w.aliases],
                seconds=cfg.wake_seconds, fuzzy=cfg.wake_fuzzy,
                partial_hits=cfg.wake_partial_hits, vad=cfg.wake_vad,
                source=cfg.wake_source, config=str(cfg.wake_config or ""),
                summary=(f"词={'/'.join(w.phrase for w in cfg.wake_words) or '-'}"
                         f" {'聆听中' if cfg.wake_enabled else '已暂停'}"))

            # 4b) barge-in:听用户打断（只在播放时占用麦克风）
            from .barge import BargeWatcher
            self.barge = BargeWatcher(cfg, self.log,
                                      get_model=self._wake_model,
                                      on_barge=self._on_barge,
                                      is_playing=self._audio_busy)
            self.barge.start()
            self.log.emit("barge_start", enabled=self.barge.enabled,
                          words=[w.phrase for w in self.barge.words],
                          vad_rms=cfg.barge_rms, vad_factor=cfg.barge_factor,
                          partial_hits=cfg.barge_partial_hits,
                          summary=(f"打断词={'/'.join(w.phrase for w in self.barge.words)}"
                                   if self.barge.enabled else "打断已关闭"))

        # 5) resource meters for /status and the acceptance report
        ollama = _pids_of("ollama")
        pids = {"main": os.getpid(), "sensor": self.sensor_proc.pid,
                "tts": getattr(self.tts._proc, "pid", 0) or 0,
                "ollama": ollama[0] if ollama else 0}
        self._meters = {n: CpuMeter(p) for n, p in pids.items() if p}
        self.log.emit("ready", tts_pid=getattr(self.tts._proc, "pid", None),
                      sensor_pid=self.sensor_proc.pid, audio=self.audio_device,
                      thresholds={"temp_high": cfg.temp_high, "temp_low": cfg.temp_low,
                                  "hum_high": cfg.hum_high, "hum_low": cfg.hum_low},
                      detail=self.audio_device or "no audio device")

        # 6) status publishing + the Flask dashboard.  The dashboard owns its
        # own daemon thread and only reads the JSON snapshot written here.
        self._status_thread = threading.Thread(
            target=self._status_loop, name="status-publisher", daemon=True)
        self._status_thread.start()
        if cfg.web_enabled:
            try:
                from .web import start_web
                self._web_thread = start_web(cfg.status_file or
                                             Path(cfg.root) / "logs" / "status.json",
                                             cfg.web_host, cfg.web_port, self.log)
                if not cfg.quiet:
                    print(f"  Web    : http://{cfg.web_host}:{cfg.web_port}/"
                          f"  (status: {cfg.status_file})", flush=True)
            except Exception as exc:                          # noqa: BLE001
                self.log.emit("web_error", error=str(exc))
                print(f"  ⚠ Web 面板未启动: {exc}", flush=True)

    def _ai_state(self) -> str:
        if self._voice_active:
            return "recording"
        if self.player is not None and (self.player.busy or self.player.pending):
            return "speaking"
        if self.tts is not None and getattr(self.tts, "pending", 0):
            return "speaking"
        if self.wake is not None and str(getattr(self.wake, "state", "")).startswith(
                "listening"):
            return "listening"
        return "idle"

    def _status_snapshot(self) -> dict:
        last = self.alerts.last if self.alerts is not None else None
        w = self.wake.stats() if self.wake is not None else {}
        rules = sorted(self.alerts.active) if self.alerts is not None else []
        payload = {
            "ai_state": self._ai_state(),
            "source": last.source if last else "",
            "air_bad": last.air_bad if last else None,
            "water_full": last.water_full if last else None,
            "presence": last.presence if last else None,
            "distance_cm": last.distance_cm if last else None,
            "uart_ok": last.uart_ok if last else None,
            "uart_frames": last.uart_frames if last else 0,
            "uart_bytes": last.uart_bytes if last else 0,
            "uart_bad_frames": last.uart_bad_frames if last else 0,
            "alert_active": bool(rules),
            "alerts": [RULE_LABEL.get(r, r) for r in rules],
            "alert_label": " / ".join(RULE_LABEL.get(r, r) for r in rules),
            "wake_enabled": bool(w.get("enabled", False)),
            "wake_state": w.get("state", ""),
            "wake_words": w.get("words", []),
            "wake_triggers": w.get("triggers", 0),
            "wake_cpu_pct": w.get("cpu_pct"),
            "audio_device": self.audio_device,
            "tts_ready": bool(getattr(self.tts, "ready", False)),
        }
        return payload

    def _status_loop(self) -> None:
        while not self._status_stop.wait(0.25):
            try:
                self.status.update(**self._status_snapshot())
            except Exception as exc:                          # noqa: BLE001
                self.log.emit("web_status_error", error=str(exc))

    def wait_tts(self, timeout: float = 30.0) -> bool:
        assert self.tts is not None
        ok = self.tts.wait_ready(timeout)
        if not ok:
            self.log.emit("tts_error", error="TTS 未能在超时前就绪", timeout=timeout)
        return ok

    def check_llm(self) -> dict:
        info = self.llm.health()
        self.log.emit("llm_health", **info,
                      summary=f"{info.get('version', '?')} @ {info['host']}")
        return info

    def _warm_llm(self) -> None:
        """Page the model in while the assistant is otherwise idle at startup.

        The server may still be bringing up its llama.cpp runner when this
        thread starts (HTTP 500 on the first chat request).  Retry a couple of
        times before giving up: a failed warm-up is not fatal, but the next
        voice turn would then pay the cold-load latency this thread exists to
        hide.
        """
        if not getattr(self.cfg, "llm_warmup", False):
            self._llm_warm_ev.set()
            return
        try:
            res: dict = {}
            attempt = 0
            for attempt in range(1, WARMUP_ATTEMPTS + 1):
                if self._stop_ev.is_set():
                    return
                res = self.llm.warmup()
                if res.get("ok"):
                    break
                if attempt < WARMUP_ATTEMPTS:
                    delay = WARMUP_RETRY_S * attempt
                    try:
                        self.log.emit(
                            "llm_warmup_retry", attempt=attempt,
                            delay_s=delay,
                            error=str(res.get("error", "?"))[:160],
                            summary=(f"Ollama 模型预热第 {attempt} 次失败，"
                                     f"{delay:.0f}s 后重试："
                                     f"{str(res.get('error', '?'))[:80]}"))
                    except Exception:                         # noqa: BLE001
                        pass
                    if self._stop_ev.wait(delay):
                        return
            if res.get("ok"):
                summary = (f"Ollama 模型预热 {res.get('ms', 0) / 1000.0:.1f}s "
                           f"(load {res.get('load_ms', 0) / 1000.0:.1f}s, "
                           f"prompt {res.get('prompt_eval_count', 0)} tok/"
                           f"{res.get('prompt_eval_ms', 0) / 1000.0:.1f}s)")
            else:
                summary = (f"Ollama 模型预热失败（{attempt} 次尝试）："
                           f"{str(res.get('error', '?'))[:120]}")
            if self._stop_ev.is_set():
                return
            try:
                self.log.emit("llm_warmup", attempts=attempt, **res,
                              summary=summary)
            except Exception:                                 # noqa: BLE001
                pass
        finally:
            # Chat turns gate on this event; never leave them waiting if the
            # warm-up thread dies or the stop event was set mid-request.
            self._llm_warm_ev.set()

    # ---------------------------------------------------------------- voice
    def _ensure_asr(self):
        """Load Vosk on first use (keeps startup fast and memory low)."""
        from .asr import ASRUnavailable, VoskASR
        if not self.cfg.asr_enabled:
            raise ASRUnavailable("语音输入已禁用（--no-asr）")
        with self._asr_lock:
            first = self.asr is None or getattr(self.asr, "model", None) is None
            if self.asr is None:
                self.asr = VoskASR(self.cfg)
            self.asr.load()
        if first:
            self.log.emit("asr_ready", **self.asr.stats(),
                          summary=f"(Vosk 加载 {self.asr.load_s}s)")
        return self.asr

    def transcribe_wav(self, wav_path: str | Path, source: str = "manual") -> dict:
        asr = self._ensure_asr()
        cpu0 = thread_cpu_seconds(threading.get_native_id()) or 0.0
        res = asr.transcribe(wav_path)
        res["cpu_s"] = round(
            max(0.0, (thread_cpu_seconds(threading.get_native_id()) or 0.0) - cpu0), 2)
        res["source"] = source
        self.log.emit("asr_result", **res,
                      summary=f"{res['text']!r} ({res['asr_ms']}ms, "
                              f"conf={res['confidence']})")
        return res

    def voice_turn(self, seconds: float | None = None,
                   wav_path: str | Path | None = None,
                   source: str = "manual",
                   lock_timeout: float = 0.5) -> dict:
        """Record (or load a WAV) -> Vosk -> chat_turn -> Piper playback.

        ``source`` is ``manual`` (``/voice``, FIFO) or ``wake`` (listener).  A
        lock guarantees that only one recorder owns the microphone; the wake
        listener is paused (and its ``arecord`` closed) for the duration.
        """
        if not self.cfg.asr_enabled:
            msg = "语音输入已禁用（--no-asr）"
            print(f"  ⚠ {msg}", flush=True)
            return {"ok": False, "error": msg}
        if not self._voice_lock.acquire(timeout=lock_timeout):
            msg = "另一个语音流程正在进行（/voice 或唤醒回合）"
            print(f"  ⚠ {msg}", flush=True)
            self.log.emit("voice_busy", source=source)
            return {"ok": False, "error": "busy", "reason": msg}
        if self.wake is not None:
            # Close the always-on stream before arecord opens the device again.
            self.wake.pause("voice", wait=2.0)
        self._voice_active = True
        try:
            return self._voice_turn_locked(seconds, wav_path, source)
        finally:
            self._voice_active = False
            if self.wake is not None:
                self.wake.resume("voice")
            self._voice_lock.release()

    def _voice_turn_locked(self, seconds: float | None,
                           wav_path: str | Path | None, source: str) -> dict:
        from .asr import ASRUnavailable
        from .mic import MicUnavailable, record_asr
        # A voice turn owns the sound card.  Do not refuse because an alarm is
        # active: stop/cancel the alarm, record, answer, then let AlarmManager
        # resume after the reply has finished playing.
        if self.alerts is not None:
            self.alerts.suspend_for_voice()
        try:
            wav: Path
            if wav_path is None:
                # Anti-feedback: stop any speech, then let the amplifier settle.
                if self.player is not None:
                    self.player.stop(None)
                if self.barge is not None:
                    # The barge watcher may still hold arecord; close it before
                    # the recorder opens the same device.
                    self.barge.release(timeout=1.0)
                guard = self.cfg.voice_guard
                # A wake turn follows a freshly closed arecord; waiting the full
                # anti-feedback guard here clips the first words.  Keep a short
                # settle window for the wake path, preserve the longer guard for
                # manual /voice (where the reply may still be playing).
                if source == "wake":
                    guard = min(guard, 0.15)
                if guard > 0:
                    time.sleep(guard)
                secs = self.cfg.voice_seconds if seconds is None else float(seconds)
                secs = max(1.0, min(15.0, secs))
                out = Path(self.cfg.run_dir) / f"{source}-{int(time.time())}.wav"
                try:
                    info = record_asr(self.cfg, secs, out)
                except MicUnavailable as exc:
                    self.log.emit("voice_error", error=str(exc), source=source)
                    print(f"  ✗ 录音失败: {exc}", flush=True)
                    return {"ok": False, "error": str(exc)}
                self.log.emit("voice_record", source=source, **info,
                              summary=f"{secs:.0f}s -> {info.get('asr_format')}")
                wav = Path(info["path"])
            else:
                wav = Path(wav_path)
                self.log.emit("voice_record", path=str(wav), source=source,
                              summary="(WAV 文件)")
                print(f"  使用 WAV: {wav}", flush=True)
            try:
                res = self.transcribe_wav(wav, source=source)
            except ASRUnavailable as exc:
                self.log.emit("asr_error", error=str(exc), path=str(wav),
                              source=source)
                print(f"  ✗ {exc}", flush=True)
                return {"ok": False, "error": str(exc)}
            except Exception as exc:                          # noqa: BLE001
                self.log.emit("asr_error", error=str(exc), path=str(wav),
                              source=source)
                print(f"  ✗ 语音识别失败: {exc}", flush=True)
                return {"ok": False, "error": str(exc)}
            text = res["text"].strip()
            if not text or len(text) < self.cfg.voice_min_chars:
                self.log.emit("voice_empty", **res)
                print("  （没有识别到有效语音，请靠近麦克风再说一次）", flush=True)
                return {"ok": False, "error": "empty", **res}
            reply = self.chat_turn(text)
            self.log.emit("voice_turn", text=text, reply=reply, wav=str(wav),
                          confidence=res["confidence"], asr_ms=res["asr_ms"],
                          source=source)
            return {"ok": True, "text": text, "reply": reply, **res}
        finally:
            if self.alerts is not None:
                self.alerts.resume_after_voice()

    # ---------------------------------------------------- 在线语音（豆包）
    def _start_router(self) -> bool:
        """Start the hybrid router: local wake word -> cloud -> local fallback.

        Returns ``False`` when the cloud side cannot be configured (missing
        credentials, bad values); the caller then starts the plain local wake
        listener so wake words keep working exactly as without ``--online``.
        """
        from .doubao import DoubaoConfig, DoubaoError
        from .router import AudioRouter

        try:
            dcfg = DoubaoConfig.from_env()
        except DoubaoError as exc:
            print(f"  ⚠ 在线语音配置错误：{exc}", flush=True)
            self.log.emit("doubao_config_error", error=str(exc))
            return False
        if not dcfg.configured:
            msg = ("未找到豆包凭据：请填写 config/doubao.json 的 app_id / "
                   "access_token（或设置 DOUBAO_APP_ID / DOUBAO_ACCESS_TOKEN），"
                   "在线语音不可用，改用本地引擎（Vosk + Qwen + Piper）")
            print(f"  ⚠ {msg}", flush=True)
            self.log.emit("doubao_config_error", error=msg)
            return False
        self.router = AudioRouter(
            self.cfg, self.log, dcfg,
            get_model=self._wake_model,
            ack=self._router_ack,
            offline_turn=self._router_offline,
            enter_voice=self._router_enter_voice,
            exit_voice=self._router_exit_voice,
            stop_event=self._stop_ev)
        self.router.start()
        if not bool(getattr(self.cfg, "wake_enabled", True)):
            self.router.pause("config")
        if not self.cfg.quiet:
            print(f"  在线语音: {dcfg.model} / 音色 {dcfg.speaker} / "
                  f"空闲 {dcfg.idle_timeout:.0f}s 结束会话", flush=True)
            print("           唤醒词仍由本地 Vosk 识别；云端失败自动回退本地引擎",
                  flush=True)
        return True

    def _router_ack(self) -> None:
        """Wake acknowledgement through the local Piper + aplay path."""
        if self.cfg.no_tts or self.tts is None or self.player is None:
            return
        if not bool(getattr(self.cfg, "wake_ack", True)):
            return
        text = str(getattr(self.cfg, "wake_ack_text", "") or "").strip()
        if not text:
            return
        self.log.emit("wake_ack", text=text, source="online")
        self._speak_and_wait(text, timeout=20.0)

    def _router_offline(self, hit) -> dict:
        """Fallback callback: answer the wake word entirely on this machine."""
        m = hit.match
        return self.trigger_wake(m.phrase, m.alias, m.score, m.heard, hit.kind,
                                 manual=False, emit_detect=False, ack=False)

    def _router_enter_voice(self) -> None:
        """The router is about to use the sound card (ack + cloud session)."""
        self._voice_active = True
        self.llm.reset()
        if self.alerts is not None:
            self.alerts.suspend_for_voice()
        if self.player is not None:
            self.player.stop(None)

    def _router_exit_voice(self) -> None:
        self._voice_active = False
        if self.alerts is not None:
            self.alerts.resume_after_voice()

    # ----------------------------------------------------------- wake word
    def _wake_model(self):
        """Shared Vosk model (loaded on first wake listen or /voice)."""
        return self._ensure_asr().model

    def _alert_active(self) -> bool:
        return bool(self.alerts is not None and self.alerts.active)

    def _audio_busy(self) -> bool:
        """True while the assistant itself is speaking/synthesising."""
        if self.player is not None and (self.player.busy or self.player.pending):
            return True
        pending = getattr(self.tts, "pending", 0) if self.tts is not None else 0
        return bool(pending)

    def _mic_busy(self) -> bool:
        """``_audio_busy`` **plus** "the barge watcher still holds arecord".

        Handed to WakeListener instead of :meth:`_audio_busy`: after the last
        sentence the barge watcher keeps the microphone for ``barge_linger``
        so a barge between sentences is not lost, and the wake listener must
        not race it for the device (ALSA: "Device or resource busy").
        """
        if self._audio_busy():
            return True
        barge = getattr(self, "barge", None)
        return bool(barge is not None and barge.active)

    def _on_wake_hit(self, hit) -> dict:
        """Called by the listener on its own thread after the mic is released."""
        m = hit.match
        return self.trigger_wake(m.phrase, m.alias, m.score, m.heard, hit.kind,
                                 manual=False, emit_detect=False)

    def _on_barge(self, hit) -> dict:
        """The user talked over us: silence the speaker and stop generating.

        Runs on the barge watcher thread.  The order matters: cancel the LLM
        first (so Ollama stops burning CPU), then kill ``aplay`` and clear the
        queue, then mute any WAV that is still being synthesised for the
        interrupted turn (``_chat_sid_floor`` is checked in ``_on_wav_ready``).
        Finally queue one short farewell; the wake listener keeps its mic
        closed until that playback ends and then returns to wake listening.
        """
        t0 = time.perf_counter()
        already_barged = self._barge_ev.is_set()
        self._barge_ev.set()
        cancelled = False
        if self._chat_cancel is not None:
            self._chat_cancel.set()
            cancelled = True
        if self.player is not None:
            self.player.stop(None)
        dropped = 0
        if self.tts is not None:
            dropped = self.tts.drop_pending(("chat",))
        self._chat_sid_floor = max(self._chat_sid_floor, self._last_chat_sid)
        ms = (time.perf_counter() - t0) * 1000.0
        farewell_sid = 0
        farewell_text = str(getattr(self.cfg, "barge_farewell_text", "") or "").strip()
        if (not already_barged and getattr(self.cfg, "barge_farewell", False)
                and farewell_text and self.tts is not None):
            farewell_sid = self.tts.speak(farewell_text, kind="barge")
        m = hit.match
        self.log.emit("barge_in", heard=m.heard, phrase=m.phrase,
                      match_kind=hit.kind,
                      dropped=dropped, cancelled=cancelled,
                      latency_ms=round(ms, 1), ceiling_sid=self._chat_sid_floor,
                      farewell_id=farewell_sid,
                      summary=f"“{m.heard}”→ 已停播（{ms:.0f}ms，丢弃 {dropped} 句）")
        if farewell_sid:
            self.log.emit("barge_farewell", text=farewell_text,
                          id=farewell_sid, return_to="wake_listening")
        return {"ok": True, "barge": True, "cancelled": cancelled,
                "dropped": dropped, "latency_ms": round(ms, 1),
                "farewell": bool(farewell_sid)}

    def _wait_speech(self, timeout: float = 30.0) -> None:
        """Wait until acknowledgement/reply playback and synthesis are idle."""
        if self.tts is None or self.player is None:
            return
        deadline = time.time() + timeout
        saw_busy = False
        while time.time() < deadline:
            if self._barge_ev.is_set():
                # Barge-in stopped playback: do not sit here until the timeout.
                return
            busy = (self.player.busy or self.player.pending
                    or getattr(self.tts, "pending", 0) > 0)
            saw_busy = saw_busy or busy
            if saw_busy and not busy:
                # Let aplay release the device before arecord opens it, and make
                # sure the barge watcher's arecord is gone too.
                if self.barge is not None:
                    self.barge.release(timeout=1.0)
                time.sleep(0.15)
                return
            time.sleep(0.05)

    def _speak_and_wait(self, text: str, timeout: float = 30.0) -> None:
        if self.cfg.no_tts or self.tts is None:
            return
        self.log.emit("wake_speak", text=text)
        self._last_chat_sid = self.tts.speak(text, kind="chat")
        self._wait_speech(timeout=timeout)

    def _barge_session_result(self, phrase: str,
                              history_turns: list[dict]) -> dict:
        """End the current wake session after a successful barge-in."""
        self.log.emit("wake_barge_exit", phrase=phrase,
                      return_to="wake_listening", turns=len(history_turns),
                      summary="(已停播，播报告别后回到唤醒聆听)")
        return {"ok": True, "barge": True, "reason": "barge", "text": "",
                "reply": "", "turns": history_turns}


    def _wake_session(self, phrase: str = "", alias: str = "",
                      kind: str = "wake", manual: bool = False,
                      ack: bool = True) -> dict:
        """Wake -> acknowledgement -> repeated VAD-bounded turns."""
        from .asr import ASRUnavailable
        from .mic import MicUnavailable, record_utterance

        if self.alerts is not None:
            self.alerts.suspend_for_voice()
        if self.wake is not None:
            self.wake.pause("voice", wait=2.0)
        if self.player is not None:
            self.player.stop(None)
        self._voice_active = True
        self.llm.reset()
        history_turns: list[dict] = []
        self._barge_ev.clear()
        self.log.emit("wake_session_start", phrase=phrase, alias=alias,
                      source="manual" if manual else kind,
                      timeout_s=self.cfg.wake_listen_timeout)
        try:
            # Talk first, listen second.  The wake listener is already paused,
            # so the acknowledgement cannot be captured as user speech.
            ack_text = str(getattr(self.cfg, "wake_ack_text", "") or "").strip()
            if ack and getattr(self.cfg, "wake_ack", True) and ack_text:
                self.log.emit("wake_ack", text=ack_text,
                              source="manual" if manual else kind)
                self._speak_and_wait(ack_text, timeout=20.0)
            else:
                self.log.emit("wake_ack_skipped",
                              reason="ack disabled" if ack else "already played")
            if self._barge_ev.is_set():
                return self._barge_session_result(phrase, history_turns)
            while not self._stop_ev.is_set():
                if self._barge_ev.is_set():
                    return self._barge_session_result(phrase, history_turns)
                rec = record_utterance(
                    self.cfg, timeout=max(1.0, self.cfg.wake_listen_timeout),
                    max_seconds=8.0,
                    out=Path(self.cfg.run_dir) / f"wake-{int(time.time())}.wav")
                if not rec.get("speech"):
                    msg = "没听到你说话，我先休息啦，需要时再叫我小康。"
                    self.log.emit("wake_timeout", reason="no_speech",
                                  timeout_s=self.cfg.wake_listen_timeout,
                                  device=rec.get("device", ""))
                    self.llm.reset()
                    self._speak_and_wait(msg)
                    return {"ok": False, "error": "timeout", "text": "",
                            "reply": "", "turns": history_turns,
                            "reason": "no_speech"}
                self.log.emit("voice_record", source="wake", **rec)
                try:
                    res = self.transcribe_wav(Path(rec["path"]), source="wake")
                except ASRUnavailable as exc:
                    self.log.emit("asr_error", error=str(exc),
                                  path=rec.get("path", ""))
                    return {"ok": False, "error": str(exc), "turns": history_turns}
                text = res["text"].strip()
                if not text or len(text) < self.cfg.voice_min_chars:
                    self.log.emit("voice_empty", **res)
                    msg = "没听到你说话，我先休息啦，需要时再叫我小康。"
                    self._speak_and_wait(msg)
                    self.llm.reset()
                    return {"ok": False, "error": "empty", "text": "",
                            "reply": "", "turns": history_turns}
                if any(word in text for word in ("再见", "结束", "拜拜", "不用了")):
                    self.log.emit("voice_bye", text=text)
                    self.llm.reset()
                    self._speak_and_wait("再见。")
                    return {"ok": True, "text": text, "reply": "再见。",
                            "turns": history_turns, "bye": True}
                reply = self.chat_turn(text)
                if self._barge_ev.is_set():
                    return self._barge_session_result(phrase, history_turns)
                history_turns.append({"user": text, "assistant": reply})
                self.log.emit("voice_turn", text=text, reply=reply,
                              path=rec.get("path", ""), source="wake",
                              confidence=res["confidence"], asr_ms=res["asr_ms"],
                              turns=len(history_turns))
                if not reply:
                    self.llm.reset()
                    return {"ok": False, "error": "llm", "text": text,
                            "reply": "", "turns": history_turns}
                # chat_turn queued the reply in TTS; wait before reopening the mic.
                self._wait_speech(timeout=90.0)
                if self._barge_ev.is_set():
                    return self._barge_session_result(phrase, history_turns)
            return {"ok": True, "turns": history_turns}
        except MicUnavailable as exc:
            self.log.emit("mic_error", error=str(exc))
            return {"ok": False, "error": str(exc), "turns": history_turns}
        finally:
            self._voice_active = False
            self.llm.reset()
            if self.alerts is not None:
                self.alerts.resume_after_voice()
            if self.wake is not None:
                self.wake.resume("voice")
            self.log.emit("wake_session_end", turns=len(history_turns))

    def trigger_wake(self, phrase: str = "", alias: str = "", score: float = 0.0,
                     heard: str = "", kind: str = "manual",
                     manual: bool = False, emit_detect: bool = True,
                     ack: bool = True) -> dict:
        """Wake turn: acknowledgement -> VAD turns with session memory."""
        if emit_detect:
            self.log.emit("wake_detected", phrase=phrase, alias=alias,
                          score=score, kind=kind, heard=heard,
                          source="manual" if manual else "wake",
                          summary=f"{phrase!r}（手动触发）" if manual else phrase)
        capture = str(self.cfg.wake_capture or "").strip()
        if capture:
            res = self.voice_turn(seconds=self.cfg.wake_seconds,
                                  wav_path=Path(capture), source="wake",
                                  lock_timeout=10.0)
            if isinstance(res, dict) and res.get("error") == "empty":
                msg = (f"唤醒后 {self.cfg.wake_seconds:.0f}s 内没有识别到有效文本，"
                       f"已丢弃（不调用 Ollama）")
                print(f"  ⚠ {msg}", flush=True)
                self.log.emit("wake_discarded", phrase=phrase, reason=msg,
                              seconds=self.cfg.wake_seconds,
                              asr_text=res.get("text", ""))
            return res
        return self._wake_session(phrase=phrase, alias=alias,
                                  kind=kind, manual=manual, ack=ack)


    def wake_control(self, action: str) -> dict:
        """``wake_start`` / ``wake_stop`` / ``wake_status`` from FIFO or REPL."""
        target = self.wake if self.wake is not None else self.router
        if target is None:
            msg = "唤醒监听不可用（--no-asr）"
            print(f"  ⚠ {msg}", flush=True)
            return {"ok": False, "error": msg}
        online = self.wake is None
        action = action.lower()
        if action in ("start", "on", "resume"):
            if online:
                self.router.resume("user")
            else:
                self.wake.set_user_enabled(True)
        elif action in ("stop", "off", "pause"):
            if online:
                self.router.pause("user")
            else:
                self.wake.set_user_enabled(False)
        elif action not in ("status", ""):
            print(f"  用法: wake_start | wake_stop | wake_status", flush=True)
            return {"ok": False, "error": f"unknown action {action}"}
        w = target.stats()
        self.log.emit("wake_status", **w)
        self.log.emit("wake_cpu", cpu_pct=w["cpu_pct"], cpu_s=w["cpu_s"],
                      state=w["state"], rss_mb=w["rss_mb"],
                      summary=f"{w['state']} CPU {w['cpu_pct']}%")
        print(f"  唤醒: 状态={w['state']} 词={'/'.join(w['words']) or '-'} "
              f"触发={w['triggers']} 丢弃={w['discarded']} "
              f"CPU={w['cpu_pct']}% 录音={w['seconds']}s", flush=True)
        return {"ok": True, **w}

    # ------------------------------------------------------- background FIFO
    def start_control_fifo(self, path: str, on_quit=None) -> None:
        """Listen on a FIFO so a background systemd service can be triggered.

        Commands are one per line: ``voice [seconds]``, ``ask <text>``,
        ``wake_start``, ``wake_stop``, ``wake_status``, ``wake_trigger``,
        ``temp <T> [H] [N]``, ``status``, ``stop``, ``quit``.  The FIFO is
        created with mode 0600 inside the user's runtime directory.
        """
        import stat
        fifo = Path(path)
        fifo.parent.mkdir(parents=True, exist_ok=True)
        if fifo.exists():
            st = fifo.stat()
            if not stat.S_ISFIFO(st.st_mode):
                # A shell redirection (`printf ... > fifo`) before the service
                # has created the FIFO leaves an empty regular file.  Replace
                # that; never delete a non-empty file the user put there.
                if stat.S_ISREG(st.st_mode) and st.st_size == 0:
                    fifo.unlink()
                    self.log.emit("control_fifo_replaced", path=str(fifo),
                                  reason="empty regular file (stale redirect)")
                else:
                    raise RuntimeError(f"{fifo} 已存在且不是 FIFO")
        if not fifo.exists():
            os.mkfifo(fifo, 0o600)
        self.log.emit("control_fifo", path=str(fifo), summary=str(fifo))

        def loop() -> None:
            while not self._stop_ev.is_set():
                try:
                    with open(fifo, "r", encoding="utf-8") as fh:
                        for raw in fh:
                            line = raw.strip()
                            if not line:
                                continue
                            self.log.emit("control_command", command=line[:200])
                            self._handle_control(line, on_quit)
                except Exception as exc:                      # noqa: BLE001
                    self.log.emit("control_error", error=str(exc))
                    time.sleep(0.5)

        threading.Thread(target=loop, name="control-fifo", daemon=True).start()

    def _handle_control(self, line: str, on_quit=None) -> None:
        cmd, _, rest = line.partition(" ")
        cmd = cmd.lower().lstrip("/").replace("-", "_")
        rest = rest.strip()
        if cmd == "voice":
            if rest.lower().startswith("file "):
                self.voice_turn(wav_path=Path(rest[5:].strip()), source="manual")
                return
            try:
                secs = float(rest) if rest else None
            except ValueError:
                secs = None
            self.voice_turn(secs, source="manual")
        elif cmd == "ask":
            if rest:
                self.chat_turn(rest)
        elif cmd in ("wake_stop", "wake_start", "wake_status"):
            self.wake_control(cmd.replace("wake_", ""))
        elif cmd in ("wake_trigger", "wake"):
            # Simulate a detection (also used by the self-test / CPU probe).
            self.trigger_wake(phrase="(手动测试)", manual=True)
        elif cmd in ("temp", "alert", "inject"):
            parts = rest.split()
            try:
                t = float(parts[0]) if parts else 45.0
                h = float(parts[1]) if len(parts) > 1 else None
                count = int(parts[2]) if len(parts) > 2 else 3
            except ValueError:
                print("  用法: temp 45 [湿度] [次数]", flush=True)
                return
            self.inject(t, h, count)
        elif cmd in ("pin", "gpio"):
            parts = rest.split()
            if len(parts) < 2:
                print("  用法: pin air|water|presence 0|1|auto", flush=True)
                return
            self.inject_pin(parts[0], parts[1])
        elif cmd == "status":
            self.print_status()
        elif cmd == "stop":
            if self.player is not None:
                self.player.stop(None)
        elif cmd == "quit":
            if on_quit is not None:
                on_quit()
            self._stop_ev.set()
        else:
            print(f"  未知控制命令: {line}", flush=True)

    # ------------------------------------------------------------ callbacks
    def _on_wav_ready(self, sid: int, kind: str, text: str, wav: Path,
                      tts_ms: float, audio_s: float) -> None:
        """Called by the TTS reader thread as soon as a WAV exists."""
        self.wavs.append(str(wav))
        if kind == "chat" and sid <= self._chat_sid_floor:
            # The user barged in while this sentence was still being
            # synthesised: do not let it start playing after the fact.
            self.log.emit("speak_skipped", speak_kind=kind, text=text, id=sid,
                          reason="已被用户打断")
            return
        self.log.emit("tts_done", id=sid, speak_kind=kind, text=text, wav=str(wav),
                      tts_ms=round(tts_ms, 1), audio_s=round(audio_s, 2),
                      rtf=round(tts_ms / (audio_s * 1000.0), 2) if audio_s else None,
                      summary=f"({tts_ms / 1000.0:.1f}s 合成 / {audio_s:.1f}s 语音)")
        if self.player is None:
            return
        if kind == "chat" and self.alerts is not None and self.alerts.active \
                and not self.alerts.voice_priority and self.cfg.chat_during_alert == "skip":
            self.log.emit("speak_skipped", speak_kind=kind, text=text,
                          reason="告警进行中（--chat-during-alert=skip）")
            return
        if kind == "alert" and self.alerts is not None and not self.alerts.active:
            # A late WAV from a sentence that was being synthesised when the
            # sensor recovered must not start a new alarm.
            self.log.emit("speak_skipped", speak_kind=kind, text=text,
                          reason="告警已解除（丢弃残留告警语音）")
            return
        self.player.submit(kind, wav, text=text, tts_ms=tts_ms)

    # ---------------------------------------------------------------- chat
    def get_sensor_data(self) -> str:
        """One-line Chinese snapshot for the current user message.

        The model is a 1.5B text model: unless the numbers are handed to it it
        will claim it cannot see the room.  ``OllamaClient`` attaches this to
        the *user* message and only when the question is about the room, which
        keeps the system prompt stable for Ollama's prompt cache.  Read
        ``AlertManager.last`` (the newest sample) instead of consuming the
        queue, so asking a question can never steal a reading from the alarm
        path.
        """
        last = self.alerts.last if self.alerts is not None else None
        if last is None:
            return "暂时没有实时读数（传感器还在启动）"
        parts: list[str] = []
        if last.temperature is not None:
            parts.append(f"室内温度 {last.temperature:.1f} 摄氏度")
        if last.humidity is not None:
            parts.append(f"湿度 {last.humidity:.0f}%")
        if last.air_bad is not None:
            parts.append("空气质量差" if last.air_bad else "空气质量正常")
        if last.water_full is not None:
            parts.append("水箱已满" if last.water_full else "水箱未满")
        if last.presence is not None:
            parts.append("雷达检测到有人" if last.presence else "雷达没有检测到人")
        if last.distance_cm is not None:
            parts.append(f"目标距离约 {last.distance_cm:.0f} 厘米")
        if not parts:
            return "暂时没有可用读数（传感器还在启动或没有安装）"
        if last.rules:
            parts.append("当前异常：" +
                         "、".join(RULE_LABEL.get(r, r) for r in last.rules))
        age = max(0, int(time.time() - last.ts))
        parts.append(f"数据来源 {last.source}，约 {age} 秒前")
        return "；".join(parts) + "。"

    def ask(self, text: str) -> bool:
        """Answer one typed line through the cloud when ``--online`` is on.

        Returns ``True`` when the cloud handled it (the reply was printed and
        spoken); ``False`` means "use :meth:`chat_turn`" (no router, or the
        cloud failed) so the caller falls back to local Qwen exactly once.
        """
        text = str(text or "").strip()
        if not text:
            return True
        router = self.router
        if router is None:
            return False
        timeout = float(getattr(self.cfg, "doubao_text_timeout", 90.0))
        res = router.ask_text(text, timeout=timeout)
        if not res.get("ok"):
            err = str(res.get("error") or "unknown")
            print(f"  ⚠ 云端文本失败（{err}），改用本地引擎", flush=True)
            self.log.emit("doubao_text_error", text=text, error=err)
            return False
        reply = str(res.get("reply") or "").strip()
        self.log.emit("chat_ask", text=text, source="cloud")
        self.log.emit("chat_reply", text=reply, source="cloud",
                      pcm_kb=res.get("pcm_kb", 0), logid=res.get("logid", ""),
                      summary=(f"云端已播报 {res.get('pcm_kb', 0)} KB"
                               if reply else "云端已播报"))
        self.status.add_chat(text, reply)
        print(f"小康> {reply}" if reply else "  （云端语音回答，无文本）",
              flush=True)
        return True

    def chat_turn(self, text: str) -> str:
        """Answer one turn; sentences go to TTS as soon as Ollama writes them.

        All persona / sensor / weather logic lives in
        :meth:`OllamaClient.get_llm_response`; this method only owns turning
        streamed sentences into Piper jobs (and barge-in cancellation).
        """
        self.log.emit("chat_ask", text=text, summary="")
        if not self._llm_warm_ev.is_set():
            timeout = float(getattr(self.cfg, "llm_warmup_timeout", 120.0)) + 10.0
            self.log.emit("llm_wait_warmup", text=text, timeout_s=timeout)
            self._llm_warm_ev.wait(timeout=timeout)
        self._barge_ev.clear()                 # a new turn may barge again
        streamed = bool(getattr(self.cfg, "tts_sentence_stream", True)
                        and self.cfg.llm_stream and not self.cfg.no_tts
                        and self.tts is not None)
        self._chat_cancel = threading.Event()
        sensor_text = self.get_sensor_data()

        def speak(sentence: str) -> None:
            if self._chat_cancel is not None and not self._chat_cancel.is_set():
                self._last_chat_sid = self.tts.speak(sentence, kind="chat")

        try:
            reply = self.llm.get_llm_response(
                text, sensor_text=sensor_text, cancel=self._chat_cancel,
                on_sentence=speak if streamed else None)
        except LLMError as exc:
            self.log.emit("chat_error", error=str(exc), text=text)
            print(f"  ✗ {exc}", flush=True)
            return ""
        if not reply.get("text"):
            reason = "用户打断" if reply.get("cancelled") else "空回复"
            self.log.emit("chat_cancelled" if reply.get("cancelled") else "chat_error",
                          text=text, reason=reason)
            return ""
        self.log.emit("chat_reply", text=reply["text"],
                      raw_text=reply.get("raw_text"),
                      llm_ms=reply["wall_ms"],
                      first_ms=reply.get("first_ms"),
                      cancelled=bool(reply.get("cancelled")),
                      eval_count=reply["eval_count"], model=reply["model"],
                      load_ms=reply.get("load_ms"), eval_ms=reply.get("eval_ms"),
                      prompt_eval_count=reply.get("prompt_eval_count"),
                      prompt_eval_ms=reply.get("prompt_eval_ms"),
                      fallback=bool(reply.get("fallback")),
                      fallback_reason=reply.get("reason", ""),
                      summary=(f"断网兜底（{reply.get('reason', 'weather')}）"
                               if reply.get("fallback") else
                               f"llm {reply['wall_ms'] / 1000.0:.1f}s, "
                               f"首句 {float(reply.get('first_ms') or 0) / 1000.0:.1f}s, "
                               f"{reply['eval_count']} tok")
                              + ("（已打断）" if reply.get("cancelled") else "")
                              + (f"（含模型加载 {reply['load_ms'] / 1000.0:.1f}s）"
                                 if (reply.get("load_ms") or 0) > 2000 else ""))
        self.status.add_chat(text, reply["text"])
        if not streamed and not self.cfg.no_tts and self.tts is not None:
            self._last_chat_sid = self.tts.speak(reply["text"], kind="chat")
        return reply["text"]

    # --------------------------------------------------------------- status
    def resource_snapshot(self) -> dict:
        pids = {"main": os.getpid(),
                "sensor": getattr(self.sensor_proc, "pid", 0) or 0,
                "tts": getattr(getattr(self.tts, "_proc", None), "pid", 0) or 0}
        snap = snapshot(pids, self._meters)
        ollama = _pids_of("ollama")
        if ollama:
            snap["proc"]["ollama"] = {"pid": ollama[0],
                                      "rss_mb": snapshot({"o": ollama[0]})["proc"]
                                      .get("o", {}).get("rss_mb")}
        return snap

    def print_status(self) -> None:
        assert self.alerts is not None and self.tts is not None and self.player is not None
        snap = self.resource_snapshot()
        last = self.alerts.last.as_dict() if self.alerts.last else {}
        print("\n  ── 状态 ─────────────────────────────────────────────", flush=True)
        print(f"  传感器: 源={last.get('source', '?')} 最近={last.get('temperature')}°C"
              f" / {last.get('humidity')}%  采样={self.alerts.readings} 次", flush=True)
        print(f"  告警  : 当前={self.alerts.active_rules or '无'}"
              f"  触发={self.alerts.raises} 解除={self.alerts.clears}"
              f"  重复播报={self.alerts.repeats}"
              f"  累计告警={self.alerts.stats()['alarm_seconds']}s", flush=True)
        print(f"  TTS   : pid={self.tts.stats()['pid']} 就绪={self.tts.ready}"
              f" 合成={self.tts.synthesised} 错误={self.tts.errors}"
              f" 模型加载={self.tts.load_s}s", flush=True)
        print(f"  音频  : 后端={self.player.stats()['backend']}"
              f" 设备={self.player.stats()['device'] or '-'}"
              f" 播放={self.player.played} 累计={self.player.stats()['spoken_s']}s"
              f" 失败={self.player.stats()['backend_errors']}", flush=True)
        print(f"  LLM   : {self.cfg.model} 轮次={self.llm.stats()['turns']}"
              f" 平均={self.llm.stats()['avg_ms']}ms", flush=True)
        if self.asr is not None:
            s = self.asr.stats()
            print(f"  ASR   : Vosk 已加载={s['loaded']} 识别={s['transcribes']}"
                  f" 加载={s['load_s']}s", flush=True)
        else:
            print("  ASR   : Vosk 未加载（首次 /voice 时加载）", flush=True)
        if self.wake is not None:
            w = self.wake.stats()
            print(f"  唤醒  : 状态={w['state']} 词={'/'.join(w['words']) or '-'}"
                  f" 触发={w['triggers']} 丢弃={w['discarded']}"
                  f" CPU={w['cpu_pct']}% 录音={w['seconds']}s", flush=True)
        else:
            print("  唤醒  : 未启用（--no-asr）", flush=True)
        if self.barge is not None:
            b = self.barge.stats()
            print(f"  打断  : {'开' if b['enabled'] else '关'}"
                  f" 词={'/'.join(b['words']) or '-'} 打断={b['barges']}"
                  f" 监听={'是' if b['listening'] else '否'}"
                  f" 门限={b['vad_rms']}(×{b['vad_factor']})", flush=True)
        for name, info in snap["proc"].items():
            print(f"  资源  : {name:7s} pid={info.get('pid')}"
                  f" RSS={info.get('rss_mb')}MB CPU={info.get('cpu_pct', '-')}%"
                  f" 线程={info.get('threads', '-')}", flush=True)
        print(f"  系统  : load={snap['loadavg']}"
              f" 可用内存={snap['mem'].get('MemAvailable')}MB"
              f" SoC={snap['soc_temp_c']}°C", flush=True)
        print("  ─────────────────────────────────────────────────────\n", flush=True)

    # -------------------------------------------------------------- control
    def inject(self, temperature: float, humidity: float | None = None,
               count: int = 3) -> None:
        """Push a fake sample into the sensor process (drives the real path)."""
        hum = humidity
        if hum is None:
            hum = (self.alerts.last.humidity
                   if self.alerts and self.alerts.last
                   and self.alerts.last.humidity is not None else 50.0)
        try:
            self.sensor_ctrl_q.put_nowait((float(temperature), float(hum), int(count)))
            self.log.emit("sensor_inject", temperature=temperature, humidity=hum,
                          count=count,
                          summary=f"({temperature}°C / {hum}% ×{count})")
        except Exception as exc:                              # noqa: BLE001
            self.log.emit("sensor_inject_failed", error=str(exc))

    def inject_pin(self, name: str, level) -> None:
        """Test seam: override a digital input, e.g. ``air 0``.

        ``air``/``water`` are active-low (0 = triggered); ``presence`` is
        active-high (1 = person).  ``auto`` removes the override.
        """
        try:
            value = (None if str(level).lower() in ("auto", "clear")
                     else int(level))
            self.sensor_ctrl_q.put_nowait(("pin", str(name).lower(), value))
            self.log.emit("pin_inject", pin=str(name).lower(),
                          level="auto" if value is None else value)
        except Exception as exc:                              # noqa: BLE001
            self.log.emit("pin_inject_failed", error=str(exc))

    def shutdown(self) -> None:
        self.log.emit("halt", summary="正在关闭…")
        self._stop_ev.set()
        self._status_stop.set()
        if self._status_thread is not None:
            self._status_thread.join(timeout=1.0)
        try:
            self.status.update(ai_state="idle")
        except Exception:                                     # noqa: BLE001
            pass
        if self.router is not None:
            # Release the duplex streams before aplay/Piper are torn down.
            self.router.stop()
            self.router.join(timeout=5.0)
            self.log.emit("doubao_summary", **self.router.stats())
        if self.barge is not None:
            # Close the barge mic first: the wake listener below reopens the
            # same arecord device as soon as it sees the playback queue empty.
            self.barge.shutdown()
            self.log.emit("barge_summary", **self.barge.stats())
        if self.wake is not None:
            self.wake.shutdown()
            self.log.emit("wake_summary", **self.wake.stats())
        if self.player is not None:
            self.player.shutdown()
        if self.alerts is not None:
            self.alerts.shutdown()
        if self.tts is not None:
            self.tts.stop()
        if self.sensor_proc is not None:
            self.sensor_proc.join(timeout=3.0)
            if self.sensor_proc.is_alive():
                self.sensor_proc.terminate()
        if self.alerts is not None:
            self.log.emit("summary", alerts=self.alerts.stats(),
                          tts=self.tts.stats() if self.tts else {},
                          audio=self.player.stats() if self.player else {},
                          llm=self.llm.stats(), resources=self.resource_snapshot())
        self.log.close()


def _pids_of(pattern: str) -> list[int]:
    """Very small ``pgrep -f`` (only used to report Ollama's RSS)."""
    out = []
    try:
        entries = os.listdir("/proc")
    except OSError:                                           # pragma: no cover
        return out
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/cmdline", "rb") as fh:
                cmd = fh.read().replace(b"\x00", b" ").decode("utf-8", "replace")
        except OSError:
            continue
        if pattern in cmd and "pgrep" not in cmd:
            out.append(int(entry))
    return out


HELP = """\
  直接输入文字即可对话（回车发送）。斜杠命令：
    /voice [秒]      录音 → Vosk 识别 → 大模型回答 → Piper 播报（默认 4s）
                     /voice file <wav> 用已有录音文件测试
    /wake on|off     开始 / 暂停唤醒词聆听（等同 FIFO 的 wake_start / wake_stop）
    /wake status     查看唤醒状态、触发次数与该线程 CPU
    /wake trigger    模拟一次唤醒（不喊唤醒词，直接走唤醒对话闭环）
    /status          查看传感器、告警、TTS、ASR、唤醒与资源占用
    /temp 40 [80]    注入一次超阈值读数（默认重复 3 次），用于测试告警
    /pin air 0       数字量测试：air/water 0=触发(低)，presence 1=有人；auto=恢复真实引脚
    /say 你好        只做语音合成与播放，不调用大模型
    /mic [秒] [play] 仅录音并分析电平（排查麦克风；play 回放会用 --mic-gain 放大）
    /stop            立即打断当前播报
    /reset           清空对话历史（保留 system prompt）
    /help            本帮助
    /quit            退出
"""


def _resolve_run_dir(cfg: Config, explicit: str) -> None:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    cfg.run_dir = Path(explicit) if explicit else (cfg.root / "logs" / f"run-{stamp}")
    cfg.run_dir.mkdir(parents=True, exist_ok=True)


def config_from_args(args: argparse.Namespace) -> Config:
    cfg = Config(
        root=ROOT,
        voice_model=Path(args.voice),
        ollama_host=args.ollama_host,
        model=args.model,
        llm_timeout=args.llm_timeout,
        llm_temperature=args.llm_temperature,
        history_turns=args.history_turns,
        system_prompt=(Config.system_prompt
                       if getattr(args, "system_prompt", None) is None
                       else args.system_prompt),
        llm_warmup=not args.no_llm_warmup,
        llm_warmup_timeout=args.llm_warmup_timeout,
        llm_keep_alive=args.llm_keep_alive,
        weather_enabled=not args.no_weather,
        weather_city=args.weather_city,
        weather_timeout=args.weather_timeout,
        speaker=args.speaker,
        length_scale=args.length_scale,
        tts_volume=args.tts_volume,
        tts_max_chars=args.tts_max_chars,
        tts_threads=args.tts_threads,
        no_tts=args.no_tts,
        audio_backend=args.audio_backend,
        audio_device=args.audio_device,
        audio_prefer_i2s=not args.no_prefer_i2s,
        mic_device=args.mic_device,
        mic_seconds=args.mic_seconds,
        mic_rate=args.mic_rate,
        mic_channels=args.mic_channels,
        mic_gain=args.mic_gain,
        mic_settle_ms=(Config.mic_settle_ms if args.mic_settle is None
                       else max(0.0, args.mic_settle)),
        playback_headroom_db=(
            Config.playback_headroom_db if args.playback_headroom_db is None
            else max(0.0, min(12.0, args.playback_headroom_db))),

        asr_model=Path(args.asr_model),
        asr_enabled=not args.no_asr,
        asr_rate=args.asr_rate,
        voice_seconds=args.voice_seconds,
        voice_min_chars=args.voice_min_chars,
        voice_guard=args.voice_guard,
        wake_listen_timeout=args.wake_listen_timeout,
        control_fifo=args.control_fifo,
        sensor=args.sensor,
        sensor_file=args.sensor_file,
        dht_pin=args.dht_pin,
        dht_model=args.dht_model,
        sensor_interval=args.sensor_interval,
        sensor_retry_after=args.sensor_retry_after,
        sensor_retry_interval=args.sensor_retry_interval,
        sensor_error_log_interval=args.sensor_error_log_interval,
        air_pin=args.air_pin,
        water_pin=args.water_pin,
        presence_pin=args.presence_pin,
        air_active_low=(args.air_active_high is not True),
        water_active_low=(args.water_active_high is not True),
        presence_active_high=(args.presence_active_low is not True),
        digital_interval=args.digital_interval,
        digital_heartbeat=args.digital_heartbeat,
        uart_enabled=not args.no_uart,
        uart_port=args.uart_port,
        uart_baud=args.uart_baud,
        presence_speak=not args.no_presence_speak,
        presence_debounce=args.presence_debounce,
        presence_announce_cooldown=args.presence_cooldown,
        sensor_nice=0,
        verbose_sensor=args.verbose_sensor,
        sim_profile=args.sim_profile,
        sim_script=args.sim_script,
        sim_jitter=args.sim_jitter,
        sim_seed=args.sim_seed,
        temp_high=args.temp_high,
        temp_low=args.temp_low,
        hum_high=args.hum_high,
        hum_low=args.hum_low,
        hysteresis=args.hysteresis,
        alert_repeat=args.alert_repeat,
        alert_max_repeat=args.alert_max_repeat,
        chat_during_alert=args.chat_during_alert,
        web_enabled=not args.no_web,
        web_host=args.web_host,
        web_port=args.web_port,
        status_file=Path(args.status_file) if args.status_file else None,
        quiet=args.quiet,
        stats_interval=args.stats_interval,
    )
    # 打断参数：命令行没写的一项都不覆盖默认值（None = 未指定）
    for name in ("barge_words", "barge_rms", "barge_factor",
                 "barge_partial_hits", "barge_gap", "barge_linger",
                 "barge_source", "barge_source_speed"):
        val = getattr(args, name, None)
        if val is not None:
            setattr(cfg, name, val)
    if getattr(args, "no_barge", None):
        cfg.barge_in = False
    if getattr(args, "no_barge_farewell", None):
        cfg.barge_farewell = False
    cfg.barge_farewell_text = str(args.barge_farewell_text or "").strip()
    _resolve_run_dir(cfg, args.run_dir)
    # 在线语音（豆包）：默认关闭，--online 打开；其余选项可单独覆盖
    if getattr(args, "online", None):
        cfg.online_enabled = True
    if getattr(args, "doubao_audio_device", None):
        cfg.doubao_audio_device = str(args.doubao_audio_device)
    if getattr(args, "no_doubao_fallback", None):
        cfg.doubao_fallback = False
    if getattr(args, "doubao_debug", None):
        cfg.doubao_debug = True
    # Wake words: config/wake.json -> PI_WAKE_* env -> CLI (CLI wins).
    from .wake import apply_wake_settings, parse_wake_words
    apply_wake_settings(
        cfg, Path(args.wake_config),
        overrides={
            "wake_enabled": args.wake,
            "wake_words": (parse_wake_words(
                [p.strip() for p in args.wake_word.replace("，", ",").split(",")
                 if p.strip()]) if args.wake_word else None),
            "wake_seconds": args.wake_seconds,
            "wake_device": args.wake_device,
            "wake_fuzzy": args.wake_fuzzy,
            "wake_partial_hits": args.wake_partial_hits,
            "wake_cooldown": args.wake_cooldown,
            "wake_stats_interval": args.wake_stats_interval,
            "wake_vad_rms": args.wake_vad_rms,
            "wake_vad": False if args.no_wake_vad else None,
            "wake_debug": args.wake_debug,
            "wake_source": args.wake_source,
            "wake_source_speed": args.wake_source_speed,
            "wake_capture": args.wake_capture,
        })
    return cfg.resolve_paths()


def _apply_sensor_autodetect(cfg: Config) -> None:
    """``--sensor auto``: one real sample decides DHT11 vs simulator.

    An unplugged DHT still lets ``DHT11Reader`` construct (RPi.GPIO is there),
    so every 1 Hz read failed and the terminal filled with ``sensor_error``.
    Probing once at startup and switching to ``sim`` keeps the default quiet;
    an explicit ``--sensor dht11`` still retries forever.
    """
    if str(getattr(cfg, "sensor", "auto") or "auto").strip().lower() != "auto":
        return
    from .sensors import probe_dht11

    ok, detail = probe_dht11(cfg)
    cfg.sensor_autodetect = detail
    if ok:
        if not cfg.quiet:
            print(f"  传感器: 检测到 {cfg.dht_model}（{detail}）", flush=True)
        return
    cfg.sensor = "sim"
    if not cfg.quiet:
        print(f"  传感器: 未检测到 {cfg.dht_model}（{detail}），"
              f"已自动降级为模拟数据（--sensor sim）", flush=True)


def _banner(cfg: Config, args: argparse.Namespace) -> None:
    from .audio import i2s_playback_devices, list_capture_devices
    from .wake import parse_wake_words
    i2s = i2s_playback_devices()
    caps = list_capture_devices()
    print("=" * 74)
    print(f" 树莓派本地语音助手  v{__version__}")
    print("=" * 74)
    print(f"  大模型 : {cfg.model} @ {cfg.ollama_host}")
    print(f"  语音   : Piper {Path(cfg.voice_model).name} (独立进程合成)")
    print(f"  音频   : {cfg.audio_device}（auto = 优先 I2S，再回退 3.5mm/HDMI）")
    print(f"  I2S    : {', '.join(i2s) if i2s else '未识别（见 tools/enable_i2s.sh）'}")
    print(f"  麦克风 : {('有 ' + str(len(caps)) + ' 个录音设备') if caps else '无录音设备（需 I2S overlay）'}"
          f"  增益 {cfg.mic_gain:g}×  淡入 {cfg.mic_settle_ms:g}ms  （/voice 语音输入）")
    asr_name = Path(cfg.asr_model).name if cfg.asr_model else "?"
    print(f"  ASR    : Vosk {asr_name}（按需加载）")
    if cfg.wake_enabled:
        wake_desc = (f"开启  词={'/'.join(w.phrase for w in cfg.wake_words) or '未配置'}"
                     f"  唤醒后录 {cfg.wake_seconds:g}s")
    else:
        wake_desc = "关闭（加 --wake，或 wake_start / config enabled=true）"
    print(f"  唤醒   : {wake_desc}")
    print(f"           配置={cfg.wake_config}（别名/阈值可改；/wake status 查看）")
    if cfg.barge_in:
        bw = [w.strip() for w in str(cfg.barge_words or "").replace("，", ",").split(",")
              if w.strip()]
        barge_desc = (f"开启  口令={'/'.join(w.phrase for w in parse_wake_words(bw)) or '未配置'}"
                      f"  门限={cfg.barge_rms}(×{cfg.barge_factor:g})  实测≈0.65s")
    else:
        barge_desc = "关闭（--no-barge）"
    print(f"  打断   : {barge_desc}")
    print(f"  传感器 : {cfg.sensor}（独立进程，每 {cfg.sensor_interval}s 采样）"
          + (f" 脚本={cfg.sim_script}" if cfg.sim_script else f" 档位={cfg.sim_profile}"))
    if cfg.verbose_sensor:
        print("  控制台 : 传感器逐秒打印（--verbose-sensor）")
    else:
        print("  控制台 : 传感器仅基线/突变（≥2°C / 5%）/告警；events.jsonl 仍逐秒完整")
    extra = ("(循环直到解除)" if not cfg.alert_max_repeat else f"×{cfg.alert_max_repeat}")
    print(f"  阈值   : 温度 [{cfg.temp_low}, {cfg.temp_high}]°C  "
          f"湿度 [{cfg.hum_low}, {cfg.hum_high}]%  迟滞={cfg.hysteresis}  "
          f"重复播报={cfg.alert_repeat}s {extra}")
    print(f"  日志   : {cfg.event_log}")
    print("-" * 74)


def print_audio_inventory(cfg: Config) -> None:
    """``--list-audio``: show every card/mic and the device that would be used."""
    from .audio import (detect_device, i2s_playback_devices, list_alsa_cards,
                        list_capture_devices)
    print("=" * 74)
    print(" ALSA 声卡清单")
    print("=" * 74)
    cards = list_alsa_cards()
    if not cards:
        print("  （/proc/asound/cards 为空）")
    for card in cards:
        tag = "  <-- I2S" if card["is_i2s"] else ""
        print(f"  card {card['index']}: [{card['id']}] {card['driver']} - "
              f"{card['name']}{tag}")
    caps = list_capture_devices()
    print("\n 录音设备（arecord -l）:")
    if not caps:
        print("  （无）—— I2S 麦克风需要先启用 overlay："
              "sudo ./tools/enable_i2s.sh && sudo reboot")
    for d in caps:
        print(f"  card {d['card']}, device {d['device']}: {d['name']}")
    i2s = i2s_playback_devices()
    print(f"\n I2S 播放候选: {i2s or '（未识别）'}")
    auto = detect_device(cfg)
    print(f" auto 将使用 : {auto or '（没有能打开的播放设备）'}")
    print("=" * 74)
    print(" 播放测试: ./tools/audio_scan.sh      麦克风: "
          "./.venv/bin/python tools/mic_test.py")
    print(" 启用 I2S: sudo ./tools/enable_i2s.sh 然后 sudo reboot")


def _wait_spoken(asst: Assistant, timeout: float = 40.0) -> None:
    """Block until everything queued for speech has been played (or time out)."""
    t0 = time.time()
    player = asst.player
    if player is None:
        return
    while time.time() - t0 < timeout:
        if player.backend_errors:
            return
        done = getattr(player, "played", 0) + getattr(player, "stopped", 0)
        if done > 0 and not player.busy and not player.pending:
            time.sleep(0.2)                       # let the last aplay process exit
            return
        time.sleep(0.1)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    cfg = config_from_args(args)
    if args.list_audio:
        print_audio_inventory(cfg)
        return 0
    if args.wake_test:                            # calibrate wake words offline
        from .wake import detect_wav
        try:
            res = detect_wav(cfg, Path(args.wake_test))
        except Exception as exc:                              # noqa: BLE001
            print(json.dumps({"ok": False, "error": str(exc)},
                             ensure_ascii=False, indent=2))
            return 2
        print(json.dumps(res, ensure_ascii=False, indent=2))
        if res.get("detected"):
            print(f"✅ 命中 {res['phrase']}（{res['kind']} @ {res['at_s']}s，"
                  f"别名={res['alias']}）")
            return 0
        print("❌ 未命中：把 Vosk 实际听到的同音写法加入 config/wake.json 的 aliases，"
              "或用 --wake-debug 观察。")
        return 1
    _apply_sensor_autodetect(cfg)                 # auto -> sim when DHT is absent
    if not cfg.quiet:
        _banner(cfg, args)

    asst = Assistant(cfg)
    interrupted = threading.Event()

    def _on_signal(signum, _frame):                            # pragma: no cover
        interrupted.set()
        # Do NOT call asst._stop_ev.set() here: it is a
        # multiprocessing.Event whose Condition lock can be held by the
        # sensor/queue threads.  Acquiring it inside a signal handler can
        # deadlock the main thread (systemd then waits for TimeoutStopSec).
        # asst.shutdown() sets it safely after the main loop exits.

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, _on_signal)

    asst.start()                              # also gates chat on warm-up
    # Start the model load *before* waiting for Piper (7~8 s on this Pi), so a
    # cold SD-card read overlaps TTS startup instead of following it.
    info = asst.check_llm()
    if not cfg.quiet:
        if not info.get("ok"):
            print(f"  ⚠ Ollama 不可达：{info.get('error')}\n    {info.get('hint', '')}",
                  flush=True)
        elif not info.get("model_present"):
            print(f"  ⚠ 模型 {info.get('model')} 未拉取。{info.get('hint', '')}",
                  flush=True)
    if (getattr(cfg, "llm_warmup", False) and info.get("ok")
            and info.get("model_present")):
        # One-shot and service modes both use the same background thread;
        # chat_turn() waits on _llm_warm_ev, so --ask cannot race a cold model.
        threading.Thread(target=asst._warm_llm, name="llm-warmup",
                         daemon=True).start()
    else:
        # No warm-up will run (disabled / Ollama down / model missing): never
        # leave a chat turn blocked on the gate.
        asst._llm_warm_ev.set()
    if not args.no_tts:
        if not asst.wait_tts(timeout=60.0) and not cfg.quiet:
            print("  ⚠ Piper 未就绪（语音不可用，文字对话继续）", flush=True)

    if args.audio_test and asst.tts is not None:
        asst.tts.speak("语音自检，音频输出正常。", kind="chat")

    if args.voice_test:                           # ASR -> chat -> TTS, then exit
        res = asst.voice_turn(wav_path=Path(args.voice_test), source="voice-test")
        if res.get("ok") and not cfg.no_tts:
            _wait_spoken(asst, timeout=args.llm_timeout + 90.0)
        asst.shutdown()
        return 0 if res.get("ok") else 1

    if args.ask:                                  # one-shot question (self-test)
        if not asst.ask(args.ask):                # --online: same cloud path
            asst.chat_turn(args.ask)
        if not cfg.no_tts:                        # text-only: nothing to wait for
            _wait_spoken(asst, timeout=args.llm_timeout + 90.0)
        asst.shutdown()
        return 0

    if args.control_fifo:
        try:
            asst.start_control_fifo(args.control_fifo, on_quit=interrupted.set)
        except Exception as exc:                              # noqa: BLE001
            print(f"  ✗ 控制 FIFO 创建失败: {exc}", flush=True)
            asst.shutdown()
            return 1

    deadline = time.time() + args.run_seconds if args.run_seconds > 0 else None
    if args.stats_interval > 0:
        def _stats_loop():
            while not interrupted.is_set():
                snap = asst.resource_snapshot()
                asst.log.emit("resources", **snap,
                              summary="  ".join(f"{k} {v.get('rss_mb')}MB/"
                                                f"{v.get('cpu_pct', '-')}%"
                                                for k, v in snap["proc"].items()))
                interrupted.wait(args.stats_interval)
        threading.Thread(target=_stats_loop, name="stats", daemon=True).start()

    try:
        if args.no_chat:
            if not cfg.quiet:
                print("  仅告警/后台模式（--no-chat）。Ctrl-C 退出。\n", flush=True)
            if args.control_fifo:
                print(f"  控制 FIFO: {args.control_fifo}  "
                      f"（用 ./tools/voice.sh 触发）", flush=True)
            while not interrupted.is_set():
                if deadline and time.time() >= deadline:
                    break
                time.sleep(0.2)
        else:
            if not cfg.quiet:
                print(HELP, flush=True)
            while not interrupted.is_set():
                if deadline and time.time() >= deadline:
                    break
                try:
                    line = input("你> ").strip()
                except (EOFError, KeyboardInterrupt):
                    break
                if not line:
                    continue
                if line.startswith("/"):
                    if not _handle_command(asst, line):
                        break
                    continue
                if asst.ask(line):       # --online: typed text goes to the cloud
                    continue
                asst.chat_turn(line)
    finally:
        asst.shutdown()
    return 0


def _mic_command(asst: Assistant, rest: str) -> None:
    """``/mic [秒数] [play]``: record, analyse, optionally play back."""
    from .mic import (MicUnavailable, analyse, apply_gain_wav, play,
                      record)
    words = rest.split()
    secs = None
    play_back = False
    for w in words:
        if w.lower() in ("play", "播放"):
            play_back = True
        else:
            try:
                secs = float(w)
            except ValueError:
                print(f"  无法解析参数: {w}", flush=True)
                return
    out = Path(asst.cfg.run_dir) / "mic.wav"
    try:
        info = record(asst.cfg, secs, out)
    except MicUnavailable as exc:
        asst.log.emit("mic_error", error=str(exc))
        print(f"  ✗ {exc}", flush=True)
        print("    排错: sudo ./tools/enable_i2s.sh && sudo reboot；"
              "然后 arecord -l 确认声卡号", flush=True)
        return
    res = analyse(info["path"])
    asst.log.emit("mic_recorded", **info, analysis=res,
                  summary=f"{res['seconds']}s {info['device']}")
    print(f"  录音 {res['seconds']}s -> {info['path']} ({info['device']})", flush=True)
    for ch in res["per_channel"]:
        print(f"    声道{ch['channel']}: RMS {ch['rms_dbfs']} dBFS, "
              f"峰值 {ch['peak_dbfs']} dBFS, 过载 {ch['clipped_samples']}, "
              f"静音={ch['silent']}", flush=True)
    left = res["per_channel"][0]
    # Presence, not loudness: a quiet room still has a usable peak level.
    ok = (not left["silent"]) and (left["peak_dbfs"] or -120) > -50
    print(f"    {'✅ 麦克风有信号' if ok else '⚠️ 信号过弱/静音'}", flush=True)
    asst.log.emit("mic_verdict", ok=ok, left=left)
    if play_back:
        dev = asst.audio_device or ""
        # The raw diagnostic file stays untouched; play a gained copy so a
        # quiet INMP441 is actually audible through the speaker.
        playback = Path(asst.cfg.run_dir) / "mic-playback-gain.wav"
        playback.write_bytes(Path(info["path"]).read_bytes())
        applied = apply_gain_wav(playback, asst.cfg.mic_gain,
                                 settle_ms=float(getattr(asst.cfg, "mic_settle_ms", 0.0)))
        # 回放副本单独补足响度（识别数据不动）：安静录音 3× 后仍可能只有
        # -20 dBFS，直接送功放听起来就是“很小声”。
        try:
            peak = analyse(playback)["per_channel"][0]["peak_dbfs"] or -120.0
            if peak < -6.0:
                extra = min(16.0, 10 ** ((-1.0 - peak) / 20.0))
                applied *= apply_gain_wav(playback, extra)
        except Exception:                                     # noqa: BLE001
            pass
        sent, secs_played = play(playback, dev or "default")
        print(f"    回放: {'成功' if sent else '失败'} {secs_played}s via "
              f"{dev or 'default'}（增益 {applied:g}×）", flush=True)
        asst.log.emit("mic_playback", ok=sent, seconds=secs_played,
                      device=dev, gain=applied)


def _handle_command(asst: Assistant, line: str) -> bool:
    """Handle a ``/`` command; returns False when the REPL should stop."""
    cmd, _, rest = line[1:].partition(" ")
    cmd = cmd.lower().strip()
    rest = rest.strip()
    if cmd in ("quit", "exit", "q"):
        return False
    if cmd == "help":
        print(HELP, flush=True)
    elif cmd == "status":
        asst.print_status()
    elif cmd in ("temp", "alert", "inject"):
        parts = rest.split()
        if not parts:
            print("  用法: /temp 40 [湿度] [次数]", flush=True)
            return True
        try:
            t = float(parts[0])
            h = float(parts[1]) if len(parts) > 1 else None
            count = int(parts[2]) if len(parts) > 2 else 3
        except ValueError:
            print("  数值解析失败", flush=True)
            return True
        asst.inject(t, h, count)
    elif cmd in ("pin", "gpio"):
        parts = rest.split()
        if len(parts) < 2:
            print("  用法: /pin air|water|presence 0|1|auto", flush=True)
            return True
        asst.inject_pin(parts[0], parts[1])
    elif cmd == "say":
        if asst.tts is not None and rest:
            asst.tts.speak(rest, kind="chat")
        else:
            print("  用法: /say 要朗读的文字", flush=True)
    elif cmd == "stop":
        if asst.player is not None:
            asst.player.stop()
    elif cmd == "voice":
        parts = rest.split()
        if parts and parts[0].lower() == "file":
            if len(parts) < 2:
                print("  用法: /voice file <wav路径>", flush=True)
            else:
                asst.voice_turn(wav_path=parts[1])
            return True
        secs = None
        if parts:
            try:
                secs = float(parts[0])
            except ValueError:
                print("  用法: /voice [秒]（默认 4 秒）", flush=True)
                return True
        asst.voice_turn(secs)
    elif cmd == "wake":
        parts = rest.split()
        action = parts[0].lower() if parts else "status"
        if action in ("on", "start", "resume", "listen"):
            action = "start"
        elif action in ("off", "stop", "pause", "mute"):
            action = "stop"
        elif action in ("trigger", "test", "simulate"):
            asst.trigger_wake(phrase="(手动测试)", manual=True)
            return True
        elif action not in ("status", ""):
            print("  用法: /wake on|off|status|trigger", flush=True)
            return True
        asst.wake_control(action)
    elif cmd == "mic":
        _mic_command(asst, rest)
    elif cmd == "reset":
        asst.llm.reset()
        print("  对话历史已清空", flush=True)
    else:
        print(f"  未知命令 /{cmd}，输入 /help 查看", flush=True)
    return True


if __name__ == "__main__":                                    # pragma: no cover
    sys.exit(main())
