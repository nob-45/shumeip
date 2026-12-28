"""Sensor sampling -- deliberately in its own OS process.

The requirement is that sensor monitoring can never be stalled by the LLM or
the speech engine.  A separate process gives that for free: its 1 Hz loop keeps
running while the main process loads a model, synthesises speech or blocks on
Ollama.

Supported sources
-----------------
``sim``   deterministic/random data (default when no DHT11 is detected):
          ``--sim-script "t=35,h=80@s=0;t=22,h=45@s=10"``
``dht11`` real sensor: ``adafruit_dht`` -> ``Adafruit_DHT`` -> built-in
          RPi.GPIO bit-banged DHT11/DHT22 driver
``file``  read ``temperature,humidity`` lines from a file (easy to drive from
          another program, e.g. an external sensor bridge)
"""

from __future__ import annotations

import os
import queue
import random
import time
from dataclasses import dataclass, field
from typing import Any

from .config import Config


@dataclass
class Reading:
    """One sample of the environment."""

    seq: int
    t_rel: float
    ts: float
    temperature: float | None
    humidity: float | None
    source: str
    ok: bool = True
    error: str = ""
    rules: list[str] = field(default_factory=list)
    # digital sensors (GPIO / UART); None means "not provided by this source"
    air_bad: bool | None = None
    water_full: bool | None = None
    presence: bool | None = None
    distance_cm: float | None = None
    moving_energy: int | None = None
    stationary_energy: int | None = None
    uart_ok: bool | None = None
    uart_frames: int | None = None
    uart_bytes: int | None = None
    uart_bad_frames: int | None = None

    def as_dict(self) -> dict[str, Any]:
        out = {"seq": self.seq, "t_rel": round(self.t_rel, 1), "ts": round(self.ts, 3),
               "temperature": (None if self.temperature is None
                               else round(self.temperature, 1)),
               "humidity": (None if self.humidity is None else round(self.humidity, 1)),
               "source": self.source, "ok": self.ok, "abnormal": bool(self.rules)}
        if self.error:
            out["error"] = self.error
        if self.rules:
            out["rules"] = self.rules
        for key in ("air_bad", "water_full", "presence", "distance_cm",
                    "moving_energy", "stationary_energy", "uart_ok",
                    "uart_frames", "uart_bytes", "uart_bad_frames"):
            value = getattr(self, key)
            if value is not None:
                out[key] = value
        return out


def evaluate_rules(cfg: Config, temperature: float | None,
                   humidity: float | None) -> list[str]:
    """Stateless threshold check (used for logging and for the alarm logic)."""
    rules: list[str] = []
    if temperature is not None:
        if temperature >= cfg.temp_high:
            rules.append("temperature_high")
        elif temperature <= cfg.temp_low:
            rules.append("temperature_low")
    if humidity is not None:
        if humidity >= cfg.hum_high:
            rules.append("humidity_high")
        elif humidity <= cfg.hum_low:
            rules.append("humidity_low")
    return rules


class SimReader:
    """Scripted / random sensor stand-in."""

    PRESETS = {
        "normal": (24.0, 48.0),
        "hot": (35.0, 85.0),
        "cold": (2.0, 30.0),
        "wet": (26.0, 92.0),
        "dry": (30.0, 12.0),
    }

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.rng = random.Random(cfg.sim_seed)
        self.t0 = time.time()
        self.segments = self._parse(cfg.sim_script) if cfg.sim_script else []
        self.cycle = (not self.segments) and cfg.sim_profile == "cycle"
        self.steady = (cfg.sim_profile if cfg.sim_profile in self.PRESETS
                       else "normal")

    @staticmethod
    def _parse(script: str) -> list[tuple[float, float | None, float | None]]:
        """``"t=40,h=85@s=0;t=24,h=48@s=12"`` -> [(0.0, 40, 85), (12.0, 24, 48)].

        ``@`` and ``,`` are interchangeable separators, and a bare number is
        taken as the segment's start time (``"40,85@0"`` works as well).
        """
        out = []
        for part in script.split(";"):
            part = part.strip()
            if not part:
                continue
            when, t, h = 0.0, None, None
            for token in part.replace("@", ",").split(","):
                token = token.strip()
                if not token:
                    continue
                key, sep, val = token.partition("=")
                if not sep:                       # bare value -> start time
                    try:
                        when = float(token)
                    except ValueError:            # pragma: no cover
                        pass
                    continue
                key, val = key.strip().lower(), val.strip()
                try:
                    if key in ("s", "at", "t_at"):
                        when = float(val)
                    elif key in ("t", "temp", "temperature"):
                        t = float(val)
                    elif key in ("h", "hum", "humidity"):
                        h = float(val)
                except ValueError:                # pragma: no cover
                    pass
            out.append((when, t, h))
        out.sort(key=lambda item: item[0])
        return out

    def read(self) -> tuple[float, float]:
        rel = time.time() - self.t0
        if self.segments:
            base = self.segments[0]
            for seg in self.segments:
                if seg[0] <= rel:
                    base = seg
                else:
                    break
            t = base[1] if base[1] is not None else 24.0
            h = base[2] if base[2] is not None else 48.0
        elif self.cycle:
            t, h = (self.PRESETS["hot"] if int(rel // 10) % 2 == 0
                    else self.PRESETS["normal"])
        else:
            t, h = self.PRESETS[self.steady]
        if self.cfg.sim_jitter:
            t += self.rng.uniform(-self.cfg.sim_jitter, self.cfg.sim_jitter)
            h += self.rng.uniform(-self.cfg.sim_jitter, self.cfg.sim_jitter)
        return round(t, 1), round(h, 1)


class FileReader:
    """Read the newest ``temperature,humidity`` line of a file."""

    def __init__(self, path: str) -> None:
        self.path = path

    def read(self) -> tuple[float, float]:
        with open(self.path, "r", encoding="utf-8") as fh:
            lines = [ln.strip() for ln in fh if ln.strip()]
        if not lines:                                         # pragma: no cover
            raise RuntimeError(f"{self.path} is empty")
        last = lines[-1].replace(";", ",").split(",")
        values = [float(x) for x in last if x.strip() != ""]
        if len(values) < 2:                                   # pragma: no cover
            raise RuntimeError(f"need 'temperature,humidity' in {self.path}")
        return values[0], values[1]


class DHT11Reader:
    """Real DHT11/DHT22 on a GPIO pin (adafruit libs, else a bit-banged driver)."""

    def __init__(self, cfg: Config) -> None:
        self.pin = cfg.dht_pin
        self.model = cfg.dht_model.upper()
        self.backend = ""
        self._lib = None
        try:                                                   # pragma: no cover
            import adafruit_dht
            import board
            pin = getattr(board, f"D{self.pin}")
            self._lib = adafruit_dht.DHT11(pin) if self.model == "DHT11" \
                else adafruit_dht.DHT22(pin)
            self.backend = "adafruit_dht"
            return
        except Exception:                                      # noqa: BLE001
            pass
        try:                                                   # pragma: no cover
            import Adafruit_DHT
            self._lib = Adafruit_DHT
            self.backend = "Adafruit_DHT"
            return
        except Exception:                                      # noqa: BLE001
            pass
        try:                                                   # pragma: no cover
            import RPi.GPIO as GPIO
            GPIO.setmode(GPIO.BCM)
            GPIO.setwarnings(False)
            self._lib = GPIO
            self.backend = "rpi-gpio-bitbang"
        except Exception as exc:                               # noqa: BLE001
            raise RuntimeError(f"no DHT driver available: {exc}") from exc

    def read(self) -> tuple[float, float]:                     # pragma: no cover
        if self.backend == "adafruit_dht":
            for _ in range(3):
                try:
                    t = self._lib.temperature
                    h = self._lib.humidity
                    if t is not None and h is not None:
                        return float(t), float(h)
                except RuntimeError:                            # sensor glitch
                    pass
                time.sleep(0.3)
            raise RuntimeError("DHT read failed (no data)")
        if self.backend == "Adafruit_DHT":
            sensor = (self._lib.DHT11 if self.model == "DHT11" else self._lib.DHT22)
            h, t = self._lib.read_retry(sensor, self.pin)
            if t is None or h is None:
                raise RuntimeError("DHT read failed (timeout)")
            return float(t), float(h)
        return self._bitbang()

    # classic DHT11/DHT22 timing loop -------------------------------
    def _bitbang(self) -> tuple[float, float]:                 # pragma: no cover
        GPIO = self._lib
        pin = self.pin
        GPIO.setup(pin, GPIO.OUT)
        GPIO.output(pin, GPIO.LOW)
        time.sleep(0.018 if self.model == "DHT11" else 0.001)
        GPIO.output(pin, GPIO.HIGH)
        time.sleep(0.00003)
        GPIO.setup(pin, GPIO.IN, pull_up_down=GPIO.PUD_UP)

        def wait_level(level: int, timeout: float) -> float:
            t0 = time.perf_counter()
            while GPIO.input(pin) == level:
                if time.perf_counter() - t0 > timeout:
                    raise RuntimeError("DHT timeout (no sensor on the pin?)")
            return time.perf_counter() - t0

        wait_level(1, 0.001)          # sensor pulls the line low
        wait_level(0, 0.001)          # 80 us high
        wait_level(1, 0.001)          # 80 us low, then 40 data bits
        data = []
        # The sensor releases the bus after the 40th bit, so there is no
        # trailing falling edge to measure that last high pulse.  Read the
        # first 39 bits normally, then try both possible last bits and keep
        # the candidate whose checksum validates.
        for _ in range(39):
            wait_level(0, 0.0005)     # 50 us low -> wait until the line rises
            high_us = wait_level(1, 0.0005) * 1e6   # high pulse: 26-28 or 70 us
            data.append(1 if high_us > 40 else 0)
        values = None
        for last in (0, 1):
            bits = data + [last]
            candidate = [int("".join(str(b) for b in bits[i * 8:(i + 1) * 8]), 2)
                         for i in range(5)]
            if (sum(candidate[:4]) & 0xFF) == candidate[4]:
                values = candidate
                break
        if values is None:
            raise RuntimeError("DHT checksum mismatch")
        if self.model == "DHT22":
            hum = ((values[0] << 8) + values[1]) / 10.0
            temp = (((values[2] & 0x7F) << 8) + values[3]) / 10.0
            temp = -temp if values[2] & 0x80 else temp
        else:
            hum, temp = float(values[0]), float(values[2])
        return round(temp, 1), round(hum, 1)


# --------------------------------------------------------------------------
# the sensor process
# --------------------------------------------------------------------------
def _put_latest(q, item: Reading) -> None:
    """Never block the sensor loop: drop the oldest sample if the reader lags."""
    try:
        q.put_nowait(item)
        return
    except queue.Full:
        pass
    try:
        q.get_nowait()                                        # discard the oldest
    except queue.Empty:                                       # pragma: no cover
        pass
    try:
        q.put_nowait(item)
    except queue.Full:                                        # pragma: no cover
        pass


def build_source(cfg: Config, q):
    """Pick a sensor source; report the choice through the queue."""
    if cfg.sensor == "file":
        reader = FileReader(cfg.sensor_file)
        return reader, "file", ""
    if cfg.sensor == "dht11":
        try:
            return DHT11Reader(cfg), "dht11", ""
        except Exception as exc:                              # noqa: BLE001
            return SimReader(cfg), "sim", f"dht11 不可用({exc}) -> 回退模拟"
    if cfg.sensor == "sim":
        return SimReader(cfg), "sim", ""
    # auto: prefer real hardware, fall back to the simulator
    try:
        reader = DHT11Reader(cfg)
        return reader, "dht11", ""
    except Exception as exc:                                  # noqa: BLE001
        return SimReader(cfg), "sim", f"未检测到 DHT11({exc}) -> 使用模拟数据"


def probe_dht11(cfg: Config, attempts: int = 2, delay: float = 1.0) -> tuple[bool, str]:
    """Take one real DHT sample at startup: ``(ok, detail)``.

    Constructing :class:`DHT11Reader` succeeds on any Pi with RPi.GPIO even when
    nothing is wired to the pin, so ``--sensor auto`` used to pick it and then
    fail once a second forever.  One (or two, DHT11 needs ~1 s between reads)
    real read is the only reliable "is it there?" test; it returns quickly
    because the bit-banged driver gives up after ~1 ms per pulse.

    ``detail`` is human-readable and ends up in the log (``sensor_autodetect``).
    """
    try:
        reader = DHT11Reader(cfg)
    except Exception as exc:                                  # noqa: BLE001
        return False, f"驱动不可用：{exc}"
    last = "无读数"
    tries = max(1, int(attempts))
    try:
        for index in range(tries):
            if index:
                time.sleep(max(0.0, float(delay)))
            try:
                if getattr(reader, "backend", "") == "Adafruit_DHT":
                    # ``read_retry`` would block for ~30 s; a single attempt is
                    # enough to tell "no sensor" from "sensor present".
                    sensor = (reader._lib.DHT11 if reader.model == "DHT11"
                              else reader._lib.DHT22)
                    hum, temp = reader._lib.read(sensor, reader.pin)
                    if temp is None or hum is None:
                        raise RuntimeError("DHT 无响应")
                else:
                    temp, hum = reader.read()
                return True, f"{float(temp):.1f}°C / {float(hum):.1f}%"
            except Exception as exc:                          # noqa: BLE001
                last = str(exc) or type(exc).__name__
        return False, last
    finally:
        closer = getattr(reader, "close", None)
        if callable(closer):
            try:
                closer()
            except Exception:                                # noqa: BLE001
                pass


def sensor_main(cfg: Config, out_q, stop_ev, ctrl_q=None) -> None:  # pragma: no cover
    """Process entry point: sample forever, publish through ``out_q``.

    ``ctrl_q`` accepts ``(temperature, humidity, count)`` tuples to inject
    readings, which makes it possible to test the alarm path even on a real
    sensor installation (``app.py`` wires the ``/temp`` command to it).
    """
    if cfg.sensor_nice > 0:
        try:
            os.nice(cfg.sensor_nice)
        except OSError:
            pass
    reader, source, note = build_source(cfg, out_q)
    _put_latest(out_q, Reading(seq=0, t_rel=0.0, ts=time.time(), temperature=None,
                               humidity=None, source=source,
                               error=note or f"source={source}"))
    t0 = time.time()
    seq = 0
    fails = 0
    retry_at = 0.0
    injected: tuple[float, float, int] | None = None
    while not stop_ev.is_set():
        if ctrl_q is not None:                                # pick up injections
            while True:
                try:
                    temp, hum, count = ctrl_q.get_nowait()
                except Exception:                             # noqa: BLE001
                    break
                injected = (float(temp), float(hum), int(count))
                seq -= 1
        # A missing DHT would otherwise fail (and log) once per second forever.
        # After a few consecutive failures, back off to a slow retry; the queue
        # stays quiet in between, and /temp injections above still work.
        if injected is None and retry_at:
            now = time.time()
            if now < retry_at:
                stop_ev.wait(min(1.0, max(0.05, retry_at - now)))
                continue
            retry_at = 0.0
        started = time.time()
        seq += 1
        if injected is not None:
            temp, hum, left = injected
            injected = (temp, hum, left - 1) if left > 1 else None
            reading = Reading(seq=seq, t_rel=time.time() - t0, ts=time.time(),
                              temperature=temp, humidity=hum, source="inject",
                              rules=evaluate_rules(cfg, temp, hum))
        else:
            try:
                temp, hum = reader.read()
                fails = 0
                retry_at = 0.0
                reading = Reading(seq=seq, t_rel=time.time() - t0, ts=time.time(),
                                  temperature=temp, humidity=hum, source=source,
                                  rules=evaluate_rules(cfg, temp, hum))
            except Exception as exc:                          # noqa: BLE001
                fails += 1
                reading = Reading(seq=seq, t_rel=time.time() - t0, ts=time.time(),
                                  temperature=None, humidity=None, source=source,
                                  ok=False, error=f"{exc} (连续失败 {fails})")
                retry_after = max(0, int(cfg.sensor_retry_after))
                if retry_after and fails >= retry_after:
                    retry_at = time.time() + max(1.0, float(
                        cfg.sensor_retry_interval))
        _put_latest(out_q, reading)
        delay = cfg.sensor_interval - (time.time() - started)
        if delay > 0:
            stop_ev.wait(delay)
    if hasattr(reader, "close"):                              # pragma: no cover
        try:
            reader.close()
        except Exception:                                     # noqa: BLE001
            pass
