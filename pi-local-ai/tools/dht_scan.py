#!/usr/bin/env python3
"""Find which BCM pin a DHT11/DHT22 is actually connected to.

A DHT sensor answers a start pulse by pulling the data line low for ~80 us.
This tool sends the start pulse on each candidate pin in turn and reports which
one acknowledges -- so a sensor wired to the "wrong" pin is found instead of
guessed at.

    ./.venv/bin/python tools/dht_scan.py                 # common pins, DHT11
    ./.venv/bin/python tools/dht_scan.py --model DHT22
    ./.venv/bin/python tools/dht_scan.py --pins 4,17,27

Notes
-----
* Needs ``RPi.GPIO`` (in requirements.txt) and read access to ``/dev/gpiomem``
  (the ``gpio`` group; ``sudo usermod -aG gpio $USER`` + re-login).
* DHT11 must be sampled at most once per second, so pins are scanned 1.2 s apart.
* A **10 kOhm pull-up** between DATA and 3.3 V is required; the Pi's internal
  pull-up is usually too weak for long wires.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

DEFAULT_PINS = [4, 17, 27, 22, 23, 24, 25, 5, 6, 12, 13, 16, 26]


def probe(pin: int, model: str) -> tuple[bool, str]:
    """Try a full DHT read on one pin; return (got_valid_frame, detail).

    Requiring a checksum-valid 40-bit frame is what separates a real sensor from
    a pin that merely sits low (floating or pulled down): such a pin "answers"
    instantly and would fool a simple level check.
    """
    from assistant.config import Config
    from assistant.sensors import DHT11Reader
    try:
        reader = DHT11Reader(Config(dht_pin=pin, dht_model=model))
    except Exception as exc:                                  # noqa: BLE001
        return False, f"RPi.GPIO 不可用: {exc}"
    t0 = time.perf_counter()
    try:
        temp, hum = reader.read()
        ms = (time.perf_counter() - t0) * 1000
        return True, f"读到数据 {temp:.1f}°C / {hum:.1f}%  ({ms:.0f} ms)"
    except Exception as exc:                                  # noqa: BLE001
        return False, str(exc)


def main() -> int:
    ap = argparse.ArgumentParser(description="扫描 DHT11/DHT22 所在 GPIO")
    ap.add_argument("--pins", default="", help="逗号分隔的 BCM 引脚，默认常见一组")
    ap.add_argument("--model", default="DHT11", choices=["DHT11", "DHT22"])
    ap.add_argument("--seconds", type=float, default=1.2, help="每次尝试的间隔")
    args = ap.parse_args()
    pins = ([int(x) for x in args.pins.split(",") if x.strip()]
            if args.pins else DEFAULT_PINS)

    print(f"扫描 {len(pins)} 个 BCM 引脚（{args.model}），每个都尝试读完整帧: {pins}")
    hits = []
    for pin in pins:
        ok, detail = probe(pin, args.model)
        print(f"  GPIO{pin:<2} {'✅ ' + detail if ok else '· ' + detail}", flush=True)
        if ok:
            hits.append(pin)
        time.sleep(args.seconds)
    print()
    if hits:
        print(f"发现可读的引脚: {hits}")
        print(f"  -> ./tools/run.sh --sensor dht11 --dht-pin {hits[0]} --no-chat")
        return 0
    print("所有引脚都读不到有效的 DHT 帧（没有应答或校验失败）。可能原因：")
    print("  1) 传感器没接/没供电：VDD 接 3.3V（不是 5V），GND 与 Pi 共地；")
    print("  2) DATA 不在这些引脚上：确认插在物理 Pin7 = BCM4；")
    print("  3) 缺少 10kΩ 上拉（DATA ↔ 3.3V），长线尤其需要；")
    print("  4) DHT11 与 DHT22 搞混（试 --model DHT22）；")
    print("  5) 引脚被别的功能占用（I2S/串口/1-wire），换一个空闲 GPIO；")
    print("  6) 供电不足或传感器已损坏（换一个 DHT 试）。")
    print("\n注意：仅仅“线路是低电平”不算应答（浮空/下拉引脚也是低），")
    print("      本工具要求完整 40 bit 帧 + 校验和通过。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
