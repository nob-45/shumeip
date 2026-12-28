"""Microphone capture + signal analysis (INMP441 / any ALSA capture device).

What this module does **not** do: speech recognition.  Recognition lives in
:mod:`assistant.asr` (one WAV -> text) and :mod:`assistant.wake` (continuous
keyword spotting); this module is the hardware/capture layer that records a
WAV, measures it and reports whether the I2S mic actually works (level, noise
floor, clipping, left/right channel).

Capture goes through ``arecord`` (alsa-utils, no extra Python packages and no
portaudio).  INMP441 is an I2S mic that only drives the **left** channel when
its L/R pin is tied to GND, so we record 2 channels and analyse both.
"""

from __future__ import annotations

import array
import math
import select
import shutil
import subprocess
import time
import wave
from collections import deque
from pathlib import Path

from .audio import list_capture_devices
from .config import Config


class MicUnavailable(RuntimeError):
    """No capture device (or arecord missing) -- with an actionable message."""


def pick_capture_device(cfg: Config) -> str:
    """Return an ALSA capture device: explicit, else the first available."""
    if cfg.mic_device not in ("auto", "", None):
        return cfg.mic_device
    devices = list_capture_devices()
    if not devices:
        raise MicUnavailable(
            "没有录音设备（arecord -l 为空）。I2S 麦克风需要先启用声卡overlay："
            "sudo ./tools/enable_i2s.sh 然后重启；详见 README §7")
    # prefer a card whose name looks like I2S
    for d in devices:
        if any(h in (d["id"] + d["name"]).lower()
               for h in ("voicehat", "i2s", "inmp", "simple", "max98357")):
            return f"plughw:{d['card']},{d['device']}"
    d = devices[0]
    return f"plughw:{d['card']},{d['device']}"


def record(cfg: Config, seconds: float | None = None, out: Path | None = None,
           device: str | None = None) -> dict:
    """Record ``seconds`` of audio and return ``{path, device, seconds, ...}``."""
    exe = shutil.which("arecord")
    if not exe:
        raise MicUnavailable("缺少 arecord（sudo apt install alsa-utils）")
    secs = float(seconds if seconds is not None else cfg.mic_seconds)
    # arecord's -d takes an INTEGER number of seconds ("3.0" is rejected)
    dur = max(1, int(round(secs)))
    dev = device or pick_capture_device(cfg)
    path = Path(out) if out else (Path(cfg.root) / "logs" / f"mic-{int(time.time())}.wav")
    path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [exe, "-D", dev, "-c", str(cfg.mic_channels), "-r", str(cfg.mic_rate),
           "-f", "S32_LE", "-d", str(dur), str(path)]
    t0 = time.perf_counter()
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=dur + 30)
    wall = time.perf_counter() - t0
    if proc.returncode != 0 or not path.exists():
        raise MicUnavailable(f"arecord 失败（{dev}）：{proc.stderr.strip()[:300]}")
    return {"path": str(path), "device": dev, "requested_s": secs,
            "wall_s": round(wall, 2), "cmd": " ".join(cmd)}


def apply_gain_wav(path: str | Path, gain: float,
                   settle_ms: float = 0.0) -> float:
    """Multiply every PCM sample in ``path`` by ``gain`` (in place).

    INMP441 is a quiet digital mic and the voiceHAT card exposes no ALSA
    capture-volume control, so sensitivity has to be adjusted in software.

    Two details make the difference between "audible" and "barely there"
    (both measured on ``plughw:2,0``):

    * ``settle_ms`` fades in the first milliseconds.  The card emits a
      power-on DC pop whose peak is up to 28 000 (-1 dBFS) while the room
      sits at ~100; without the fade the peak limiter below sees 28 000 and
      quietly reduces a requested 3.0x gain to ~1.1x -- the recording then
      really *is* quiet.
    * the limiting factor comes from a 99.9th-percentile "speech peak", not
      from the absolute maximum, so one click cannot veto the gain either.
      Whatever still exceeds full scale is hard-clipped (never wrapped).

    Returns the gain actually applied.
    """
    gain = max(0.25, min(16.0, float(gain)))
    settle_ms = max(0.0, float(settle_ms or 0.0))
    if abs(gain - 1.0) < 1e-6 and settle_ms <= 0.0:
        return gain
    import numpy as np
    p = Path(path)
    with wave.open(str(p), "rb") as wf:
        params = wf.getparams()
        raw = wf.readframes(wf.getnframes())
    width = params.sampwidth
    if width == 2:
        data = np.frombuffer(raw, dtype="<i2").astype(np.float32)
        limit = 32767.0
        dtype = "<i2"
    elif width == 4:
        data = np.frombuffer(raw, dtype="<i4").astype(np.float64)
        limit = 2147483647.0
        dtype = "<i4"
    else:                                                     # 24/8-bit: rare
        return gain
    frames, chans = params.nframes, max(1, params.nchannels)
    if settle_ms > 0 and frames > 1 and data.size >= frames * chans:
        n = min(frames, int(round(params.framerate * settle_ms / 1000.0)))
        if n > 1:
            ramp = np.linspace(0.0, 1.0, n)[:, None] * np.ones((1, chans))
            head = data.reshape(-1, chans)
            head = head.copy()
            head[:n] *= ramp
            data = head.reshape(-1)
    peak = float(np.percentile(np.abs(data), 99.9)) if data.size else 0.0
    applied = gain
    if peak > 1.0:
        # Keep ~2 % headroom: loud speech stays clean instead of clipping.
        applied = min(gain, (limit * 0.98) / peak)
    out = np.clip(data * applied, -limit - 1, limit).astype(dtype)
    tmp = p.with_name(p.name + ".gain.tmp")
    with wave.open(str(tmp), "wb") as wf:
        wf.setparams(params)
        wf.writeframes(out.tobytes())
    tmp.replace(p)
    return applied


def record_asr(cfg: Config, seconds: float | None = None, out: Path | None = None,
               device: str | None = None) -> dict:
    """Record a WAV suitable for Vosk: 16 kHz stereo S16_LE, left mic.

    The INMP441 only drives the **left** channel.  Recording mono through
    ``plughw`` averages L+R and loses ~6 dB (the right channel is silence), so
    this records stereo and lets :class:`assistant.asr.VoskASR` take the left
    channel.  A software gain (``--mic-gain``, default 3.0 = +9.5 dB) is applied
    to the WAV afterwards; the voiceHAT card has no ALSA capture volume.  The
    first ``--mic-settle`` ms are faded in first, so the card's power-on pop
    cannot fool the gain limiter (see :func:`apply_gain_wav`).

    If 16 kHz stereo fails, it falls back to the known-good 48 kHz / 2ch /
    S32_LE recording (ASR resamples it); the same gain is applied.
    """
    exe = shutil.which("arecord")
    if not exe:
        raise MicUnavailable("缺少 arecord（sudo apt install alsa-utils）")
    secs = float(seconds if seconds is not None else cfg.voice_seconds)
    dur = max(1, int(round(secs)))
    dev = device or pick_capture_device(cfg)
    gain = max(0.25, min(16.0, float(cfg.mic_gain)))
    path = Path(out) if out else (Path(cfg.root) / "logs" /
                                  f"voice-{int(time.time())}.wav")
    path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [exe, "-D", dev, "-c", "2", "-r", str(cfg.asr_rate),
           "-f", "S16_LE", "-d", str(dur), str(path)]
    t0 = time.perf_counter()
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=dur + 30)
    wall = time.perf_counter() - t0
    info = {"path": str(path), "device": dev, "requested_s": secs,
            "wall_s": round(wall, 2), "cmd": " ".join(cmd),
            "asr_format": "16k_stereo_s16", "mic_gain": gain}
    if proc.returncode == 0 and path.exists():
        try:
            info["gain_applied"] = apply_gain_wav(
                path, gain, settle_ms=float(getattr(cfg, "mic_settle_ms", 0.0)))
            res = analyse(path)
            info["analysis"] = res
            if not res["per_channel"][0]["silent"]:
                return info
            info["fallback_reason"] = "stereo left capture is silent"
        except Exception as exc:                              # noqa: BLE001
            info["fallback_reason"] = f"analysis failed: {exc}"
    else:
        info["fallback_reason"] = (proc.stderr or "arecord failed")[:200]
    # Fall back to the known-good 48 kHz stereo S32_LE path.
    fallback = record(cfg, secs, path, device=dev)
    fallback["gain_applied"] = apply_gain_wav(
        fallback["path"], gain, settle_ms=float(getattr(cfg, "mic_settle_ms", 0.0)))
    fallback["asr_format"] = "48k_stereo_s32"
    fallback["mic_gain"] = gain
    fallback["fallback"] = True
    fallback["fallback_reason"] = info.get("fallback_reason", "")
    return fallback


def _gain_pcm(pcm: bytes, gain: float) -> bytes:
    """Apply the microphone software gain to one int16 block (clip, never wrap).

    ``apply_gain_wav`` does the same for the finished WAV; the streaming
    recognizer needs the gained samples *while* recording, so the blocks that go
    to Vosk and the blocks that end up in the WAV sound the same.
    """
    if not pcm or gain == 1.0:
        return pcm
    import numpy as np
    data = np.frombuffer(pcm, dtype="<i2").astype(np.float32) * float(gain)
    return np.clip(data, -32768.0, 32767.0).astype("<i2").tobytes()


def record_utterance(cfg: Config, timeout: float = 5.0,
                     max_seconds: float = 8.0,
                     out: Path | None = None,
                     device: str | None = None,
                     stream=None) -> dict:
    """Record one VAD-bounded utterance after a wake acknowledgement.

    Waits up to ``timeout`` seconds for speech onset, then records until the
    adaptive energy VAD sees a pause (or ``max_seconds``).  This replaces the
    old fixed 4-second capture, so the assistant can end a turn on a natural
    pause and can detect "no one spoke" without sending silence to Vosk.

    The trailing silence that ends the turn is ``cfg.vad_silence_ms`` (default
    **600 ms**): the moment the user stops talking the recorder is cut, instead
    of waiting for a long fixed window.

    If ``stream`` is given (an :class:`assistant.asr.StreamASR`) every block is
    decoded *while recording*, so the recognised text is ready as soon as the
    VAD closes -- no second decode pass afterwards.
    """
    exe = shutil.which("arecord")
    if not exe:
        raise MicUnavailable("缺少 arecord（sudo apt install alsa-utils）")
    dev = device or pick_capture_device(cfg)
    path = Path(out) if out else (Path(cfg.root) / "logs" /
                                  f"utterance-{int(time.time())}.wav")
    path.parent.mkdir(parents=True, exist_ok=True)
    # Same software gain that the finished WAV gets (INMP441 is quiet).
    feed_gain = max(0.25, min(16.0, float(cfg.mic_gain)))
    # 100 ms of 16 kHz stereo S16_LE = 6400 bytes.  The left channel is the
    # INMP441; the right channel is digital silence.
    block = 6400
    cmd = [exe, "-q", "-D", dev, "-c", "2", "-r", "16000",
           "-f", "S16_LE", "-t", "raw", "-"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, bufsize=0)
    from .wake import EnergyVad
    # 600 ms of trailing silence (configurable) ends the turn: the user should
    # never wait for a long fixed window after finishing a sentence.
    vad = EnergyVad(min_rms=float(cfg.wake_vad_rms),
                    factor=float(cfg.wake_vad_factor),
                    onset_ms=float(getattr(cfg, "vad_onset_ms", 200.0)),
                    hangover_ms=float(getattr(cfg, "vad_silence_ms", 600.0)))
    chunks: list[bytes] = []
    preroll: deque[bytes] = deque(maxlen=4)
    started = False
    t0 = time.monotonic()
    speech_t0 = 0.0
    endpoint_s = 0.0
    timed_out = False
    error = ""
    # Drop the card's power-on pop: it would open the VAD on block #1 and send
    # a 100 ms DC thump to Vosk (measured up to -11 dBFS on plughw:2,0).
    settle_left = int(-(-float(getattr(cfg, "mic_settle_ms", 0.0)) // 100.0))
    try:
        while time.monotonic() - t0 < max_seconds:
            if proc.stdout is None:
                break
            ready, _, _ = select.select([proc.stdout.fileno()], [], [], 0.2)
            if not ready:
                if proc.poll() is not None:
                    break
                if not started and time.monotonic() - t0 >= timeout:
                    timed_out = True
                    break
                continue
            raw = proc.stdout.read(block)
            if not raw:
                break
            if len(raw) % 4:
                raw = raw[:len(raw) - (len(raw) % 4)]
            if settle_left > 0:
                settle_left -= 1
                continue
            # Stereo S16 -> left channel only.
            left = b"".join(raw[i:i + 2] for i in range(0, len(raw), 4))
            import numpy as np
            samples = np.frombuffer(left, dtype="<i2")
            rms = float(np.sqrt(np.mean(samples.astype(np.float32) ** 2))) \
                if samples.size else 0.0
            state = vad.update(rms)
            if not started:
                if state in ("opened", "speech"):
                    started = True
                    speech_t0 = time.monotonic()
                    chunks.extend(preroll)
                    chunks.append(left)
                    if stream is not None:
                        for buffered in list(chunks):
                            stream.feed(_gain_pcm(buffered, feed_gain))
                else:
                    preroll.append(left)
                    if time.monotonic() - t0 >= timeout:
                        timed_out = True
                        break
            else:
                chunks.append(left)
                if stream is not None:
                    stream.feed(_gain_pcm(left, feed_gain))
                if state == "closed":
                    endpoint_s = time.monotonic() - speech_t0
                    break
        if not started and not timed_out:
            timed_out = time.monotonic() - t0 >= timeout
    except Exception as exc:                                  # noqa: BLE001
        error = str(exc)
    finally:
        try:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=1.0)
        except Exception:                                     # noqa: BLE001
            try:
                proc.kill()
            except Exception:                                 # noqa: BLE001
                pass
        for pipe in (proc.stdout, proc.stderr):
            try:
                if pipe is not None:
                    pipe.close()
            except OSError:                                   # pragma: no cover
                pass
    if not started:
        return {"ok": False, "speech": False, "timeout": timed_out,
                "error": error or ("no speech" if timed_out else "microphone ended"),
                "device": dev, "path": str(path)}
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"".join(chunks))
    gain = max(0.25, min(16.0, float(cfg.mic_gain)))
    try:
        applied = apply_gain_wav(path, gain)
    except Exception:                                         # noqa: BLE001
        applied = 1.0
    if endpoint_s <= 0.0 and speech_t0:
        endpoint_s = time.monotonic() - speech_t0
    info = {"ok": True, "speech": True, "timeout": False, "path": str(path),
            "device": dev, "seconds": round(len(b"".join(chunks)) / 32000.0, 2),
            "mic_gain": gain, "gain_applied": applied,
            "endpoint_s": round(endpoint_s, 2),
            "vad_silence_ms": float(getattr(cfg, "vad_silence_ms", 600.0))}
    if stream is not None:
        # Vosk already decoded during the recording: nothing left to do but ask
        # for the final segment (a few milliseconds).
        try:
            info["asr"] = stream.final()
            info["streaming"] = True
        except Exception as exc:                              # noqa: BLE001
            info["asr_error"] = str(exc)
    try:
        info["analysis"] = analyse(path)
    except Exception:                                         # noqa: BLE001
        pass
    return info


def _read_s32(path: Path) -> tuple[list[array.array], int]:
    """Read an S32_LE WAV -> (channels of int32 samples, sample_rate)."""
    with wave.open(str(path), "rb") as wf:
        if wf.getsampwidth() != 4:
            raise ValueError(f"expected 32-bit samples, got {wf.getsampwidth()*8}")
        rate = wf.getframerate()
        channels = wf.getnchannels()
        raw = wf.readframes(wf.getnframes())
    samples = array.array("i")
    samples.frombytes(raw)
    if samples.itemsize != 4:                                # pragma: no cover
        samples = array.array("i", [int.from_bytes(raw[i:i + 4], "little", signed=True)
                                    for i in range(0, len(raw) - 3, 4)])
    chans: list[array.array] = [array.array("i") for _ in range(channels)]
    for i, value in enumerate(samples):
        chans[i % channels].append(value)
    return chans, rate


def _read_pcm(path: Path) -> tuple[list[array.array], int, int]:
    """Read a PCM WAV -> (channels scaled to int32 range, rate, bits)."""
    with wave.open(str(path), "rb") as wf:
        width = wf.getsampwidth()
        rate = wf.getframerate()
        channels = wf.getnchannels()
        raw = wf.readframes(wf.getnframes())
    bits = width * 8
    if width == 4:
        samples = array.array("i")
        samples.frombytes(raw)
        if samples.itemsize != 4:                             # pragma: no cover
            samples = array.array("i", [int.from_bytes(raw[i:i + 4], "little",
                                                       signed=True)
                                        for i in range(0, len(raw) - 3, 4)])
        scale = 1
    elif width == 2:
        src = array.array("h")
        src.frombytes(raw)
        samples = array.array("i", (v << 16 for v in src))
        scale = 1
    elif width == 3:                                          # 24-bit packed
        samples = array.array("i")
        for i in range(0, len(raw) - 2, 3):
            v = int.from_bytes(raw[i:i + 3], "little", signed=True)
            samples.append(v << 8)
        scale = 1
    elif width == 1:                                          # 8-bit unsigned
        samples = array.array("i", ((b - 128) << 24 for b in raw))
        scale = 1
    else:                                                     # pragma: no cover
        raise ValueError(f"unsupported sample width {width}")
    chans: list[array.array] = [array.array("i") for _ in range(channels)]
    for i, value in enumerate(samples):
        chans[i % channels].append(value * scale)
    return chans, rate, bits


def analyse(path: str | Path, clip_ratio: float = 0.999) -> dict:
    """Measure one recorded WAV: RMS/peak per channel, clipping, zero-crossing.

    Handles 8/16/24/32-bit PCM (INMP441 recordings are usually S32_LE, but the
    voicehat card accepts any format, so 16-bit must work too).
    """
    p = Path(path)
    chans, rate, bits = _read_pcm(p)
    full = float(1 << 31)
    per_channel = []
    for idx, ch in enumerate(chans):
        n = len(ch)
        if not n:
            per_channel.append({"channel": idx, "rms_dbfs": None, "peak_dbfs": None,
                                "clipped": 0, "silent": True})
            continue
        # plain Python on purpose: numpy is optional at runtime, and a 5 s clip
        # is ~240 k samples -- fast enough (<0.2 s).
        peak = max(max(ch), -min(ch))
        sumsq = sum(v * v for v in ch[::4]) * 4          # stride keeps it quick
        rms = math.sqrt(sumsq / max(n, 1))
        clipped = sum(1 for v in ch[::4]
                      if abs(v) >= clip_ratio * full) * 4
        # pair i*4 with (i+1)*4: the two halves must be aligned, otherwise the
        # sign changes of unrelated samples are counted
        zc = sum(1 for a, b in zip(ch[::4], ch[4::4]) if (a < 0) != (b < 0))
        per_channel.append({
            "channel": idx,
            "rms_dbfs": round(20 * math.log10(rms / full), 1) if rms > 0 else -120.0,
            "peak_dbfs": round(20 * math.log10(peak / full), 1) if peak > 0 else -120.0,
            "clipped_samples": clipped,
            "clipped": clipped > 0,
            "silent": peak < (full * 1e-4),
            "zero_cross_per_s": round(zc * (rate / max(n, 1)), 1),
        })
    with wave.open(str(p), "rb") as wf:
        frames, rate, width, ch = wf.getnframes(), wf.getframerate(), \
            wf.getsampwidth(), wf.getnchannels()
    return {"path": str(p), "sample_rate": rate, "channels": ch,
            "bits": width * 8, "seconds": round(frames / float(rate or 1), 2),
            "size_bytes": p.stat().st_size, "per_channel": per_channel}


def meter(path: str | Path, blocks: int = 20) -> None:
    """Print a crude level meter for a recording (spot a dead mic instantly)."""
    chans, rate, _bits = _read_pcm(Path(path))
    ch = chans[0]
    if not ch:
        print("  （没有采样）")
        return
    per = max(1, len(ch) // blocks)
    print(f"  左声道电平（每 {per / rate * 1000:.0f} ms 一格，满格=峰值 32767）")
    for i in range(blocks):
        seg = ch[i * per:(i + 1) * per]
        if not seg:
            break
        peak = max(max(seg), -min(seg))
        bar = int(round(peak / (1 << 31) * 50))
        print(f"  {i * per / rate:5.1f}s |{'#' * bar}{'.' * (50 - bar)}| "
              f"{20 * math.log10(peak / (1 << 31)) if peak else -120:.0f} dBFS")


def play(path: str | Path, device: str) -> tuple[bool, float]:
    """Play a recording back through ``aplay`` (to verify it by ear)."""
    exe = shutil.which("aplay")
    if not exe:
        return False, 0.0
    t0 = time.perf_counter()
    proc = subprocess.run([exe, "-q", "-D", device, str(path)],
                          capture_output=True, timeout=120)
    return proc.returncode == 0, round(time.perf_counter() - t0, 2)
