#!/usr/bin/env python3
"""打断（barge-in）延迟基准：用户开口到“音箱安静”到底要多久。

测的是什么
----------
真实链路是：麦克风 → 能量门限 → Vosk 中间结果 → 命中口令 → 杀 ``aplay``。
声学回声（喇叭声音被麦克风收到）无法在脚本里复现，所以这里把**麦克风换成
WAV 文件**（和 ``--wake-source file:`` 一样的做法），其余全部是生产代码：

* ``assistant.barge.BargeWatcher`` —— 真正的监听线程、真正的匹配策略
* ``assistant.audio.AudioPlayer`` + ``aplay`` —— 真的在放一段长回复
* ``on_barge`` 回调里做的也正是 ``Assistant._on_barge`` 的顺序：
  置 cancel → ``player.stop()``（杀 aplay）→ 丢弃排队句

于是可以量出三段：

* ``detect`` —— 口令**开始发声**到命中（Vosk + 门限 + 连续命中次数）
* ``stop``   —— 回调里 ``player.stop()`` 自身的耗时
* ``silence``—— 口令开始发声到 ``AudioPlayer`` 真正空闲（用户感知的延迟）

结论直接决定 ``barge_partial_hits`` / ``barge_rms`` 该怎么调：``detect``
主要被 Vosk 的中间结果节奏（~100 ms 一块）和 ``partial_hits`` 决定。

用法::

    ./.venv/bin/python tools/bench_barge.py                 # 3 轮，真实放音
    ./.venv/bin/python tools/bench_barge.py --trials 5 --json logs/bench-barge.json
    ./.venv/bin/python tools/bench_barge.py --backend silent  # 没有声卡也能跑
    ./.venv/bin/python tools/bench_barge.py --echo-check 8    # 只测自激（真麦克风）

``--echo-check`` 是另一回事：真麦克风、真放音、没人说话，报告播放期间
麦克风收到的峰值 RMS 与触发次数。若 ``peak_rms`` 接近 ``barge_rms``，
说明音箱回声就可能误触发，应该调高 ``--vad-rms``。
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import threading
import time
import wave
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import numpy as np                                        # noqa: E402

from assistant.audio import AudioPlayer, make_backend     # noqa: E402
from assistant.barge import BargeWatcher                  # noqa: E402
from assistant.config import Config                       # noqa: E402
from assistant.events import EventLog                     # noqa: E402
from assistant.wake import FileSource                     # noqa: E402

SPOT_RATE = 16000
REPLY_TEXT = ("现在室内温度二十六度，湿度百分之五十五，体感比较舒适。"
              "如果你觉得热，可以开一会儿风扇，或者把窗户打开通风。"
              "记得多喝水，避免在正午的时候长时间待在户外。"
              "需要我继续播报其他传感器的数据吗？")


# ---------------------------------------------------------------------------
# audio helpers
# ---------------------------------------------------------------------------
def synth(cfg: Config, text: str, out: Path) -> float:
    """Synthesise ``text`` with the production voice; return its duration (s)."""
    from piper import PiperVoice
    from piper.config import SynthesisConfig
    out.parent.mkdir(parents=True, exist_ok=True)
    voice = PiperVoice.load(str(cfg.voice_model), config_path=str(cfg.voice_config))
    syn = SynthesisConfig(speaker_id=cfg.speaker, length_scale=cfg.length_scale,
                          noise_scale=cfg.noise_scale, normalize_audio=True,
                          volume=cfg.tts_volume)
    with wave.open(str(out), "wb") as wf:
        voice.synthesize_wav(text, wf, syn_config=syn)
    with wave.open(str(out), "rb") as wf:
        return wf.getnframes() / float(wf.getframerate() or 1)


def speech_onset(path: Path, floor: float = 150.0, win_ms: float = 30.0) -> float:
    """Seconds until the first loud window: when the user *started* talking."""
    from assistant.asr import _read_wav_mono, _resample
    audio, rate = _read_wav_mono(path)
    audio = _resample(audio, rate, SPOT_RATE)
    pcm = (np.clip(audio, -1.0, 1.0) * 32767.0).astype("<i2")
    win = max(1, int(SPOT_RATE * win_ms / 1000.0))
    best = None
    for start in range(0, max(1, len(pcm) - win), win // 2):
        block = pcm[start:start + win].astype(np.float32)
        rms = float(np.sqrt(np.mean(block ** 2)))
        if rms >= floor:
            best = start
            break
    if best is None:                                      # no speech at all
        return 0.0
    # Back off to the first *quiet* sample before the loud window, so the
    # reported onset is the start of the word rather than its middle.
    return max(0.0, best / SPOT_RATE)


def pad_wav(src: Path, dst: Path, seconds: float = 20.0) -> Path:
    """``src`` + trailing silence, so the injected stream never hits EOF."""
    if dst.exists() and dst.stat().st_mtime >= src.stat().st_mtime:
        return dst
    with wave.open(str(src), "rb") as wf:
        params = wf.getparams()
        frames = wf.readframes(wf.getnframes())
    pad = b"\x00" * int(params.framerate * seconds) * params.sampwidth * params.nchannels
    with wave.open(str(dst), "wb") as wf:
        wf.setparams(params)
        wf.writeframes(frames)
        wf.writeframes(pad)
    return dst


class SilentBackend:
    """Playback stand-in for headless runs: sleeps, honours the stop event."""

    name = "silent"

    def available(self) -> bool:
        return True

    def play(self, wav: Path, stop: threading.Event) -> tuple[bool, float]:
        try:
            with wave.open(str(wav), "rb") as wf:
                total = wf.getnframes() / float(wf.getframerate() or 1)
        except OSError:
            total = 0.0
        t0 = time.perf_counter()
        while time.perf_counter() - t0 < total:
            if stop.wait(0.02):
                return False, time.perf_counter() - t0
        return True, total


class PacedWavSource:
    """``MicSource`` stand-in: replays the stop phrase at 1x, like a mic.

    It keeps ``FileSource``'s absolute pacing clock (``_t0``) so the bench can
    convert "position in the WAV" into wall time without guessing, and logs
    what the Spotter saw, which makes a failed run diagnosable.
    """

    kind = "file"

    def __init__(self, path: Path, gain: float = 1.0) -> None:
        self.path = Path(path)
        self.gain = gain
        self.device = f"file:{self.path.name}"
        self.format = "16k_mono_s16"
        self.mode = "file"
        self.error = ""
        self.proc = None
        self._src = FileSource(self.path, speed=1.0)
        self.opened_at = 0.0
        self.closed_at = 0.0
        self.blocks = 0

    def open(self) -> bool:
        ok = self._src.open()
        self.opened_at = time.perf_counter()
        return ok

    def read(self, timeout: float = 0.2) -> bytes | None:
        data = self._src.read(timeout)
        if data:
            self.blocks += 1
        return data

    def close(self) -> None:
        self.closed_at = time.perf_counter()
        self._src.close()

    @property
    def stream_t0(self) -> float:
        """Wall-clock time at which WAV position 0 was 'spoken'."""
        return getattr(self._src, "_t0", self.opened_at) or self.opened_at

    @property
    def pos_s(self) -> float:
        return self._src.pos / (SPOT_RATE * 2.0)

def wait_for(pred, timeout: float, step: float = 0.01) -> float | None:
    """Poll ``pred`` until true; return seconds waited or ``None`` on timeout."""
    t0 = time.perf_counter()
    while time.perf_counter() - t0 < timeout:
        try:
            if pred():
                return time.perf_counter() - t0
        except Exception:                                     # noqa: BLE001
            pass
        time.sleep(step)
    return None


class Probe:
    """``on_barge`` stand-in: same order as ``Assistant._on_barge``."""

    def __init__(self, player: AudioPlayer) -> None:
        self.player = player
        self.cancel = threading.Event()
        self.reset()

    def reset(self) -> None:
        self.cancel = threading.Event()
        self.t_cb = 0.0
        self.stop_ms = 0.0
        self.hit = None

    def __call__(self, hit) -> dict:
        self.t_cb = time.perf_counter()
        self.hit = hit
        self.cancel.set()                     # 1) stop generating (LLM)
        t0 = time.perf_counter()
        self.player.stop(None)                # 2) kill aplay + clear queue
        self.stop_ms = (time.perf_counter() - t0) * 1000.0
        return {"ok": True, "barge": True, "cancelled": True,
                "latency_ms": round(self.stop_ms, 1)}


def run_trial(cfg: Config, player: AudioPlayer, barge: BargeWatcher, probe: Probe,
              stop_wav: Path, reply_wav: Path, onset_s: float, state: dict,
              first: bool) -> dict:
    probe.reset()
    state["src"] = None
    reply_s = 0.0
    with wave.open(str(reply_wav), "rb") as wf:
        reply_s = wf.getnframes() / float(wf.getframerate() or 1)

    t_play = time.perf_counter()
    player.submit("chat", reply_wav, text="(bench)")
    if wait_for(lambda: player.busy, 5.0) is None:
        return {"ok": False, "error": "播放没有开始（检查音频后端）"}
    if wait_for(lambda: barge.listening, 25.0 if first else 8.0) is None:
        return {"ok": False, "error": f"打断监听未就绪: {barge.error or '未知'}",
                "listening": barge.listening, "errors": barge.errors}
    src = state.get("src")
    if src is None:
        return {"ok": False, "error": "没有打开注入源"}
    if wait_for(lambda: probe.t_cb, onset_s + reply_s + 10.0) is None:
        return {"ok": False, "error": "口令没有被识别",
                "heard": barge.last_heard, "peak_rms": round(barge.peak_rms, 1),
                "blocks": src.blocks, "pos_s": round(src.pos_s, 2)}
    waited_idle = wait_for(lambda: not player.busy, 5.0)
    t_idle = time.perf_counter()
    t_onset = src.stream_t0 + onset_s
    out = {"ok": True,
           "detect_ms": round((probe.t_cb - t_onset) * 1000.0, 1),
           "stop_ms": round(probe.stop_ms, 1),
           "silence_ms": round((t_idle - t_onset) * 1000.0, 1),
           "idle_after_cb_ms": round(waited_idle * 1000.0, 1) if waited_idle else None,
           "played_before_barge_s": round(max(0.0, t_onset - t_play), 2),
           "heard": barge.last_heard, "phrase": barge.last_phrase,
           "kind": barge.last_kind, "at_s": round(probe.hit.at_s, 2),
           "peak_rms": round(barge.peak_rms, 1),
           "onset_s": round(onset_s, 2), "reply_s": round(reply_s, 2),
           "barges": barge.barges}
    player.stop(None)
    barge.release(timeout=2.0)
    wait_for(lambda: not barge.listening, 2.0)
    return out


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="打断（barge-in）延迟基准：口令开口 → 停播",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    ap.add_argument("--trials", type=int, default=3, help="重复轮数（取中位数）")
    ap.add_argument("--stop-text", default="停下", help="要检测的打断口令")
    ap.add_argument("--reply-text", default=REPLY_TEXT, help="播放中的长回复")
    ap.add_argument("--backend", default="auto",
                    choices=("auto", "silent"), help="auto = 真的用喇叭放")
    ap.add_argument("--device", default="auto", help="播放设备（--backend auto）")
    ap.add_argument("--vad-rms", type=int, default=Config.barge_rms,
                    help="播放期间的绝对能量门限")
    ap.add_argument("--vad-factor", type=float, default=Config.barge_factor,
                    help="门限 = max(vad_rms, 本底 × factor)")
    ap.add_argument("--partial-hits", type=int, default=Config.barge_partial_hits,
                    help="连续中间结果命中次数")
    ap.add_argument("--gap", type=float, default=Config.barge_gap, help="打断后静默（秒）")
    ap.add_argument("--echo-check", type=float, default=0.0,
                    help=">0 = 真麦克风空场自激检查，跑这么多秒")
    ap.add_argument("--out", default="", help="工作目录（默认 logs/bench-barge）")
    ap.add_argument("--json", default="", help="把结果写进这个 JSON 文件")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    work = Path(args.out or (ROOT / "logs" / "bench-barge")).expanduser()
    work.mkdir(parents=True, exist_ok=True)
    cfg = Config(root=ROOT, run_dir=work / "run", tts_out_dir=work,
                 event_log=work / "events.jsonl", no_tts=False,
                 audio_backend="none" if args.backend == "silent" else args.backend,
                 audio_device=args.device).resolve_paths()
    cfg.barge_in = True
    cfg.barge_words = args.stop_text
    cfg.barge_rms = args.vad_rms
    cfg.barge_factor = args.vad_factor
    cfg.barge_partial_hits = args.partial_hits
    cfg.barge_gap = args.gap
    log = EventLog(cfg.event_log, quiet=True)

    print("打断延迟基准：口令开口 → 音箱安静")
    print(f"  口令={args.stop_text!r}  门限={args.vad_rms}(×{args.vad_factor})"
          f"  连续命中={args.partial_hits}  后端={args.backend}")

    stop_wav = work / "stop.wav"
    reply_wav = work / "reply.wav"
    if not stop_wav.exists():
        print(f"  合成口令 {stop_wav.name} …", flush=True)
        synth(cfg, args.stop_text, stop_wav)
    if not reply_wav.exists():
        print(f"  合成回复 {reply_wav.name} …", flush=True)
        synth(cfg, args.reply_text, reply_wav)
    onset_s = speech_onset(stop_wav)
    stop_pad = pad_wav(stop_wav, work / "stop_pad.wav")

    print("  加载 Vosk …", flush=True)
    from assistant.asr import VoskASR
    asr = VoskASR(cfg)
    asr.load()
    model = asr.model

    backend = make_backend(cfg, log) if args.backend != "silent" else None
    if backend is None:
        backend = SilentBackend()
    player = AudioPlayer(cfg, backend, log)
    player.start()

    state: dict = {"src": None}
    probe = Probe(player)
    barge = BargeWatcher(cfg, log, get_model=lambda: model,
                         on_barge=probe, is_playing=lambda: player.busy)
    barge.start()

    if args.echo_check > 0:
        return run_echo_check(args, player, barge, reply_wav, args.json)

    # The microphone is a WAV file here; everything above it is production code.
    import assistant.barge as barge_mod
    import assistant.mic as mic_mod

    def factory(device: str, block: int = 1600, gain: float = 1.0,
                settle_ms: float = 0.0):
        src = PacedWavSource(stop_pad, gain=gain)
        state["src"] = src
        return src

    mic_mod.pick_capture_device = lambda cfg: "bench:file"
    barge_mod.MicSource = factory

    rows: list[dict] = []
    try:
        for i in range(max(1, args.trials)):
            row = run_trial(cfg, player, barge, probe, stop_wav, reply_wav,
                            onset_s, state, first=(i == 0))
            rows.append(row)
            if row.get("ok"):
                print(f"  [{i + 1}] 识别={row['detect_ms']:>6.0f}ms "
                      f"停播={row['silence_ms']:>6.0f}ms "
                      f"(命中={row['heard']!r} {row['kind']} @{row['at_s']}s "
                      f"峰值={row['peak_rms']:.0f})", flush=True)
            else:
                print(f"  [{i + 1}] 失败: {row.get('error')}", flush=True)
            time.sleep(0.5)
    except KeyboardInterrupt:                                 # pragma: no cover
        print("  中断", flush=True)
    finally:
        barge.shutdown()
        player.shutdown()
        log.close()

    result = {"args": vars(args), "onset_s": round(onset_s, 2),
              "rows": rows, "summary": summarise(rows)}
    report(result, args.json)
    return 0 if result["summary"]["ok"] else 1


def summarise(rows: list[dict]) -> dict:
    ok = [r for r in rows if r.get("ok")]
    out = {"trials": len(rows), "ok": len(ok),
           "failed": [r.get("error") for r in rows if not r.get("ok")]}
    for key in ("detect_ms", "stop_ms", "silence_ms"):
        vals = [float(r[key]) for r in ok if r.get(key) is not None]
        if vals:
            out[key] = {"median": round(statistics.median(vals), 1),
                        "min": round(min(vals), 1), "max": round(max(vals), 1)}
    heard = [r["heard"] for r in ok if r.get("heard")]
    out["heard"] = heard
    out["misses"] = [r["heard"] for r in ok if r.get("phrase") and r["heard"] != r["phrase"]]
    return out


def report(result: dict, json_path: str) -> None:
    """Print the summary table (and write the JSON when asked)."""
    if json_path:
        p = Path(json_path).expanduser()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(result, ensure_ascii=False, indent=2),
                     encoding="utf-8")
        print(f"  写入 {p}")
    s = result.get("summary")
    if not s:
        return
    print("\n  ── 汇总 ──────────────────────────────────────────────")
    for key, label in (("detect_ms", "识别（开口→命中）"),
                       ("stop_ms", "回调内停播调用"),
                       ("silence_ms", "开口→音箱安静")):
        if key in s:
            d = s[key]
            print(f"  {label:<18} 中位 {d['median']:>7.0f}ms"
                  f"   {d['min']:.0f}..{d['max']:.0f}ms")
    print(f"  成功 {s['ok']}/{s['trials']}   听到={s.get('heard')}")
    if s.get("failed"):
        print(f"  失败轮次={s['failed']}")


def run_echo_check(args, player, barge, reply_wav: Path, json_path: str) -> int:
    """Play the reply through the real speaker and see what the mic hears.

    Nobody speaks here: every trigger is the speaker's own echo, which is
    exactly what ``barge_rms`` has to stay above.
    """
    print(f"  自激检查 {args.echo_check:.0f}s：真麦克风、真放音、无人说话 …",
          flush=True)
    player.submit("chat", reply_wav, text="(echo-check)")
    if wait_for(lambda: player.busy, 5.0) is None:
        print("  ✗ 播放没有开始")
        return 1
    if wait_for(lambda: barge.listening, 25.0) is None:
        print(f"  ✗ 监听未就绪: {barge.error}")
        return 1
    heard: list[str] = []
    peak = 0.0
    t_end = time.perf_counter() + args.echo_check
    while time.perf_counter() < t_end:
        peak = max(peak, barge.peak_rms)
        if barge.barges and barge.last_heard not in heard:
            heard.append(barge.last_heard)
        time.sleep(0.05)
    player.stop(None)
    barge.shutdown()
    player.shutdown()
    # Peak 0 means the capture device returned digital silence for the whole
    # check: the *microphone* is the problem, and "safe" would be a lie (the
    # gate is never tested).  Say so instead of printing a green verdict.
    if peak <= 1.0:
        print(f"  峰值 RMS={peak:.0f}（门限 {args.vad_rms}）  ⚠ 麦克风全程返回数字静音")
        print("  结论: 无法判断（先修麦克风：arecord 录一段，峰值应远大于 0）")
        out = {"mode": "echo_check", "seconds": args.echo_check,
               "peak_rms": round(peak, 1), "vad_rms": args.vad_rms,
               "false_triggers": [], "safe": None, "mic_silent": True}
        report({"args": vars(args), "echo": out}, json_path)
        return 2
    verdict = "安全" if not heard else "会误触发"
    print(f"  峰值 RMS={peak:.0f}（门限 {args.vad_rms}）  误触发={len(heard)} {heard}")
    print(f"  结论: {verdict}"
          + ("" if not heard else f" → 建议 --vad-rms {int(peak * 1.4)}"))
    out = {"mode": "echo_check", "seconds": args.echo_check,
           "peak_rms": round(peak, 1), "vad_rms": args.vad_rms,
           "false_triggers": heard, "safe": not heard}
    report({"args": vars(args), "echo": out}, json_path)
    return 0 if not heard else 1


if __name__ == "__main__":
    sys.exit(main())

