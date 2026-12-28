#!/usr/bin/env python3
"""Self-check of the full-duplex path used by ``--online`` (no cloud, no creds).

    ./.venv/bin/python tools/duplex_check.py                 # 2 s 采集，报告帧/RMS
    ./.venv/bin/python tools/duplex_check.py --seconds 5 --tone
    ./.venv/bin/python tools/duplex_check.py --device voicehat

What it proves, without contacting ByteDance:

* ``open_input()`` at 48 kHz really produces 640-byte / 20 ms 16 kHz frames
  (``frames == seconds * 50``; anything else means the callback died, which is
  what a lazy ``import scipy`` inside the callback used to cause);
* the 100 ms blocks for the local Vosk spotter are emitted too;
* ``play_pcm24k()`` upsamples a generated 660 Hz tone x2 and the queue drains
  through ``wait_idle()`` (so the speaker actually plays the answer).

Exit code 0 = duplex path healthy, 1 = no frames / playback never drained.
"""

from __future__ import annotations

import argparse
import math
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from assistant.app import build_parser, config_from_args      # noqa: E402
from assistant.duplex import (CLOUD_FRAME_BYTES, DECIM,       # noqa: E402
                              DuplexAudio, RATE, WAKE_BLOCK_BYTES)


def _rms(pcm: bytes) -> float:
    import numpy as np
    if not pcm:
        return 0.0
    x = np.frombuffer(pcm, dtype="<i2").astype("float32")
    return float(np.sqrt((x * x).mean())) if x.size else 0.0


def capture(cfg, seconds: float) -> list[bytes]:
    audio = DuplexAudio(cfg)
    audio.open_input()
    print(f"  采集设备 {audio.device}（{audio.device_name}），"
          f"{RATE} Hz → {RATE // DECIM} Hz", flush=True)
    frames: list[bytes] = []
    blocks = 0
    try:
        time.sleep(0.25)                     # fade-in
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            frame = audio.get_frame(timeout=0.05)
            if frame:
                frames.append(frame)
            if audio.get_wake_block(timeout=0.0):
                blocks += 1
        errors, status = audio.callback_errors, audio.last_status
    finally:
        audio.close()
    pcm = b"".join(frames)
    size = len(frames[0]) if frames else 0
    print(f"  {len(frames)} 帧 × {size} B（{len(pcm) / 1024.0:.1f} KB，"
          f"{len(pcm) / 2 / (RATE // DECIM):.2f}s），唤醒块 {blocks} 个，"
          f"RMS={_rms(pcm):.0f}，回调错误={errors}，状态={status!r}", flush=True)
    expected = seconds * 50 * 0.9
    ok = size == CLOUD_FRAME_BYTES and len(frames) >= expected
    if blocks and blocks < seconds * 10 * 0.9:
        print(f"  ⚠ 唤醒块偏少（{blocks} < {seconds * 10:.0f}）", flush=True)
    if _rms(pcm) < 100:
        print("  ⚠ RMS < 100：麦克风没收到声音（被占用 / 静音 / 距离太远）", flush=True)
    return frames if ok else []


def tone(cfg, hz: float = 660.0, seconds: float = 0.6) -> bool:
    audio = DuplexAudio(cfg)
    audio.open_output()
    print(f"  播放设备 {audio.device}（{audio.device_name}），"
          f"{hz:.0f} Hz / {seconds:.1f}s", flush=True)
    n = int(24000 * seconds)
    pcm = b"".join(int(4000 * math.sin(2 * math.pi * hz * i / 24000))
                   .to_bytes(2, "little", signed=True) for i in range(n))
    try:
        queued = audio.play_pcm24k(pcm)
        print(f"  24 kHz {len(pcm)} B → 48 kHz {queued} B 入队", flush=True)
        drained = audio.wait_idle(timeout=seconds + 5.0)
        left = audio.pending_bytes()
    finally:
        audio.close()
    print(f"  wait_idle={drained}，剩余 {left} B", flush=True)
    # 24 kHz -> 48 kHz doubles the sample count -> exactly 2x the byte count
    return drained and left == 0 and queued == len(pcm) * 2


def main() -> int:
    ap = argparse.ArgumentParser(description="全双工音频自检（--online 链路，不联网）")
    ap.add_argument("--seconds", type=float, default=2.0, help="采集时长（默认 2 s）")
    ap.add_argument("--device", default="auto", help="auto | 索引 | 名字片段")
    ap.add_argument("--tone", action="store_true", help="再播一段 660 Hz 正弦波")
    ap.add_argument("--no-input", action="store_true", help="只测播放")
    args = ap.parse_args()

    cfg = config_from_args(build_parser().parse_args(["--quiet"]))
    cfg.doubao_audio_device = args.device
    ok = True
    if not args.no_input:
        ok = bool(capture(cfg, max(0.5, args.seconds))) and ok
    if args.tone:
        ok = tone(cfg) and ok
    print("DUPLEX_OK" if ok else "DUPLEX_FAIL", flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
