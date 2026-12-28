"""WebSocket 消息协议（前后端共用契约，见 docs 里的字段说明）。

所有消息都是 JSON 文本帧：

* ``hello``    连接建立后服务端第一条消息（协议版本 / 推流参数 / 隐私声明）
* ``sensors``  1 Hz 环境数据
* ``frame``    实时画面（`img` 是 `data:image/jpeg;base64,...`）。默认 ``heatmap_only``
  （脱敏热力图）；用 ``--source esp32`` 直连摄像头时标记为 ``real_camera``。
* ``stats``    5 秒一次的服务端统计（帧率 / 丢弃数 / 原始帧外发数）
* ``privacy``  画面模式发生切换时广播（``real_camera`` ↔ ``heatmap_only``）
* ``pong``     对客户端 `{"type":"ping"}` 的回应（用于 RTT）

客户端可发：`ping` / `pause` / `resume` / `hello`（可选）/
`{"type":"set_privacy","mode":"real_camera"|"heatmap_only"}`（切换画面模式）。
"""

from __future__ import annotations

import base64
import json
import time
from typing import Any, Dict

PROTO_VERSION = 1
PRIVACY_MODE = "heatmap_only"
REAL_CAMERA = "real_camera"
ALLOWED_PRIVACY = {PRIVACY_MODE, REAL_CAMERA}
FORBIDDEN_FRAME_FIELDS = {"raw", "raw_b64", "rgb", "bgr", "pixels", "original", "image_raw"}


def now_ms() -> int:
    return int(time.time() * 1000)


def dumps(obj: Dict[str, Any]) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def hello(client_id: str, config: Dict[str, Any], privacy: str = PRIVACY_MODE) -> str:
    _check_privacy(privacy)
    return dumps(
        {
            "type": "hello",
            "proto": PROTO_VERSION,
            "server": "zhihu-kang",
            "ts": now_ms(),
            "client_id": client_id,
            "privacy": privacy,
            "config": config,
            "features": ["sensors", "heatmap", "real-camera", "pause", "ping"],
        }
    )


def sensors(seq: int, data: Dict[str, Any]) -> str:
    return dumps({"type": "sensors", "seq": seq, "ts": now_ms(), "data": data})


def frame(
    seq: int,
    jpeg: bytes,
    width: int,
    height: int,
    render_ms: float,
    privacy: str = PRIVACY_MODE,
) -> str:
    """构造帧消息。

    这是唯一会把图像数据交给 websockets 的函数。默认只接受 **渲染器输出**
    的脱敏热力图；``privacy="real_camera"`` 表示调用方已显式选择直连摄像头
    （``--source esp32``），此时转发的是摄像头原始 JPEG。无论哪种模式，
    `assert_heatmap_frame()` 都会拒绝包含原始像素字段的消息。
    """
    _check_privacy(privacy)
    b64 = base64.b64encode(jpeg).decode("ascii")
    msg = {
        "type": "frame",
        "seq": seq,
        "ts": now_ms(),
        "format": "jpeg",
        "w": width,
        "h": height,
        "bytes": len(jpeg),
        "render_ms": round(render_ms, 2),
        "privacy": privacy,
        "img": f"data:image/jpeg;base64,{b64}",
    }
    assert_heatmap_frame(msg)
    return dumps(msg)


def stats(
    frame_fps: float,
    sensor_hz: float,
    clients: int,
    dropped: int,
    render_ms: float,
    uptime_s: int,
    privacy: str = PRIVACY_MODE,
    raw_frames_sent: int = 0,
) -> str:
    _check_privacy(privacy)
    return dumps(
        {
            "type": "stats",
            "ts": now_ms(),
            "frame_fps": round(frame_fps, 2),
            "sensor_hz": round(sensor_hz, 2),
            "clients": clients,
            "dropped": dropped,
            "render_ms": round(render_ms, 2),
            "uptime_s": uptime_s,
            "privacy": privacy,
            # heatmap_only 模式下结构性保证恒为 0；real_camera 模式即已发送的帧数
            "raw_frames_sent": int(raw_frames_sent),
        }
    )


def privacy_state(privacy: str, config: Dict[str, Any] | None = None) -> str:
    """画面模式切换广播：``heatmap_only``（本地热力图）或 ``real_camera``（原始画面）。"""
    _check_privacy(privacy)
    msg: Dict[str, Any] = {
        "type": "privacy",
        "proto": PROTO_VERSION,
        "ts": now_ms(),
        "privacy": privacy,
        "features": ["sensors", "heatmap", "real-camera", "pause", "ping"],
    }
    if config is not None:
        msg["config"] = config
    return dumps(msg)


def pong(client_ts: Any, clients: int) -> str:
    return dumps({"type": "pong", "ts": client_ts, "server_ts": now_ms(), "clients": clients})


def error(message: str) -> str:
    return dumps({"type": "error", "ts": now_ms(), "message": message})


def assert_heatmap_frame(msg: Dict[str, Any]) -> None:
    """隐私断言：帧消息只能携带声明为 heatmap_only / real_camera 的 JPEG。

    ``real_camera`` 仅在显式选择直连摄像头（``--source esp32``）时出现，
    此时转发的是摄像头 JPEG 本身；任何模式下都不允许出现原始像素数组。
    """
    if msg.get("privacy") not in ALLOWED_PRIVACY:
        raise AssertionError("frame message must be marked heatmap_only or real_camera")
    img = msg.get("img")
    if not isinstance(img, str) or not img.startswith("data:image/jpeg;base64,"):
        raise AssertionError("frame message must carry a base64 JPEG image")
    forbidden = FORBIDDEN_FRAME_FIELDS.intersection(msg)
    if forbidden:
        raise AssertionError(f"frame message contains raw image fields: {sorted(forbidden)}")


def _check_privacy(value: str) -> None:
    if value not in ALLOWED_PRIVACY:
        raise ValueError(f"未知隐私标记 {value!r}，可选：{sorted(ALLOWED_PRIVACY)}")
