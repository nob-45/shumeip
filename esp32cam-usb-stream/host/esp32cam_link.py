#!/usr/bin/env python3
"""
esp32cam_link.py -- USB-serial transport for the ESP32-CAM JPEG stream.

Implements the wire protocol used by
``firmware/esp32cam_serial_stream/esp32cam_serial_stream.ino``::

    AA 55 | uint32 length (little endian) | JPEG payload

The reader runs in its own thread, keeps the most recent decoded frame in
memory and lets any number of consumers wait for the next one.  The class is
deliberately dependency-light: pyserial for the port and Pillow for decoding
(no OpenCV is required to view the stream -- the browser decodes the JPEGs).

Library use::

    link = Esp32CamLink()
    link.start()
    seq, jpeg = link.wait_frame(0, timeout=2.0)
"""
from __future__ import annotations

import glob
import io
import threading
import time
from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple

import serial  # pyserial

MAGIC = b"\xAA\x55"
MAX_PAYLOAD = 512 * 1024          # sanity cap, a QVGA JPEG is ~10-25 kB
SOI = b"\xff\xd8"                 # JPEG start of image
EOI = b"\xff\xd9"                 # JPEG end of image

CMD_SINGLE = b"C"
CMD_START = b"S"
CMD_STOP = b"T"
CMD_INFO = b"I"
CMD_NEXT_SIZE = b"F"
CMD_RESET = b"R"


def candidate_ports() -> List[str]:
    """Return likely serial ports, preferring the stable by-id symlinks."""
    out: List[str] = []
    for pattern in ("/dev/serial/by-id/*", "/dev/ttyUSB*", "/dev/ttyACM*"):
        for path in sorted(glob.glob(pattern)):
            if path not in out:
                out.append(path)
    return out


def find_port() -> Optional[str]:
    ports = candidate_ports()
    return ports[0] if ports else None


@dataclass
class LinkStats:
    frames: int = 0
    bad_frames: int = 0
    bytes_total: int = 0
    last_size: int = 0
    last_width: int = 0
    last_height: int = 0
    last_frame_ts: float = 0.0
    fps: float = 0.0
    connected: bool = False
    banner: str = ""
    last_error: str = ""

    def as_dict(self) -> dict:
        d = dict(self.__dict__)
        d["age"] = round(time.time() - self.last_frame_ts, 2) \
            if self.last_frame_ts else None
        return d


class Esp32CamLink(threading.Thread):
    """Background serial reader that exposes the latest JPEG frame."""

    def __init__(
        self,
        port: Optional[str] = None,
        baud: int = 921600,
        decode: bool = True,
        autostart: bool = True,
        reset_on_open: bool = True,
        logger: Callable[[str], None] = print,
    ) -> None:
        super().__init__(name="esp32cam-link", daemon=True)
        self.port = port
        self.baud = baud
        self.decode = decode
        self.autostart = autostart
        self.reset_on_open = reset_on_open
        self.log = logger

        self._ser: Optional[serial.Serial] = None
        self._stop = threading.Event()
        self._cond = threading.Condition()
        self._jpeg: Optional[bytes] = None
        self._seq = 0
        self._text_lines: List[str] = []
        self.stats = LinkStats()

    # ------------------------------------------------------------------ api
    def send(self, cmd: bytes) -> None:
        ser = self._ser
        if not ser or not ser.is_open:
            raise RuntimeError("serial port is not open yet")
        ser.write(cmd)
        ser.flush()

    def start_stream(self) -> None:
        self.send(CMD_START)

    def stop_stream(self) -> None:
        self.send(CMD_STOP)

    def single_frame(self) -> None:
        self.send(CMD_SINGLE)

    def next_framesize(self) -> None:
        self.send(CMD_NEXT_SIZE)

    def latest(self) -> Tuple[int, Optional[bytes]]:
        with self._cond:
            return self._seq, self._jpeg

    def wait_frame(
        self, last_seq: int, timeout: float = 2.0
    ) -> Optional[Tuple[int, bytes]]:
        """Block until a frame newer than ``last_seq`` arrives."""
        deadline = time.monotonic() + timeout
        with self._cond:
            while self._seq == last_seq and not self._stop.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._cond.wait(remaining)
            if self._seq == last_seq or self._jpeg is None:
                return None
            return self._seq, self._jpeg

    def recent_text(self) -> List[str]:
        with self._cond:
            return list(self._text_lines)

    def shutdown(self) -> None:
        self._stop.set()
        with self._cond:
            self._cond.notify_all()
        self.join(timeout=2.0)

    # -------------------------------------------------------------- plumbing
    def _open(self) -> None:
        port = self.port or find_port()
        if not port:
            raise RuntimeError("no serial port found (is the ESP32 plugged in?)")
        self.port = port
        self.log(f"[link] opening {port} @ {self.baud} baud")
        ser = serial.Serial()
        ser.port = port
        ser.baudrate = self.baud
        ser.timeout = 0.3
        ser.write_timeout = 2.0
        ser.dtr = False
        ser.rts = False
        ser.open()
        self._ser = ser
        if self.reset_on_open:
            # Classic ESP32 auto-reset wiring: RTS -> EN, DTR -> GPIO0.
            # Pulse EN low while GPIO0 stays high so the board boots normally.
            ser.dtr = False
            ser.rts = True
            time.sleep(0.12)
            ser.rts = False
            time.sleep(0.35)
        ser.reset_input_buffer()
        if self.autostart:
            ser.write(CMD_START)
            ser.flush()
        self.stats.connected = True
        self.log(f"[link] connected to {port}")

    def _close(self) -> None:
        self.stats.connected = False
        if self._ser is not None:
            try:
                self._ser.close()
            except Exception:
                pass
            self._ser = None

    def run(self) -> None:  # thread entry point
        while not self._stop.is_set():
            try:
                self._open()
                self._pump()
            except Exception as exc:                    # noqa: BLE001
                self.stats.last_error = str(exc)
                self.log(f"[link] {exc} -- retrying in 2 s")
                self._close()
                self._stop.wait(2.0)
        self._close()

    # ----------------------------------------------------------- frame read
    def _pump(self) -> None:
        ser = self._ser
        assert ser is not None
        buf = bytearray()
        last_rx = time.monotonic()
        window_start = last_rx
        window_frames = 0

        while not self._stop.is_set():
            chunk = ser.read(4096)
            if not chunk:
                if time.monotonic() - last_rx > 5.0:
                    raise RuntimeError("no serial data for 5 s (device busy?)")
                continue
            last_rx = time.monotonic()
            buf.extend(chunk)

            while True:
                idx = buf.find(MAGIC)
                if idx < 0:
                    if len(buf) > 1:            # keep a trailing 0xAA
                        keep = bytes(buf[-1:])
                        self._absorb_text(bytes(buf[:-1]))
                        buf.clear()
                        buf.extend(keep)
                    break
                if idx:
                    self._absorb_text(bytes(buf[:idx]))
                    del buf[:idx]
                if len(buf) < 6:
                    break
                length = int.from_bytes(bytes(buf[2:6]), "little")
                if length == 0 or length > MAX_PAYLOAD:
                    self.stats.bad_frames += 1
                    del buf[:2]                 # bogus header, resync
                    continue
                if len(buf) < 6 + length:
                    break
                payload = bytes(buf[6:6 + length])
                del buf[:6 + length]
                self._handle_payload(payload)

            now = time.monotonic()
            if now - window_start >= 1.0:
                self.stats.fps = round(
                    (self.stats.frames - window_frames)
                    / (now - window_start), 2)
                window_start, window_frames = now, self.stats.frames

    def _absorb_text(self, raw: bytes) -> None:
        text = raw.decode("ascii", errors="ignore")
        for line in text.replace("\r", "\n").split("\n"):
            line = line.strip()
            if not line:
                continue
            self.stats.banner = line
            with self._cond:
                self._text_lines.append(line)
                del self._text_lines[:-200]
            if line.startswith(("CAM_", "SIZE=", "ESP32CAM_")):
                self.log(f"[esp32] {line}")

    def _handle_payload(self, payload: bytes) -> None:
        if not (payload.startswith(SOI) and payload.endswith(EOI)):
            self.stats.bad_frames += 1
            return

        width = height = 0
        if self.decode:
            try:
                from PIL import Image
                with Image.open(io.BytesIO(payload)) as img:
                    width, height = img.size
                    img.load()
            except Exception as exc:                    # noqa: BLE001
                self.stats.bad_frames += 1
                self.stats.last_error = f"jpeg decode failed: {exc}"
                return

        with self._cond:
            self._seq += 1
            self._jpeg = payload
            self.stats.frames += 1
            self.stats.bytes_total += len(payload)
            self.stats.last_size = len(payload)
            self.stats.last_width = width
            self.stats.last_height = height
            self.stats.last_frame_ts = time.time()
            self._cond.notify_all()
