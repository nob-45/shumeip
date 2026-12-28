"""I2C 环境传感器：SHT40 温湿度 + ADS1115/MQ-7 一氧化碳。

接线（树莓派 40 针，3.3V 逻辑）
--------------------------------
* SHT40：VDD→3V3、GND→GND、SCL→GPIO3(SCL)、SDA→GPIO2(SDA)，地址 0x44。
* MQ-7 模拟输出 → ADS1115 `A0`（**必须分压**，ADS1115 输入上限 VDD=3.3V；
  MQ-7 的负载电压可达 5V。分压比用 ``--co-divider`` 指定，如 2.0 表示半压）。
  ADS1115：VDD→3V3、GND→GND、SCL/SDA 同上，地址 0x48（ADDR 悬空）。

树莓派 5 需要先启用 I2C 并重启（本机 ``config.txt`` 里目前是注释状态）::

    sudo raspi-config nonint do_i2c 0     # 或取消 #dtparam=i2c_arm=on 的注释

没有 smbus2 时::

    pip install smbus2
"""

from __future__ import annotations

import glob
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple

# SHT40 高精度测量命令（datasheet 4.5 节）；-45..125 °C / 0..100 %RH
SHT40_CMD_MEASURE_HIGH = 0xFD
SHT40_MEASURE_DELAY = 0.012          # 1.3 ms 最大转换时间，留够余量

# ADS1115 寄存器
ADS1115_REG_CONVERSION = 0x00
ADS1115_REG_CONFIG = 0x01
# PGA=0 (±6.144V) -> 187.5 µV/LSB；单端输入只用正半量程
ADS1115_LSB_VOLTS = 6.144 / 32768.0


def crc8_sensirion(data: bytes) -> int:
    """Sensirion CRC-8（poly 0x31, init 0xFF, 不反射、不异或输出）。"""
    crc = 0xFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = ((crc << 1) ^ 0x31) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc


def sht40_convert(raw_t: int, raw_rh: int) -> Tuple[float, float]:
    """把 16 位原始值换算成 (温度 °C, 相对湿度 %)，并夹到物理范围内。"""
    temp = -45.0 + 175.0 * raw_t / 65535.0
    rh = -6.0 + 125.0 * raw_rh / 65535.0
    return round(temp, 2), round(min(100.0, max(0.0, rh)), 2)


def mq7_ppm(vout: float, r0_kohm: float = 10.0, rl_kohm: float = 10.0,
            vc: float = 5.0) -> float:
    """MQ-7 电压 → CO ppm。

    传感器手册给出的对数拟合：``ppm = 99.042 * (Rs/R0)^-1.518``（CO 曲线）。
    ``Rs = (Vc / Vout - 1) * Rl``。``R0`` 需要在洁净空气中标定（默认 10 kΩ
    仅作占位，实测请用 ``--co-r0`` 覆盖）。
    """
    if vout <= 0.001:
        return 0.0
    ratio = (vc / vout - 1.0) * rl_kohm
    if ratio <= 0:
        return 0.0
    ppm = 99.042 * (ratio / max(r0_kohm, 0.1)) ** -1.518
    return round(min(1000.0, max(0.0, ppm)), 2)


class SHT40:
    """Sensirion SHT40/SHT41/SHT45（I2C，0x44）。"""

    def __init__(self, bus, address: int = 0x44) -> None:
        self.bus = bus
        self.address = int(address)

    def read(self) -> Tuple[float, float]:
        self.bus.write_byte(self.address, SHT40_CMD_MEASURE_HIGH)
        time.sleep(SHT40_MEASURE_DELAY)
        data = bytes(self.bus.read_i2c_block_data(self.address, 0, 6))
        if len(data) != 6:
            raise OSError(f"SHT40 只返回 {len(data)} 字节")
        if crc8_sensirion(data[0:2]) != data[2] or crc8_sensirion(data[3:5]) != data[5]:
            raise OSError("SHT40 CRC 校验失败（接线干扰/线太长）")
        return sht40_convert((data[0] << 8) | data[1], (data[3] << 8) | data[4])



class Ads1115:
    """ADS1115 16 位 ADC（I2C 0x48..0x4B），单端读取 AIN0..AIN3。"""

    def __init__(self, bus, address: int = 0x48, pga: int = 0,
                 data_rate: int = 4) -> None:
        self.bus = bus
        self.address = int(address)
        self.pga = max(0, min(5, int(pga)))
        self.data_rate = max(0, min(7, int(data_rate)))   # 4 = 128 SPS

    def _config_word(self, channel: int) -> int:
        mux = 0x04 | (int(channel) & 0x03)               # 100..111 = AINx-GND
        return (
            0x8000                     # OS=1：启动一次转换
            | (mux << 12)
            | (self.pga << 9)
            | 0x0100                   # MODE=1：单次转换
            | (self.data_rate << 5)
            | 0x0003                   # COMP_QUE=11：关闭比较器
        )

    def read_volts(self, channel: int = 0) -> float:
        word = self._config_word(channel)
        self.bus.write_i2c_block_data(
            self.address, ADS1115_REG_CONFIG, [(word >> 8) & 0xFF, word & 0xFF]
        )
        # 128 SPS ≈ 7.8 ms；等 12 ms 再读，避免读到上一次转换结果
        time.sleep(0.012)
        data = self.bus.read_i2c_block_data(self.address, ADS1115_REG_CONVERSION, 2)
        raw = (data[0] << 8) | data[1]
        if raw & 0x8000:                                  # 补码 → 有符号
            raw -= 0x10000
        return raw * ADS1115_LSB_VOLTS


class EnvReader(threading.Thread):
    """1 Hz 采样温湿度 / CO；I2C 不可用时把原因写进 ``describe()``。"""

    def __init__(
        self,
        i2c_bus: Optional[int] = None,
        sht40_addr: int = 0x44,
        co_driver: str = "auto",
        ads_addr: Optional[int] = None,
        co_channel: int = 0,
        co_r0_kohm: float = 10.0,
        co_rl_kohm: float = 10.0,
        co_vc: float = 5.0,
        co_divider: float = 1.0,
        stale_after: float = 6.0,
        logger: Callable[[str], None] = print,
    ) -> None:
        super().__init__(name="env-reader", daemon=True)
        self.i2c_bus = i2c_bus
        self.sht40_addr = int(sht40_addr)
        self.co_driver = (co_driver or "auto").lower()
        self.ads_addr = ads_addr
        self.co_channel = int(co_channel)
        self.co_r0_kohm = float(co_r0_kohm)
        self.co_rl_kohm = float(co_rl_kohm)
        self.co_vc = float(co_vc)
        self.co_divider = max(0.1, float(co_divider))
        self.stale_after = max(1.0, float(stale_after))
        self.log = logger

        self.error = ""
        self.bus_id: Optional[int] = None
        self.sht_ok = False
        self.co_ok = False
        self._latest: Dict[str, float] = {}
        self._ts = 0.0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._sht: Optional[SHT40] = None
        self._ads: Optional[Ads1115] = None
        self._bus = None
        self._last_log = 0.0

    # ------------------------------------------------------------------ api
    def snapshot(self) -> Optional[Dict[str, float]]:
        with self._lock:
            if not self._latest or time.monotonic() - self._ts > self.stale_after:
                return None
            return dict(self._latest)

    def describe(self) -> Dict[str, object]:
        return {
            "kind": "i2c",
            "bus": self.bus_id,
            "sht40": self.sht_ok,
            "sht40_addr": hex(self.sht40_addr),
            "co": self.co_ok,
            "co_driver": "ads1115" if self.co_ok else self.co_driver,
            "error": self.error,
        }

    def close(self) -> None:
        self._stop.set()
        self.join(timeout=2.0)
        try:
            if self._bus is not None:
                self._bus.close()
        except Exception:  # noqa: BLE001
            pass
        self._bus = None

    # ------------------------------------------------------------------- run
    def _candidate_buses(self) -> List[int]:
        if self.i2c_bus is not None:
            return [int(self.i2c_bus)]
        out: List[int] = []
        for path in glob.glob("/dev/i2c-*"):
            try:
                out.append(int(path.rsplit("-", 1)[1]))
            except (IndexError, ValueError):
                continue
        return sorted(out)

    def _connect(self) -> bool:
        """扫描 I2C 总线，找到 SHT40 或 ADS1115 就锁定该总线。"""
        try:
            from smbus2 import SMBus
        except ImportError:
            self.error = "未安装 smbus2（pip install smbus2）"
            return False

        buses = self._candidate_buses()
        if not buses:
            self.error = "没有 /dev/i2c-* 设备"
            return False

        problems: List[str] = []
        want_sht = True
        want_co = self.co_driver != "none"
        for bus_id in buses:
            bus = None
            try:
                bus = SMBus(bus_id)
            except Exception as exc:  # noqa: BLE001 - 总线不存在/无权限
                problems.append(f"i2c-{bus_id}: {exc}")
                continue

            sht = SHT40(bus, self.sht40_addr) if want_sht else None
            sht_warm: Optional[Tuple[float, float]] = None
            if sht is not None:
                try:
                    sht_warm = sht.read()
                except Exception as exc:  # noqa: BLE001
                    problems.append(f"i2c-{bus_id} 0x{self.sht40_addr:02x}: {exc}")
                    sht = None

            ads = None
            if want_co:
                addrs = [self.ads_addr] if self.ads_addr else [0x48, 0x49, 0x4A, 0x4B]
                for addr in addrs:
                    candidate = Ads1115(bus, int(addr))
                    try:
                        candidate.read_volts(self.co_channel)
                    except Exception:  # noqa: BLE001
                        continue
                    ads = candidate
                    break
                if ads is None and self.co_driver in ("ads1115", "auto"):
                    problems.append(f"i2c-{bus_id}: 未发现 ADS1115")

            if sht is None and ads is None:
                try:
                    bus.close()
                except Exception:  # noqa: BLE001
                    pass
                continue

            self._bus, self._sht, self._ads = bus, sht, ads
            self.bus_id = bus_id
            self.sht_ok = sht is not None
            self.co_ok = ads is not None
            self.error = ""
            if sht_warm is not None:
                with self._lock:
                    self._latest["temperature_c"], self._latest["humidity_pct"] = sht_warm
                    self._ts = time.monotonic()
            found = []
            if sht is not None:
                found.append(f"SHT40@0x{self.sht40_addr:02x}={sht_warm[0]:.1f}°C/{sht_warm[1]:.0f}%")
            if ads is not None:
                found.append(f"ADS1115@0x{ads.address:02x}")
            self.log(f"[env] i2c-{bus_id}: " + "，".join(found))
            return True

        self.error = "未发现 SHT40/ADS1115（" + "；".join(problems[:4]) + "）"
        return False

    def run(self) -> None:
        fails = 0
        while not self._stop.is_set():
            if self._bus is None:
                if not self._connect():
                    now = time.monotonic()
                    if now - self._last_log > 300.0:
                        self.log(
                            f"[env] {self.error}"
                            "（可选通道，5 分钟内继续重试；接上后自动恢复，先用仿真值）"
                        )
                        self._last_log = now
                    self._stop.wait(5.0)
                    continue
            ok = False
            if self._sht is not None:
                try:
                    temp, hum = self._sht.read()
                    with self._lock:
                        self._latest["temperature_c"] = temp
                        self._latest["humidity_pct"] = hum
                    ok = True
                    self.sht_ok = True
                except Exception as exc:  # noqa: BLE001
                    self.sht_ok = False
                    self.error = f"SHT40: {exc}"
                    fails += 1
            if self._ads is not None:
                try:
                    volts = self._ads.read_volts(self.co_channel) * self.co_divider
                    ratio = 0.0 if volts <= 0.001 else (self.co_vc / volts - 1.0)
                    ppm = mq7_ppm(volts, self.co_r0_kohm, self.co_rl_kohm, self.co_vc)
                    with self._lock:
                        self._latest["co_voltage_v"] = round(volts, 4)
                        self._latest["co_ratio"] = round(ratio, 3)
                        self._latest["co_ppm"] = ppm
                    ok = True
                    self.co_ok = True
                except Exception as exc:  # noqa: BLE001
                    self.co_ok = False
                    self.error = f"ADS1115: {exc}"
                    fails += 1
            if ok:
                fails = 0
                with self._lock:
                    self._ts = time.monotonic()
            elif fails >= 10:
                self.log(f"[env] 连续失败 {fails} 次（{self.error}），重新扫描总线")
                try:
                    if self._bus is not None:
                        self._bus.close()
                except Exception:  # noqa: BLE001
                    pass
                self._bus = self._sht = self._ads = None
                self.sht_ok = self.co_ok = False
                fails = 0
            self._stop.wait(1.0)
