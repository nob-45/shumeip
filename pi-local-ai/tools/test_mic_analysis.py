#!/usr/bin/env python3
"""Unit test for ``assistant.mic.analyse`` -- no microphone needed.

Generates S32_LE stereo WAVs (normal / silent / clipped) and asserts the
measurements.  Run it after enabling I2S to be sure the analysis layer itself is
sound before blaming the wiring:

    ./.venv/bin/python tools/test_mic_analysis.py
"""

from __future__ import annotations

import math
import sys
import tempfile
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from assistant.mic import analyse                                # noqa: E402


def make(path: Path, amp_left: int, amp_right: int, secs: float = 1.0,
         rate: int = 48000, freq: float = 440.0) -> Path:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(4)
        wf.setframerate(rate)
        buf = bytearray()
        for i in range(int(rate * secs)):
            v = int(amp_left * math.sin(2 * math.pi * freq * i / rate))
            w = int(amp_right * math.sin(2 * math.pi * freq * i / rate))
            buf += v.to_bytes(4, "little", signed=True)
            buf += w.to_bytes(4, "little", signed=True)
        wf.writeframes(bytes(buf))
    return path


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="mic-analyse-"))
    full = 2 ** 31 - 1
    norm = analyse(make(tmp / "normal.wav", int(0.10 * 2 ** 31), 0))
    silent = analyse(make(tmp / "silent.wav", 0, 0))
    clip = analyse(make(tmp / "clip.wav", full, full))
    left = norm["per_channel"][0]
    checks = {
        "格式识别 48kHz/2ch/32bit":
            (norm["sample_rate"], norm["channels"], norm["bits"]) == (48000, 2, 32),
        "有声声道 RMS > -25 dBFS": left["rms_dbfs"] > -25,
        "空声道判为静音": norm["per_channel"][1]["silent"],
        "全静音文件被识别": silent["per_channel"][0]["silent"],
        "削波被识别": clip["per_channel"][0]["clipped"],
        "过零率≈2×频率 (879±80)": 800 < left["zero_cross_per_s"] < 960,
    }
    for name, ok in checks.items():
        print(f"  {'✅ PASS' if ok else '❌ FAIL'}  {name}")
    print(f"\n  详情: 左声道 {left['rms_dbfs']}dBFS RMS / {left['peak_dbfs']}dBFS 峰值; "
          f"削波样本 {clip['per_channel'][0]['clipped_samples']}")
    print("  RESULT:", "PASS" if all(checks.values()) else "FAIL")
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
