#!/usr/bin/env python3
"""Verify the ``--online`` behaviour that has nothing to do with the cloud vendor.

    # starts tools/fake_doubao_server.py on a free port, no credentials needed
    ./.venv/bin/python tools/cloud_text_check.py

    # ask your own line, keep the audio device
    ./.venv/bin/python tools/cloud_text_check.py --text "你是谁"

What it proves:

1. **The local wake spotter is never consulted while a cloud session is open**
   (``spotter.feed`` is called 0 times, no ``doubao_wake_interrupt``), so
   "小康小康" can no longer cut a cloud reply — only the server's VAD can.
2. **Typed terminal text goes to the cloud**: ``AudioRouter.ask_text()`` runs on
   the router thread (the one owning the sound card) and the answer comes back
   as ``ChatTextQuery`` -> ``TTSResponse`` -> ``TTSEnded``; the reply text is
   de-duplicated (550 fragments + 351 sentence on the real service, 500 + 350
   on emulators) and the PCM is queued for playback.
3. **The answer-text frames are folded correctly**: the real service streams
   ``ChatResponse`` (550, ``payload_msg.content``) fragments and repeats the
   sentence in ``TTSSentenceEnd`` (351); both orders must end up with the reply
   exactly once, without one log line per fragment.
4. **The 小康 persona goes out on both paths**: the first local ``messages``
   entry is the system prompt built from ``config/persona.py`` and
   ``StartSession.dialog`` carries the same text (``system_role`` for O
   versions, ``character_manifest`` for SC), while the live sensor block stays
   appended to the *user* message so Ollama's prompt cache keeps working.  The
   fake server's own log is checked too, proving the persona survives the
   gzip + framing path instead of only existing in the client's head.

When the voiceHAT capture node is busy (e.g. the always-on ``--no-chat --wake``
service holds it) or missing, the tool uses an internal ``NullDuplex`` so the
protocol/state-machine half is still verified without touching ALSA.

Exit code 0 = every check healthy, 1 = failure (see the ``✗`` lines).
"""

from __future__ import annotations

import argparse
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from assistant.app import build_parser, config_from_args          # noqa: E402
from assistant.doubao import DoubaoConfig                        # noqa: E402
from assistant.router import AudioRouter, State                   # noqa: E402


class NullDuplex:
    """``DuplexAudio`` stand-in: same API, no ALSA (headless / mic busy).

    Used when the voiceHAT capture node is held by another process (for example
    the always-on ``--no-chat --wake`` service).  The cloud protocol, the
    router thread and the text de-duplication are exercised exactly as with
    real hardware; only the microphone/speaker are replaced.
    """

    def __init__(self, cfg=None, log=None, device=None) -> None:
        self.device = -1
        self.device_name = "null（无音频设备）"
        self.played_bytes = 0
        self.captured_bytes = 0
        self.pending = 0

    def open_input(self) -> "NullDuplex":
        return self

    def open_output(self) -> None:
        pass

    def close(self) -> None:
        pass

    def close_output(self) -> None:
        pass

    def get_frame(self, timeout: float = 0.0) -> bytes | None:
        return None                      # the router sends silence instead

    def get_wake_block(self, timeout: float = 0.2) -> bytes | None:
        time.sleep(min(max(0.0, timeout), 0.02))
        return None

    def flush_input(self) -> int:
        return 0

    def play_pcm24k(self, pcm: bytes) -> int:
        self.played_bytes += len(pcm)
        return len(pcm) * 2

    def pending_bytes(self) -> int:
        return 0

    def clear_playback(self) -> int:
        return 0

    def wait_idle(self, timeout: float = 10.0) -> bool:
        return True


class RecordingLog:
    """Stand-in for ``EventLog``: keeps the event kinds for assertions."""

    def __init__(self, verbose: bool = False) -> None:
        self.events: list[tuple[str, dict]] = []
        self.verbose = verbose
        self._lock = threading.Lock()

    def emit(self, kind: str, **fields) -> None:
        with self._lock:
            self.events.append((kind, fields))
        if self.verbose:
            summary = fields.get("summary") or fields.get("text") or ""
            print(f"    [{kind}] {str(summary)[:80]}", flush=True)

    def kinds(self) -> list[str]:
        with self._lock:
            return [kind for kind, _ in self.events]


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_state(router: AudioRouter, want: tuple[State, ...],
               timeout: float) -> State:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = router.state
        if state in want:
            return state
        time.sleep(0.1)
    return router.state


class TrapSpotter:
    """Wake spotter that records every ``feed`` (must stay at 0 while online)."""

    def __init__(self) -> None:
        self.fed = 0

    def feed(self, block: bytes) -> None:
        self.fed += 1
        return None


def check_no_local_interrupt(router: AudioRouter, log: RecordingLog,
                             seconds: float = 20.0) -> list[str]:
    """Cloud session must never consult the local spotter (task: no interrupt).

    Runs ``AudioRouter._online`` with a fake duplex device that *always* has
    wake blocks available and a spotter that records being fed.  The fake server
    answers the uploaded silence (ASR + TTS), then the idle timeout closes the
    session; nothing may arrive through ``doubao_wake_interrupt``.
    """
    import asyncio

    audio = NullDuplex()
    audio.get_frame = lambda timeout=0.0: b"\x00" * 640
    audio.get_wake_block = lambda timeout=0.2: b"\x00" * 3200
    trap = TrapSpotter()
    original = router._new_spotter
    router._new_spotter = lambda: (trap, None)      # type: ignore[assignment]
    before = len(log.kinds())

    async def _session():
        async with asyncio.timeout(seconds):
            return await router._online(audio, None)

    try:
        outcome, reason = asyncio.run(_session())
    except TimeoutError:
        return [f"在线会话超过 {seconds:.0f}s 仍未结束"]
    finally:
        router._new_spotter = original               # type: ignore[assignment]
    print(f"  在线会话 -> ({outcome!r}, {reason!r})，spotter.feed 调用 {trap.fed} 次",
          flush=True)
    problems: list[str] = []
    if trap.fed:
        problems.append(f"云端会话期间本地唤醒词仍在解码（feed={trap.fed}）")
    if outcome in ("interrupted", "fallback", "failed"):
        problems.append(f"会话被本地/异常结束: {outcome}（{reason}）")
    kinds = log.kinds()[before:]
    if "doubao_wake_interrupt" in kinds:
        problems.append("出现了 doubao_wake_interrupt（本地打断）")
    if "doubao_asr_final" in kinds:
        finals = [f for k, f in log.events if k == "doubao_asr_final"]
        if finals and finals[-1].get("text") != "你好":
            problems.append(f"云端 ASR 文本不对: {finals[-1].get('text')!r}")
    return problems


def check_answer_frames() -> list[str]:
    """Reply-text frames: real service (550 fragments + 351) and fake (500 + 350).

    Pure protocol logic, no socket and no ALSA, so it runs in milliseconds and
    always executes -- even when the sound card is busy.
    """
    from assistant.doubao import (EVENT_CHAT_RESPONSE, EVENT_CHAT_TTS_TEXT,
                                  EVENT_TTS_SENTENCE_END,
                                  EVENT_TTS_SENTENCE_START)
    from assistant.router import fold_answer_frame

    def frame(event: int, key: str, value: str) -> dict:
        return {"event": event, "payload_msg": {key: value}}

    problems: list[str] = []
    full = "我是你的好朋友小康呀，随时都能陪你聊天！"

    # (a) real service: 550 fragments (payload.content), empty 350, then 351
    parts: list[str] = []
    spoken = [fold_answer_frame(parts, EVENT_CHAT_RESPONSE,
                                frame(EVENT_CHAT_RESPONSE, "content", chunk))
              for chunk in ("我", "是你的", "好朋友小康", "呀，随时",
                            "都能陪你", "聊天！")]
    spoken.append(fold_answer_frame(parts, EVENT_TTS_SENTENCE_START,
                                    frame(EVENT_TTS_SENTENCE_START,
                                          "tts_text", "")))
    spoken.append(fold_answer_frame(parts, EVENT_TTS_SENTENCE_END,
                                    frame(EVENT_TTS_SENTENCE_END,
                                          "tts_text", full)))
    merged = "".join(parts).strip()
    print(f"  550×6 + 351 -> {merged!r}，逐条日志 {len([s for s in spoken if s])} 条",
          flush=True)
    if merged != full:
        problems.append(f"550 片段合并结果不对: {merged!r} != {full!r}")
    if [s for s in spoken if s]:
        problems.append(f"550 片段/重复整句不该逐条记日志: "
                        f"{[s for s in spoken if s]}")

    # (b) emulator: 500 already carries the answer, 351 repeats it
    parts = []
    first = fold_answer_frame(parts, EVENT_CHAT_TTS_TEXT,
                              frame(EVENT_CHAT_TTS_TEXT, "tts_text", "你好呀"))
    dup = fold_answer_frame(parts, EVENT_TTS_SENTENCE_END,
                            frame(EVENT_TTS_SENTENCE_END, "tts_text", "你好呀"))
    print(f"  500 + 351 -> {''.join(parts)!r}，首条日志={first!r}", flush=True)
    if "".join(parts) != "你好呀":
        problems.append(f"500 之后重复的 351 让回答翻倍: {''.join(parts)!r}")
    if dup:
        problems.append("重复的 351 又被记了一次 doubao_tts_sentence")
    return problems


def check_persona() -> list[str]:
    """人设注入（离线部分）：本地 Qwen 的 system 消息 + 云端 ``StartSession``。

    Both paths must carry the *same* text from :mod:`config.persona`, otherwise
    the assistant answers as 小康 online and as a generic bot once the Wi-Fi
    drops.  No socket, no ALSA: this runs even when the card is busy, which is
    exactly when someone is debugging "为什么联网后换了个人".
    """
    from assistant.config import Config
    from assistant.doubao import DoubaoConfig
    from assistant.llm import OllamaClient
    from config.persona import (XIAOKANG_BOT_NAME, XIAOKANG_SPEAKING_STYLE,
                                XIAOKANG_SYSTEM_PROMPT)

    problems: list[str] = []
    persona = XIAOKANG_SYSTEM_PROMPT
    for must in ("小康", "陪伴", "两句话", "通俗易懂",
                 "我一个本地小助手查不到", "身体和安全"):
        if must not in persona:
            problems.append(f"人设缺少关键词 {must!r}")

    # 1) 本地：messages[0] 是静态人设，实时数据进的是当轮 user 消息
    cfg = Config(root=ROOT)
    cfg.resolve_paths()
    llm = OllamaClient(cfg, RecordingLog())
    system = llm.build_system_prompt()
    sensor = "温度 22.5℃，湿度 46%，雷达：有人"
    messages = llm._messages("屋里现在多少度", sensor_text=sensor)
    first, last = messages[0], messages[-1]
    print(f"  本地 system {len(system)}字（人设 {len(persona)}字），"
          f"messages={len(messages)}", flush=True)
    if not system.startswith(persona):
        problems.append("本地 system 提示词没有以小康人设开头")
    if XIAOKANG_BOT_NAME not in system:
        problems.append("本地 system 提示词里没有“小康”")
    if first.get("role") != "system" or first.get("content") != system:
        problems.append(f"messages[0] 不是 system 人设: {first.get('role')!r}")
    if "22.5" in system:
        problems.append("传感器数据混进了 system 提示词（Ollama 缓存会失效）")
    content = str(last.get("content") or "")
    if last.get("role") != "user" or "【实时环境数据】" not in content:
        problems.append(f"传感器数据没有追加到用户消息: {content[:40]!r}")
    if "22.5" not in content or "屋里现在多少度" not in content:
        problems.append(f"用户消息里缺数据或缺问题: {content[:60]!r}")

    # 2) 云端（O 版本）：dialog.system_role + speaking_style
    o = DoubaoConfig(app_id="fake", access_token="fake")
    dialog = dict(o.start_session_payload()["dialog"])
    print(f"  云端 O 版本 dialog: bot_name={dialog.get('bot_name')!r} "
          f"system_role={len(str(dialog.get('system_role') or ''))}字 "
          f"speaking_style={dialog.get('speaking_style')!r}", flush=True)
    if dialog.get("system_role") != persona:
        problems.append("StartSession 的 system_role 不是小康人设")
    if dialog.get("bot_name") != XIAOKANG_BOT_NAME:
        problems.append(f"bot_name 不是小康: {dialog.get('bot_name')!r}")
    if dialog.get("speaking_style") != XIAOKANG_SPEAKING_STYLE:
        problems.append(f"speaking_style 不对: {dialog.get('speaking_style')!r}")
    if dialog.get("character_manifest"):
        problems.append("O 版本不该同时带 character_manifest")

    # 3) 云端（SC 版本）：人设只能走 character_manifest
    sc = DoubaoConfig(app_id="fake", access_token="fake", model="SC_1.0.0.1")
    dialog_sc = dict(sc.start_session_payload()["dialog"])
    if dialog_sc.get("character_manifest") != persona:
        problems.append("SC 版本的 character_manifest 不是小康人设")
    if "system_role" in dialog_sc:
        problems.append("SC 版本不该带 system_role（服务端会报参数错误）")

    # 4) 关掉注入的逃生口
    off = DoubaoConfig(app_id="fake", access_token="fake", system_role="")
    dialog_off = dict(off.start_session_payload()["dialog"])
    if dialog_off.get("system_role") or dialog_off.get("character_manifest"):
        problems.append("DOUBAO_SYSTEM_ROLE 置空后仍然注入了人设")
    return problems


def check_persona_wire(server_log: Path, server_fh) -> list[str]:
    """线上证据：假服务端把它解码到的 ``dialog`` 打印到了自己的日志里。

    StartSession 是 gzip 压缩的 JSON，客户端单测只能证明"打算发什么"；这一条
    读的是服务端实际收到的内容，证明人设没有被 framing/压缩环节吃掉。
    """
    from config.persona import XIAOKANG_BOT_NAME, XIAOKANG_SYSTEM_PROMPT

    server_fh.flush()
    try:
        text = server_log.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    hits = [ln.strip() for ln in text.splitlines()
            if "StartSession dialog:" in ln]
    if not hits:
        return ["假服务端没收到 StartSession dialog（人设未上线）"]
    line = hits[-1]
    print(f"  线上载荷: {line}", flush=True)
    problems: list[str] = []
    if f"system_role={len(XIAOKANG_SYSTEM_PROMPT)}字" not in line:
        problems.append(f"线上 StartSession 人设字数不对: {line}")
    if f"bot_name={XIAOKANG_BOT_NAME!r}" not in line:
        problems.append(f"线上 StartSession bot_name 不对: {line}")
    return problems


def main() -> int:
    ap = argparse.ArgumentParser(description="云端文本链路自检（ChatTextQuery）")
    ap.add_argument("--text", default="你是谁", help="要发送的文本")
    ap.add_argument("--expect", default="你好呀", help="假服务端的固定回答")
    ap.add_argument("--timeout", type=float, default=40.0)
    ap.add_argument("--device", default="auto", help="auto | 索引 | 名字片段")
    ap.add_argument("--null-audio", action="store_true",
                    help="不打开声卡（默认在声卡被占用时自动启用）")
    ap.add_argument("--verbose", action="store_true", help="打印每个事件")
    args = ap.parse_args()

    cfg = config_from_args(build_parser().parse_args(
        ["--quiet", "--sensor", "sim"]))
    cfg.doubao_audio_device = args.device
    cfg.wake_words = ()          # no Vosk model needed for a text-only check
    null_audio = args.null_audio
    if not null_audio:
        from assistant.duplex import DuplexAudio as _RealDuplex
        probe = _RealDuplex(cfg)
        try:
            probe.open_input()
        except Exception as exc:                             # noqa: BLE001
            null_audio = True
            print(f"  ⚠ 声卡不可用（{exc}），改用 NullDuplex 只验证云端链路",
                  flush=True)
        finally:
            probe.close()
    if null_audio:
        import assistant.router as router_module
        router_module.DuplexAudio = NullDuplex            # type: ignore[assignment]
    port = free_port()
    server_log = Path(tempfile.mkdtemp()) / "fake_doubao.log"
    server_fh = server_log.open("wb")
    server = subprocess.Popen(
        [sys.executable, str(ROOT / "tools" / "fake_doubao_server.py"),
         "--serve", "--seconds", "120", "--port", str(port)],
        stdout=server_fh, stderr=subprocess.STDOUT)
    ready = False
    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline:
        if server.poll() is not None:
            break
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                ready = True
                break
        except OSError:
            time.sleep(0.1)
    if not ready:
        server_fh.flush()
        text = server_log.read_text(encoding="utf-8", errors="replace")
        print(f"  ✗ 假服务端未就绪（port {port}）:\n{text[-1500:]}", flush=True)
        server.terminate()
        return 1
    log = RecordingLog(args.verbose)
    dcfg = DoubaoConfig(app_id="fake", access_token="fake",
                        url=f"ws://127.0.0.1:{port}", connect_timeout=5.0,
                        idle_timeout=3.0)
    router = AudioRouter(cfg, log, dcfg, get_model=lambda: None,
                         ack=lambda: None, offline_turn=lambda hit: {},
                         enter_voice=lambda: None, exit_voice=lambda: None)
    problems: list[str] = []
    try:
        print("  1) 人设注入：本地 system 消息 + 云端 StartSession dialog"
              "（联网/断网必须是同一个“小康”）", flush=True)
        problems.extend(check_persona())

        print("  2) 云端会话期间本地唤醒词必须完全静默（任务：不打断云端）",
              flush=True)
        problems.extend(check_no_local_interrupt(router, log))

        print("  3) 终端文本必须走 ChatTextQuery（任务：文字不落本地 Qwen）",
              flush=True)
        router.start()
        state = wait_state(router, (State.IDLE, State.OFFLINE), 15.0)
        print(f"  路由状态 {state.value}，假服务端 ws://127.0.0.1:{port}",
              flush=True)
        before = len(log.kinds())
        t0 = time.monotonic()
        res = router.ask_text(args.text, timeout=args.timeout)
        elapsed = time.monotonic() - t0
        print(f"  ask_text({args.text!r}) -> {res}（{elapsed:.1f}s）", flush=True)
        if not res.get("ok"):
            problems.append(f"云端文本失败: {res.get('error')}")
        if str(res.get("reply", "")) != args.expect:
            problems.append(f"回答文本不对: {res.get('reply')!r} != {args.expect!r}")
        if float(res.get("pcm_kb") or 0) <= 0:
            problems.append("没有收到 TTS 音频")
        if router.text_turns != 1:
            problems.append(f"text_turns={router.text_turns} != 1")
        kinds = log.kinds()[before:]
        for wanted in ("doubao_text_query", "doubao_text_reply"):
            if wanted not in kinds:
                problems.append(f"缺少事件 {wanted}")
        if "doubao_wake_interrupt" in kinds:
            problems.append("会话内仍然触发了本地唤醒打断")
        if router.interrupts:
            problems.append(f"interrupts={router.interrupts} != 0")
        if elapsed > args.timeout:
            problems.append(f"耗时 {elapsed:.1f}s 超过 {args.timeout:.0f}s")

        print("  4) 回答文本帧：真实服务端 550 片段 + 351 整句（模拟端 500 + 350）",
              flush=True)
        problems.extend(check_answer_frames())

        print("  5) 线上载荷核对：StartSession 里确实带着小康人设", flush=True)
        problems.extend(check_persona_wire(server_log, server_fh))
    finally:
        router.stop()
        router.join(timeout=5.0)
        server.terminate()
        try:
            server.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            server.kill()
        server_fh.close()
    for line in problems:
        print(f"  ✗ {line}", flush=True)
    print("CLOUD_TEXT_OK" if not problems else "CLOUD_TEXT_FAIL", flush=True)
    return 0 if not problems else 1


if __name__ == "__main__":
    raise SystemExit(main())
