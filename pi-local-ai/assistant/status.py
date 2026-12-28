"""Shared runtime status for the local web panel.

The assistant is a multiprocess/multithread program.  The Flask panel must not
block the voice/alert path, so the main process publishes a small JSON document
atomically and the web thread only reads it.  ``os.replace`` makes every read a
complete snapshot even while the assistant is updating it.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any


DEFAULTS: dict[str, Any] = {
    "version": 1,
    "online": False,
    "ai_state": "idle",
    "source": "",
    "air_bad": None,
    "water_full": None,
    "presence": None,
    "distance_cm": None,
    "uart_ok": None,
    "uart_frames": 0,
    "uart_bytes": 0,
    "uart_bad_frames": 0,
    "alert_active": False,
    "alerts": [],
    "alert_label": "",
    "wake_enabled": False,
    "wake_state": "",
    "wake_words": [],
    "wake_triggers": 0,
    "wake_cpu_pct": None,
    "audio_device": "",
    "tts_ready": False,
    "chat": [],
}


def default_status() -> dict[str, Any]:
    return json.loads(json.dumps(DEFAULTS))


class StatusStore:
    """Write one status document; readers never see a half-written file."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.lock = threading.RLock()
        self.data = default_status()
        self.data["ts"] = time.time()
        self._write()

    def update(self, **fields: Any) -> None:
        with self.lock:
            self.data.update(fields)
            self.data["ts"] = time.time()
            self._write()

    def add_chat(self, user: str, assistant: str) -> None:
        user = (user or "").strip()
        assistant = (assistant or "").strip()
        if not user and not assistant:
            return
        with self.lock:
            chat = list(self.data.get("chat") or [])
            chat.append({"user": user, "assistant": assistant,
                         "ts": time.time()})
            self.data["chat"] = chat[-5:]
            self.data["ts"] = time.time()
            self._write()

    def _write(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        payload = json.dumps(self.data, ensure_ascii=False, default=str)
        tmp.write_text(payload + "\n", encoding="utf-8")
        os.replace(tmp, self.path)


def read_status(path: str | Path) -> dict[str, Any]:
    """Read a snapshot for Flask; never raise for a missing/partial file."""
    path = Path(path)
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("status is not a JSON object")
    except Exception as exc:                                  # noqa: BLE001
        data = default_status()
        data["error"] = f"status unavailable: {exc}"
    out = default_status()
    out.update(data)
    ts = float(out.get("ts") or 0.0)
    out["age_s"] = round(max(0.0, time.time() - ts), 2) if ts else None
    out["online"] = bool(ts and time.time() - ts < 5.0)
    out["server_time"] = time.time()
    return out
