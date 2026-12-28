"""Piper text-to-speech, kept warm inside its own process.

Why a process and not a thread?
-------------------------------
* ``PiperVoice.load`` costs ~8 s on a Pi 4 and onnxruntime runs inference on its
  own thread pool -- both are GIL-hungry, and neither should be able to delay
  the sensor loop or the chat loop.
* A long-lived worker means the model is loaded **once**; every later utterance
  costs only ~0.3-0.6x realtime (measured on this Pi: 4.0 s of speech in 2.2 s).

The main process only ever puts ``(id, text, kind)`` on a queue and reads WAV
paths back, so ``speak()`` never blocks its caller.
"""

from __future__ import annotations

import multiprocessing as mp
import os
import queue
import threading
import time
import wave
from pathlib import Path
from typing import Callable, Optional

from .config import Config
from .events import EventLog
from .textnorm import normalize_for_speech


def tts_worker_main(cfg: Config, task_q, res_q, hi_q=None) -> None:  # pragma: no cover
    """Child process entry point: load Piper once, then synthesise on demand.

    ``hi_q`` carries alarms: it is drained before ``task_q`` so an alarm never
    waits behind a chat reply that is merely queued.
    """
    # Must happen *before* onnxruntime is imported: it reads these on first use.
    if cfg.tts_threads > 0:
        os.environ.setdefault("OMP_NUM_THREADS", str(cfg.tts_threads))
        os.environ.setdefault("ORT_NUM_THREADS", str(cfg.tts_threads))
        os.environ.setdefault("OPENBLAS_NUM_THREADS", str(cfg.tts_threads))
    try:
        from piper import PiperVoice
        from piper.config import SynthesisConfig
    except Exception as exc:                                  # noqa: BLE001
        res_q.put({"type": "fatal", "error": f"piper import failed: {exc}"})
        return

    t0 = time.perf_counter()
    try:
        voice = PiperVoice.load(str(cfg.voice_model),
                               config_path=str(cfg.voice_config))
    except Exception as exc:                                  # noqa: BLE001
        res_q.put({"type": "fatal", "error": f"voice load failed: {exc}"})
        return
    syn_cfg = SynthesisConfig(speaker_id=cfg.speaker,
                              length_scale=cfg.length_scale,
                              noise_scale=cfg.noise_scale,
                              normalize_audio=True,
                              volume=cfg.tts_volume)
    res_q.put({"type": "ready", "pid": os.getpid(),
               "load_s": round(time.perf_counter() - t0, 2),
               "sample_rate": getattr(voice.config, "sample_rate", 0)})

    while True:
        task = None
        if hi_q is not None:
            try:
                task = hi_q.get_nowait()
            except queue.Empty:
                task = None
        if task is None:
            try:
                task = task_q.get(timeout=0.2)
            except queue.Empty:
                continue
        if task is None:                                      # shutdown sentinel
            break
        sid, text, kind = task
        out = Path(cfg.tts_out_dir) / f"{kind}-{sid:05d}.wav"
        try:
            t1 = time.perf_counter()
            with wave.open(str(out), "wb") as wf:
                voice.synthesize_wav(text, wf, syn_config=syn_cfg)
            ms = (time.perf_counter() - t1) * 1000.0
            with wave.open(str(out), "rb") as wf:
                duration = wf.getnframes() / float(wf.getframerate() or 1)
            res_q.put({"type": "done", "id": sid, "kind": kind, "text": text,
                       "wav": str(out), "tts_ms": round(ms, 1),
                       "audio_s": round(duration, 2), "pid": os.getpid()})
        except Exception as exc:                              # noqa: BLE001
            res_q.put({"type": "error", "id": sid, "kind": kind, "text": text,
                       "error": str(exc)})
    res_q.put({"type": "stopped", "pid": os.getpid()})


class TTSWorker:
    """Parent-side handle: spawn the worker, feed it text, receive WAVs."""

    def __init__(self, cfg: Config, log: EventLog,
                 on_ready: Callable[[int, str, str, Path, float, float], None]) -> None:
        self.cfg = cfg
        self.log = log
        self.on_ready = on_ready
        self._ctx = mp.get_context("fork" if "fork" in mp.get_all_start_methods()
                                   else "spawn")
        self._task_q = self._ctx.Queue(maxsize=32)       # chat / normal speech
        self._hi_q = self._ctx.Queue(maxsize=16)         # alarms: drained first
        self._res_q = self._ctx.Queue(maxsize=64)
        self._proc: Optional[mp.process.BaseProcess] = None
        self._sid = 0
        self._dropped = 0
        self._stop = False
        self._reader = None
        # Alarm utterances can be cancelled when the condition clears: queued
        # ones are drained from _hi_q, in-flight ones are remembered here and
        # dropped when the worker returns their WAV.
        self._pending_alert: set[int] = set()
        self._cancelled: set[int] = set()
        # Queued or being-synthesised utterances.  Used by the wake listener to
        # avoid reopening the microphone while the assistant is about to speak.
        self._inflight: set[int] = set()
        self._state_lock = threading.Lock()
        self.ready = False
        self.load_s = 0.0
        self.synthesised = 0
        self.errors = 0
        self.last_error = ""

    # ------------------------------------------------------------------ api
    def start(self) -> None:
        self._proc = self._ctx.Process(target=tts_worker_main,
                                       args=(self.cfg, self._task_q, self._res_q,
                                             self._hi_q),
                                       name="piper-tts", daemon=True)
        self._proc.start()
        model = Path(self.cfg.voice_model).name if self.cfg.voice_model else "?"
        self.log.emit("tts_spawn", pid=self._proc.pid, model=model,
                      summary=f"(pid {self._proc.pid}, 正在加载 {model})")
        self._reader = threading.Thread(target=self._read_loop,
                                        name="tts-reader", daemon=True)
        self._reader.start()

    def wait_ready(self, timeout: float) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline and not self.ready:
            if self._proc is not None and not self._proc.is_alive():
                return False
            time.sleep(0.05)
        return self.ready

    def speak(self, text: str, kind: str = "chat") -> int:
        """Queue text for synthesis. Never blocks; returns the utterance id."""
        raw = (text or "").strip()
        # Sanitise here, not in each caller: alarms and wake prompts go through
        # exactly the same path as LLM replies.
        text = normalize_for_speech(raw, max_chars=self.cfg.tts_max_chars)
        self._sid += 1
        sid = self._sid
        if not text:
            if raw:
                self.log.emit("speak_dropped", speak_kind=kind, text=raw,
                              id=sid, reason="empty after normalisation")
            return sid
        if text != raw:
            self.log.emit("tts_normalize", speak_kind=kind, id=sid,
                          text=text, raw_text=raw,
                          summary=f"(#{sid} 清洗 {len(raw)}→{len(text)} 字)")
        q = self._hi_q if kind == "alert" else self._task_q
        try:
            q.put_nowait((sid, text, kind))
            with self._state_lock:
                self._inflight.add(sid)
                if kind == "alert":
                    self._pending_alert.add(sid)
            self.log.emit("speak_request", speak_kind=kind, text=text, id=sid,
                          raw_text=raw if text != raw else None,
                          summary=f"(#{sid})")
        except queue.Full:
            self._dropped += 1
            self.log.emit("speak_dropped", speak_kind=kind, text=text, id=sid,
                          reason="tts queue full")
        return sid

    def drop_pending(self, kinds: tuple[str, ...] = ("chat",)) -> int:
        """Discard queued (not yet synthesised) utterances of ``kinds``.

        Used when an alarm starts: the chat text still waiting in the queue is
        pointless now, and dropping it lets the alarm be synthesised sooner.
        """
        removed = 0
        keep: list[tuple] = []
        while True:
            try:
                task = self._task_q.get_nowait()
            except queue.Empty:
                break
            if task is None:
                keep.append(task)                     # never lose the sentinel
                continue
            if task[2] in kinds:
                removed += 1
                with self._state_lock:
                    self._inflight.discard(int(task[0]))
                self.log.emit("speak_dropped", speak_kind=task[2], text=task[1],
                              id=task[0], reason="alarm in progress")
            else:
                keep.append(task)
        for task in keep:
            try:
                self._task_q.put_nowait(task)
            except queue.Full:                        # pragma: no cover
                pass
        return removed

    def cancel_pending(self, kinds: tuple[str, ...] = ("alert",)) -> int:
        """Drop alarm speech that is queued *or already being synthesised*.

        ``alert_clear`` calls this: without it a long alarm sentence can finish
        synthesis after the sensor is back to normal and still be played.
        """
        if "alert" not in kinds:
            return 0
        with self._state_lock:
            pending = set(self._pending_alert)
            self._cancelled.update(pending)
            self._pending_alert.clear()
            self._inflight.difference_update(pending)
        # Drain the high-priority queue; keep the shutdown sentinel in place.
        keep: list[tuple] = []
        drained: set[int] = set()
        queued = 0
        while True:
            try:
                task = self._hi_q.get_nowait()
            except queue.Empty:
                break
            if task is None:
                keep.append(task)
            else:
                queued += 1
                drained.add(int(task[0]))
                self.log.emit("speak_dropped", speak_kind=task[2], text=task[1],
                              id=task[0], reason="alarm cleared")
        for task in keep:
            try:
                self._hi_q.put_nowait(task)
            except queue.Full:                            # pragma: no cover
                pass
        with self._state_lock:
            # Drained tasks will never produce a "done" message, so they do not
            # need to stay in the cancellation set.
            self._cancelled.difference_update(drained)
            self._inflight.difference_update(drained)
        self._dropped += queued
        if pending or queued:
            self.log.emit("tts_cancelled", speak_kind="alert",
                          pending=len(pending), queued=queued,
                          reason="alarm cleared")
        return len(pending)

    def stop(self, timeout: float = 5.0) -> None:
        self._stop = True
        for q in (self._task_q, self._hi_q):
            try:
                q.put_nowait(None)
            except Exception:                                 # noqa: BLE001
                pass
        if self._proc is not None:
            self._proc.join(timeout=timeout)
            if self._proc.is_alive():
                self._proc.terminate()
                self._proc.join(timeout=2.0)

    # ---------------------------------------------------------------- inner
    def _read_loop(self) -> None:                             # pragma: no cover
        while not self._stop:
            try:
                msg = self._res_q.get(timeout=0.2)
            except queue.Empty:
                if self._proc is not None and self.ready and not self._proc.is_alive():
                    self.last_error = "worker process exited"
                    self.ready = False
                    self.log.emit("tts_error", error=self.last_error)
                continue
            kind = msg.get("type")
            if kind == "ready":
                self.ready = True
                self.load_s = float(msg.get("load_s") or 0.0)
                self.log.emit("tts_ready", pid=msg.get("pid"), load_s=self.load_s,
                              sample_rate=msg.get("sample_rate"),
                              summary=f"(加载 {self.load_s}s, pid {msg.get('pid')})")
            elif kind == "done":
                sid = int(msg["id"])
                skind = str(msg["kind"])
                with self._state_lock:
                    self._inflight.discard(sid)
                cancelled = False
                if skind == "alert":
                    with self._state_lock:
                        self._pending_alert.discard(sid)
                        cancelled = sid in self._cancelled
                        self._cancelled.discard(sid)
                self.synthesised += 1
                if cancelled:
                    # The sensor recovered while Piper was still working on this
                    # sentence -- do not let a stale alarm reach the speaker.
                    self._dropped += 1
                    self.log.emit("speak_dropped", speak_kind=skind,
                                  text=str(msg.get("text", "")), id=sid,
                                  reason="alarm cleared")
                    continue
                self.on_ready(sid, skind, str(msg["text"]),
                              Path(msg["wav"]), float(msg["tts_ms"]),
                              float(msg.get("audio_s") or 0.0))
            elif kind in ("error", "fatal"):
                self.errors += 1
                self.last_error = str(msg.get("error"))
                with self._state_lock:
                    self._inflight.discard(int(msg.get("id") or -1))
                self.log.emit("tts_error", error=self.last_error,
                              text=msg.get("text", ""))

    @property
    def pending(self) -> int:
        """Utterances queued or being synthesised (0 = the pipeline is idle)."""
        with self._state_lock:
            return len(self._inflight)

    def stats(self) -> dict:
        return {"pid": getattr(self._proc, "pid", None),
                "ready": self.ready,
                "load_s": self.load_s,
                "synthesised": self.synthesised,
                "errors": self.errors,
                "dropped": self._dropped,
                "pending": self.pending,
                "last_error": self.last_error}
