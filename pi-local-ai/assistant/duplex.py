"""Full-duplex audio I/O for the online path (PortAudio / ``sounddevice``).

Why a separate layer
--------------------
The local engine records with ``arecord`` and plays with ``aplay``; a cloud
session needs *one* device opened for capture **and** playback at the same
time, with 20 ms frames and no process spawn per chunk.  PortAudio does that,
but this voiceHAT card has two quirks that are handled here:

* it only accepts **48 kHz** (16 kHz is rejected by ALSA, ``paInvalidSampleRate``),
  so the cloud's 16 kHz stream is produced by a polyphase decimation here and
  the 24 kHz TTS stream is interpolated 2x for playback;
* it has no ALSA capture gain and emits a DC pop when powered on, so the
  software gain and the fade-in from :class:`~assistant.config.Config` are
  applied to every block, exactly like ``mic.apply_gain_wav`` does for WAVs.

Everything is 16-bit mono: 48 kHz in both directions, 16 kHz toward the cloud.

Device names
------------
``--doubao-audio-device`` is usually filled with an ALSA name copied from
``arecord -l``/``alsamixer`` (``plughw:2,0``), but PortAudio only lists hardware
as ``<card name> (hw:2,0)`` — ``plughw:`` never appears in
``sd.query_devices()``, so :func:`parse_alsa_alias` translates it before
matching.  The other trap is exclusivity: while another process holds the
capture PCM, PortAudio reports ``max_input_channels=0`` for that card, which
used to surface as a misleading "没有可用的 48 kHz 双向音频设备"; the error now
names the process (and its systemd unit) that is holding it.
"""

from __future__ import annotations

import contextlib
import glob
import math
import os
import queue
import re
import sys
import threading
import time
import wave
from pathlib import Path

from .config import Config

RATE = 48000                     # device rate (fixed by the voiceHAT card)
CLOUD_RATE = 16000               # what the dialogue server expects
BLOCK_FRAMES = 960               # 20 ms at 48 kHz
BLOCK_BYTES = BLOCK_FRAMES * 2
DECIM = RATE // CLOUD_RATE       # 3
CLOUD_FRAME_BYTES = CLOUD_RATE * 2 * 20 // 1000      # 640
WAKE_BLOCK_BYTES = CLOUD_RATE * 2 * 100 // 1000      # 3200 (Vosk likes 100 ms)

# numpy/scipy are imported through _dsp() *before* the streams start: doing it
# inside the PortAudio callback costs ~1 s on a Pi and overruns the ALSA ring
# buffer, which silently kills the stream after the first block.
np = None
resample_poly = None


def _dsp():
    """Return ``(numpy, scipy.signal.resample_poly)``, importing them once."""
    global np, resample_poly
    if np is None:
        try:
            import numpy as _np
            from scipy.signal import resample_poly as _rp
        except Exception as exc:                             # noqa: BLE001
            raise AudioIOError(
                "在线语音的重采样需要 numpy + scipy："
                f"./.venv/bin/pip install numpy scipy（{exc}）") from exc
        np, resample_poly = _np, _rp
    return np, resample_poly


class AudioIOError(RuntimeError):
    """PortAudio/sounddevice is missing or the card cannot be opened."""


def import_sounddevice():
    """Import ``sounddevice`` with an actionable error message."""
    try:
        import sounddevice as sd
    except Exception as exc:                                 # noqa: BLE001
        raise AudioIOError(
            "全双工音频需要 sounddevice + PortAudio："
            "sudo apt install libportaudio2 && "
            f"./.venv/bin/pip install sounddevice（{exc}）") from exc
    return sd


class StreamResampler:
    """Chunk-continuous ``resample_poly``: filter context is carried across calls.

    ``resample_poly`` zero-pads **both** ends of whatever array it is handed, so
    calling it once per network/TTS chunk makes the signal fade toward zero at
    *every* chunk boundary.  Measured here on a 440 Hz 24 kHz tone (amplitude
    12 000) cut into server-sized chunks, the step between the last sample of one
    chunk and the first of the next was **5 560–6 053** LSB while the waveform's
    own steepest slope is **691** LSB.  At 10–50 chunks/s that is a click train:
    the buzz / "滋滋" that rides on cloud TTS and makes the voice sound electric.

    Streaming form used here: keep the last ``tail`` **input** samples and always
    resample ``history + backlog``, where the backlog holds the input that has
    not been emitted yet.  Only the interior window is trustworthy -- it sees
    ``tail`` real samples on *both* sides -- so exactly the window
    ``[hoff, hoff + take)`` is taken (``hoff = tail * up // down``).
    ``tail`` input samples are therefore always held back as right context: a
    constant latency of 0.4–0.6 ms (far below one audio block) in exchange for a
    sample-exact, phase-continuous stream.  Each call still returns exactly
    ``len(x) * up // down`` samples, the contract the 20 ms / 640-byte frame
    arithmetic in this module relies on.

    The window advance is derived from the *output* count (``covered = take *
    down // up``), never from the chunk length: a chunk that is not a multiple of
    ``down`` (e.g. 481 frames decimated 1/3) would otherwise walk the input
    pointer past the samples the filter still needs and drift one input sample
    per call.  Any leftover input simply stays in the backlog for the next call.

    One instance per direction and per thread (the PortAudio input callback and
    the playback thread each own theirs); never share one instance.
    """

    def __init__(self, up: int, down: int, tail: int = 0) -> None:
        np_, resample = _dsp()
        self._np = np_
        self._resample = resample
        self.up = max(1, int(up))
        self.down = max(1, int(down))
        self.bypass = self.up == self.down
        # scipy.signal.resample_poly's default filter is 10*max(up, down) taps
        # per side; keep that much (rounded up to a multiple of ``down`` so that
        # ``hoff`` is an exact integer number of output samples).
        half = 10 * max(self.up, self.down)
        half = -(-half // self.down) * self.down
        if tail and int(tail) > half:
            half = int(tail) // self.down * self.down
        self.tail = 0 if self.bypass else half
        self.hoff = self.tail * self.up // self.down
        self.reset()

    def reset(self) -> None:
        """Forget all state (fresh stream, e.g. after reopening the device)."""
        np_ = self._np
        self._history = np_.zeros(self.tail, dtype=np_.float32)
        # Pre-roll of ``tail`` zeros so the very first call can already emit its
        # full ``len(x) * up // down`` samples: from then on ``tail`` input
        # samples are always held back as right context (0.4-0.6 ms of latency,
        # and the last ``tail`` samples of the stream are never emitted -- far
        # below one audio block either way).
        self._backlog = np_.zeros(self.tail, dtype=np_.float32)
        self._outq = np_.zeros(0, dtype=np_.float32)

    def process(self, x):
        """Resample one chunk as if the whole stream had been resampled at once."""
        np_ = self._np
        x = np_.asarray(x, dtype=np_.float32)
        if x.size == 0:
            return np_.zeros(0, dtype=np_.float32)
        if self.bypass:
            return x
        expected = x.size * self.up // self.down
        self._backlog = np_.concatenate((self._backlog, x))
        m = self._backlog.size - self.tail      # samples that have right context
        if m > 0 and expected > 0:
            # Input consumed by ``expected`` output samples (phase-exact: the
            # input pointer advances by exactly what the emitted output covers,
            # so chunks that are not a multiple of ``down`` cannot drift).
            covered = min(expected * self.down // self.up, m)
            buf = np_.concatenate((self._history, self._backlog))
            y = self._resample(buf, self.up, self.down).astype(np_.float32)
            take = covered * self.up // self.down
            self._outq = np_.concatenate((self._outq,
                                          y[self.hoff:self.hoff + take]))
            self._history = np_.concatenate(
                (self._history, self._backlog[:covered]))[-self.tail:]
            self._backlog = self._backlog[covered:]
        if self._outq.size >= expected:
            out = self._outq[:expected]
            self._outq = self._outq[expected:]
            return out
        # Only when a tiny chunk cannot fill one frame (e.g. < one ``down`` block).
        out = np_.concatenate((self._outq, np_.zeros(
            expected - self._outq.size, dtype=np_.float32)))
        self._outq = np_.zeros(0, dtype=np_.float32)
        return out


#: ``plughw:2,0`` / ``hw:2,0`` / ``2,0`` -> ALSA card/device numbers.
ALSA_ALIAS_RE = re.compile(r"^(?:plug)?hw:(\d+)(?:\s*,\s*(\d+))?$", re.IGNORECASE)

#: PortAudio device names look like ``... Google voiceHAT (hw:2,0)``.
HW_NAME_RE = re.compile(r"\(hw:(\d+),(\d+)\)")


def native_hw_params(device_name: str, capture: bool = False) -> dict[str, str]:
    """What the card *itself* accepts: ``FORMAT``/``CHANNELS``/``RATE``.

    Read from ``/proc/asound/card<N>/pcm<M>[cp]/sub0/hw_params``, which only
    contains real values while the PCM is open -- exactly when this is called
    from :meth:`DuplexAudio.open_output`.  Best effort: an empty dict means
    "unknown", never an error (the I2S card reports a single hard-wired
    combination, e.g. ``S32_LE / 2 ch / 48000 Hz``).
    """
    match = HW_NAME_RE.search(str(device_name or ""))
    if match is None:
        return {}
    card, dev = int(match.group(1)), int(match.group(2))
    path = Path(f"/proc/asound/card{card}/pcm{dev}{'c' if capture else 'p'}"
                "/sub0/hw_params")
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    fields: dict[str, str] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        key, value = key.strip().lower(), value.strip()
        if key not in ("format", "channels", "rate", "sample_bits"):
            continue
        # ``rate`` is printed as ``48000 (48000/1)`` -- keep the bare number.
        value = value.split()[0] if value.split() else ""
        if value and value != "closed":
            fields[key] = value
    return fields


#: Names that ALSA/PortAudio resolve internally instead of listing them as cards.
ALSA_PSEUDO = ("default", "sysdefault", "pulse", "dmix", "null")


def parse_alsa_alias(name: str) -> tuple[int, int] | None:
    """Turn ``plughw:2,0`` / ``hw:2,0`` into ``(card, device)``; ``None`` if not one.

    PortAudio names hardware ``<card> (hw:2,0)`` — the ``plughw:`` spelling that
    ``arecord``/``aplay``/ALSA config files use is *never* in
    ``sd.query_devices()``, so a plain substring match on it always fails.
    """
    match = ALSA_ALIAS_RE.match(str(name or "").strip())
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2) or 0)


def _pid_label(pid: int) -> str:
    """``"pid 8720 /usr/bin/arecord …（pi-local-ai.service）"`` for an owner."""
    argv: list[str] = []
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            argv = [a.decode("utf-8", "replace") for a in fh.read().split(b"\0") if a]
    except OSError:
        return f"pid {pid}"
    cmd = " ".join(argv)[:80]
    unit = ""
    try:
        with open(f"/proc/{pid}/cgroup", "r", encoding="utf-8") as fh:
            match = re.search(r"([\w@.:\-]+\.service)", fh.read())
            if match:
                unit = match.group(1)
    except OSError:
        pass
    return f"pid {pid} {cmd}" + (f"（{unit}）" if unit else "")


def capture_blockers() -> list[str]:
    """Describe capture PCMs that another process currently holds open.

    PortAudio probes every PCM when it initialises and reports
    ``max_input_channels=0`` for a card whose capture is busy, so "the always-on
    service still owns the microphone" shows up as "no duplex device" unless we
    read ``/proc/asound`` ourselves.
    """
    blockers: list[str] = []
    for info in sorted(glob.glob("/proc/asound/card*/pcm*c/info")):
        fields: dict[str, str] = {}
        try:
            with open(info, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    key, sep, value = line.partition(":")
                    if sep:
                        fields[key.strip()] = value.strip()
        except OSError:
            continue
        if fields.get("subdevices_avail", "") != "0":
            continue                                   # free, not the culprit
        pid = ""
        status = info[: -len("/info")] + "/sub0/status"
        try:
            with open(status, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if line.startswith("owner_pid"):
                        pid = line.partition(":")[2].strip()
                        break
        except OSError:
            pass
        who = _pid_label(int(pid)) if pid.isdigit() else "某个进程"
        blockers.append(f"card {fields.get('card', '?')} 的采集 PCM 被 {who} 占用")
    return blockers


def duplex_hint(blockers: list[str] | None = None) -> str:
    """``（…被占用；先 systemctl --user stop …）`` or ``""`` when the mic is free."""
    held = capture_blockers() if blockers is None else blockers
    if not held:
        return ""
    return ("（" + "；".join(held) +
            "；麦克风是独占的，先 systemctl --user stop pi-local-ai 或结束该进程）")


def refresh_portaudio() -> None:
    """Re-enumerate ALSA devices after a busy card was released.

    PortAudio caches the channel counts it saw at ``Pa_Initialize``, so a router
    that started while the microphone was busy keeps seeing
    ``max_input_channels=0`` and would never recover through its 10 s retry.
    """
    sd = import_sounddevice()
    for call in ("_terminate", "_initialize"):
        try:
            getattr(sd, call)()
        except Exception:                                    # noqa: BLE001
            return


_QUIET_LOCK = threading.Lock()


@contextlib.contextmanager
def _quiet_portaudio():
    """Hide PortAudio's C-level ``Expression 'ret' failed`` lines while probing.

    A busy PCM makes ``check_input_settings`` fail, and PortAudio reports that on
    ``stderr`` from C before raising; the caller prints a proper Chinese
    explanation right after, so the raw lines are only noise in
    ``logs/assistant-service.log``.
    """
    saved = null = None
    with _QUIET_LOCK:
        try:
            sys.stderr.flush()
            saved = os.dup(2)
            null = os.open(os.devnull, os.O_WRONLY)
            os.dup2(null, 2)
        except OSError:
            for fd in (saved, null):
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            saved = null = None
        try:
            yield
        finally:
            if saved is not None:
                try:
                    os.dup2(saved, 2)
                except OSError:
                    pass
                os.close(saved)
            if null is not None:
                os.close(null)


def find_duplex_device(prefer: str = "auto") -> int:
    """Return a PortAudio index that can capture *and* play at 48 kHz.

    ``prefer`` accepts ``auto``, a PortAudio index (``"1"``), an ALSA PCM name
    (``plughw:2,0`` / ``hw:2,0``, translated by :func:`parse_alsa_alias`), or a
    case-insensitive name fragment (``voicehat``).  ``auto`` picks the first
    device whose name contains ``voicehat`` and that really opens at 48 kHz in
    both directions, so HDMI / the 3.5 mm jack can never win.
    """
    sd = import_sounddevice()
    try:
        return _find_duplex_device(sd, prefer)
    except AudioIOError:
        # Recover from "PortAudio started while the card was busy": one refresh,
        # then the real error (with the holder's PID) is raised.
        refresh_portaudio()
        return _find_duplex_device(sd, prefer)


def _find_duplex_device(sd, prefer: str) -> int:
    """Device search shared by :func:`find_duplex_device` (``sd`` pre-imported).

    The same card can only be opened by one process at a time, so when capture
    yields nothing the error names the holder (see :func:`capture_blockers`).
    """
    devices = list(sd.query_devices())
    want = str(prefer or "auto").strip()
    low = want.lower()

    def name_of(index: int) -> str:
        return str(devices[index].get("name", ""))

    def problem(index: int) -> str:
        """``""`` when ``index`` really does 48 kHz mono in+out, else why not."""
        dev = devices[index]
        if int(dev.get("max_input_channels", 0)) < 1:
            return "没有采集通道"
        if int(dev.get("max_output_channels", 0)) < 1:
            return "没有播放通道"
        for label, check in (("采集", sd.check_input_settings),
                             ("播放", sd.check_output_settings)):
            try:
                with _quiet_portaudio():
                    check(device=index, channels=1, samplerate=RATE,
                          dtype="int16")
            except Exception as exc:                         # noqa: BLE001
                return f"{label}不支持 48 kHz 单声道（{exc}）"
        return ""

    def pick_auto() -> int:
        # Explicitly prefer the voiceHAT card: HDMI and the 3.5 mm jack are
        # playback-only, and a USB mic would not give us the amp output.
        for keywords in (("voicehat",), ("googlevoice", "i2s", "soundcard", "usb audio")):
            for index in range(len(devices)):
                name = name_of(index).lower()
                if any(key in name for key in keywords) and not problem(index):
                    return index
        for index in range(len(devices)):
            if not problem(index):
                return index
        raise AudioIOError("没有可用的 48 kHz 双向音频设备" + duplex_hint())

    if low in ("", "auto"):
        return pick_auto()
    if low in ALSA_PSEUDO:
        return pick_auto()                     # never listed by PortAudio

    digital_note = ""
    if low.isdigit():
        index = int(low)
        if index < len(devices):
            why = problem(index)
            if not why:
                return index
            digital_note = (f"PortAudio 索引 {index}（{name_of(index)}）"
                            f"不可用：{why}；")
        else:
            digital_note = f"PortAudio 只有 {len(devices)} 个设备，没有索引 {index}；"

    alsa = parse_alsa_alias(want)
    if alsa is None and low.isdigit():
        alsa = (int(low), 0)                   # same number, now as ALSA card
    if alsa is not None:
        card, sub = alsa
        order: list[int] = []
        for needle in (f"(hw:{card},{sub})", f"(hw:{card},"):
            for index in range(len(devices)):
                if needle in name_of(index).lower() and index not in order:
                    order.append(index)
        if card < len(devices) and card not in order:
            order.append(card)                 # bare Pi: PA index == ALSA card
        reasons = [f"[{i}] {name_of(i)}：{problem(i)}"
                   for i in order if problem(i)]
        for index in order:
            if not problem(index):
                return index
        detail = "；".join(reasons) or "PortAudio 没有列出这张卡"
        raise AudioIOError(digital_note
                           + f"ALSA 设备 hw:{card},{sub} 不可用（{detail}）"
                           + duplex_hint())

    matches = [index for index in range(len(devices))
               if low in name_of(index).lower()]
    for index in matches:
        if not problem(index):
            return index
    detail = "；".join(f"[{i}] {name_of(i)}：{problem(i)}" for i in matches)
    raise AudioIOError(
        f"找不到名称包含 {prefer!r} 的双向音频设备" +
        (f"（{detail}）" if detail else "") + duplex_hint())


class DuplexAudio:
    """One capture stream (+ a lazily opened playback stream).

    The input stream stays open while idle so the wake spotter keeps working;
    the output stream is opened only while a cloud reply is expected, which
    leaves the ALSA playback node free for local ``aplay`` alarms otherwise.
    """

    def __init__(self, cfg: Config, log=None, device: str | None = None) -> None:
        self.cfg = cfg
        self.log = log
        self.requested_device = device or getattr(cfg, "doubao_audio_device", "auto")
        self.device: int | None = None
        self.device_name = ""
        self._sd = None
        self._in = None
        self._out = None
        self._out_lock = threading.Lock()
        self._out_buf = bytearray()
        self._mic_q: queue.Queue[bytes] = queue.Queue(maxsize=48)
        self._wake_q: queue.Queue[bytes] = queue.Queue(maxsize=24)
        self._wake_buf = bytearray()
        self._gain = max(0.25, min(16.0, float(getattr(cfg, "mic_gain", 1.0))))
        self._settle_frames = int(RATE * max(0.0, float(
            getattr(cfg, "mic_settle_ms", 0.0))) / 1000.0)
        self._frames_seen = 0
        self.dropped_frames = 0
        self.callback_errors = 0
        self.underruns = 0
        self.played_bytes = 0
        self.captured_bytes = 0
        self.last_status = ""
        # Chunk-continuous resamplers: one per direction, one thread each.
        # ``_in_rs`` 48 kHz -> 16 kHz (PortAudio callback), ``_out_rs`` 24 kHz ->
        # 48 kHz (playback thread).  See :class:`StreamResampler` for why a
        # per-chunk ``resample_poly`` call is audible as a buzz.
        self._in_rs: StreamResampler | None = None
        self._out_rs: StreamResampler | None = None
        # 2x interpolation overshoots the input peak by up to ~1-2 dB on dense
        # program material; without headroom those samples clip (harsh "电音").
        headroom = float(getattr(cfg, "playback_headroom_db", 1.0) or 0.0)
        self._play_gain = float(10.0 ** (-max(0.0, min(12.0, headroom)) / 20.0))
        self.playback_peak = 0.0
        self.playback_clipped = 0
        self._clip_logged = False

    # ------------------------------------------------------------- lifecycle
    def _warm_dsp(self) -> None:
        """Import numpy/scipy and build the filters off the audio thread."""
        np_, resample = _dsp()
        resample(np_.zeros(BLOCK_FRAMES, dtype=np_.float32), 1, DECIM)
        resample(np_.zeros(480, dtype=np_.float32), 2, 1)
        if self._in_rs is None:
            self._in_rs = StreamResampler(1, DECIM)
        if self._out_rs is None:
            self._out_rs = StreamResampler(2, 1)

    def open_input(self) -> "DuplexAudio":
        self._warm_dsp()
        self._sd = import_sounddevice()
        if self.device is None:
            self.device = find_duplex_device(self.requested_device)
        try:
            d = self._sd.query_devices(self.device)
        except Exception:                                    # noqa: BLE001
            d = {}
        self.device_name = str(d.get("name", self.device))
        try:
            self._in = self._sd.RawInputStream(
                device=self.device, samplerate=RATE, channels=1, dtype="int16",
                blocksize=BLOCK_FRAMES, latency="high", callback=self._on_input)
            self._in.start()
        except Exception as exc:                             # noqa: BLE001
            raise AudioIOError(
                f"打开麦克风失败（设备 {self.device} {self.device_name}）: {exc}"
                + duplex_hint()) from exc
        return self

    def open_output(self) -> None:
        if self._out is not None:
            return
        self._warm_dsp()
        if self._sd is None:
            self._sd = import_sounddevice()
        if self.device is None:
            self.device = find_duplex_device(self.requested_device)
        if not self.device_name:
            try:
                self.device_name = str(self._sd.query_devices(self.device)
                                       .get("name", self.device))
            except Exception:                                # noqa: BLE001
                self.device_name = str(self.device)
        try:
            self._out = self._sd.RawOutputStream(
                device=self.device, samplerate=RATE, channels=1, dtype="int16",
                blocksize=BLOCK_FRAMES, latency="high", callback=self._on_output)
            self._out.start()
        except Exception as exc:                             # noqa: BLE001
            self._out = None
            raise AudioIOError(f"打开扬声器失败: {exc}" + duplex_hint()) from exc
        self._log_output_params(self._out)

    def _log_output_params(self, stream) -> None:
        """Record what PortAudio negotiated next to the card's native params.

        The I2S card is hard-wired to a single combination (on this Pi:
        ``S32_LE / 2 ch / 48000 Hz``) while we ask for 48 kHz mono int16.
        PortAudio's ALSA backend accepts that (verified with
        ``sd.check_output_settings``) and converts through ALSA's ``plug``
        layer: S16 -> S32 is an exact bit shift and mono -> 2 slots duplicates
        the signal, so **no rate conversion and no quality loss** happen there.
        Logging both makes a future mismatch obvious instead of audible.
        """
        if self.log is None:
            return
        native = native_hw_params(self.device_name) or {}
        try:
            emit = self.log.emit
        except AttributeError:                               # pragma: no cover
            return
        try:
            emit(
                "audio_params",
                device=self.device,
                name=self.device_name,
                samplerate=int(getattr(stream, "samplerate", RATE)),
                channels=int(getattr(stream, "channels", 1)),
                dtype=str(getattr(stream, "dtype", "int16")),
                native=native or None,
                headroom_db=round(20.0 * math.log10(1.0 / self._play_gain), 2)
                if self._play_gain else 0.0,
                summary=(f"{RATE // 1000} kHz 单声道 int16 → "
                         f"{native.get('format', '未知格式')} "
                         f"{native.get('channels', '?')}ch "
                         f"{native.get('rate', '?')}Hz"))
        except Exception:                                    # noqa: BLE001
            pass                                             # logging never breaks audio


    def close(self) -> None:
        for attr in ("_in", "_out"):
            stream = getattr(self, attr)
            setattr(self, attr, None)
            if stream is None:
                continue
            # abort() first: stop() blocks until the callback returns, and a
            # callback that died leaves the stream in a state that never does.
            for call in (stream.abort, stream.close):
                try:
                    call()
                except Exception:                            # noqa: BLE001
                    pass
        with self._out_lock:
            self._out_buf.clear()

    def close_output(self) -> None:
        """Free the ALSA playback node (local ``aplay`` needs it)."""
        out, self._out = self._out, None
        if out is not None:
            for call in (out.abort, out.close):
                try:
                    call()
                except Exception:                            # noqa: BLE001
                    pass
        with self._out_lock:
            self._out_buf.clear()
        # Start the next session with an empty filter (no leftover half-filled
        # window), so the first block is not prefixed with the last one's tail.
        if self._out_rs is not None:
            self._out_rs.reset()

    @property
    def input_open(self) -> bool:
        return self._in is not None

    @property
    def output_open(self) -> bool:
        return self._out is not None

    # ----------------------------------------------------------------- input
    def _on_input(self, indata, frames, time_info, status) -> None:
        if status:
            self.last_status = str(status)
        # Any exception here would make PortAudio abort the whole stream, so the
        # audio thread must never propagate one.
        try:
            self._handle_block(bytes(indata))
        except Exception as exc:                             # noqa: BLE001
            self.callback_errors += 1
            self.last_status = f"{type(exc).__name__}: {exc}"

    def _handle_block(self, raw: bytes) -> None:
        self.captured_bytes += len(raw)
        pcm = self._to_cloud_16k(raw)
        if not pcm:
            return
        try:
            self._mic_q.put_nowait(pcm)
        except queue.Full:
            try:
                self._mic_q.get_nowait()
                self._mic_q.put_nowait(pcm)
            except queue.Empty:
                pass
            self.dropped_frames += 1

        self._wake_buf.extend(pcm)
        while len(self._wake_buf) >= WAKE_BLOCK_BYTES:
            block = bytes(self._wake_buf[:WAKE_BLOCK_BYTES])
            del self._wake_buf[:WAKE_BLOCK_BYTES]
            try:
                self._wake_q.put_nowait(block)
            except queue.Full:
                try:
                    self._wake_q.get_nowait()
                    self._wake_q.put_nowait(block)
                except queue.Empty:
                    pass

    def _to_cloud_16k(self, raw: bytes) -> bytes:
        """48 kHz S16 -> gain/fade -> 16 kHz S16 (exactly 320 samples)."""
        np_, resample = _dsp()
        x = np_.frombuffer(raw, dtype="<i2").astype(np_.float32)
        if x.size == 0:
            return b""
        if self._gain != 1.0:
            x *= self._gain
        if self._frames_seen < self._settle_frames:
            start = self._frames_seen
            n = x.size
            idx = np_.arange(start, start + n, dtype=np_.float32)
            x *= np_.clip(idx / max(1.0, float(self._settle_frames)), 0.0, 1.0)
        self._frames_seen += x.size
        np_.clip(x, -32768.0, 32767.0, out=x)
        if self._in_rs is not None:
            y = self._in_rs.process(x)            # continuous across blocks
        elif DECIM > 1:
            y = resample(x, 1, DECIM).astype(np_.float32)
        else:
            y = x
        return np_.clip(y, -32768.0, 32767.0).astype("<i2").tobytes()

    def get_frame(self, timeout: float = 0.0) -> bytes | None:
        """Return one 640-byte 16 kHz frame, or ``None`` if none is queued."""
        try:
            if timeout:
                return self._mic_q.get(timeout=timeout)
            return self._mic_q.get_nowait()
        except queue.Empty:
            return None

    def get_wake_block(self, timeout: float = 0.2) -> bytes | None:
        """Return one 100 ms 16 kHz block for the Vosk spotter."""
        try:
            if timeout:
                return self._wake_q.get(timeout=timeout)
            return self._wake_q.get_nowait()
        except queue.Empty:
            return None

    def flush_input(self) -> int:
        """Drop queued microphone frames (call before sending a new session)."""
        dropped = 0
        while True:
            try:
                self._mic_q.get_nowait()
                dropped += 1
            except queue.Empty:
                break
        while True:
            try:
                self._wake_q.get_nowait()
            except queue.Empty:
                break
        self._wake_buf.clear()
        return dropped

    # ---------------------------------------------------------------- output
    def _on_output(self, outdata, frames, time_info, status) -> None:
        if status:
            self.last_status = str(status)
        need = frames * 2
        with self._out_lock:
            if len(self._out_buf) >= need:
                chunk = bytes(self._out_buf[:need])
                del self._out_buf[:need]
            else:
                chunk = bytes(self._out_buf)
                self._out_buf.clear()
                if not chunk:
                    self.underruns += 1
        if len(chunk) < need:
            chunk += b"\x00" * (need - len(chunk))
        outdata[:] = chunk

    def _enqueue(self, y) -> int:
        """Headroom -> int16 -> playback buffer (shared by both play paths).

        ``playback_peak`` / ``playback_clipped`` are kept as diagnostics so a
        too-hot TTS signal shows up in the log instead of only in the ear.
        """
        np_, _ = _dsp()
        y = np_.asarray(y, dtype=np_.float32)
        if self._play_gain != 1.0:
            y = y * self._play_gain
        peak = float(np_.max(np_.abs(y))) if y.size else 0.0
        if peak > self.playback_peak:
            self.playback_peak = peak
        over = int(np_.count_nonzero((y > 32767.0) | (y < -32768.0)))
        if over:
            self.playback_clipped += over
            if self.log is not None and not self._clip_logged:
                self._clip_logged = True
                peak_db = round(20.0 * math.log10(max(peak, 1.0) / 32768.0), 2)
                try:
                    self.log.emit(
                        "audio_clip", samples=over, peak_db=peak_db,
                        headroom_db=round(20.0 * math.log10(1.0 / self._play_gain), 2)
                        if self._play_gain else 0.0,
                        summary=f"播放信号削波 {over} 个样本（峰值 {peak_db} dBFS）")
                except Exception:                            # noqa: BLE001
                    pass
        np_.clip(y, -32768.0, 32767.0, out=y)
        data = y.astype("<i2").tobytes()
        with self._out_lock:
            self._out_buf.extend(data)
            self.played_bytes += len(data)
        return len(data)

    def play_pcm24k(self, pcm: bytes) -> int:
        """Resample 24 kHz server TTS to 48 kHz and queue it for playback.

        The resampler **keeps its filter state between chunks**.  Resampling each
        network chunk on its own made the signal drop to zero at every chunk edge
        (measured: 5 560-6 053 LSB steps where the waveform's own steepest slope
        is 691 LSB), which is heard as the buzz / "滋滋" on cloud TTS -- see
        :class:`StreamResampler`.
        """
        if len(pcm) % 2:
            pcm = pcm[:-1]
        if not pcm:
            return 0
        np_, resample = _dsp()
        x = np_.frombuffer(pcm, dtype="<i2").astype(np_.float32)
        if self._out_rs is not None:
            y = self._out_rs.process(x)
        else:
            y = resample(x, 2, 1).astype(np_.float32)
        return self._enqueue(y)

    def play_wav(self, path: str | Path) -> float:
        """Queue a WAV file (mono 16-bit, any rate) for playback."""
        p = Path(path)
        with wave.open(str(p), "rb") as wf:
            if wf.getsampwidth() != 2 or wf.getnchannels() != 1:
                raise AudioIOError(f"{p.name} 不是 16-bit 单声道 WAV")
            rate = wf.getframerate()
            raw = wf.readframes(wf.getnframes())
        np_, resample = _dsp()
        x = np_.frombuffer(raw, dtype="<i2").astype(np_.float32)
        if rate != RATE:
            # One whole file: a single polyphase pass, no chunk boundaries here.
            from math import gcd
            common = gcd(RATE, rate)
            x = resample(x, RATE // common, rate // common).astype(np_.float32)
            rate = RATE
        queued = self._enqueue(x)
        return queued / float(rate * 2)

    def pending_bytes(self) -> int:
        with self._out_lock:
            return len(self._out_buf)

    def pending_seconds(self) -> float:
        return self.pending_bytes() / float(RATE * 2)

    def clear_playback(self) -> int:
        """Drop everything not yet sent to the DAC (barge-in)."""
        with self._out_lock:
            dropped = len(self._out_buf)
            self._out_buf.clear()
        # The resampler holds `tail` samples (0.4-0.6 ms) of the cut-off
        # utterance as right context; without this they would be glued to the
        # front of the next answer as a tiny stale blip.
        if self._out_rs is not None:
            self._out_rs.reset()
        return dropped

    def wait_idle(self, timeout: float = 10.0) -> bool:
        """Block until the queued playback has been consumed."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.pending_bytes() == 0:
                time.sleep(0.05)                 # let the last block reach the DAC
                return True
            time.sleep(0.02)
        return False
