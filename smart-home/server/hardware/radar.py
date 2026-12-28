"""LD2410B 毫米波雷达（UART，256000 8N1）。

接线（树莓派 40 针）：雷达 5V→5V、GND→GND、TX→GPIO15(RXD)、RX→GPIO14(TXD)。
``/dev/serial0`` 已通过 ``enable_uart=1`` + ``dtoverlay=disable-bt`` 指向
``ttyAMA0``；控制台登录已关闭，所以可以直接独占使用。

协议（海凌科 LD2410 串口协议）
------------------------------
普通帧（距离/状态，13 字节负载）::

    F4 F3 F2 F1 | len(2, LE) | 01 AA | state | move_dist(2) | move_energy
                | still_dist(2) | still_energy | detect_dist(2) | 55 00 | F8 F7 F6 F5

工程帧以 ``02 AA`` 开头，多出 9+9 个门限能量值（本项目只取前 11 字节，
门限数据用于标定时的 ``tools/radar_gate_test.py``）。

``state``：0=无人，1=有人移动，2=有人静止，3=移动+静止。
``detect_dist`` 单位 cm，无人时通常为 0。
"""

from __future__ import annotations

import threading
import time
from typing import Callable, Dict, List, Optional

DATA_HEADER = bytes.fromhex("F4F3F2F1")
DATA_TAIL = bytes.fromhex("F8F7F6F5")
MAX_PAYLOAD = 2048

STATE_NAMES = {0: "none", 1: "moving", 2: "stationary", 3: "moving+stationary"}


def parse_frame(frame: bytes) -> Optional[Dict[str, object]]:
    """解析一个完整的 ``F4..F8`` 帧；不合法返回 ``None``。"""
    if len(frame) < 10 or not frame.startswith(DATA_HEADER) or not frame.endswith(DATA_TAIL):
        return None
    length = int.from_bytes(frame[4:6], "little")
    if length < 9 or length > MAX_PAYLOAD or len(frame) < 6 + length:
        return None
    payload = frame[6 : 6 + length]
    if len(payload) < 11 or payload[0] not in (0x01, 0x02) or payload[1] != 0xAA:
        return None

    state = payload[2]
    move_dist = payload[3] | (payload[4] << 8)
    move_energy = payload[5]
    still_dist = payload[6] | (payload[7] << 8)
    still_energy = payload[8]
    detect_dist = payload[9] | (payload[10] << 8)
    out: Dict[str, object] = {
        "frame_type": "engineering" if payload[0] == 0x02 else "target",
        "state": state,
        "state_name": STATE_NAMES.get(state, "unknown"),
        "moving_distance_cm": move_dist,
        "moving_energy": move_energy,
        "stationary_distance_cm": still_dist,
        "stationary_energy": still_energy,
        "distance_cm": detect_dist,
    }
    if payload[0] == 0x02 and len(payload) >= 31:
        out["moving_gates"] = list(payload[12:21])
        out["static_gates"] = list(payload[22:31])
    return out


class Ld2410Parser:
    """带缓冲的字节流解析器：喂什么都能对齐到帧边界。"""

    def __init__(self) -> None:
        self._buf = bytearray()
        self.frames = 0
        self.bad = 0

    def feed(self, data: bytes) -> List[Dict[str, object]]:
        buf = self._buf
        buf.extend(data)
        out: List[Dict[str, object]] = []
        while True:
            start = buf.find(DATA_HEADER)
            if start < 0:
                del buf[:-3]          # 保留可能被截断的头部
                return out
            if start:
                del buf[:start]
            if len(buf) < 10:
                return out
            length = int.from_bytes(buf[4:6], "little")
            if length < 9 or length > MAX_PAYLOAD:
                self.bad += 1
                del buf[0]
                continue
            total = 6 + length + 4
            if len(buf) < total:
                return out
            frame = bytes(buf[:total])
            del buf[:total]
            parsed = parse_frame(frame)
            if parsed is None:
                self.bad += 1
                continue
            self.frames += 1
            out.append(parsed)

    def reset(self) -> None:
        self._buf.clear()



class Ld2410Reader(threading.Thread):
    """后台线程：串口打不开就每 2 秒重试，接口始终可读。"""

    def __init__(
        self,
        port: str = "/dev/serial0",
        baud: int = 256000,
        stale_after: float = 3.0,
        logger: Callable[[str], None] = print,
    ) -> None:
        super().__init__(name="ld2410-reader", daemon=True)
        self.port = port
        self.baud = baud
        self.stale_after = max(0.5, float(stale_after))
        self.log = logger
        self.parser = Ld2410Parser()
        self.error = ""
        self.opened = False
        self._latest: Optional[Dict[str, object]] = None
        self._ts = 0.0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._last_log = 0.0

    # ------------------------------------------------------------------ api
    def snapshot(self, max_age: Optional[float] = None) -> Optional[Dict[str, object]]:
        """最近一帧；超过 ``max_age`` 秒（默认 3 s）视为过期返回 ``None``。"""
        age = self.stale_after if max_age is None else float(max_age)
        with self._lock:
            if self._latest is None or time.monotonic() - self._ts > age:
                return None
            return dict(self._latest)

    def close(self) -> None:
        self._stop.set()
        self.join(timeout=2.0)

    def describe(self) -> Dict[str, object]:
        return {
            "kind": "ld2410b",
            "port": self.port,
            "baud": self.baud,
            "open": self.opened,
            "frames": self.parser.frames,
            "bad_frames": self.parser.bad,
            "error": self.error,
        }

    # ------------------------------------------------------------------- run
    def run(self) -> None:
        import serial  # 延迟导入：没装 pyserial 时其它传感器仍可用

        while not self._stop.is_set():
            ser = None
            try:
                ser = serial.Serial(self.port, self.baud, timeout=0.4)
                ser.reset_input_buffer()
                self.parser.reset()
                self.opened = True
                self.error = ""
                self.log(f"[radar] {self.port} @ {self.baud} 已打开")
                while not self._stop.is_set():
                    chunk = ser.read(4096)
                    if not chunk:
                        continue
                    for parsed in self.parser.feed(chunk):
                        with self._lock:
                            self._latest = parsed
                            self._ts = time.monotonic()
            except Exception as exc:  # noqa: BLE001 - 端口消失/被占用都要重试
                self.opened = False
                self.error = explain_serial_error(exc, self.port)
                now = time.monotonic()
                if now - self._last_log > 30.0:
                    self.log(f"[radar] {self.error}（2 秒后重试）")
                    self._last_log = now
                self._stop.wait(2.0)
            finally:
                if ser is not None:
                    try:
                        ser.close()
                    except Exception:  # noqa: BLE001
                        pass
                self.opened = False


def explain_serial_error(exc: Exception, port: str) -> str:
    """把常见串口错误翻译成可执行的中文提示。"""
    text = f"{type(exc).__name__}: {exc}"
    if isinstance(exc, PermissionError):
        return f"{port} 权限不足（sudo usermod -aG dialout $USER 后重新登录）"
    if isinstance(exc, FileNotFoundError):
        return f"{port} 不存在（检查接线，或 /dev/ttyAMA0 未启用）"
    if "device reports readiness" in str(exc) or "Permission" in str(exc):
        return f"{port} 被其它进程占用（先停掉占用的服务，例如 pi-local-ai）"
    return text
