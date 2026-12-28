"""A02YYUW 超声波水位传感器（USB 串口，9600 8N1）。

接线：模块 5V→5V、GND→GND、TX→USB-TTL 的 RX（只收不发即可）。
常见设备名 ``/dev/ttyUSB0``（CH341/CP210x 转接板），插拔后编号可能变化，
可用 ``ls -l /dev/serial/by-id/`` 找稳定路径。

协议：每帧 4 字节 ``FF DATA_H DATA_L SUM``，
``SUM = (0xFF + DATA_H + DATA_L) & 0xFF``，距离 = ``(DATA_H<<8|DATA_L)`` mm，
量程 30–4500 mm。模块上电后持续输出，不需要发命令。

水位换算：``高度 = 水箱深度 - (测距 - 安装偏移)``，
百分比 = ``高度 / 水箱深度 × 100``，夹在 0–100。
"""

from __future__ import annotations

import threading
import time
from typing import Callable, Dict, List, Optional

FRAME_HEADER = 0xFF
MIN_MM = 30
MAX_MM = 4500


def parse_frame(frame: bytes) -> Optional[float]:
    """解析 4 字节帧，返回距离（cm）；校验失败返回 ``None``。"""
    if len(frame) != 4 or frame[0] != FRAME_HEADER:
        return None
    high, low, checksum = frame[1], frame[2], frame[3]
    if (FRAME_HEADER + high + low) & 0xFF != checksum:
        return None
    mm = (high << 8) | low
    if not MIN_MM <= mm <= MAX_MM:
        return None
    return mm / 10.0


class A02YYUWParser:
    """按 0xFF 头对齐的流式解析器。"""

    def __init__(self) -> None:
        self._buf = bytearray()
        self.frames = 0
        self.bad = 0

    def feed(self, data: bytes) -> List[float]:
        buf = self._buf
        buf.extend(data)
        out: List[float] = []
        while True:
            start = buf.find(bytes([FRAME_HEADER]))
            if start < 0:
                buf.clear()
                return out
            if start:
                del buf[:start]
            if len(buf) < 4:
                return out
            frame = bytes(buf[:4])
            values = parse_frame(frame)
            if values is None:
                self.bad += 1
                del buf[0]
                continue
            del buf[:4]
            self.frames += 1
            out.append(values)

    def reset(self) -> None:
        self._buf.clear()


class A02YYUWReader(threading.Thread):
    """后台线程：串口打不开就每 2 秒重试，``snapshot()`` 永远安全。"""

    def __init__(
        self,
        port: str = "/dev/ttyUSB0",
        baud: int = 9600,
        tank_depth_cm: float = 30.0,
        offset_cm: float = 0.0,
        tank_litres: float = 5.0,
        stale_after: float = 3.0,
        logger: Callable[[str], None] = print,
    ) -> None:
        super().__init__(name="a02yyuw-reader", daemon=True)
        self.port = port
        self.baud = int(baud)
        self.tank_depth_cm = max(1.0, float(tank_depth_cm))
        self.offset_cm = float(offset_cm)
        self.tank_litres = max(0.1, float(tank_litres))
        self.stale_after = max(0.5, float(stale_after))
        self.log = logger
        self.parser = A02YYUWParser()
        self.error = ""
        self.opened = False
        self._latest: Optional[Dict[str, float]] = None
        self._ts = 0.0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._last_log = 0.0

    # ------------------------------------------------------------------ api
    def _to_reading(self, distance_cm: float) -> Dict[str, float]:
        height = self.tank_depth_cm - (distance_cm - self.offset_cm)
        pct = min(100.0, max(0.0, height / self.tank_depth_cm * 100.0))
        return {
            "distance_cm": round(distance_cm, 1),
            "water_level_pct": round(pct, 1),
            "water_tank_l": round(pct / 100.0 * self.tank_litres, 2),
        }

    def snapshot(self) -> Optional[Dict[str, float]]:
        with self._lock:
            if self._latest is None or time.monotonic() - self._ts > self.stale_after:
                return None
            return dict(self._latest)

    def describe(self) -> Dict[str, object]:
        return {
            "kind": "a02yyuw",
            "port": self.port,
            "baud": self.baud,
            "open": self.opened,
            "frames": self.parser.frames,
            "bad_frames": self.parser.bad,
            "tank_depth_cm": self.tank_depth_cm,
            "error": self.error,
        }

    def close(self) -> None:
        self._stop.set()
        self.join(timeout=2.0)

    # ------------------------------------------------------------------- run
    def run(self) -> None:
        import serial  # 延迟导入，未安装时其它传感器不受影响

        from .radar import explain_serial_error

        while not self._stop.is_set():
            ser = None
            try:
                ser = serial.Serial(self.port, self.baud, timeout=0.5)
                ser.reset_input_buffer()
                self.parser.reset()
                self.opened = True
                self.error = ""
                self.log(f"[water] {self.port} @ {self.baud} 已打开")
                while not self._stop.is_set():
                    chunk = ser.read(256)
                    if not chunk:
                        continue
                    for distance in self.parser.feed(chunk):
                        with self._lock:
                            self._latest = self._to_reading(distance)
                            self._ts = time.monotonic()
            except Exception as exc:  # noqa: BLE001
                self.opened = False
                self.error = explain_serial_error(exc, self.port)
                now = time.monotonic()
                if now - self._last_log > 300.0:
                    self.log(
                        f"[water] {self.error}"
                        "（可选通道，5 分钟内继续重试；接上后自动恢复，先用仿真值）"
                    )
                    self._last_log = now
                self._stop.wait(2.0)
            finally:
                if ser is not None:
                    try:
                        ser.close()
                    except Exception:  # noqa: BLE001
                        pass
                self.opened = False
