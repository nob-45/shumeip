"""把四路真实硬件汇总成一个“传感器读数”，缺哪路补哪路仿真值。

合并策略
--------
1. 先拿 ``SimulatedSensors`` 的完整读数当底稿（保证前端永远有完整字段）；
2. 每一路硬件只要有**新鲜**数据（默认 3–6 秒内）就覆盖对应字段；
3. 把覆盖了哪些字段、哪些还是仿真写进 ``source`` / ``simulated_fields``；
4. 阈值与舒适度由 ``SensorHub`` 统一重算，避免两套公式打架。

没有任何硬件在线时，行为与原来完全一致（``source=simulator``），
前端底部横幅也会照常显示“演示版”。
"""

from __future__ import annotations

import time
from typing import Any, Callable, Dict, List, Optional

from .env import EnvReader
from .radar import Ld2410Reader
from .water import A02YYUWReader


class HardwareError(RuntimeError):
    """``--no-sim-fallback`` 下没有任何硬件可用。"""


#: 没有心率硬件：心率始终是仿真值（UI 标注“参考值，不用于医疗诊断”）
ALWAYS_SIMULATED = ("heart_rate_bpm",)


def zone_for(distance_m: float) -> str:
    """按距离粗分区域（雷达只给距离，不给方位）。"""
    if distance_m <= 0:
        return "客厅"
    if distance_m <= 1.2:
        return "客厅 · 茶几旁"
    if distance_m <= 2.5:
        return "客厅 · 沙发区域"
    if distance_m <= 3.5:
        return "厨房 · 操作台"
    return "阳台 · 走廊"


class HardwareBundle:
    """持有三个 reader 线程，并把它们的快照合并进传感器 JSON。"""

    def __init__(self, cfg: Any, logger: Callable[[str], None] = print,
                 start: bool = True) -> None:
        self.log = logger
        self.radar: Optional[Ld2410Reader] = None
        self.env: Optional[EnvReader] = None
        self.water: Optional[A02YYUWReader] = None
        self._since = time.monotonic()
        self._present = False
        self._closed = False

        if getattr(cfg, "enable_radar", True):
            self.radar = Ld2410Reader(
                port=cfg.radar_port, baud=cfg.radar_baud, logger=logger
            )
        if getattr(cfg, "enable_env", True):
            self.env = EnvReader(
                i2c_bus=cfg.i2c_bus or None,
                sht40_addr=cfg.sht40_addr,
                co_driver=cfg.co_driver,
                ads_addr=cfg.ads_addr,
                co_channel=cfg.co_channel,
                co_r0_kohm=cfg.co_r0,
                co_rl_kohm=cfg.co_rl,
                co_vc=cfg.co_vc,
                co_divider=cfg.co_divider,
                logger=logger,
            )
        if getattr(cfg, "enable_water", True):
            self.water = A02YYUWReader(
                port=cfg.water_port,
                baud=cfg.water_baud,
                tank_depth_cm=cfg.tank_depth_cm,
                offset_cm=cfg.water_offset_cm,
                tank_litres=cfg.tank_litres,
                logger=logger,
            )
        if start:
            self.start()

    # ------------------------------------------------------------- lifecycle
    def start(self) -> None:
        for reader in (self.radar, self.env, self.water):
            if reader is not None:
                reader.start()

    def close(self) -> None:
        """幂等关闭各 reader；单路出错只记日志，不拖垮退出流程。"""
        if self._closed:
            return
        self._closed = True
        for name, reader in (("radar", self.radar), ("env", self.env),
                             ("water", self.water)):
            if reader is None:
                continue
            try:
                reader.close()
            except Exception as exc:  # noqa: BLE001
                self.log(
                    f"[hardware] 关闭 {name} 时出错（已忽略）：{type(exc).__name__}: {exc}"
                )

    def wait_first(self, timeout: float = 2.0) -> bool:
        """等到任意一路出数（或超时），用于启动日志与 ``--no-sim-fallback``。"""
        deadline = time.monotonic() + max(0.0, float(timeout))
        while time.monotonic() < deadline:
            if self.active:
                return True
            time.sleep(0.1)
        return self.active

    # ------------------------------------------------------------------ state
    @property
    def active(self) -> bool:
        """任意一路正在产出新鲜数据。"""
        if self.radar is not None and self.radar.snapshot() is not None:
            return True
        if self.env is not None and self.env.snapshot() is not None:
            return True
        if self.water is not None and self.water.snapshot() is not None:
            return True
        return False


    # ------------------------------------------------------------------ merge
    def apply(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """把新鲜的真实读数覆盖到 ``data``（就地修改并返回）。"""
        changed: List[str] = []
        simulated: List[str] = list(ALWAYS_SIMULATED)

        radar = self.radar.snapshot() if self.radar is not None else None
        if radar is None:
            simulated.append("presence")
        else:
            state = int(radar.get("state", 0) or 0)
            detected = state != 0
            dist_cm = int(radar.get("distance_cm", 0) or 0)
            if detected and dist_cm <= 0:
                dist_cm = int(
                    radar.get("moving_distance_cm") or radar.get("stationary_distance_cm") or 0
                )
            distance_m = round(dist_cm / 100.0, 2)
            now = time.monotonic()
            if detected != self._present:
                self._present = detected
                self._since = now
            moving = state in (1, 3)
            data["presence"] = {
                "detected": detected,
                "distance_m": distance_m if detected else 0.0,
                "zone": zone_for(distance_m if detected else 0.0),
                "duration_s": int(now - self._since) if detected else 0,
                "moving": moving,
                "sensor": "ld2410b",
            }
            data["radar"] = {
                "targets": 1 if detected else 0,
                "moving": moving,
                "energy": max(
                    int(radar.get("moving_energy", 0) or 0),
                    int(radar.get("stationary_energy", 0) or 0),
                ),
                "state": radar.get("state_name"),
                "model": "ld2410b",
                "status": "ok",
            }
            changed.append("presence")

        env = self.env.snapshot() if self.env is not None else None
        if env:
            if "temperature_c" in env:
                data["temperature_c"] = float(env["temperature_c"])
                changed.append("temperature_c")
            else:
                simulated.append("temperature_c")
            if "humidity_pct" in env:
                data["humidity_pct"] = float(env["humidity_pct"])
                changed.append("humidity_pct")
            else:
                simulated.append("humidity_pct")
            if "co_ppm" in env:
                data["co_ppm"] = float(env["co_ppm"])
                data["co_voltage_v"] = float(env.get("co_voltage_v", 0.0))
                data["co_ratio"] = float(env.get("co_ratio", 0.0))
                changed.append("co_ppm")
            else:
                simulated.append("co_ppm")
        else:
            simulated.extend(["temperature_c", "humidity_pct", "co_ppm"])

        water = self.water.snapshot() if self.water is not None else None
        if water:
            data["water_level_pct"] = float(water["water_level_pct"])
            data["water_tank_l"] = float(water["water_tank_l"])
            data["water_distance_cm"] = float(water["distance_cm"])
            changed.append("water_level_pct")
        else:
            simulated.append("water_level_pct")

        data["source"] = "hardware" if changed else "simulator"
        #: 无论是否有真实数据都列出“哪些字段仍是仿真”，前端据此逐项标注
        data["simulated_fields"] = simulated
        data["hardware"] = self.describe()
        return data

    # ----------------------------------------------------------------- report
    def describe(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "active": self.active,
            "missing": self.missing(),
        }
        if self.radar is not None:
            out["radar"] = self.radar.describe()
        if self.env is not None:
            out["env"] = self.env.describe()
        if self.water is not None:
            out["water"] = self.water.describe()
        return out

    def missing(self) -> List[Dict[str, str]]:
        """列出没有出数的通道及原因（用于 /health 与启动日志）。"""
        out: List[Dict[str, str]] = []
        checks = (
            ("radar", self.radar, "LD2410B"),
            ("env", self.env, "SHT40/ADS1115"),
            ("water", self.water, "A02YYUW"),
        )
        for name, reader, label in checks:
            if reader is None:
                out.append({"channel": name, "device": label, "error": "已禁用（命令行参数）"})
                continue
            if reader.snapshot() is not None:
                continue
            out.append(
                {
                    "channel": name,
                    "device": label,
                    "error": getattr(reader, "error", "") or "等待第一帧…",
                }
            )
        return out

    def summary(self) -> str:
        parts = []
        if self.radar is not None:
            parts.append(f"雷达 {self.radar.port}@{self.radar.baud}")
        if self.env is not None:
            parts.append("I2C 温湿度/CO")
        if self.water is not None:
            parts.append(f"水位 {self.water.port}@{self.water.baud}")
        return " · ".join(parts) if parts else "（全部禁用）"
