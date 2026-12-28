"""Audio output: one preemptible player thread shared by chat and alarms.

Design notes
------------
* Alarm speech has higher priority than chat speech, and *preempts* whatever is
  playing (a fire alarm must not wait for the assistant to finish a sentence).
* Playback is interruptible: every backend watches a ``threading.Event`` and
  stops within ~50 ms, so ``alert_clear`` silences the alarm immediately.
* The default backend is the ``aplay`` CLI (ALSA), because that is guaranteed on
  a headless Raspberry Pi OS install -- and it also isolates playback in its own
  process.  ``pyaudio`` is used when it is importable (``sudo apt install
  python3-pyaudio``), ``ffplay`` is the last resort.
"""

from __future__ import annotations

import heapq
import itertools
import re
import shutil
import subprocess
import threading
import time
import wave
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config
from .events import EventLog

#: alarm speech beats chat speech; lower number = more urgent
PRIO_ALERT = 0
PRIO_CHAT = 1


@dataclass(order=True)
class Speech:
    """One thing to say (already synthesised to ``wav``)."""

    priority: int
    seq: int
    kind: str = field(compare=False, default="chat")
    wav: Path | None = field(compare=False, default=None)
    text: str = field(compare=False, default="")
    tts_ms: float = field(compare=False, default=0.0)


class AplayBackend:
    """Play a WAV with the ALSA ``aplay`` CLI (own process -> easy to kill)."""

    name = "aplay"

    def __init__(self, device: str) -> None:
        self.device = device
        self.exe = shutil.which("aplay") or "/usr/bin/aplay"

    def available(self) -> bool:
        return Path(self.exe).exists()

    def play(self, wav: Path, stop: threading.Event) -> tuple[bool, float]:
        t0 = time.perf_counter()
        cmd = [self.exe, "-q"]
        if self.device:
            cmd += ["-D", self.device]
        cmd.append(str(wav))
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE)
        try:
            while proc.poll() is None:
                if stop.wait(0.05):
                    proc.terminate()
                    try:
                        proc.wait(timeout=1.0)
                    except subprocess.TimeoutExpired:         # pragma: no cover
                        proc.kill()
                    return False, time.perf_counter() - t0
        finally:
            if proc.poll() is None:                           # pragma: no cover
                proc.kill()
        return proc.returncode == 0, time.perf_counter() - t0

    def last_error(self) -> str:                              # pragma: no cover
        return ""


class PyaudioBackend:
    """Optional PortAudio backend; only used when the module is importable."""

    name = "pyaudio"

    def __init__(self, device: str | None = None) -> None:
        import pyaudio                                        # noqa: F401

        self._pa_mod = pyaudio
        self.device = device
        self._err = ""

    def available(self) -> bool:
        return True

    def play(self, wav: Path, stop: threading.Event) -> tuple[bool, float]:
        pa = self._pa_mod.PyAudio()
        t0 = time.perf_counter()
        ok = True
        try:
            with wave.open(str(wav), "rb") as wf:
                kw = {}
                if self.device not in (None, "", "auto"):
                    kw["output_device_index"] = int(self.device)
                stream = pa.open(format=pa.get_format_from_width(wf.getsampwidth()),
                                 channels=wf.getnchannels(),
                                 rate=wf.getframerate(),
                                 output=True, frames_per_buffer=1024, **kw)
                try:
                    while True:
                        if stop.is_set():
                            ok = False
                            break
                        chunk = wf.readframes(1024)
                        if not chunk:
                            break
                        stream.write(chunk)
                finally:
                    stream.stop_stream()
                    stream.close()
        except Exception as exc:                              # noqa: BLE001
            self._err = str(exc)
            ok = False
        finally:
            pa.terminate()
        return ok, time.perf_counter() - t0

    def last_error(self) -> str:
        return self._err


class FfplayBackend:
    """Last-resort backend (ffplay ships with the ffmpeg package)."""

    name = "ffplay"

    def __init__(self, device: str = "") -> None:
        self.device = "" if device in ("", "auto") else device
        self.exe = shutil.which("ffplay") or ""

    def available(self) -> bool:
        return bool(self.exe)

    def play(self, wav: Path, stop: threading.Event) -> tuple[bool, float]:
        t0 = time.perf_counter()
        cmd = [self.exe, "-nodisp", "-autoexit", "-loglevel", "quiet", str(wav)]
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
        try:
            while proc.poll() is None:
                if stop.wait(0.05):
                    proc.terminate()
                    return False, time.perf_counter() - t0
        finally:
            if proc.poll() is None:                           # pragma: no cover
                proc.kill()
        return proc.returncode == 0, time.perf_counter() - t0

    def last_error(self) -> str:                              # pragma: no cover
        return ""


def _silent_wav(path: Path, seconds: float = 0.08) -> Path:
    """Tiny silent WAV used to probe whether an ALSA device can be opened."""
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(path), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(22050)
            wf.writeframes(b"\x00\x00" * int(22050 * seconds))
    return path


#: card ids/names that indicate an I2S DAC/amp or an I2S microphone HAT
_I2S_HINTS = ("i2s", "voicehat", "max98357", "max98357a", "snd_rpi", "simple",
              "hifiberry", "wm8960", "dac", "adau", "audioinjector", "inmp441")


def list_alsa_cards() -> list[dict]:
    """Parse ``/proc/asound/cards`` -> [{index, id, name, is_i2s}]."""
    cards: list[dict] = []
    try:
        text = Path("/proc/asound/cards").read_text(encoding="utf-8", errors="replace")
    except OSError:                                           # pragma: no cover
        return cards
    for line in text.splitlines():
        # " 2 [Headphones     ]: bcm2835_headpho - bcm2835 Headphones"
        m = re.match(r"\s*(\d+)\s+\[([^\]]*)\]:\s*(\S+)\s*-\s*(.*)", line)
        if not m:
            continue
        idx, card_id, driver, name = m.groups()
        blob = f"{card_id} {driver} {name}".lower()
        cards.append({"index": int(idx), "id": card_id.strip(),
                      "driver": driver.strip(), "name": name.strip(),
                      "is_i2s": any(h in blob for h in _I2S_HINTS)})
    return cards


def list_capture_devices() -> list[dict]:
    """Parse ``arecord -l`` -> [{card, device, name}] ([] when no mic exists)."""
    exe = shutil.which("arecord")
    if not exe:
        return []
    try:
        out = subprocess.run([exe, "-l"], capture_output=True, text=True,
                             timeout=10).stdout
    except Exception:                                         # noqa: BLE001
        return []
    devices: list[dict] = []
    for line in out.splitlines():
        m = re.match(r"card (\d+): (\S+) \[([^\]]*)\], device (\d+): ([^\[]*)",
                     line.strip())
        if m:
            devices.append({"card": int(m.group(1)), "id": m.group(2),
                            "name": m.group(3).strip(), "device": int(m.group(4)),
                            "pcm": m.group(5).strip()})
    return devices


def i2s_playback_devices() -> list[str]:
    """``plughw:N,0`` for every card that looks like an I2S DAC/amp."""
    return [f"plughw:{c['index']},0" for c in list_alsa_cards() if c["is_i2s"]]


def detect_device(cfg: Config, log: EventLog | None = None) -> str:
    """Return the first ALSA device that can actually be opened.

    Order: an explicit ``--audio-device``; then **I2S** cards (MAX98357A /
    googlevoicehat / HiFiBerry …, which is what this project's amp uses); then
    the configured fallbacks (3.5 mm jack, HDMI, ``default``).  Probing matters:
    on a headless Pi the ALSA ``default`` fails with ``audio open error: Unknown
    error 524`` while the 3.5 mm jack works.
    """
    if cfg.audio_device not in ("auto", "", None):
        return cfg.audio_device
    candidates: list[str] = []
    if cfg.audio_prefer_i2s:
        candidates += i2s_playback_devices()
    candidates += [c for c in cfg.audio_candidates if c not in candidates]
    probe = _silent_wav(Path(cfg.root) / "logs" / ".probe.wav")
    aplay = shutil.which("aplay") or "/usr/bin/aplay"
    if not Path(aplay).exists():
        return ""
    for dev in candidates:
        try:
            proc = subprocess.run([aplay, "-q", "-D", dev, str(probe)],
                                  capture_output=True, timeout=20)
        except Exception:                                     # noqa: BLE001
            continue
        if proc.returncode == 0:
            if log:
                log.emit("audio_device", device=dev, backend="aplay",
                         i2s=dev in i2s_playback_devices(),
                         detail="probe ok")
            return dev
    if log:
        log.emit("audio_device", device="", backend="none",
                 detail="no ALSA device could be opened; speech stays silent")
    return ""


def make_backend(cfg: Config, log: EventLog | None = None):
    """Pick a playback backend: pyaudio (if importable) -> aplay -> ffplay."""
    want = cfg.audio_backend
    if want in ("auto", "pyaudio"):
        try:
            dev = cfg.audio_device if cfg.audio_device not in ("auto", "") else None
            be = PyaudioBackend(dev)
            if be.available():
                if log:
                    log.emit("audio_backend", backend="pyaudio", device=dev or "default")
                return be
        except Exception as exc:                              # noqa: BLE001
            if want == "pyaudio" and log:
                log.emit("audio_backend", backend="pyaudio", error=str(exc))
    if want in ("auto", "aplay"):
        dev = detect_device(cfg, log)
        be = AplayBackend(dev)
        if be.available():
            if log:
                log.emit("audio_backend", backend="aplay", device=dev or "default")
            return be
    if want in ("auto", "ffplay"):
        be = FfplayBackend(cfg.audio_device)
        if be.available():
            if log:
                log.emit("audio_backend", backend="ffplay", device=be.device or "auto")
            return be
    if log:
        log.emit("audio_backend", backend="none",
                 detail="install alsa-utils (aplay) or python3-pyaudio for sound")
    return None

class AudioPlayer(threading.Thread):
    """Serialise speech items, alarm first, interruptible at any moment."""

    def __init__(self, cfg: Config, backend, log: EventLog) -> None:
        super().__init__(name="audio-player", daemon=True)
        self.cfg = cfg
        self.backend = backend
        self.log = log
        self._heap: list[Speech] = []
        self._cv = threading.Condition()
        self._counter = itertools.count()
        self._stop_ev = threading.Event()
        self._current: Speech | None = None
        self._current_stop = threading.Event()
        self.played = 0
        self.stopped = 0          # 被抢占/打断的播放也算“处理完”,否则 --ask 会等到超时
        self.spoken_s = 0.0
        self.skipped = 0
        self.backend_errors = 0
        self.last_error = ""

    # ------------------------------------------------------------------ api
    def submit(self, kind: str, wav: Path, text: str = "", tts_ms: float = 0.0) -> None:
        """Queue an utterance; alarms preempt chat speech right away."""
        prio = PRIO_ALERT if kind == "alert" else PRIO_CHAT
        item = Speech(prio, next(self._counter), kind=kind, wav=Path(wav),
                      text=text, tts_ms=tts_ms)
        with self._cv:
            heapq.heappush(self._heap, item)
            if prio == PRIO_ALERT and self._current is not None \
                    and self._current.priority > PRIO_ALERT:
                self._current_stop.set()          # cut the chat sentence short
            self.log.emit("speak_queued", speak_kind=kind, text=text, wav=str(wav),
                          queued=len(self._heap), priority=prio,
                          summary=f"(队列 {len(self._heap)})")
            self._cv.notify_all()

    def stop(self, kind: str | None = None) -> None:
        """Drop queued items of ``kind`` (all kinds when ``kind is None``)."""
        with self._cv:
            if kind is None:
                dropped = len(self._heap)
                self._heap.clear()
            else:
                keep = [s for s in self._heap if s.kind != kind]
                dropped = len(self._heap) - len(keep)
                self._heap = keep
            if self._current is not None and (kind is None or self._current.kind == kind):
                self._current_stop.set()
                self.log.emit("speak_stopped", speak_kind=self._current.kind,
                              text=self._current.text,
                              summary="(立即打断)" if kind is None else "")
            if dropped:
                self.log.emit("speak_dropped", count=dropped, speak_kind=kind or "all")
            self._cv.notify_all()

    @property
    def busy(self) -> bool:
        return self._current is not None

    @property
    def pending(self) -> int:
        """Number of utterances still waiting in the priority queue."""
        with self._cv:
            return len(self._heap)

    def drop_pending(self, kind: str | None = None) -> int:
        """Remove *queued* (not yet playing) utterances of ``kind``."""
        with self._cv:
            before = len(self._heap)
            self._heap = [s for s in self._heap if kind is not None and s.kind != kind] \
                if kind is not None else []
            removed = before - len(self._heap)
            if removed:
                self.log.emit("speak_dropped", count=removed,
                              speak_kind=kind or "all", reason="replaced by newer text")
            return removed

    def shutdown(self, timeout: float = 3.0) -> None:
        self._stop_ev.set()
        self.stop(None)
        with self._cv:
            self._cv.notify_all()
        self.join(timeout=timeout)

    # ---------------------------------------------------------------- inner
    def _next(self) -> Speech | None:
        with self._cv:
            while not self._heap and not self._stop_ev.is_set():
                self._cv.wait(0.2)
            if self._stop_ev.is_set():
                return None
            return heapq.heappop(self._heap)

    def run(self) -> None:                                    # noqa: D102
        while not self._stop_ev.is_set():
            item = self._next()
            if item is None:
                continue
            self._current = item
            self._current_stop = threading.Event()
            if self.backend is None or item.wav is None or not Path(item.wav).exists():
                self.skipped += 1
                self.log.emit("speak_skipped", speak_kind=item.kind, text=item.text,
                              reason="no audio backend" if self.backend is None
                              else "missing wav")
                self._current = None
                continue
            self.log.emit("speak_start", speak_kind=item.kind, text=item.text,
                          wav=str(item.wav), tts_ms=round(item.tts_ms, 1))
            ok, secs = self.backend.play(Path(item.wav), self._current_stop)
            interrupted = self._current_stop.is_set()
            self._current = None
            if ok:
                self.played += 1
                self.spoken_s += secs
            elif interrupted:
                self.stopped += 1
                self.spoken_s += secs
            else:
                self.backend_errors += 1
                self.last_error = self.backend.last_error() or "playback failed"
            self.log.emit("speak_done", speak_kind=item.kind, text=item.text,
                          played=ok, interrupted=interrupted,
                          seconds=round(secs, 2),
                          backend=getattr(self.backend, "name", "none"),
                          summary=f"({secs:.1f}s{'  被打断' if interrupted else ''})")

    # --------------------------------------------------------------- stats
    def stats(self) -> dict:
        return {"backend": getattr(self.backend, "name", "none"),
                "device": getattr(self.backend, "device", ""),
                "played": self.played,
                "stopped": self.stopped,
                "spoken_s": round(self.spoken_s, 2),
                "skipped": self.skipped,
                "backend_errors": self.backend_errors,
                "last_error": self.last_error}
