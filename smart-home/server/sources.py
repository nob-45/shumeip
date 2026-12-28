"""原始帧来源。

所有来源都只实现 `read()`，把**原始帧**交给 `HeatmapRenderer`；
WebSocket 层拿不到原始帧，也没有把原图编码发送的代码路径。

可用来源
--------
* ``synthetic``  —— 内置程序化场景（人形热源 + 窗光 + 小幅运动），无需硬件，默认。
* ``image``      —— 循环播放一张本地图片（同样经过热力图变换）。
* ``camera``     —— 本机 USB / CSI 摄像头（需要 OpenCV：``pip install opencv-python``）。
* ``mjpeg``      —— 从 ESP32-CAM 的 MJPEG 流取原始帧，例如
  ``--source mjpeg --mjpeg-url http://127.0.0.1:8080/stream``。
  （可用现有 `esp32cam-usb-stream` 项目的 `camera_server.py` 提供该地址。）
* ``esp32``      —— ESP32-CAM 经 USB 串口直连。默认仍在树莓派本地渲染热力图；
  用 ``--esp32-privacy real_camera``（或网页里的「实时画面」）才把摄像头原始
  JPEG 原样转发。``esp32cam-usb-stream`` 项目里的 ``host/esp32cam_link.py``
  提供收帧协议。
"""

from __future__ import annotations

import threading
import time
import urllib.request
from typing import Any, Dict, Optional

import numpy as np
from PIL import Image, ImageOps


class _Latest:
    """只保留最新值的线程安全槽位（丢旧保新，永不积压）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._value: Any = None
        self._ts = 0.0

    def set(self, value: Any) -> None:
        with self._lock:
            self._value = value
            self._ts = time.monotonic()

    def get(self, max_age: float = 2.0) -> Any:
        with self._lock:
            if time.monotonic() - self._ts > max_age:
                return None
            return self._value


class SyntheticSource:
    """程序化“客厅”场景：亮部来自窗光/人体，供演示 15fps 热力图。"""

    name = "synthetic"

    def __init__(self, width: int = 320, height: int = 240) -> None:
        self.width = width
        self.height = height
        self._t0 = time.monotonic()
        self._rng = np.random.default_rng(7)
        x = np.linspace(0.0, 1.0, width, dtype=np.float32)
        y = np.linspace(0.0, 1.0, height, dtype=np.float32)
        self._x, self._y = np.meshgrid(x, y)
        # 墙面 + 地板的静态亮度基底（数值仅在本地参与渲染）
        self._base = (34.0 + 26.0 * (1.0 - self._y) + 14.0 * self._x).astype(np.float32)

    def _blob(self, cx: float, cy: float, sx: float, sy: float, amp: float) -> np.ndarray:
        dx = (self._x - cx) / sx
        dy = (self._y - cy) / sy
        return amp * np.exp(-(dx * dx + dy * dy))

    def read(self):
        t = time.monotonic() - self._t0
        frame = self._base.copy()

        # 窗户光（右上角，缓慢呼吸）
        frame += self._blob(0.82, 0.20, 0.24, 0.30, 52.0 * (1.0 + 0.06 * np.sin(t * 0.7)))
        # 站立/坐着的人：身体 + 头部，轻微呼吸与位移
        cx = 0.33 + 0.09 * np.sin(t * 0.22)
        cy = 0.60 + 0.025 * np.sin(t * 0.9)
        frame += self._blob(cx, cy, 0.105, 0.235, 132.0 * (1.0 + 0.05 * np.sin(t * 2.0)))
        frame += self._blob(cx, cy - 0.20, 0.058, 0.075, 96.0)
        # 宠物/移动热源：反向缓慢移动
        px = 0.68 - 0.12 * np.sin(t * 0.3 + 1.2)
        py = 0.78 + 0.02 * np.sin(t * 1.6)
        frame += self._blob(px, py, 0.075, 0.06, 74.0)
        # 台灯
        frame += self._blob(0.12, 0.44, 0.07, 0.09, 38.0)

        frame += self._rng.normal(0.0, 2.2, frame.shape).astype(np.float32)
        return np.clip(frame, 0, 255).astype(np.uint8)

    def describe(self) -> Dict[str, Any]:
        return {"kind": self.name, "size": [self.width, self.height], "note": "程序化测试画面"}

    def close(self) -> None:
        pass


class ImageSource:
    """循环播放一张图片，并做轻微亮度呼吸，便于观察帧率。"""

    name = "image"

    def __init__(self, path: str, width: int = 320, height: int = 240) -> None:
        with Image.open(path) as im:
            base = ImageOps.fit(im.convert("L"), (width, height), method=Image.BILINEAR)
            self._base = np.asarray(base, dtype=np.int16).copy()
        self.width, self.height = width, height
        self._t0 = time.monotonic()

    def read(self):
        t = time.monotonic() - self._t0
        delta = int(8.0 * np.sin(t * 1.4))
        return np.clip(self._base + delta, 0, 255).astype(np.uint8)

    def describe(self) -> Dict[str, Any]:
        return {"kind": self.name, "size": [self.width, self.height]}

    def close(self) -> None:
        pass


class CameraSource:
    """本机摄像头（OpenCV，可选）。"""

    name = "camera"

    def __init__(self, index: int = 0, width: int = 320, height: int = 240) -> None:
        try:
            import cv2  # type: ignore
        except ImportError as exc:  # pragma: no cover
            raise RuntimeError(
                "未安装 OpenCV，无法使用 --source camera；"
                "请先 sudo apt install python3-opencv 或 pip install opencv-python"
            ) from exc
        self._cv2 = cv2
        self.cap = cv2.VideoCapture(index)
        if not self.cap.isOpened():
            raise RuntimeError(f"无法打开摄像头 /dev/video{index}")
        self.cap.set(cv2.CAP_PROP_FRAME_WIDTH, width)
        self.cap.set(cv2.CAP_PROP_FRAME_HEIGHT, height)
        self._latest = _Latest()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="camera-reader", daemon=True)
        self._thread.start()
        self.width, self.height = width, height

    def _run(self) -> None:
        cv2 = self._cv2
        while not self._stop.is_set():
            ok, bgr = self.cap.read()
            if not ok:
                time.sleep(0.05)
                continue
            rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
            self._latest.set(rgb)

    def read(self):
        return self._latest.get(max_age=1.5)

    def describe(self) -> Dict[str, Any]:
        return {"kind": self.name, "size": [self.width, self.height]}

    def close(self) -> None:
        self._stop.set()
        self.cap.release()


class MjpegSource:
    """从 HTTP MJPEG 流中提取原始 JPEG（例如 ESP32-CAM `/stream`）。"""

    name = "mjpeg"

    def __init__(self, url: str, width: int = 320, height: int = 240) -> None:
        self.url = url
        self.width, self.height = width, height
        self._latest = _Latest()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="mjpeg-reader", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            buf = bytearray()
            try:
                req = urllib.request.Request(
                    self.url, headers={"User-Agent": "zhk-heatmap/1.0"}
                )
                with urllib.request.urlopen(req, timeout=8) as resp:
                    while not self._stop.is_set():
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        buf.extend(chunk)
                        if len(buf) > 4_000_000:      # 防止异常流无限增长
                            del buf[:-2_000_000]
                        self._extract(buf)
            except Exception:
                if self._stop.is_set():
                    break
                time.sleep(1.5)

    def _extract(self, buf: bytearray) -> None:
        while True:
            start = buf.find(b"\xff\xd8")          # SOI
            if start < 0:
                if len(buf) > 1:
                    del buf[:-1]
                return
            end = buf.find(b"\xff\xd9", start + 2)  # EOI
            if end < 0:
                if start > 0:
                    del buf[:start]
                return
            jpeg = bytes(buf[start : end + 2])
            del buf[: end + 2]
            if len(jpeg) > 512:
                self._latest.set(jpeg)              # 原始 JPEG 只留在内存

    def read(self):
        return self._latest.get(max_age=2.0)

    def describe(self) -> Dict[str, Any]:
        return {"kind": self.name, "url": self.url, "size": [self.width, self.height]}

    def close(self) -> None:
        self._stop.set()


class Esp32RawSource:
    """ESP32-CAM 直连：把摄像头原始 JPEG 直接交给前端（不脱敏、不渲染热力图）。

    与 :class:`server.hardware.camera.Esp32CameraSource` 的区别
    ------------------------------------------------------------
    那个类跑的是「YOLO 检测 + 隐私过滤」管线，输出热力图；本类只做串口收帧，
    ``read()`` 返回摄像头自己编码的 JPEG，字节完全不动，所以画面上看到的是
    真实画面。``privacy = "real_camera"`` 让协议层可以如实标记帧内容。

    依赖很轻：只需要 pyserial（``esp32cam_link`` 用 Pillow 解码取尺寸）。
    """

    name = "esp32-raw"
    passthrough = True
    #: 默认先进隐私模式（本地渲染热力图）；想看原图时由前端/接口切到 real_camera
    privacy = "heatmap_only"

    def __init__(
        self,
        project_dir: Optional[str] = None,
        port: Optional[str] = None,
        baud: int = 921600,
        width: int = 320,
        height: int = 240,
        rotate: int = 0,
        privacy: str = "heatmap_only",
        logger=print,
    ) -> None:
        import sys

        from .hardware.camera import find_project_dir

        project = find_project_dir(project_dir or "")
        if project is None:
            raise SystemExit(
                "找不到 esp32cam-usb-stream 项目（用 --esp32-dir 指定项目根目录）"
            )
        host = str(project / "host")
        if host not in sys.path:
            sys.path.insert(0, host)
        try:
            from esp32cam_link import Esp32CamLink          # type: ignore
        except Exception as exc:  # noqa: BLE001
            raise SystemExit(
                f"无法导入 esp32cam_link（{type(exc).__name__}: {exc}）；"
                "需要 pyserial：pip install pyserial"
            ) from exc

        self.log = logger
        self.project_dir = project
        self.width, self.height = width, height
        #: 帧内容标记：heatmap_only（默认，本地渲染热力图）/ real_camera（原始画面直通）
        self.privacy = privacy if privacy in ("heatmap_only", "real_camera") else "heatmap_only"
        #: 摄像头装反/装侧时的画面旋转（0/90/180/270，逆时针）
        self.rotate = int(rotate or 0) % 360
        if self.rotate not in (0, 90, 180, 270):
            self.rotate = 0
        self._seq = 0
        self._last_frame_ts = 0.0
        self._link = Esp32CamLink(port=port or None, baud=baud, decode=True, logger=logger)
        self._link.start()
        self.log(f"[camera] ESP32-CAM 原始画面：{self._link.port or '自动探测'} @ {baud}"
                 + (f"，旋转 {self.rotate}°" if self.rotate else ""))

    # ------------------------------------------------------------------ 帧接口
    def _rotate(self, jpeg: bytes) -> bytes:
        """按 ``rotate`` 把画面转正（旋转后重新编码为 JPEG，仍是无损观感的原图）。"""
        import io as _io

        from PIL import Image

        with Image.open(_io.BytesIO(jpeg)) as img:
            turned = img.rotate(self.rotate, expand=True)
        buf = _io.BytesIO()
        turned.save(buf, "JPEG", quality=88, subsampling=2)
        self.width, self.height = turned.size
        return buf.getvalue()

    def read(self) -> Optional[bytes]:
        """等待下一张原始 JPEG；超时返回 ``None``（Hub 跳过这一轮）。"""
        frame = self._link.wait_frame(self._seq, timeout=1.0)
        if frame is None:
            return None
        self._seq, jpeg = frame
        stats = getattr(self._link, "stats", None)
        if stats is not None and stats.last_width and stats.last_height:
            self.width, self.height = int(stats.last_width), int(stats.last_height)
        if self.rotate:
            jpeg = self._rotate(jpeg)
        self._last_frame_ts = time.monotonic()
        return jpeg

    def describe(self) -> Dict[str, Any]:
        stats = getattr(self._link, "stats", None)
        return {
            "kind": "esp32-cam",
            "raw": True,
            "project": str(self.project_dir),
            "port": getattr(self._link, "port", None),
            "frames": int(getattr(stats, "frames", 0) or 0),
            "fps": float(getattr(stats, "fps", 0.0) or 0.0),
            "size": [self.width, self.height],
            "banner": getattr(stats, "banner", ""),
            "rotate": self.rotate,
            "privacy": self.privacy,
        }

    def close(self) -> None:
        shutdown = getattr(self._link, "shutdown", None)
        if callable(shutdown):
            try:
                shutdown()
            except Exception as exc:  # noqa: BLE001
                self.log(f"[camera] 关闭串口时出错（已忽略）：{exc}")


def build_source(args) -> Any:
    """根据命令行参数创建帧源。"""
    kind = (args.source or "synthetic").lower()
    if kind == "synthetic":
        return SyntheticSource(args.width, args.height)
    if kind == "image":
        path = args.image or "public/img/living-room.jpg"
        return ImageSource(path, args.width, args.height)
    if kind == "camera":
        return CameraSource(args.camera, args.width, args.height)
    if kind == "mjpeg":
        if not args.mjpeg_url:
            raise SystemExit("--source mjpeg 需要同时提供 --mjpeg-url")
        return MjpegSource(args.mjpeg_url, args.width, args.height)
    if kind in ("esp32", "esp32-raw"):
        return Esp32RawSource(
            project_dir=getattr(args, "esp32_dir", "") or None,
            port=getattr(args, "esp32_port", "") or None,
            baud=int(getattr(args, "esp32_baud", 921600)),
            width=args.width,
            height=args.height,
            rotate=int(getattr(args, "esp32_rotate", 0) or 0),
            privacy=str(getattr(args, "esp32_privacy", "heatmap_only") or "heatmap_only"),
        )
    raise SystemExit(
        f"未知帧源：{kind}（可选 synthetic / image / camera / mjpeg / esp32）"
    )


def parse_classes(spec: str):
    """``"0"`` / ``"0,15"`` / ``"person"`` / ``"all"`` → class id 列表（或 None）。"""
    text = (spec or "").strip().lower()
    if not text or text == "all":
        return None
    names = {"person": 0, "bicycle": 1, "car": 2, "cat": 15, "dog": 16}
    out = []
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        if part in names:
            out.append(names[part])
        else:
            out.append(int(part))
    return out or None


def _privacy_colormap(name: str) -> str:
    """smart-home 的色板名 → PrivacyFilter 认识的 colormap（不支持就退回 turbo）。"""
    supported = {"turbo", "jet", "rainbow", "inferno", "magma", "hot", "bone", "viridis"}
    value = (name or "").strip().lower()
    return value if value in supported else "turbo"


def build_real_source(args, logger=print):
    """``--real``：优先 ESP32-CAM + YOLO 管线；不可用则回退到 ``--source``。

    返回 ``(source, is_real)``。回退时会在启动日志里写清原因，绝不静默换成
    仿真画面。
    """
    from .hardware.camera import Esp32CameraError, Esp32CameraSource, find_project_dir

    try:
        project = find_project_dir(args.esp32_dir)
        if project is None:
            raise Esp32CameraError(
                "找不到 esp32cam-usb-stream（用 --esp32-dir 指定项目根目录）"
            )
        port = args.esp32_port or None
        if port is None:
            # 自动探测，但避开已被水位传感器占用的串口
            import sys

            sys.path.insert(0, str(project / "host"))
            from esp32cam_link import candidate_ports  # type: ignore

            ports = [p for p in candidate_ports() if p != args.water_port]
            port = ports[0] if ports else None
        source = Esp32CameraSource(
            project_dir=project,
            port=port,
            baud=args.esp32_baud,
            model=args.esp32_model,
            imgsz=args.esp32_imgsz,
            classes=parse_classes(args.esp32_classes),
            conf=args.esp32_conf,
            detect_interval=args.esp32_detect_interval,
            quality=args.esp32_quality,
            max_fps=args.esp32_max_fps,
            privacy_mode=args.privacy_mode,
            colormap=_privacy_colormap(args.colormap),
            box_render=args.box_render,
            block=args.block,
            width=args.width,
            height=args.height,
            logger=logger,
        )
        return source, True
    except Exception as exc:  # noqa: BLE001 - 摄像头缺失不应阻止整个服务启动
        logger(f"[camera] ESP32-CAM 不可用：{exc}")
        logger(f"[camera] 回退到 --source {args.source}（画面仍由本地渲染器脱敏）")
        return build_source(args), False


