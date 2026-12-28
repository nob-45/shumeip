#!/usr/bin/env python3
"""Live test for the three digital sensors + LD2410B UART.

Wiring (BCM):
  GPIO22  air quality DO   idle high, short to GND -> air bad
  GPIO23  water level DO   idle high, short to GND -> water full
  GPIO17  LD2410B OUT      high -> presence
  GPIO14/15 UART (TX/RX)   /dev/serial0, 256000 baud

Run:
    ./.venv/bin/python test_do_sensors.py
    ./.venv/bin/python test_do_sensors.py --seconds 20
    ./.venv/bin/python test_do_sensors.py --no-uart

This script reads the pins; with ``--send-init`` it also writes the official
LD2410 command frames to probe the radar RX line.  It never drives the I2S
pins 18/19/20/21.
"""
from __future__ import annotations

import argparse
import time
from datetime import datetime

from assistant.digital import (LD2410Parser, LD_CMD_HEADER, LD_CMD_TAIL,
                                LD_DATA_HEADER, LD_DATA_TAIL)


def _ld_cmd(cmd: int, data: bytes = b"") -> bytes:
    """Build an LD2410 command frame (command header/tail, little endian)."""
    return (LD_CMD_HEADER + (2 + len(data)).to_bytes(2, "little")
            + cmd.to_bytes(2, "little") + data + LD_CMD_TAIL)


def send_init(ser) -> None:
    """Try the official configuration commands; useful for a silent module.

    LD2410 target data should stream without this.  If it does not, these
    commands prove whether the radar RX line is connected: a working module
    answers with a command ACK frame (FD FC FB FA ... 04 03 02 01).
    """
    frames = [
        ("enable_config", _ld_cmd(0x00FF, b"\x01\x00")),
        ("read_firmware", _ld_cmd(0x00A0)),
        ("enable_engineering", _ld_cmd(0x0062)),
        ("end_config", _ld_cmd(0x00FE)),
    ]
    for name, frame in frames:
        try:
            ser.write(frame)
            ser.flush()
            time.sleep(0.25)
            reply = ser.read(512)
            print(f"INIT {name}: tx={frame.hex(' ')} "
                  f"rx={reply.hex(' ') if reply else '(none)'}", flush=True)
        except Exception as exc:                              # noqa: BLE001
            print(f"INIT {name} 失败: {exc}", flush=True)
            break



def loopback(ser) -> bool:
    """Check the Pi UART RX path; requires Pin 8 (TXD) <-> Pin 10 (RXD)."""
    payload = b"LD2410-UART-LOOPBACK-0123456789"
    try:
        ser.reset_input_buffer()
        ser.write(payload)
        ser.flush()
        time.sleep(0.2)
        got = ser.read(len(payload))
        ok = got == payload
        print(f"LOOPBACK: {'PASS' if ok else 'FAIL'} "
              f"tx={payload.decode()} rx={got!r}", flush=True)
        return ok
    except Exception as exc:                                  # noqa: BLE001
        print(f"LOOPBACK 失败: {exc}", flush=True)
        return False


def main() -> int:
    ap = argparse.ArgumentParser(description="GPIO22/23/17 + LD2410B live test")
    ap.add_argument("--air-pin", type=int, default=22)
    ap.add_argument("--water-pin", type=int, default=23)
    ap.add_argument("--presence-pin", type=int, default=17)
    ap.add_argument("--air-active-high", action="store_true",
                    help="空气质量 DO 高电平触发（默认低电平）")
    ap.add_argument("--water-active-high", action="store_true",
                    help="水位 DO 高电平触发（默认低电平）")
    ap.add_argument("--presence-active-low", action="store_true",
                    help="LD2410B OUT 低电平表示有人（默认高电平）")
    ap.add_argument("--port", default="/dev/serial0")
    ap.add_argument("--baud", type=int, default=256000)
    ap.add_argument("--interval", type=float, default=0.2)
    ap.add_argument("--seconds", type=float, default=0.0,
                    help="0 = forever, otherwise stop after N seconds")
    ap.add_argument("--no-uart", action="store_true")
    ap.add_argument("--send-init", action="store_true",
                    help="先发送 LD2410 配置/读固件命令，检查雷达 RX 是否连通")
    ap.add_argument("--loopback", action="store_true",
                    help="仅用于 Pin 8/10 短接时检查 Pi UART TX/RX")
    args = ap.parse_args()

    try:
        import RPi.GPIO as GPIO
    except Exception as exc:                                  # noqa: BLE001
        print(f"RPi.GPIO 不可用: {exc}")
        return 2
    GPIO.setmode(GPIO.BCM)
    GPIO.setwarnings(False)
    GPIO.setup(args.air_pin, GPIO.IN, pull_up_down=GPIO.PUD_UP)
    GPIO.setup(args.water_pin, GPIO.IN, pull_up_down=GPIO.PUD_UP)
    GPIO.setup(args.presence_pin, GPIO.IN, pull_up_down=GPIO.PUD_DOWN)

    ser = None
    parser = LD2410Parser()
    if not args.no_uart:
        try:
            import serial
            ser = serial.Serial(args.port, args.baud, timeout=0.05)
            ser.reset_input_buffer()
            print(f"UART: {args.port} @ {args.baud} 已打开")
            if args.loopback:
                loopback(ser)
            if args.send_init:
                send_init(ser)
        except Exception as exc:                              # noqa: BLE001
            ser = None
            print(f"UART: 无法打开 {args.port} @ {args.baud}: {exc}")
            print("     需要 /boot/firmware/config.txt 中 enable_uart=1 + "
                  "dtoverlay=disable-bt，并重启；")
            print("     当前仍可用 GPIO17 OUT 判断有人。")

    print("短接 GPIO22 -> GND = 空气差；GPIO23 -> GND = 水满；"
          "GPIO17 高 = 有人。Ctrl-C 退出。")
    print(f"引脚: air=GPIO{args.air_pin}, water=GPIO{args.water_pin}, "
          f"presence=GPIO{args.presence_pin}")
    t0 = time.time()
    last_uart = None
    raw_printed = False
    raw_buf = bytearray()
    probed = args.send_init
    try:
        while args.seconds <= 0 or time.time() - t0 < args.seconds:
            if (ser is not None and not probed and parser.bytes == 0
                    and time.time() - t0 >= 2.0):
                print("UART 2 秒内无字节，自动发送 LD2410 探测命令...", flush=True)
                send_init(ser)
                probed = True
            raw_air = int(GPIO.input(args.air_pin))
            raw_water = int(GPIO.input(args.water_pin))
            raw_presence = int(GPIO.input(args.presence_pin))
            air_bad = (raw_air == 0) if not args.air_active_high else (raw_air == 1)
            water_full = ((raw_water == 0) if not args.water_active_high
                          else (raw_water == 1))
            gpio_presence = ((raw_presence == 1) if not args.presence_active_low
                             else (raw_presence == 0))
            if ser is not None:
                try:
                    n = ser.in_waiting
                    data = ser.read(n or 1)
                    if data:
                        raw_buf.extend(data)
                        if not raw_printed:
                            start = raw_buf.find(LD_DATA_HEADER)
                            if start >= 0 and len(raw_buf) >= start + 10:
                                length = int.from_bytes(
                                    raw_buf[start + 4:start + 6], "little")
                                total = 4 + 2 + length + 4
                                if (9 <= length <= 2048
                                        and len(raw_buf) >= start + total):
                                    frame = bytes(raw_buf[start:start + total])
                                    print(f"UART RAW: {frame.hex(' ')}",
                                          flush=True)
                                    raw_printed = True
                                    raw_buf.clear()
                            elif len(raw_buf) > 3:
                                del raw_buf[:-3]
                        last_uart = parser.feed(data) or last_uart
                except Exception as exc:                      # noqa: BLE001
                    print(f"UART 读取失败: {exc}")
                    ser = None
            uart_presence = bool(last_uart and last_uart.get("presence"))
            presence = gpio_presence or uart_presence
            uart_txt = "UART=未启用"
            if ser is not None:
                if last_uart:
                    state = last_uart["target_state"]
                    state_txt = {0: "none", 1: "moving", 2: "stationary",
                                 3: "moving+stationary"}.get(state, str(state))
                    uart_txt = (f"UART: state={state}({state_txt}) "
                                f"dist={last_uart['distance_cm']}cm "
                                f"move={last_uart['moving_energy']} "
                                f"still={last_uart['stationary_energy']} "
                                f"frames={parser.frames} bytes={parser.bytes} "
                                f"bad={parser.bad_frames}")
                else:
                    uart_txt = (f"UART: 已打开，等待 F4 F3 F2 F1 数据帧"
                                f"（bytes={parser.bytes}, bad={parser.bad_frames}）")
            ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
            print(f"[{ts}] raw(A={raw_air},W={raw_water},P={raw_presence}) "
                  f"air_bad={air_bad} water_full={water_full} "
                  f"gpio_presence={gpio_presence} uart_presence={uart_presence} "
                  f"presence={presence}  {uart_txt}", flush=True)
            time.sleep(max(0.02, args.interval))
    except KeyboardInterrupt:
        print("\n停止。")
    finally:
        if ser is not None:
            try:
                ser.close()
            except Exception:                                 # noqa: BLE001
                pass
        GPIO.cleanup((args.air_pin, args.water_pin, args.presence_pin))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
