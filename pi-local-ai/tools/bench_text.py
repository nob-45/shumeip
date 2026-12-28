#!/usr/bin/env python3
"""纯文本延迟基准：Ollama ``/api/chat`` 流式首字（TTFT）与整段耗时。

为什么要单独测文本
------------------
语音回合的延迟 = 文本延迟 + 录音端点 + Vosk + Piper + aplay。先把文本部分
量出来，才能判断“慢”到底慢在模型、上下文、还是视觉/识别抢 CPU。

用法::

    ./.venv/bin/python tools/bench_text.py                    # 3 个问题 × 3 次
    ./.venv/bin/python tools/bench_text.py --ask "你好" --runs 5
    ./.venv/bin/python tools/bench_text.py --num-ctx 2048 --json logs/bench-text.json
    ./.venv/bin/python tools/bench_text.py --cold             # 先卸载模型再测冷启动

每轮报告：

* ``ttft``     —— 请求发出到第一个 content token（用户感知的“开始说话”）
* ``1st_sent`` —— 第一句可交给 Piper 的时间（比 ttft 晚一个句号）
* ``total``    —— 收到 ``done`` 的总时间
* Ollama 自报的 ``load`` / ``prompt_eval`` / ``eval`` 分解与 tok/s

汇总用中位数（对 Pi 上的偶发卡顿更稳健），并给出 min..max。
本脚本只依赖 ``requests``（项目 venv 已安装），不导入 Vosk/Piper，
因此可以在语音服务运行时安全地并行执行。
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from pathlib import Path
from typing import Any, Iterable

import requests

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from assistant.config import Config                       # noqa: E402

DEFAULT_PROMPTS = (
    "现在室内温度和湿度怎么样？",
    "我有点热，有什么建议？",
    "用一句话讲个笑话。",
)

# 句子结束符：和 assistant.llm.split_sentences 保持同样的“可朗读”边界
_SENT_END = "。！？；!?;\n"


# ---------------------------------------------------------------------------
# environment helpers
# ---------------------------------------------------------------------------
def read_meminfo() -> dict[str, int]:
    """``/proc/meminfo`` -> MB (no psutil dependency)."""
    out: dict[str, int] = {}
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            key, _, rest = line.partition(":")
            value = rest.strip().split()
            if value and value[0].isdigit():
                out[key] = int(value[0]) // 1024
    except OSError:                                       # pragma: no cover
        pass
    return out


def _get_json(host: str, path: str, timeout: float = 5.0) -> dict[str, Any]:
    try:
        r = requests.get(f"{host.rstrip('/')}{path}", timeout=timeout)
        r.raise_for_status()
        return r.json()
    except Exception as exc:                              # noqa: BLE001
        return {"error": str(exc)}


def model_info(host: str, model: str) -> dict[str, Any]:
    """Tag details (quantisation, parameter count, context) for the report."""
    tags = _get_json(host, "/api/tags")
    for item in tags.get("models") or []:
        if item.get("name") == model or item.get("model") == model:
            return dict(item.get("details") or {})
    return {}


def loaded_models(host: str) -> list[dict[str, Any]]:
    ps = _get_json(host, "/api/ps")
    return list(ps.get("models") or [])


def unload(host: str, model: str, timeout: float = 20.0) -> float:
    """Ask Ollama to drop the weights; returns seconds until ``/api/ps`` is empty."""
    t0 = time.perf_counter()
    try:
        requests.post(f"{host.rstrip('/')}/api/generate",
                      json={"model": model, "keep_alive": 0, "stream": False},
                      timeout=timeout)
    except Exception:                                     # noqa: BLE001
        pass
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not any(m.get("name") == model or m.get("model") == model
                   for m in loaded_models(host)):
            break
        time.sleep(0.2)
    return round(time.perf_counter() - t0, 2)


# ---------------------------------------------------------------------------
# one request
# ---------------------------------------------------------------------------
def _first_sentence_at(buffer: str) -> bool:
    return any(ch in buffer for ch in _SENT_END)


def chat_once(*, host: str, model: str, prompt: str, system: str = "",
              num_predict: int = 80, temperature: float = 0.35,
              num_ctx: int = 0, keep_alive: str = "30m",
              timeout: float = 60.0, stream: bool = True,
              history: Iterable[dict[str, str]] = ()) -> dict[str, Any]:
    """Run one ``/api/chat`` request and return timing + text.

    ``num_ctx`` 0 means "do not send the option" (Ollama default), so the
    benchmark can measure the effect of a smaller context window.
    """
    messages: list[dict[str, str]] = []
    if system:
        messages.append({"role": "system", "content": system})
    messages += list(history)
    messages.append({"role": "user", "content": prompt})
    options: dict[str, Any] = {"num_predict": int(num_predict),
                               "temperature": float(temperature),
                               "repeat_penalty": 1.1}
    if num_ctx > 0:
        options["num_ctx"] = int(num_ctx)
    payload = {"model": model, "messages": messages, "stream": bool(stream),
               "keep_alive": keep_alive, "options": options}

    t0 = time.perf_counter()
    result: dict[str, Any] = {
        "prompt": prompt, "stream": bool(stream), "num_ctx": int(num_ctx),
        "ttft_ms": None, "first_sentence_ms": None, "http_ms": None,
        "total_ms": None, "text": "", "error": "",
    }
    meta: dict[str, Any] = {}
    parts: list[str] = []
    buf = ""
    first_sentence = 0.0

    try:
        with requests.post(f"{host.rstrip('/')}/api/chat", json=payload,
                           stream=bool(stream), timeout=timeout) as r:
            r.raise_for_status()
            result["http_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
            if not stream:
                data = r.json()
                meta.update(data)
                piece = (data.get("message") or {}).get("content", "")
                if piece:
                    parts.append(piece)
                first_sentence = (time.perf_counter() - t0) * 1000.0
            else:
                for line in r.iter_lines():
                    if not line:
                        continue
                    try:
                        data = json.loads(line)
                    except json.JSONDecodeError:          # pragma: no cover
                        continue
                    if data.get("error"):
                        raise RuntimeError(str(data["error"]))
                    piece = (data.get("message") or {}).get("content", "")
                    if piece:
                        now_ms = (time.perf_counter() - t0) * 1000.0
                        if result["ttft_ms"] is None:
                            result["ttft_ms"] = round(now_ms, 1)
                        parts.append(piece)
                        buf += piece
                        if first_sentence <= 0 and _first_sentence_at(buf):
                            first_sentence = now_ms
                    if data.get("done"):
                        meta.update(data)
                        break
    except Exception as exc:                              # noqa: BLE001
        result["error"] = str(exc)
        result["total_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
        return result

    wall_ms = (time.perf_counter() - t0) * 1000.0
    text = "".join(parts).strip()
    result["text"] = text
    result["total_ms"] = round(wall_ms, 1)
    result["first_sentence_ms"] = round(first_sentence or wall_ms, 1)
    result["ttft_ms"] = result["ttft_ms"] or result["first_sentence_ms"]

    def ms(key: str) -> float:
        try:
            return round(float(meta.get(key, 0)) / 1e6, 1)
        except (TypeError, ValueError):                   # pragma: no cover
            return 0.0

    eval_count = int(meta.get("eval_count") or 0)
    eval_ms = ms("eval_duration")
    result.update({
        "model": meta.get("model", model),
        "load_ms": ms("load_duration"),
        "prompt_eval_count": int(meta.get("prompt_eval_count") or 0),
        "prompt_eval_ms": ms("prompt_eval_duration"),
        "eval_count": eval_count,
        "eval_ms": eval_ms,
        "ollama_total_ms": ms("total_duration"),
        "tok_s": round(eval_count / (eval_ms / 1000.0), 2) if eval_ms > 0 else None,
        "chars": len(text),
    })
    return result


# ---------------------------------------------------------------------------
# reporting
# ---------------------------------------------------------------------------
def _stat(values: list[float]) -> dict[str, float] | None:
    clean = [v for v in values if v is not None]
    if not clean:
        return None
    return {"median": round(statistics.median(clean), 1),
            "mean": round(statistics.fmean(clean), 1),
            "min": round(min(clean), 1),
            "max": round(max(clean), 1),
            "n": len(clean)}


def summarize(runs: list[dict[str, Any]]) -> dict[str, Any]:
    ok = [r for r in runs if not r.get("error")]
    warm = [r for r in ok if (r.get("load_ms") or 0) < 1000]
    return {
        "runs": len(runs),
        "ok": len(ok),
        "errors": len(runs) - len(ok),
        "cold_runs": len(ok) - len(warm),
        "ttft_ms": _stat([r["ttft_ms"] for r in warm]),
        "first_sentence_ms": _stat([r["first_sentence_ms"] for r in warm]),
        "total_ms": _stat([r["total_ms"] for r in warm]),
        "load_ms": _stat([r["load_ms"] for r in ok]),
        "prompt_eval_ms": _stat([r["prompt_eval_ms"] for r in warm]),
        "eval_ms": _stat([r["eval_ms"] for r in warm]),
        "tok_s": _stat([r["tok_s"] for r in warm if r.get("tok_s")]),
        # includes the model-load run, for the "first answer after idle" view
        "cold_total_ms": _stat([r["total_ms"] for r in ok
                                if (r.get("load_ms") or 0) >= 1000]),
    }


def print_summary(summary: dict[str, Any]) -> None:
    def line(label: str, key: str, unit: str = "ms") -> None:
        st = summary.get(key)
        if not st:
            return
        print(f"  {label:<14}{st['median']:>9.0f} {unit}"
              f"   (min {st['min']:.0f} / max {st['max']:.0f}, n={st['n']})")

    print("\n  ── 文本延迟（热模型，中位数）───────────────────────────")
    line("TTFT", "ttft_ms")
    line("第一句", "first_sentence_ms")
    line("整段", "total_ms")
    line("prompt_eval", "prompt_eval_ms")
    line("eval", "eval_ms")
    tok = summary.get("tok_s")
    if tok:
        print(f"  {'生成速度':<14}{tok['median']:>9.1f} tok/s"
              f"   (min {tok['min']:.1f} / max {tok['max']:.1f})")
    cold = summary.get("cold_total_ms")
    if cold:
        print(f"  {'冷启动整段':<14}{cold['median']:>9.0f} ms"
              f"   (含 load {summary['load_ms']['max']:.0f} ms)")
    print(f"  轮次: {summary['runs']}  成功 {summary['ok']}  "
          f"失败 {summary['errors']}  含加载 {summary['cold_runs']}")


def _print_env(host: str, model: str, num_ctx: int) -> None:
    details = model_info(host, model)
    mem = read_meminfo()
    loaded = loaded_models(host)
    print("  ── 环境 ───────────────────────────────────────────────")
    print(f"  Ollama   : {host}")
    print(f"  模型     : {model}"
          + (f"  {details.get('parameter_size', '')}"
             f" {details.get('quantization_level', '')}"
             f" ctx={details.get('context_length', '?')}" if details else ""))
    print(f"  num_ctx  : {num_ctx if num_ctx > 0 else 'Ollama 默认'}")
    print(f"  内存     : 可用 {mem.get('MemAvailable', '?')} MB"
          f" / 总 {mem.get('MemTotal', '?')} MB"
          f"  swap {mem.get('SwapFree', '?')}/{mem.get('SwapTotal', '?')} MB")
    print(f"  已加载   : "
          + (", ".join(f"{m.get('name')} ({m.get('size', 0) / 1e6:.0f} MB)"
                       for m in loaded) or "无（下一次请求会加载模型）"))


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Ollama 纯文本延迟基准（TTFT / 首句 / 整段）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    ap.add_argument("--host", default=Config.ollama_host)
    ap.add_argument("--model", default=Config.model)
    ap.add_argument("--ask", action="append", default=None,
                    help="问题，可重复；默认 3 个真实场景问题")
    ap.add_argument("--runs", type=int, default=3, help="每个问题的轮数")
    ap.add_argument("--num-predict", type=int, default=Config.llm_num_predict)
    ap.add_argument("--temperature", type=float, default=Config.llm_temperature)
    ap.add_argument("--num-ctx", type=int, default=0,
                    help="0 = 不发 num_ctx（用 Ollama 默认）；可试 1024/2048/4096")
    ap.add_argument("--system", default=Config.system_prompt,
                    help='系统提示词；传 "" 可测提示词开销')
    ap.add_argument("--no-system", action="store_true", help="完全不带系统提示词")
    ap.add_argument("--no-stream", action="store_true", help="非流式请求（对比用）")
    ap.add_argument("--keep-alive", default="30m")
    ap.add_argument("--timeout", type=float, default=60.0)
    ap.add_argument("--warmup", type=int, default=1, help="预热轮数（不计入统计）")
    ap.add_argument("--cold", action="store_true",
                    help="先卸载模型，测冷启动（含权重加载）")
    ap.add_argument("--gap", type=float, default=0.2,
                    help="两轮之间的间隔秒数")
    ap.add_argument("--json", default="", help="把原始结果写到该 JSON 文件")
    ap.add_argument("--quiet", action="store_true", help="只打印汇总")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    prompts = list(args.ask or DEFAULT_PROMPTS)
    system = "" if args.no_system else args.system

    _print_env(args.host, args.model, args.num_ctx)
    if args.cold:
        secs = unload(args.host, args.model)
        print(f"  已卸载模型（{secs:.1f}s），下一轮为冷启动")

    for i in range(max(0, args.warmup)):
        warm = chat_once(host=args.host, model=args.model, prompt="你好",
                         system=system, num_predict=16,
                         num_ctx=args.num_ctx, keep_alive=args.keep_alive,
                         timeout=args.timeout, stream=not args.no_stream)
        if warm.get("error"):
            print(f"  ✗ 预热失败: {warm['error']}")
            print("    服务是否启动？./tools/start_ollama.sh")
            return 2
        if not args.quiet:
            print(f"  预热 {i + 1}/{args.warmup}: "
                  f"load={warm.get('load_ms', 0):.0f}ms "
                  f"ttft={warm.get('ttft_ms', 0):.0f}ms "
                  f"total={warm.get('total_ms', 0):.0f}ms")
        time.sleep(args.gap)

    print("\n  ── 逐轮 ───────────────────────────────────────────────")
    runs: list[dict[str, Any]] = []
    for run in range(max(1, args.runs)):
        for prompt in prompts:
            res = chat_once(host=args.host, model=args.model, prompt=prompt,
                            system=system, num_predict=args.num_predict,
                            temperature=args.temperature, num_ctx=args.num_ctx,
                            keep_alive=args.keep_alive, timeout=args.timeout,
                            stream=not args.no_stream)
            res["run"] = run + 1
            runs.append(res)
            if not args.quiet:
                if res.get("error"):
                    print(f"  ✗ [{run + 1}] {prompt} -> {res['error']}")
                else:
                    print(f"  [{run + 1}] ttft={res['ttft_ms']:>6.0f}ms"
                          f"  1st={res['first_sentence_ms']:>6.0f}ms"
                          f"  total={res['total_ms']:>6.0f}ms"
                          f"  load={res['load_ms']:>6.0f}ms"
                          f"  {res.get('eval_count', 0):>3}tok"
                          f" {res.get('tok_s') or 0:>5.1f}tok/s"
                          f"  {prompt}")
            time.sleep(args.gap)

    summary = summarize(runs)
    print_summary(summary)

    if args.json:
        payload = {
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "host": args.host,
            "model": args.model,
            "details": model_info(args.host, args.model),
            "num_ctx": args.num_ctx,
            "num_predict": args.num_predict,
            "stream": not args.no_stream,
            "system_chars": len(system),
            "mem_mb": read_meminfo(),
            "loaded": loaded_models(args.host),
            "summary": summary,
            "runs": runs,
        }
        path = Path(args.json)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                        encoding="utf-8")
        print(f"\n  原始结果: {path}")

    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
