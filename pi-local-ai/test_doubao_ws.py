#!/usr/bin/env python3
"""Live end-to-end check of the cloud path (豆包实时语音), no assistant needed.

Flow: record N seconds with the full-duplex voiceHAT path -> upload as 20 ms
16 kHz frames -> print every protocol event -> write the 24 kHz reply to a WAV
-> optionally play it through the same card (48 kHz).

    ./.venv/bin/python test_doubao_ws.py                 # 3 s record, play reply
    ./.venv/bin/python test_doubao_ws.py -s 5            # longer capture
    ./.venv/bin/python test_doubao_ws.py --no-play       # only save the WAV
    ./.venv/bin/python test_doubao_ws.py --text "你好"   # skip the microphone

Exit codes: 0 = cloud produced speech, 2 = connected but no audio, 1 = failure
(missing credentials, network error, server error).

Credentials come from the environment only (see README §4.2.4):

    DOUBAO_APP_ID, DOUBAO_ACCESS_TOKEN
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from assistant.config import Config                                  # noqa: E402
from assistant.doubao import (                                      # noqa: E402
    CHUNK_BYTES,
    EVENT_ASR_ENDED,
    EVENT_ASR_INFO,
    EVENT_ASR_RESPONSE,
    EVENT_CHAT_RESPONSE,
    EVENT_CHAT_TTS_TEXT,
    EVENT_SESSION_FAILED,
    EVENT_SESSION_FINISHED,
    EVENT_TTS_ENDED,
    EVENT_TTS_SENTENCE_END,
    EVENT_TTS_SENTENCE_START,
    DoubaoClient,
    DoubaoConfig,
    DoubaoError,
    audio_payload,
    mask_token,
)
from assistant.router import asr_text, tts_text                      # noqa: E402

ROOT = Path(__file__).resolve().parent
OUT_RATE = 24000


class Console:
    """Tiny event printer: one line per protocol frame, no file I/O."""

    def __init__(self, trace: bool = False) -> None:
        self.trace = trace
        self.asr_final = ""
        self.tts_bytes = 0

    def emit(self, kind: str, **fields) -> None:
        if not self.trace:
            return
        parts = " ".join(f"{k}={v}" for k, v in fields.items()
                         if k not in ("summary", "detail"))
        print(f"  · {kind} {parts}".rstrip(), flush=True)


def _rms(pcm: bytes) -> float:
    import numpy as np
    if not pcm:
        return 0.0
    x = np.frombuffer(pcm[:len(pcm) - len(pcm) % 2], dtype="<i2").astype("float32")
    return float(np.sqrt((x * x).mean())) if x.size else 0.0


def record(device: str, seconds: float) -> list[bytes]:
    """Capture ``seconds`` of 16 kHz frames through the duplex input path."""
    from assistant.duplex import DuplexAudio

    cfg = Config(root=ROOT)
    cfg.resolve_paths()
    cfg.doubao_audio_device = device
    audio = DuplexAudio(cfg)
    audio.open_input()
    print(f"  录音 {seconds:g}s @ 48 kHz，设备 {audio.device}（{audio.device_name}）",
          flush=True)
    frames: list[bytes] = []
    try:
        time.sleep(0.25)                       # let the fade-in finish
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            frame = audio.get_frame(timeout=0.05)
            if frame:
                frames.append(frame)
    finally:
        audio.close()
    pcm = b"".join(frames)
    print(f"  采集 {len(frames)} 帧 / {len(pcm) / 1024.0:.1f} KB，"
          f"RMS={_rms(pcm):.0f}（<100 说明麦克风没收到声音）", flush=True)
    return frames


def save_wav(pcm: bytes, path: Path, rate: int = OUT_RATE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(pcm)
    print(f"  已保存 {path}（{len(pcm) / 2 / rate:.1f}s @ {rate} Hz）", flush=True)


async def stream(client: DoubaoClient, frames: list[bytes], device: str,
                 play: bool, timeout: float, console: Console,
                 tts_pcm: bytearray) -> str:
    """Send the utterance, play/park the reply, return a short outcome word."""
    from assistant.duplex import DuplexAudio

    audio = None
    if play:
        cfg = Config(root=ROOT)
        cfg.doubao_audio_device = device
        audio = DuplexAudio(cfg)
        audio.open_output()
        print(f"  播放设备 {audio.device}（{audio.device_name}）", flush=True)

    sent = 0
    pad = 25                        # 500 ms of silence flushes the server VAD
    next_send = time.monotonic()
    started = time.monotonic()
    last_rx = started
    outcome = "timeout"
    try:
        while True:
            now = time.monotonic()
            if now >= next_send:
                if sent < len(frames):
                    await client.send_audio(frames[sent])
                    sent += 1
                elif pad > 0:
                    pad -= 1
                    await client.send_audio(b"\x00" * CHUNK_BYTES)
                else:
                    await client.send_audio(b"\x00" * CHUNK_BYTES)   # keep alive
                next_send = max(next_send + 0.020, now)

            message = await client.poll(0.02)
            if message is not None:
                last_rx = time.monotonic()
                event = message.get("event")
                pcm = audio_payload(message)
                if pcm:
                    tts_pcm.extend(pcm)
                    console.tts_bytes += len(pcm)
                    if audio is not None:
                        audio.play_pcm24k(pcm)
                    continue
                if event == EVENT_ASR_INFO:
                    print("  · ASRInfo（服务端检测到人声）", flush=True)
                elif event == EVENT_ASR_RESPONSE:
                    text = asr_text(message)
                    if text:
                        print(f"  · ASR 中间: {text}", flush=True)
                elif event == EVENT_ASR_ENDED:
                    console.asr_final = asr_text(message) or console.asr_final
                    print(f"  · ASR 最终: {console.asr_final!r}", flush=True)
                elif event == EVENT_CHAT_TTS_TEXT:
                    print(f"  · 回答文本: {tts_text(message)!r}", flush=True)
                elif event == EVENT_CHAT_RESPONSE:
                    print(f"  · 回答片段: {tts_text(message)!r}", flush=True)
                elif event == EVENT_TTS_SENTENCE_START:
                    print(f"  · 开始合成: {tts_text(message)!r}", flush=True)
                elif event == EVENT_TTS_SENTENCE_END:
                    print(f"  · 整句: {tts_text(message)!r}", flush=True)
                elif event == EVENT_TTS_ENDED:
                    print(f"  · TTSEnded（共 {console.tts_bytes / 1024.0:.1f} KB）",
                          flush=True)
                    outcome = "ok"
                    break
                elif event in (EVENT_SESSION_FINISHED, EVENT_SESSION_FAILED):
                    outcome = ("failed" if event == EVENT_SESSION_FAILED
                               else "finished")
                    print(f"  · 会话结束 event={event}", flush=True)
                    break
                elif event and console.trace:
                    print(f"  · event={event}", flush=True)

            if now - started > timeout:
                outcome = "timeout"
                break
            if sent >= len(frames) and pad == 0 and now - last_rx > 6.0:
                outcome = "idle"
                break
    finally:
        if audio is not None:
            if console.tts_bytes:
                audio.wait_idle(20.0)          # do not cut the last sentence
            audio.close()
    return outcome


async def main_async(args) -> int:
    try:
        dcfg = DoubaoConfig.from_env()
    except DoubaoError as exc:
        print(f"配置错误：{exc}", file=sys.stderr)
        return 1
    if not dcfg.configured:
        print("缺少凭据：请先 export DOUBAO_APP_ID 和 DOUBAO_ACCESS_TOKEN",
              file=sys.stderr)
        return 1
    print(f"  凭据 app_id={mask_token(dcfg.app_id)} "
          f"token={mask_token(dcfg.access_token)}")
    print(f"  模型 {dcfg.model} / 音色 {dcfg.speaker} / "
          f"会话上限 {dcfg.max_session:.0f}s")
    print(f"  人设 {dcfg.bot_name}「{dcfg.persona_field}」{dcfg.persona_chars}字"
          f"（来源 config/persona.py；0 字 = 未注入）")

    frames: list[bytes] = []
    if not args.text:
        frames = record(args.device, args.seconds)
        if not frames:
            print("没有采集到音频（检查 --device / 麦克风）", file=sys.stderr)
            return 1

    console = Console(trace=args.trace)
    tts_pcm = bytearray()
    client = DoubaoClient(dcfg, log=console)
    outcome = "failed"
    try:
        await client.connect()
        print(f"  已连接 logid={client.logid}", flush=True)
        await client.start_session()
        print("  StartSession OK", flush=True)
        if args.text:
            await client.chat_text_query(args.text)
            print(f"  文字提问: {args.text!r}", flush=True)
        outcome = await stream(client, frames, args.device, not args.no_play,
                               args.timeout, console, tts_pcm)
    except DoubaoError as exc:
        print(f"云端失败：{exc}", file=sys.stderr)
        return 1
    finally:
        for step in (client.finish_session, client.finish_connection):
            try:
                await step()
            except (DoubaoError, OSError, asyncio.TimeoutError):
                pass
        await client.close()

    if tts_pcm:
        save_wav(bytes(tts_pcm), Path(args.save))
    print(f"  结果: {outcome}，识别={console.asr_final!r}，"
          f"语音={console.tts_bytes / 1024.0:.1f} KB", flush=True)
    if outcome == "failed":
        return 1
    return 0 if tts_pcm else 2


def main() -> int:
    ap = argparse.ArgumentParser(
        description="豆包实时语音端到端测试（录音 → 上传 → 播放/保存回答）")
    ap.add_argument("-s", "--seconds", type=float, default=3.0,
                    help="录音时长（默认 3 秒）")
    ap.add_argument("--device", default="auto",
                    help="全双工设备：auto | 索引 | 名字片段")
    ap.add_argument("--text", default="",
                    help="跳过录音，直接发一句文字（测云端对话）")
    ap.add_argument("--no-play", action="store_true", help="不播放，只保存 WAV")
    ap.add_argument("--timeout", type=float, default=20.0,
                    help="整轮等待上限（秒）")
    ap.add_argument("--save", default=str(ROOT / "logs" / "doubao-test.wav"),
                    help="回答语音保存路径（24 kHz 单声道）")
    ap.add_argument("--trace", action="store_true", help="打印所有协议事件")
    args = ap.parse_args()
    try:
        return asyncio.run(main_async(args))
    except KeyboardInterrupt:
        print("\n已中断", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
