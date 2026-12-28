#!/usr/bin/env python3
"""End-to-end acceptance self-test for the Pi local AI assistant.

Runs the assistant as a child process, drives its stdin, and checks the JSONL
event log -- so every PASS below is backed by an event that was actually
produced, not by an assumption about timing.

Checks
------
A. 环境        : Ollama reachable + model pulled, Piper voice present
B. 告警触发    : over-threshold sensor data -> spoken alarm, looping, then a
                 clean stop (and cut-off) once the value returns to normal
C. 告警抢占    : an alarm interrupts chat speech that is already playing
D. 对话        : text -> Ollama reply -> Piper WAV -> playback
E. 资源占用    : CPU / RSS / load / SoC temperature stay Pi-friendly
F. 硬件        : I2S amp playback, I2S mic capture, real DHT11, alarm from
                 real sensor data, end-to-end chat on the selected device
G. 语音输入    : Vosk model, Piper-synthesized ASR accuracy (3 phrases), and
                 the full WAV -> ASR -> Ollama -> Piper -> playback loop
H. 唤醒词      : config/alias matching, offline keyword spotting (positive and
                 false-trigger WAVs), the wake -> conversation loop, the
                 "empty text is discarded" rule, live 16 kHz mic streaming,
                 idle/recognition CPU, wake_stop/wake_start, and alert
                 pause/resume priority

Items that need hardware this machine does not have (e.g. the I2S overlay is
not enabled, no DHT11 answers on GPIO4) are reported as **SKIP with the reason**
-- never as PASS.  ``tools/dht_scan.py`` and ``tools/audio_scan.sh`` help find
mis-wired hardware.

Usage::

    ./.venv/bin/python tools/selftest.py            # everything
    ./.venv/bin/python tools/selftest.py --quick    # skip the chat turn
    ./.venv/bin/python tools/selftest.py --only F   # hardware only
    ./.venv/bin/python tools/selftest.py --only G   # ASR + voice loop
    ./.venv/bin/python tools/selftest.py --only H   # wake word only
"""

from __future__ import annotations

import argparse
import json
import os
import re
import select
import shutil
import statistics
import subprocess
import sys
import threading
import time
import wave
from difflib import SequenceMatcher
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = ROOT / ".venv" / "bin" / "python"


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
class Runner:
    """Start the assistant, feed it stdin, watch its stdout."""

    def __init__(self, args: list[str], log_dir: Path) -> None:
        self.log_dir = log_dir
        self.log_dir.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ, PYTHONPATH=str(ROOT), PYTHONUNBUFFERED="1")
        self.proc = subprocess.Popen(
            [str(PY), "-m", "assistant.app", *args],
            cwd=str(ROOT), env=env, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        self.out: list[str] = []
        self._tail = ""
        self.events_path = log_dir / "events.jsonl"

    # -- output ------------------------------------------------------------
    def read_until(self, pattern: str, timeout: float) -> bool:
        """Wait until the console output matches ``pattern`` (regex).

        Reads raw bytes with ``select`` instead of ``readline``: the REPL
        prompt (``你> ``) has no trailing newline, and after sensor lines are
        filtered from the console there may be no later newline to flush it.
        """
        rx = re.compile(pattern)
        deadline = time.time() + timeout
        fd = self.proc.stdout.fileno()
        while time.time() < deadline:
            if rx.search(self._tail):
                return True
            try:
                ready, _, _ = select.select([fd], [], [], 0.1)
            except (OSError, ValueError):                     # pragma: no cover
                return False
            if not ready:
                if self.proc.poll() is not None:
                    return bool(rx.search(self._tail))
                continue
            try:
                chunk = os.read(fd, 4096)
            except OSError:                                   # pragma: no cover
                return False
            if not chunk:
                if self.proc.poll() is not None:
                    return bool(rx.search(self._tail))
                continue
            text = chunk.decode("utf-8", "replace")
            self._tail += text
            self.out.append(text)
        return bool(rx.search(self._tail))

    def send(self, text: str) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(text + "\n")
        self.proc.stdin.flush()

    def console(self) -> str:
        return "".join(self.out)

    # -- events ------------------------------------------------------------
    def events(self) -> list[dict]:
        if not self.events_path.exists():
            return []
        out = []
        for line in self.events_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
        return out

    def wait_event(self, kind: str, timeout: float, min_count: int = 1,
                   where=None) -> dict | None:
        """Block until at least ``min_count`` events of ``kind`` exist."""
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            hits = [e for e in self.events()
                    if e["kind"] == kind and (where is None or where(e))]
            if len(hits) >= min_count:
                last = hits[-1]
                break
            if self.proc.poll() is not None:
                break
            time.sleep(0.2)
        return last

    def stop(self, timeout: float = 20.0) -> None:
        try:
            self.send("/quit")
        except (BrokenPipeError, AssertionError, ValueError):
            pass
        try:
            self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:                     # pragma: no cover
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        for line in self.proc.stdout:                          # drain
            self.out.append(line)
        try:                                                   # avoid GC noise
            if self.proc.stdin is not None:
                self.proc.stdin.close()
        except Exception:                                      # noqa: BLE001
            pass
        self.proc.stdin = None


class Report:
    def __init__(self) -> None:
        self.rows: list[tuple[str, str, str]] = []   # name, PASS/FAIL/SKIP, detail

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.rows.append((name, "PASS" if ok else "FAIL", detail))
        mark = "✅ PASS" if ok else "❌ FAIL"
        print(f"  {mark}  {name}" + (f"  -- {detail}" if detail else ""), flush=True)
        return bool(ok)

    def skip(self, name: str, detail: str = "") -> None:
        """Record a check that cannot run on this machine (no false PASS)."""
        self.rows.append((name, "SKIP", detail))
        print(f"  ⏭ SKIP  {name}" + (f"  -- {detail}" if detail else ""), flush=True)

    def summary(self) -> int:
        passed = sum(1 for _, s, _ in self.rows if s == "PASS")
        failed = sum(1 for _, s, _ in self.rows if s == "FAIL")
        skipped = sum(1 for _, s, _ in self.rows if s == "SKIP")
        print("=" * 74)
        print(f" 结果: {passed} 通过 / {failed} 失败 / {skipped} 跳过"
              f"（共 {len(self.rows)} 项）")
        if skipped:
            print(" 跳过的项目需要硬件/权限才能验证，原因见上（不会算作通过）")
        print("=" * 74)
        return 0 if failed == 0 else 1


# --------------------------------------------------------------------------
# checks
# --------------------------------------------------------------------------
def check_env(rep: Report, cfg_probe: dict) -> None:
    """A. environment: Ollama + model + voice model."""
    print("\n[A] 环境 / 依赖")
    import subprocess
    import urllib.request
    host = cfg_probe["host"]
    try:
        with urllib.request.urlopen(f"{host}/api/tags", timeout=8) as fh:
            tags = json.load(fh)
    except Exception as exc:                                  # noqa: BLE001
        # The server is a user-space process (no systemd unit): after a reboot it
        # is gone.  Start it once automatically, then retry.
        print(f"  （Ollama 未运行: {exc} -> 尝试 ./tools/start_ollama.sh）", flush=True)
        try:
            subprocess.run([str(ROOT / "tools" / "start_ollama.sh")],
                           capture_output=True, text=True, timeout=60)
        except Exception:                                     # noqa: BLE001
            pass
        try:
            with urllib.request.urlopen(f"{host}/api/tags", timeout=10) as fh:
                tags = json.load(fh)
        except Exception as exc2:                             # noqa: BLE001
            rep.check("Ollama 服务可达", False, str(exc2))
            rep.check("模型已拉取", False, "服务不可达")
            rep.check("Piper 语音模型存在", Path(cfg_probe["voice"]).exists())
            rep.check("Piper 语音配置存在",
                      Path(str(cfg_probe["voice"]) + ".json").exists())
            return
    names = [m.get("name", "") for m in tags.get("models", [])]
    rep.check("Ollama 服务可达", True, f"{host} 模型={names}")
    rep.check("模型已拉取", any(n.split(":")[0] == cfg_probe["model"].split(":")[0]
                                for n in names), cfg_probe["model"])
    voice = cfg_probe["voice"]
    rep.check("Piper 语音模型存在", voice.exists(), f"{voice.name} "
              f"{voice.stat().st_size // 1024 // 1024}MB" if voice.exists() else str(voice))
    rep.check("Piper 语音配置存在", Path(str(voice) + ".json").exists())


def check_alarm(rep: Report, run_dir: Path, hold: float = 14.0) -> dict:
    """B. over-threshold data -> looping spoken alarm -> silences when normal."""
    print("\n[B] 告警触发 / 循环播放 / 异常解除")
    script = f"t=40,h=85@s=0;t=24,h=48@s={hold:.0f}"
    runner = Runner(["--no-chat", "--sensor", "sim", "--sim-script", script,
                     "--sensor-interval", "1.0", "--alert-repeat", "4",
                     "--stats-interval", "5",
                     "--run-seconds", str(hold + 8), "--run-dir", str(run_dir),
                     "--quiet"], run_dir)
    runner.wait_event("summary", timeout=hold + 40)
    runner.stop()
    events = runner.events()
    kinds = [e["kind"] for e in events]
    raises = [e for e in events if e["kind"] == "alert_raise"]
    clears = [e for e in events if e["kind"] == "alert_clear"]
    repeats = [e for e in events if e["kind"] == "alert_repeat"]
    spoken = [e for e in events if e["kind"] == "speak_done"
              and e.get("speak_kind") == "alert" and (e.get("played")
                                                     or e.get("interrupted"))]
    started = [e for e in events if e["kind"] == "speak_start"
               and e.get("speak_kind") == "alert"]
    off = [e for e in events if e["kind"] == "alarm_off"]
    sensor_n = kinds.count("sensor_reading")

    rep.check("传感器进程在采样", sensor_n >= hold - 2, f"{sensor_n} 次读数")
    rep.check("超阈值即触发告警", len(raises) >= 2,
              f"{len(raises)} 条规则: {sorted({e['rule'] for e in raises})}")
    rep.check("告警语音被合成并播放", bool(started) and bool(spoken),
              f"开始播放 {len(started)} 段，完整/被打断 {len(spoken)} 段")
    rep.check("异常未解除时循环播报", len(repeats) >= 1, f"重复 {len(repeats)} 次")
    rep.check("恢复正常后自动解除", len(clears) >= 2, f"{len(clears)} 条")
    rep.check("解除后停止告警音", len(off) >= 1)
    off_idx = next((i for i, e in enumerate(events)
                    if e["kind"] == "alarm_off"), None)
    late = ([e for e in events[off_idx + 1:]
             if e["kind"] == "speak_start" and e.get("speak_kind") == "alert"]
            if off_idx is not None else [])
    rep.check("解除后不再播放残留告警", off_idx is not None and not late,
              f"仍有 {len(late)} 段在解除后开始播放" if late else "无残留")
    stops = [e for e in events if e["kind"] == "speak_done" and e.get("interrupted")]
    rep.check("解除时立即打断告警音", len(stops) >= 1,
              f"{len(stops)} 段被打断（不必等念完）")
    summary = next((e for e in events if e["kind"] == "summary"), {})
    return {"events": events, "summary": summary, "alarm": summary.get("alerts", {}),
            "rises": raises, "repeats": repeats, "clears": clears}


def check_preempt(rep: Report, run_dir: Path) -> None:
    """C. an alarm must cut off chat speech that is already playing."""
    print("\n[C] 告警抢占正在播放的对话语音")
    runner = Runner(["--sensor", "sim", "--sim-profile", "normal",
                     "--alert-repeat", "6", "--run-dir", str(run_dir)],
                    run_dir)
    # wait for the TTS model to be loaded so the chat utterance really plays
    if not runner.read_until(r"tts_ready", timeout=90):
        rep.check("TTS 就绪", False, "等待 tts_ready 超时")
        runner.stop()
        return
    runner.read_until(r"你>", timeout=30)
    # a long text guarantees the chat audio is still playing when the alarm is ready
    long_text = ("这是一段很长的对话播报，用来确认告警声音会立即打断正在播放的语音。"
                 "第二句话让它持续得更久一些。第三句话用来留出足够的重叠时间。")
    runner.send(f"/say {long_text}")
    started = runner.wait_event("speak_start", timeout=90,
                               where=lambda e: e.get("speak_kind") == "chat")
    rep.check("对话语音开始播放", started is not None,
              f"{started['text'][:16]!r}" if started else "未开始")
    if started is None:
        runner.stop()
        return
    time.sleep(1.0)                       # let it be mid-sentence
    runner.send("/temp 45 90 4")          # over-threshold while it plays
    raised = runner.wait_event("alert_raise", timeout=40)
    rep.check("注入超阈值读数触发告警", raised is not None,
              f"{raised.get('value')} > {raised.get('threshold')}" if raised else "")
    stopped = runner.wait_event("speak_done", timeout=90,
                               where=lambda e: e.get("speak_kind") == "chat"
                               and e.get("interrupted"))
    rep.check("告警打断已播放的对话语音", stopped is not None,
              f"播放 {stopped.get('seconds')}s 后被打断" if stopped else
              "对话语音已自然播完（未发生重叠）")
    alert_play = runner.wait_event("speak_start", timeout=90,
                                  where=lambda e: e.get("speak_kind") == "alert")
    rep.check("告警语音接续播放", alert_play is not None)
    runner.stop()


def check_chat(rep: Report, run_dir: Path, question: str) -> dict:
    """D. text -> Ollama -> Piper -> speaker."""
    print("\n[D] 对话链路：文字 -> Ollama -> Piper -> 播放")
    runner = Runner(["--ask", question, "--sensor", "sim",
                     "--sim-profile", "normal", "--run-dir", str(run_dir)],
                    run_dir)
    reply = runner.wait_event("chat_reply", timeout=180)
    runner.stop()
    events = runner.events()
    tts = [e for e in events if e["kind"] == "tts_done" and e.get("speak_kind") == "chat"]
    done = [e for e in events if e["kind"] == "speak_done" and e.get("speak_kind") == "chat"]
    rep.check("Ollama 给出回复", bool(reply) and len(reply.get("text", "")) > 0,
              f"{reply['text'][:40]!r} ({reply['llm_ms']}ms, "
              f"{reply.get('eval_count')} tok)" if reply else "")
    rep.check("Piper 合成语音", bool(tts) and tts[0].get("audio_s", 0) > 0.3,
              f"{tts[0]['audio_s']}s 语音 / {tts[0]['tts_ms']}ms 合成 "
              f"(rtf={tts[0]['rtf']})" if tts else "")
    peaks = []
    for event in tts:
        wav = Path(event["wav"])
        if wav.exists():
            with wave.open(str(wav)) as fh:
                raw = fh.readframes(min(fh.getnframes(), 200000))
            peak = max((abs(int.from_bytes(raw[i:i + 2], "little", signed=True))
                        for i in range(0, len(raw) - 1, 2)), default=0)
            peaks.append(peak)
    rep.check("WAV 内容非静音", bool(peaks) and all(p > 500 for p in peaks),
              f"峰值={peaks}")
    rep.check("语音播放成功", any(e.get("played") for e in done),
              f"{done[0].get('seconds')}s, backend={done[0].get('backend')}"
              if done else "")
    return {"reply": reply or {}, "tts": tts[0] if tts else {},
            "played": done[0] if done else {}}


# --------------------------------------------------------------------------
# hardware phase
# --------------------------------------------------------------------------
def _tone_wav(path: Path, seconds: float = 1.0, freq: float = 880.0) -> Path:
    """Write a stereo 48 kHz sine so I2S amps (which expect 48k) get a signal."""
    import math
    rate = 48000
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        buf = bytearray()
        for i in range(int(rate * seconds)):
            v = int(9000 * math.sin(2 * math.pi * freq * i / rate))
            buf += v.to_bytes(2, "little", signed=True) * 2
        wf.writeframes(bytes(buf))
    return path


def _play_on(device: str, wav: Path) -> tuple[bool, float, str]:
    import subprocess as sp
    aplay = shutil.which("aplay") or "/usr/bin/aplay"
    t0 = time.time()
    proc = sp.run([aplay, "-q", "-D", device, str(wav)], capture_output=True,
                  text=True, timeout=60)
    return proc.returncode == 0, round(time.time() - t0, 2), proc.stderr.strip()


def _read_dht(pin: int, model: str, count: int = 5) -> dict:
    """Read a real DHT sensor through the project's own driver."""
    sys.path.insert(0, str(ROOT))
    from assistant.config import Config
    from assistant.sensors import DHT11Reader
    try:
        reader = DHT11Reader(Config(dht_pin=pin, dht_model=model))
    except Exception as exc:                                  # noqa: BLE001
        return {"ok": False, "error": f"驱动不可用: {exc}", "backend": None}
    values, errors = [], []
    for _ in range(count):
        t0 = time.perf_counter()
        try:
            t, h = reader.read()
            values.append({"t": t, "h": h,
                           "ms": round((time.perf_counter() - t0) * 1000, 1)})
        except Exception as exc:                              # noqa: BLE001
            errors.append(str(exc))
        time.sleep(max(0.0, 1.1 - (time.perf_counter() - t0)))
    return {"ok": bool(values), "values": values, "errors": errors[:3],
            "count": count, "backend": reader.backend}


def check_hardware(rep: Report, base: Path, probe) -> dict:
    """F. real hardware: I2S playback, mic capture, DHT11, real-data alarm."""
    print("\n[F] 硬件：I2S 功放 / 麦克风 / 真实 DHT11")
    sys.path.insert(0, str(ROOT))
    from assistant.audio import i2s_playback_devices, list_capture_devices
    from assistant.mic import MicUnavailable, analyse, record

    hw: dict = {}

    # --- F0: the analysis layer itself (no hardware needed) ----------------
    unit = subprocess.run([str(PY), str(ROOT / "tools" / "test_mic_analysis.py")],
                          capture_output=True, text=True, timeout=180)
    rep.check("麦克风分析算法（合成信号单测）", unit.returncode == 0,
              "tools/test_mic_analysis.py" if unit.returncode == 0
              else unit.stdout.strip().splitlines()[-1] if unit.stdout.strip() else "失败")

    # --- F1: I2S playback -------------------------------------------------
    i2s = i2s_playback_devices()
    tone = _tone_wav(base / "tone-48k.wav")
    if not i2s:
        rep.skip("I2S 功放播放测试音",
                 "未检测到 I2S 声卡（overlay 未启用或未重启）："
                 "sudo ./tools/enable_i2s.sh && sudo reboot")
    else:
        ok, secs, err = _play_on(i2s[0], tone)
        rep.check("I2S 功放播放测试音", ok and secs >= 0.8,
                  f"{i2s[0]} 播放 {secs}s" + (f"，错误: {err[:80]}" if err else ""))
        hw["i2s_device"] = i2s[0]

    # --- F2: microphone capture ------------------------------------------
    caps = list_capture_devices()
    if not caps:
        rep.skip("I2S 麦克风录音",
                 "arecord -l 为空（同样需要 I2S overlay）；接好 INMP441 后会出现新卡")
        hw["mic"] = {"ok": False, "reason": "no capture device"}
    else:
        try:
            info = record(probe, 3.0, base / "mic-3s.wav")
            res = analyse(info["path"])
            left = res["per_channel"][0]
            # Presence check, not a loudness check: a quiet room can have a
            # low RMS even though the microphone is working.  A dead mic has
            # a -120 dBFS peak (all-zero samples).
            good = (not left["silent"]) \
                and (left["peak_dbfs"] or -120) > -50
            rep.check("I2S 麦克风录音（左声道有信号）", good,
                      f"{info['device']} {res['seconds']}s, RMS={left['rms_dbfs']}dBFS, "
                      f"峰值={left['peak_dbfs']}dBFS, 过载={left['clipped_samples']}")
            hw["mic"] = {"ok": good, "device": info["device"], **res}
        except MicUnavailable as exc:
            rep.check("I2S 麦克风录音", False, str(exc)[:160])
            hw["mic"] = {"ok": False, "reason": str(exc)}

    # --- F3: real DHT11 ---------------------------------------------------
    dht = _read_dht(pin=4, model="DHT11", count=5)
    hw["dht"] = dht
    if not dht["ok"]:
        tried = dht.get("count", 5)
        rep.skip("真实 DHT11 读数（BCM4）",
                 f"{tried} 次读取均失败（GPIO4 无应答/校验失败，传感器未接、"
                 f"未供电或缺上拉）；用 tools/dht_scan.py 扫引脚")
    else:
        temps = [v["t"] for v in dht["values"]]
        hums = [v["h"] for v in dht["values"]]
        ms = [v["ms"] for v in dht["values"]]
        sane = (all(-10 <= t <= 60 for t in temps)
                and all(0 <= h <= 100 for h in hums) and max(ms) < 200)
        rep.check("真实 DHT11 读数（5 次）", sane,
                  f"T={min(temps)}~{max(temps)}°C, H={min(hums)}~{max(hums)}%, "
                  f"单次读取 {max(ms)}ms, backend={dht['backend']}")

    # --- F4: alarm driven by *real* sensor data ---------------------------
    if not dht["ok"]:
        rep.skip("真实数据触发告警",
                 "没有 DHT11 读数，无法制造真实越限；"
                 "告警链路已由 [B]/[C] 用注入数据验证")
    else:
        # Put the threshold just below ambient: the real sensor exceeds it.
        ambient = min(v["t"] for v in dht["values"])
        threshold = round(ambient - 3.0, 1)
        runner = Runner(["--no-chat", "--sensor", "dht11", "--dht-pin", "4",
                         "--temp-high", str(threshold), "--alert-repeat", "4",
                         "--stats-interval", "5", "--run-seconds", "14",
                         "--run-dir", str(base / "real-alarm"), "--quiet"],
                        base / "real-alarm")
        runner.wait_event("summary", timeout=70)
        runner.stop()
        events = runner.events()
        raises = [e for e in events if e["kind"] == "alert_raise"
                  and e.get("rule") == "temperature_high"]
        clears = [e for e in events if e["kind"] == "alert_clear"
                  and e.get("rule") == "temperature_high"]
        spoken = [e for e in events if e["kind"] == "speak_done"
                  and e.get("speak_kind") == "alert"]
        rep.check("真实数据触发告警（阈值设在实际温度下方 3°C）",
                  bool(raises) and bool(spoken),
                  f"温度≈{ambient}°C > 阈值 {threshold}°C，触发 {len(raises)} 次，"
                  f"解除 {len(clears)} 次，告警播出 {len(spoken)} 段")
        hw["real_alarm"] = {"ambient": ambient, "threshold": threshold,
                            "raises": len(raises), "clears": len(clears)}

    # --- F5: end-to-end chat on the selected output ----------------------
    print("\n[F5] 端到端：文字 → Ollama → Piper → 实际输出设备")
    runner = Runner(["--ask", "你好", "--sensor", "sim", "--sensor-interval", "2",
                     "--stats-interval", "3", "--run-dir", str(base / "e2e")],
                    base / "e2e")
    reply = runner.wait_event("chat_reply", timeout=180)
    runner.stop()
    events = runner.events()
    dev = next((e.get("device") for e in events if e["kind"] == "audio_device"), None)
    done = [e for e in events if e["kind"] == "speak_done"
            and e.get("speak_kind") == "chat"]
    rep.check("端到端对话播放", bool(reply) and any(e.get("played") for e in done),
              f"回复 {len(reply.get('text', '')) if reply else 0} 字，播放 "
              f"{done[0].get('seconds') if done else 0}s，设备={dev or '?'}")
    hw["e2e"] = {"device": dev,
                 "played": bool(done and done[0].get("played")),
                 "llm_ms": reply.get("llm_ms") if reply else None}
    if i2s:
        good = bool(dev) and dev.startswith(i2s[0].split(",")[0])
        rep.check("对话语音走的是 I2S 声卡", good,
                  f"实际设备 {dev}，期望 {i2s[0]}" if not good else str(dev))
    else:
        rep.skip("对话语音走的是 I2S 声卡",
                 f"当前回退到 {dev or '?'}（没有 I2S 声卡）")
    return hw


def check_asr(rep: Report, base: Path, probe) -> dict:
    """G. Vosk ASR + the full voice-input -> chat -> TTS loop."""
    print("\n[G] 语音输入 / ASR（Vosk 离线识别）")
    sys.path.insert(0, str(ROOT))
    from assistant.asr import VoskASR
    base.mkdir(parents=True, exist_ok=True)
    asr = VoskASR(probe)
    missing = asr.missing_files()
    if missing:
        rep.check("Vosk 模型文件完整", False,
                  f"{probe.asr_model} 缺少 {', '.join(missing)}；"
                  "运行 ./tools/install.sh 下载")
        rep.skip("Vosk 识别成功率（3 句 Piper 语音）", "模型缺失")
        rep.skip("语音对话闭环：识别文字 → Ollama 回复", "模型缺失")
        rep.skip("语音对话闭环：Piper 播报", "模型缺失")
        return {"ok": False, "missing": missing}
    try:
        asr.load()
        rep.check("Vosk 模型完整并可加载", True,
                  f"{Path(probe.asr_model).name}, 加载 {asr.load_s}s")
    except Exception as exc:                                  # noqa: BLE001
        rep.check("Vosk 模型完整并可加载", False, str(exc)[:180])
        rep.skip("Vosk 识别成功率（3 句 Piper 语音）", "模型加载失败")
        rep.skip("语音对话闭环：识别文字 → Ollama 回复", "模型加载失败")
        rep.skip("语音对话闭环：Piper 播报", "模型加载失败")
        return {"ok": False, "error": str(exc)}

    phrases = ["你好今天天气怎么样", "请介绍一下你自己", "现在几点了"]
    wavs: list[tuple[str, Path]] = []
    synth_error = ""
    try:
        from piper import PiperVoice
        from piper.config import SynthesisConfig
        voice = PiperVoice.load(str(probe.voice_model),
                                config_path=str(probe.voice_config))
        syn = SynthesisConfig()
        for i, text in enumerate(phrases):
            out = base / f"piper-{i}.wav"
            with wave.open(str(out), "wb") as wf:
                voice.synthesize_wav(text, wf, syn_config=syn)
            wavs.append((text, out))
    except Exception as exc:                                  # noqa: BLE001
        synth_error = str(exc)
    rep.check("Piper 生成 ASR 测试语音（3 句）",
              len(wavs) == len(phrases),
              f"{len(wavs)}/{len(phrases)} 句" +
              (f"，错误: {synth_error[:120]}" if synth_error else ""))

    results = []
    for text, wav in wavs:
        try:
            res = asr.transcribe(wav)
            ratio = SequenceMatcher(None, text, res["text"]).ratio()
            results.append({"expected": text, "asr": res["text"],
                            "ratio": round(ratio, 3),
                            "confidence": res["confidence"],
                            "asr_ms": res["asr_ms"]})
        except Exception as exc:                              # noqa: BLE001
            results.append({"expected": text, "asr": "", "ratio": 0.0,
                            "error": str(exc)})
    passed = sum(1 for r in results if r["ratio"] >= 0.6)
    detail = "；".join(f"{r['expected']}→{r['asr'] or '?'}({r['ratio']:.2f})"
                      for r in results)
    rep.check("Vosk 识别成功率（3 句 Piper 语音）", passed >= 2,
              f"{passed}/{len(phrases)} 通过；{detail}")

    loop = {}
    loop_wav = wavs[0][1] if wavs else None
    if loop_wav is None:
        rep.skip("语音对话闭环：识别文字 → Ollama 回复", "没有测试 WAV")
        rep.skip("语音对话闭环：Piper 播报", "没有测试 WAV")
    else:
        run_dir = base / "loop"
        runner = Runner(["--voice-test", str(loop_wav), "--sensor", "sim",
                         "--sim-profile", "normal", "--run-dir", str(run_dir)],
                        run_dir)
        asr_ev = runner.wait_event("asr_result", timeout=90)
        reply = runner.wait_event("chat_reply", timeout=120)
        spoken = runner.wait_event(
            "speak_done", timeout=120,
            where=lambda e: e.get("speak_kind") == "chat"
            and (e.get("played") or e.get("interrupted")))
        runner.stop()
        rep.check("语音对话闭环：识别文字 → Ollama 回复",
                  bool(asr_ev) and bool(reply),
                  f"识别={asr_ev.get('text') if asr_ev else '?'}，"
                  f"回答={reply.get('text') if reply else '?'}")
        rep.check("语音对话闭环：Piper 播报",
                  bool(spoken) and (spoken.get("played") or spoken.get("interrupted")),
                  f"{spoken.get('seconds')}s，后端={spoken.get('backend')}"
                  if spoken else "未播放")
        loop = {"asr": asr_ev or {}, "reply": reply or {},
                "spoken": spoken or {}}

    out = {"ok": True, "load_s": asr.load_s, "results": results, "loop": loop}
    (base / "asr.json").write_text(json.dumps(out, ensure_ascii=False, indent=2),
                                   encoding="utf-8")
    return out


# --------------------------------------------------------------------------
# wake-word phase
# --------------------------------------------------------------------------
def _fifo_send(path: Path, line: str, timeout: float = 3.0) -> bool:
    """Write one command to the control FIFO without hanging if nobody reads."""
    outcome: list[object] = []

    def _writer() -> None:
        try:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(line + "\n")
            outcome.append(True)
        except OSError as exc:                               # pragma: no cover
            outcome.append(exc)

    th = threading.Thread(target=_writer, daemon=True)
    th.start()
    th.join(timeout)
    return bool(outcome and outcome[0] is True)


def _silence_wav(path: Path, seconds: float = 4.0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x00" * int(16000 * seconds))
    return path


def _load_piper(probe):
    from piper import PiperVoice
    from piper.config import SynthesisConfig
    voice = PiperVoice.load(str(probe.voice_model),
                            config_path=str(probe.voice_config))
    return voice, SynthesisConfig()


def _synth(voice, syn, text: str, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        voice.synthesize_wav(text, wf, syn_config=syn)
    return path


def check_wake(rep: Report, base: Path, probe) -> dict:
    """H. wake words: config, spotting, loop, discard, CPU, controls, alarms."""
    print("\n[H] 唤醒词 / 免按键语音（Vosk 流式关键字检测）")
    sys.path.insert(0, str(ROOT))
    from assistant.asr import VoskASR
    from assistant.config import Config
    from assistant.wake import (WakeMatcher, WakeWord, apply_wake_settings,
                                detect_wav)

    base.mkdir(parents=True, exist_ok=True)
    cfg_path = Path(probe.wake_config or (ROOT / "config" / "wake.json"))
    words = tuple(probe.wake_words)
    out: dict = {"config": str(cfg_path), "words": [w.phrase for w in words]}

    # --- H1: configuration + precedence ----------------------------------
    rep.check("唤醒词配置可读（config/wake.json）",
              cfg_path.exists() and bool(words),
              f"{cfg_path.name}: {len(words)} 个词 {[w.phrase for w in words]}, "
              f"唤醒后录音 {probe.wake_seconds:g}s")
    if not words:
        rep.skip("唤醒词匹配（空格/同音别名/模糊）", "没有配置唤醒词")
        rep.skip("唤醒词检测（短句）", "没有配置唤醒词")
        rep.skip("非唤醒词不触发（3 句）", "没有配置唤醒词")
        rep.skip("唤醒后自动对话闭环", "没有配置唤醒词")
        rep.skip("唤醒后空文本丢弃（不调用 Ollama）", "没有配置唤醒词")
        rep.skip("真实麦克风 16k 流式聆听", "没有配置唤醒词")
        rep.skip("空闲聆听 CPU", "没有配置唤醒词")
        rep.skip("wake_stop / wake_start", "没有配置唤醒词")
        rep.skip("告警期间暂停唤醒、解除后恢复", "没有配置唤醒词")
        return {"ok": False, "reason": "no wake words"}

    env_cfg = Config(root=ROOT).resolve_paths()
    apply_wake_settings(
        env_cfg, cfg_path,
        overrides={"wake_fuzzy": 0.8, "wake_words": (WakeWord("测试词"),)},
        env={"PI_WAKE_WORDS": "环境词", "PI_WAKE_FUZZY": "0.9",
             "PI_WAKE_ENABLED": "1"})
    precedence = (env_cfg.wake_fuzzy == 0.8
                  and env_cfg.wake_words[0].phrase == "测试词"
                  and env_cfg.wake_enabled)
    rep.check("优先级：config/wake.json < PI_WAKE_* < 命令行", precedence,
              f"fuzzy={env_cfg.wake_fuzzy}, words="
              f"{[w.phrase for w in env_cfg.wake_words]}, "
              f"enabled={env_cfg.wake_enabled}")

    # --- H2: matcher (spacing, aliases, fuzzy, negatives) ----------------
    matcher = WakeMatcher(words, probe.wake_fuzzy)
    positives: list[tuple[str, str]] = []
    for word in words:
        positives.append((" ".join(word.phrase), word.phrase))
        for alias in word.aliases[:2]:
            positives.append(("  ".join(alias), word.phrase))
    negatives = ["今天天气怎么样", "现在几点了", "请介绍一下你自己"]
    bad_pos = []
    for text, expected in positives:
        hit = matcher.match(text)
        if hit is None or hit.phrase != expected:
            bad_pos.append(f"{text}→{hit.phrase if hit else 'None'}")
    bad_neg = [text for text in negatives if matcher.match(text)]
    if any(w.phrase.startswith("小派") for w in words):
        # A prefix alone must never wake the assistant.
        if matcher.match("小拍"):
            bad_neg.append("小拍(前缀)")
    rep.check("唤醒词匹配（Vosk 空格 / 同音别名 / 模糊窗口）",
              not bad_pos and not bad_neg,
              f"{len(positives)} 个正例" +
              (f"；失败: {bad_pos + bad_neg}" if bad_pos or bad_neg else "；3 个负例未触发"))

    # --- H3: offline spotting on Piper speech ----------------------------
    try:
        voice, syn = _load_piper(probe)
    except Exception as exc:                                  # noqa: BLE001
        rep.check("Piper 生成唤醒测试语音", False, str(exc)[:150])
        for name in ("唤醒词检测（单词短句）", "唤醒词检测（句中提前命中）",
                     "非唤醒词不触发（3 句）", "唤醒后自动对话闭环",
                     "唤醒后无有效文本→丢弃（不调用 Ollama）",
                     "真实麦克风 16k 流式聆听", "空闲聆听 CPU",
                     "wake_stop / wake_start", "告警期间暂停唤醒、解除后恢复"):
            rep.skip(name, "Piper 不可用")
        return {"ok": False, "error": str(exc)}
    phrase = words[0].phrase
    long_text = f"{phrase}，今天天气怎么样"
    nonwake = ["你好，今天天气怎么样", "现在几点了", "请介绍一下你自己"]
    short_wav = _synth(voice, syn, phrase, base / "wake-short.wav")
    long_wav = _synth(voice, syn, long_text, base / "wake-long.wav")
    neg_wavs = [_synth(voice, syn, text, base / f"nonwake-{i}.wav")
                for i, text in enumerate(nonwake)]
    question_wav = _synth(voice, syn, "你好，请用一句话介绍你自己",
                          base / "question.wav")
    silence_wav = _silence_wav(base / "silence-4s.wav", 4.0)
    rep.check("Piper 生成唤醒测试语音", short_wav.exists() and question_wav.exists(),
              f"{phrase!r} + 长句 + 3 句非唤醒词")

    asr = VoskASR(probe)
    try:
        asr.load()
        rep.check("Vosk 模型可用于唤醒检测", asr.model is not None,
                  f"加载 {asr.load_s}s，预热 {asr.warm_s}s")
    except Exception as exc:                                  # noqa: BLE001
        rep.check("Vosk 模型可用于唤醒检测", False, str(exc)[:160])
        for name in ("唤醒词检测（单词短句）", "唤醒词检测（句中提前命中）",
                     "非唤醒词不触发（3 句）", "唤醒后自动对话闭环",
                     "唤醒后无有效文本→丢弃（不调用 Ollama）",
                     "真实麦克风 16k 流式聆听", "空闲聆听 CPU",
                     "wake_stop / wake_start", "告警期间暂停唤醒、解除后恢复"):
            rep.skip(name, "Vosk 不可用")
        return {"ok": False, "error": str(exc)}

    short = detect_wav(probe, short_wav, asr=asr)
    long = detect_wav(probe, long_wav, asr=asr)
    rep.check("唤醒词检测（单词短句，Vosk 流式）", bool(short.get("detected")),
              (f"命中={short.get('phrase')} 别名={short.get('alias')} "
               f"@{short.get('at_s')}s（音频 {short.get('audio_s')}s，"
               f"解码 CPU {short.get('cpu_s')}s）") if short.get("detected")
              else f"未命中；Vosk 听到 {short.get('heard')}")
    early = (bool(long.get("detected")) and long.get("at_s") is not None
             and long.get("at_s") < (long.get("file_s") or 0) - 0.3)
    rep.check("唤醒词检测（句中提前命中，无需等整句）", early,
              (f"@{long.get('at_s')}s / 整段 {long.get('file_s')}s，"
               f"别名={long.get('alias')}") if long.get("detected") else "未命中")

    neg_results = [detect_wav(probe, wav, asr=asr) for wav in neg_wavs]
    fired = [r for r in neg_results if r.get("detected")]
    rep.check("非唤醒词不触发（3 句）", not fired,
              "；".join(f"{n}→{r.get('phrase')}"
                        for n, r in zip(nonwake, neg_results))
              if fired else "3 句均未触发")


    # --- H4: wake -> record/ASR/Ollama/Piper playback ---------------------
    run_dir = base / "loop"
    runner = Runner(["--wake", "--wake-source", f"file:{long_wav}",
                     "--wake-capture", str(question_wav),
                     "--wake-stats-interval", "2", "--sensor", "sim",
                     "--sim-profile", "normal", "--run-seconds", "60",
                     "--run-dir", str(run_dir), "--no-chat", "--quiet"], run_dir)
    detected = runner.wait_event("wake_detected", 60)
    asr_ev = runner.wait_event("asr_result", 60,
                               where=lambda e: e.get("source") == "wake")
    reply = runner.wait_event("chat_reply", 120)
    spoken = runner.wait_event(
        "speak_done", 120,
        where=lambda e: e.get("speak_kind") == "chat"
        and (e.get("played") or e.get("interrupted")))
    voice_ev = runner.wait_event("voice_turn", 120,
                                 where=lambda e: e.get("source") == "wake")
    turn_done = runner.wait_event("wake_turn_done", 120)
    runner.stop(timeout=8)
    loop_ok = bool(detected and asr_ev and reply and spoken and voice_ev
                   and turn_done and turn_done.get("ok"))
    rep.check("唤醒后自动录音→识别→Ollama→Piper→播放", loop_ok,
              f"唤醒 {detected.get('phrase') if detected else '?'} "
              f"@{detected.get('at_s') if detected else '?'}s → "
              f"识别 {asr_ev.get('text') if asr_ev else '?'} → "
              f"回答 {str(reply.get('text'))[:18] if reply else '?'} → "
              f"播放 {spoken.get('seconds') if spoken else 0}s")
    out["loop"] = {"detected": detected or {}, "asr": asr_ev or {},
                   "reply": reply or {}, "spoken": spoken or {},
                   "turn": turn_done or {}}

    # --- H5: empty recognition must not reach Ollama ----------------------
    run_dir = base / "discard"
    runner = Runner(["--wake", "--wake-source", f"file:{long_wav}",
                     "--wake-capture", str(silence_wav),
                     "--wake-stats-interval", "2", "--sensor", "sim",
                     "--sim-profile", "normal", "--run-seconds", "50",
                     "--run-dir", str(run_dir), "--no-chat", "--quiet"], run_dir)
    detected = runner.wait_event("wake_detected", 60)
    discarded = runner.wait_event("wake_discarded", 60)
    turn_done = runner.wait_event("wake_turn_done", 60)
    runner.stop(timeout=8)
    events = runner.events()
    idx = next((i for i, e in enumerate(events)
                if e["kind"] == "wake_detected"), None)
    later = events[idx + 1:] if idx is not None else []
    chat_after = [e for e in later if e["kind"] in ("chat_ask", "chat_reply")]
    rep.check("唤醒后无有效文本→丢弃（不调用 Ollama）",
              bool(detected and discarded and turn_done
                   and not turn_done.get("ok") and not chat_after),
              f"唤醒后 4s 识别为空；chat_ask/chat_reply 事件={len(chat_after)}；"
              f"turn_ok={turn_done.get('ok') if turn_done else '?'}")
    out["discard"] = {"detected": detected or {}, "discarded": discarded or {},
                      "chat_after": len(chat_after)}


    # --- H6: live mic, idle CPU, FIFO controls, alarm priority ------------
    fifo = base / "wake-control.fifo"
    run_dir = base / "live"
    runner = Runner(["--wake", "--wake-capture", str(silence_wav),
                     "--wake-stats-interval", "2", "--alert-repeat", "5",
                     "--sensor", "sim", "--sim-profile", "normal",
                     "--control-fifo", str(fifo), "--run-seconds", "150",
                     "--run-dir", str(run_dir), "--no-chat", "--quiet"], run_dir)
    listening = runner.wait_event(
        "wake_listening", 45, where=lambda e: e.get("source") == "mic")
    fmt = listening.get("format") if listening else ""
    rep.check("真实麦克风 16k 流式聆听（无需先录音）",
              bool(listening) and "16k" in str(fmt),
              f"{listening.get('device') if listening else '?'} {fmt}, "
              f"VAD={listening.get('vad') if listening else '?'}, "
              f"预热={listening.get('warm_ms') if listening else '?'}ms")

    time.sleep(10)                     # let the idle samples settle
    stats = [e for e in runner.events()
             if e["kind"] == "wake_stats" and e.get("phase") == "listen"
             and e.get("state") == "listening"]
    idle = [e.get("cpu_pct") for e in stats[-3:]
            if e.get("cpu_pct") is not None]
    median = statistics.median(idle) if idle else None
    rss = stats[-1].get("rss_mb") if stats else None
    rep.check("空闲聆听 CPU（VAD 关闭时不解码静音）",
              median is not None and median <= 15.0,
              f"最近采样 {idle}% 中位数 {median}%，RSS {rss}MB，"
              f"已跳过静音 {stats[-1].get('skipped_s') if stats else '?'}s")

    stop_ok = _fifo_send(fifo, "wake_stop")
    paused = runner.wait_event("wake_paused", 10,
                               where=lambda e: e.get("reason") == "user")
    rep.check("wake_stop 暂停聆听（释放麦克风，/voice 仍可用）",
              stop_ok and paused is not None,
              f"state={paused.get('state') if paused else '?'}")
    start_ok = _fifo_send(fifo, "wake_start")
    resumed = runner.wait_event("wake_state", 25,
                                where=lambda e: e.get("state") == "listening")
    rep.check("wake_start 恢复聆听", start_ok and resumed is not None,
              f"state={resumed.get('state') if resumed else '?'}")
    time.sleep(3)

    trig_ok = _fifo_send(fifo, "wake_trigger")
    det = runner.wait_event("wake_detected", 10,
                            where=lambda e: e.get("source") == "manual")
    asr_ev = runner.wait_event("asr_result", 30,
                               where=lambda e: e.get("source") == "wake")
    disc = runner.wait_event("wake_discarded", 30)
    cpu_s = asr_ev.get("cpu_s") if asr_ev else None
    rep.check("唤醒回合识别 CPU 可测（空文本仍丢弃，不调 Ollama）",
              trig_ok and det is not None and disc is not None
              and asr_ev is not None and cpu_s is not None,
              f"ASR CPU {cpu_s}s / {asr_ev.get('asr_ms') if asr_ev else '?'}ms，"
              f"丢弃={disc.get('reason') if disc else '?'}")

    temp_ok = _fifo_send(fifo, "temp 45 90 3")
    a_paused = runner.wait_event("wake_paused", 20,
                                 where=lambda e: e.get("reason") == "alert")
    a_resumed = runner.wait_event("wake_resumed", 60,
                                  where=lambda e: e.get("reason") == "alert")
    rep.check("告警期间暂停唤醒、解除后自动恢复",
              temp_ok and a_paused is not None and a_resumed is not None,
              f"pause={a_paused.get('state') if a_paused else '?'} → "
              f"resume={a_resumed.get('state') if a_resumed else '?'}")
    last = [e for e in runner.events() if e["kind"] == "wake_stats"]
    rss = last[-1].get("rss_mb") if last else None
    rep.check("唤醒监听内存合理（进程 RSS）",
              rss is not None and rss < 800, f"{rss}MB")
    out["live"] = {"listening": listening or {}, "idle_cpu": idle,
                   "idle_median": median, "asr": asr_ev or {},
                   "rss_mb": rss}
    runner.stop(timeout=8)

    (base / "wake.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"ok": True, **out}


def check_resources(rep: Report, run_dir: Path, alarm: dict, chat: dict) -> None:
    """E. CPU / memory stay comfortable on a Pi 4."""
    print("\n[E] 资源占用（树莓派稳定性）")
    events = alarm.get("events", [])
    res = [e for e in events if e["kind"] == "resources"]
    proc = (res[-1].get("proc") if res else {}) or {}
    final = alarm.get("summary", {}).get("resources", {}).get("proc", {})
    rss = {k: v.get("rss_mb") for k, v in final.items() if v.get("rss_mb") is not None}
    total = sum(v for v in rss.values() if v)
    sizes = ", ".join(f"{k}={v}MB" for k, v in rss.items())
    rep.check("各进程常驻内存合理", all((v or 0) < 800 for v in rss.values()) and rss,
              sizes)
    rep.check("全部进程内存合计 < 2GB", total < 2048, f"合计 {total:.0f}MB")
    mem = (res[-1].get("mem") if res else {}) or {}
    rep.check("系统内存仍有余量", (mem.get("MemAvailable") or 0) > 500,
              f"可用 {mem.get('MemAvailable')}MB / 共 {mem.get('MemTotal')}MB")
    temp = (res[-1].get("soc_temp_c") if res else None)
    rep.check("SoC 温度正常", temp is not None and temp < 80, f"{temp}°C")
    load = (res[-1].get("loadavg") if res else None)
    rep.check("负载可接受", load is not None and load[0] < 4.0, f"load1={load[0] if load else '?'}")
    # the sensor process must keep sampling while the CPU is busy synthesising
    readings = [e for e in alarm.get("events", []) if e["kind"] == "sensor_reading"]
    gaps = [round(b["t"] - a["t"], 2) for a, b in zip(readings, readings[1:])]
    worst = max(gaps) if gaps else 0
    rep.check("采样间隔不被 AI 拖慢（独立进程）", worst <= 2.0,
              f"最大间隔 {worst}s（设定 1.0s）")
    if chat:
        print(f"  参考延迟: LLM {chat['reply'].get('llm_ms')}ms, "
              f"TTS {chat['tts'].get('tts_ms')}ms, 播放 {chat['played'].get('seconds')}s")
    if proc:
        print(f"  进程采样: " + "  ".join(
            f"{k} {v.get('rss_mb')}MB/{v.get('cpu_pct')}%" for k, v in proc.items()))


# --------------------------------------------------------------------------
def main() -> int:
    ap = argparse.ArgumentParser(description="Pi 本地语音助手验收自检")
    ap.add_argument("--quick", action="store_true", help="跳过对话链路（省时）")
    ap.add_argument("--question", default="你好，请用一句话介绍你自己")
    ap.add_argument("--only", default="", help="只跑某个阶段，如 B / C / D / E / F / G / H")
    ap.add_argument("--keep", action="store_true", help="保留各阶段日志目录")
    args = ap.parse_args()
    only = args.only.upper()

    stamp = time.strftime("%Y%m%d-%H%M%S")
    base = ROOT / "logs" / f"selftest-{stamp}"
    base.mkdir(parents=True, exist_ok=True)
    rep = Report()

    sys.path.insert(0, str(ROOT))
    from assistant.app import build_parser, config_from_args
    probe = config_from_args(build_parser().parse_args(["--quiet"]))
    print("=" * 74)
    print(f" 树莓派本地 AI 助手 自检   {time.strftime('%Y-%m-%d %H:%M:%S')}")
    print(f" 日志目录: {base}")
    print("=" * 74)

    alarm = {"events": [], "summary": {}}
    chat: dict = {}
    asr: dict = {}
    if only in ("", "A"):
        check_env(rep, {"host": probe.ollama_host, "model": probe.model,
                        "voice": Path(probe.voice_model)})
    if only in ("", "B"):
        alarm = check_alarm(rep, base / "alarm")
    if only in ("", "C"):
        check_preempt(rep, base / "preempt")
    if only in ("", "D") and not args.quick:
        chat = check_chat(rep, base / "chat", args.question)
    if only in ("", "E"):
        check_resources(rep, base, alarm, chat)
    if only in ("", "F"):
        hw = check_hardware(rep, base / "hardware", probe)
        (base / "hardware.json").write_text(
            json.dumps(hw, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n  硬件报告: {base / 'hardware.json'}")
    if only in ("", "G"):
        asr = check_asr(rep, base / "asr", probe)
        if asr.get("ok"):
            print(f"\n  ASR 报告: {base / 'asr' / 'asr.json'}")
    if only in ("", "H"):
        wake = check_wake(rep, base / "wake", probe)
        if wake.get("ok"):
            print(f"\n  唤醒报告: {base / 'wake' / 'wake.json'}")
    return rep.summary()


if __name__ == "__main__":
    sys.exit(main())
