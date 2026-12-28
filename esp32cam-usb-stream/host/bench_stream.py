#!/usr/bin/env python3
"""
bench_stream.py -- end-to-end A/B of the two MJPEG streams while detection is
toggled, measured the way a browser feels it.

Left pane = ``/stream`` (raw), right pane = ``/processed`` (heat map + boxes).
For each phase the per-frame inter-arrival gaps of *both* streams are reported
next to the server's own render/inference counters, so a regression in the
broadcast layer cannot be mistaken for one in the vision layer.  Timestamps are
taken when a complete part has been read, which is what the browser paints.

Start a file-replay server first (no camera needed):

    ./.venv/bin/python host/camera_server.py --source dir:tests/assets \\
        --http-port 8090 &
    ./.venv/bin/python host/bench_stream.py --base http://127.0.0.1:8090

Then re-run against the old configuration to reproduce the original stall:

    ./.venv/bin/python host/camera_server.py --source dir:tests/assets \\
        --http-port 8090 --detect-interval 0 --yolo-nice 0 &
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "host"))

from bench_render import gaps                                  # noqa: E402

#: must match camera_server.BOUNDARY
BOUNDARY = b"esp32camframe"


class PartReader:
    """Exact multipart reader over a raw socket.

    It must not over-read: ``urllib``/``http.client`` buffer whole kilobytes, so
    several frames arrive "at once" and the measured gaps turn into meaningless
    0.1 ms bursts.  Reading one byte for the header block and exactly
    ``Content-Length`` for the payload keeps every timestamp at the moment the
    frame really became complete.
    """

    def __init__(self, host: str, port: int, path: str, timeout: float = 10.0):
        self.sock = socket.create_connection((host, port), timeout)
        self.sock.settimeout(timeout)
        req = (f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\n"
               "Cache-Control: no-store\r\nConnection: close\r\n\r\n")
        self.sock.sendall(req.encode("ascii"))
        self._skip_http_headers()

    def _recv1(self) -> bytes:
        chunk = self.sock.recv(1)
        if not chunk:
            raise EOFError("stream closed")
        return chunk

    def _recv_exact(self, n: int) -> bytes:
        out = bytearray()
        while len(out) < n:
            chunk = self.sock.recv(n - len(out))
            if not chunk:
                raise EOFError("stream closed")
            out.extend(chunk)
        return bytes(out)

    def _skip_http_headers(self) -> None:
        window = b""
        while not window.endswith(b"\r\n\r\n"):
            window = (window + self._recv1())[-4:]

    def next_part(self) -> bytes:
        head = bytearray()
        while not head.endswith(b"\r\n\r\n"):
            head += self._recv1()
        length = 0
        for line in bytes(head).split(b"\r\n"):
            if line.lower().startswith(b"content-length:"):
                length = int(line.split(b":", 1)[1].strip())
        payload = self._recv_exact(length)
        self._recv_exact(2)                      # trailing CRLF
        return payload

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


class StreamProbe(threading.Thread):
    """Drains one MJPEG endpoint and stamps every complete part."""

    def __init__(self, name: str, url: str, seconds: float) -> None:
        super().__init__(name=name, daemon=True)
        self.url = url
        self.seconds = seconds
        self.times = []
        self.sizes = []
        self.error = None

    def run(self) -> None:
        deadline = time.time() + self.seconds
        parts = urllib.parse.urlsplit(self.url)
        reader = None
        try:
            reader = PartReader(parts.hostname, parts.port or 80, parts.path,
                                timeout=10.0)
            while time.time() < deadline:
                payload = reader.next_part()
                self.times.append(time.time())
                self.sizes.append(len(payload))
        except Exception as exc:                                 # noqa: BLE001
            self.error = repr(exc)
        finally:
            if reader is not None:
                reader.close()


def get_json(url: str, timeout: float = 15.0) -> dict:
    req = urllib.request.Request(url, headers={"Cache-Control": "no-store"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def vision_row(vis: dict) -> str:
    render = vis.get("render") or {}
    infer = vis.get("inference") or {}
    return (f"render_ms avg={render.get('avg_ms')} privacy={render.get('privacy_ms')} "
            f"encode={render.get('encode_ms')} ttl={render.get('box_ttl')}  "
            f"infer runs={infer.get('runs')} fps={infer.get('fps')} "
            f"avg_ms={infer.get('avg_ms')} prio={infer.get('cpu_priority')}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base", default="http://127.0.0.1:8090")
    ap.add_argument("--secs", type=float, default=10.0)
    ap.add_argument("--settle", type=float, default=4.5,
                    help="pause after toggling detection (lets stale boxes "
                         "expire so the off phase is overlay-free)")
    ap.add_argument("--label", default="stream")
    args = ap.parse_args()

    try:
        vis = get_json(f"{args.base}/vision")
    except urllib.error.URLError as exc:
        print(f"server not reachable at {args.base}: {exc}")
        return 1
    det = vis.get("detector") or {}
    print(f"# {args.label}: {args.base} model={det.get('input_size')} "
          f"backend={det.get('backend')} max_fps={vis['render'].get('max_fps')} "
          f"box_render={vis.get('box_render')} ({args.secs}s/phase)")

    summary = {}

    for phase in ("off", "on"):
        get_json(f"{args.base}/vision/detect/{phase}")
        time.sleep(args.settle)
        raw = StreamProbe("raw", f"{args.base}/stream", args.secs)
        proc = StreamProbe("proc", f"{args.base}/processed", args.secs)
        raw.start()
        proc.start()
        time.sleep(args.secs + 1.5)
        raw.join(timeout=5)
        proc.join(timeout=5)

        raw_gaps, proc_gaps = gaps(raw.times), gaps(proc.times)
        summary[phase] = proc_gaps
        print(f"detect={phase:<3}  /stream    {raw_gaps}"
              + (f"  err={raw.error}" if raw.error else ""))
        print(f"detect={phase:<3}  /processed {proc_gaps}"
              + (f"  err={proc.error}" if proc.error else ""))
        print(f"detect={phase:<3}  {vision_row(get_json(f'{args.base}/vision'))}")

    off, on = summary["off"], summary["on"]
    print(f"# delta  /processed p95 {off['p95']} -> {on['p95']} ms   "
          f"max {off['max']} -> {on['max']} ms   fps {off['fps']} -> {on['fps']}")
    if off["p95"] and on["p95"] <= off["p95"] * 1.15:
        print("# verdict: /processed cadence holds up with detection running")
    else:
        print("# verdict: /processed still stutters while detection runs")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
