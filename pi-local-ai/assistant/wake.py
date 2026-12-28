"""Hands-free wake-word listening with Vosk (offline, no extra model).

How it works
------------
* One daemon thread (``wake-listener``) owns the microphone while idle.
* ``arecord`` streams raw 16 kHz mono S16_LE in 100 ms blocks; no extra Python
  audio package is needed (same ``plughw`` path as ``/voice``).
* A cheap energy VAD gates Vosk: silence is never decoded.  On a Pi 4 plain
  Vosk decoding costs ~30 % of a core even in a quiet room, so skipping
  silence is what makes always-on listening affordable.
* The *same* Vosk model as ``/voice`` is reused (no second copy in RAM).
  Partial results are matched against the configured wake phrases, their
  homophone aliases and an optional fuzzy window.  Two consecutive matching
  partials (or one final result) are required before triggering.
* On a hit the microphone is released, one ordinary voice turn runs
  (record ``wake.seconds`` -> Vosk -> Ollama -> Piper -> playback) and only
  after playback finishes is the microphone reopened.
* The loop polls the alert manager and the player: while an alarm is active
  (or any speech is playing) the microphone is closed, so alarms always win
  and the assistant never listens to itself.

Nothing here is required for ``/voice`` or the text REPL: the listener is
started only when ``--wake`` / ``PI_WAKE_ENABLED=1`` / ``config/wake.json``
asks for it, and ``wake_stop`` / ``wake_start`` pause it at runtime.

Only stdlib modules are imported at module import time so that
``assistant.app`` can read the wake config *before* forking the sensor/TTS
processes.  numpy, vosk and the WAV helpers are imported lazily.
"""

from __future__ import annotations

import json
import math
import os
import select
import subprocess
import tempfile
import threading
import time
import unicodedata
from collections import deque
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable

from .config import Config
from .sysinfo import rss_mb, thread_cpu_seconds

SPOT_RATE = 16000
BLOCK_BYTES = 3200                       # 100 ms of 16 kHz mono S16_LE


# --------------------------------------------------------------------------
# wake-word configuration
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class WakeWord:
    """One wake phrase plus the spellings Vosk may actually return."""

    phrase: str
    aliases: tuple[str, ...] = ()

    def forms(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys([self.phrase, *self.aliases]))


def parse_wake_words(raw: Any) -> tuple[WakeWord, ...]:
    """Accept ``["小康 小康"]`` or ``[{"phrase": ..., "aliases": [...]}]``."""
    if isinstance(raw, str):
        raw = [raw]
    words: list[WakeWord] = []
    seen: set[str] = set()
    for item in raw or ():
        if isinstance(item, str):
            phrase, aliases = item.strip(), ()
        elif isinstance(item, dict):
            phrase = str(item.get("phrase") or item.get("word") or "").strip()
            aliases_raw = item.get("aliases") or ()
            if isinstance(aliases_raw, str):
                aliases_raw = [aliases_raw]
            aliases = tuple(str(a).strip() for a in aliases_raw if str(a).strip())
        else:
            continue
        if phrase and phrase not in seen:
            seen.add(phrase)
            words.append(WakeWord(phrase, aliases))
    return tuple(words)



# JSON key -> (Config field, kind).  Kept tiny and dependency-free.
_WAKE_KEYS: dict[str, tuple[str, str]] = {
    "enabled": ("wake_enabled", "bool"),
    "words": ("wake_words", "words"),
    "seconds": ("wake_seconds", "float"),
    "cooldown": ("wake_cooldown", "float"),
    "fuzzy": ("wake_fuzzy", "float"),
    "partial_hits": ("wake_partial_hits", "int"),
    "vad": ("wake_vad", "bool"),
    "vad_rms": ("wake_vad_rms", "int"),
    "vad_factor": ("wake_vad_factor", "float"),
    "stats_interval": ("wake_stats_interval", "float"),
    "debug": ("wake_debug", "bool"),
    "device": ("wake_device", "str"),
    "source": ("wake_source", "str"),
    "source_speed": ("wake_source_speed", "float"),
    "ack": ("wake_ack", "bool"),
    "ack_text": ("wake_ack_text", "str"),
}


def _to_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on", "y"):
        return True
    if text in ("0", "false", "no", "off", "n", ""):
        return False
    return default


def load_wake_file(path: str | Path) -> dict[str, Any] | None:
    """Read ``config/wake.json``; return ``None`` when the file is absent.

    Unknown keys are ignored; malformed values raise ``ValueError`` with the
    offending key so a typo in the config is visible instead of silently
    disabling the listener.
    """
    p = Path(path)
    if not p.exists():
        return None
    raw = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"{p} 顶层必须是 JSON 对象")
    data: dict[str, Any] = {}
    for key, (field_name, kind) in _WAKE_KEYS.items():
        if key not in raw:
            continue
        value = raw[key]
        try:
            if kind == "bool":
                data[field_name] = _to_bool(value)
            elif kind == "int":
                data[field_name] = int(value)
            elif kind == "float":
                data[field_name] = float(value)
            elif kind == "str":
                data[field_name] = str(value)
            elif kind == "words":
                data[field_name] = parse_wake_words(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{p} 的 {key} 字段无效: {exc}") from exc
    return data


def _split_cli_words(text: str) -> tuple[WakeWord, ...]:
    parts = [p.strip() for p in text.replace("，", ",").replace("；", ",")
             .replace(";", ",").split(",")]
    return parse_wake_words([p for p in parts if p])


def apply_wake_settings(cfg: Config, path: str | Path, *,
                        overrides: dict[str, Any] | None = None,
                        env: dict[str, str] | None = None) -> list[str]:
    """Apply ``config/wake.json`` -> environment -> CLI, in that order.

    Returns the names of the sources that actually contributed values, for
    the startup banner.  Never raises: a broken config is reported on stderr
    and the rest of the assistant keeps working.
    """
    applied: list[str] = []
    cfg.wake_config = Path(path)
    try:
        data = load_wake_file(path)
    except Exception as exc:                                  # noqa: BLE001
        print(f"  ⚠ 唤醒词配置读取失败: {exc}", flush=True)
        data = None
    if data:
        for key, value in data.items():
            setattr(cfg, key, value)
        applied.append(str(path))

    env = dict(os.environ if env is None else env)
    env_map = {
        "PI_WAKE_ENABLED": ("wake_enabled", "bool"),
        "PI_WAKE_WORDS": ("wake_words", "words"),
        "PI_WAKE_SECONDS": ("wake_seconds", "float"),
        "PI_WAKE_COOLDOWN": ("wake_cooldown", "float"),
        "PI_WAKE_FUZZY": ("wake_fuzzy", "float"),
        "PI_WAKE_PARTIAL_HITS": ("wake_partial_hits", "int"),
        "PI_WAKE_VAD": ("wake_vad", "bool"),
        "PI_WAKE_VAD_RMS": ("wake_vad_rms", "int"),
        "PI_WAKE_DEBUG": ("wake_debug", "bool"),
        "PI_WAKE_DEVICE": ("wake_device", "str"),
        "PI_WAKE_SOURCE": ("wake_source", "str"),
    }
    for var, (field_name, kind) in env_map.items():
        if var not in env or str(env[var]).strip() == "":
            continue
        value = env[var]
        try:
            if kind == "bool":
                setattr(cfg, field_name, _to_bool(value))
            elif kind == "int":
                setattr(cfg, field_name, int(value))
            elif kind == "float":
                setattr(cfg, field_name, float(value))
            elif kind == "words":
                setattr(cfg, field_name, _split_cli_words(str(value)))
            else:
                setattr(cfg, field_name, str(value))
            applied.append(var)
        except (TypeError, ValueError) as exc:
            print(f"  ⚠ 环境变量 {var} 无效: {exc}", flush=True)

    for key, value in (overrides or {}).items():
        if value is None:
            continue
        setattr(cfg, key, value)
        applied.append(f"cli:{key}")

    # clamps: a typo must not produce a 0.5 s recording or a 60 s one
    cfg.wake_seconds = max(1.0, min(15.0, float(cfg.wake_seconds)))
    cfg.wake_cooldown = max(0.0, min(30.0, float(cfg.wake_cooldown)))
    cfg.wake_fuzzy = max(0.5, min(1.0, float(cfg.wake_fuzzy)))
    cfg.wake_partial_hits = max(1, min(20, int(cfg.wake_partial_hits)))
    cfg.wake_vad_rms = max(20, min(20000, int(cfg.wake_vad_rms)))
    cfg.wake_vad_factor = max(1.2, min(20.0, float(cfg.wake_vad_factor)))
    cfg.wake_stats_interval = max(1.0, min(600.0, float(cfg.wake_stats_interval)))
    cfg.wake_source_speed = max(0.25, min(20.0, float(cfg.wake_source_speed)))
    cfg.wake_device = str(cfg.wake_device or "auto")
    cfg.wake_source = str(cfg.wake_source or "auto")
    cfg.wake_ack_text = str(cfg.wake_ack_text or "").strip() or "我在，请讲。"
    cfg.wake_words = tuple(cfg.wake_words or ())
    return applied


# --------------------------------------------------------------------------
# matching
# --------------------------------------------------------------------------
def normalize_text(text: str) -> str:
    """Lowercase, NFKC, and drop whitespace/punctuation Vosk may insert.

    Vosk's Chinese output is usually space separated (``小 拍 小 拍``) and may
    contain punctuation; both must not hide a wake word.
    """
    text = unicodedata.normalize("NFKC", text or "")
    out = []
    for ch in text:
        if ch.isspace() or unicodedata.category(ch)[0] in ("P", "S", "Z", "C"):
            continue
        out.append(ch.lower())
    return "".join(out)


@dataclass(frozen=True)
class WakeMatch:
    phrase: str
    alias: str
    score: float
    heard: str


@dataclass(frozen=True)
class SpotHit:
    match: WakeMatch
    kind: str                 # "partial" | "final"
    hits: int
    at_s: float               # position in the stream, seconds


class WakeMatcher:
    """Exact alias match first, then an optional sliding fuzzy window."""

    def __init__(self, words: tuple[WakeWord, ...], fuzzy: float = 0.75) -> None:
        self.words = tuple(words)
        self.fuzzy = max(0.5, min(1.0, float(fuzzy)))
        self.forms: list[tuple[WakeWord, str]] = []
        for word in self.words:
            for form in word.forms():
                normalized = normalize_text(form)
                if normalized:
                    self.forms.append((word, normalized))

    @property
    def configured(self) -> bool:
        return bool(self.forms)

    def match(self, text: str) -> WakeMatch | None:
        heard = normalize_text(text)
        if not heard or not self.forms:
            return None
        best: WakeMatch | None = None
        for word, form in self.forms:
            if form in heard:
                return WakeMatch(word.phrase, form, 1.0, heard)
            if self.fuzzy >= 1.0 or len(heard) < len(form):
                continue
            if form[0] not in heard:          # cheap rejection
                continue
            span = len(form)
            for i in range(len(heard) - span + 1):
                window = heard[i:i + span]
                if window == form:
                    return WakeMatch(word.phrase, form, 1.0, heard)
                ratio = SequenceMatcher(None, form, window).ratio()
                if ratio >= self.fuzzy and (best is None or ratio > best.score):
                    best = WakeMatch(word.phrase, form, round(ratio, 3), heard)
        return best



class EnergyVad:
    """Tiny adaptive energy gate; enough to keep Vosk out of silence.

    ``open`` becomes true after ``onset_blocks`` consecutive blocks above the
    threshold and stays true for ``hangover_blocks`` after speech stops, so a
    short pause inside a sentence does not split the utterance.
    """

    def __init__(self, min_rms: float = 140.0, factor: float = 3.0,
                 onset_ms: float = 200.0, hangover_ms: float = 900.0,
                 block_ms: float = 100.0) -> None:
        self.min_rms = float(min_rms)
        self.factor = float(factor)
        self.onset_blocks = max(1, int(round(onset_ms / block_ms)))
        self.hangover_blocks = max(1, int(round(hangover_ms / block_ms)))
        self.floor: float | None = None
        self.open = False
        self._above = 0
        self._hang = 0
        self.last_rms = 0.0

    def update(self, rms: float) -> str:
        self.last_rms = rms
        if self.floor is None:
            # A file (or a loud first block) must not raise the threshold above
            # the speech we are trying to detect: start low and learn upwards.
            self.floor = max(20.0, min(rms, self.min_rms * 0.5))
        # Asymmetric estimator: drop quickly to a quieter floor, rise very
        # slowly, so a sentence does not become its own noise floor.
        if rms < self.floor:
            self.floor = 0.9 * self.floor + 0.1 * rms
        else:
            self.floor = 0.999 * self.floor + 0.001 * rms
        threshold = max(self.min_rms, self.floor * self.factor)
        if rms >= threshold:
            self._above += 1
            self._hang = self.hangover_blocks
            if not self.open and self._above >= self.onset_blocks:
                self.open = True
                return "opened"
            return "speech"
        self._above = 0
        if self.open:
            self._hang -= 1
            if self._hang <= 0:
                self.open = False
                return "closed"
            return "hangover"
        return "silence"


class Spotter:
    """Feed 16 kHz mono S16 blocks in, get a :class:`SpotHit` out.

    This is the whole keyword-spotting algorithm, independent of microphone
    I/O, which makes it directly testable with WAV files (``detect_wav``).
    """

    def __init__(self, model, matcher: WakeMatcher, *,
                 vad: bool = True, vad_rms: float = 140.0,
                 vad_factor: float = 3.0, partial_hits: int = 2) -> None:
        import vosk
        self._vosk = vosk
        self.rec = vosk.KaldiRecognizer(model, SPOT_RATE)
        self.rec.SetWords(False)
        self.matcher = matcher
        self.partial_hits = max(1, int(partial_hits))
        self.vad_enabled = bool(vad)
        self._vad = EnergyVad(vad_rms, vad_factor)
        self._preroll: deque[bytes] = deque(maxlen=4)
        self._cand: tuple[str, str] | None = None
        self._hits = 0
        self.audio_s = 0.0
        self.decoded_s = 0.0
        self.skipped_s = 0.0
        self.finals = 0
        self.partials = 0
        self.last_partial = ""
        self.last_final = ""
        self.heard: list[str] = []
        self.last_vad = "silence"
        self.last_rms = 0.0

    # ------------------------------------------------------------------ api
    def feed(self, block: bytes) -> SpotHit | None:
        if len(block) < 2:
            return None
        if len(block) % 2:
            block = block[:-1]
        self.audio_s += len(block) / (SPOT_RATE * 2.0)

        if not self.vad_enabled:
            self.decoded_s += len(block) / (SPOT_RATE * 2.0)
            return self._decode(block)

        rms = self._rms(block)
        state = self._vad.update(rms)
        self.last_vad = state
        self.last_rms = rms
        self._preroll.append(block)
        if state == "opened":
            # feed the pre-roll so the first phoneme is not lost
            for buffered in list(self._preroll):
                hit = self._decode(buffered)
                if hit:
                    return hit
        elif state in ("speech", "hangover"):
            return self._decode(block)
        elif state == "closed":
            return self._finish_segment()
        else:
            self.skipped_s += len(block) / (SPOT_RATE * 2.0)
        return None

    def finish(self) -> SpotHit | None:
        """Flush the recognizer at end-of-stream and check the final text."""
        return self._finish_segment()

    def warm(self) -> float:
        """Pay Kaldi's first-decode cost before the microphone is opened.

        A fresh recognizer takes ~2 s on its first real utterance (Pi 4);
        silence + FinalResult initialises the decoder while nobody is
        speaking.  Counters are reset so the warm-up is not reported as
        decoded audio.
        """
        t0 = time.perf_counter()
        self.rec.AcceptWaveform(b"\x00" * 16000)      # 0.5 s of silence
        self._text(self.rec.FinalResult())
        self.rec.Reset()
        self.audio_s = 0.0
        self.decoded_s = 0.0
        self.skipped_s = 0.0
        self.last_partial = ""
        self.last_final = ""
        return time.perf_counter() - t0

    # ---------------------------------------------------------------- inner
    @staticmethod
    def _rms(block: bytes) -> float:
        np = _numpy()
        samples = np.frombuffer(block, dtype="<i2")
        if not samples.size:
            return 0.0
        return float(np.sqrt(np.mean(samples.astype(np.float32) ** 2)))

    def _reset_candidate(self) -> None:
        self._cand = None
        self._hits = 0

    def _match(self, text: str, kind: str) -> SpotHit | None:
        match = self.matcher.match(text)
        if match is None:
            self._reset_candidate()
            return None
        if kind == "final":
            return SpotHit(match, "final", self.partial_hits, self.audio_s)
        key = (match.phrase, match.alias)
        if key == self._cand:
            self._hits += 1
        else:
            self._cand, self._hits = key, 1
        if self._hits >= self.partial_hits:
            return SpotHit(match, "partial", self._hits, self.audio_s)
        return None

    def _decode(self, block: bytes) -> SpotHit | None:
        self.decoded_s += len(block) / (SPOT_RATE * 2.0)
        if self.rec.AcceptWaveform(block):
            self.finals += 1
            text = self._text(self.rec.Result())
            self.last_final = text
            if text:
                self.heard.append(text)
            return self._match(text, "final")
        partial = self._text(self.rec.PartialResult())
        if partial:
            self.partials += 1
            self.last_partial = partial
            return self._match(partial, "partial")
        return None

    def _finish_segment(self) -> SpotHit | None:
        text = self._text(self.rec.FinalResult())
        self.last_final = text
        if text:
            self.heard.append(text)
        self.rec.Reset()
        self._reset_candidate()
        return self._match(text, "final") if text else None

    @staticmethod
    def _text(payload: str) -> str:
        try:
            data = json.loads(payload or "{}")
        except ValueError:
            return ""
        return "".join(str(data.get("text") or data.get("partial") or "").split())


# --------------------------------------------------------------------------
# lazy numpy (kept out of module import so app.py can fork cheaply)
# --------------------------------------------------------------------------
_NP = None


def _numpy():
    """Lazy numpy import (keeps ``import assistant.wake`` cheap before fork)."""
    global _NP
    if _NP is None:                                           # pragma: no cover
        import numpy as np
        _NP = np
    return _NP



# --------------------------------------------------------------------------
# offline detection (calibration + self-test)
# --------------------------------------------------------------------------
def detect_wav(cfg: Config, wav_path: str | Path, *,
               words: tuple[WakeWord, ...] | None = None,
               fuzzy: float | None = None,
               partial_hits: int | None = None,
               vad: bool | None = None,
               asr=None) -> dict:
    """Run the *same* streaming spotter over a WAV file.

    Used by ``--wake-test`` (calibrate aliases) and by the self-test, so the
    tested code path is identical to the microphone path apart from the audio
    source.  Returns a JSON-friendly dict.
    """
    from .asr import VoskASR, _read_wav_mono, _resample

    own_asr = asr is None
    if asr is None:
        asr = VoskASR(cfg)
        asr.load()
    matcher = WakeMatcher(words if words is not None else cfg.wake_words,
                          cfg.wake_fuzzy if fuzzy is None else fuzzy)
    if not matcher.configured:
        return {"ok": False, "detected": False, "error": "没有配置唤醒词",
                "wav": str(wav_path)}
    spot = Spotter(asr.model, matcher,
                   vad=cfg.wake_vad if vad is None else vad,
                   vad_rms=cfg.wake_vad_rms, vad_factor=cfg.wake_vad_factor,
                   partial_hits=(cfg.wake_partial_hits if partial_hits is None
                                 else partial_hits))
    audio, rate = _read_wav_mono(wav_path)
    audio = _resample(audio, rate, SPOT_RATE)
    np = _numpy()
    pcm = (np.clip(audio, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
    warm_s = spot.warm()
    t0 = time.perf_counter()
    cpu0 = thread_cpu_seconds(threading.get_native_id()) or 0.0
    hit: SpotHit | None = None
    for i in range(0, len(pcm), BLOCK_BYTES):
        block = pcm[i:i + BLOCK_BYTES]
        hit = spot.feed(block)
        if hit:
            break
    if hit is None:
        hit = spot.finish()
    wall = time.perf_counter() - t0
    cpu = (thread_cpu_seconds(threading.get_native_id()) or 0.0) - cpu0
    out = {
        "ok": True,
        "wav": str(wav_path),
        "file_s": round(len(pcm) / (SPOT_RATE * 2.0), 2),
        "detected": hit is not None,
        "phrase": hit.match.phrase if hit else "",
        "alias": hit.match.alias if hit else "",
        "score": hit.match.score if hit else 0.0,
        "kind": hit.kind if hit else "",
        "at_s": round(hit.at_s, 2) if hit else None,
        "audio_s": round(spot.audio_s, 2),
        "decoded_s": round(spot.decoded_s, 2),
        "heard": spot.heard[-5:],
        "last_partial": spot.last_partial,
        "cpu_s": round(cpu, 2),
        "wall_ms": round(wall * 1000.0, 1),
        "warm_ms": round(warm_s * 1000.0, 1),
        "words": [w.phrase for w in matcher.words],
        "model": str(cfg.asr_model),
    }
    if own_asr:
        out["load_s"] = getattr(asr, "load_s", None)
    return out



# --------------------------------------------------------------------------
# audio sources: microphone (arecord raw) or a WAV file (tests/demos)
# --------------------------------------------------------------------------
class MicSource:
    """Raw PCM stream from ``arecord``: 16 kHz stereo S16, left channel.

    The INMP441 only drives the **left** channel; recording mono through
    ``plughw`` averages L+R and loses ~6 dB.  Stereo capture + selecting the
    left channel keeps the full level.  A software gain (``--mic-gain``,
    default 3.0 = +9.5 dB) is applied before the VAD/Vosk, because this card has
    no ALSA capture-volume control.

    If the card refuses 16 kHz stereo, it falls back to the already-proven
    48 kHz / 2ch / S32_LE format and decimates the left channel to 16 kHz
    (no anti-alias filter -- acceptable for spotting).

    ``settle_ms`` drops the card's power-on DC pop (measured peak -11 dBFS on
    ``plughw:2,0`` while the room sits at -50 dBFS): without it the first block
    opens the VAD and Vosk decodes a thump.
    """

    kind = "mic"

    def __init__(self, device: str, block: int = BLOCK_BYTES,
                 gain: float = 1.0, settle_ms: float = 0.0) -> None:
        self.device = device
        self.block = block
        self.gain = max(0.25, min(16.0, float(gain)))
        self.settle_blocks = max(0, int(math.ceil(max(0.0, float(settle_ms)) / 100.0)))
        self.proc: subprocess.Popen | None = None
        self.format = ""
        self.mode = ""
        self.raw_block = block
        self.error = ""
        self._inbuf = b""
        self._outbuf = b""
        self._err = tempfile.TemporaryFile()

    def open(self) -> bool:
        import shutil
        exe = shutil.which("arecord")
        if not exe:
            self.error = "缺少 arecord（sudo apt install alsa-utils）"
            return False
        attempts = [
            ("16k_stereo_s16->left",
             ["-c", "2", "-r", "16000", "-f", "S16_LE"],
             self.block * 2, "s16"),
            ("48k_stereo_s32->left",
             ["-c", "2", "-r", "48000", "-f", "S32_LE"],
             self.block * 12, "s32"),
            # Last resort for cards that only expose mono.
            ("16k_mono_s16",
             ["-c", "1", "-r", "16000", "-f", "S16_LE"],
             self.block, "mono"),
        ]
        for fmt, opts, raw_block, mode in attempts:
            cmd = [exe, "-q", "-D", self.device, *opts, "-t", "raw", "-"]
            try:
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                        stderr=self._err, bufsize=0)
            except OSError as exc:
                self.error = f"启动 arecord 失败: {exc}"
                return False
            # Wait for the first real block: a wrong format exits immediately.
            self.proc = proc
            self.raw_block = raw_block
            self.mode = mode
            self.format = fmt
            self._inbuf = b""
            self._outbuf = b""
            first = self.read(timeout=1.0)
            if first:
                if self.settle_blocks <= 0:
                    self._outbuf = first + self._outbuf
                else:
                    # ``first`` is already the power-on pop: drop it and the
                    # rest of the settle window before anyone sees audio.
                    for _ in range(self.settle_blocks - 1):
                        if not self.read(timeout=0.5):
                            break
                return True
            self._kill()
            self.error = (self._stderr_text()
                          or f"{self.device} 无法打开（16k/48k 采集均失败）")
        return False

    # ------------------------------------------------------------------ I/O
    def read(self, timeout: float = 0.2) -> bytes | None:
        """Return one 100 ms block, ``b""`` on EOF, ``None`` on timeout."""
        if self.proc is None:
            return b""
        while len(self._outbuf) < self.block:
            raw = self._read_exact(self.raw_block, timeout)
            if raw is None:
                return None
            if not raw:
                return b""
            self._outbuf += self._convert(raw)
        out, self._outbuf = self._outbuf[:self.block], self._outbuf[self.block:]
        return out

    def close(self) -> None:
        self._kill()
        try:
            self._err.close()
        except OSError:                                       # pragma: no cover
            pass

    def _read_exact(self, n: int, timeout: float) -> bytes | None:
        fd = self.proc.stdout.fileno() if self.proc and self.proc.stdout else -1
        if fd < 0:
            return b""
        while len(self._inbuf) < n:
            ready, _, _ = select.select([fd], [], [], timeout)
            if not ready:
                return None
            chunk = os.read(fd, max(4096, n - len(self._inbuf)))
            if not chunk:
                return b""
            self._inbuf += chunk
        out, self._inbuf = self._inbuf[:n], self._inbuf[n:]
        return out

    def _convert(self, raw: bytes) -> bytes:
        np = _numpy()
        if self.mode == "mono":
            samples = np.frombuffer(raw, dtype="<i2")
            left = samples.astype(np.int32)
        elif self.mode == "s16":
            samples = np.frombuffer(raw, dtype="<i2")
            if samples.size % 2:
                samples = samples[:-1]
            left = samples[0::2].astype(np.int32)
        else:
            samples = np.frombuffer(raw, dtype="<i4")
            if samples.size % 2:
                samples = samples[:-1]
            # 48 kHz stereo S32 -> left -> decimate 3:1 -> S16
            left = (samples[0::2].astype(np.int32)[::3] >> 16)
        scaled = left.astype(np.float64) * self.gain
        peak = float(np.max(np.abs(scaled))) if scaled.size else 0.0
        if peak > 32767.0:
            # per-block peak limiter: loud speech must not wrap/clip
            scaled *= 32767.0 / peak
        out = np.clip(scaled, -32768, 32767).astype("<i2")
        return out.tobytes()
    def _kill(self) -> None:
        if self.proc is None:
            return
        try:
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:             # pragma: no cover
                    self.proc.kill()
                    self.proc.wait(timeout=1.0)
        finally:
            if self.proc.stdout is not None:
                try:
                    self.proc.stdout.close()
                except OSError:                               # pragma: no cover
                    pass
            self.proc = None

    def _stderr_text(self) -> str:
        try:
            self._err.seek(0)
            return self._err.read().decode("utf-8", "replace").strip()[:300]
        except OSError:                                       # pragma: no cover
            return ""



class FileSource:
    """Replay a WAV in real time as if it came from the microphone.

    ``--wake-source file:<wav>`` uses this for repeatable demos and for the
    self-test's "wake -> conversation" loop; ``speed`` > 1 makes it faster.
    """

    kind = "file"

    def __init__(self, path: str | Path, speed: float = 1.0) -> None:
        self.path = Path(path)
        self.speed = max(0.25, float(speed))
        self.data = b""
        self.pos = 0
        self.error = ""
        self._t0 = 0.0

    def open(self) -> bool:
        from .asr import _read_wav_mono, _resample
        try:
            audio, rate = _read_wav_mono(self.path)
            audio = _resample(audio, rate, SPOT_RATE)
            np = _numpy()
            self.data = (np.clip(audio, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
        except Exception as exc:                              # noqa: BLE001
            self.error = f"读取 WAV 失败: {exc}"
            return False
        self.pos = 0
        self._t0 = time.perf_counter()
        return bool(self.data)

    def read(self, timeout: float = 0.2) -> bytes | None:
        if self.pos >= len(self.data):
            return b""
        due = self._t0 + (self.pos / (SPOT_RATE * 2.0)) / self.speed
        delay = due - time.perf_counter()
        if delay > 0:
            if delay > timeout:
                time.sleep(timeout)
                return None
            time.sleep(delay)
        out = self.data[self.pos:self.pos + BLOCK_BYTES]
        self.pos += len(out)
        return out

    def close(self) -> None:
        self.pos = len(self.data)



# --------------------------------------------------------------------------
# the listener thread
# --------------------------------------------------------------------------
class WakeListener(threading.Thread):
    """Owns the microphone while idle; hands one turn to ``on_wake``.

    ``on_wake`` is called *on this thread* after the microphone has been
    closed, so recording for the conversation can use the device.  It must
    return a dict (``Assistant.trigger_wake`` does); the thread then waits for
    playback to finish before listening again.
    """

    def __init__(self, cfg: Config, log, get_model: Callable[[], object],
                 on_wake: Callable[[SpotHit], dict],
                 is_alert_active: Callable[[], bool],
                 is_busy: Callable[[], bool],
                 stop_event, state_path: str | Path | None = None) -> None:
        super().__init__(name="wake-listener", daemon=True)
        self.cfg = cfg
        self.log = log
        self._get_model = get_model
        self._on_wake = on_wake
        self._alert = is_alert_active
        self._busy = is_busy
        self._stop = stop_event
        self.state_path = Path(state_path) if state_path else None

        self._lock = threading.Lock()
        self._pauses: set[str] = set()
        self._user_enabled = bool(cfg.wake_enabled)
        self._closed_ev = threading.Event()
        self._closed_ev.set()
        self.state = "starting" if self._user_enabled else "paused(user)"
        self.error = ""
        self.last_phrase = ""
        self.last_alias = ""
        self.last_heard = ""
        self.last_kind = ""
        self.last_at_s = None
        self.last_trigger_ts = 0.0
        self.triggers = 0
        self.discarded = 0
        self.turns = 0
        self.errors = 0
        self._file_done = False
        self._src: MicSource | FileSource | None = None
        self._spot: Spotter | None = None
        self._dbg_last = ""
        self._last_decoded_s = 0.0

        # CPU accounting for this thread only (not the whole process)
        self._cpu_pct = 0.0
        self._cpu_s = 0.0
        self._stats_t = time.perf_counter()
        self._stats_cpu = self._cpu_now()
        self._write_state()

    # ------------------------------------------------------------- controls
    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._user_enabled

    def set_user_enabled(self, enabled: bool) -> None:
        with self._lock:
            self._user_enabled = bool(enabled)
        if enabled:
            self._file_done = False
        self.log.emit("wake_control", action="start" if enabled else "stop",
                      enabled=bool(enabled), state=self.state,
                      summary="(开始聆听)" if enabled else "(暂停聆听)")
        self._set_state("starting" if enabled else "paused(user)",
                        reason="user")
        self._write_state()

    def pause(self, reason: str, wait: float = 0.0) -> None:
        """Temporarily close the microphone (alert/voice/playback)."""
        with self._lock:
            self._pauses.add(reason)
        if wait > 0:
            self._closed_ev.wait(wait)

    def resume(self, reason: str) -> None:
        with self._lock:
            self._pauses.discard(reason)

    def stats(self) -> dict:
        words = [w.phrase for w in self.cfg.wake_words]
        return {
            "enabled": self.enabled,
            "state": self.state,
            "words": words,
            "triggers": self.triggers,
            "turns": self.turns,
            "discarded": self.discarded,
            "errors": self.errors,
            "last_phrase": self.last_phrase,
            "last_alias": self.last_alias,
            "last_heard": self.last_heard,
            "last_kind": self.last_kind,
            "last_at_s": self.last_at_s,
            "last_trigger_ts": self.last_trigger_ts,
            "cpu_pct": self._cpu_pct,
            "cpu_s": round(self._cpu_s, 2),
            "rss_mb": rss_mb(os.getpid()),
            "vad": bool(self.cfg.wake_vad),
            "source": self.cfg.wake_source,
            "seconds": self.cfg.wake_seconds,
            "error": self.error,
        }

    def shutdown(self, timeout: float = 3.0) -> None:
        self._stop.set()
        self.join(timeout=timeout)
        if not self.is_alive():
            self._close_source()



    # ---------------------------------------------------------------- state
    def _pause_state(self) -> str:
        if not self.enabled:
            return "paused(user)"
        if self._alert():
            return "paused(alert)"
        with self._lock:
            if "voice" in self._pauses:
                return "paused(voice)"
        if self._busy():
            return "paused(playback)"
        return "paused"

    def _set_state(self, state: str, reason: str = "") -> None:
        if state == self.state:
            return
        previous = self.state
        self.state = state
        self.log.emit("wake_state", state=state, previous=previous,
                      reason=reason or state, enabled=self.enabled,
                      alert_active=bool(self._alert()), busy=bool(self._busy()),
                      words=[w.phrase for w in self.cfg.wake_words])
        if state.startswith("paused("):
            self.log.emit("wake_paused", reason=state[7:-1], state=state)
        elif previous.startswith("paused(") and state in ("listening", "starting"):
            self.log.emit("wake_resumed", reason=previous[7:-1], state=state)
        self._write_state()

    def _can_listen(self) -> bool:
        if self._stop.is_set() or self._file_done:
            return False
        if not self.enabled:
            return False
        if self._alert():
            return False
        with self._lock:
            if "voice" in self._pauses:
                return False
        if self._busy():
            return False
        return True

    def _cpu_now(self) -> float:
        value = thread_cpu_seconds(threading.get_native_id())
        return value if value is not None else getattr(self, "_stats_cpu", 0.0)

    def _write_state(self) -> None:
        if self.state_path is None:
            return
        payload = {
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "state": self.state,
            "enabled": self.enabled,
            "words": [w.phrase for w in self.cfg.wake_words],
            "triggers": self.triggers,
            "discarded": self.discarded,
            "cpu_pct": self._cpu_pct,
            "last_phrase": self.last_phrase,
            "last_heard": self.last_heard,
        }
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                           encoding="utf-8")
            os.replace(tmp, self.state_path)
        except OSError:                                       # pragma: no cover
            pass



    # ------------------------------------------------------------------ run
    def run(self) -> None:                                    # noqa: D102
        while not self._stop.is_set():
            if not self._can_listen():
                self._close_source()
                if self._file_done and self.enabled:
                    self._set_state("source-eof", reason="file-eof")
                else:
                    self._set_state(self._pause_state(),
                                    reason="priority" if self.enabled else "user")
                self._stats_tick("paused")
                self._stop.wait(0.15)
                continue
            if not self.cfg.wake_words:
                self.error = "没有配置唤醒词（config/wake.json 或 --wake-word）"
                self._set_state("error", self.error)
                self._stats_tick("error")
                self._stop.wait(5.0)
                continue
            try:
                model = self._get_model()
            except Exception as exc:                          # noqa: BLE001
                self.error = f"ASR 模型不可用: {exc}"
                self.errors += 1
                self.log.emit("wake_error", error=self.error[:300])
                self._set_state("error", self.error[:160])
                self._stats_tick("error")
                self._stop.wait(5.0)
                continue
            if not self._open_source(model):
                self.errors += 1
                self.log.emit("wake_error", error=self.error[:300])
                self._set_state("error", self.error[:160])
                self._stats_tick("error")
                self._stop.wait(3.0)
                continue
            self._closed_ev.clear()
            if not self._can_listen():
                # The alert/voice/playback gate changed while arecord was being
                # opened and the recognizer warmed up: do not start listening.
                self._close_source()
                self._set_state(self._pause_state(), reason="changed-during-open")
                continue
            self._set_state("listening")
            hit = self._read_loop()
            source_kind = self._src.kind if self._src is not None else "?"
            self._close_source()
            if hit is not None:
                if source_kind == "file":
                    # A WAV is a one-shot demo/test source; do not replay it and
                    # retrigger forever.
                    self._file_done = True
                self._run_turn(hit, source_kind)
            elif self._file_done:
                self._set_state("source-eof", reason="file-eof")
                self._stop.wait(0.5)
            else:
                self._stop.wait(0.3)

    # -------------------------------------------------------------- sources
    def _source_spec(self) -> tuple[str, str]:
        raw = str(self.cfg.wake_source or "auto").strip()
        if raw.startswith("file:"):
            return "file", raw[5:]
        if raw.lower().endswith(".wav"):
            return "file", raw
        return "mic", raw



    def _open_source(self, model) -> bool:
        kind, target = self._source_spec()
        matcher = WakeMatcher(self.cfg.wake_words, self.cfg.wake_fuzzy)
        if not matcher.configured:
            self.error = "配置的唤醒词为空"
            return False
        if kind == "file":
            src: MicSource | FileSource = FileSource(target,
                                                     self.cfg.wake_source_speed)
        else:
            from .mic import MicUnavailable, pick_capture_device
            try:
                device = (target if target not in ("", "auto", "mic")
                          else pick_capture_device(self.cfg))
            except MicUnavailable as exc:
                self.error = str(exc)
                return False
            src = MicSource(device, gain=self.cfg.mic_gain,
                            settle_ms=float(getattr(self.cfg, "mic_settle_ms", 0.0)))
        # Warm the recognizer *before* opening the mic: a fresh Kaldi
        # recognizer spends 0.3-2.5 s initialising on its first decode, and
        # doing that while arecord is already running can drop the first
        # syllables (or overrun the ALSA buffer).
        spot = Spotter(model, matcher, vad=self.cfg.wake_vad,
                       vad_rms=self.cfg.wake_vad_rms,
                       vad_factor=self.cfg.wake_vad_factor,
                       partial_hits=self.cfg.wake_partial_hits)
        warm_s = spot.warm()
        if not src.open():
            self.error = getattr(src, "error", "") or "无法打开音频源"
            src.close()
            self._src = None
            return False
        self._spot = spot
        self._src = src
        self._dbg_last = ""
        self.log.emit("wake_listening", source=src.kind,
                      device=getattr(src, "device", target),
                      format=getattr(src, "format", "wav"),
                      vad=bool(self.cfg.wake_vad),
                      words=[w.phrase for w in self.cfg.wake_words],
                      fuzzy=self.cfg.wake_fuzzy,
                      partial_hits=self.cfg.wake_partial_hits,
                      seconds=self.cfg.wake_seconds,
                      gain=self.cfg.mic_gain,
                      warm_ms=round(warm_s * 1000, 1),
                      summary=f"({src.kind}, {getattr(src, 'format', 'wav')})")
        return True

    def _close_source(self) -> None:
        src = self._src
        self._src = None
        if self._spot is not None:
            self._last_decoded_s = round(self._spot.decoded_s, 1)
        self._spot = None
        if src is not None:
            try:
                src.close()
            except Exception as exc:                          # noqa: BLE001
                self.log.emit("wake_source_error", error=str(exc))
            if src.kind == "mic" and getattr(src, "error", ""):
                self.log.emit("wake_source_error", error=str(src.error)[:300])
        self._closed_ev.set()

    def _read_loop(self) -> SpotHit | None:
        """Read blocks until a hit, EOF, or a pause/stop condition."""
        src, spot = self._src, self._spot
        if src is None or spot is None:
            return None
        while self._can_listen():
            data = src.read(timeout=0.2)
            if data is None:
                self._stats_tick("listen")
                if self.cfg.wake_debug:
                    self._debug_heard()
                continue
            if data == b"":
                hit = spot.finish()
                if src.kind == "file":
                    self._file_done = True
                else:
                    self.error = getattr(src, "error", "") or "麦克风流结束"
                self._stats_tick("listen")
                return hit
            hit = spot.feed(data)
            if self.cfg.wake_debug:
                self._debug_heard()
            self._stats_tick("listen")
            if hit:
                return hit
        return None

    def _debug_heard(self) -> None:
        spot = self._spot
        if spot is None:
            return
        text = spot.last_partial or spot.last_final
        if text and text != self._dbg_last:
            self._dbg_last = text
            self.log.emit("wake_heard", text=text, vad=spot.last_vad,
                          rms=round(spot.last_rms, 1))



    # ----------------------------------------------------------------- turn
    def _run_turn(self, hit: SpotHit, source_kind: str) -> None:
        match = hit.match
        self.triggers += 1
        self.last_phrase = match.phrase
        self.last_alias = match.alias
        self.last_heard = match.heard
        self.last_kind = hit.kind
        self.last_at_s = round(hit.at_s, 2)
        self.last_trigger_ts = time.time()
        self.log.emit("wake_detected", phrase=match.phrase, alias=match.alias,
                      score=match.score, kind=hit.kind, heard=match.heard,
                      at_s=round(hit.at_s, 2), source=source_kind,
                      triggers=self.triggers,
                      summary=f"{match.phrase!r} ({hit.kind} {hit.hits} 次, "
                              f"@{hit.at_s:.1f}s)")
        self._set_state("turn", reason="wake")
        cpu0 = self._cpu_now()
        t0 = time.perf_counter()
        result: dict = {}
        try:
            result = self._on_wake(hit) or {}
        except Exception as exc:                              # noqa: BLE001
            self.errors += 1
            result = {"ok": False, "error": str(exc)}
            self.log.emit("wake_turn_error", error=str(exc)[:300])
        turn_s = time.perf_counter() - t0
        turn_cpu = max(0.0, self._cpu_now() - cpu0)
        self.turns += 1
        if isinstance(result, dict) and result.get("error") == "empty":
            self.discarded += 1
        ok = bool(isinstance(result, dict) and result.get("ok"))
        self._cpu_pct = round(100.0 * turn_cpu / max(turn_s, 1e-6), 1)
        self._cpu_s = round(turn_cpu, 2)
        stats = self.stats()
        self.log.emit("wake_stats", phase="turn", state=self.state,
                      cpu_pct=self._cpu_pct, cpu_s=self._cpu_s,
                      wall_s=round(turn_s, 2), triggers=self.triggers,
                      turns=self.turns, discarded=self.discarded,
                      decoded_s=self._last_decoded_s,
                      rss_mb=stats["rss_mb"], heard=self.last_heard,
                      summary=f"(唤醒回合 {turn_s:.1f}s, CPU {turn_cpu:.2f}s)")
        self.log.emit("wake_turn_done", ok=ok,
                      error=str(result.get("error", ""))[:200],
                      text=str(result.get("text", ""))[:120],
                      reply=str(result.get("reply", ""))[:120],
                      turn_s=round(turn_s, 2), cpu_s=self._cpu_s,
                      discarded=self.discarded)
        self._set_state("cooldown", reason="playback")
        self._wait_playback_idle()
        if self.cfg.wake_cooldown > 0:
            self._stop.wait(self.cfg.wake_cooldown)
        self._stats_reset()

    def _wait_playback_idle(self, timeout: float = 90.0) -> None:
        """Do not reopen the mic while the assistant is still speaking."""
        deadline = time.time() + timeout
        while time.time() < deadline and not self._stop.is_set():
            if self._alert():
                return
            if not self._busy():
                return
            self._stop.wait(0.1)

    # ---------------------------------------------------------------- stats
    def _stats_reset(self) -> None:
        self._stats_t = time.perf_counter()
        self._stats_cpu = self._cpu_now()

    def _stats_tick(self, phase: str, force: bool = False) -> None:
        now = time.perf_counter()
        cpu = self._cpu_now()
        if not force and now - self._stats_t < self.cfg.wake_stats_interval:
            return
        dt = max(now - self._stats_t, 1e-6)
        used = max(0.0, cpu - self._stats_cpu)
        self._cpu_pct = round(100.0 * used / dt, 1)
        self._cpu_s = round(used, 2)
        spot = self._spot
        self.log.emit("wake_stats", phase=phase, state=self.state,
                      cpu_pct=self._cpu_pct, cpu_s=self._cpu_s,
                      wall_s=round(dt, 2), triggers=self.triggers,
                      turns=self.turns, discarded=self.discarded,
                      vad_open=bool(spot and spot._vad.open) if spot else False,
                      decoded_s=round(spot.decoded_s, 1) if spot else 0.0,
                      skipped_s=round(spot.skipped_s, 1) if spot else 0.0,
                      rss_mb=rss_mb(os.getpid()), heard=self.last_heard,
                      summary=f"({phase} CPU {self._cpu_pct}% / "
                              f"{self._cpu_s}s over {dt:.0f}s)")
        self._stats_t = now
        self._stats_cpu = cpu
        self._write_state()

