#!/usr/bin/env python3
"""对比“空闲”与“YOLO 在跑”时的纯文本延迟，量化视觉推理的 CPU 抢占。

背景：``smart-home`` 的摄像头管线在 Pi 上以 ~2 Hz 跑 YOLOv8n-256（2 线程，
nice 10），``llama-server`` 同样吃满剩余核心。两者叠加时语音回复变慢是
预期，但“慢多少”必须实测，否则调参会变成猜。

本脚本按阶段跑同一组问题：

    1. idle        —— 不加载任何额外负载（基线）
    2. yolo        —— 由 ``tools/yolo_load.py`` 制造线上强度的推理负载
    3. idle-after  —— 停掉负载，确认延迟回到基线（排除模型被换出）

每个阶段用 ``bench_text.chat_once`` 发同样的请求，同时后台每 0.5 s 采样一次
``/proc/stat``，报告系统忙闲比例；结论就是 TTFT / 整段 / tok/s 的变化幅度。

    ./.venv/bin/python tools/bench_contention.py
    ./.venv/bin/python tools/bench_contention.py --runs 4 --hz 0 --threads 4
    ./.venv/bin/python tools/bench_contention.py --json logs/bench-contention.json
"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for extra in (str(ROOT), str(HERE)):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from assistant.config import Config                       # noqa: E402
from bench_text import chat_once, print_summary, summarize   # noqa: E402

ESP32_PROJECT = Path("/home/pi/.cline/data/workspaces/chat/esp32cam-usb-stream")

PROMPTS = (
    "现在室内温度和湿度怎么样？",
    "我有点热，有什么建议？",
)


# ---------------------------------------------------------------------------
# CPU sampling
# ---------------------------------------------------------------------------
def _cpu_line() -> tuple[int, int]:
    """(busy_jiffies, total_jiffies) of the whole machine."""
    with open("/proc/stat", encoding="utf-8") as fh:
        parts = fh.readline().split()[1:]
    values = [int(v) for v in parts]
    idle = values[3] + (values[4] if len(values) > 4 else 0)   # idle + iowait
    return sum(values) - idle, sum(values)


class CpuSampler:
    """Poll ``/proc/stat`` in the background; ``busy_pct()`` = mean utilisation."""

    def __init__(self, interval: float = 0.5) -> None:
        self.interval = interval
        self.samples: list[float] = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self.samples.clear()
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="cpu-sampler",
                                        daemon=True)
        self._thread.start()

    def _run(self) -> None:
        prev = _cpu_line()
        while not self._stop.wait(self.interval):
            cur = _cpu_line()
            busy = cur[0] - prev[0]
            total = cur[1] - prev[1]
            if total > 0:
                self.samples.append(100.0 * busy / total)
            prev = cur

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def busy_pct(self) -> float | None:
        return round(statistics.fmean(self.samples), 1) if self.samples else None


def proc_cpu_seconds(pid: int) -> float | None:
    """utime+stime of ``pid`` in seconds (Linux)."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return None
    fields = raw.rsplit(")", 1)[-1].split()
    try:
        return (int(fields[11]) + int(fields[12])) / 100.0   # utime, stime
    except (IndexError, ValueError):                        # pragma: no cover
        return None


def probe_busy(seconds: float) -> float | None:
    """System busy% over ``seconds`` **with no LLM request in flight**.

    Sampling during generation is useless on a Pi: one request pins all four
    cores, so every phase would read ~100 %.  The quiet window is what shows
    how much headroom the visual pipeline actually leaves behind.
    """
    if seconds <= 0:
        return None
    busy0, total0 = _cpu_line()
    time.sleep(seconds)
    busy1, total1 = _cpu_line()
    if total1 <= total0:
        return None
    return round(100.0 * (busy1 - busy0) / (total1 - total0), 1)


# ---------------------------------------------------------------------------
# YOLO load process
# ---------------------------------------------------------------------------
class YoloLoad:
    """Wrap ``tools/yolo_load.py``: start, wait for READY, stop."""

    def __init__(self, python: Path, hz: float, imgsz: int, threads: int,
                 nice: int, project: Path = ESP32_PROJECT) -> None:
        self.python = python
        self.project = project
        self.args = [str(python), str(HERE / "yolo_load.py"),
                     "--project", str(project), "--hz", str(hz),
                     "--imgsz", str(imgsz), "--threads", str(threads),
                     "--nice", str(nice)]
        self.proc: subprocess.Popen[str] | None = None
        self.lines: list[str] = []
        self.error = ""

    def start(self, timeout: float = 60.0) -> bool:
        try:
            self.proc = subprocess.Popen(self.args, stdout=subprocess.PIPE,
                                         stderr=subprocess.STDOUT, text=True,
                                         bufsize=1)
        except OSError as exc:
            self.error = str(exc)
            return False

        def pump() -> None:
            assert self.proc is not None and self.proc.stdout is not None
            for line in self.proc.stdout:
                self.lines.append(line.rstrip())

        threading.Thread(target=pump, name="yolo-load-reader", daemon=True).start()
        deadline = time.time() + timeout
        while time.time() < deadline:
            if any(line.startswith("READY") for line in self.lines):
                return True
            if self.proc.poll() is not None:
                self.error = " | ".join(self.lines[-4:]) or "进程提前退出"
                return False
            time.sleep(0.1)
        self.error = f"等待 READY 超时（{timeout:.0f}s）"
        return False

    def cpu_seconds(self) -> float | None:
        return proc_cpu_seconds(self.proc.pid) if self.proc else None

    def fps(self) -> float | None:
        """Effective frame rate from the loader's periodic ``STATS`` lines."""
        for line in reversed(self.lines):
            if line.startswith("STATS"):
                for token in line.split():
                    if token.startswith("fps="):
                        try:
                            return float(token[4:])
                        except ValueError:              # pragma: no cover
                            return None
        return None

    def stop(self) -> None:
        if self.proc is None:
            return
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:                # pragma: no cover
                self.proc.kill()
                self.proc.wait(timeout=5)
        self.proc = None


# ---------------------------------------------------------------------------
# phases
# ---------------------------------------------------------------------------
def run_phase(name: str, runs: int, args: argparse.Namespace,
              sampler: CpuSampler,
              loader_cpu: float | None = None) -> dict[str, Any]:
    print(f"\n  ── {name} ────────────────────────────────────────────")
    quiet = probe_busy(args.probe)
    if quiet is not None:
        print(f"  静默窗口 CPU 占用: {quiet}%（无 LLM 请求时）")
    sampler.start()
    results: list[dict[str, Any]] = []
    for i in range(runs):
        for prompt in PROMPTS:
            res = chat_once(host=args.host, model=args.model, prompt=prompt,
                            system=args.system, num_predict=args.num_predict,
                            temperature=Config.llm_temperature,
                            num_ctx=args.num_ctx, keep_alive=args.keep_alive,
                            timeout=args.timeout)
            results.append(res)
            if res.get("error"):
                print(f"  ✗ {prompt} -> {res['error']}")
            else:
                print(f"  [{i + 1}] ttft={res['ttft_ms']:>6.0f}ms "
                      f"total={res['total_ms']:>6.0f}ms "
                      f"{res.get('eval_count', 0):>3}tok "
                      f"{res.get('tok_s') or 0:>5.1f}tok/s  {prompt}")
    sampler.stop()
    summ = summarize(results)
    summ["phase"] = name
    summ["cpu_busy_pct"] = sampler.busy_pct()
    summ["loader_cpu_s"] = (round(loader_cpu, 1) if loader_cpu is not None
                            else None)
    summ["prompts"] = len(results)
    summ["quiet_busy_pct"] = quiet
    print_summary(summ)
    print(f"  生成期间 CPU 忙闲: {summ['cpu_busy_pct']}%"
          + (f"   推理进程累计 CPU {loader_cpu:.1f}s"
             if loader_cpu is not None else ""))
    return summ


def delta_line(base: dict[str, Any], other: dict[str, Any]) -> str:
    """One-line comparison of the two phases (percent change of medians)."""
    bits: list[str] = []
    for key, label, unit in (("ttft_ms", "TTFT", "ms"), ("total_ms", "整段", "ms")):
        a, b = base.get(key), other.get(key)
        if a and b:
            bits.append(f"{label} {a['median']:.0f}→{b['median']:.0f}{unit}"
                        f" ({(b['median'] / a['median'] - 1) * 100:+.0f}%)")
    a, b = base.get("tok_s"), other.get("tok_s")
    if a and b:
        bits.append(f"生成 {a['median']:.1f}→{b['median']:.1f}tok/s"
                    f" ({(b['median'] / a['median'] - 1) * 100:+.0f}%)")
    return "  " + " · ".join(bits)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="YOLO 推理对 LLM 文本延迟的影响（CPU 抢占量化）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    ap.add_argument("--host", default=Config.ollama_host)
    ap.add_argument("--model", default=Config.model)
    ap.add_argument("--runs", type=int, default=3, help="每个阶段的轮数")
    ap.add_argument("--num-predict", type=int, default=Config.llm_num_predict)
    ap.add_argument("--num-ctx", type=int, default=0)
    ap.add_argument("--system", default=Config.system_prompt)
    ap.add_argument("--keep-alive", default="30m")
    ap.add_argument("--timeout", type=float, default=90.0)
    ap.add_argument("--hz", type=float, default=2.0,
                    help="负载帧率；0 = 全速（最坏情况）")
    ap.add_argument("--imgsz", type=int, default=256, help="线上默认 256")
    ap.add_argument("--threads", type=int, default=2, help="onnxruntime 线程数")
    ap.add_argument("--nice", type=int, default=10)
    ap.add_argument("--project", default=str(ESP32_PROJECT))
    ap.add_argument("--loader-python", default="",
                    help="默认 <project>/.venv/bin/python（需 cv2+onnxruntime）")
    ap.add_argument("--skip-after", action="store_true",
                    help="跳过最后的 idle-after 阶段")
    ap.add_argument("--settle", type=float, default=2.0,
                    help="切换阶段后等待多少秒再开始计时")
    ap.add_argument("--probe", type=float, default=3.0,
                    help="每阶段请求前静默采样 CPU 的秒数（0=关闭）")
    ap.add_argument("--json", default="")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    project = Path(args.project).expanduser()
    python = Path(args.loader_python) if args.loader_python else \
        project / ".venv" / "bin" / "python"
    if not python.is_file():
        print(f"✗ 找不到推理用解释器: {python}\n"
              f"  用 --loader-python 指定（需要 cv2 + onnxruntime）")
        return 2

    print("  ── 环境 ───────────────────────────────────────────────")
    print(f"  Ollama   : {args.host}  model={args.model}")
    print(f"  YOLO     : {project}  {python}")
    print(f"  负载     : imgsz={args.imgsz} hz={args.hz or 'max'} "
          f"threads={args.threads} nice={args.nice} "
          f"(线上: imgsz=256, 2Hz, 2thr, nice=10)")

    warm = chat_once(host=args.host, model=args.model, prompt="你好",
                     system=args.system, num_predict=16,
                     keep_alive=args.keep_alive, timeout=args.timeout)
    if warm.get("error"):
        print(f"✗ 预热失败: {warm['error']}（Ollama 是否在运行？）")
        return 2
    print(f"  预热完成: load={warm.get('load_ms', 0):.0f}ms "
          f"ttft={warm.get('ttft_ms', 0):.0f}ms")

    sampler = CpuSampler()
    phases: list[dict[str, Any]] = []
    phases.append(run_phase("idle", args.runs, args, sampler))

    loader = YoloLoad(python, args.hz, args.imgsz, args.threads, args.nice,
                      project)
    started = time.time()
    if not loader.start():
        print(f"✗ YOLO 负载启动失败: {loader.error}")
        for line in loader.lines[-8:]:
            print(f"    {line}")
        return 3
    print(f"\n  ▶ {loader.lines[0]}")
    cpu0 = loader.cpu_seconds() or 0.0
    time.sleep(max(0.0, args.settle))
    try:
        phase = run_phase("yolo", args.runs, args, sampler,
                          (loader.cpu_seconds() or 0.0) - cpu0)
        phase["loader_fps"] = loader.fps()
        phases.append(phase)
    finally:
        spent = time.time() - started
        loader.stop()

    if not args.skip_after:
        time.sleep(max(0.0, args.settle))
        phases.append(run_phase("idle-after", args.runs, args, sampler))

    print("\n  ══ 结论 ══════════════════════════════════════════════")
    base = phases[0]
    yolo = next((p for p in phases if p["phase"] == "yolo"), None)
    if yolo:
        print(f"  YOLO 运行 {spent:.0f}s（imgsz={args.imgsz}, {args.hz or 'max'}Hz,"
              f" {args.threads} 线程, nice={args.nice}）"
              + (f" 实测 {yolo['loader_fps']:.1f} fps"
                 if yolo.get("loader_fps") else ""))
        print(delta_line(base, yolo))
        print(f"  静默窗口 CPU: 空闲 {base.get('quiet_busy_pct')}% → "
              f"仅推理 {yolo.get('quiet_busy_pct')}%")
    after = next((p for p in phases if p["phase"] == "idle-after"), None)
    if after:
        print(delta_line(base, after) + "   ← 停止负载后")

    if args.json:
        path = Path(args.json)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "host": args.host, "model": args.model,
            "yolo": {"project": str(project), "python": str(python),
                     "imgsz": args.imgsz, "hz": args.hz,
                     "threads": args.threads, "nice": args.nice,
                     "wall_s": round(spent, 1)},
            "phases": phases,
        }
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                        encoding="utf-8")
        print(f"\n  原始结果: {path}")

    return 0 if all(p.get("ok") for p in phases) else 1


if __name__ == "__main__":
    raise SystemExit(main())
