#!/usr/bin/env python3
"""Fake 豆包 real-time server: exercise the whole cloud code path with no credentials.

The real endpoint needs a network and a paid app id, so a missing import or a
payload-shape bug in ``assistant/doubao.py`` / ``assistant/router.py`` only shows
up on the Pi at the worst moment.  This server speaks the same binary framing and
replays a canned dialogue (ASR in → TTS out), so both the client and
``test_doubao_ws.py`` can be checked offline.

    # terminal 1: serve for 60 s
    ./.venv/bin/python tools/fake_doubao_server.py --serve --seconds 60

    # terminal 2: run the real test script against it
    DOUBAO_APP_ID=fake DOUBAO_ACCESS_TOKEN=fake \
    DOUBAO_WS_URL=ws://127.0.0.1:18765 \
        ./.venv/bin/python test_doubao_ws.py --text 你好 --no-play --trace

    # one-shot self-check of DoubaoClient (connect/poll/finish/close)
    ./.venv/bin/python tools/fake_doubao_server.py

Exit codes: 0 = OK, 1 = a protocol/behaviour assertion failed.
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from websockets.asyncio.server import serve                        # noqa: E402

import assistant.doubao as d                                       # noqa: E402
from assistant.router import asr_text, tts_text                    # noqa: E402

PCM = bytes(range(256)) * 20          # 5120 B of 24 kHz "speech"
ANSWER = "你好呀"


def frame(event: int, payload=None, session_id: str = "",
          msg_type: int = d.SERVER_FULL_RESPONSE) -> bytes:
    """Server -> client frame (header, event, session id, size, gzip body)."""
    if isinstance(payload, (bytes, bytearray)):
        body, serial = gzip.compress(bytes(payload), mtime=0), d.NO_SERIALIZATION
    else:
        body = gzip.compress(json.dumps(payload or {}, ensure_ascii=False)
                             .encode("utf-8"), mtime=0)
        serial = d.JSON
    out = bytearray(d.generate_header(msg_type, d.MSG_WITH_EVENT, serial, d.GZIP))
    out.extend(int(event).to_bytes(4, "big"))
    sid = session_id.encode("utf-8")
    out.extend(len(sid).to_bytes(4, "big"))
    out.extend(sid)
    out.extend(len(body).to_bytes(4, "big"))
    out.extend(body)
    return bytes(out)


def client_event(raw: bytes) -> int:
    return int.from_bytes(raw[4:8], "big")


def client_payload(raw: bytes) -> dict:
    """Decode a client JSON event body (header, event, [sid], size, gzip JSON).

    Only used to *inspect* what the client sent (persona injection); a malformed
    frame returns ``{}`` so the canned dialogue still runs.
    """
    if len(raw) < 12:
        return {}
    offset = (raw[0] & 0x0F) * 4 + 4          # header + event id
    if offset + 4 > len(raw):
        return {}
    sid_len = int.from_bytes(raw[offset:offset + 4], "big", signed=True)
    offset += 4 + max(0, sid_len)
    if offset + 4 > len(raw):
        return {}
    size = int.from_bytes(raw[offset:offset + 4], "big")
    offset += 4
    body = raw[offset:offset + size] if size else raw[offset:]
    if (raw[2] & 0x0F) == d.GZIP and body:
        try:
            body = gzip.decompress(body)
        except OSError:
            return {}
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


#: Last ``StartSession`` payload the server received (read by ``self_check``).
LAST_PAYLOAD: dict = {}


async def send_reply(ws, sid: str) -> None:
    await ws.send(frame(d.EVENT_CHAT_TTS_TEXT, {"content": ANSWER}, sid))
    await ws.send(frame(d.EVENT_TTS_SENTENCE_START, {"text": ANSWER}, sid))
    await ws.send(frame(d.EVENT_TTS_RESPONSE, PCM, sid, d.SERVER_ACK))
    await ws.send(frame(d.EVENT_TTS_ENDED, {}, sid))


async def handler(ws) -> None:
    sid = ""
    audio_frames = 0
    replied = False
    async for raw in ws:
        event = client_event(raw)
        if event == d.EVENT_START_CONNECTION:
            await ws.send(frame(50, {}))                      # ConnectionStarted
        elif event == d.EVENT_START_SESSION:
            sid = "fake-session"
            # Record what the client actually put on the wire: the persona is
            # injected inside the compressed StartSession payload, so only the
            # server side can prove it arrived.
            LAST_PAYLOAD.clear()
            LAST_PAYLOAD.update(client_payload(raw))
            dialog = LAST_PAYLOAD.get("dialog") or {}
            extra = dialog.get("extra") or {}
            print(f"  StartSession dialog: bot_name={dialog.get('bot_name')!r} "
                  f"model={extra.get('model')!r} "
                  f"system_role={len(str(dialog.get('system_role') or ''))}字 "
                  f"character_manifest="
                  f"{len(str(dialog.get('character_manifest') or ''))}字 "
                  f"speaking_style={dialog.get('speaking_style')!r}", flush=True)
            await ws.send(frame(150, {"dialog_id": "fake-dialog"}, sid))
        elif event == d.EVENT_CHAT_TEXT_QUERY:
            replied = True
            await send_reply(ws, sid)
        elif event == d.EVENT_TASK_REQUEST:
            audio_frames += 1
            if audio_frames == 3 and not replied:
                # Real server shape: the text lives in a list of objects.
                await ws.send(frame(d.EVENT_ASR_INFO, {}, sid))
                await ws.send(frame(d.EVENT_ASR_RESPONSE,
                                    {"results": [{"text": "你好",
                                                  "is_interim": True}]}, sid))
                await ws.send(frame(d.EVENT_ASR_ENDED,
                                    {"results": [{"text": "你好",
                                                  "is_interim": False}]}, sid))
            if audio_frames == 6 and not replied:
                replied = True
                await send_reply(ws, sid)
        elif event == d.EVENT_FINISH_SESSION:
            await ws.send(frame(d.EVENT_SESSION_FINISHED, {"session_id": sid}, sid))
        elif event == d.EVENT_FINISH_CONNECTION:
            await ws.send(frame(52, {}))                      # ConnectionFinished
            await ws.close()


def add_logid(connection, request, response):
    """Prove the client picks up ``X-Tt-Logid`` (used in every error message)."""
    response.headers["X-Tt-Logid"] = "fake-logid-123"
    return response


def url(port: int) -> str:
    return f"ws://127.0.0.1:{port}"


async def self_check(port: int) -> int:
    """Drive DoubaoClient through a full turn; report every mismatch."""
    url_ = url(port)
    cfg = d.DoubaoConfig(app_id="fake-app-id", access_token="fake-token",
                         url=url_, connect_timeout=5.0)
    client = d.DoubaoClient(cfg)
    problems: list[str] = []

    await client.connect()
    print(f"  connect OK, logid={client.logid!r}", flush=True)
    if client.logid != "fake-logid-123":
        problems.append(f"logid 未解析: {client.logid!r}")

    started = await client.start_session()
    print(f"  start_session OK, payload={started}", flush=True)

    # The persona must survive the wire: StartSession is gzipped JSON, so check
    # what the *server* decoded, not what the client intended to send.
    from config.persona import (XIAOKANG_BOT_NAME, XIAOKANG_SPEAKING_STYLE,
                                XIAOKANG_SYSTEM_PROMPT)
    dialog = (LAST_PAYLOAD.get("dialog") or {})
    role = str(dialog.get("system_role") or "")
    print(f"  人设: bot_name={dialog.get('bot_name')!r} "
          f"system_role={len(role)}字 speaking_style={dialog.get('speaking_style')!r}",
          flush=True)
    if role != XIAOKANG_SYSTEM_PROMPT:
        problems.append(f"StartSession 没带上小康人设（system_role={role[:20]!r}…）")
    if dialog.get("bot_name") != XIAOKANG_BOT_NAME:
        problems.append(f"bot_name 不是小康: {dialog.get('bot_name')!r}")
    if dialog.get("speaking_style") != XIAOKANG_SPEAKING_STYLE:
        problems.append(f"speaking_style 不对: {dialog.get('speaking_style')!r}")

    asr = answer = ""
    audio = b""
    sent = 0
    deadline = asyncio.get_running_loop().time() + 5.0
    while asyncio.get_running_loop().time() < deadline:
        if sent < 8:
            await client.send_audio(b"\x00" * d.CHUNK_BYTES)
            sent += 1
        message = await client.poll(0.05)
        if message is None:
            continue
        pcm = d.audio_payload(message)
        if pcm:
            audio += pcm
        event = message.get("event")
        if event == d.EVENT_ASR_ENDED:
            asr = asr_text(message)
        elif event == d.EVENT_CHAT_TTS_TEXT:
            answer = tts_text(message)
        elif event == d.EVENT_TTS_ENDED:
            break
    print(f"  asr={asr!r} answer={answer!r} audio={len(audio)}B", flush=True)
    if asr != "你好":
        problems.append(f"ASR 文本不对: {asr!r}")
    if answer != ANSWER:
        problems.append(f"回答文本不对: {answer!r}")
    if audio != PCM:
        problems.append(f"音频不对: {len(audio)}B != {len(PCM)}B")

    await client.finish_session()
    await client.finish_connection()
    await client.close()
    print("  finish_session / finish_connection / close OK", flush=True)
    for line in problems:
        print(f"  ✗ {line}", flush=True)
    print("FAKE_DOUBAO_OK" if not problems else "FAKE_DOUBAO_FAIL", flush=True)
    return 0 if not problems else 1


async def run_self_check(port: int) -> int:
    async with serve(handler, "127.0.0.1", port, process_response=add_logid):
        return await self_check(port)


async def run_server(port: int, seconds: float) -> int:
    async with serve(handler, "127.0.0.1", port, process_response=add_logid):
        print(f"fake 豆包服务已启动 {url(port)}（{seconds:g}s 后退出）", flush=True)
        await asyncio.sleep(seconds)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="本地假豆包服务端（离线验证云端链路）")
    ap.add_argument("--serve", action="store_true",
                    help="只提供服务（给 test_doubao_ws.py 用）")
    ap.add_argument("--seconds", type=float, default=60.0,
                    help="--serve 模式存活秒数（默认 60）")
    ap.add_argument("--port", type=int, default=18765, help="监听端口（默认 18765）")
    args = ap.parse_args()
    if args.serve:
        return asyncio.run(run_server(args.port, args.seconds))
    return asyncio.run(run_self_check(args.port))


if __name__ == "__main__":
    raise SystemExit(main())
