"""真实硬件自检：离线用合成帧验证解析/换算，``--probe`` 现场读数。

用法::

    python3 -m server.hw_selftest              # 离线单测（不需要硬件）
    python3 -m server.hw_selftest --probe      # 打印 8 秒现场读数

退出码：0 全部通过，1 有失败项。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from types import SimpleNamespace

from .hardware.bundle import HardwareBundle, zone_for
from .hardware.env import crc8_sensirion, mq7_ppm, sht40_convert
from .hardware.radar import Ld2410Parser
from .hardware.water import A02YYUWParser

PASS, FAIL = "\033[32mPASS\033[0m", "\033[31mFAIL\033[0m"
_results = []


def check(name: str, ok: bool, detail: str = "") -> None:
    _results.append(ok)
    print(f"  [{PASS if ok else FAIL}] {name}" + (f" — {detail}" if detail else ""))


# ------------------------------------------------------------------ fixtures
def ld2410_frame(state: int, move_cm: int = 0, still_cm: int = 0,
                 detect_cm: int = 0, moving_energy: int = 0,
                 still_energy: int = 0, engineering: bool = False) -> bytes:
    payload = bytes([0x02 if engineering else 0x01, 0xAA, state & 0xFF])
    payload += bytes([move_cm & 0xFF, (move_cm >> 8) & 0xFF, moving_energy & 0xFF])
    payload += bytes([still_cm & 0xFF, (still_cm >> 8) & 0xFF, still_energy & 0xFF])
    payload += bytes([detect_cm & 0xFF, (detect_cm >> 8) & 0xFF, 0x55, 0x00])
    if engineering:
        payload += bytes(range(9)) + bytes(range(9))
    return (
        bytes.fromhex("F4F3F2F1")
        + len(payload).to_bytes(2, "little")
        + payload
        + bytes.fromhex("F8F7F6F5")
    )


def water_frame(mm: int, good_checksum: bool = True) -> bytes:
    hi, lo = (mm >> 8) & 0xFF, mm & 0xFF
    checksum = (0xFF + hi + lo) & 0xFF
    if not good_checksum:
        checksum = (checksum + 1) & 0xFF
    return bytes([0xFF, hi, lo, checksum])


def offline_tests() -> bool:
    print("LD2410B 雷达")
    parser = Ld2410Parser()
    frames = parser.feed(b"\x00\x11" + ld2410_frame(1, 230, 0, 230, moving_energy=64))
    check("有人移动帧：距离/状态解析", len(frames) == 1
          and frames[0]["distance_cm"] == 230 and frames[0]["state_name"] == "moving",
          str(frames[0]) if frames else "无输出")
    frames = parser.feed(ld2410_frame(0))
    check("无人帧 state=0", len(frames) == 1 and frames[0]["state"] == 0)
    frames = parser.feed(ld2410_frame(3, 90, 150, 150, engineering=True))
    check("工程帧含门限能量", len(frames) == 1 and len(frames[0]["moving_gates"]) == 9)
    frame = ld2410_frame(2, 0, 180, 180, still_energy=40)
    partial = parser.feed(frame[:7])
    rest = parser.feed(frame[7:])
    check("分块到达不丢帧", not partial and len(rest) == 1 and rest[0]["distance_cm"] == 180)
    bad = parser.feed(b"\xf4\xf3\xf2\xf1\xff\xff" + b"\x00" * 8)
    good = parser.feed(ld2410_frame(1, 100, 0, 100))
    check("坏长度后能重新对齐", bad == [] and len(good) == 1)

    print("A02YYUW 水位")
    wparser = A02YYUWParser()
    values = wparser.feed(b"\x00" + water_frame(1234))
    check("距离换算 cm", values == [123.4], str(values))
    check("校验和错误被丢弃", wparser.feed(water_frame(1234, good_checksum=False)) == [])
    split = wparser.feed(water_frame(500)[:2]) + wparser.feed(water_frame(500)[2:])
    check("分块到达不丢帧", split == [50.0], str(split))

    print("SHT40 / MQ-7 换算")
    check("CRC-8 数据手册样例 (BE EF → 0x92)", crc8_sensirion(b"\xBE\xEF") == 0x92,
          hex(crc8_sensirion(b"\xBE\xEF")))
    check("温度下限 -45°C", sht40_convert(0, 0)[0] == -45.0)
    check("湿度上限夹到 100%", sht40_convert(32768, 65535)[1] == 100.0)
    check("MQ-7 0V → 0ppm", mq7_ppm(0.0) == 0.0)
    low, high = mq7_ppm(0.5), mq7_ppm(3.0)
    check("MQ-7 电压越高 ppm 越高", high > low > 0, f"0.5V={low}ppm 3.0V={high}ppm")

    print("降级与区域映射")
    cfg = SimpleNamespace(
        enable_radar=True, enable_env=True, enable_water=True,
        radar_port="/dev/does-not-exist", radar_baud=256000,
        i2c_bus=99, sht40_addr=0x44, co_driver="none", ads_addr=0,
        co_channel=0, co_r0=10.0, co_rl=10.0, co_vc=5.0, co_divider=1.0,
        water_port="/dev/does-not-exist", water_baud=9600,
        tank_depth_cm=30.0, water_offset_cm=0.0, tank_litres=5.0,
    )
    bundle = HardwareBundle(cfg, logger=lambda _msg: None, start=False)
    try:
        data = bundle.apply({"temperature_c": 22.0, "humidity_pct": 45.0,
                             "co_ppm": 1.0, "water_level_pct": 70.0,
                             "presence": {"detected": True}})
        check("硬件全缺失时回退仿真", data["source"] == "simulator"
              and "presence" in data["simulated_fields"], data["source"])
        check("缺失原因可读", len(bundle.missing()) == 3
              and all(item["error"] for item in bundle.missing()))
    finally:
        bundle.close()
    check("区域映射", len({zone_for(0.8), zone_for(2.0), zone_for(4.0)}) == 3)

    print("关闭路径（回归：端口占用退出时不得崩溃）")
    from .hardware.camera import Esp32CameraSource

    class _Worker:
        def __init__(self, fail: bool = False) -> None:
            self.calls = 0
            self.fail = fail

        def shutdown(self) -> None:
            self.calls += 1
            if self.fail:
                raise RuntimeError("shutdown boom")

    logs: list = []
    cam = object.__new__(Esp32CameraSource)  # 跳过 __init__，直接测 close
    cam.log = logs.append
    cam._closed = False
    cam._vision = _Worker(fail=True)
    cam._link = _Worker()
    cam.close()
    cam.close()  # 幂等：退出清理可能被调用两次
    check("camera.close 不再引用 __init__ 局部变量", cam._vision.calls == 1 and cam._link.calls == 1,
          f"vision={cam._vision.calls} link={cam._link.calls}")
    check("camera.close 单步失败只记日志不抛出", len(logs) == 1 and "关闭 vision" in logs[0],
          logs[0] if logs else "无日志")

    class _FakeProc:
        """模拟 vision_pipeline 的 inference 子进程。"""

        def __init__(self) -> None:
            self.alive = True

        def is_alive(self) -> bool:
            return self.alive

        def terminate(self) -> None:
            self.alive = False

        def kill(self) -> None:
            self.alive = False

        def join(self, timeout: float = 0) -> None:  # noqa: ARG002
            self.alive = False

    cam2 = object.__new__(Esp32CameraSource)
    cam2.log = lambda _msg: None
    cam2._closed = False
    cam2._vision = SimpleNamespace(shutdown=lambda: None,
                                  inference=SimpleNamespace(_proc=_FakeProc()))
    cam2._link = SimpleNamespace()
    cam2.close()
    check("camera.close 清理残留 YOLO 子进程（防退出卡在 waitpid）",
          cam2._vision.inference._proc.alive is False)

    class _BadReader:
        def __init__(self) -> None:
            self.calls = 0

        def close(self) -> None:
            self.calls += 1
            raise RuntimeError("close boom")

    bundle2 = HardwareBundle(
        SimpleNamespace(enable_radar=False, enable_env=False, enable_water=False),
        logger=lambda _msg: None,
        start=False,
    )
    bundle2.water = _BadReader()  # type: ignore[assignment]
    logs2: list = []
    bundle2.log = logs2.append
    bundle2.close()
    bundle2.close()
    check("HardwareBundle.close 吞掉单路异常且幂等",
          bundle2.water.calls == 1 and len(logs2) == 1,  # type: ignore[union-attr]
          logs2[0] if logs2 else "无日志")
    return all(_results)



# --------------------------------------------------------------------- probe
def probe(seconds: float) -> bool:
    cfg = SimpleNamespace(
        enable_radar=True, enable_env=True, enable_water=True,
        radar_port="/dev/serial0", radar_baud=256000,
        i2c_bus=0, sht40_addr=0x44, co_driver="auto", ads_addr=0,
        co_channel=0, co_r0=10.0, co_rl=10.0, co_vc=5.0, co_divider=1.0,
        water_port="/dev/ttyUSB0", water_baud=9600,
        tank_depth_cm=30.0, water_offset_cm=0.0, tank_litres=5.0,
    )
    bundle = HardwareBundle(cfg, logger=lambda msg: print(msg, file=sys.stderr))
    try:
        bundle.wait_first(3.0)
        deadline = time.monotonic() + max(1.0, seconds)
        while time.monotonic() < deadline:
            data = bundle.apply({})
            print(json.dumps(
                {
                    "source": data["source"],
                    "presence": data.get("presence"),
                    "temperature_c": data.get("temperature_c"),
                    "humidity_pct": data.get("humidity_pct"),
                    "co_ppm": data.get("co_ppm"),
                    "water_level_pct": data.get("water_level_pct"),
                    "missing": bundle.missing(),
                },
                ensure_ascii=False,
            ))
            time.sleep(1.0)
    finally:
        bundle.close()
    return True


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="真实硬件自检")
    ap.add_argument("--probe", action="store_true", help="现场读取真实数据")
    ap.add_argument("--seconds", type=float, default=8.0)
    args = ap.parse_args(argv)

    if args.probe:
        probe(args.seconds)
        return 0
    ok = offline_tests()
    total = len(_results)
    print(f"\n{sum(_results)}/{total} 项通过")
    return 0 if ok else 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
