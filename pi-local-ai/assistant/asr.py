"""Offline speech recognition with Vosk (small Chinese model).

The microphone records 48 kHz / 2ch / S32_LE (INMP441 only drives the left
channel).  Vosk expects 16 kHz mono int16, so this module reads any PCM WAV,
takes the left channel, low-pass filters and resamples it to 16 kHz, then feeds
it to ``vosk.KaldiRecognizer``.  No network is used at runtime.
"""

from __future__ import annotations

import json
import threading
import time
import wave
from pathlib import Path

import numpy as np

from .config import Config


class ASRUnavailable(RuntimeError):
    """Vosk/model missing -- message tells the user how to install it."""


def _read_wav_mono(path: str | Path) -> tuple[np.ndarray, int]:
    """Read a PCM WAV and return (float32 mono in [-1, 1], sample_rate).

    For stereo input the **left** channel is used: the INMP441 only drives the
    left slot when L/R is tied to GND, and the right channel is digital silence.
    """
    with wave.open(str(path), "rb") as wf:
        channels = wf.getnchannels()
        width = wf.getsampwidth()
        rate = wf.getframerate()
        raw = wf.readframes(wf.getnframes())
    if width == 1:
        data = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    elif width == 2:
        data = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    elif width == 3:
        b = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3).astype(np.int32)
        vals = b[:, 0] | (b[:, 1] << 8) | (b[:, 2] << 16)
        vals = np.where(vals & 0x800000, vals - 0x1000000, vals)
        data = vals.astype(np.float32) / 8388608.0
    elif width == 4:
        data = np.frombuffer(raw, dtype="<i4").astype(np.float32) / 2147483648.0
    else:                                                      # pragma: no cover
        raise ASRUnavailable(f"不支持的 WAV 位宽: {width * 8} bit")
    if channels > 1:
        data = data.reshape(-1, channels)[:, 0]
    return data, rate


def _resample(x: np.ndarray, src: int, dst: int = 16000) -> np.ndarray:
    """Low-pass + linear resample; good enough for 16 kHz speech features."""
    if src == dst or len(x) == 0:
        return x.astype(np.float32)
    if dst < src:
        cutoff = 0.45 * dst / src
        taps = 63
        n = np.arange(taps) - (taps - 1) / 2.0
        h = np.sinc(2.0 * cutoff * n) * np.hamming(taps)
        h /= h.sum()
        x = np.convolve(x, h, mode="same").astype(np.float32)
    n_out = max(1, int(round(len(x) * dst / src)))
    xp = np.linspace(0.0, len(x) - 1, n_out, dtype=np.float64)
    return np.interp(xp, np.arange(len(x), dtype=np.float64), x).astype(np.float32)


class VoskASR:
    """Lazy-loaded Vosk recognizer shared by /voice and the self-test."""

    REQUIRED = ("am/final.mdl", "conf/model.conf", "graph/HCLr.fst",
                "ivector/final.ie")

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.model = None
        self._vosk = None
        self._rec = None
        self._rec_lock = threading.Lock()
        self.load_s = 0.0
        self.warm_s = 0.0
        self.transcribes = 0
        self.last_error = ""

    @property
    def model_path(self) -> Path:
        assert self.cfg.asr_model is not None
        return Path(self.cfg.asr_model)

    def missing_files(self) -> list[str]:
        root = self.model_path
        return [name for name in self.REQUIRED if not (root / name).exists()]

    def load(self) -> None:
        if self.model is not None:
            return
        missing = self.missing_files()
        if missing:
            raise ASRUnavailable(
                f"Vosk 模型不完整: {self.model_path} 缺少 {', '.join(missing)}；"
                "请运行 ./tools/install.sh（会下载 vosk-model-small-cn-0.22）")
        try:
            import vosk
        except Exception as exc:                               # noqa: BLE001
            raise ASRUnavailable(
                f"未安装 vosk（{exc}）；请运行 ./.venv/bin/pip install vosk") from exc
        vosk.SetLogLevel(-1)
        t0 = time.perf_counter()
        try:
            self.model = vosk.Model(str(self.model_path))
        except Exception as exc:                               # noqa: BLE001
            raise ASRUnavailable(f"Vosk 模型加载失败: {exc}") from exc
        self._vosk = vosk
        self.load_s = round(time.perf_counter() - t0, 2)
        # Give ALSA/arecord and the wake listener a short settle window before
        # the first Kaldi decode.  This is deliberately tiny (0.15 s) and only
        # runs once per recognizer initialization.
        time.sleep(0.15)
        # First real decode on a fresh recognizer costs ~2 s on a Pi 4 while
        # Kaldi initialises its decoder.  Warming with silence + FinalResult
        # (and reusing the recognizer afterwards) cuts that to ~1 s, and later
        # utterances to ~0.3 s.
        t1 = time.perf_counter()
        self._recognizer()
        self.warm_s = round(time.perf_counter() - t1, 2)

    def _recognizer(self):
        if self._rec is not None:
            return self._rec
        assert self._vosk is not None and self.model is not None
        rec = self._vosk.KaldiRecognizer(self.model, 16000)
        rec.SetWords(True)
        rec.AcceptWaveform(b"\x00" * 16000)      # 0.5 s of silence
        rec.FinalResult()
        rec.Reset()
        self._rec = rec
        return rec

    def transcribe(self, wav_path: str | Path) -> dict:
        """WAV -> recognized Chinese text (plus confidence / timing)."""
        self.load()
        assert self._vosk is not None
        t0 = time.perf_counter()
        audio, rate = _read_wav_mono(wav_path)
        audio = _resample(audio, rate, 16000)
        pcm = (np.clip(audio, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
        with self._rec_lock:
            rec = self._recognizer()
            rec.Reset()
            # Feed in small blocks (same shape as a streaming microphone).
            try:
                for i in range(0, len(pcm), 8000):
                    rec.AcceptWaveform(pcm[i:i + 8000])
                result = json.loads(rec.FinalResult() or "{}")
            finally:
                rec.Reset()
        raw_text = str(result.get("text", "")).strip()
        text = "".join(raw_text.split())
        words = result.get("result") or []
        conf = (sum(float(w.get("conf", 0.0)) for w in words) / len(words)
                if words else 0.0)
        self.transcribes += 1
        return {
            "text": text,
            "raw_text": raw_text,
            "confidence": round(conf, 3),
            "words": len(words),
            "audio_s": round(len(audio) / 16000.0, 2),
            "source_rate": rate,
            "asr_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            "load_s": self.load_s,
            "warm_s": self.warm_s,
            "model": str(self.model_path),
        }

    def stats(self) -> dict:
        return {"model": str(self.model_path), "loaded": self.model is not None,
                "load_s": self.load_s, "warm_s": self.warm_s,
                "transcribes": self.transcribes,
                "last_error": self.last_error}


class StreamASR:
    """Streaming (incremental) Vosk decoding while the recording is running.

    ``/voice`` and ``record_utterance`` used to write a whole WAV and then decode
    it in one go -- a second full pass over the audio *after* the user stopped
    talking (0.3-1.1 s on a Pi 4, ~2 s the first time).  Here every 100 ms block
    is fed to the same :class:`VoskASR` recognizer as it arrives, so when the VAD
    decides "the sentence is over" the text is already decoded: only the last
    block is still in flight.

    The recognizer is shared with ``VoskASR`` (one model in RAM) and guarded by
    the same lock, so a concurrent ``/voice`` transcribe cannot corrupt it.
    """

    def __init__(self, asr: VoskASR) -> None:
        self.asr = asr
        self._rec = None
        self.parts: list[str] = []           # finished segments
        self.partial = ""                    # current, not yet final segment
        self.blocks = 0
        self.audio_s = 0.0
        self.feed_ms = 0.0
        self.last_error = ""

    # ------------------------------------------------------------------ api
    def reset(self) -> None:
        """Start a new utterance (fresh decoder state)."""
        self.asr.load()
        with self.asr._rec_lock:
            rec = self.asr._recognizer()
            rec.Reset()
        self._rec = rec
        self.parts = []
        self.partial = ""
        self.blocks = 0
        self.audio_s = 0.0
        self.feed_ms = 0.0

    @property
    def text(self) -> str:
        """Best text so far (partials included) -- usable for early display."""
        joined = "".join(self.parts + [self.partial])
        return "".join(joined.split())

    def feed(self, pcm: bytes) -> str:
        """Decode one 16 kHz mono S16_LE block; returns the text so far."""
        if not pcm:
            return self.text
        if self._rec is None:
            self.reset()
        assert self._rec is not None
        t0 = time.perf_counter()
        try:
            with self.asr._rec_lock:
                if self._rec.AcceptWaveform(pcm):
                    data = json.loads(self._rec.Result() or "{}")
                    segment = "".join(str(data.get("text", "")).split())
                    if segment:
                        self.parts.append(segment)
                    self.partial = ""
                else:
                    data = json.loads(self._rec.PartialResult() or "{}")
                    self.partial = "".join(str(data.get("partial", "")).split())
        except Exception as exc:                              # noqa: BLE001
            self.last_error = str(exc)
        self.feed_ms += (time.perf_counter() - t0) * 1000.0
        self.blocks += 1
        self.audio_s += len(pcm) / 32000.0
        return self.text

    def final(self) -> dict:
        """Close the utterance and return the same dict shape as ``transcribe``."""
        t0 = time.perf_counter()
        data: dict = {}
        if self._rec is not None:
            try:
                with self.asr._rec_lock:
                    data = json.loads(self._rec.FinalResult() or "{}")
                    self._rec.Reset()
            except Exception as exc:                          # noqa: BLE001
                self.last_error = str(exc)
        segment = "".join(str(data.get("text", "")).split())
        parts = list(self.parts)
        if segment:
            parts.append(segment)
        text = "".join(parts)
        words = data.get("result") or []
        conf = (sum(float(w.get("conf", 0.0)) for w in words) / len(words)
                if words else 0.0)
        final_ms = (time.perf_counter() - t0) * 1000.0
        self.asr.transcribes += 1
        return {
            "text": text,
            "raw_text": " ".join(parts),
            "confidence": round(conf, 3),
            "words": len(words),
            "audio_s": round(self.audio_s, 2),
            "source_rate": 16000,
            "asr_ms": round(self.feed_ms + final_ms, 1),
            "load_s": self.asr.load_s,
            "warm_s": self.asr.warm_s,
            "model": str(self.asr.model_path),
            "streaming": True,
            "feed_ms": round(self.feed_ms, 1),
            "final_ms": round(final_ms, 1),
        }
