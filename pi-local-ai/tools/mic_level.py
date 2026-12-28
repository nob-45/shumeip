#!/usr/bin/env python3
"""实时麦克风电平表（INMP441 / I2S 卡），用来区分“电平问题”和“唤醒问题”。

    ./.venv/bin/python tools/mic_level.py                  # 10 s，双声道实时电平
    ./.venv/bin/python tools/mic_level.py --seconds 20 --gain 3
    ./.venv/bin/python tools/mic_level.py --pins           # 顺带采样 PCM_DIN(GPIO20)

每 100 ms 打印一块：**左右两个声道各自的 RMS**（int16 刻度，与 VAD 判据同一单位），
以及套用运行时增益（``--mic-gain``，默认 3.0×）后的电平。跑完给结论。

为什么必须看两个声道：INMP441 把数据放在 LRCLK 的哪一半由 **L/R 引脚**决定，
L/R 接 GND 时数据在**左**声道（本项目按左声道取音）；L/R 悬空时数据会跑到**右**
声道，左声道恒为 0——表现在助手身上就是“喊话完全没反应”，很容易被误判成唤醒词
或设备号的问题。

为什么还要看 ``PCM_DIN``：GPIO20 是麦克风→树莓派的数据线。运行中它必须不停翻转
（``pinctrl get 20`` 反复采样会时 hi 时 lo）。**恒为 lo 就说明根本没有数据**——此时
两个声道都会是纯 0，和增益、唤醒词、设备号都无关，只能查接线/供电。

``--pins`` 会采样**两次**：录音开始前（空闲态）和**录音进行中**（关键的那次）。只测空闲态
会漏掉“麦克风只在采集时才有波形”这种情况；反过来，录音中 ``PCM_CLK``/``PCM_FS`` 在翻转
而 ``PCM_DIN`` 恒为 lo，就是麦克风没把数据送上 SD 线（本机 2026-12-01 实测：16/48 kHz、
S16/S32 录到的左右声道全是 0，同一刻 GPIO18/19 在翻转、GPIO20 恒 lo）。

语音识别用的数据在 ``--mic-gain`` 之后的电平：安静房间 RMS≈100、正常说话峰值
2000~6000（-15 dBFS 左右）即可；唤醒 VAD 的绝对下限是 ``wake_vad_rms``（默认 140）。
"""

from __future__ import annotations

import argparse
import math
import select
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from assistant.app import build_parser, config_from_args          # noqa: E402
from assistant.audio import list_capture_devices                  # noqa: E402
from assistant.duplex import capture_blockers, duplex_hint         # noqa: E402
from assistant.mic import MicUnavailable, pick_capture_device      # noqa: E402

#: One meter block.  100 ms is what the wake spotter feeds Vosk as well.
BLOCK_SECONDS = 0.1


def _bar(dbfs: float, width: int = 24) -> str:
    """A crude level bar for ``-72..0`` dBFS."""
    level = 0.0 if dbfs <= -72.0 else min(1.0, 1.0 + dbfs / 72.0)
    filled = int(round(level * width))
    return "█" * filled + "·" * (width - filled)


def _dbfs(value: float, full: float = 32768.0) -> float:
    return 20.0 * math.log10(value / full) if value > 0 else -120.0


def pcm_din_state(gpio: str = "20") -> str:
    """Return ``hi``/``lo`` for the I2S data-in pin (``?`` if unknown)."""
    exe = shutil.which("pinctrl")
    if not exe:
        return "?"
    try:
        proc = subprocess.run([exe, "get", gpio], capture_output=True,
                              text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return "?"
    text = proc.stdout.strip()
    if "|" not in text:
        return "?"
    tokens = text.split("|", 1)[1].strip().split()
    return tokens[0] if tokens else "?"


def sample_pcm_din(count: int = 20, every: float = 0.05) -> dict:
    """Sample ``PCM_DIN``: a live mic toggles, a dead line stays ``lo``."""
    seen = {"hi": 0, "lo": 0, "?": 0}
    for _ in range(max(1, count)):
        state = pcm_din_state()
        seen[state] = seen.get(state, 0) + 1
        time.sleep(every)
    return seen


def _channels(raw: bytes, np_):
    """S32_LE stereo block -> two int16-scale arrays (L, R)."""
    usable = raw[:len(raw) - (len(raw) % 8)]
    stereo = np_.frombuffer(usable, dtype="<i4").reshape(-1, 2)
    # The I2S card is S32_LE with the 16-bit sample in the high half.  If the
    # whole block is 0 the placement does not matter; a card that keeps the
    # sample in the *low* half would show up as "peak 0 but lo16 != 0", so pick
    # whichever half actually carries signal (both halves are printed anyway).
    hi = stereo >> 16
    if not hi.any() and stereo.any():
        lo = stereo.astype(np_.int64) & 0xFFFF      # low half, sign-extended
        lo = np_.where(lo > 0x7FFF, lo - 0x10000, lo)
        return (lo[:, 0].astype(np_.float32),
                lo[:, 1].astype(np_.float32))
    return hi[:, 0].astype(np_.float32), hi[:, 1].astype(np_.float32)


def main() -> int:
    ap = argparse.ArgumentParser(description="I2S 麦克风实时电平（双声道 RMS）")
    ap.add_argument("--seconds", type=float, default=10.0, help="时长（默认 10 s）")
    ap.add_argument("--device", default="auto", help="auto | plughw:2,0")
    ap.add_argument("--gain", type=float, default=None,
                    help="软件增益（默认 = --mic-gain，3.0）")
    ap.add_argument("--rate", type=int, default=0,
                    help="采样率（默认 = --mic-rate，48000；本机 I2S 卡固定 48 kHz）")
    ap.add_argument("--pins", action="store_true",
                    help="顺带采样 PCM_DIN(GPIO20)，判断麦克风是否在输出数据")
    args = ap.parse_args()

    try:
        import numpy as np
    except ImportError as exc:                                # pragma: no cover
        print(f"需要 numpy：{exc}（用 ./.venv/bin/python 运行）")
        return 2

    cfg = config_from_args(build_parser().parse_args(["--quiet"]))
    cfg.mic_device = args.device
    gain = cfg.mic_gain if args.gain is None else float(args.gain)
    rate = int(args.rate or cfg.mic_rate or 48000)
    try:
        dev = pick_capture_device(cfg)
    except MicUnavailable as exc:
        print(f"❌ {exc}")
        return 2

    print("=== 录音设备 ===")
    for d in list_capture_devices():
        print(f"  card {d['card']}, device {d['device']}: {d['name']}")
    held = capture_blockers()
    if held:
        print(f"\n⚠️ 采集设备正被占用：{'；'.join(held)}")
        print("   麦克风是独占的，先停掉常驻服务再跑本工具：")
        print("     systemctl --user stop pi-local-ai")
        print("   测完记得 systemctl --user start pi-local-ai")
        return 2

    exe = shutil.which("arecord")
    if not exe:
        print("❌ 缺少 arecord（sudo apt install alsa-utils）")
        return 2
    cmd = [exe, "-q", "-D", dev, "-c", "2", "-r", str(rate),
           "-f", "S32_LE", "-t", "raw", "-"]
    print(f"\n录音: {dev}  {rate} Hz / 2ch / S32_LE → 取 int16 高半字"
          "（整块全 0 时自动改看低半字）")
    print(f"增益: {gain:g}×（识别/唤醒实际看到的电平）  VAD 绝对下限: "
          f"{cfg.wake_vad_rms}  |  Ctrl-C 提前结束\n")
    if args.pins:
        before = sample_pcm_din()
        print(f"PCM_DIN(GPIO20) 录音前(空闲): {before['hi']} hi / "
              f"{before['lo']} lo（空闲时 lo 是正常的，关键看录音中那一次）\n")

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            bufsize=0)
    block_bytes = int(rate * BLOCK_SECONDS) * 2 * 4          # frames*ch*4 B
    sumsq = [0.0, 0.0]
    counts = [0, 0]
    peaks = [0.0, 0.0]
    nonzero_blocks = [0, 0]
    loudest = [-120.0, -120.0]
    blocks = 0
    din_mid: dict | None = None       # PCM_DIN while arecord is streaming
    t0 = time.monotonic()
    tty = sys.stdout.isatty()
    try:
        while time.monotonic() - t0 < max(0.2, args.seconds):
            if proc.stdout is None:
                break
            ready, _, _ = select.select([proc.stdout.fileno()], [], [], 0.5)
            if not ready:
                if proc.poll() is not None:
                    break
                continue
            raw = proc.stdout.read(block_bytes)
            if not raw:
                break
            # The decisive pin sample: idle GPIO20 proves nothing, because the
            # mic only drives SD once the I2S clocks run.  ~0.16 s of sampling
            # stays inside the 64 KB pipe buffer, so arecord does not stall.
            if args.pins and din_mid is None:
                din_mid = sample_pcm_din(count=8, every=0.02)
                print(f"录音中 PCM_DIN(GPIO20) 采样 {sum(din_mid.values())} 次: "
                      f"{din_mid['hi']} hi / {din_mid['lo']} lo")
            left, right = _channels(raw, np)
            if not left.size:
                continue
            blocks += 1
            rms_db = []
            for idx, chan in enumerate((left, right)):
                peak = float(np.max(np.abs(chan)))
                samples = chan.astype(np.float64)
                rms = float(np.sqrt(np.mean(samples ** 2)))
                sumsq[idx] += float(np.sum(samples ** 2))
                counts[idx] += int(chan.size)
                peaks[idx] = max(peaks[idx], peak)
                if peak > 0:
                    nonzero_blocks[idx] += 1
                rms_db.append(_dbfs(rms))
                loudest[idx] = max(loudest[idx], rms_db[idx])
            t = time.monotonic() - t0
            line = (f"  t={t:5.1f}s  L |{_bar(rms_db[0])}| {rms_db[0]:7.1f} dBFS   "
                    f"R |{_bar(rms_db[1])}| {rms_db[1]:7.1f} dBFS")
            if tty:
                sys.stdout.write("\r" + line)
                sys.stdout.flush()
            elif blocks % 5 == 0:
                print(line)
    except KeyboardInterrupt:
        print("\n（已中断）")
    finally:
        try:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=1.0)
        except Exception:                                     # noqa: BLE001
            try:
                proc.kill()
            except Exception:                                 # noqa: BLE001
                pass
        for pipe in (proc.stdout, proc.stderr):
            try:
                if pipe is not None:
                    pipe.close()
            except OSError:                                   # pragma: no cover
                pass
    if tty:
        sys.stdout.write("\n")
    return _report(dev, held, blocks, gain, peaks, sumsq, counts,
                   nonzero_blocks, loudest, args.pins, din_mid)


def _report(dev, held, blocks, gain, peaks, sumsq, counts,
            nonzero_blocks, loudest, pins: bool,
            din_mid: dict | None = None) -> int:
    """Print the summary and the verdict; return the process exit code."""
    if not blocks:
        print(f"\n❌ 没有读到任何数据块（{dev}）。先确认设备没被占用。"
              + duplex_hint(held))
        return 2
    print(f"\n=== 结果（{blocks * BLOCK_SECONDS:.1f}s, {dev}）===")
    labels = ("左声道", "右声道")
    for idx in (0, 1):
        rms_all = math.sqrt(sumsq[idx] / max(1, counts[idx]))
        print(f"  {labels[idx]}: RMS≈{_dbfs(rms_all):7.1f} dBFS  "
              f"峰值{_dbfs(peaks[idx]):7.1f} dBFS  "
              f"有信号块 {nonzero_blocks[idx]}/{blocks}  "
              f"最响块 {loudest[idx]:7.1f} dBFS")
    after = [_dbfs(min(32767.0, peaks[i] * gain)) for i in (0, 1)]
    print(f"  {gain:g}× 之后峰值: 左 {after[0]:7.1f} dBFS / 右 {after[1]:7.1f} dBFS"
          "   （≈ -10 dBFS 最理想）")

    din = {"hi": 0, "lo": 0, "?": 0}
    if pins:
        din = sample_pcm_din()
        print(f"  PCM_DIN(GPIO20) 录音后: {din['hi']} hi / {din['lo']} lo")
    live = din_mid if din_mid is not None else {}
    if pins and live:
        print(f"  PCM_DIN(GPIO20) 录音中: {live.get('hi', 0)} hi / "
              f"{live.get('lo', 0)} lo  ← 关键这一行"
              "（hi = 麦克风正在往 GPIO20 送数据）")

    print("\n判断：")
    if peaks[0] <= 0.0 and peaks[1] <= 0.0:
        print("  ❌ 两个声道都是**纯 0**（不是“底噪低”，是完全没数据）")
        if live.get("hi", 0):
            print("     但录音中 PCM_DIN 在 hi/lo 翻转 → 麦克风**其实在输出数据**，")
            print("     问题在读取侧：确认 --rate 与声卡原生一致（本机 48000）、")
            print("     别用 -c1（部分固件只在双声道槽位里给数据），或贴这段输出报障。")
            return 2
        if live.get("lo", 0) and not live.get("hi", 0):
            print("     录音中 PCM_DIN 恒为 lo：I2S 时钟在跑、但没有数据 → "
                  "麦克风没在输出。")
        print("     按顺序查（本项目接线见 README §7.1）：")
        print("       1) VDD 必须 3.3V（Pin1/Pin17）；接 5V 会损坏 INMP441")
        print("       2) GND 与树莓派共地")
        print("       3) SCK→Pin12(GPIO18)  WS→Pin35(GPIO19)  SD→Pin38(GPIO20)")
        print("          注意别把 SD 接到 Pin40(GPIO21)：那是功放 DIN")
        print("       4) L/R → GND（左声道）；悬空时数据会跑到右声道")
        print("       5) 线长 < 15 cm，SCK/WS 与 SD 分开走线")
        print("       6) 对照：录音时 `pinctrl get 18/19/20` —— 18/19 在翻转、")
        print("          20 恒 lo 就说明 SoC 正常、缺的是麦克风那一路")
        return 2
    if peaks[0] <= 0.0 < peaks[1]:
        print("  ⚠️ 右声道有信号、左声道全 0 → **L/R 引脚没接地**")
        print("     把 INMP441 的 L/R 接到 GND（左声道）即可。")
        return 2
    if loudest[0] < -60.0:
        print("  ⚠️ 左声道有数据但很弱（几乎只有静态噪声）：检查 GND 共地、")
        print("     电源纹波、线长；可试 --gain 4~5（上限 16，>6 明显失真）")
        return 0
    print(f"  ✅ 麦克风有信号（左声道最响块 {loudest[0]:.1f} dBFS，"
          f"{gain:g}× 后峰值 {after[0]:.1f} dBFS）")
    if after[0] < -30.0:
        print("     偏小：可试 --gain 4~5，或靠近麦克风 20~30 cm 说话")
    elif after[0] > -1.0:
        print("     偏大：会削波，降低 --mic-gain")
    else:
        print("     电平合适：Vosk / 唤醒 / 云端上传都够用")
    return 0


if __name__ == "__main__":
    sys.exit(main())
