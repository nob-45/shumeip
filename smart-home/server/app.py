"""服务入口：WebSocket 推流 + 可选静态站点 + 健康检查。

用法::

    # 只跑推流服务（前端用 vite dev server）
    python3 -m server --source synthetic

    # 直接托管构建产物：浏览器打开 http://<pi>:8080/
    npm run build
    python3 -m server --web-root dist

隐私边界
--------
本进程只有一条图像出口：``Hub`` 里的 ``protocol.frame()``，参数是
``HeatmapRenderer.render()`` 的 JPEG 输出。没有任何分支能把原始帧写进 WebSocket。

鉴权
----
``--token`` 非空时，客户端必须连接 ``/ws?token=...``；可用
``--allow-origin`` 限定浏览器来源（默认 ``*``，仅适用于可信局域网）。
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import functools
import hmac
import json
import logging
import os
import signal
import socket
import ssl
import sys
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import parse_qs, urlsplit

from . import __version__, protocol
from .heatmap import HeatmapRenderer
from .hub import Hub
from .sensors import SensorHub
from .sources import build_real_source, build_source

try:  # websockets >= 13 的新 asyncio 实现
    from websockets.asyncio.server import ServerConnection, serve
except Exception:  # pragma: no cover - 兼容旧版
    from websockets import serve  # type: ignore
    ServerConnection = Any  # type: ignore

LOG = logging.getLogger("zhk")

#: 未接入时自动降级为仿真值的“可选通道”：旧版/未接的温湿度与水位就在这里。
#: 它们缺失只提示一次，不算错误，也不影响雷达与画面。
OPTIONAL_CHANNELS = {
    "env": "温湿度/CO（SHT40+ADS1115）",
    "water": "水位（A02YYUW）",
}
DISABLED_HINT = "已禁用（命令行参数）"


def safe_close(label: str, fn: Any) -> None:
    """退出阶段的安全关闭：单步失败只记一行日志，绝不把异常抛给调用方。

    端口被占用、Ctrl-C、硬件初始化半途失败都会走到这里，
    关闭顺序里任何一环出错都不应该让进程以 traceback 退出。
    """
    try:
        fn()
    except Exception as exc:  # noqa: BLE001
        LOG.warning("关闭 %s 时出错（已忽略）：%s: %s", label, type(exc).__name__, exc)


def build_tls_context(cert: str, key: str) -> Optional[ssl.SSLContext]:
    """按 --tls-cert/--tls-key 构造 TLS 上下文；缺一个就返回 None（保持明文）。

    浏览器只在安全上下文（https/wss、localhost、或被显式放行的源）里允许
    ``getUserMedia``，所以「用本机摄像头」这条需求在内网 IP 访问时必须加密，
    或者用 ``--unsafely-treat-insecure-origin-as-secure`` 放行该源。
    """
    if not cert or not key:
        if cert or key:
            LOG.warning("--tls-cert 与 --tls-key 需要同时给出，已按明文启动")
        return None
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    try:
        ctx.load_cert_chain(certfile=cert, keyfile=key)
    except (OSError, ssl.SSLError) as exc:
        LOG.error("证书加载失败（%s / %s）：%s", cert, key, exc)
        raise
    return ctx


# --------------------------------------------------------------------------- args
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python3 -m server",
        description="树莓派实时传感器 + 脱敏热力图 WebSocket 服务（只发热力图，不发原始视频）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    net = p.add_argument_group("网络")
    net.add_argument("--host", default="0.0.0.0", help="监听地址")
    net.add_argument("--port", type=int, default=8000, help="WebSocket 端口")
    net.add_argument("--path", default="/ws", help="WebSocket 路径")
    net.add_argument("--token", default=os.environ.get("ZHK_WS_TOKEN", ""),
                     help="连接令牌（也可用环境变量 ZHK_WS_TOKEN）")
    net.add_argument("--allow-origin", default="*",
                     help="允许的浏览器 Origin，逗号分隔；* 表示不校验")
    net.add_argument("--web-root", default="", help="静态站点目录（如 dist），空则不起 HTTP")
    net.add_argument("--http-port", type=int, default=8080, help="静态站点明文端口（0=不开明文）")
    net.add_argument("--https-port", type=int, default=0,
                     help="静态站点 HTTPS 端口（0=复用 --http-port）；启用 TLS 后"
                          "明文端口不再监听，「本机摄像头」走这个 https 地址")
    net.add_argument("--tls-cert", default="",
                     help="HTTPS/WSS 证书（PEM）；与 --tls-key 同时给出才启用加密，"
                          "证书可用 scripts/make-cert.sh 生成")
    net.add_argument("--tls-key", default="", help="HTTPS/WSS 私钥（PEM），配合 --tls-cert")

    src = p.add_argument_group("帧源")
    src.add_argument("--source", default="synthetic",
                     choices=["synthetic", "image", "camera", "mjpeg", "esp32"],
                     help="原始帧来源；esp32 = 直连 ESP32-CAM 并转发原始 JPEG（真实画面，不做热力图）")
    src.add_argument("--image", default="", help="--source image 时的图片路径")
    src.add_argument("--camera", type=int, default=0, help="--source camera 时的设备号")
    src.add_argument("--mjpeg-url", default="", help="--source mjpeg 时的 MJPEG 地址")

    img = p.add_argument_group("热力图")
    img.add_argument("--width", type=int, default=320, help="输出宽度")
    img.add_argument("--height", type=int, default=240, help="输出高度")
    img.add_argument("--block", type=int, default=8, help="马赛克块大小，越大越不可逆")
    img.add_argument("--quality", type=int, default=55, help="JPEG 质量（20-95）")
    img.add_argument("--colormap", default="turbo", choices=["turbo", "inferno", "jet", "ice"])
    img.add_argument("--fps", type=float, default=15.0, help="热力图帧率")
    img.add_argument("--sensor-hz", type=float, default=1.0, help="传感器推送频率")

    sen = p.add_argument_group("传感器桥接（可选，缺省用内置仿真）")
    sen.add_argument("--serial-json", default="", help="串口 JSON 行协议，如 /dev/ttyUSB0")
    sen.add_argument("--serial-baud", type=int, default=115200)
    sen.add_argument("--sensor-file", default="", help="JSON 文件传感器快照路径")

    hw = p.add_argument_group("真实硬件（--real 启用；缺哪路就逐项回退仿真）")
    hw.add_argument("--real", action="store_true",
                    help="接入树莓派真实硬件：LD2410B 雷达 + SHT40/ADS1115 + A02YYUW 水位 + ESP32-CAM")
    hw.add_argument("--no-sim-fallback", action="store_true",
                    help="所有真实硬件都不可用时直接退出（默认逐项回退，并在 JSON 里标注）")
    hw.add_argument("--no-radar", action="store_true", help="禁用 LD2410B 雷达")
    hw.add_argument("--no-env", action="store_true", help="禁用 I2C 温湿度/CO")
    hw.add_argument("--no-water", action="store_true", help="禁用超声波水位")
    hw.add_argument("--radar-port", default="/dev/serial0", help="雷达串口")
    hw.add_argument("--radar-baud", type=int, default=256000)
    hw.add_argument("--i2c-bus", type=int, default=0, help="I2C 总线号，0=自动探测")
    hw.add_argument("--sht40-addr", type=lambda s: int(s, 0), default=0x44)
    hw.add_argument("--co-driver", default="auto", choices=["auto", "ads1115", "none"],
                    help="CO 采集方式：ADS1115+MQ-7 或关闭")
    hw.add_argument("--ads-addr", type=lambda s: int(s, 0), default=0,
                    help="ADS1115 地址，0=自动探测 0x48-0x4B")
    hw.add_argument("--co-channel", type=int, default=0, help="ADS1115 通道 0-3")
    hw.add_argument("--co-r0", type=float, default=10.0, help="MQ-7 R0（kΩ，洁净空气标定）")
    hw.add_argument("--co-rl", type=float, default=10.0, help="MQ-7 负载电阻（kΩ）")
    hw.add_argument("--co-vc", type=float, default=5.0, help="MQ-7 供电电压（V）")
    hw.add_argument("--co-divider", type=float, default=1.0,
                    help="分压比：ADC 读数 × 该值 = MQ-7 输出电压")
    hw.add_argument("--water-port", default="/dev/ttyUSB0", help="A02YYUW 串口")
    hw.add_argument("--water-baud", type=int, default=9600)
    hw.add_argument("--tank-depth-cm", type=float, default=30.0, help="水箱深度（传感器到箱底）")
    hw.add_argument("--water-offset-cm", type=float, default=0.0, help="传感器高出箱口的距离")
    hw.add_argument("--tank-litres", type=float, default=5.0, help="满箱水量（L）")
    hw.add_argument("--esp32-dir", default="", help="esp32cam-usb-stream 目录，空=自动探测")
    hw.add_argument("--esp32-port", default="", help="ESP32-CAM 串口，空=自动探测")
    hw.add_argument("--esp32-baud", type=int, default=921600)
    hw.add_argument("--esp32-model", default="", help="YOLO ONNX，空=用 <项目>/models/yolov8n-<imgsz>.onnx")
    hw.add_argument("--esp32-imgsz", type=int, default=256)
    hw.add_argument("--esp32-classes", default="0", help="COCO 类别白名单，0=仅人形")
    hw.add_argument("--esp32-conf", type=float, default=0.35)
    hw.add_argument("--esp32-detect-interval", type=float, default=0.5)
    hw.add_argument("--esp32-quality", type=int, default=70, help="热力图 JPEG 质量")
    hw.add_argument("--esp32-max-fps", type=float, default=0.0)
    hw.add_argument("--esp32-rotate", type=int, default=0, choices=[0, 90, 180, 270],
                    help="--source esp32 时把画面转正（逆时针角度）")
    hw.add_argument("--esp32-privacy", default="heatmap_only",
                    choices=["heatmap_only", "real_camera"],
                    help="--source esp32 的初始画面模式：heatmap_only=本地热力图（默认），"
                         "real_camera=原始画面；运行中可在网页里切换")
    hw.add_argument("--privacy-mode", default="heatmap_boxes",
                    choices=["heatmap", "heatmap_boxes", "thermal", "pixelate", "blur"],
                    help="ESP32 管线的脱敏模式（heatmap=纯热力图，不含检测框）")
    hw.add_argument("--box-render", default="blur", choices=["blur", "clear", "heat", "black"],
                    help="检测窗绘制方式（默认模糊）")

    srv = p.add_argument_group("服务调优")
    srv.add_argument("--client-queue", type=int, default=2, help="每客户端帧队列长度（背压）")
    srv.add_argument("--stats-interval", type=float, default=5.0, help="stats 消息间隔（秒）")
    srv.add_argument("--log-level", default="INFO",
                     choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    srv.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return p


# ------------------------------------------------------------------------ helpers
def local_ip() -> str:
    """尽力找出局域网 IP（UDP connect 不会真的发包）。"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("192.168.1.1", 9))
        return sock.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        sock.close()


def authorize(path: str, headers: Any, cfg: argparse.Namespace) -> Tuple[bool, str]:
    """校验路径 / 令牌 / Origin。返回 (ok, 拒绝原因)。"""
    parsed = urlsplit(path or "")
    if parsed.path.rstrip("/") != cfg.path.rstrip("/"):
        return False, "not found"
    if cfg.token:
        supplied = (parse_qs(parsed.query).get("token") or [""])[0]
        if not hmac.compare_digest(supplied, cfg.token):
            return False, "invalid token"
    allowed = (cfg.allow_origin or "*").strip()
    if allowed != "*":
        origin = ""
        if headers is not None:
            with contextlib.suppress(Exception):
                origin = headers.get("Origin") or ""
        allowed_list = [o.strip() for o in allowed.split(",") if o.strip()]
        if origin and origin not in allowed_list:
            return False, "origin not allowed"
    return True, ""


class StaticHandler(SimpleHTTPRequestHandler):
    """`/health` 与 `/stats` 返回 JSON，其余路径走静态文件。"""

    server_version = f"zhk/{__version__}"
    hub: Optional[Hub] = None

    def do_GET(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        if path in ("/health", "/stats"):
            hub = self.server.hub  # type: ignore[attr-defined]
            if hub is None:
                self.send_error(503, "hub not ready")
                return
            snapshot = hub.stats_snapshot()
            # 前端据此在“静态站点端口 ≠ WebSocket 端口”时自动发现正确地址
            snapshot["ws_port"] = getattr(self.server, "ws_port", None)
            snapshot["ws_path"] = getattr(self.server, "ws_path", "/ws")
            body = json.dumps(snapshot, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)
            return
        super().do_GET()

    def end_headers(self) -> None:
        path = urlsplit(self.path).path
        if path in ("/", "/index.html") or path.endswith(".html"):
            self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def log_message(self, fmt: str, *args: Any) -> None:  # 静态资源不刷屏
        LOG.debug("http %s %s", self.address_string(), fmt % args)


def start_http(root: Path, port: int, host: str, hub: Hub, ws_port: int, ws_path: str,
               tls: Optional[ssl.SSLContext] = None) -> ThreadingHTTPServer:
    handler = functools.partial(StaticHandler, directory=str(root))
    httpd = ThreadingHTTPServer((host, port), handler)
    if tls is not None:  # 先包 socket 再起线程，否则握手会落在明文监听上
        httpd.socket = tls.wrap_socket(httpd.socket, server_side=True)
    httpd.daemon_threads = True
    httpd.hub = hub  # type: ignore[attr-defined]
    httpd.ws_port = ws_port  # type: ignore[attr-defined]
    httpd.ws_path = ws_path  # type: ignore[attr-defined]
    threading.Thread(target=httpd.serve_forever, name="zhk-http", daemon=True).start()
    return httpd


# ------------------------------------------------------------------------- server
async def run(cfg: argparse.Namespace) -> int:
    renderer = HeatmapRenderer(
        width=cfg.width,
        height=cfg.height,
        block=cfg.block,
        quality=cfg.quality,
        colormap=cfg.colormap,
    )
    hardware = None
    video_real = False
    if cfg.real:
        from .hardware import HardwareBundle

        # 三个开关统一成 HardwareBundle 认识的 enable_* 形式
        cfg.enable_radar = not cfg.no_radar
        cfg.enable_env = not cfg.no_env
        cfg.enable_water = not cfg.no_water
        hardware = HardwareBundle(cfg, logger=lambda msg: LOG.info("%s", msg))
        LOG.info("真实硬件：%s", hardware.summary())
        hardware.wait_first(1.5)
        degraded = []
        for item in hardware.missing():
            channel = item["channel"]
            if item["error"] == DISABLED_HINT:
                LOG.debug("通道 %s 已按命令行参数关闭", channel)
                continue
            if channel in OPTIONAL_CHANNELS:
                degraded.append(f"{OPTIONAL_CHANNELS[channel]}：{item['error']}")
                continue
            LOG.warning("硬件未就绪 · %s(%s)：%s",
                        channel, item["device"], item["error"])
        if degraded:
            # 旧版/未接的温湿度与水位属于预期情况：提示一次即可，不当成故障
            LOG.info(
                "可选通道降级为仿真值（不影响其它通道，接上后自动恢复）：%s",
                "；".join(degraded),
            )
        if not hardware.active:
            if cfg.no_sim_fallback:
                LOG.error("没有任何真实传感器可用（--no-sim-fallback）")
                safe_close("真实硬件", hardware.close)
                return 2
            LOG.warning("真实传感器均未就绪，先按仿真数据推送；接上后会自动切换，无需重启")

    sensors = SensorHub(
        cfg.serial_json or None,
        cfg.serial_baud,
        cfg.sensor_file or None,
        hardware=hardware,
    )
    if cfg.real and str(cfg.source).lower() not in ("esp32", "esp32-raw"):
        source, video_real = build_real_source(cfg, logger=lambda msg: LOG.info("%s", msg))
        if not video_real:
            LOG.warning("摄像头未接入，画面先按仿真热力图推送（传感器不受影响）")
    else:
        source = build_source(cfg)
        if cfg.real:
            LOG.info(
                "画面来源=ESP32-CAM（--source %s，初始模式 %s）；"
                "热力图由树莓派本地渲染，另可在网页切换到原始画面",
                cfg.source,
                getattr(cfg, "esp32_privacy", "heatmap_only"),
            )
    # 帧内容标记交给 Hub 判断；此处同步 video_real 供启动日志使用
    if str(getattr(source, "privacy", protocol.PRIVACY_MODE)) == protocol.REAL_CAMERA:
        video_real = True
    hub = Hub(cfg, source, renderer, sensors)

    tls: Optional[ssl.SSLContext] = None
    if cfg.tls_cert or cfg.tls_key:
        try:
            tls = build_tls_context(cfg.tls_cert, cfg.tls_key)
        except (OSError, ssl.SSLError) as exc:
            LOG.error("TLS 未启用：%s（可用 scripts/make-cert.sh 重新生成证书）", exc)
            safe_close("画面源", source.close)
            safe_close("传感器", sensors.close)
            return 2

    # 页面端口：启用 TLS 时只开 https（同一端口无法同时接受明文与 TLS 握手）；
    # 未启用 TLS 时按原样开明文 http。--https-port 不填则直接复用 --http-port。
    pages: list[tuple[int, str]] = []
    if tls is not None:
        https_port = int(getattr(cfg, "https_port", 0) or 0) or int(cfg.http_port or 0)
        if https_port <= 0:
            LOG.error("启用 TLS 后需要一个页面端口（--https-port 或 --http-port）")
            safe_close("画面源", source.close)
            safe_close("传感器", sensors.close)
            return 2
        pages.append((https_port, "https"))
        if cfg.http_port > 0 and cfg.http_port != https_port:
            LOG.info("已启用 TLS：明文端口 %d 不再监听，请改用 https://<IP>:%d/",
                     cfg.http_port, https_port)
    elif cfg.http_port > 0:
        pages.append((cfg.http_port, "http"))

    httpds: list[ThreadingHTTPServer] = []
    if cfg.web_root:
        root = Path(cfg.web_root).expanduser().resolve()
        if not (root / "index.html").is_file():
            LOG.error("--web-root %s 里没有 index.html，请先 npm run build", root)
            safe_close("画面源", source.close)
            safe_close("传感器", sensors.close)
            return 2
        for port, label in pages:
            try:
                httpds.append(start_http(root, port, cfg.host, hub, cfg.port, cfg.path,
                                         tls=tls if label == "https" else None))
            except OSError as exc:
                # 端口被占用（很常见：上一次的服务还没退干净）不应该带 traceback 崩掉
                LOG.error(
                    "%s 端口 %s:%d 无法监听：%s（被占用时换个 --http-port/--https-port）",
                    label, cfg.host, port, exc,
                )
                for d in httpds:
                    safe_close("网页服务", d.shutdown)
                    safe_close("网页服务", d.server_close)
                safe_close("画面源", source.close)
                safe_close("传感器", sensors.close)
                return 1

    async def ws_handler(ws: Any, *_args: Any) -> None:
        request = getattr(ws, "request", None)
        path = getattr(request, "path", "") or getattr(ws, "path", "")
        headers = getattr(request, "headers", None)
        ok, reason = authorize(path, headers, cfg)
        if not ok:
            peer = getattr(ws, "remote_address", None)
            LOG.warning("拒绝连接 %s：%s", peer, reason)
            await ws.close(code=1008, reason=reason)
            return
        peer = getattr(ws, "remote_address", None)
        remote = f"{peer[0]}:{peer[1]}" if peer else "unknown"
        await hub.serve_client(ws, remote)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError, RuntimeError):
            loop.add_signal_handler(sig, stop.set)

    ip = local_ip()
    LOG.info("智护安康服务端 %s · 画面标记=%s", __version__, hub.privacy)
    LOG.info("画面 %dx%d @ %.1f fps，传感器 %.1f Hz，来源=%s",
             renderer.width, renderer.height, cfg.fps, cfg.sensor_hz, type(source).__name__)
    LOG.info("数据来源：传感器=%s · 画面=%s",
             "真实硬件" if sensors.is_real else "仿真",
             ("ESP32-CAM 原始画面（未脱敏）" if hub.privacy == protocol.REAL_CAMERA
              else "本地渲染热力图"))
    ws_scheme = "wss" if tls is not None else "ws"
    LOG.info("WebSocket: %s://%s:%d%s%s", ws_scheme, ip, cfg.port, cfg.path,
             "?token=***" if cfg.token else "")
    if cfg.web_root:
        for port, label in pages:
            LOG.info("网页:      %s://%s:%d/   (健康检查 /health)", label, ip, port)
        if tls is not None:
            LOG.info("已启用 TLS：本机摄像头需要这个 https 地址；"
                     "首次访问请信任 certs/ca.crt，否则浏览器仍会判为不安全")

    await hub.start()
    try:
        async with serve(
            ws_handler,
            cfg.host,
            cfg.port,
            max_size=64 * 1024,
            compression=None,
            ping_interval=20,
            ping_timeout=20,
            ssl=tls,
        ):
            LOG.info("服务已就绪，等待客户端连接…")
            await stop.wait()
    except OSError as exc:
        LOG.error("无法监听 %s:%d：%s（端口被占用时可用 --port 换一个）", cfg.host, cfg.port, exc)
        return 1
    finally:
        LOG.info("正在关闭…")
        try:
            await hub.stop()
        except Exception as exc:  # noqa: BLE001
            LOG.warning("停止推送任务时出错（已忽略）：%s: %s", type(exc).__name__, exc)
        # 关闭顺序：先断画面，再停传感器；每一步都兜底，退出码不受影响
        safe_close("画面源", source.close)
        safe_close("传感器", sensors.close)
        for d in httpds:
            safe_close("网页服务", d.shutdown)
            safe_close("网页服务", d.server_close)
        LOG.info("已退出")
    return 0


def main(argv: Optional[list] = None) -> int:
    cfg = build_parser().parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, cfg.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    if cfg.fps <= 0 or cfg.sensor_hz <= 0:
        LOG.error("--fps / --sensor-hz 必须为正数")
        return 2
    try:
        return asyncio.run(run(cfg))
    except KeyboardInterrupt:
        return 0
    except OSError as exc:
        # 端口/串口被占用等系统级错误：给出可执行提示，不打印 traceback
        LOG.error("启动失败：%s（检查端口或串口是否被其它进程占用）", exc)
        return 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())


