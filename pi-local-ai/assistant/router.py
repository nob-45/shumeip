"""Hybrid audio router: local wake word -> cloud session -> local fallback.

State machine (one thread, never two microphones open at once)::

    IDLE ---wake word---> ACK ---online---> CONNECTING ---> STREAMING
      ^                     |                                  |   ^
      |                     +--no network / error--> OFFLINE    |   |
      |                                                         v   |
      +-------- session end (10 s silence / bye) <---------- SPEAKING

* **IDLE** keeps a Vosk spotter on the 16 kHz stream produced by
  :class:`~assistant.duplex.DuplexAudio`.  Nothing is uploaded before the wake
  word is heard, so idle cost is local CPU only.
* **ACK** plays the local wake acknowledgement (`Config.wake_ack_text`,
  synthesised by Piper).  It must finish before the WebSocket opens, otherwise
  the ack is streamed to the cloud and interpreted as a user question.
* **CONNECTING** probes the network, opens the WebSocket and starts a dialogue
  session.  Every failure here is *soft*: the same utterance is handed to the
  local engine (:class:`OfflineEngine` callbacks) instead.
* **STREAMING** sends one 20 ms / 640-byte frame every 20 ms, whether or not
  the microphone produced audio (silence keeps the server VAD happy).
* **SPEAKING** is entered on the first TTS byte and left when the playback
  buffer drains.
* Once the session is open (``STREAMING``/``SPEAKING``) the local Vosk spotter
  is **not consulted at all**: the only way to interrupt the cloud reply is the
  server's own VAD (the user simply talks over it).  This is deliberate — a
  false local wake hit used to send ``FinishSession`` and cut a perfectly good
  cloud turn, including the wake acknowledgement being mistaken for speech.
* Typed terminal input (``AudioRouter.ask_text``) is forwarded to the cloud as
  a ``ChatTextQuery`` and the reply is played through the same duplex output,
  so ``--online`` never falls back to Qwen just because the text came from the
  keyboard.
* Ten seconds without ASR or TTS activity close the session, so an abandoned
  conversation does not burn tokens or keep the cloud slot open.

All local fallback work happens *outside* the duplex streams: ``arecord`` and
``aplay`` need the ALSA nodes for themselves.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import enum
import queue
import socket
import threading
import time
from typing import Any
from urllib.parse import urlparse

from .config import Config
from .doubao import (
    CHUNK_BYTES,
    EVENT_ASR_ENDED,
    EVENT_ASR_INFO,
    EVENT_ASR_RESPONSE,
    EVENT_CHAT_RESPONSE,
    EVENT_CHAT_TTS_TEXT,
    EVENT_SESSION_FAILED,
    EVENT_SESSION_FINISHED,
    EVENT_TTS_ENDED,
    EVENT_TTS_RESPONSE,
    EVENT_TTS_SENTENCE_END,
    EVENT_TTS_SENTENCE_START,
    DoubaoClient,
    DoubaoConfig,
    DoubaoError,
    audio_payload,
    mask_token,
)
from .duplex import AudioIOError, DuplexAudio


class State(str, enum.Enum):
    """Router states, in the order they can occur."""

    IDLE = "IDLE"
    ACK = "ACK"
    CONNECTING = "CONNECTING"
    STREAMING = "STREAMING"
    SPEAKING = "SPEAKING"
    FINISHING = "FINISHING"
    OFFLINE = "OFFLINE"
    STOPPED = "STOPPED"


def _first_text(body, keys: tuple[str, ...]) -> str:
    """Pull a string out of the several shapes the server uses for text.

    Observed payloads::

        {"text": "你好"}                        # TTSSentenceStart / simplest
        {"results": [{"text": "你好"}]}         # ASRInfo/ASRResponse/ASREnded
        {"utterances": [{"text": "你好"}]}      # older builds
        {"tts_text": "…", "extra": {...}}       # chat TTS text

    Lists and single-key wrappers are walked, so a new nesting level does not
    silently produce "".  Without this, ``ASREnded`` yielded an empty string and
    the log/``--trace`` output looked like the server heard nothing.
    """
    if isinstance(body, str):
        return body.strip()
    if isinstance(body, (list, tuple)):
        for item in body:
            text = _first_text(item, keys)
            if text:
                return text
        return ""
    if not isinstance(body, dict):
        return ""
    for key in keys:
        value = body.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    for key, value in body.items():
        if key in keys:
            continue
        if isinstance(value, (dict, list, tuple)):
            text = _first_text(value, keys)
            if text:
                return text
    return ""


def asr_text(message: dict) -> str:
    """``ASRResponse`` payload -> the recognised text (best effort)."""
    return _first_text(message.get("payload_msg"), ("text", "result_text"))


def tts_text(message: dict) -> str:
    """Answer text of a ``500``/``550``/``350``/``351`` frame.

    ``500`` (ChatTTSText) and ``550`` (ChatResponse) carry the answer itself in
    ``tts_text`` / ``content``; ``351`` (TTSSentenceEnd) repeats the finished
    sentence, while the real service leaves ``350``'s ``text`` empty.
    """
    return _first_text(message.get("payload_msg"), ("tts_text", "text", "content"))


def _merge_reply(parts: list[str], sentence: str) -> bool:
    """Append a streamed sentence, tolerating cumulative duplicates.

    The server may send the whole answer in ``ChatTTSText`` (500) and then the
    same text again split into ``TTSSentenceStart`` (350) events, so a naive
    ``"".join()`` would print the reply twice.  Overlapping prefixes/suffixes are
    collapsed into the longest version seen so far.  Returns ``True`` when the
    reply actually changed (i.e. it is worth logging).
    """
    sentence = (sentence or "").strip()
    if not sentence:
        return False
    joined = "".join(parts)
    if sentence in joined:
        return False
    if joined and joined in sentence:
        parts.clear()
        parts.append(sentence)
        return True
    parts.append(sentence)
    return True


def fold_answer_frame(parts: list[str], event: Any, message: dict[str, Any]) -> str:
    """Fold one answer frame into ``parts``; returns the sentence worth logging.

    The real ``v3/realtime/dialogue`` service streams the answer text as many
    ``ChatResponse`` (550) fragments in ``payload_msg.content`` and then repeats
    the whole sentence in ``TTSSentenceEnd`` (351) -- ``TTSSentenceStart`` (350)
    carries an empty text there.  Emulators instead put everything in
    ``ChatTTSText`` (500).  All four are de-duplicated by :func:`_merge_reply`, so
    the order (fragments then whole sentence, or the other way round) does not
    matter.  ``550`` is folded silently -- one event per fragment would flood the
    log -- while the sentence events are reported once they add new text.
    """
    if event == EVENT_CHAT_RESPONSE:
        _merge_reply(parts, tts_text(message))
        return ""
    if event in (EVENT_CHAT_TTS_TEXT, EVENT_TTS_SENTENCE_START,
                 EVENT_TTS_SENTENCE_END):
        sentence = tts_text(message)
        return sentence if _merge_reply(parts, sentence) else ""
    return ""


class AudioRouter(threading.Thread):
    """Own the microphone and decide which engine answers each wake word.

    Callbacks (all supplied by :class:`assistant.app.Assistant`):

    ``get_model()``      -> the shared Vosk model (wake spotting)
    ``ack()``            -> play the local acknowledgement, block until done
    ``offline_turn(hit)``-> run one local turn; returns the usual result dict
    ``enter_voice()``    -> suspend alarms / mark the assistant busy
    ``exit_voice()``     -> the inverse

    The router never raises into the caller: every failure is logged and, when
    ``cfg.doubao_fallback`` is true, answered locally.
    """

    def __init__(self, cfg: Config, log, doubao_cfg: DoubaoConfig, *,
                 get_model, ack, offline_turn, enter_voice=lambda: None,
                 exit_voice=lambda: None, stop_event=None) -> None:
        super().__init__(name="audio-router", daemon=True)
        self.cfg = cfg
        self.log = log
        self.dcfg = doubao_cfg
        self.get_model = get_model
        self.ack = ack
        self.offline_turn = offline_turn
        self.enter_voice = enter_voice
        self.exit_voice = exit_voice
        self._stop_ev = stop_event or threading.Event()
        self._stop_local = threading.Event()
        self._state_lock = threading.Lock()
        self._state = State.STOPPED
        self.reconnects = 0
        self.online_sessions = 0
        self.offline_sessions = 0
        self.triggers = 0
        self.interrupts = 0              # legacy: local wake interrupts (now 0)
        self.vad_interrupts = 0          # cloud VAD barge-ins (user talks over it)
        self.text_turns = 0              # typed lines answered by the cloud
        self.last_error = ""
        self._text_q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=8)
        self._probe_ok_at = 0.0
        self._probe_fail_at = 0.0
        self._audio: DuplexAudio | None = None
        self._user_paused = threading.Event()
        self._t_start = time.time()

    # --------------------------------------------------------------- helpers
    @property
    def state(self) -> State:
        with self._state_lock:
            return self._state

    def stop(self) -> None:
        self._stop_local.set()

    # ---- user gate (``/wake on|off`` and the control FIFO) -------------------
    def pause(self, reason: str = "user") -> None:
        self._user_paused.set()
        self.log.emit("wake_paused", reason=reason)

    def resume(self, reason: str = "user") -> None:
        self._user_paused.clear()
        self.log.emit("wake_resumed", reason=reason)

    @property
    def paused(self) -> bool:
        return self._user_paused.is_set()

    def stats(self) -> dict:
        """Same keys as :meth:`assistant.wake.WakeListener.stats` (subset)."""
        words = [w.phrase for w in (getattr(self.cfg, "wake_words", ()) or ())]
        return {
            "state": "paused" if self.paused else self.state.value.lower(),
            "words": words,
            "triggers": self.triggers,
            "discarded": 0,
            "online": self.online_sessions,
            "offline": self.offline_sessions,
            "reconnects": self.reconnects,
            "interrupts": self.interrupts,
            "vad_interrupts": self.vad_interrupts,
            "text_turns": self.text_turns,
            "seconds": float(getattr(self.cfg, "wake_seconds", 0.0)),
            "uptime_s": round(time.time() - self._t_start, 1),
            "last_error": self.last_error,
            "cpu_pct": 0.0,
            "cpu_s": 0.0,
            "rss_mb": 0.0,
        }

    def _stopped(self) -> bool:
        return self._stop_local.is_set() or bool(self._stop_ev.is_set())

    # --------------------------------------------------- typed terminal input
    def ask_text(self, text: str, timeout: float = 90.0) -> dict[str, Any]:
        """Answer one typed line through the cloud (``ChatTextQuery``).

        The router thread owns the sound card, so the request is queued and
        executed there: connect -> ``StartSession`` -> ``ChatTextQuery`` ->
        play ``TTSResponse`` -> ``FinishSession``.  It blocks the caller until
        the reply has been spoken (or ``timeout`` expires), so the REPL prints
        the answer in the right order.

        Returns ``{"ok": bool, "reply": str, "error": str, ...}``; ``ok=False``
        means the caller should fall back to the local engine.
        """
        if self._stopped():
            return {"ok": False, "error": "在线路由已停止", "via": "cloud"}
        job = {"text": str(text or "").strip(),
               "future": concurrent.futures.Future()}
        if not job["text"]:
            return {"ok": False, "error": "空文本", "via": "cloud"}
        try:
            self._text_q.put_nowait(job)
        except queue.Full:
            return {"ok": False, "error": "云端文本队列已满", "via": "cloud"}
        try:
            return job["future"].result(timeout=max(5.0, float(timeout)))
        except concurrent.futures.TimeoutError:
            return {"ok": False, "via": "cloud",
                    "error": f"云端文本响应超时（{timeout:.0f}s）"}

    def _take_text_job(self) -> dict[str, Any] | None:
        try:
            return self._text_q.get_nowait()
        except queue.Empty:
            return None

    def _fail_pending_text(self, reason: str) -> None:
        """Give every queued caller an answer instead of leaving it blocked."""
        while True:
            job = self._take_text_job()
            if job is None:
                return
            future = job.get("future")
            if future is not None and not future.done():
                future.set_result({"ok": False, "error": reason, "via": "cloud"})


    def _set_state(self, state: State, summary: str = "") -> None:
        with self._state_lock:
            previous, self._state = self._state, state
        if previous is not state:
            self.log.emit("doubao_state", state=state.value, previous=previous.value,
                          summary=summary or f"{previous.value} -> {state.value}")

    def _warn(self, text: str) -> None:
        print(f"  ⚠ {text}", flush=True)

    def _sleep(self, seconds: float) -> None:
        deadline = time.monotonic() + max(0.0, seconds)
        while time.monotonic() < deadline and not self._stopped():
            time.sleep(0.05)

    # ------------------------------------------------------------ main thread
    def run(self) -> None:
        self.log.emit("doubao_router_start", model=self.dcfg.model,
                      speaker=self.dcfg.speaker, idle_timeout=self.dcfg.idle_timeout,
                      app_id=mask_token(self.dcfg.app_id),
                      token=mask_token(self.dcfg.access_token),
                      summary=f"在线优先（{self.dcfg.model}），失败回退本地")
        audio: DuplexAudio | None = None
        try:
            while not self._stopped():
                if audio is None:
                    try:
                        audio = DuplexAudio(self.cfg, self.log).open_input()
                        self._audio = audio
                        self.log.emit("doubao_audio_open", device=audio.device,
                                      name=audio.device_name,
                                      summary=f"全双工 48 kHz（{audio.device_name}）")
                    except Exception as exc:                     # noqa: BLE001
                        self.last_error = str(exc)
                        self._warn(f"全双工音频不可用：{exc}；10 秒后重试")
                        self.log.emit("doubao_audio_error", error=str(exc))
                        self._fail_pending_text(f"全双工音频不可用：{exc}")
                        self._set_state(State.OFFLINE)
                        self._sleep(10.0)
                        continue

                hit = self._wait_for_wake(audio)
                if hit is None:
                    break                      # stopped
                self.triggers += 1
                self.enter_voice()
                try:
                    self._set_state(State.ACK, "本地播放唤醒应答")
                    self.ack()
                    self.log.emit("wake_detected", phrase=hit.match.phrase,
                                  alias=hit.match.alias, score=hit.match.score,
                                  heard=hit.match.heard, kind=hit.kind,
                                  summary=hit.match.phrase)
                    if self._stopped():
                        break
                    outcome = "offline"
                    reason = "no network"
                    if self._probe_network():
                        outcome, reason = self._run_online(audio, hit)
                    else:
                        self.log.emit("doubao_probe_failed",
                                      host=urlparse(self.dcfg.url).hostname or "?")
                    if outcome in ("offline", "fallback"):
                        audio = self._fallback(hit, reason)
                finally:
                    self.exit_voice()
                    if audio is not None:
                        audio.flush_input()
                if not self._stopped():
                    self._sleep(max(0.5, float(getattr(self.cfg, "wake_cooldown", 1.2))))
        finally:
            if audio is not None:
                audio.close()
            self._audio = None
            self._fail_pending_text("在线路由已停止")
            self._set_state(State.STOPPED)
            self.log.emit("doubao_router_stop", online=self.online_sessions,
                          offline=self.offline_sessions,
                          reconnects=self.reconnects)

    # -------------------------------------------------------------- wake word
    def _new_spotter(self):
        """Build a Vosk spotter for the configured wake words (or ``None``)."""
        from .wake import Spotter, WakeMatcher

        words = tuple(getattr(self.cfg, "wake_words", ()) or ())
        matcher = WakeMatcher(words, float(getattr(self.cfg, "wake_fuzzy", 0.75)))
        if not matcher.configured:
            return None, matcher
        try:
            model = self.get_model()
        except Exception as exc:                             # noqa: BLE001
            self.last_error = str(exc)
            raise
        spotter = Spotter(
            model, matcher,
            vad=bool(getattr(self.cfg, "wake_vad", True)),
            vad_rms=float(getattr(self.cfg, "wake_vad_rms", 140)),
            vad_factor=float(getattr(self.cfg, "wake_vad_factor", 3.0)),
            partial_hits=int(getattr(self.cfg, "wake_partial_hits", 2)))
        return spotter, matcher

    def _wait_for_wake(self, audio: DuplexAudio):
        """Block until a wake word is heard; ``None`` means "stop"."""
        spotter = None
        while not self._stopped():
            # Typed terminal input is answered by the cloud even while wake
            # listening is paused: the prompt must never wait for the mic.
            job = self._take_text_job()
            if job is not None:
                self._handle_text(audio, job)
                continue
            if self._user_paused.is_set():
                # Keep the device drained so a queued 100 ms block cannot be
                # decoded as a wake word the moment listening is resumed.
                audio.flush_input()
                self._set_state(State.IDLE, "唤醒已暂停")
                self._sleep(0.2)
                continue
            if spotter is None:
                try:
                    spotter, matcher = self._new_spotter()
                except Exception as exc:                     # noqa: BLE001
                    self._warn(f"唤醒词模型不可用：{exc}")
                    self.log.emit("doubao_wake_error", error=str(exc))
                    self._set_state(State.OFFLINE)
                    self._sleep_or_text(30.0)
                    continue
                if spotter is None:
                    self._warn("没有配置唤醒词（config/wake.json），在线模式无法启动")
                    self.log.emit("doubao_wake_missing",
                                  words=[w.phrase for w in matcher.words])
                    self._set_state(State.OFFLINE, "没有配置唤醒词（仅终端文本可用）")
                    self._sleep_or_text(60.0)
                    continue
                self._set_state(State.IDLE, "本地唤醒词聆听中")
                self.log.emit("doubao_listen", words=[
                    w.phrase for w in matcher.words],
                    summary=f"词={'/'.join(w.phrase for w in matcher.words)}")
            block = audio.get_wake_block(timeout=0.2)
            if block is None:
                continue
            hit = spotter.feed(block)
            if hit is not None:
                return hit
        return None

    def _sleep_or_text(self, seconds: float) -> None:
        """Sleep, but return early when a typed line is waiting."""
        deadline = time.monotonic() + max(0.0, seconds)
        while time.monotonic() < deadline and not self._stopped():
            if not self._text_q.empty():
                return
            time.sleep(0.05)

    # ---------------------------------------------------------------- network
    def _probe_network(self) -> bool:
        """Cheap TCP probe; caches success for 30 s and failure for 5 s."""
        now = time.monotonic()
        if self._probe_ok_at and now - self._probe_ok_at < 30.0:
            return True
        if self._probe_fail_at and now - self._probe_fail_at < 5.0:
            return False
        host = urlparse(self.dcfg.url).hostname or "openspeech.bytedance.com"
        try:
            with socket.create_connection((host, 443), timeout=self.cfg.doubao_probe_timeout
                                          if hasattr(self.cfg, "doubao_probe_timeout") else 3.0):
                pass
        except OSError as exc:
            self._probe_fail_at = now
            self.last_error = f"网络不通: {exc}"
            self.log.emit("doubao_probe", host=host, ok=False, error=str(exc),
                          summary=f"{host} 不通（{exc}）")
            return False
        self._probe_ok_at = now
        self.log.emit("doubao_probe", host=host, ok=True, summary=f"{host} 可达")
        return True

    # --------------------------------------------------------------- fallback
    def _fallback(self, hit, reason: str):
        """Run one local turn; returns ``None`` (the duplex audio is closed)."""
        audio, self._audio = self._audio, None
        if audio is not None:
            audio.close()
        if not bool(getattr(self.cfg, "doubao_fallback", True)):
            self._warn(f"在线语音不可用（{reason}），且 --no-doubao-fallback：本轮跳过")
            self.log.emit("doubao_fallback_disabled", reason=reason)
            return None
        self.offline_sessions += 1
        self._set_state(State.OFFLINE, f"回退本地：{reason}")
        self._warn(f"在线语音不可用（{reason}），已切换到本地引擎（Vosk + Qwen + Piper）")
        self.log.emit("doubao_fallback", reason=reason, engine="local",
                      summary=f"在线不可用（{reason}）→ 本地引擎")
        try:
            result = self.offline_turn(hit)
            ok = bool(result.get("ok")) if isinstance(result, dict) else False
            self.log.emit("doubao_fallback_done", ok=ok,
                          reply=(result or {}).get("reply", "") if isinstance(result, dict) else "")
        except Exception as exc:                             # noqa: BLE001
            self._warn(f"本地兜底失败：{exc}")
            self.log.emit("doubao_fallback_error", error=str(exc))
        return None

    # ----------------------------------------------------------------- online
    def _run_online(self, audio: DuplexAudio, hit) -> tuple[str, str]:
        """Run one cloud session; returns ``(outcome, reason)``."""
        try:
            return asyncio.run(self._online(audio, hit))
        except DoubaoError as exc:
            self.last_error = str(exc)
            self.log.emit("doubao_error", error=str(exc))
            return "fallback", str(exc)
        except Exception as exc:                             # noqa: BLE001
            self.last_error = f"{type(exc).__name__}: {exc}"
            self.log.emit("doubao_error", error=self.last_error)
            return "fallback", self.last_error

    async def _online(self, audio: DuplexAudio, hit) -> tuple[str, str]:
        client = DoubaoClient(self.dcfg, log=self.log)
        asr_line = ""
        last_sentence = ""
        tts_bytes = 0
        speaking = False
        last_activity = time.monotonic()
        started = time.monotonic()
        try:
            await client.connect()
            await client.start_session()
            audio.open_output()
            audio.flush_input()
            self.online_sessions += 1
            last_activity = time.monotonic()
            self._set_state(State.STREAMING, "在线会话已开始")
            self.log.emit("doubao_session_start", session_id=client.session_id,
                          logid=client.logid, model=self.dcfg.model,
                          speaker=self.dcfg.speaker,
                          bot_name=self.dcfg.bot_name,
                          persona_field=self.dcfg.persona_field,
                          persona_chars=self.dcfg.persona_chars,
                          summary=f"会话 {client.session_id[:8]}…（{self.dcfg.model}）")
            next_send = time.monotonic()
            while not self._stopped():
                now = time.monotonic()

                # 0) a typed line arrived: end this voice turn, the text is
                #    answered by the cloud right after (never by Qwen).
                if not self._text_q.empty():
                    self._set_state(State.FINISHING, "终端文本优先")
                    self.log.emit("doubao_text_preempt",
                                  summary="终端输入优先，结束当前语音会话")
                    await client.finish_session()
                    return "text", "typed"

                # 1) No local wake-word interrupt here, by design: while the
                #    cloud session is STREAMING/SPEAKING the only barge-in is
                #    the server's own VAD (the user talks over the reply and
                #    ASRInfo arrives).  Feeding Vosk here used to turn a false
                #    wake hit into FinishSession and cut a good cloud turn.

                # 2) one 20 ms frame per tick (silence keeps the server VAD fed)
                if now >= next_send:
                    frame = audio.get_frame()
                    await client.send_audio(frame if frame else b"\x00" * CHUNK_BYTES)
                    next_send = max(next_send + 0.020, now)

                # 3) server frame
                message = await client.poll(0.02)
                if message is not None:
                    last_activity = time.monotonic()
                    event = message.get("event")
                    pcm = audio_payload(message)
                    if pcm:
                        audio.play_pcm24k(pcm)
                        tts_bytes += len(pcm)
                        if not speaking:
                            speaking = True
                            self._set_state(State.SPEAKING, "云端语音播放中")
                        continue
                    if event == EVENT_ASR_INFO:
                        dropped = audio.clear_playback()
                        if speaking:
                            self.vad_interrupts += 1
                            self.log.emit("doubao_cloud_barge_in",
                                          dropped_kb=round(dropped / 1024.0, 1),
                                          summary=("云端 VAD：用户开口，丢弃 "
                                                   f"{dropped / 1024.0:.1f} KB 未播语音"))
                            speaking = False
                            self._set_state(State.STREAMING, "用户插话")
                        elif dropped:
                            self.log.emit("doubao_barge_in",
                                          dropped_kb=round(dropped / 1024.0, 1),
                                          summary=(f"用户开口，丢弃 "
                                                   f"{dropped / 1024.0:.1f} KB 未播语音"))
                    elif event == EVENT_ASR_RESPONSE:
                        text = asr_text(message)
                        if text and text != asr_line:
                            asr_line = text
                            if bool(getattr(self.cfg, "doubao_debug", False)):
                                self.log.emit("doubao_asr_partial", text=text)
                    elif event == EVENT_ASR_ENDED:
                        final = asr_text(message) or asr_line
                        asr_line = ""
                        self.log.emit("doubao_asr_final", text=final,
                                      summary=final or "（空识别）")
                    elif event in (EVENT_TTS_SENTENCE_START,
                                   EVENT_TTS_SENTENCE_END):
                        # 真实服务端 350 的 text 是空的，整句在 351 里；
                        # 模拟服务端反过来，两个都看，重复的不再记一条。
                        sentence = tts_text(message)
                        if sentence and sentence != last_sentence:
                            last_sentence = sentence
                            self.log.emit("doubao_tts_sentence", text=sentence,
                                          summary=sentence[:40])
                    elif event == EVENT_TTS_ENDED:
                        self.log.emit("doubao_tts_end",
                                      pcm_kb=round(tts_bytes / 1024.0, 1),
                                      summary=f"本轮语音 {tts_bytes / 1024.0:.0f} KB")
                    elif event in (EVENT_SESSION_FAILED, EVENT_SESSION_FINISHED):
                        failed = event == EVENT_SESSION_FAILED
                        self.log.emit("doubao_session_end", event=str(event),
                                      failed=failed, logid=client.logid)
                        return ("failed" if failed else "finished"), f"event {event}"

                # 4) playback drained -> back to listening
                if speaking and audio.pending_bytes() == 0:
                    speaking = False
                    self._set_state(State.STREAMING, "播放结束，继续聆听")

                # 5) close an abandoned session instead of paying for silence
                idle_for = now - last_activity
                if (not speaking and audio.pending_bytes() == 0
                        and idle_for >= self.dcfg.idle_timeout):
                    self._set_state(State.FINISHING, f"静默 {idle_for:.0f}s")
                    self.log.emit("doubao_idle_close", idle_s=round(idle_for, 1),
                                  summary=f"静默 {idle_for:.0f}s → 结束会话")
                    await client.finish_session()
                    return "idle", f"idle {idle_for:.0f}s"

                if now - started >= self.dcfg.max_session:
                    self._set_state(State.FINISHING, "会话达到上限")
                    self.log.emit("doubao_session_timeout",
                                  seconds=round(now - started, 1))
                    await client.finish_session()
                    return "max_session", f"{now - started:.0f}s"
            return "stopped", "stop"
        except DoubaoError as exc:
            self.last_error = str(exc)
            self.log.emit("doubao_error", error=str(exc), logid=client.logid)
            self._warn(f"在线会话失败：{exc}")
            return "fallback", str(exc)
        except Exception as exc:                             # noqa: BLE001
            self.last_error = f"{type(exc).__name__}: {exc}"
            self.log.emit("doubao_error", error=self.last_error, logid=client.logid)
            self._warn(f"在线会话异常：{self.last_error}")
            return "fallback", self.last_error
        finally:
            audio.clear_playback()
            audio.close_output()          # give the playback node back to aplay
            await client.close()

    # ------------------------------------------------------ typed text -> cloud
    def _handle_text(self, audio: DuplexAudio, job: dict[str, Any]) -> None:
        """Run one queued :meth:`ask_text` job on the router thread."""
        future = job.get("future")
        text = str(job.get("text") or "").strip()
        audio.flush_input()
        self.enter_voice()
        try:
            result = asyncio.run(self._text_online(audio, text))
        except DoubaoError as exc:
            self.last_error = str(exc)
            self.log.emit("doubao_error", error=str(exc), source="text")
            self._warn(f"云端文本失败：{exc}")
            result = {"ok": False, "error": str(exc), "via": "cloud"}
        except Exception as exc:                             # noqa: BLE001
            self.last_error = f"{type(exc).__name__}: {exc}"
            self.log.emit("doubao_error", error=self.last_error, source="text")
            self._warn(f"云端文本异常：{self.last_error}")
            result = {"ok": False, "error": self.last_error, "via": "cloud"}
        finally:
            self.exit_voice()
            audio.flush_input()
            self._set_state(State.IDLE, "终端文本结束")
        if future is not None and not future.done():
            future.set_result(result)

    async def _text_online(self, audio: DuplexAudio, text: str) -> dict[str, Any]:
        """``ChatTextQuery`` -> ``TTSResponse``; plays the answer inside."""
        client = DoubaoClient(self.dcfg, log=self.log)
        replies: list[str] = []
        tts_bytes = 0
        speaking = False
        started = time.monotonic()
        timeout = max(10.0, min(float(self.dcfg.max_session), 60.0))
        try:
            self._set_state(State.CONNECTING, "终端文本：连接云端")
            await client.connect()
            await client.start_session()
            audio.open_output()
            self.online_sessions += 1
            self.text_turns += 1
            self.log.emit("doubao_text_query", text=text,
                          session_id=client.session_id, logid=client.logid,
                          model=self.dcfg.model, speaker=self.dcfg.speaker,
                          bot_name=self.dcfg.bot_name,
                          persona_field=self.dcfg.persona_field,
                          persona_chars=self.dcfg.persona_chars,
                          summary=f"终端文本 → 云端：{text[:30]}")
            self._set_state(State.STREAMING, "终端文本：等待云端回答")
            await client.chat_text_query(text)
            while not self._stopped():
                message = await client.poll(0.1)
                if message is None:
                    if time.monotonic() - started >= timeout:
                        raise DoubaoError(f"云端文本回答超时（{timeout:.0f}s）")
                    continue
                pcm = audio_payload(message)
                if pcm:
                    audio.play_pcm24k(pcm)
                    tts_bytes += len(pcm)
                    if not speaking:
                        speaking = True
                        self._set_state(State.SPEAKING, "云端语音播放中")
                    continue
                event = message.get("event")
                logged = fold_answer_frame(replies, event, message)
                if logged:
                    self.log.emit("doubao_tts_sentence", text=logged,
                                  summary=logged[:40])
                elif event == EVENT_TTS_ENDED:
                    self.log.emit("doubao_tts_end",
                                  pcm_kb=round(tts_bytes / 1024.0, 1),
                                  summary=f"本轮语音 {tts_bytes / 1024.0:.0f} KB")
                    break
                elif event == EVENT_SESSION_FAILED:
                    raise DoubaoError("云端会话失败（SessionFailed）")
                elif event == EVENT_SESSION_FINISHED:
                    break
            if speaking and tts_bytes:
                audio.wait_idle(timeout=30.0)
            reply = "".join(replies).strip()
            ok = bool(reply) or tts_bytes > 0
            result: dict[str, Any] = {
                "ok": ok, "via": "cloud", "reply": reply,
                "pcm_kb": round(tts_bytes / 1024.0, 1),
                "session_id": client.session_id, "logid": client.logid,
            }
            if not ok:
                result["error"] = "云端没有返回文本或语音"
            self.log.emit("doubao_text_reply", text=reply,
                          pcm_kb=result["pcm_kb"], logid=client.logid,
                          summary=reply[:40] or "（空回答）")
            return result
        finally:
            audio.close_output()
            try:
                await client.finish_session()
            except Exception:                                # noqa: BLE001
                pass
            await client.close()
