"""Barge-in: keep listening **while the assistant is speaking**.

A Raspberry Pi with an I2S microphone next to a speaker has no echo
cancellation, so this watcher is deliberately hard to trigger with the
assistant's own voice:

* only a few short stop phrases are matched, and **exactly** (no fuzzy
  windows -- a fuzzy match on a two-character verb misfires constantly);
* the energy gate is much higher than the wake-word gate (``barge_rms``):
  a close-talking user is louder than the speaker echo at the microphone;
* the microphone is held **only while playback is active**, so the wake
  listener and the conversation recorder keep their existing exclusive
  access (they are paused by ``Assistant._audio_busy`` anyway).

When a phrase is heard the watcher calls ``on_barge`` on its own thread; the
caller stops playback (``aplay`` is killed), drops the queued TTS text and
cancels the LLM stream.  ``BargeWatcher.release()`` closes ``arecord``
synchronously and waits for the process to disappear, which is what
``Assistant._wait_speech()`` needs before a recorder may open the device.

``barge_level`` events log the peak RMS seen while speaking: the only reliable
way to tune ``barge_rms`` for a given speaker volume and microphone gain.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Callable

from .config import Config
from .wake import SPOT_RATE, FileSource, MicSource, Spotter, WakeMatcher, parse_wake_words


class BargeWatcher(threading.Thread):
    """Owns the microphone while the assistant talks; fires on a stop phrase."""

    def __init__(self, cfg: Config, log, get_model: Callable[[], object],
                 on_barge: Callable[[object], dict],
                 is_playing: Callable[[], bool]) -> None:
        super().__init__(name="barge-watcher", daemon=True)
        self.cfg = cfg
        self.log = log
        self._get_model = get_model
        self._on_barge = on_barge
        self._playing = is_playing
        self._halt = threading.Event()
        self._lock = threading.Lock()

        words = [w.strip() for w in str(cfg.barge_words or "").replace("，", ",").split(",")
                 if w.strip()]
        self.words = parse_wake_words(words)
        # Exact matching only: "停下" must appear verbatim in what Vosk heard.
        self.matcher = WakeMatcher(self.words, 1.0)
        self.enabled = bool(cfg.barge_in and self.matcher.configured)

        self._src: MicSource | None = None
        self._device = ""
        self._spot: Spotter | None = None
        self._spot_fails = 0
        self._closed_ev = threading.Event()
        self._closed_ev.set()
        self._last_active = 0.0
        self._level_t = 0.0
        self._peak_sent = 0.0

        self.listening = False
        self.barges = 0
        self.errors = 0
        self.last_heard = ""
        self.last_phrase = ""
        self.last_kind = ""
        self.last_rms = 0.0
        self.peak_rms = 0.0
        self.error = ""

    # ---------------------------------------------------------------- public
    @property
    def active(self) -> bool:
        """True while a barge-in listener should hold the microphone."""
        if not self.enabled or self._halt.is_set():
            return False
        try:
            playing = bool(self._playing())
        except Exception:                                     # noqa: BLE001
            playing = False
        now = time.time()
        if playing:
            self._last_active = now
        # Keep arecord open across the tiny gap between two sentences instead
        # of closing and reopening it (0.3-0.5 s of lost barge window each time).
        return playing or (now - self._last_active) < max(0.0, self.cfg.barge_linger)

    def release(self, timeout: float = 1.0) -> None:
        """Close the microphone now and wait until ``arecord`` is gone."""
        self._last_active = 0.0
        self._close()
        self._closed_ev.wait(timeout)

    def shutdown(self, timeout: float = 2.0) -> None:
        self._halt.set()
        self._close()
        self.join(timeout=timeout)

    def stats(self) -> dict:
        return {"enabled": self.enabled,
                "listening": self.listening,
                "words": [w.phrase for w in self.words],
                "barges": self.barges,
                "errors": self.errors,
                "last_heard": self.last_heard,
                "last_phrase": self.last_phrase,
                "last_rms": round(self.last_rms, 1),
                "peak_rms": round(self.peak_rms, 1),
                "vad_rms": self.cfg.barge_rms,
                "vad_factor": self.cfg.barge_factor,
                "device": getattr(self._src, "device", "") if self._src else "",
                "error": self.error}

    # ------------------------------------------------------------------ loop
    def run(self) -> None:                                    # noqa: D102
        if self.enabled:
            # Build + prime the recognizer right away instead of during the
            # first reply: Kaldi's first real decode costs ~2 s on a Pi 4, and
            # that is exactly the window a barge-in must not lose.
            self._ensure_spot()
        while not self._halt.is_set():
            if not self.active:
                self._close()
                self._halt.wait(0.05)
                continue
            if not self._ensure_spot():
                self._halt.wait(1.0)
                continue
            if self._src is None and not self._open():
                self._halt.wait(0.5)
                continue
            src = self._src
            data = src.read(timeout=0.2) if src is not None else None
            if data is None:
                continue
            if data == b"":
                self.error = getattr(src, "error", "") or "麦克风流结束"
                self._close()
                self._halt.wait(0.5)
                continue
            spot = self._spot
            if spot is None:
                continue
            hit = spot.feed(data)
            self.last_rms = spot.last_rms
            if spot.last_rms > self.peak_rms:
                self.peak_rms = spot.last_rms
            self._log_level()
            if hit is not None:
                self._on_hit(hit)

    # ------------------------------------------------------------------ inner
    def _ensure_spot(self) -> bool:
        """Build the recognizer once and keep it warm between utterances."""
        if self._spot is not None:
            return True
        if self._spot_fails >= 3:
            # Do not retry (and re-log) on every loop while playback runs:
            # a missing Vosk model is not going to appear mid-reply.
            return False
        try:
            model = self._get_model()
        except Exception as exc:                              # noqa: BLE001
            self._spot_fails += 1
            self.errors += 1
            self.error = f"ASR 模型不可用: {exc}"
            self.log.emit("barge_error", error=self.error[:300],
                          attempt=self._spot_fails,
                          summary="打断不可用（ASR 模型加载失败）")
            return False
        spot = Spotter(model, self.matcher, vad=True,
                       vad_rms=self.cfg.barge_rms,
                       vad_factor=self.cfg.barge_factor,
                       partial_hits=self.cfg.barge_partial_hits)
        warm_s = spot.warm()
        prime_s = self._prime(spot)
        self._spot = spot
        self.log.emit("barge_spotter", words=[w.phrase for w in self.words],
                      vad_rms=self.cfg.barge_rms,
                      vad_factor=self.cfg.barge_factor,
                      warm_ms=round(warm_s * 1000, 1),
                      prime_ms=round(prime_s * 1000, 1),
                      summary=f"(词={'/'.join(w.phrase for w in self.words)})")
        return True

    def _prime(self, spot: Spotter, seconds: float = 1.0) -> float:
        """Pay Kaldi's *first real* decode cost during startup, not mid-reply.

        ``Spotter.warm()`` feeds digital silence, which a Kaldi recognizer can
        satisfy without initialising the parts that real audio touches; the
        first utterance after that still cost ~2 s here.  Feeding one second of
        loud noise (over the energy gate, so it is really decoded) pays it now.
        The hit, if any, is discarded and the counters are reset afterwards.
        """
        import array
        import random
        t0 = time.perf_counter()
        block = 1600                                  # 100 ms at 16 kHz
        for _ in range(max(1, int(SPOT_RATE * seconds / block))):
            noise = array.array("h", [int(random.uniform(-715.0, 715.0))
                                      for _ in range(block)])
            spot.feed(noise.tobytes())
        spot.warm()                                   # reset counters / decoder
        return time.perf_counter() - t0

    def _open(self) -> bool:
        from .mic import MicUnavailable, pick_capture_device

        if self._spot is None:
            return False
        # Reset the recognizer between utterances: whatever it heard while the
        # last reply was playing must not leak into this one.  ``warm()`` is
        # cheap now (the Kaldi decoder is already initialised) and clears every
        # counter, so the per-utterance barge statistics stay honest.
        self._spot.warm()
        # ``--barge-source file:X.wav`` replays a recording instead of the mic:
        # same decoding/player path as a real barge, but repeatable for demos
        # and for the acceptance test on a board whose mic is not wired.
        spec = str(getattr(self.cfg, "barge_source", "") or "").strip()
        if spec.startswith("file:"):
            src = FileSource(spec[5:].strip(),
                             speed=getattr(self.cfg, "barge_source_speed", 1.0) or 1.0)
            device = f"file:{Path(spec[5:].strip()).name}"
        else:
            try:
                device = pick_capture_device(self.cfg)
            except MicUnavailable as exc:
                self.error = str(exc)
                self.errors += 1
                self.log.emit("barge_error", error=self.error[:300])
                return False
            src = MicSource(device, gain=self.cfg.mic_gain,
                            settle_ms=float(getattr(self.cfg, "mic_settle_ms", 0.0)))
        if not src.open():
            self.error = getattr(src, "error", "") or "无法打开麦克风"
            src.close()
            self.errors += 1
            self.log.emit("barge_error", error=self.error[:300])
            return False
        with self._lock:
            self._src = src
            self._device = device
            self._closed_ev.clear()
        self.listening = True
        self.peak_rms = 0.0
        self._peak_sent = 0.0
        self._level_t = 0.0
        self.log.emit("barge_listening", device=device,
                      format=getattr(src, "format", ""), kind=src.kind,
                      words=[w.phrase for w in self.words],
                      vad_rms=self.cfg.barge_rms,
                      vad_factor=self.cfg.barge_factor,
                      partial_hits=self.cfg.barge_partial_hits)
        return True

    def _close(self) -> None:
        with self._lock:
            src, self._src = self._src, None
        self.listening = False
        if src is not None:
            try:
                src.close()
            except Exception as exc:                          # noqa: BLE001
                self.log.emit("barge_source_error", error=str(exc)[:200])
            if getattr(src, "error", ""):
                self.log.emit("barge_source_error", error=str(src.error)[:200])
            self.log.emit("barge_stopped", device=getattr(self, "_device", ""),
                          peak_rms=round(self.peak_rms, 1),
                          summary="(麦克风已释放)")
        self._closed_ev.set()

    def _on_hit(self, hit) -> None:
        """A stop phrase was heard: hand it to the assistant and stop listening."""
        m = hit.match
        self.barges += 1
        self.last_heard = m.heard
        self.last_phrase = m.phrase
        self.last_kind = hit.kind
        self.log.emit("barge_heard", phrase=m.phrase, heard=m.heard,
                      kind=hit.kind, at_s=round(hit.at_s, 2),
                      rms=round(self.last_rms, 1),
                      peak_rms=round(self.peak_rms, 1), barges=self.barges,
                      summary=f"{m.phrase!r} ({hit.kind})")
        t0 = time.perf_counter()
        result: dict = {}
        try:
            result = self._on_barge(hit) or {}
        except Exception as exc:                              # noqa: BLE001
            self.errors += 1
            self.log.emit("barge_error", error=str(exc)[:300])
        ms = (time.perf_counter() - t0) * 1000.0
        self.log.emit("barge_done", ok=bool(result.get("ok")),
                      ms=round(ms, 1), stopped_s=result.get("stopped_s"),
                      cancelled=bool(result.get("cancelled")),
                      heard=m.heard, peak_rms=round(self.peak_rms, 1),
                      summary=f"(打断耗时 {ms:.0f}ms)")
        self._close()
        if self.cfg.barge_gap > 0:
            self._halt.wait(self.cfg.barge_gap)

    def _log_level(self) -> None:
        """Log the loudest echo once per utterance, to calibrate ``barge_rms``."""
        if self._peak_sent >= self.cfg.barge_rms * 0.6:
            return
        now = time.perf_counter()
        if self._level_t and now - self._level_t < 1.0:
            return
        self._level_t = now
        self._peak_sent = self.peak_rms
        self.log.emit("barge_level", rms=round(self.last_rms, 1),
                      peak_rms=round(self.peak_rms, 1),
                      vad=self._spot.last_vad if self._spot is not None else "")



