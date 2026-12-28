#!/usr/bin/env python3
"""LD2410B engineering-mode gate calibration.

The LD2410B normal target frame only reports a target state.  Engineering mode
adds Gate 0..8 moving/static energies, which is what we need to stop false
positives and tune sensitivity.

Usage::

    # Stop the assistant first: /dev/serial0 is exclusive.
    systemctl --user stop pi-local-ai.service

    ./.venv/bin/python tools/radar_gate_test.py --seconds 10 --raw
    ./.venv/bin/python tools/radar_gate_test.py --seconds 10 --record empty
    ./.venv/bin/python tools/radar_gate_test.py --seconds 10 --record present
    ./.venv/bin/python tools/radar_gate_test.py --suggest \
        logs/radar-empty.json logs/radar-present.json

The script leaves engineering mode and configuration mode cleanly when it
exits, so the assistant can be restarted immediately afterwards.
"""
from __future__ import annotations

import argparse
import json
import statistics
import time
from pathlib import Path

import serial

DATA_HEADER = bytes.fromhex("F4F3F2F1")
DATA_TAIL = bytes.fromhex("F8F7F6F5")
CMD_HEADER = bytes.fromhex("FDFCFBFA")
CMD_TAIL = bytes.fromhex("04030201")
ROOT = Path(__file__).resolve().parent.parent


def cmd_frame(word: int, data: bytes = b"") -> bytes:
    return (CMD_HEADER + (2 + len(data)).to_bytes(2, "little")
            + word.to_bytes(2, "little") + data + CMD_TAIL)


def read_for(ser, seconds: float) -> bytes:
    end = time.time() + seconds
    buf = bytearray()
    while time.time() < end:
        data = ser.read(4096)
        if data:
            buf.extend(data)
    return bytes(buf)


def command(ser, word: int, data: bytes = b"", wait: float = 0.35) -> bytes:
    """One config command: enable config, command, end config."""
    ser.write(cmd_frame(0x00FF, b"\x01\x00"))
    ser.flush()
    time.sleep(0.12)
    ser.read(512)
    ser.write(cmd_frame(word, data))
    ser.flush()
    time.sleep(wait)
    reply = ser.read(1024)
    ser.write(cmd_frame(0x00FE))
    ser.flush()
    time.sleep(0.12)
    return reply


def frames(buf: bytes) -> list[bytes]:
    """Split a byte stream into complete F4/F8 frames."""
    out = []
    data = bytearray(buf)
    while True:
        start = data.find(DATA_HEADER)
        if start < 0:
            break
        if start:
            del data[:start]
        if len(data) < 10:
            break
        length = int.from_bytes(data[4:6], "little")
        total = 4 + 2 + length + 4
        if length < 9 or length > 2048 or len(data) < total:
            del data[0]
            continue
        frame = bytes(data[:total])
        if frame.endswith(DATA_TAIL):
            out.append(frame)
            del data[:total]
        else:
            del data[0]
    return out


def parse_engineering(frame: bytes) -> dict | None:
    """Parse the 0x23 engineering payload used by current LD2410B firmware.

    After the F4 header and two-byte length, the module sends:
      02 AA prefix, target state, moving/static distances+energies,
      detection distance, moving gate 0..8, static gate 0..8, 55 00.
    """
    if len(frame) < 4 + 2 + 35 + 4:
        return None
    payload = frame[6:6 + int.from_bytes(frame[4:6], "little")]
    if len(payload) < 35 or payload[0:2] not in (b"\x01\xaa", b"\x02\xaa"):
        return None
    state = payload[2]
    move_dist = payload[3] | (payload[4] << 8)
    move_energy = payload[5]
    still_dist = payload[6] | (payload[7] << 8)
    still_energy = payload[8]
    detect_dist = payload[9] | (payload[10] << 8)
    # Offsets after the length field (see LD2410 library constants):
    # moving gate 0..8 = payload[12:21], static gate 0..8 = payload[22:31].
    moving = list(payload[12:21])
    static = list(payload[22:31])
    return {
        "target_state": state,
        "moving_distance_cm": move_dist,
        "moving_energy": move_energy,
        "stationary_distance_cm": still_dist,
        "stationary_energy": still_energy,
        "distance_cm": detect_dist,
        "moving_gates": moving,
        "static_gates": static,
    }


def enable_engineering(ser) -> None:
    ser.write(cmd_frame(0x00FF, b"\x01\x00"))
    ser.flush()
    time.sleep(0.15)
    ser.read(512)
    ser.write(cmd_frame(0x0062))
    ser.flush()
    time.sleep(0.2)
    ser.read(512)
    # Leave configuration mode, otherwise target frames stop arriving.
    ser.write(cmd_frame(0x00FE))
    ser.flush()
    time.sleep(0.15)
    ser.read(512)


def disable_engineering(ser) -> None:
    ser.write(cmd_frame(0x00FF, b"\x01\x00"))
    ser.flush()
    time.sleep(0.12)
    ser.read(512)
    ser.write(cmd_frame(0x0063))
    ser.flush()
    time.sleep(0.16)
    ser.read(512)
    ser.write(cmd_frame(0x00FE))
    ser.flush()
    time.sleep(0.12)


def print_gates(sample: dict) -> None:
    move = " ".join(f"{v:3d}" for v in sample["moving_gates"])
    static = " ".join(f"{v:3d}" for v in sample["static_gates"])
    print(f"state={sample['target_state']} dist={sample['distance_cm']}cm "
          f"moving_gate_energy=[{move}] static_gate_energy=[{static}]",
          flush=True)


def collect(ser, seconds: float, label: str, raw: bool) -> dict:
    moving = [[] for _ in range(9)]
    static = [[] for _ in range(9)]
    samples = 0
    t0 = time.time()
    buf = bytearray()
    while time.time() - t0 < seconds:
        try:
            data = ser.read(4096)
        except serial.SerialException as exc:
            print(f"⚠ 串口读失败（雷达掉电/串口被占用？）: {exc}", flush=True)
            break
        if not data:
            continue
        buf.extend(data)
        while True:
            start = buf.find(DATA_HEADER)
            if start < 0:
                del buf[:-3]
                break
            if start:
                del buf[:start]
            if len(buf) < 10:
                break
            length = int.from_bytes(buf[4:6], "little")
            total = 4 + 2 + length + 4
            if length < 9 or length > 2048 or len(buf) < total:
                break
            frame = bytes(buf[:total])
            del buf[:total]
            if not frame.endswith(DATA_TAIL):
                continue
            if raw:
                print("RAW", frame.hex(" "), flush=True)
            sample = parse_engineering(frame)
            if sample is None:
                continue
            samples += 1
            print_gates(sample)
            for i, value in enumerate(sample["moving_gates"]):
                moving[i].append(value)
            for i, value in enumerate(sample["static_gates"]):
                static[i].append(value)
    def summary(values: list[list[int]]) -> list[dict]:
        return [{"min": min(v) if v else None, "max": max(v) if v else None,
                 "mean": round(statistics.mean(v), 1) if v else None}
                for v in values]
    return {"label": label, "seconds": round(time.time() - t0, 1),
            "samples": samples, "moving_gates": summary(moving),
            "static_gates": summary(static)}


def suggest(empty: dict, present: dict) -> dict:
    """Turn baseline/occupied gate energies into starting sensitivity values."""
    result = {"moving": [], "static": [], "note": ""}
    for kind in ("moving", "static"):
        for i in range(9):
            e = (empty.get(f"{kind}_gates") or [{}] * 9)[i]
            p = (present.get(f"{kind}_gates") or [{}] * 9)[i]
            b = e.get("max")
            o = p.get("mean")
            if b is None or o is None:
                result[kind].append(None)
                continue
            # Energy threshold a little above the empty baseline.  LD2410
            # sensitivity is 0..100; lower sensitivity is safer for a gate
            # that is noisy in the empty room.
            threshold = b + max(3.0, (o - b) * 0.35)
            result[kind].append(int(round(max(5.0, min(95.0, 100.0 - threshold)))))
    # LD2410B firmware requires gates 1 and 2 static sensitivity to be 0.
    for i in (1, 2):
        if result["static"][i] is not None:
            result["static"][i] = 0
    result["note"] = ("建议值：数值越高越敏感；已按空场最大能量 + 35% 目标余量估算，"
                      "先小步调整并在空场复测。Gate 1/2 的静止灵敏度由固件强制为 0。")
    return result


def apply_config(ser, path: Path) -> None:
    cfg = json.loads(path.read_text(encoding="utf-8"))
    moving = cfg.get("moving") or []
    static = cfg.get("static") or []
    if len(moving) != 9 or len(static) != 9:
        raise ValueError("配置需要 moving[9] 和 static[9]")
    for gate in range(9):
        m = int(max(0, min(100, moving[gate])))
        s = int(max(0, min(100, static[gate])))
        if gate in (1, 2):
            s = 0
        data = (b"\x00\x00" + gate.to_bytes(4, "little")
                + b"\x01\x00" + m.to_bytes(4, "little")
                + b"\x02\x00" + s.to_bytes(4, "little"))
        reply = command(ser, 0x0064, data)
        print(f"gate {gate}: moving={m} static={s} "
              f"ack={reply.hex(' ') or '(none)'}", flush=True)
    # Optional no-target delay.  The firmware parameter is in seconds.
    timeout = int(cfg.get("timeout_s", 2))
    data = (b"\x00\x00" + int(cfg.get("max_moving_gate", 8)).to_bytes(4, "little")
            + b"\x01\x00" + int(cfg.get("max_static_gate", 8)).to_bytes(4, "little")
            + b"\x02\x00" + max(0, min(65535, timeout)).to_bytes(4, "little"))
    reply = command(ser, 0x0060, data)
    print(f"empty timeout={timeout}s ack={reply.hex(' ') or '(none)'}", flush=True)


def main() -> int:
    ap = argparse.ArgumentParser(description="LD2410B Gate 0-8 calibration")
    ap.add_argument("--port", default="/dev/serial0")
    ap.add_argument("--baud", type=int, default=256000)
    ap.add_argument("--seconds", type=float, default=10.0)
    ap.add_argument("--record", choices=("empty", "present"), default=None,
                    help="保存空场/有人数据，供 --suggest 使用")
    ap.add_argument("--raw", action="store_true")
    ap.add_argument("--suggest", nargs=2, metavar=("EMPTY", "PRESENT"),
                    help="根据两份采集结果生成建议配置")
    ap.add_argument("--apply", default="", help="把 JSON 阈值写入雷达")
    ap.add_argument("--no-restore", action="store_true",
                    help="退出时不关闭工程模式")
    args = ap.parse_args()

    if args.suggest:
        empty = json.loads(Path(args.suggest[0]).read_text(encoding="utf-8"))
        present = json.loads(Path(args.suggest[1]).read_text(encoding="utf-8"))
        result = suggest(empty, present)
        out = ROOT / "config" / "radar_calibration.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        print(f"已写入 {out}")
        return 0

    if args.apply:
        ser = serial.Serial(args.port, args.baud, timeout=0.2)
        try:
            enable_engineering(ser)
            apply_config(ser, Path(args.apply))
        finally:
            if not args.no_restore:
                disable_engineering(ser)
            ser.close()
        return 0

    ser = serial.Serial(args.port, args.baud, timeout=0.2)
    try:
        enable_engineering(ser)
        result = collect(ser, args.seconds, args.record or "live", args.raw)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if args.record:
            out = ROOT / "logs" / f"radar-{args.record}.json"
            out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n",
                           encoding="utf-8")
            print(f"已写入 {out}")
        if result["samples"] == 0:
            print("⚠ 没有工程帧。检查雷达 5V 电池、GND 共地、TX→GPIO15、RX→GPIO14，"
                  "并确认没有其他进程占用串口。")
            return 2
    finally:
        if not args.no_restore:
            try:
                disable_engineering(ser)
            except Exception as exc:                          # noqa: BLE001
                print(f"恢复普通模式失败: {exc}")
        ser.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())




