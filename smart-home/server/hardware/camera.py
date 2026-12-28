"""ESP32-CAM → YOLO → 脱敏热力图（复用 ``esp32cam-usb-stream`` 的成熟管线）。

为什么复用而不是重写
--------------------
那条管线已经把顺序做对了：**先在原始帧上跑检测，再做破坏性热力图**，
否则 YOLO 在热力图上什么也看不见。它同时把 YOLO 放在独立子进程里，
渲染线程永远不会被推理拖住。

模块从 ``esp32cam-usb-stream/host`` 动态加载，需要该项目自带的虚拟环境
（``cv2`` + ``onnxruntime``）。在 smart-home 里用 ``scripts/server-real.sh``
启动时会自动选用那个解释器。

隐私：本类只向外提供 ``PrivacyFilter`` 渲染后的 JPEG；原始帧只在
``vision_pipeline`` 的渲染线程内部短暂存在，smart-home 的 Hub 用
``passthrough`` 直接转发这份热力图，不经过第二次渲染。
"""

from __future__ import annotations

import contextlib
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Sequence

DEFAULT_PROJECTS = (
    "/home/pi/.cline/data/workspaces/chat/esp32cam-usb-stream",
    str(Path.home() / "esp32cam-usb-stream"),
)


class Esp32CameraError(RuntimeError):
    """ESP32-CAM 管线不可用（缺依赖 / 缺模型 / 没插摄像头）。"""


def find_project_dir(explicit: str = "") -> Optional[Path]:
    """定位 esp32cam-usb-stream 项目目录。"""
    candidates = []
    if explicit:
        candidates.append(explicit)
    env = os.environ.get("ZHK_ESP32_DIR", "")
    if env:
        candidates.append(env)
    candidates.extend(DEFAULT_PROJECTS)
    for item in candidates:
        path = Path(item).expanduser()
        if (path / "host" / "esp32cam_link.py").is_file():
            return path
    return None


def load_pipeline_modules(project_dir: Path) -> Dict[str, Any]:
    """把 ``host`` 加入 sys.path 后导入管线模块（只导入一次）。"""
    host = str(project_dir / "host")
    if host not in sys.path:
        sys.path.insert(0, host)
    try:
        from esp32cam_link import Esp32CamLink          # type: ignore
        from privacy_filter import PrivacyFilter         # type: ignore
        from vision_pipeline import VisionPipeline       # type: ignore
    except Exception as exc:  # noqa: BLE001 - 缺 cv2/onnxruntime 时给出可执行提示
        raise Esp32CameraError(
            f"无法导入 ESP32-CAM 管线（{type(exc).__name__}: {exc}）。"
            " 需要 esp32cam-usb-stream/.venv（含 opencv-python、onnxruntime），"
            " 请用 scripts/server-real.sh 启动，或设置 ZHK_PYTHON 指向该解释器。"
        ) from exc
    return {
        "Esp32CamLink": Esp32CamLink,
        "PrivacyFilter": PrivacyFilter,
        "VisionPipeline": VisionPipeline,
    }


class Esp32CameraSource:
    """帧源接口：``read()`` 返回**已渲染的**热力图 JPEG（``passthrough``）。"""

    name = "esp32"
    passthrough = True

    def __init__(
        self,
        project_dir: Optional[Path] = None,
        port: Optional[str] = None,
        baud: int = 921600,
        model: str = "",
        imgsz: int = 256,
        classes: Optional[Sequence[int]] = (0,),
        conf: float = 0.35,
        detect_interval: float = 0.5,
        quality: int = 70,
        max_fps: float = 0.0,
        privacy_mode: str = "heatmap_boxes",
        colormap: str = "turbo",
        box_render: str = "blur",
        block: int = 6,
        width: int = 320,
        height: int = 240,
        logger: Callable[[str], None] = print,
    ) -> None:
        self.log = logger
        self.project_dir = project_dir or find_project_dir()
        if self.project_dir is None:
            raise Esp32CameraError(
                "找不到 esp32cam-usb-stream 项目（可用 --esp32-dir 指定）"
            )
        modules = load_pipeline_modules(self.project_dir)

        model_path = model or self._default_model(self.project_dir, imgsz)
        if model_path and not Path(model_path).is_file():
            raise Esp32CameraError(f"YOLO 模型不存在：{model_path}")

        self.model_path = model_path
        self.width = int(width)
        self.height = int(height)
        self.last_render_ms = 0.0
        self.detections = 0
        self._seq = 0
        self._last_frame_ts = 0.0
        self._lock = threading.Lock()
        self._closed = False

        privacy = modules["PrivacyFilter"](
            mode=privacy_mode,
            colormap=colormap,
            block=block,
            box_render=box_render,
            draw_banner=True,
            draw_legend=True,
        )
        self._link = modules["Esp32CamLink"](
            port=port or None, baud=int(baud), decode=True, logger=logger
        )
        self._vision = modules["VisionPipeline"](
            source=self._link,
            model=model_path or None,
            privacy=privacy,
            imgsz=int(imgsz),
            conf_thres=float(conf),
            classes=list(classes) if classes else None,
            detect_enabled=bool(model_path),
            detect_interval=max(0.0, float(detect_interval)),
            quality=max(20, min(95, int(quality))),
            max_fps=max(0.0, float(max_fps)),
            logger=logger,
        )
        self._link.start()
        self._vision.start()
        self.log(
            f"[camera] ESP32-CAM 已启动 · "
            f"port={getattr(self._link, 'port', None) or port or 'auto'} · "
            f"model={Path(model_path).name if model_path else '热力图-only'} · "
            f"mode={privacy_mode} · 只输出脱敏 JPEG"
        )

    # ------------------------------------------------------------------ api
    @staticmethod
    def _default_model(project_dir: Path, imgsz: int) -> str:
        models = project_dir / "models"
        for name in (f"yolov8n-{imgsz}.onnx", "yolov8n-320.onnx", "yolov8n-256.onnx"):
            path = models / name
            if path.is_file():
                return str(path)
        return ""

    def read(self) -> Optional[bytes]:
        """等待下一张处理好的热力图；超时返回 ``None``（Hub 跳过这一帧）。"""
        frame = self._vision.wait_frame(self._seq, timeout=1.0)
        if frame is None:
            return None
        with self._lock:
            self._seq = frame.seq
            self._last_frame_ts = time.monotonic()
            self.last_render_ms = float(frame.total_ms or 0.0)
            self.detections = len(frame.dets or [])
            if frame.width and frame.height:
                self.width, self.height = int(frame.width), int(frame.height)
        return frame.jpeg

    def describe(self) -> Dict[str, Any]:
        link = getattr(self._link, "stats", None)
        return {
            "kind": "esp32-cam",
            "project": str(self.project_dir),
            "model": Path(self.model_path).name if self.model_path else "",
            "mode": self._privacy_mode(),
            "port": getattr(self._link, "port", None),
            "frames": getattr(link, "frames", 0) if link else 0,
            "fps": getattr(link, "fps", 0.0) if link else 0.0,
            "detections": self.detections,
            "age_s": round(time.monotonic() - self._last_frame_ts, 1)
            if self._last_frame_ts else None,
            "out_size": [self.width, self.height],
            "privacy": "heatmap_only",
        }

    def _privacy_mode(self) -> str:
        return getattr(self._vision.privacy, "mode", "?")

    def close(self) -> None:
        """幂等关闭；任何一步失败都只记一行日志，绝不向外抛。

        端口被占用 / Ctrl-C / 初始化半途失败都会走到这里，
        所以这里不能再引用 ``__init__`` 的局部变量。
        """
        if self._closed:
            return
        self._closed = True
        for name, worker in (("vision", self._vision), ("link", self._link)):
            shutdown = getattr(worker, "shutdown", None)
            if not callable(shutdown):
                continue
            try:
                shutdown()
            except Exception as exc:  # noqa: BLE001
                self.log(
                    f"[camera] 关闭 {name} 时出错（已忽略）：{type(exc).__name__}: {exc}"
                )
        self._kill_infer_stragglers()

    def _kill_infer_stragglers(self) -> None:
        """兜底清理 YOLO 子进程。

        ``vision_pipeline`` 的看护线程在 shutdown 期间可能把刚退出的子进程
        “自动重启”一次（它读到子进程已退出就直接 ``_spawn()``，没先看 stop
        标志）。留下的孤儿进程会让 multiprocessing 在解释器退出时 join 等待，
        表现为：日志已经打印“已退出”，进程却卡住不退、端口仍被占。
        """
        procs = []
        infer = getattr(self._vision, "inference", None)
        proc = getattr(infer, "_proc", None) if infer is not None else None
        if proc is not None:
            procs.append(proc)
        with contextlib.suppress(Exception):
            import multiprocessing as mp

            for child in mp.active_children():
                if child not in procs:
                    procs.append(child)
        for child in procs:
            try:
                if not child.is_alive():
                    continue
                child.terminate()
                child.join(timeout=2.0)
                if child.is_alive():
                    child.kill()
                    child.join(timeout=1.0)
            except Exception as exc:  # noqa: BLE001
                self.log(f"[camera] 清理 YOLO 子进程时出错（已忽略）：{exc}")
