#!/usr/bin/env python3
"""Record from the I2S microphone, analyse the signal and (optionally) play it back.

    ./.venv/bin/python tools/mic_test.py                 # 5 s, 原始电平 + 3x 增益后电平
    ./.venv/bin/python tools/mic_test.py --seconds 8 --play
    ./.venv/bin/python tools/mic_test.py --device plughw:2,0 --gain 4 --no-gain

NOTE: this verifies the **microphone level** (noise floor / peak / clipping).
Speech recognition lives in ``--voice-test`` / ``/voice``.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from assistant.app import build_parser, config_from_args      # noqa: E402
from assistant.audio import (detect_device, list_alsa_cards,  # noqa: E402
                             list_capture_devices, make_backend)
from assistant.events import EventLog                          # noqa: E402
from assistant.mic import (MicUnavailable, analyse, apply_gain_wav, meter,  # noqa: E402
                           play, record)


def main() -> int:
    ap = argparse.ArgumentParser(description="I2S 麦克风录音与信号分析")
    ap.add_argument("--seconds", type=float, default=None)
    ap.add_argument("--device", default="auto", help="auto | plughw:N,0")
    ap.add_argument("--gain", type=float, default=None,
                    help="软件增益（默认 = --mic-gain，3.0）")
    ap.add_argument("--settle", type=float, default=None,
                    help="前 N 毫秒淡入，抹掉 I2S 上电冲击（默认 150）")
    ap.add_argument("--no-gain", action="store_true", help="只看原始电平，不放大")
    ap.add_argument("--play", action="store_true", help="录完用喇叭回放")
    ap.add_argument("--meter", action="store_true", help="打印实时电平条（排查麦克风）")
    ap.add_argument("--out", default="")
    args = ap.parse_args()

    cfg = config_from_args(build_parser().parse_args(["--quiet"]))
    cfg.mic_device = args.device
    gain = 1.0 if args.no_gain else (cfg.mic_gain if args.gain is None
                                     else float(args.gain))
    settle = cfg.mic_settle_ms if args.settle is None else max(0.0, float(args.settle))
    run_dir = ROOT / "logs" / f"mic-{time.strftime('%Y%m%d-%H%M%S')}"
    run_dir.mkdir(parents=True, exist_ok=True)
    log = EventLog(run_dir / "events.jsonl", quiet=False)

    print("=== ALSA 卡 ===")
    for card in list_alsa_cards():
        print(f"  card {card['index']}: {card['id']} / {card['name']}"
              f"{'   <-- I2S' if card['is_i2s'] else ''}")
    caps = list_capture_devices()
    print("=== 录音设备 ===")
    for d in caps:
        print(f"  card {d['card']}, device {d['device']}: {d['name']}")
    if not caps:
        print("  （无）")

    log.emit("mic_probe", cards=list_alsa_cards(), capture_devices=caps,
             summary=f"{len(caps)} capture devices")
    try:
        info = record(cfg, args.seconds, Path(args.out) if args.out else (run_dir / "mic.wav"))
    except MicUnavailable as exc:
        log.emit("mic_error", error=str(exc))
        print(f"\n❌ {exc}")
        print("\n排错：")
        print("  1) 启用 I2S：sudo ./tools/enable_i2s.sh && sudo reboot")
        print("  2) 重启后 arecord -l 应出现新卡；用 --device plughw:<卡号>,0 指定")
        print("  3) INMP441 接线：VDD=3.3V, GND, SCK=GPIO18, WS=GPIO19, SD=GPIO20, L/R=GND")
        return 2

    print(f"\n录音: {info['path']}  ({info['device']}, 请求 {info['requested_s']}s, "
          f"实际 {info['wall_s']}s)")
    print(f"命令: {info['cmd']}")
    res = analyse(info["path"])
    print(f"格式: {res['sample_rate']}Hz {res['channels']}ch {res['bits']}bit "
          f"{res['seconds']}s {res['size_bytes']}B")
    if args.meter:
        meter(info["path"])
    for ch in res["per_channel"]:
        print(f"  声道{ch['channel']}: RMS={ch['rms_dbfs']}dBFS "
              f"峰值={ch['peak_dbfs']}dBFS 过载={ch['clipped_samples']} "
              f"静音={ch['silent']} 过零率={ch['zero_cross_per_s']}/s")
    log.emit("mic_recorded", **info, analysis=res,
             summary=f"{res['seconds']}s, "
                     f"ch0 {res['per_channel'][0]['rms_dbfs']}dBFS")

    left = res["per_channel"][0]
    rms = left["rms_dbfs"] or -120
    if left["silent"]:
        verdict = "❌ 没有信号（检查 VDD/GND/SCK/WS/SD 接线）"
    elif left["clipped"]:
        verdict = "⚠️ 有信号但过载，降低增益或远离声源"
    elif -45 < rms < -3:
        verdict = "✅ 有有效声音"
    else:
        verdict = "✅ 有信号（环境较安静，RMS 偏低）"
    print(f"\n判断(原始): {verdict}")

    # ---------------------------------------------------------------- gain
    # What the assistant actually feeds to Vosk / the VAD: apply the same
    # gain+fade the runtime uses, then report the resulting levels.
    play_path = info["path"]
    if gain > 0 and (abs(gain - 1.0) > 1e-6 or settle > 0):
        play_path = str(run_dir / "mic-gain.wav")
        Path(play_path).write_bytes(Path(info["path"]).read_bytes())
        applied = apply_gain_wav(play_path, gain, settle_ms=settle)
        res_g = analyse(play_path)
        print(f"\n--- 软件增益 {gain:g}×（前 {settle:g}ms 淡入）→ 实际 {applied:g}× ---")
        for ch in res_g["per_channel"]:
            print(f"  声道{ch['channel']}: RMS={ch['rms_dbfs']}dBFS "
                  f"峰值={ch['peak_dbfs']}dBFS 过载={ch['clipped_samples']}")
        lg = res_g["per_channel"][0]
        pg = lg["peak_dbfs"] or -120
        print(f"  峰值 {pg} dBFS（目标 ≈ -10，即留有 ~10 dB 余量）")
        if lg["silent"]:
            print("  ⚠️ 放大后仍是静音：麦克风没收到声音")
        elif pg < -30:
            print("  ⚠️ 仍偏小：可试 --gain 4~5（上限 16，>6 失真明显）")
        elif pg > -1.0:
            print("  ⚠️ 太响：增益会自动限幅，请降低 --gain")
        else:
            print("  ✅ 电平合适（Vosk / 唤醒 / 打断都能用）")
        log.emit("mic_gain_check", requested=gain, applied=applied,
                 settle_ms=settle, analysis=res_g,
                 summary=f"{gain:g}x -> {applied:g}x, peak {pg} dBFS")
        if args.play and pg < -3.0:
            # 回放副本额外补足响度：安静录音 3× 后仍只有 -20 dBFS，
            # 传到功放上听起来还是“很小声”。只改回放副本，识别用的数据不动。
            extra = min(16.0, 10 ** ((-1.0 - pg) / 20.0))
            applied2 = apply_gain_wav(play_path, extra)
            print(f"  回放副本再 ×{applied2:g} → 峰值 ≈ -1 dBFS（只影响回放）")

    log.emit("mic_verdict", verdict=verdict, left=left)

    if args.play:
        dev = detect_device(cfg, log)
        ok, secs = play(play_path, dev or "default")
        print(f"回放: {'成功' if ok else '失败'} {secs}s via {dev}"
              f"（{'增益+淡入后的副本' if play_path != info['path'] else '原始录音'}）")
        log.emit("mic_playback", ok=ok, seconds=secs, device=dev, path=play_path)
    print(f"\n日志: {run_dir / 'events.jsonl'}")
    if args.out:
        print(f"WAV: {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
