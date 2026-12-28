"""Threshold monitoring and the looping spoken alarm.

Rules
-----
* ``temperature_high`` / ``temperature_low`` / ``humidity_high`` / ``humidity_low``
  are raised as soon as a sample crosses the configured limit.
* They are cleared only after the value backs off by ``--hysteresis`` (so a
  value hovering exactly on the limit cannot flap).
* While at least one rule is active the alarm speech is **repeated** every
  ``--alert-repeat`` seconds (``--alert-max-repeat 0`` = loop forever); that is
  the "循环播放直到异常解除" requirement.
* ``alert_clear`` also *cuts off* whatever alarm sentence is playing, so the
  room goes quiet the moment the value is back to normal.

The evaluator is a thread in the main process: it only reads from a queue and
pushes short messages to the TTS/audio queues, so it never blocks.
"""

from __future__ import annotations

import queue
import threading
import time

from .audio import AudioPlayer
from .config import Config
from .events import EventLog
from .sensors import Reading
from .tts import TTSWorker

RULE_LABEL = {
    "temperature_high": "温度过高",
    "temperature_low": "温度过低",
    "humidity_high": "湿度过高",
    "humidity_low": "湿度过低",
    "air_bad": "空气质量差",
    "water_full": "水位过高",
}


class AlertManager(threading.Thread):
    """Reads sensor samples, raises/clears rules, drives the alarm speech."""

    def __init__(self, cfg: Config, log: EventLog, tts: TTSWorker,
                 player: AudioPlayer, in_q) -> None:
        super().__init__(name="alert-monitor", daemon=True)
        self.cfg = cfg
        self.log = log
        self.tts = tts
        self.player = player
        self.in_q = in_q
        self.active: dict[str, dict] = {}
        self.last: Reading | None = None
        self.readings = 0
        self.raises = 0
        self.clears = 0
        self.repeats = 0
        self.sensor_errors = 0
        self.alarm_seconds = 0.0
        self._alarm_since: float | None = None
        self._stop_ev = threading.Event()
        self._voice_hold = False          # a voice turn owns the sound card
        self._resume_pending = False      # resume alarm after the reply playback
        self.last_presence: bool | None = None
        self._presence_last_spoken = 0.0
        # DHT errors carry a changing "连续失败 N" suffix, so rate-limit on the
        # normalised message instead of logging a new event every second.
        self._sensor_error_key = ""
        self._sensor_error_last = 0.0
        self._sensor_error_suppressed = 0
        self._sensor_failing = False

    # ------------------------------------------------------------------ api
    def run(self) -> None:                                    # noqa: D102
        while not self._stop_ev.is_set():
            try:
                reading = self.in_q.get(timeout=0.2)
            except queue.Empty:
                self._repeat_tick()
                continue
            self._on_reading(reading)

    def shutdown(self, timeout: float = 2.0) -> None:
        self._stop_ev.set()
        self.join(timeout=timeout)

    @property
    def active_rules(self) -> list[str]:
        return sorted(self.active)

    @property
    def voice_hold(self) -> bool:
        return self._voice_hold

    @property
    def voice_priority(self) -> bool:
        """True while a voice turn or its reply owns the sound card."""
        return self._voice_hold or self._resume_pending

    def suspend_for_voice(self) -> None:
        """A /voice turn starts: silence alarms and give it the sound card."""
        self._voice_hold = True
        self._resume_pending = False
        self.player.stop(None)                     # stop chat + alarm playback
        self.tts.cancel_pending(("alert",))        # drop queued/being-synthesised alarm
        self.log.emit("alarm_suspended", active=sorted(self.active),
                      detail="语音对话优先，告警暂停")

    def resume_after_voice(self) -> None:
        """Voice turn ended; AlarmManager resumes after reply playback is idle."""
        self._voice_hold = False
        self._resume_pending = True
        self.log.emit("alarm_resume_pending", active=sorted(self.active),
                      detail="语音结束，播放结束后恢复告警")

    def stats(self) -> dict:
        return {"readings": self.readings, "raises": self.raises,
                "clears": self.clears, "repeats": self.repeats,
                "sensor_errors": self.sensor_errors,
                "active": sorted(self.active),
                "alarm_seconds": round(self.alarm_seconds
                                       + (time.time() - self._alarm_since
                                          if self._alarm_since else 0.0), 1),
                "last": self.last.as_dict() if self.last else None}

    def inject(self, temperature: float, humidity: float | None = None) -> None:
        """Evaluate an out-of-band reading (used by ``/temp`` and the tests)."""
        reading = Reading(seq=-1, t_rel=0.0, ts=time.time(),
                          temperature=temperature,
                          humidity=humidity if humidity is not None
                          else (self.last.humidity if self.last else 50.0),
                          source="inject", rules=[])
        self._on_reading(reading, raise_only=True)


    # ---------------------------------------------------------------- inner
    def _on_reading(self, reading: Reading, raise_only: bool = False) -> None:
        """Evaluate one sample: raise/clear rules, keep the alarm loop going."""
        if reading.seq == 0:                                  # startup banner
            self.log.emit("sensor_source", source=reading.source,
                          detail=reading.error, summary=f"({reading.source})")
            return
        if not reading.ok:
            self.sensor_errors += 1
            self._log_sensor_error(reading)
            self._repeat_tick()
            return
        if self._sensor_failing:
            self.log.emit("sensor_recovered", source=reading.source,
                          suppressed=self._sensor_error_suppressed)
            self._sensor_failing = False
            self._sensor_error_key = ""
            self._sensor_error_last = 0.0
            self._sensor_error_suppressed = 0
        self.readings += 1
        self.last = reading
        self.log.emit("sensor_reading", **reading.as_dict())

        violated = set(reading.rules)
        for rule in sorted(violated - set(self.active)):
            self._raise(rule, reading)
        if not raise_only:
            for rule in sorted(set(self.active)):
                if rule not in violated and self._backed_off(rule, reading):
                    self._clear(rule, reading)
        if reading.presence is not None:
            previous = self.last_presence
            if reading.presence and not previous:
                self.log.emit("presence_detected", distance_cm=reading.distance_cm,
                              uart_ok=reading.uart_ok,
                              detail="LD2410B/GPIO17 检测到有人")
                if (self.cfg.presence_speak and not self.voice_priority
                        and not self.active
                        and time.time() - self._presence_last_spoken
                        >= max(0.0, self.cfg.presence_announce_cooldown)):
                    self._presence_last_spoken = time.time()
                    self.tts.speak("检测到有人。", kind="chat")
            elif previous and not reading.presence:
                self.log.emit("presence_cleared", detail="人已离开")
            self.last_presence = reading.presence
        self._repeat_tick()

    def _log_sensor_error(self, reading: Reading) -> None:
        """Log a broken sensor at most once per ``sensor_error_log_interval``."""
        self._sensor_failing = True
        error = str(getattr(reading, "error", "") or "unknown")
        key = f"{reading.source}|{error.split(' (连续失败 ', 1)[0]}"
        now = time.time()
        interval = max(0.0, float(getattr(self.cfg,
                                          "sensor_error_log_interval", 60.0)))
        due = (not self._sensor_error_last or key != self._sensor_error_key
               or interval <= 0 or now - self._sensor_error_last >= interval)
        if not due:
            self._sensor_error_suppressed += 1
            return
        fails = 0
        marker = " (连续失败 "
        if marker in error:
            try:
                fails = int(error.rsplit(marker, 1)[1].split(")", 1)[0])
            except ValueError:                                # pragma: no cover
                fails = 0
        self.log.emit("sensor_error", error=error, source=reading.source,
                      fails=fails, suppressed=self._sensor_error_suppressed)
        self._sensor_error_key = key
        self._sensor_error_last = now
        self._sensor_error_suppressed = 0

    def _backed_off(self, rule: str, reading: Reading) -> bool:
        """True once the value is clearly back inside the safe band."""
        if rule == "air_bad":
            return not bool(reading.air_bad)
        if rule == "water_full":
            return not bool(reading.water_full)
        hyst = max(self.cfg.hysteresis, 0.0)
        if rule == "temperature_high":
            return (reading.temperature or 0) <= self.cfg.temp_high - hyst
        if rule == "temperature_low":
            return (reading.temperature or 0) >= self.cfg.temp_low + hyst
        if rule == "humidity_high":
            return (reading.humidity or 0) <= self.cfg.hum_high - hyst
        if rule == "humidity_low":
            return (reading.humidity or 0) >= self.cfg.hum_low + hyst
        return True

    def _raise(self, rule: str, reading: Reading) -> None:
        if rule == "air_bad":
            value, threshold = True, None
        elif rule == "water_full":
            value, threshold = True, None
        else:
            value = (reading.temperature if rule.startswith("temperature")
                     else reading.humidity)
            threshold = {"temperature_high": self.cfg.temp_high,
                         "temperature_low": self.cfg.temp_low,
                         "humidity_high": self.cfg.hum_high,
                         "humidity_low": self.cfg.hum_low}[rule]
        now = time.time()
        self.active[rule] = {"since": now, "value": value,
                             "threshold": threshold, "speaks": 0,
                             "last_speak": 0.0, "last_text": ""}
        self.raises += 1
        if self._alarm_since is None:
            self._alarm_since = now
        self.log.emit("alert_raise", rule=rule, label=RULE_LABEL[rule],
                      value=value, threshold=threshold, source=reading.source,
                      t_rel=round(reading.t_rel, 1), active=sorted(self.active),
                      detail=(f"{RULE_LABEL[rule]} 触发"
                              if threshold is None else
                              f"{value} 越过阈值 {threshold}"))
        self.tts.drop_pending(("chat",))     # free the synthesiser for the alarm
        self._speak_alarm()

    def _clear(self, rule: str, reading: Reading) -> None:
        info = self.active.pop(rule, {})
        self.clears += 1
        if rule == "air_bad":
            value = reading.air_bad
        elif rule == "water_full":
            value = reading.water_full
        else:
            value = (reading.temperature if rule.startswith("temperature")
                     else reading.humidity)
        self.log.emit("alert_clear", rule=rule, label=RULE_LABEL.get(rule, rule),
                      value=value, threshold=info.get("threshold"),
                      spoke=info.get("speaks", 0), t_rel=round(reading.t_rel, 1),
                      active=sorted(self.active), detail="已回到安全范围")
        if not self.active:
            if self._alarm_since is not None:
                self.alarm_seconds += time.time() - self._alarm_since
                self._alarm_since = None
            # Also cancel alarm sentences that Piper is still working on, not
            # just the ones already queued for playback.
            self.tts.cancel_pending(("alert",))
            self.player.stop("alert")          # silence the looping alarm at once
            self.log.emit("alarm_off", spoke=self.raises + self.repeats)

    def _speak_alarm(self) -> None:
        if self._voice_hold:
            return
        text = self._compose()
        if not text:
            return
        # A newer alarm replaces any alarm still waiting in the queue (the old
        # sentence is stale once the values moved on), but never cuts the one
        # currently playing -- that would stutter.
        self.player.drop_pending("alert")
        sid = self.tts.speak(text, kind="alert")
        now = time.time()
        for info in self.active.values():
            info["speaks"] = info.get("speaks", 0) + 1
            info["last_speak"] = now
            info["last_text"] = text
        self.log.emit("alert_speak", text=text, id=sid,
                      active=sorted(self.active), detail=f"#{sid}")

    def _repeat_tick(self) -> None:
        """Re-speak the alarm while it is still active (looping requirement)."""
        if self._voice_hold:
            return
        if self._resume_pending:
            # Wait until the voice reply has finished synthesising/playing.
            if (self.player.busy or self.player.pending
                    or getattr(self.tts, "pending", 0) > 0):
                return
            self._resume_pending = False
            if self.active:
                for info in self.active.values():
                    info["last_speak"] = 0.0
                self._speak_alarm()
            return
        if not self.active or self.cfg.alert_repeat <= 0:
            return
        # Never stack alarms up: while the previous sentence is still playing (or
        # waiting) the room is already being warned, so skip this tick.
        if self.player.busy or self.player.pending:
            return
        now = time.time()
        last = max((info.get("last_speak", 0.0) for info in self.active.values()),
                   default=0.0)
        if now - last < self.cfg.alert_repeat:
            return
        if self.cfg.alert_max_repeat and self.repeats >= self.cfg.alert_max_repeat:
            return
        self.repeats += 1
        self.log.emit("alert_repeat", count=self.repeats, active=sorted(self.active),
                      detail=f"第 {self.repeats} 次重复播报")
        self._speak_alarm()

    def _compose(self) -> str:
        """Chinese alarm sentence for every currently active rule."""
        parts = []
        for rule in sorted(self.active):
            value = self.active[rule].get("value") or 0.0
            if rule == "temperature_high":
                parts.append(f"警告，温度过高，当前温度 {value:.1f} 摄氏度，"
                             f"超过上限 {self.cfg.temp_high:.0f} 度，请及时处理。")
            elif rule == "temperature_low":
                parts.append(f"警告，温度过低，当前温度 {value:.1f} 摄氏度，"
                             f"低于下限 {self.cfg.temp_low:.0f} 度，请及时处理。")
            elif rule == "humidity_high":
                parts.append(f"警告，湿度过高，当前湿度 {value:.0f} 百分比，"
                             f"超过上限 {self.cfg.hum_high:.0f}，请及时处理。")
            elif rule == "humidity_low":
                parts.append(f"警告，湿度过低，当前湿度 {value:.0f} 百分比，"
                             f"低于下限 {self.cfg.hum_low:.0f}，请及时处理。")
            elif rule == "air_bad":
                parts.append("警告，空气质量差，请开窗通风。")
            elif rule == "water_full":
                parts.append("警告，水位过高，请及时排水。")
        return "".join(parts)
