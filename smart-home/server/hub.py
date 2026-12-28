"""广播中枢：1 Hz 传感器 + 15 fps 热力图 + 每客户端背压隔离。

关键点
------
* 渲染与 Base64 只做一次，所有客户端共享同一份热力图。
* 每客户端一个有界队列；写不出去时**丢旧帧**而不是阻塞采集循环。
* 没有客户端时不渲染，树莓派 CPU 只维持空闲。
* 帧消息必须经过 `protocol.frame()`，该函数只接受渲染器输出的 JPEG，
  且带隐私断言；原始帧在 hub 中只作为局部变量短暂存在。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections import deque
from typing import Any, Dict, Optional

from . import protocol

try:  # websockets >= 10
    from websockets.exceptions import ConnectionClosed
except Exception:  # pragma: no cover
    ConnectionClosed = Exception  # type: ignore

log = logging.getLogger("zhk.hub")


class Client:
    __slots__ = (
        "cid", "ws", "queue", "name", "paused", "alive", "sent", "dropped", "connected_at",
    )

    def __init__(self, cid: str, ws: Any, queue: asyncio.Queue, name: str = "web") -> None:
        self.cid = cid
        self.ws = ws
        self.queue = queue
        self.name = name
        self.paused = False
        self.alive = True
        self.sent = 0
        self.dropped = 0
        self.connected_at = time.monotonic()


class Hub:
    def __init__(self, cfg, source, renderer, sensors) -> None:
        self.cfg = cfg
        self.source = source
        self.renderer = renderer
        self.sensors = sensors
        #: 真实摄像头管线（ESP32-CAM）返回的已经是渲染好的热力图 JPEG，
        #: 不能再过一次 HeatmapRenderer，否则检测框会被二次模糊。
        self.passthrough = bool(getattr(source, "passthrough", False))
        #: 帧内容标记：heatmap_only（脱敏热力图）或 real_camera（原始画面直通）
        self.privacy = str(getattr(source, "privacy", protocol.PRIVACY_MODE))
        if self.privacy not in protocol.ALLOWED_PRIVACY:
            self.privacy = protocol.PRIVACY_MODE
        self._clients: Dict[str, Client] = {}
        self._next_id = 1
        self._running = False
        self._tasks = []
        self._sensor_seq = 0
        self._frame_seq = 0
        self._last_sensors: Optional[str] = None
        self._last_frame: Optional[str] = None
        self.frames_rendered = 0
        self.frames_dropped = 0
        #: 以 ``real_camera`` 模式真正发出的原始画面帧数（heatmap 模式恒为 0）
        self.raw_frames_sent = 0
        self._render_ms = 0.0
        self._frame_times = deque(maxlen=90)
        self._sensor_times = deque(maxlen=30)
        self.started = time.monotonic()

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        self._running = True
        self._tasks = [
            asyncio.create_task(self._sensor_loop(), name="sensor-loop"),
            asyncio.create_task(self._frame_loop(), name="frame-loop"),
            asyncio.create_task(self._stats_loop(), name="stats-loop"),
        ]

    async def stop(self) -> None:
        self._running = False
        for client in list(self._clients.values()):
            client.alive = False
            with contextlib.suppress(Exception):
                await client.ws.close(code=1001, reason="server shutdown")
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []

    # ------------------------------------------------------------------ clients
    @property
    def client_count(self) -> int:
        return len(self._clients)

    async def serve_client(self, ws: Any, remote: Optional[str] = None) -> None:
        cid = f"c-{self._next_id}"
        self._next_id += 1
        queue: asyncio.Queue = asyncio.Queue(maxsize=max(1, int(self.cfg.client_queue)))
        client = Client(cid, ws, queue, name=str(remote or "web")[:48])
        self._clients[cid] = client
        writer = asyncio.create_task(self._writer(client), name=f"writer-{cid}")
        try:
            await asyncio.wait_for(
                ws.send(protocol.hello(cid, self.hello_config(), privacy=self.privacy)),
                timeout=5,
            )
            if self._last_sensors:
                await asyncio.wait_for(ws.send(self._last_sensors), timeout=5)
            if self._last_frame:
                await asyncio.wait_for(ws.send(self._last_frame), timeout=5)
            log.info("client %s connected from %s (total=%d)", cid, remote, len(self._clients))
            async for raw in ws:
                if isinstance(raw, bytes):
                    continue
                await self._on_message(client, raw)
        except ConnectionClosed:
            pass
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("client %s error", cid)
        finally:
            client.alive = False
            writer.cancel()
            await asyncio.gather(writer, return_exceptions=True)
            self._clients.pop(cid, None)
            log.info("client %s disconnected (total=%d)", cid, len(self._clients))

    async def _writer(self, client: Client) -> None:
        try:
            while client.alive:
                msg = await client.queue.get()
                await client.ws.send(msg)
                client.sent += 1
        except asyncio.CancelledError:
            raise
        except ConnectionClosed:
            client.alive = False
        except Exception:
            log.debug("writer for %s stopped: connection error", client.cid)
            client.alive = False
            with contextlib.suppress(Exception):
                await client.ws.close()

    async def _on_message(self, client: Client, raw: str) -> None:
        if len(raw) > 4096:
            return
        try:
            msg = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return
        if not isinstance(msg, dict):
            return
        kind = msg.get("type")
        if kind == "ping":
            self._enqueue(client, protocol.pong(msg.get("ts"), len(self._clients)))
        elif kind == "pause":
            client.paused = True
        elif kind == "resume":
            client.paused = False
        elif kind == "hello":
            name = str(msg.get("client", "web"))[:32]
            if name:
                client.name = name
        elif kind == "set_privacy":
            self.set_privacy(str(msg.get("mode") or msg.get("privacy") or ""), client)

    # ------------------------------------------------------------------ privacy
    def can_switch_privacy(self, mode: str) -> bool:
        """能否切换到 ``mode``。

        * ``heatmap_only``：需要渲染器（普通来源本来就走渲染器；ESP32 原始画面
          在本地解码后再交给渲染器）。
        * ``real_camera``：只有原始画面直通的来源（``--source esp32``）才支持。
        """
        if mode not in protocol.ALLOWED_PRIVACY:
            return False
        if mode == protocol.REAL_CAMERA:
            return self.passthrough
        return self.renderer is not None

    def set_privacy(self, mode: str, client: Optional[Client] = None) -> bool:
        """切换画面模式并广播给所有客户端；不合法时给请求方回一条 error。"""
        if not self.can_switch_privacy(mode):
            if client is not None:
                self._enqueue(client, protocol.error(f"当前画面源不支持 {mode or '该'} 模式"))
            return False
        if mode != self.privacy:
            self.privacy = mode
            # 旧帧内容与新模式不符，丢弃；下一帧会以新标记重新广播
            self._last_frame = None
            log.info("privacy mode -> %s (by %s)", mode, client.cid if client else "server")
        msg = protocol.privacy_state(self.privacy, self.hello_config())
        for c in list(self._clients.values()):
            self._enqueue(c, msg)
        return True

    def _heatmap_from_raw(self, raw: Any) -> bytes:
        """把原始画面（JPEG 字节 / 数组）交给渲染器转成脱敏热力图。"""
        return self.renderer.render(raw)

    def _enqueue(self, client: Client, msg: str) -> None:
        """有界队列：满则丢最旧的一条，保证采集/渲染永不被慢客户端拖住。"""
        if not client.alive:
            return
        q = client.queue
        try:
            q.put_nowait(msg)
        except asyncio.QueueFull:
            with contextlib.suppress(asyncio.QueueEmpty):
                q.get_nowait()
            client.dropped += 1
            self.frames_dropped += 1
            try:
                q.put_nowait(msg)
            except asyncio.QueueFull:
                pass

    # ------------------------------------------------------------------ loops
    async def _sensor_loop(self) -> None:
        period = 1.0 / max(0.1, float(self.cfg.sensor_hz))
        next_t = time.monotonic()
        while self._running:
            try:
                data = await asyncio.to_thread(self.sensors.read)
                self._sensor_seq += 1
                msg = protocol.sensors(self._sensor_seq, data)
                self._last_sensors = msg
                for client in list(self._clients.values()):
                    self._enqueue(client, msg)
                self._sensor_times.append(time.monotonic())
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("sensor loop error")
            next_t = await self._pace(next_t, period)

    async def _frame_loop(self) -> None:
        period = 1.0 / max(1.0, float(self.cfg.fps))
        next_t = time.monotonic()
        while self._running:
            try:
                active = [c for c in self._clients.values() if c.alive and not c.paused]
                if active:
                    raw = await asyncio.to_thread(self.source.read)
                    if raw is not None:
                        t0 = time.perf_counter()
                        if self.passthrough:
                            width = int(getattr(self.source, "width", self.cfg.width))
                            height = int(getattr(self.source, "height", self.cfg.height))
                            if self.privacy == protocol.REAL_CAMERA:
                                # 原始 JPEG 直接转发（可能已在来源里转正）
                                jpeg = bytes(raw)
                                render_ms = float(
                                    getattr(self.source, "last_render_ms", 0.0) or 0.0
                                )
                                del raw
                                raw_out = True
                            else:
                                # 隐私模式：在本地把原始画面渲染成热力图后再发
                                jpeg = await asyncio.to_thread(self._heatmap_from_raw, raw)
                                render_ms = (time.perf_counter() - t0) * 1000.0
                                del raw
                                width, height = self.cfg.width, self.cfg.height
                                raw_out = False
                        else:
                            jpeg = await asyncio.to_thread(self.renderer.render, raw)
                            render_ms = (time.perf_counter() - t0) * 1000.0
                            del raw  # 原始帧引用立即释放，绝不进入消息层
                            width, height = self.cfg.width, self.cfg.height
                            raw_out = False
                        self._frame_seq += 1
                        msg = protocol.frame(
                            self._frame_seq, jpeg, width, height, render_ms,
                            privacy=self.privacy,
                        )
                        self._last_frame = msg
                        self.frames_rendered += 1
                        if raw_out:
                            self.raw_frames_sent += 1
                        self._render_ms = (
                            render_ms
                            if self._render_ms == 0
                            else self._render_ms * 0.8 + render_ms * 0.2
                        )
                        self._frame_times.append(time.monotonic())
                        for client in active:
                            self._enqueue(client, msg)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("frame loop error")
            next_t = await self._pace(next_t, period)

    async def _stats_loop(self) -> None:
        while self._running:
            try:
                await asyncio.sleep(max(1.0, float(self.cfg.stats_interval)))
                msg = protocol.stats(
                    self.frame_rate,
                    self.sensor_rate,
                    len(self._clients),
                    sum(c.dropped for c in self._clients.values()),
                    self._render_ms,
                    int(time.monotonic() - self.started),
                    privacy=self.privacy,
                    raw_frames_sent=self.raw_frames_sent,
                )
                for client in list(self._clients.values()):
                    self._enqueue(client, msg)
                log.info(
                    "stats fps=%.1f sensors=%.2fHz clients=%d drop=%d render=%.1fms",
                    self.frame_rate, self.sensor_rate, len(self._clients),
                    sum(c.dropped for c in self._clients.values()), self._render_ms,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("stats loop error")

    @staticmethod
    async def _pace(next_t: float, period: float) -> float:
        delay = next_t - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
            return next_t + period
        # 落后时不补发积压帧，直接对齐到下一个周期，避免“追帧”造成卡顿
        return time.monotonic() + period

    # ------------------------------------------------------------------ metrics
    @staticmethod
    def _rate(times: deque, window: float = 5.0) -> float:
        """只统计最近 `window` 秒内的样本。

        deque 会保留历史样本，若直接按首尾计算，客户端断开后帧率会一直停在
        断开前的数值；按时间窗口过滤后，空闲时会自然回落到 0。
        """
        if len(times) < 2:
            return 0.0
        now = time.monotonic()
        recent = [t for t in times if now - t <= window]
        if len(recent) < 2:
            return 0.0
        span = recent[-1] - recent[0]
        return (len(recent) - 1) / span if span > 0 else 0.0

    @property
    def frame_rate(self) -> float:
        return self._rate(self._frame_times)

    @property
    def sensor_rate(self) -> float:
        return self._rate(self._sensor_times)

    def hello_config(self) -> Dict[str, Any]:
        sensors_info = self.sensors.describe() if hasattr(self.sensors, "describe") else {}
        hardware = sensors_info.get("hardware")
        sensors_real = bool(hardware and hardware.get("active"))
        video_real = self.passthrough
        raw_video = video_real and self.privacy == protocol.REAL_CAMERA
        video_info = (
            self.source.describe()
            if raw_video and hasattr(self.source, "describe")
            else self.renderer.describe()
        )
        return {
            "frame_fps": self.cfg.fps,
            "sensor_hz": self.cfg.sensor_hz,
            "image": video_info,
            "privacy": self.privacy,
            "source": type(self.source).__name__,
            "mode": "real" if (sensors_real or video_real) else "demo",
            "video": {
                "kind": "esp32-cam" if video_real else type(self.source).__name__,
                "real": video_real,
                "raw": raw_video,
                "modes": [
                    m for m in (protocol.REAL_CAMERA, protocol.PRIVACY_MODE)
                    if self.can_switch_privacy(m)
                ],
            },
            "hardware": hardware,
            "queue_max": self.cfg.client_queue,
        }


    def stats_snapshot(self) -> Dict[str, Any]:
        sensors_info = self.sensors.describe() if hasattr(self.sensors, "describe") else {}
        hardware = sensors_info.get("hardware")
        sensors_real = bool(hardware and hardware.get("active"))
        video_real = self.passthrough
        return {
            "ok": True,
            "proto": protocol.PROTO_VERSION,
            "mode": "real" if (sensors_real or video_real) else "demo",
            "source": type(self.source).__name__,
            "video": {
                "kind": "esp32-cam" if video_real else type(self.source).__name__,
                "real": video_real,
            },
            "sensors": sensors_info,
            "hardware_missing": (hardware or {}).get("missing", []),
            "frame_fps": round(self.frame_rate, 2),
            "sensor_hz": round(self.sensor_rate, 2),
            "clients": len(self._clients),
            "clients_detail": [
                {
                    "id": c.cid,
                    "name": c.name,
                    "paused": c.paused,
                    "sent": c.sent,
                    "dropped": c.dropped,
                }
                for c in self._clients.values()
            ],
            "frames_rendered": self.frames_rendered,
            "frames_dropped": self.frames_dropped,
            "render_ms": round(self._render_ms, 2),
            "uptime_s": int(time.monotonic() - self.started),
            "privacy": self.privacy,
            "raw_frames_sent": self.raw_frames_sent,
            "renderer": self.renderer.describe(),
        }


