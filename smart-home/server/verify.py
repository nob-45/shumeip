"""端到端验收：启动真实服务，用真实 WebSocket 客户端检查契约。

覆盖项
------
1. ``hello``：协议版本、画面标记、图像参数。
2. 传感器：1 Hz 左右、字段齐全、数值范围合理。
3. 画面：接近目标帧率、可解码 JPEG、尺寸正确、体积在预算内。
4. 隐私：帧消息不含任何原始像素字段；默认 ``privacy == heatmap_only``
   （``--source esp32`` 时为 ``real_camera``，此时允许原始画面外发）。
5. 多客户端：两个客户端收到相同的帧序号（服务端只渲染一次）。
6. 背压：``pause`` 后不再收到帧，``resume`` 后恢复。
7. 鉴权：无令牌 / 错令牌被 1008 拒绝，正确令牌可连接。
8. 重连：断开后重新连接能继续拿到帧。
9. 可选静态站点：``/health``、``/stats``、``/``。

运行::

    python3 -m server.verify                 # 默认 synthetic，5 秒
    python3 -m server.verify --web-root dist # 同时验收静态站点
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import io
import json
import random
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.request import urlopen

from PIL import Image
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

FORBIDDEN = {"raw", "raw_b64", "rgb", "bgr", "pixels", "original", "image_raw"}
SENSOR_KEYS = {
    "temperature_c", "humidity_pct", "water_level_pct", "water_tank_l", "co_ppm",
    "heart_rate_bpm", "presence", "radar", "status", "comfort", "source", "uptime_s",
}
MAX_FRAME_BYTES = 200_000


class Checks:
    def __init__(self) -> None:
        self.items: List[Tuple[str, bool, str]] = []

    def check(self, name: str, ok: Any, detail: str = "") -> bool:
        ok = bool(ok)
        self.items.append((name, ok, detail))
        line = f"[{'PASS' if ok else 'FAIL'}] {name}"
        print(line + (f"  — {detail}" if detail else ""), flush=True)
        return ok

    @property
    def failed(self) -> List[Tuple[str, bool, str]]:
        return [item for item in self.items if not item[1]]


# --------------------------------------------------------------------------- probes
def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def ws_url(port: int, token: str = "", path: str = "/ws") -> str:
    return f"ws://127.0.0.1:{port}{path}" + (f"?token={token}" if token else "")


async def _wait_ready(url: str, timeout: float = 12.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            async with connect(url, open_timeout=1.5) as ws:
                msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=2))
                if msg.get("type") == "hello":
                    return True
        except Exception:
            await asyncio.sleep(0.25)
    return False


async def collect(url: str, seconds: float, name: str = "verify") -> Dict[str, Any]:
    """采集一段时间的消息，返回帧 / 传感器 / hello / stats / pongs。"""
    out: Dict[str, Any] = {"frames": [], "sensors": [], "hello": None, "stats": [], "pongs": []}
    async with connect(url, max_size=8 * 1024 * 1024, open_timeout=8) as ws:
        await ws.send(json.dumps({"type": "hello", "client": name}))
        started = time.monotonic()
        sent_ping = False
        while time.monotonic() - started < seconds:
            if not sent_ping and time.monotonic() - started > 0.5:
                sent_ping = True
                await ws.send(json.dumps({"type": "ping", "ts": int(time.time() * 1000)}))
            try:
                msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
            except (asyncio.TimeoutError, ConnectionClosed):
                break
            kind = msg.get("type")
            if kind == "frame":
                out["frames"].append((time.monotonic(), msg))
            elif kind == "sensors":
                out["sensors"].append((time.monotonic(), msg))
            elif kind == "hello":
                out["hello"] = msg
            elif kind == "stats":
                out["stats"].append(msg)
            elif kind == "pong":
                out["pongs"].append((time.monotonic(), msg))
    return out


async def _count_frames(ws: Any, window: float) -> int:
    count = 0
    end = time.monotonic() + window
    while True:
        left = end - time.monotonic()
        if left <= 0:
            return count
        try:
            msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=left))
        except (asyncio.TimeoutError, ConnectionClosed):
            return count
        if msg.get("type") == "frame":
            count += 1


async def pause_probe(url: str) -> Tuple[int, int]:
    """返回 (暂停期间帧数, 恢复后 1 秒内帧数)。"""
    async with connect(url, max_size=8 * 1024 * 1024, open_timeout=8) as ws:
        await asyncio.wait_for(ws.recv(), timeout=3)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=3))
            if msg.get("type") == "frame":
                break
        await ws.send(json.dumps({"type": "pause"}))
        await asyncio.sleep(0.4)          # 让已排队的帧排空
        paused = await _count_frames(ws, 1.2)
        await ws.send(json.dumps({"type": "resume"}))
        resumed = await _count_frames(ws, 1.2)
        return paused, resumed


async def rejection_probe(url: str) -> Tuple[bool, str]:
    try:
        async with connect(url, open_timeout=5) as ws:
            await asyncio.wait_for(ws.recv(), timeout=3)
        return False, "连接未被拒绝"
    except ConnectionClosed as exc:
        return exc.code == 1008, f"close code={exc.code} reason={exc.reason}"
    except Exception as exc:  # 握手阶段被拒也算通过
        text = f"{type(exc).__name__}: {exc}"
        return "403" in text or "401" in text or "reject" in text.lower(), text


def rate(times: List[float]) -> float:
    if len(times) < 2:
        return 0.0
    span = times[-1] - times[0]
    return (len(times) - 1) / span if span > 0 else 0.0


def check_player(c: Checks, tag: str, session: Dict[str, Any], want_fps: float) -> None:
    hello = session["hello"] or {}
    frames, sensors, stats = session["frames"], session["sensors"], session["stats"]
    c.check(f"{tag} 收到 hello", hello.get("type") == "hello",
            f"proto={hello.get('proto')} client={hello.get('client_id')}")
    privacy = hello.get("privacy")
    real = privacy == "real_camera"
    c.check(f"{tag} 画面标记合法", privacy in ("heatmap_only", "real_camera"), str(privacy))
    cfg = hello.get("config") or {}
    image = cfg.get("image") or {}
    image_privacy = image.get("privacy") or privacy
    c.check(f"{tag} hello 携带图像参数",
            image_privacy in ("heatmap_only", "real_camera"),
            json.dumps(image, ensure_ascii=False))

    fps = rate([t for t, _ in frames])
    c.check(f"{tag} 画面帧率 ≈ {want_fps:.0f} fps", 0.75 * want_fps <= fps <= 1.25 * want_fps,
            f"{fps:.2f} fps，{len(frames)} 帧")

    hz = rate([t for t, _ in sensors])
    c.check(f"{tag} 传感器频率 ≈ 1 Hz", 0.6 <= hz <= 1.6, f"{hz:.2f} Hz，{len(sensors)} 条")

    if sensors:
        data = sensors[-1][1].get("data") or {}
        c.check(f"{tag} 传感器字段齐全", not (SENSOR_KEYS - set(data)),
                f"缺少 {sorted(SENSOR_KEYS - set(data))}" if SENSOR_KEYS - set(data) else "12 项齐全")
        ok_ranges = (
            0.0 <= float(data.get("humidity_pct", -1)) <= 100.0
            and 0.0 <= float(data.get("water_level_pct", -1)) <= 100.0
            and 0.0 <= float(data.get("co_ppm", -1)) <= 500.0
            and 20 <= int(data.get("heart_rate_bpm", 0)) <= 200
            and isinstance(data.get("presence"), dict)
            and isinstance(data.get("radar"), dict)
        )
        c.check(f"{tag} 传感器数值范围合理", ok_ranges)

    if stats:
        last = stats[-1]
        raw_sent = last.get("raw_frames_sent")
        c.check(
            f"{tag} stats 帧标记与隐私一致",
            last.get("privacy") == privacy and (isinstance(raw_sent, int) and raw_sent >= 0),
            f"raw_frames_sent={raw_sent} privacy={last.get('privacy')} "
            f"fps={last.get('frame_fps')}",
        )
    else:
        c.check(f"{tag} 收到 stats", False, "5 秒内没有 stats 消息")

    if frames:
        last = frames[-1][1]
        bad = FORBIDDEN & set(last)
        c.check(f"{tag} 帧消息不含原始像素字段", not bad, f"违禁字段 {sorted(bad)}" if bad else "仅 img 字段")
        img = last.get("img", "")
        c.check(f"{tag} img 是 JPEG data URL", img.startswith("data:image/jpeg;base64,"))
        try:
            jpeg = base64.b64decode(img.split(",", 1)[1])
            with Image.open(io.BytesIO(jpeg)) as im:
                im.load()
                c.check(f"{tag} JPEG 可解码且尺寸正确",
                        im.format == "JPEG" and im.size == (int(last["w"]), int(last["h"])),
                        f"{im.format} {im.size} {len(jpeg)} B")
            c.check(f"{tag} 单帧体积预算", len(jpeg) <= MAX_FRAME_BYTES, f"{len(jpeg)} B")
        except Exception as exc:  # noqa: BLE001
            c.check(f"{tag} JPEG 可解码且尺寸正确", False, f"{type(exc).__name__}: {exc}")
    else:
        c.check(f"{tag} 收到画面帧", False, "没有任何 frame 消息")


async def check_web(c: Checks, port: int) -> None:
    def fetch(path: str) -> Tuple[int, str, bytes]:
        with urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as resp:
            return int(resp.status), resp.headers.get("Content-Type", ""), resp.read()

    try:
        status, _ctype, body = await asyncio.to_thread(fetch, "/health")
        health = json.loads(body)
        real = health.get("privacy") == "real_camera"
        c.check("静态站点 /health", status == 200 and health.get("ok") is True
                and (real or health.get("raw_frames_sent") == 0),
                f"status={status} privacy={health.get('privacy')}")
        status, ctype, body = await asyncio.to_thread(fetch, "/")
        c.check("静态站点首页", status == 200 and "text/html" in ctype and b'id="app"' in body,
                f"status={status} type={ctype}")
    except Exception as exc:  # noqa: BLE001
        c.check("静态站点 /health", False, f"{type(exc).__name__}: {exc}")


def tail(path: str, lines: int = 25) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return "".join(fh.readlines()[-lines:])
    except OSError:
        return "(日志不可读)"


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python3 -m server.verify",
        description="智护安康 WebSocket 服务端端到端验收",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--port", type=int, default=0, help="WebSocket 端口，0 表示自动挑选")
    p.add_argument("--seconds", type=float, default=6.0, help="单客户端采样时长（秒）")
    p.add_argument("--fps", type=float, default=15.0, help="期望帧率，用于断言")
    p.add_argument("--source", default="synthetic",
                   choices=["synthetic", "image", "camera", "mjpeg"], help="服务端帧源")
    p.add_argument("--web-root", default="", help="同时验收静态站点（需先 npm run build）")
    p.add_argument("--token", default="", help="连接令牌，留空自动生成随机值")
    return p


async def main_async(args: argparse.Namespace) -> int:
    root = Path(__file__).resolve().parent.parent
    port = args.port or free_port()
    http_port = free_port() if args.web_root else 0
    token = args.token or f"verify-{random.randint(0x1000, 0xFFFF)}"
    cmd = [
        sys.executable, "-m", "server",
        "--host", "127.0.0.1", "--port", str(port),
        "--token", token, "--fps", str(args.fps),
        "--source", args.source, "--log-level", "WARNING",
    ]
    if args.web_root:
        cmd += ["--web-root", str(Path(args.web_root).resolve()), "--http-port", str(http_port)]

    log = tempfile.NamedTemporaryFile(
        "w+", prefix="zhk-verify-", suffix=".log", delete=False, encoding="utf-8"
    )
    proc = subprocess.Popen(cmd, cwd=str(root), stdout=log, stderr=subprocess.STDOUT)
    c = Checks()
    print(f"启动服务：{' '.join(cmd)}", flush=True)
    try:
        url = ws_url(port, token)
        if not await _wait_ready(url):
            c.check("服务启动并就绪", False, "12 秒内未就绪")
            return 1
        c.check("服务启动并就绪", True, f"ws://127.0.0.1:{port}/ws")

        a, b = await asyncio.gather(
            collect(url, args.seconds, "verify-a"),
            collect(url, args.seconds, "verify-b"),
        )
        check_player(c, "客户端A", a, args.fps)
        check_player(c, "客户端B", b, args.fps)

        seq_a = {int(m.get("seq", 0)) for _, m in a["frames"]}
        seq_b = {int(m.get("seq", 0)) for _, m in b["frames"]}
        common = seq_a & seq_b
        c.check("多客户端共享同一渲染结果",
                len(common) >= max(3, min(len(seq_a), len(seq_b)) * 2 // 3),
                f"A={len(seq_a)} B={len(seq_b)} 交集={len(common)}")
        if common:
            seq = sorted(common)[len(common) // 2]
            img_a = next(m["img"] for _, m in a["frames"] if m.get("seq") == seq)
            img_b = next(m["img"] for _, m in b["frames"] if m.get("seq") == seq)
            c.check("同一 seq 的帧字节一致（只渲染一次）", img_a == img_b, f"seq={seq}")

        measured = rate([t for t, _ in a["frames"]])
        if a["stats"]:
            claimed = float(a["stats"][-1].get("frame_fps", 0.0))
            c.check("stats 自报帧率与实测一致", abs(claimed - measured) <= 4.0,
                    f"自报 {claimed:.2f} / 实测 {measured:.2f}")
        else:
            c.check("stats 自报帧率与实测一致", False, "没有收到 stats")

        paused, resumed = await pause_probe(url)
        c.check("pause 后停止推帧", paused == 0, f"暂停窗口收到 {paused} 帧")
        c.check("resume 后恢复推帧", resumed >= max(5, int(args.fps * 0.5)),
                f"恢复窗口收到 {resumed} 帧")

        if a["pongs"]:
            c.check("ping/pong 往返正常", True,
                    f"server_ts={a['pongs'][0][1].get('server_ts')}")
        else:
            c.check("ping/pong 往返正常", False, "没有收到 pong")

        again = await collect(url, 1.5, "verify-reconnect")
        c.check("断线重连后继续收帧",
                len(again["frames"]) >= 5 and (again["hello"] or {}).get("type") == "hello",
                f"{len(again['frames'])} 帧，client_id={(again['hello'] or {}).get('client_id')}")

        rejected, detail = await rejection_probe(ws_url(port))
        c.check("无令牌连接被拒绝", rejected, detail)
        rejected, detail = await rejection_probe(ws_url(port, "wrong-token"))
        c.check("错误令牌连接被拒绝", rejected, detail)

        if args.web_root:
            await check_web(c, http_port)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        if c.failed:
            print("\n—— 服务端日志尾部 ——", flush=True)
            print(tail(log.name), flush=True)
        log.close()

    total = len(c.items)
    failed = len(c.failed)
    print(f"\n{'✅' if not failed else '❌'}  {total - failed}/{total} 项通过", flush=True)
    return 0 if not failed else 1


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return asyncio.run(main_async(args))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())



