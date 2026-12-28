"""环境传感器数据源。

默认使用**物理合理的仿真数据**，保证没有硬件也能跑通整条链路；
接真机时不需要改前端或 WebSocket 层，二选一：

* `--serial-json /dev/ttyACM0`：MCU（ESP32/Arduino）每行输出一个 JSON 对象，
  例如 ``{"temperature_c":23.1,"humidity_pct":46,"water_level_pct":72,
  "co_ppm":2.1,"presence":{"detected":true,"distance_m":2.3}}``。
* `--sensor-file /run/zhk/sensors.json`：AI 助手/其它进程把同样的 JSON 写入文件，
  服务端按 mtime 热加载。

外部数据 5 秒未更新时自动回落到仿真值，并在 `source` 字段里标注，
避免网页把“过期数据”当成实时值。
"""

from __future__ import annotations

import json
import math
import os
import threading
import time
from typing import TYPE_CHECKING, Any, Dict, Optional

import numpy as np

if TYPE_CHECKING:  # 避免 hardware → sensors → hardware 的循环导入
    from .hardware import HardwareBundle

# 允许外部桥接覆盖的字段及安全范围（超范围直接丢弃，防止坏数据污染前端）
_RANGES = {
    "temperature_c": (-20.0, 80.0),
    "humidity_pct": (0.0, 100.0),
    "water_level_pct": (0.0, 100.0),
    "co_ppm": (0.0, 1000.0),
    "heart_rate_bpm": (30.0, 220.0),
}

EXTERNAL_KEYS = set(_RANGES) | {"presence", "radar", "comfort"}


def _sanitize(obj: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for key, (lo, hi) in _RANGES.items():
        if key not in obj:
            continue
        try:
            val = float(obj[key])
        except (TypeError, ValueError):
            continue
        if math.isfinite(val) and lo <= val <= hi:
            out[key] = val
    if isinstance(obj.get("presence"), dict):
        p = obj["presence"]
        presence: Dict[str, Any] = {}
        if isinstance(p.get("detected"), bool):
            presence["detected"] = p["detected"]
        try:
            dist = float(p.get("distance_m"))
            if math.isfinite(dist) and 0.0 <= dist <= 20.0:
                presence["distance_m"] = dist
        except (TypeError, ValueError):
            pass
        if isinstance(p.get("zone"), str):
            presence["zone"] = p["zone"][:40]
        if isinstance(p.get("moving"), bool):
            presence["moving"] = p["moving"]
        if presence:
            out["presence"] = presence
    if isinstance(obj.get("radar"), dict):
        r = obj["radar"]
        radar: Dict[str, Any] = {}
        for key in ("targets", "rssi_dbm"):
            try:
                val = float(r.get(key))
                if math.isfinite(val):
                    radar[key] = val
            except (TypeError, ValueError):
                pass
        if isinstance(r.get("moving"), bool):
            radar["moving"] = r["moving"]
        if radar:
            out["radar"] = radar
    return out


class SimulatedSensors:
    """带随机游走 + 日程事件的仿真传感器。"""

    TANK_LITRES = 5.0
    ZONES = ("客厅 · 沙发区域", "客厅 · 茶几旁", "卧室 · 床边", "厨房 · 操作台")

    def __init__(self, seed: int = 20240514) -> None:
        self._rng = np.random.default_rng(seed)
        self._last = time.monotonic()
        self.temperature = 23.2
        self.humidity = 47.0
        self.water = 78.0
        self.co = 1.9
        self.heart = 71.0
        self.present = True
        self.moving = True
        self.distance = 2.4
        self.zone = self.ZONES[0]
        self.since = time.monotonic() - 735
        self.next_toggle = time.monotonic() + self._rng.uniform(50, 120)
        self.next_cook = time.monotonic() + self._rng.uniform(40, 90)
        self.cook_until = 0.0

    def _ou(self, value: float, target: float, tau: float, sigma: float, dt: float) -> float:
        drift = (target - value) * min(1.0, dt / max(tau, 1e-3))
        return value + drift + float(self._rng.normal(0.0, sigma)) * math.sqrt(max(dt, 1e-3))

    def read(self) -> Dict[str, Any]:
        now = time.monotonic()
        dt = max(1e-3, min(5.0, now - self._last))
        self._last = now

        # 人体存在：状态机 + 停留时长
        if now >= self.next_toggle:
            self.present = not self.present
            self.since = now
            self.next_toggle = now + (
                self._rng.uniform(45, 150) if self.present else self._rng.uniform(20, 60)
            )
            if self.present:
                self.zone = str(self._rng.choice(self.ZONES))
        self.moving = bool(self.present and self._rng.random() > 0.12)

        temp_target = 23.0 + 0.9 * math.sin(now / 300.0)
        self.temperature = self._ou(self.temperature, temp_target, 45.0, 0.06, dt)
        hum_target = 50.0 - 0.8 * (self.temperature - 23.0) + 3.0 * math.sin(now / 420.0)
        self.humidity = self._ou(self.humidity, hum_target, 60.0, 0.35, dt)

        # 厨房烹饪事件：CO 短时抬升，用于验证阈值卡片
        if now >= self.next_cook:
            self.cook_until = now + self._rng.uniform(18, 35)
            self.next_cook = now + self._rng.uniform(90, 180)
        co_target = 6.5 if now < self.cook_until else 1.8
        self.co = max(0.2, self._ou(self.co, co_target, 12.0, 0.15, dt))

        # 水箱缓慢下降；低于 30% 自动补水（演示用）
        self.water -= dt * (0.25 / 60.0)
        if self.water < 30.0:
            self.water = 88.0
        self.water = float(np.clip(self.water, 0.0, 100.0))

        dist_target = 2.3 + 0.8 * math.sin(now / 80.0) if self.present else self.distance
        self.distance = float(np.clip(self._ou(self.distance, dist_target, 8.0, 0.05, dt), 0.8, 5.8))

        hr_target = (72.0 if self.present else 64.0) + 3.0 * math.sin(now / 25.0)
        self.heart = float(np.clip(self._ou(self.heart, hr_target, 6.0, 0.5, dt), 52.0, 110.0))

        return apply_derived({
            "temperature_c": round(self.temperature, 1),
            "humidity_pct": round(self.humidity, 1),
            "water_level_pct": round(self.water, 1),
            "water_tank_l": round(self.water / 100.0 * self.TANK_LITRES, 2),
            "co_ppm": round(self.co, 2),
            "heart_rate_bpm": round(self.heart),
            "presence": {
                "detected": self.present,
                "distance_m": round(self.distance, 2),
                "zone": self.zone,
                "duration_s": int(now - self.since) if self.present else 0,
                "moving": self.moving,
            },
            "radar": {
                "targets": 1 if self.present else 0,
                "moving": self.moving,
                "rssi_dbm": -57 if self.present else -74,
                "status": "ok",
            },
            "source": "simulator",
            "uptime_s": int(time.monotonic()),
        })


# --------------------------------------------------------------------- derive
def apply_derived(data: Dict[str, Any]) -> Dict[str, Any]:
    """按当前字段重算阈值标记、舒适度与限值（仿真/真实数据共用一套公式）。"""
    temp = float(data.get("temperature_c", 23.0))
    hum = float(data.get("humidity_pct", 50.0))
    co = float(data.get("co_ppm", 0.0))
    water = float(data.get("water_level_pct", 100.0))

    data["status"] = {
        "temperature": "ok" if 20.0 <= temp <= 26.0 else "warn",
        "humidity": "ok" if 40.0 <= hum <= 60.0 else "warn",
        "co": "ok" if co < 8.0 else "warn" if co < 15.0 else "danger",
        "water": "ok" if water > 30 else "warn" if water > 15 else "danger",
    }

    comfort = 100.0
    comfort -= max(0.0, abs(temp - 23.0) - 3.0) * 5.0
    comfort -= max(0.0, abs(hum - 50.0) - 10.0) * 1.5
    comfort -= max(0.0, co - 4.0) * 4.0
    data["comfort"] = int(max(35, min(99, round(comfort))))

    data["limits"] = {
        "co_warn_ppm": 8.0,
        "co_danger_ppm": 15.0,
        "water_low_pct": 30.0,
        "temp_comfort_c": [20.0, 26.0],
        "hum_comfort_pct": [40.0, 60.0],
    }
    return data


# --------------------------------------------------------------------- bridges
class SerialJsonSensors:
    """从串口逐行读取 JSON 的外部传感器桥。"""

    def __init__(self, port: str, baud: int = 115200) -> None:
        import serial  # pyserial

        self._ser = serial.Serial(port, baud, timeout=0.5)
        self._lock = threading.Lock()
        self._latest: Dict[str, Any] = {}
        self._ts = 0.0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="sensor-serial", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                raw = self._ser.readline()
            except Exception:
                break
            line = raw.decode("utf-8", "ignore").strip()
            if not line.startswith("{"):
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                data = _sanitize(obj)
                if data:
                    with self._lock:
                        self._latest = data
                        self._ts = time.time()

    def snapshot(self, max_age: float = 5.0) -> Optional[Dict[str, Any]]:
        with self._lock:
            if time.time() - self._ts > max_age:
                return None
            return dict(self._latest)

    def close(self) -> None:
        self._stop.set()
        try:
            self._ser.close()
        except Exception:
            pass


class JsonFileSensors:
    """从 JSON 文件读取外部数据（按 mtime 热加载，适配本机 AI 助手）。"""

    def __init__(self, path: str) -> None:
        self.path = path
        self._mtime = 0.0
        self._latest: Dict[str, Any] = {}
        self._ts = 0.0

    def snapshot(self, max_age: float = 5.0) -> Optional[Dict[str, Any]]:
        try:
            st = os.stat(self.path)
        except OSError:
            return None
        if st.st_mtime != self._mtime:
            self._mtime = st.st_mtime
            try:
                with open(self.path, "r", encoding="utf-8") as fh:
                    obj = json.load(fh)
                if isinstance(obj, dict):
                    self._latest = _sanitize(obj)
                    self._ts = time.time()
            except (OSError, json.JSONDecodeError):
                return None
        if time.time() - self._ts > max_age:
            return None
        return dict(self._latest)


class SensorHub:
    """仿真 + 外部桥接 + 真实硬件的合成读数。"""

    def __init__(
        self,
        serial_port: Optional[str] = None,
        serial_baud: int = 115200,
        json_file: Optional[str] = None,
        hardware: Optional["HardwareBundle"] = None,
    ) -> None:
        self._sim = SimulatedSensors()
        self._bridges = []
        self._hardware = hardware
        if serial_port:
            self._bridges.append(SerialJsonSensors(serial_port, serial_baud))
        if json_file:
            self._bridges.append(JsonFileSensors(json_file))

    @property
    def is_real(self) -> bool:
        """任意一路真实硬件正在出数。"""
        return bool(self._hardware is not None and self._hardware.active)

    def read(self) -> Dict[str, Any]:
        data = self._sim.read()
        merged = False
        if self._hardware is not None:
            self._hardware.apply(data)
            merged = data.get("source") == "hardware"
        for bridge in self._bridges:
            ext = bridge.snapshot()
            if not ext:
                continue
            merged = True
            for key, val in ext.items():
                if key in ("presence", "radar") and isinstance(val, dict):
                    data[key] = {**data.get(key, {}), **val}
                else:
                    data[key] = val
            data["source"] = "external+simulator"
        if merged:
            # 外部/真实值可能改变状态，重新计算阈值标记（公式只此一份）
            apply_derived(data)
        return data

    def describe(self) -> Dict[str, Any]:
        return {
            "simulated": not self.is_real,
            "bridges": [type(b).__name__ for b in self._bridges],
            "rate_hz": 1,
            "hardware": self._hardware.describe() if self._hardware is not None else None,
        }

    def close(self) -> None:
        """关闭桥接与硬件；任何一路出错都不影响退出（端口占用时也会走到这里）。"""
        for bridge in self._bridges:
            close = getattr(bridge, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:  # noqa: BLE001
                    pass
        if self._hardware is not None:
            try:
                self._hardware.close()
            except Exception:  # noqa: BLE001
                pass

