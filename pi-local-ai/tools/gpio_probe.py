#!/usr/bin/env python3
"""Probe a GPIO pin electrically: is anything actually connected to it?

The trick: read the pin with the internal pull-down, then with the internal
pull-up.  A floating pin follows the internal pull (0 then 1).  If an external
circuit is attached, the readings tell you which way it pulls:

    PD=0  PU=1   -> 悬空（没有外部上拉/器件；DHT 模块通常带 10k 上拉，应读到 0/1? 见下）
    PD=1  PU=1   -> 外部上拉到 3.3V（接上了上拉/模块）
    PD=0  PU=0   -> 外部下拉/接 GND（可能 DATA 与 GND 短路）
    PD=1  PU=0   -> 外部强驱动高（异常，或与 3.3V 短路）

For a DHT11/22 the data line is high-impedance between reads and relies on an
external 10 kOhm pull-up, so a wired sensor should show **PD=1/PU=1** (the 10k
beats the Pi's ~50k internal pull-down).  A floating (unwired) pin shows 0/1.

    ./.venv/bin/python tools/gpio_probe.py            # BCM4
    ./.venv/bin/python tools/gpio_probe.py --pins 4,17,27
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path


def probe(pin: int, samples: int = 5) -> dict:
    """Sample the pin ``samples`` times per pull setting (floating pins are noisy)."""
    import RPi.GPIO as GPIO
    GPIO.setwarnings(False)
    GPIO.setmode(GPIO.BCM)
    out: dict = {"pin": pin, "samples": samples}
    for name, pud in (("pull_down", GPIO.PUD_DOWN), ("pull_up", GPIO.PUD_UP)):
        GPIO.setup(pin, GPIO.IN, pull_up_down=pud)
        time.sleep(0.05)                        # let the pin settle
        bits = []
        for _ in range(samples):
            bits.append(int(GPIO.input(pin)))
            time.sleep(0.002)
        ones = sum(bits)
        out[name] = 1 if ones * 2 > samples else 0     # majority
        out[name + "_ones"] = ones
        out[name + "_raw"] = "".join(str(b) for b in bits)
    GPIO.cleanup(pin)
    return out


def verdict(r: dict) -> str:
    pd, pu = r["pull_down"], r["pull_up"]
    n = r.get("samples", 5)
    noisy = (0 < r.get("pull_down_ones", 0) < n) or (0 < r.get("pull_up_ones", 0) < n)
    if noisy:
        return "电平抖动（接触不良/线材虚接的典型现象）"
    if pd == 1 and pu == 1:
        return "接有外部上拉（DHT 模块/10k 上拉在线）——接线正确"
    if pd == 0 and pu == 1:
        return "引脚悬空/只有内部上拉（没有外部器件，或 DATA 没接上）"
    if pd == 0 and pu == 0:
        return "被拉低（接 GND 或短路）"
    return "被强驱动为高（与 3.3V 短路？）"


def contact_report(pin: int, rounds: int = 5, samples: int = 20) -> int:
    """Repeat the probe ``rounds`` times and decide if the pin is stable."""
    print(f"接触诊断：BCM{pin}，每轮内部下拉/上拉各采样 {samples} 次，共 {rounds} 轮\n")
    print("轮次  下拉(1的比例)   上拉(1的比例)   判断")
    verdicts = []
    for i in range(1, rounds + 1):
        r = probe(pin, samples)
        pd_ratio = r["pull_down_ones"] / samples
        pu_ratio = r["pull_up_ones"] / samples
        v = verdict(r)
        verdicts.append(v)
        print(f"{i:>3}   {r['pull_down_ones']:>2}/{samples} ({pd_ratio:.2f})   "
              f"{r['pull_up_ones']:>2}/{samples} ({pu_ratio:.2f})   {v}")
        time.sleep(0.2)
    print()
    if all("外部上拉" in v for v in verdicts):
        print("结论：稳定接有外部上拉 —— DATA 已连到该引脚且上拉电阻在线。")
        print("      下一步: ./.venv/bin/python tools/dht_scan.py --pins", pin)
        return 0
    if any("抖动" in v for v in verdicts):
        print("结论：**接触不稳定**（同一引脚读数在 0/1 之间跳变）。")
        print("      典型原因：面包板孔松、杜邦线虚接、线太长。请按 README §7.5 逐项排查：")
        print("      a) DATA 杜邦线绕过面包板直接插 Pin7；b) 换一根线；")
        print("      c) 换一个 GND 针；d) 万用表量 DATA→Pin7 通断、DATA→3.3V 电阻(4.7k~10k)。")
        return 1
    if all("悬空" in v for v in verdicts):
        print("结论：**稳定悬空** —— 该引脚上没有可辨识的外部电路。")
        print("      即：DATA 没有真正接上（插错脚 / 线断 / 面包板该孔不通 / 传感器未供电）。")
        print("      先量 DATA→Pin7 的通断，再确认 VDD=3.3V、GND 共地、10k 上拉存在。")
        return 1
    print("结论：引脚被拉低或强驱动 —— 检查是否与 GND/3.3V 短路。")
    return 1


def watch(pin: int, seconds: float = 600.0, interval: float = 1.0) -> int:
    """Poll the pin once a second so a re-seated wire is caught immediately."""
    print(f"监视 BCM{pin}：每 {interval:.0f}s 采样一次，最多 {seconds:.0f}s（Ctrl-C 结束）")
    print("现在去动一下面包板/杜邦线，接通时会立刻打印 ✅\n")
    t0 = time.time()
    last = None
    hits = 0
    try:
        while time.time() - t0 < seconds:
            r = probe(pin, 10)
            state = (r["pull_down"], r["pull_up"])
            if state != last:
                print(f"[{time.time() - t0:5.1f}s] 下拉={r['pull_down_ones']}/10 "
                      f"上拉={r['pull_up_ones']}/10 → {verdict(r)}", flush=True)
                last = state
            if state == (1, 1):
                hits += 1
                if hits == 1:
                    print("  ✅ 检测到外部上拉 —— 接线已接通！", flush=True)
                    print("     接着运行: ./.venv/bin/python tools/dht_scan.py --pins",
                          pin, flush=True)
            time.sleep(interval)
    except KeyboardInterrupt:
        print("\n已停止监视")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="GPIO 电气探测（有没有接器件 / 接触是否稳定）")
    ap.add_argument("--pins", default="4", help="逗号分隔的 BCM 引脚")
    ap.add_argument("--contact", action="store_true",
                    help="接触诊断模式：多轮多次采样，统计 0/1 比例")
    ap.add_argument("--rounds", type=int, default=5, help="接触诊断的轮数")
    ap.add_argument("--samples", type=int, default=20, help="每次采样点数")
    ap.add_argument("--watch", action="store_true",
                    help="持续监视（边动线边看结果，最适合排查接触不良）")
    ap.add_argument("--watch-seconds", type=float, default=600.0)
    args = ap.parse_args()
    pins = [int(x) for x in args.pins.split(",") if x.strip()]

    if args.watch:
        return watch(pins[0], args.watch_seconds)

    if args.contact:
        rc = 0
        for pin in pins:
            rc |= contact_report(pin, args.rounds, args.samples)
            print()
        return rc

    print("引脚  内部下拉  内部上拉   采样(下/上)        判断")
    for pin in pins:
        r = probe(pin)
        print(f"BCM{pin:<2}   {r['pull_down']}         {r['pull_up']}        "
              f"{r['pull_down_raw']}/{r['pull_up_raw']}   {verdict(r)}")
    print("\n说明：DHT 空闲时线路靠外部 10k 上拉为高，所以 DHT 接好应看到")
    print("      “下拉=1 / 上拉=1”。若读到 0/1，说明 DATA 与 Pi 之间没有有效连接。")
    print("      接触是否稳定用: --contact --pins 4 --rounds 5 --samples 20")
    return 0


if __name__ == "__main__":
    sys.exit(main())
