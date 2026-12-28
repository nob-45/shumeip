"""Digital sensors: GPIO22/23/17 plus the LD2410B UART.

Only digital inputs are used here -- no ADS1115, I2C or analog values.

* GPIO22  air quality DO   (idle high, active low  -> air_bad)
* GPIO23  water level DO   (idle high, active low  -> water_full)
* GPIO17  LD2410B OUT      (idle low,  active high -> presence)
* UART    LD2410B TX/RX via /dev/serial0 at 256000 baud

The GPIO pins are polled in a **separate process** (like the old DHT reader),
so a slow UART never blocks alarms, TTS or the wake listener.  A new Reading
is published when a pin changes, plus a 1 s heartbeat so the log still proves
the sampler is alive.
"""

from __future__ import annotations

import os
import time

from .config import Config
from .sensors import Reading

# LD2410B protocol (HLK-LD2410 serial protocol):
#
#   target-data frame : F4 F3 F2 F1 | len(2, LE) | data(n) | F8 F7 F6 F5
#   command frame     : FD FC FB FA | len(2, LE) | command(2) + data | 04 03 02 01
#
# The data frame is *not* an 0xAA-prefixed frame.  The first payload byte is
# the target state (0=none, 1=moving, 2=stationary, 3=moving+stationary).
LD_DATA_HEADER = b"\xf4\xf3\xf2\xf1"
LD_DATA_TAIL = b"\xf8\xf7\xf6\xf5"
LD_CMD_HEADER = b"\xfd\xfc\xfb\xfa"
LD_CMD_TAIL = b"\x04\x03\x02\x01"

# kept as aliases for older imports/tests
LD_HEADER = LD_CMD_HEADER
LD_TAIL = LD_CMD_TAIL


class LD2410Parser:
    """Incremental parser for LD2410B target-data frames.

    The parser deliberately looks only for the official ``F4 F3 F2 F1`` data
    header and validates ``F8 F7 F6 F5`` at the end.  It also keeps byte/frame
    counters so a wrong baud rate or a floating RX pin is visible instead of
    looking like a valid "no target" reading.
    """

    def __init__(self) -> None:
        self.buf = bytearray()
        self.frames = 0
        self.bad_frames = 0
        self.bytes = 0
        self.last: dict | None = None
        self.last_ts = 0.0

    def feed(self, data: bytes) -> dict | None:
        self.bytes += len(data)
        self.buf.extend(data)
        latest = None
        while True:
            start = self.buf.find(LD_DATA_HEADER)
            if start < 0:
                del self.buf[:-3]                 # keep a possible partial header
                break
            if start:
                del self.buf[:start]
            if len(self.buf) < 10:
                break
            length = int.from_bytes(self.buf[4:6], "little")
            total = 4 + 2 + length + 4
            if length < 9 or length > 2048:
                # Not a plausible data frame.  Drop one byte and resync rather
                # than waiting forever for an impossible length.
                del self.buf[0]
                self.bad_frames += 1
                continue
            if len(self.buf) < total:
                break
            frame = bytes(self.buf[:total])
            if not frame.endswith(LD_DATA_TAIL):
                del self.buf[0]
                self.bad_frames += 1
                continue
            del self.buf[:total]
            payload = frame[6:6 + length]
            info = self._parse_payload(payload)
            if info is not None:
                self.frames += 1
                self.last = info
                self.last_ts = time.time()
                latest = info
            else:
                self.bad_frames += 1
        return latest

    @staticmethod
    def _parse_payload(payload: bytes) -> dict | None:
        """Parse a target-data payload.

        This firmware's engineering/13-byte payload starts with the fixed
        prefix ``02 AA`` followed by::

            state(1) moving_dist(2 LE) moving_energy(1)
            stationary_dist(2 LE) stationary_energy(1)
            detection_dist(2 LE) max_dist(2 LE)

        A basic 9-byte payload without that prefix is also accepted.  There is
        no 0xAA frame header to wait for; the parser selects the layout from
        the measured payload length/prefix and validates the state byte.
        """
        if len(payload) >= 13 and payload[0] == 0x02 and payload[1] == 0xAA:
            off = 2
            max_dist = payload[11] | (payload[12] << 8)
        elif len(payload) >= 9 and payload[0] in (0, 1, 2, 3):
            off = 0
            max_dist = None
        else:
            return None
        state = payload[off]
        if state not in (0, 1, 2, 3):
            return None
        move_dist = payload[off + 1] | (payload[off + 2] << 8)
        move_energy = payload[off + 3]
        still_dist = payload[off + 4] | (payload[off + 5] << 8)
        still_energy = payload[off + 6]
        detect_dist = payload[off + 7] | (payload[off + 8] << 8)
        return {
            "target_state": state,
            "presence": state != 0,
            "moving_distance_cm": move_dist,
            "moving_energy": move_energy,
            "stationary_distance_cm": still_dist,
            "stationary_energy": still_energy,
            "distance_cm": detect_dist,
            "max_distance_cm": max_dist,
        }


def _put_latest(q, item) -> None:
    try:
        q.put_nowait(item)
    except Exception:                                         # noqa: BLE001
        try:
            q.get_nowait()
            q.put_nowait(item)
        except Exception:                                     # noqa: BLE001
            pass


class DigitalReader:
    """Poll the three GPIO inputs and (optionally) read LD2410B UART."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        import RPi.GPIO as GPIO                                   # noqa: N813
        self.GPIO = GPIO
        GPIO.setmode(GPIO.BCM)
        GPIO.setwarnings(False)
        self.pins = {
            "air": cfg.air_pin,
            "water": cfg.water_pin,
            "presence": cfg.presence_pin,
        }
        GPIO.setup(cfg.air_pin, GPIO.IN, pull_up_down=GPIO.PUD_UP)
        GPIO.setup(cfg.water_pin, GPIO.IN, pull_up_down=GPIO.PUD_UP)
        GPIO.setup(cfg.presence_pin, GPIO.IN, pull_up_down=GPIO.PUD_DOWN)
        self.overrides: dict[str, bool] = {}
        self.serial = None
        self.uart_port = ""
        self.uart_error = ""
        self._last_uart_try = 0.0
        self.parser = LD2410Parser()
        now = time.time()
        self._presence_stable = False
        self._presence_candidate = False
        self._presence_since = now
        if cfg.uart_enabled:
            self._open_uart()

    def _debounce_presence(self, raw: bool) -> bool:
        """Reject OUT/GUART chatter: require a stable level for N seconds."""
        now = time.time()
        if raw != self._presence_candidate:
            self._presence_candidate = raw
            self._presence_since = now
        elif (raw != self._presence_stable
              and now - self._presence_since >= max(0.0, self.cfg.presence_debounce)):
            self._presence_stable = raw
        return self._presence_stable

    def _open_uart(self) -> None:
        self._last_uart_try = time.time()
        candidates = [self.cfg.uart_port, "/dev/serial0", "/dev/ttyAMA0",
                      "/dev/ttyS0", "/dev/ttyUSB0"]
        import serial                                           # pyserial
        for port in dict.fromkeys(p for p in candidates if p):
            if not os.path.exists(port):
                continue
            try:
                self.serial = serial.Serial(port, self.cfg.uart_baud,
                                            timeout=0.05)
                self.uart_port = port
                self.uart_error = ""
                return
            except Exception as exc:                            # noqa: BLE001
                self.uart_error = f"{port}: {exc}"
        self.serial = None
        self.uart_error = ("串口不存在（需要 enable_uart=1 + dtoverlay=disable-bt "
                           "并重启）：" + ", ".join(candidates[:3]))

    def _read_uart(self) -> None:
        if not self.cfg.uart_enabled:
            return
        if self.serial is None:
            if time.time() - self._last_uart_try >= 10.0:
                self._open_uart()
            return
        try:
            waiting = getattr(self.serial, "in_waiting", 0)
            data = self.serial.read(waiting or 1)
            if data:
                self.parser.feed(data)
        except Exception as exc:                                # noqa: BLE001
            self.uart_error = f"UART 读取失败: {exc}"
            try:
                self.serial.close()
            except Exception:                                   # noqa: BLE001
                pass
            self.serial = None

    def _pin(self, name: str) -> int:
        if name in self.overrides:
            return 1 if self.overrides[name] else 0
        return int(self.GPIO.input(self.pins[name]))

    def read(self) -> dict:
        self._read_uart()
        raw_air = self._pin("air")
        raw_water = self._pin("water")
        raw_presence = self._pin("presence")
        air_bad = (raw_air == 0) if self.cfg.air_active_low else (raw_air == 1)
        water_full = ((raw_water == 0) if self.cfg.water_active_low
                      else (raw_water == 1))
        presence_gpio = ((raw_presence == 1) if self.cfg.presence_active_high
                        else (raw_presence == 0))
        uart = self.parser.last
        uart_fresh = (uart is not None
                      and time.time() - self.parser.last_ts < 2.0)
        presence_uart = bool(uart.get("presence")) if uart_fresh else False
        presence_raw = bool(presence_gpio or presence_uart)
        presence = self._debounce_presence(presence_raw)
        distance = None
        move_e = still_e = None
        if uart_fresh:
            distance = uart.get("distance_cm")
            move_e = uart.get("moving_energy")
            still_e = uart.get("stationary_energy")
        # Make "port open but no valid F4/F8 frame" visible in the event log.
        # This is the signature of a floating RX pin or a wrong baud rate.
        if self.serial is not None:
            if self.parser.frames == 0:
                self.uart_error = (
                    f"串口已打开，但尚未收到 F4 F3 F2 F1 数据帧"
                    f"（已收 {self.parser.bytes} 字节）")
            elif self.uart_error.startswith("串口已打开，但尚未收到"):
                self.uart_error = ""
        return {
            "raw_air": raw_air, "raw_water": raw_water,
            "raw_presence": raw_presence,
            "air_bad": air_bad, "water_full": water_full,
            "presence": presence,
            "distance_cm": distance,
            "moving_energy": move_e,
            "stationary_energy": still_e,
            "uart_ok": self.serial is not None,
            "uart_frames": self.parser.frames,
            "uart_bytes": self.parser.bytes,
            "uart_bad_frames": self.parser.bad_frames,
            "uart_port": self.uart_port,
            "uart_error": self.uart_error,
        }

    def apply_control(self, msg) -> None:
        """Test seam: ``("pin", "air", 0)`` overrides a raw input level."""
        if isinstance(msg, (tuple, list)) and len(msg) == 3 and msg[0] == "pin":
            name, value = str(msg[1]), msg[2]
            if value is None or str(value).lower() in ("auto", "clear"):
                self.overrides.pop(name, None)
            else:
                self.overrides[name] = bool(int(value))

    def close(self) -> None:
        try:
            if self.serial is not None:
                self.serial.close()
        except Exception:                                       # noqa: BLE001
            pass
        try:
            self.GPIO.cleanup((self.cfg.air_pin, self.cfg.water_pin,
                               self.cfg.presence_pin))
        except Exception:                                       # noqa: BLE001
            pass


def digital_main(cfg: Config, out_q, stop_ev, ctrl_q=None) -> None:
    """Process entry point for the digital GPIO + LD2410B sensors."""
    if cfg.sensor_nice > 0:
        try:
            os.nice(cfg.sensor_nice)
        except OSError:
            pass
    reader: DigitalReader | None = None
    note = ""
    try:
        reader = DigitalReader(cfg)
    except Exception as exc:                                  # noqa: BLE001
        note = f"数字传感器初始化失败: {exc}"
    _put_latest(out_q, Reading(seq=0, t_rel=0.0, ts=time.time(),
                               temperature=None, humidity=None, source="gpio",
                               error=note or "source=gpio"))
    t0 = time.time()
    seq = 0
    last_key = None
    last_pub = 0.0
    last_error_pub = 0.0
    while not stop_ev.is_set():
        started = time.time()
        if ctrl_q is not None:
            while True:
                try:
                    msg = ctrl_q.get_nowait()
                except Exception:                             # noqa: BLE001
                    break
                if reader is not None:
                    reader.apply_control(msg)
        if reader is None:
            try:
                reader = DigitalReader(cfg)
                note = ""
                _put_latest(out_q, Reading(seq=0, t_rel=time.time() - t0,
                                           ts=time.time(), temperature=None,
                                           humidity=None, source="gpio",
                                           error="source=gpio"))
            except Exception as exc:                          # noqa: BLE001
                now = time.time()
                if now - last_error_pub >= 5.0:
                    seq += 1
                    _put_latest(out_q, Reading(
                        seq=seq, t_rel=now - t0, ts=now, temperature=None,
                        humidity=None, source="gpio", ok=False,
                        error=f"{note or '数字传感器不可用'}: {exc}"))
                    last_error_pub = now
                stop_ev.wait(max(0.05, cfg.digital_interval))
                continue
        try:
            state = reader.read()
            rules = []
            if state["air_bad"]:
                rules.append("air_bad")
            if state["water_full"]:
                rules.append("water_full")
            seq += 1
            reading = Reading(
                seq=seq, t_rel=time.time() - t0, ts=time.time(),
                temperature=None, humidity=None, source="gpio", rules=rules,
                air_bad=state["air_bad"], water_full=state["water_full"],
                presence=state["presence"],
                distance_cm=state["distance_cm"],
                moving_energy=state["moving_energy"],
                stationary_energy=state["stationary_energy"],
                uart_ok=state["uart_ok"],
                uart_frames=state["uart_frames"],
                uart_bytes=state["uart_bytes"],
                uart_bad_frames=state["uart_bad_frames"],
                error=(state["uart_error"] or
                       ("" if state["uart_ok"] else "UART 不可用")))
            key = (state["air_bad"], state["water_full"], state["presence"],
                   state["uart_ok"])
            now = time.time()
            if key != last_key or now - last_pub >= cfg.digital_heartbeat:
                _put_latest(out_q, reading)
                last_key = key
                last_pub = now
        except Exception as exc:                              # noqa: BLE001
            now = time.time()
            if now - last_error_pub >= 5.0:
                seq += 1
                _put_latest(out_q, Reading(
                    seq=seq, t_rel=now - t0, ts=now, temperature=None,
                    humidity=None, source="gpio", ok=False,
                    error=f"数字传感器读取失败: {exc}"))
                last_error_pub = now
        delay = cfg.digital_interval - (time.time() - started)
        if delay > 0:
            stop_ev.wait(delay)
    if reader is not None:
        reader.close()

