#!/usr/bin/env python3
"""
probe_serial.py -- hardware self-test for the ESP32-CAM USB-serial link.

Grabs N frames, writes them to disk and reports everything needed to tell a
software problem from a wiring problem: port, detected banner, frame sizes,
JPEG structure (SOI/EOI), decode result and achieved fps.

    python3 probe_serial.py                       # 5 frames -> ./captures
    python3 probe_serial.py -n 20 --opencv        # extra cv2 verification
"""
from __future__ import annotations

import argparse
import os
import sys
import time

from esp32cam_link import Esp32CamLink, candidate_ports


def hexdump_head_tail(data: bytes) -> str:
    head = " ".join(f"{b:02X}" for b in data[:12])
    tail = " ".join(f"{b:02X}" for b in data[-6:])
    return f"head[{head}] tail[{tail}]"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-p", "--port", default=None)
    ap.add_argument("-b", "--baud", type=int, default=921600)
    ap.add_argument("-n", "--count", type=int, default=5)
    ap.add_argument("-o", "--outdir", default="captures")
    ap.add_argument("-t", "--timeout", type=float, default=15.0)
    ap.add_argument("--opencv", action="store_true",
                    help="additionally decode every frame with cv2")
    ap.add_argument("--start", action="store_true",
                    help="send 'S' to switch the firmware into streaming mode")
    args = ap.parse_args(argv)

    print("候选串口 :", candidate_ports() or "（未发现）")
    link = Esp32CamLink(port=args.port, baud=args.baud)
    link.start()
    if args.start:
        time.sleep(1.0)
        try:
            link.start_stream()
        except Exception as exc:                        # noqa: BLE001
            print("发送 'S' 失败:", exc)

    os.makedirs(args.outdir, exist_ok=True)
    cv2 = None
    if args.opencv:
        try:
            import cv2 as _cv2
            cv2 = _cv2
            print("OpenCV   :", cv2.__version__)
        except Exception as exc:                        # noqa: BLE001
            print("OpenCV 不可用，跳过 cv2 校验:", exc)

    got, seq = 0, 0
    t0 = time.time()
    while got < args.count and time.time() - t0 < args.timeout:
        res = link.wait_frame(seq, timeout=args.timeout)
        if res is None:
            break
        seq, jpeg = res
        got += 1
        name = f"frame_{got:03d}_seq{seq}.jpg"
        path = os.path.join(args.outdir, name)
        with open(path, "wb") as fh:
            fh.write(jpeg)

        w, h = link.stats.last_width, link.stats.last_height
        line = (f"[{got}/{args.count}] {name}  {len(jpeg)} bytes  "
                f"{w}x{h}  {hexdump_head_tail(jpeg)}")
        if cv2 is not None:
            import numpy as np
            arr = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
            line += "  cv2=" + ("None(解码失败)" if arr is None
                                else f"{arr.shape}")
        print(line)

    print("-" * 72)
    st = link.stats
    print(f"串口        : {link.port} @ {link.baud}")
    print(f"收到帧数    : {st.frames}  (坏帧 {st.bad_frames})")
    print(f"最后一帧    : {st.last_width}x{st.last_height}, {st.last_size} bytes")
    print(f"实测帧率    : {st.fps} fps")
    print(f"固件日志    : {st.banner or '（无）'}")
    if st.last_error:
        print(f"最后错误    : {st.last_error}")
    for line in link.recent_text()[-10:]:
        print("   |", line)
    link.shutdown()

    if got == 0:
        print("\n结论: ✗ 没有收到任何图像帧。请检查烧录是否成功、接线与供电。")
        return 1
    print(f"\n结论: ✓ 串口图像链路正常，{got} 帧已保存到 {args.outdir}/")
    return 0


if __name__ == "__main__":
    sys.exit(main())
