"""Cheap /proc-based resource sampling (CPU, RSS, load, temperature).

Used by ``--stats-interval`` and by ``/status`` so the acceptance report can
quote real numbers instead of guesses.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

_CLK = os.sysconf("SC_CLK_TCK") or 100


def cpu_seconds(pid: int) -> float | None:
    """utime+stime of a process, in seconds (``None`` when it has gone)."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as fh:
            data = fh.read().decode("utf-8", "replace")
    except OSError:
        return None
    close = data.rfind(")")
    if close < 0:                                             # pragma: no cover
        return None
    fields = data[close + 2:].split()
    try:
        return (int(fields[11]) + int(fields[12])) / _CLK    # utime, stime
    except (IndexError, ValueError):                          # pragma: no cover
        return None


def rss_mb(pid: int) -> float | None:
    """Resident set size in MiB."""
    try:
        with open(f"/proc/{pid}/statm") as fh:
            pages = int(fh.read().split()[1])
    except (OSError, IndexError, ValueError):
        return None
    pages = pages * os.sysconf("SC_PAGE_SIZE") / (1024 * 1024)
    return round(pages, 1)


def thread_count(pid: int) -> int | None:
    try:
        return len(os.listdir(f"/proc/{pid}/task"))
    except OSError:
        return None


def thread_cpu_seconds(tid: int) -> float | None:
    """utime+stime of one thread of *this* process, in seconds.

    ``tid`` is the Linux thread id, i.e. ``threading.get_native_id()``.
    Used to report the wake listener's own CPU instead of the whole process
    (which also runs the sensor/alert/player threads).
    """
    try:
        with open(f"/proc/self/task/{tid}/stat", "rb") as fh:
            data = fh.read().decode("utf-8", "replace")
    except OSError:
        return None
    close = data.rfind(")")
    if close < 0:                                             # pragma: no cover
        return None
    fields = data[close + 2:].split()
    try:
        return (int(fields[11]) + int(fields[12])) / _CLK    # utime, stime
    except (IndexError, ValueError):                          # pragma: no cover
        return None


def loadavg() -> tuple[float, float, float]:
    try:
        a, b, c = os.getloadavg()
        return (round(a, 2), round(b, 2), round(c, 2))
    except OSError:                                           # pragma: no cover
        return (0.0, 0.0, 0.0)


def meminfo() -> dict:
    """Total / available RAM in MiB (Linux ``/proc/meminfo``)."""
    out = {}
    try:
        with open("/proc/meminfo") as fh:
            for line in fh:
                key, _, rest = line.partition(":")
                if key in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree"):
                    out[key] = int(rest.split()[0]) / 1024.0
    except OSError:                                           # pragma: no cover
        pass
    return {k: round(v, 1) for k, v in out.items()}


def soc_temp_c() -> float | None:
    """SoC temperature: ``vcgencmd`` first, then the thermal zone."""
    zone = Path("/sys/class/thermal/thermal_zone0/temp")
    if zone.exists():
        try:
            return round(int(zone.read_text().strip()) / 1000.0, 1)
        except (OSError, ValueError):                         # pragma: no cover
            pass
    return None


class CpuMeter:
    """Turn cumulative CPU seconds into a percentage between two samples."""

    def __init__(self, pid: int) -> None:
        self.pid = pid
        self._last_t = time.time()
        self._last_cpu = cpu_seconds(pid) or 0.0

    def sample(self) -> float | None:
        """CPU usage in percent of one core since the previous call."""
        now = time.time()
        cpu = cpu_seconds(self.pid)
        if cpu is None:
            return None
        dt = max(now - self._last_t, 1e-6)
        pct = (cpu - self._last_cpu) / dt * 100.0
        self._last_t, self._last_cpu = now, cpu
        return round(pct, 1)


def snapshot(pids: dict[str, int], meters: dict[str, CpuMeter] | None = None) -> dict:
    """One resource report for a set of named processes."""
    proc = {}
    for name, pid in pids.items():
        if not pid:
            continue
        entry: dict[str, object] = {"pid": pid, "rss_mb": rss_mb(pid),
                                    "threads": thread_count(pid)}
        if meters and name in meters:
            entry["cpu_pct"] = meters[name].sample()
        proc[name] = entry
    return {"proc": proc, "loadavg": loadavg(), "mem": meminfo(),
            "soc_temp_c": soc_temp_c()}
