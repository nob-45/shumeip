"""JSONL event log: the single source of truth for console output and for tests.

Every interesting thing the assistant does (a sensor sample, an alarm rising,
speech being synthesised, the LLM answering) is written as one JSON object per
line.  ``tools/selftest.py`` reads this file to prove the acceptance criteria,
so the log doubles as the test oracle -- and it stays readable by hand:

    {"ts": 1760000000.12, "t": 12.3, "kind": "sensor_reading", ...}
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any, TextIO

#: console prefix per event kind (kept short so the REPL stays readable)
_PREFIX = {
    "start": "▶",
    "ready": "✔",
    "sensor_reading": "·",
    "sensor_error": "!",
    "sensor_recovered": "✓",
    "alert_raise": "🔴",
    "alert_clear": "🟢",
    "speak_queued": "…",
    "speak_start": "🔊",
    "speak_done": "🔊",
    "speak_skipped": "⏭",
    "speak_stopped": "⏹",
    "tts_ready": "✔",
    "tts_error": "✗",
    "audio_params": "🎚",
    "audio_clip": "⚠",
    "chat_ask": "你",
    "chat_reply": "AI",
    "llm_fallback": "🛟",
    "llm_warmup": "🔥",
    "llm_warmup_retry": "↻",
    "llm_wait_warmup": "⏳",
    "weather_query": "☁",
    "weather_ok": "☀",
    "weather_offline": "☁",
    "halt": "■",
    "wake_listening": "🎧",
    "wake_detected": "🎤",
    "wake_ack": "👋",
    "wake_speak": "🔊",
    "wake_barge_exit": "↩",
    "wake_turn_done": "🎙",
    "wake_discarded": "⏭",
    "wake_paused": "⏸",
    "wake_resumed": "▶",
    "wake_control": "🎛",
    "wake_error": "✗",
    "wake_heard": "👂",
    "barge_heard": "🛑",
    "barge_in": "⏹",
    "barge_farewell": "👋",
    "barge_listening": "🎧",
    "barge_done": "✔",
    "barge_stopped": "🔇",
    "barge_error": "✗",
    "asr_result": "🗣",
    "voice_record": "🎙",
    "voice_empty": "…",
    "voice_skipped": "⏭",
    "voice_busy": "…",
    # ------------------------------------------------ 豆包实时语音（在线模式）
    "doubao_router_start": "☁",
    "doubao_router_stop": "☁",
    "doubao_state": "⇄",
    "doubao_audio_open": "🎧",
    "doubao_audio_error": "✗",
    "doubao_listen": "🎧",
    "doubao_wake_missing": "!",
    "doubao_wake_error": "✗",
    "doubao_probe": "☁",
    "doubao_probe_failed": "☁",
    "doubao_session_start": "☁",
    "doubao_session_end": "☁",
    "doubao_error": "✗",
    "doubao_fallback": "🛟",
    "doubao_fallback_done": "✔",
    "doubao_fallback_error": "✗",
    "doubao_fallback_disabled": "⏭",
    "doubao_idle_close": "⏹",
    "doubao_session_timeout": "⏹",
    "doubao_asr_final": "🗣",
    "doubao_asr_partial": "👂",
    "doubao_tts_sentence": "🔊",
    "doubao_tts_end": "🔊",
    "doubao_barge_in": "⏹",
    "doubao_wake_interrupt": "🎤",
}

#: events that are valuable in JSONL but too noisy for the console
_SILENT_CONSOLE = {"wake_stats", "wake_state", "voice_turn",
                   "speak_request", "speak_queued", "audio_backend",
                   "audio_params",
                   "doubao_asr_partial", "doubao_tts_sentence", "doubao_probe"}

#: console filtering for sensor_reading: print only a baseline and real changes
SENSOR_TEMP_DELTA = 2.0       # °C
SENSOR_HUM_DELTA = 5.0        # percentage points


class EventLog:
    """Append-only JSONL writer that is safe to call from any thread."""

    def __init__(self, path: str | Path, quiet: bool = False,
                 verbose_sensor: bool = False) -> None:
        self.path = Path(path)
        self.quiet = quiet
        self.verbose_sensor = verbose_sensor
        self._lock = threading.Lock()
        self._fh: TextIO | None = None
        self._t0 = time.time()
        #: values of the last sensor line printed to the console.  Compared
        #: against the *printed* value, so a slow drift still shows up once it
        #: accumulates to the threshold.  ``None`` = nothing printed yet.
        self._last_sensor_print: tuple[float | None, float | None] | None = None
        self._last_sensor_digital: tuple[bool | None, ...] | None = None
        self.sensor_lines_printed = 0
        self.sensor_lines_suppressed = 0
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = self.path.open("a", encoding="utf-8")

    # ------------------------------------------------------------------ api
    def emit(self, event: str, **fields: Any) -> dict:
        """Write one event and (unless quiet) echo a filtered one-liner.

        The JSONL file always receives **every** event.  The console is
        different: ``sensor_reading`` is only printed for the first sample,
        for a real change (>= 2 °C / 5 %) or when ``verbose_sensor`` is set.
        Alarm raise/clear events are always printed by their own event.
        """
        now = time.time()
        record = {"ts": round(now, 3), "t": round(now - self._t0, 3)}
        record.update(fields)
        record["kind"] = event          # authoritative: callers cannot clobber it
        line = json.dumps(record, ensure_ascii=False)
        console = ""
        with self._lock:
            self._fh.write(line + "\n")
            self._fh.flush()
            if not self.quiet and event not in _SILENT_CONSOLE:
                if event == "sensor_reading" and not self.verbose_sensor:
                    console = self._sensor_console_line(fields)
                else:
                    console = (f"  {_PREFIX.get(event, ' ')} "
                               f"{self._summary(event, fields)}")
                    if event == "sensor_reading":
                        self._last_sensor_print = (
                            fields.get("temperature"), fields.get("humidity"))
        if console:
            print(console, flush=True)
        return record

    def _sensor_console_line(self, fields: dict) -> str:
        """Decide whether this sample deserves a console line.

        JSONL is untouched; this only protects the REPL from 1 Hz spam.
        Temperature/humidity and digital (air/water/presence) sources use
        different change keys.
        """
        if any(k in fields for k in ("air_bad", "water_full", "presence")):
            state = tuple(fields.get(k) for k in
                          ("air_bad", "water_full", "presence"))
            if self._last_sensor_digital == state:
                self.sensor_lines_suppressed += 1
                return ""
            self._last_sensor_digital = state
            self.sensor_lines_printed += 1
            return (f"  {_PREFIX.get('sensor_reading', '·')} "
                    f"{self._summary('sensor_reading', fields)}")
        temp = fields.get("temperature")
        hum = fields.get("humidity")
        last = self._last_sensor_print
        if last is None:
            changed = True
            notes = ["基线"]
            last_t = last_h = None
        else:
            last_t, last_h = last
            d_t = (None if (temp is None or last_t is None)
                   else float(temp) - float(last_t))
            d_h = (None if (hum is None or last_h is None)
                   else float(hum) - float(last_h))
            changed = ((d_t is not None and abs(d_t) >= SENSOR_TEMP_DELTA)
                       or (d_h is not None and abs(d_h) >= SENSOR_HUM_DELTA))
            notes = []
            if changed:
                if d_t is not None and abs(d_t) >= SENSOR_TEMP_DELTA:
                    notes.append(f"Δ温度 {d_t:+.1f}°C")
                if d_h is not None and abs(d_h) >= SENSOR_HUM_DELTA:
                    notes.append(f"Δ湿度 {d_h:+.1f}%")
        if not changed:
            self.sensor_lines_suppressed += 1
            return ""
        self._last_sensor_print = (
            temp if temp is not None else last_t,
            hum if hum is not None else last_h)
        self.sensor_lines_printed += 1
        suffix = f"  ({', '.join(notes)})" if notes else ""
        return (f"  {_PREFIX.get('sensor_reading', '·')} "
                f"{self._summary('sensor_reading', fields)}{suffix}")

    @staticmethod
    def _summary(kind: str, fields: dict) -> str:
        if kind == "sensor_reading":
            if any(k in fields for k in ("air_bad", "water_full", "presence")):
                return (f"[{fields.get('t_rel', 0):5.1f}s] {fields.get('source', '?')}"
                        f" 空气差={fields.get('air_bad')}"
                        f" 水满={fields.get('water_full')}"
                        f" 有人={fields.get('presence')}"
                        f" 距离={fields.get('distance_cm')}cm"
                        + ("  <-- 超阈值" if fields.get("abnormal") else ""))
            warn = "  <-- 超阈值" if fields.get("abnormal") else ""
            return (f"[{fields.get('t_rel', 0):5.1f}s] {fields.get('source', '?')}"
                    f" 温度 {fields.get('temperature')}°C 湿度 {fields.get('humidity')}%"
                    f"{warn}")
        if kind in ("alert_raise", "alert_clear"):
            return (f"[{fields.get('t_rel', 0):5.1f}s] {kind} {fields.get('rule', '')}"
                    f" {fields.get('detail', '')}")
        if kind == "chat_reply":
            return f"{fields.get('text', '')}  ({fields.get('summary', '')})"
        if kind == "chat_ask":
            return f"{fields.get('text', '')}"
        if kind == "llm_fallback":
            return (f"{fields.get('text', '')}"
                    f"  (原因: {fields.get('reason', '?')})")
        if kind == "weather_query":
            return f"查天气：{fields.get('city', '?')}（{fields.get('text', '')}）"
        if kind == "weather_ok":
            return f"天气 {fields.get('summary') or fields.get('city', '?')}"
        if kind == "weather_offline":
            return (f"天气不可用（{fields.get('city', '?')}）："
                    f"{str(fields.get('error', ''))[:100]}")
        if kind in ("speak_start", "speak_done"):
            return (f"{kind} <{fields.get('speak_kind', '')}> "
                    f"{fields.get('text', '')[:40]!r} {fields.get('summary', '')}")
        if kind == "sensor_spawn":
            return f"传感器进程 pid={fields.get('pid', '?')}"
        if kind == "tts_spawn":
            return (f"Piper 进程 pid={fields.get('pid', '?')} "
                    f"模型={fields.get('model', '?')}")
        if kind == "tts_ready":
            return (f"tts_ready pid={fields.get('pid', '?')} "
                    f"加载={fields.get('load_s', '?')}s")
        if kind == "audio_device":
            return (f"音频输出 {fields.get('device') or '无'} "
                    f"后端={fields.get('backend', '?')} "
                    f"I2S={fields.get('i2s')}")
        if kind == "audio_params":
            native = fields.get("native") or {}
            return (f"播放参数 {fields.get('samplerate', '?')} Hz "
                    f"{fields.get('channels', '?')}ch {fields.get('dtype', '?')}"
                    f" → 卡 {native.get('format', '?')} "
                    f"{native.get('channels', '?')}ch "
                    f"{native.get('rate', '?')}Hz "
                    f"余量={fields.get('headroom_db')}dB")
        if kind == "audio_clip":
            return (f"播放削波 {fields.get('samples', 0)} 个样本"
                    f"（峰值 {fields.get('peak_db', '?')} dBFS，"
                    f"余量={fields.get('headroom_db', '?')}dB）")
        if kind == "sensor_source":
            detail = fields.get("detail")
            return (f"传感器源 {fields.get('source', '?')}"
                    + (f"（{detail}）" if detail else ""))
        if kind == "start":
            return (f"启动 v{fields.get('version', '?')} "
                    f"pid={fields.get('pid', '?')} 日志={fields.get('run_dir', '?')}")
        if kind == "ready":
            return (f"就绪：TTS pid={fields.get('tts_pid')} "
                    f"传感器 pid={fields.get('sensor_pid')} "
                    f"音频={fields.get('audio') or '无'}")
        if kind == "asr_ready":
            return (f"Vosk 已加载 {fields.get('load_s', '?')}s"
                    f"（预热 {fields.get('warm_s', '?')}s）")
        if kind == "llm_health":
            return (f"Ollama {fields.get('version', '?')} "
                    f"模型={fields.get('model', '?')} "
                    f"可用={fields.get('ok')}")
        if kind == "llm_warmup":
            if fields.get("ok"):
                return (f"{fields.get('model', '?')} 预热完成 "
                        f"{float(fields.get('ms', 0)) / 1000.0:.1f}s")
            return f"模型预热失败: {str(fields.get('error', '?'))[:160]}"
        if kind == "llm_wait_warmup":
            return (f"等待模型预热完成（最多 {fields.get('timeout_s', '?')}s）"
                    f"后再处理：{str(fields.get('text', ''))[:40]!r}")
        if kind == "tts_done":
            return (f"TTS 完成 <{fields.get('speak_kind', '?')}> "
                    f"{fields.get('audio_s', '?')}s 语音 / "
                    f"{fields.get('tts_ms', '?')}ms 合成")
        if kind == "summary":
            alerts = fields.get("alerts") or {}
            tts = fields.get("tts") or {}
            audio = fields.get("audio") or {}
            llm = fields.get("llm") or {}
            return (f"汇总：告警触发={alerts.get('raises', 0)} "
                    f"解除={alerts.get('clears', 0)} "
                    f"TTS={tts.get('synthesised', 0)} "
                    f"播放={audio.get('played', 0)} "
                    f"对话={llm.get('turns', 0)}")
        if kind == "wake_start":
            return (f"唤醒配置已加载：词={'/'.join(fields.get('words') or []) or '-'}"
                    f"，唤醒后录音 {fields.get('seconds', '?')}s，"
                    f"{'聆听中' if fields.get('enabled') else '已暂停'}")
        if kind == "wake_summary":
            return (f"唤醒监听结束：触发={fields.get('triggers')} "
                    f"回合={fields.get('turns')} 丢弃={fields.get('discarded')} "
                    f"错误={fields.get('errors')}")
        if kind == "wake_detected":
            return (f"唤醒命中 {fields.get('phrase', '')!r}"
                    f"（别名={fields.get('alias', '')}，{fields.get('kind', '')}"
                    f"，@{fields.get('at_s', '?')}s，来源={fields.get('source', '?')}）")
        if kind == "wake_listening":
            return (f"唤醒聆听中 {fields.get('device', '?')} "
                    f"{fields.get('format', '?')}（VAD={fields.get('vad')}）")
        if kind == "wake_turn_done":
            return (f"唤醒回合完成 ok={fields.get('ok')} "
                    f"识别={str(fields.get('text', ''))[:30]!r} "
                    f"回答={str(fields.get('reply', ''))[:40]!r} "
                    f"({fields.get('turn_s', '?')}s, CPU {fields.get('cpu_s', '?')}s)")
        if kind == "wake_discarded":
            return "唤醒后无有效文本，已丢弃（不调用 Ollama）"
        if kind == "wake_paused":
            return f"暂停唤醒聆听（{fields.get('reason', '?')}）"
        if kind == "wake_resumed":
            return f"恢复唤醒聆听（{fields.get('reason', '?')}）"
        if kind == "wake_control":
            return (f"唤醒控制 {fields.get('action', '?')} "
                    f"enabled={fields.get('enabled')} 状态={fields.get('state', '?')}")
        if kind == "wake_error":
            return f"唤醒监听错误: {str(fields.get('error', ''))[:160]}"
        if kind == "wake_heard":
            return (f"Vosk 听到 {str(fields.get('text', ''))[:60]!r} "
                    f"(vad={fields.get('vad')}, rms={fields.get('rms')})")
        if kind == "asr_result":
            return (f"识别: {str(fields.get('text', ''))!r} "
                    f"(置信度={fields.get('confidence')}, {fields.get('asr_ms')}ms)")
        if kind == "voice_record":
            return (f"录音 {fields.get('summary') or fields.get('path', '?')}"
                    f"（来源={fields.get('source', '?')}）")
        if kind == "voice_empty":
            return "没有识别到有效语音"
        if kind in ("voice_skipped", "voice_busy"):
            return f"{kind}: {fields.get('reason') or fields.get('error', '')}"
        if kind == "sensor_error":
            return (f"传感器错误 {fields.get('source', '?')}: "
                    f"{str(fields.get('error', ''))[:120]}"
                    + (f"（已合并 {fields.get('suppressed')} 条）"
                       if fields.get("suppressed") else ""))
        if kind == "sensor_autodetect":
            return (f"传感器自检 {fields.get('requested', 'auto')} → "
                    f"{fields.get('source', '?')}（{fields.get('note', '')}）")
        if kind == "sensor_recovered":
            return (f"传感器恢复 {fields.get('source', '?')}"
                    + (f"（期间合并 {fields.get('suppressed')} 条错误）"
                       if fields.get("suppressed") else ""))
        if kind == "wake_ack":
            return f"唤醒应答 {fields.get('text', '')!r}（来源={fields.get('source', '?')}）"
        if kind == "wake_speak":
            return f"唤醒播报 {fields.get('text', '')!r}"
        if kind == "wake_barge_exit":
            return (f"已打断唤醒回合，播报告别后回到聆听"
                    f"（{fields.get('turns', 0)} 轮）")
        if kind == "barge_farewell":
            return (f"打断告别 {fields.get('text', '')!r}"
                    f"（#{fields.get('id', '?')}）")
        if kind == "doubao_state":
            return (f"{fields.get('previous', '?')} → {fields.get('state', '?')}"
                    f"（{fields.get('summary', '')}）")
        if kind == "doubao_audio_open":
            return (f"全双工音频设备 {fields.get('device')} "
                    f"{fields.get('name', '')}（48 kHz 采集+播放）")
        if kind == "doubao_session_start":
            return (f"豆包会话 {str(fields.get('session_id', ''))[:8]}… "
                    f"模型={fields.get('model', '?')} 音色={fields.get('speaker', '?')} "
                    f"logid={fields.get('logid', '')}")
        if kind == "doubao_asr_final":
            return f"云端识别: {fields.get('text', '')!r}"
        if kind == "doubao_tts_sentence":
            return f"云端播报: {str(fields.get('text', ''))[:50]!r}"
        if kind == "doubao_tts_end":
            return f"本轮云端语音 {fields.get('pcm_kb', '?')} KB"
        if kind == "doubao_idle_close":
            return f"静默 {fields.get('idle_s', '?')}s，结束在线会话"
        if kind == "doubao_session_timeout":
            return f"在线会话达到上限 {fields.get('seconds', '?')}s，已结束"
        if kind in ("doubao_error", "doubao_fallback_error", "doubao_wake_error",
                    "doubao_audio_error"):
            return f"{kind}: {str(fields.get('error', ''))[:160]}"
        if kind == "doubao_wake_interrupt":
            return (f"唤醒词打断在线会话 {fields.get('phrase', '')!r}"
                    f"（丢弃 {fields.get('dropped_kb', 0)} KB 未播语音）")
        if kind == "doubao_cloud_barge_in":
            return ("云端 VAD 打断播报（用户直接说话，"
                    f"丢弃 {fields.get('dropped_kb', 0)} KB）")
        if kind == "doubao_text_query":
            return (f"终端文本 → 云端: {str(fields.get('text', ''))[:60]!r}"
                    f"（logid={fields.get('logid', '')}）")
        if kind == "doubao_text_reply":
            return (f"云端文本回答: {str(fields.get('text', ''))[:60]!r}"
                    f"（{fields.get('pcm_kb', 0)} KB 语音）")
        if kind == "doubao_text_preempt":
            return "终端输入优先，结束当前语音会话"
        if kind == "doubao_text_error":
            return f"云端文本失败: {str(fields.get('error', ''))[:160]}"
        return f"{kind} " + " ".join(f"{k}={v}" for k, v in fields.items()
                                     if k not in ("detail", "summary"))

    def close(self) -> None:
        with self._lock:
            if self._fh is not None:
                self._fh.close()
                self._fh = None

    def __enter__(self) -> "EventLog":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
