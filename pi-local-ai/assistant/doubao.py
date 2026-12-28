"""Volcengine Doubao real-time voice dialogue (end-to-end S2S) client.

This module is **protocol only**: it does not touch ALSA, the microphone or the
speaker.  Splitting it out keeps the binary framing testable without a Pi, and
lets ``test_doubao_ws.py`` use exactly the same code as the assistant.

Wire format (all integers are big-endian):

    +0  version(4b) | header size(4b)      always 0x11
    +1  message type(4b) | flags(4b)
    +2  serialization(4b) | compression(4b)
    +3  reserved
    +4  event id                         (4 bytes, only with MSG_WITH_EVENT)
        session id length + session id   (only for session-scoped requests)
        payload length + payload         (gzip'ed JSON / gzip'ed PCM)

Server events that matter here:

    152 SessionFinished, 153 SessionFailed, 350 TTSSentenceStart,
    351 TTSSentenceEnd, 352 TTSResponse, 359 TTSEnded,
    450 ASRInfo, 451 ASRResponse, 459 ASREnded,
    500 ChatTTSText, 502 ChatRAGText, 550 ChatResponse

Notes
-----
* On the real ``v3/realtime/dialogue`` service a text turn streams its answer
  as many ``ChatResponse`` (550) frames carrying ``payload_msg.content`` (one
  fragment each); ``350`` has an **empty** ``text`` and the complete sentence
  only arrives in ``351``.  So a reply is assembled from 550 and/or 500/350/351
  — see :func:`assistant.router._merge_reply`.
* Microphone audio must be **gzip compressed** even though it is raw PCM; the
  compression bits in the header describe the payload, not the content type.
* ``ASRInfo`` (450) means "the user started talking": the client must drop every
  queued TTS byte, otherwise the reply talks over the user.
* There is no documented ``ClientInterrupt`` request event in the public S2S
  protocol.  Truncating a turn is done with ``FinishSession`` (102); the server
  keeps only the spoken part of the reply in context when
  ``dialog.extra.enable_conversation_truncate`` is true.  :meth:`DoubaoClient.
  interrupt` therefore sends 102, plus an optional configured event id for
  deployments where one is available.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import os
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# 人设与本地 Qwen 共用 ``config/persona.py``：联网时是“小康”，断网后仍是同一个
# 小康。``StartSession.dialog`` 的字段名按模型版本二选一（O: system_role，
# SC: character_manifest），见 :func:`config.persona.doubao_dialog`。
from config.persona import (doubao_dialog, is_sc_model,
                            XIAOKANG_BOT_NAME, XIAOKANG_SPEAKING_STYLE,
                            XIAOKANG_SYSTEM_PROMPT)

#: Project root, used to find ``config/doubao.json`` / ``.env``.
PROJECT_ROOT = Path(__file__).resolve().parent.parent

# --------------------------------------------------------------------------
# protocol constants
# --------------------------------------------------------------------------
PROTOCOL_VERSION = 0b0001
DEFAULT_HEADER_SIZE = 0b0001

CLIENT_FULL_REQUEST = 0b0001
CLIENT_AUDIO_ONLY_REQUEST = 0b0010
SERVER_FULL_RESPONSE = 0b1001
SERVER_ACK = 0b1011
SERVER_ERROR_RESPONSE = 0b1111

NO_SEQUENCE = 0b0000
POS_SEQUENCE = 0b0001
NEG_SEQUENCE = 0b0010
MSG_WITH_EVENT = 0b0100

NO_SERIALIZATION = 0b0000
JSON = 0b0001

NO_COMPRESSION = 0b0000
GZIP = 0b0001

EVENT_START_CONNECTION = 1
EVENT_FINISH_CONNECTION = 2
EVENT_START_SESSION = 100
EVENT_FINISH_SESSION = 102
EVENT_SESSION_FINISHED = 152
EVENT_SESSION_FAILED = 153
EVENT_TASK_REQUEST = 200
EVENT_SAY_HELLO = 300
EVENT_TTS_SENTENCE_START = 350
EVENT_TTS_SENTENCE_END = 351
EVENT_TTS_RESPONSE = 352
EVENT_TTS_ENDED = 359
EVENT_ASR_INFO = 450
EVENT_ASR_RESPONSE = 451
EVENT_ASR_ENDED = 459
EVENT_CHAT_TTS_TEXT = 500
EVENT_CHAT_TEXT_QUERY = 501
EVENT_CHAT_RAG_TEXT = 502
#: Streaming answer text of the real service (``payload_msg.content``, one
#: fragment per event).  550 is what ``v3/realtime/dialogue`` actually sends for
#: a text question; 500 is only used by some emulators.
EVENT_CHAT_RESPONSE = 550

EVENT_NAMES = {
    EVENT_SESSION_FINISHED: "SessionFinished",
    EVENT_SESSION_FAILED: "SessionFailed",
    EVENT_TTS_SENTENCE_START: "TTSSentenceStart",
    EVENT_TTS_SENTENCE_END: "TTSSentenceEnd",
    EVENT_TTS_RESPONSE: "TTSResponse",
    EVENT_TTS_ENDED: "TTSEnded",
    EVENT_ASR_INFO: "ASRInfo",
    EVENT_ASR_RESPONSE: "ASRResponse",
    EVENT_ASR_ENDED: "ASREnded",
}

WS_URL = "wss://openspeech.bytedance.com/api/v3/realtime/dialogue"
DEFAULT_RESOURCE_ID = "volc.speech.dialog"
DEFAULT_APP_KEY = "PlgvMymc7f3tQnJ6"

INPUT_RATE = 16000
INPUT_CHANNELS = 1
CHUNK_MS = 20
#: one 20 ms frame of 16 kHz mono S16_LE (the server expects 20 ms chunks)
CHUNK_BYTES = INPUT_RATE * 2 * CHUNK_MS // 1000          # 640

OUTPUT_RATE = 24000
OUTPUT_FORMAT = "pcm_s16le"


class DoubaoError(RuntimeError):
    """Any protocol/transport failure; the router falls back to local mode."""


class DoubaoConfigError(DoubaoError):
    """Credentials are missing or obviously wrong (never contains the secret)."""


# --------------------------------------------------------------------------
# framing
# --------------------------------------------------------------------------
def generate_header(message_type: int = CLIENT_FULL_REQUEST,
                    flags: int = MSG_WITH_EVENT,
                    serial: int = JSON,
                    compression: int = GZIP,
                    version: int = PROTOCOL_VERSION,
                    reserved: int = 0x00) -> bytearray:
    """Build the fixed 4-byte header (no extension headers are used)."""
    return bytearray([
        (version << 4) | DEFAULT_HEADER_SIZE,
        (message_type << 4) | flags,
        (serial << 4) | compression,
        reserved,
    ])


def _gzip(data: bytes) -> bytes:
    # mtime=0 keeps frames byte-stable, which makes packet captures comparable.
    return gzip.compress(data, mtime=0)


def build_request(event: int, *, session_id: str | None = None,
                  payload: dict[str, Any] | None = None,
                  audio: bytes | None = None) -> bytes:
    """Serialize one client event.

    ``audio`` selects the audio-only request (no serialization, gzip PCM);
    ``payload`` is JSON.  ``session_id`` is omitted for connection-scoped
    events (StartConnection / FinishConnection).
    """
    if audio is not None:
        header = generate_header(CLIENT_AUDIO_ONLY_REQUEST,
                                 MSG_WITH_EVENT, NO_SERIALIZATION, GZIP)
        body = _gzip(audio)
    else:
        header = generate_header(CLIENT_FULL_REQUEST, MSG_WITH_EVENT, JSON, GZIP)
        body = _gzip(json.dumps(payload or {}, ensure_ascii=False).encode("utf-8"))

    frame = bytearray(header)
    frame.extend(int(event).to_bytes(4, "big"))
    if session_id:
        sid = str(session_id).encode("utf-8")
        frame.extend(len(sid).to_bytes(4, "big"))
        frame.extend(sid)
    frame.extend(len(body).to_bytes(4, "big"))
    frame.extend(body)
    return bytes(frame)


def parse_frame(frame: bytes | str) -> dict[str, Any]:
    """Decode one server frame into a plain dict.

    Returns ``{}`` for text frames / truncated data instead of raising: a
    keep-alive ping must not kill the session.
    """
    if isinstance(frame, str) or len(frame) < 4:
        return {}
    version = frame[0] >> 4
    header_size = frame[0] & 0x0F
    msg_type = frame[1] >> 4
    flags = frame[1] & 0x0F
    serial = frame[2] >> 4
    compression = frame[2] & 0x0F
    payload = frame[header_size * 4:]
    out: dict[str, Any] = {
        "version": version,
        "message_type_num": msg_type,
        "flags": flags,
        "serial": serial,
        "compression": compression,
    }

    if msg_type in (SERVER_FULL_RESPONSE, SERVER_ACK):
        out["message_type"] = ("SERVER_ACK" if msg_type == SERVER_ACK
                               else "SERVER_FULL_RESPONSE")
        if flags & (POS_SEQUENCE | NEG_SEQUENCE) and len(payload) >= 4:
            out["seq"] = int.from_bytes(payload[:4], "big", signed=False)
            payload = payload[4:]
        if flags & MSG_WITH_EVENT and len(payload) >= 4:
            out["event"] = int.from_bytes(payload[:4], "big", signed=False)
            payload = payload[4:]
        if len(payload) < 4:
            return out
        sid_len = int.from_bytes(payload[:4], "big", signed=True)
        if sid_len < 0 or len(payload) < 4 + sid_len + 4:
            out["payload_msg"] = b""
            out["payload_size"] = 0
            return out
        out["session_id"] = payload[4:4 + sid_len].decode("utf-8", "replace")
        payload = payload[4 + sid_len:]
        size = int.from_bytes(payload[:4], "big", signed=False)
        out["payload_size"] = size
        body = payload[4:4 + size] if size else payload[4:]
    elif msg_type == SERVER_ERROR_RESPONSE:
        out["message_type"] = "SERVER_ERROR"
        if len(payload) >= 8:
            out["code"] = int.from_bytes(payload[:4], "big", signed=False)
            size = int.from_bytes(payload[4:8], "big", signed=False)
            out["payload_size"] = size
            body = payload[8:8 + size]
        else:
            out["payload_size"] = 0
            body = b""
    else:
        out["message_type"] = f"UNKNOWN_{msg_type}"
        return out

    if compression == GZIP and body:
        try:
            body = gzip.decompress(body)
        except OSError as exc:
            raise DoubaoError(f"gzip 解压失败: {exc}") from exc

    if serial == JSON and body:
        try:
            out["payload_msg"] = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            # Binary TTS can be tagged as JSON in some deployments; keep bytes.
            out["payload_msg"] = body
    else:
        out["payload_msg"] = body
    return out


def audio_payload(message: dict[str, Any]) -> bytes | None:
    """Return the PCM bytes carried by a server frame, if any.

    Audio normally arrives as ``SERVER_ACK`` with a binary payload, but the
    documented ``TTSResponse`` (352) event carries it too.  Both are handled.
    """
    if message.get("message_type") == "SERVER_ERROR":
        return None
    body = message.get("payload_msg")
    if not isinstance(body, (bytes, bytearray)) or not body:
        return None
    if message.get("message_type") == "SERVER_ACK":
        return bytes(body)
    if message.get("event") == EVENT_TTS_RESPONSE:
        return bytes(body)
    return None


# --------------------------------------------------------------------------
# credentials / session configuration
# --------------------------------------------------------------------------
#: Short JSON keys -> the environment variable they stand for.
CREDENTIAL_ALIASES = {
    "app_id": "DOUBAO_APP_ID",
    "access_token": "DOUBAO_ACCESS_TOKEN",
    "secret_key": "DOUBAO_SECRET_KEY",
}

#: Read in this order when ``DOUBAO_CONFIG`` is not set.
CREDENTIAL_PATHS = ("config/doubao.json", ".env")


def _strip_quotes(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        value = value[1:-1]
    return value.strip()


def _read_credential_file(path: Path) -> dict[str, str]:
    """Read a JSON file or a ``KEY=VALUE`` file into ``DOUBAO_*`` names.

    ``config/doubao.json`` is the documented format::

        {"app_id": "123", "access_token": "xxx"}

    Full names (``{"DOUBAO_APP_ID": "123"}``) are accepted too, and a ``.env``
    with ``export DOUBAO_APP_ID=...`` lines works as well, so either habit is
    fine.  Values are stripped; empty ones are ignored.
    """
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise DoubaoConfigError(f"无法读取凭据文件 {path}: {exc}") from exc

    text = raw.strip()
    out: dict[str, str] = {}
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise DoubaoConfigError(
                f"凭据文件 {path} 不是合法 JSON（第 {exc.lineno} 行）: {exc.msg}") from exc
        if not isinstance(data, dict):
            raise DoubaoConfigError(f"凭据文件 {path} 的顶层必须是 JSON 对象")
        for key, value in data.items():
            name = str(key).strip()
            if not name or value is None or isinstance(value, (dict, list)):
                continue
            upper = name.upper()
            if upper.startswith("DOUBAO_"):
                env_name = upper
            else:
                env_name = CREDENTIAL_ALIASES.get(name.lower(), "")
            value_text = str(value).strip()
            if env_name and value_text:
                out[env_name] = value_text
        return out

    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        name, value = line.split("=", 1)
        name = name.strip()
        value_text = _strip_quotes(value)
        if not name or not value_text:
            continue
        upper = name.upper()
        env_name = upper if upper.startswith("DOUBAO_") \
            else CREDENTIAL_ALIASES.get(name.lower(), "")
        if env_name:
            out[env_name] = value_text
    return out


def credential_files(env: dict[str, str] | None = None) -> list[Path]:
    """Credential files to try, in priority order (missing ones are skipped).

    ``DOUBAO_CONFIG=/path/to/file.json`` overrides the default list, and then
    the file must exist (a typo should not silently disable the cloud path).
    """
    src = dict(os.environ if env is None else env)
    explicit = str(src.get("DOUBAO_CONFIG", "") or "").strip()
    if explicit:
        path = Path(explicit).expanduser()
        if path.is_dir():
            path = path / "doubao.json"
        if not path.exists():
            raise DoubaoConfigError(f"DOUBAO_CONFIG 指向的文件不存在: {path}")
        return [path]
    return [PROJECT_ROOT / rel for rel in CREDENTIAL_PATHS]


def load_credential_env(env: dict[str, str] | None = None) -> dict[str, str]:
    """Merge the credential files into ``DOUBAO_*`` values (files never win)."""
    out: dict[str, str] = {}
    for path in credential_files(env):
        if not path.exists():
            continue
        for name, value in _read_credential_file(path).items():
            out.setdefault(name, value)
    return out


@dataclass
class DoubaoConfig:
    """Connection + session parameters, normally loaded from the environment.

    Credentials come from ``DOUBAO_*`` environment variables first and from
    ``config/doubao.json`` (or ``.env``) when a variable is unset, so a Pi can
    keep them on disk instead of exporting them on every boot.  Nothing here is
    written to the event log or printed, so ``ps``/logs never leak the token.
    """

    app_id: str
    access_token: str
    secret_key: str = ""
    url: str = WS_URL
    resource_id: str = DEFAULT_RESOURCE_ID
    app_key: str = DEFAULT_APP_KEY
    model: str = "1.2.1.1"
    speaker: str = "zh_female_vv_jupiter_bigtts"
    #: 人设：默认就是 ``config/persona.py`` 的小康（云端与本地一致）。
    #: ``DOUBAO_SYSTEM_ROLE=`` （显式置空）可以关掉注入，交给控制台的智能体配置。
    system_role: str = XIAOKANG_SYSTEM_PROMPT
    speaking_style: str = XIAOKANG_SPEAKING_STYLE      # 仅 O 版本支持
    #: SC 版本的人设字段（``dialog.character_manifest``）；留空时用 ``system_role``。
    character_manifest: str = ""
    bot_name: str = XIAOKANG_BOT_NAME
    city: str = ""
    idle_timeout: float = 10.0
    recv_timeout: int = 10
    end_window_ms: int = 1200
    truncate: bool = True
    connect_timeout: float = 8.0
    read_timeout: float = 30.0
    interrupt_event: int = 0
    max_session: float = 120.0

    def __post_init__(self) -> None:
        self.app_id = str(self.app_id or "").strip()
        self.access_token = str(self.access_token or "").strip()
        self.secret_key = str(self.secret_key or "").strip()
        self.idle_timeout = max(3.0, float(self.idle_timeout))
        self.recv_timeout = max(10, min(120, int(self.recv_timeout)))
        self.connect_timeout = max(1.0, float(self.connect_timeout))
        self.max_session = max(15.0, float(self.max_session))

    @property
    def configured(self) -> bool:
        return bool(self.app_id and self.access_token)

    def headers(self) -> dict[str, str]:
        if not self.configured:
            raise DoubaoConfigError(
                "缺少豆包凭据：请设置环境变量 DOUBAO_APP_ID 和 "
                "DOUBAO_ACCESS_TOKEN（Secret Key 只需保存在 DOUBAO_SECRET_KEY）")
        return {
            "X-Api-App-ID": self.app_id,
            "X-Api-Access-Key": self.access_token,
            "X-Api-Resource-Id": self.resource_id,
            "X-Api-App-Key": self.app_key,
            "X-Api-Connect-Id": str(uuid.uuid4()),
        }

    def start_session_payload(self) -> dict[str, Any]:
        """StartSession JSON: ASR endpointing, TTS format, persona, truncation.

        ``model`` is the console version of the end-to-end model (the public
        demo uses ``"O"``; ``"1.2.1.1"`` is the classic version).  A mismatch
        shows up as a StartSession error, not as silence, so it is safe to
        expose as an environment variable.

        The persona comes from :func:`config.persona.doubao_dialog`, which picks
        ``dialog.system_role`` (O) or ``dialog.character_manifest`` (SC).  Both
        fields carry the *same* text as the local Qwen system prompt, so the
        assistant keeps one voice online and offline.
        """
        dialog_extra: dict[str, Any] = {
            "input_mod": "audio",
            "recv_timeout": self.recv_timeout,
            "model": self.model,
            # Keeps the context in sync with what the user actually heard after
            # a barge-in / interrupt: unspoken text is dropped server-side.
            "enable_conversation_truncate": bool(self.truncate),
        }
        if self.city:
            dialog_extra["location"] = {"city": self.city}
        dialog = doubao_dialog(model=self.model, persona=self.system_role,
                               bot_name=self.bot_name,
                               speaking_style=self.speaking_style,
                               character_manifest=self.character_manifest)
        dialog["extra"] = dialog_extra
        payload: dict[str, Any] = {
            "asr": {
                "extra": {
                    # 1.2 s of silence is not "end of turn" yet; the router's
                    # own idle timer closes the session much later.
                    "end_smooth_window_ms": int(self.end_window_ms),
                },
            },
            "tts": {
                "speaker": self.speaker,
                "audio_config": {
                    "channel": 1,
                    "format": OUTPUT_FORMAT,
                    "sample_rate": OUTPUT_RATE,
                },
            },
            "dialog": dialog,
        }
        return payload

    @property
    def persona_field(self) -> str:
        """Which dialog field carries the persona (for logs/banners)."""
        return "character_manifest" if is_sc_model(self.model) else "system_role"

    @property
    def persona_chars(self) -> int:
        """Length of the injected persona (0 = injection disabled)."""
        dialog = doubao_dialog(model=self.model, persona=self.system_role,
                               bot_name=self.bot_name,
                               speaking_style=self.speaking_style,
                               character_manifest=self.character_manifest)
        return len(str(dialog.get(self.persona_field) or ""))

    # ------------------------------------------------------------------ env
    @classmethod
    def from_env(cls, env: dict[str, str] | None = None,
                 **overrides: Any) -> "DoubaoConfig":
        """Load from ``DOUBAO_*`` variables, then ``config/doubao.json``.

        Real environment variables always win; only names that are unset (or
        empty) are filled from ``$DOUBAO_CONFIG``, ``config/doubao.json`` or
        ``.env`` — see :func:`load_credential_env`.  Recognised names (all
        optional except ``app_id`` and ``access_token``):

        ``DOUBAO_APP_ID``, ``DOUBAO_ACCESS_TOKEN``, ``DOUBAO_SECRET_KEY``,
        ``DOUBAO_WS_URL``, ``DOUBAO_RESOURCE_ID``, ``DOUBAO_APP_KEY``,
        ``DOUBAO_MODEL``, ``DOUBAO_SPEAKER``, ``DOUBAO_SYSTEM_ROLE``,
        ``DOUBAO_SPEAKING_STYLE``, ``DOUBAO_CHARACTER_MANIFEST``,
        ``DOUBAO_BOT_NAME``, ``DOUBAO_CITY``,
        ``DOUBAO_IDLE_TIMEOUT``, ``DOUBAO_RECV_TIMEOUT``,
        ``DOUBAO_END_WINDOW_MS``, ``DOUBAO_TRUNCATE``,
        ``DOUBAO_CONNECT_TIMEOUT``, ``DOUBAO_INTERRUPT_EVENT``,
        ``DOUBAO_MAX_SESSION``.

        ``DOUBAO_SYSTEM_ROLE`` defaults to the 小康 persona from
        :mod:`config.persona` (the same text the local Qwen prompt uses); set it
        to an empty string to stop injecting a persona.  SC-version models read
        the persona from ``DOUBAO_CHARACTER_MANIFEST`` instead (see
        :func:`config.persona.doubao_dialog`).
        """
        src = dict(os.environ if env is None else env)
        for name, value in load_credential_env(src).items():
            if not str(src.get(name, "") or "").strip():
                src[name] = value

        def text(name: str, default: str = "") -> str:
            return str(src.get(name, default) or "").strip()

        def number(name: str, default: float, cast=float):
            raw = text(name)
            if not raw:
                return cast(default)
            try:
                return cast(raw)
            except ValueError as exc:
                raise DoubaoConfigError(f"环境变量 {name}={raw!r} 不是数字") from exc

        def boolean(name: str, default: bool) -> bool:
            raw = text(name).lower()
            if not raw:
                return default
            if raw in ("1", "true", "yes", "on"):
                return True
            if raw in ("0", "false", "no", "off"):
                return False
            raise DoubaoConfigError(f"环境变量 {name}={raw!r} 不是布尔值")

        values: dict[str, Any] = dict(
            app_id=text("DOUBAO_APP_ID"),
            access_token=text("DOUBAO_ACCESS_TOKEN"),
            secret_key=text("DOUBAO_SECRET_KEY"),
            url=text("DOUBAO_WS_URL", WS_URL),
            resource_id=text("DOUBAO_RESOURCE_ID", DEFAULT_RESOURCE_ID),
            app_key=text("DOUBAO_APP_KEY", DEFAULT_APP_KEY),
            model=text("DOUBAO_MODEL", "1.2.1.1"),
            speaker=text("DOUBAO_SPEAKER", "zh_female_vv_jupiter_bigtts"),
            # 人设：环境变量优先，未设置时用 config/persona.py 的小康；
            # 显式置空（DOUBAO_SYSTEM_ROLE=）表示不注入，交给控制台配置。
            system_role=text("DOUBAO_SYSTEM_ROLE", XIAOKANG_SYSTEM_PROMPT),
            speaking_style=text("DOUBAO_SPEAKING_STYLE", XIAOKANG_SPEAKING_STYLE),
            character_manifest=text("DOUBAO_CHARACTER_MANIFEST"),
            bot_name=text("DOUBAO_BOT_NAME", XIAOKANG_BOT_NAME),
            city=text("DOUBAO_CITY"),
            idle_timeout=number("DOUBAO_IDLE_TIMEOUT", 10.0),
            recv_timeout=number("DOUBAO_RECV_TIMEOUT", 10, int),
            end_window_ms=number("DOUBAO_END_WINDOW_MS", 1200, int),
            truncate=boolean("DOUBAO_TRUNCATE", True),
            connect_timeout=number("DOUBAO_CONNECT_TIMEOUT", 8.0),
            interrupt_event=number("DOUBAO_INTERRUPT_EVENT", 0, int),
            max_session=number("DOUBAO_MAX_SESSION", 120.0),
        )
        values.update(overrides)
        return cls(**values)


# --------------------------------------------------------------------------
# client
# --------------------------------------------------------------------------
class DoubaoClient:
    """One WebSocket connection + one dialogue session.

    Lifecycle::

        await client.connect()           # TCP/TLS + StartConnection(1)
        await client.start_session()     # StartSession(100)
        await client.send_audio(pcm)     # TaskRequest(200), 20 ms per call
        msg = await client.recv()        # ... until the turn ends
        await client.finish_session()    # FinishSession(102)
        await client.finish_connection() # FinishConnection(2)
        await client.close()
    """

    def __init__(self, cfg: DoubaoConfig, session_id: str | None = None,
                 log=None) -> None:
        self.cfg = cfg
        self.session_id = session_id or str(uuid.uuid4())
        self.log = log
        self.ws = None
        self.logid = ""
        self._started = False
        self._session_started = False

    # ------------------------------------------------------------- lifecycle
    async def connect(self) -> None:
        import websockets

        headers = self.cfg.headers()
        kwargs: dict[str, Any] = dict(
            additional_headers=headers,
            ping_interval=20,
            ping_timeout=20,
            max_size=None,
            close_timeout=3,
        )
        try:
            # Do not let an HTTPS_PROXY in the environment capture the audio
            # stream: the Pi is usually on a direct LAN.
            self.ws = await asyncio.wait_for(
                websockets.connect(self.cfg.url, proxy=None, **kwargs),
                timeout=self.cfg.connect_timeout)
        except TypeError:                                    # websockets < 15
            try:
                self.ws = await asyncio.wait_for(
                    websockets.connect(self.cfg.url, **kwargs),
                    timeout=self.cfg.connect_timeout)
            except TypeError:                                # websockets < 14
                self.ws = await asyncio.wait_for(
                    websockets.connect(self.cfg.url, extra_headers=headers,
                                       max_size=None),
                    timeout=self.cfg.connect_timeout)

        self.logid = _response_logid(self.ws)
        await self._send(build_request(EVENT_START_CONNECTION))
        reply = await self._recv(timeout=self.cfg.connect_timeout)
        if reply.get("message_type") == "SERVER_ERROR":
            raise DoubaoError(
                f"StartConnection 失败: {_error_text(reply)} (logid={self.logid})")
        self._started = True

    async def start_session(self) -> dict[str, Any]:
        await self._send(build_request(EVENT_START_SESSION,
                                       session_id=self.session_id,
                                       payload=self.cfg.start_session_payload()))
        reply = await self._recv(timeout=self.cfg.connect_timeout)
        if reply.get("message_type") == "SERVER_ERROR":
            raise DoubaoError(
                f"StartSession 失败: {_error_text(reply)} (model="
                f"{self.cfg.model}, speaker={self.cfg.speaker}, "
                f"logid={self.logid})")
        self._session_started = True
        payload = reply.get("payload_msg")
        return payload if isinstance(payload, dict) else {}

    async def say_hello(self, text: str) -> None:
        """Let the cloud voice speak the wake acknowledgement (optional)."""
        await self._send(build_request(EVENT_SAY_HELLO,
                                       session_id=self.session_id,
                                       payload={"content": text}))

    async def chat_text_query(self, text: str) -> None:
        await self._send(build_request(EVENT_CHAT_TEXT_QUERY,
                                       session_id=self.session_id,
                                       payload={"content": text}))

    async def send_audio(self, pcm: bytes) -> None:
        if len(pcm) % 2:
            pcm = pcm[:-1]
        await self._send(build_request(EVENT_TASK_REQUEST,
                                       session_id=self.session_id, audio=pcm))

    async def recv(self, timeout: float | None = None) -> dict[str, Any]:
        return await self._recv(timeout=timeout or self.cfg.read_timeout)

    async def poll(self, timeout: float = 0.02) -> dict[str, Any] | None:
        """Receive one frame, or ``None`` if nothing arrived within ``timeout``.

        The streaming loop needs a short, non-fatal timeout to keep sending
        20 ms audio frames; :meth:`recv` is for request/response exchanges.
        """
        if self.ws is None:
            raise DoubaoError("WebSocket 未连接")
        try:
            frame = await asyncio.wait_for(self.ws.recv(), timeout=timeout)
        except asyncio.TimeoutError:
            return None
        except Exception as exc:                             # noqa: BLE001
            raise DoubaoError(f"接收失败: {exc}") from exc
        message = parse_frame(frame)
        if message.get("message_type") == "SERVER_ERROR":
            raise DoubaoError(f"服务端错误: {_error_text(message)}")
        return message

    async def finish_session(self) -> None:
        if not self._session_started:
            return
        self._session_started = False
        await self._send(build_request(EVENT_FINISH_SESSION,
                                       session_id=self.session_id))

    async def finish_connection(self) -> None:
        if not self._started:
            return
        self._started = False
        try:
            await self._send(build_request(EVENT_FINISH_CONNECTION))
            await self._recv(timeout=3.0)
        except (DoubaoError, asyncio.TimeoutError, OSError):
            pass

    async def interrupt(self, reason: str = "wake") -> None:
        """Stop the current reply and truncate its unspoken text.

        Sends ``FinishSession`` (the documented way to end a turn) and, when
        ``DOUBAO_INTERRUPT_EVENT`` is configured, the deployment-specific
        client-interrupt event first.  The caller then closes the socket, as
        required for a hard local-wake interrupt.
        """
        if self.cfg.interrupt_event:
            try:
                await self._send(build_request(self.cfg.interrupt_event,
                                               session_id=self.session_id,
                                               payload={"reason": reason}))
            except (DoubaoError, OSError):
                pass
        await self.finish_session()

    async def close(self) -> None:
        ws, self.ws = self.ws, None
        self._started = False
        self._session_started = False
        if ws is not None:
            try:
                await ws.close()
            except Exception:                                # noqa: BLE001
                pass

    # ------------------------------------------------------------------ io
    async def _send(self, frame: bytes) -> None:
        if self.ws is None:
            raise DoubaoError("WebSocket 未连接")
        try:
            await self.ws.send(frame)
        except Exception as exc:                             # noqa: BLE001
            raise DoubaoError(f"发送失败: {exc}") from exc

    async def _recv(self, timeout: float) -> dict[str, Any]:
        if self.ws is None:
            raise DoubaoError("WebSocket 未连接")
        try:
            frame = await asyncio.wait_for(self.ws.recv(), timeout=timeout)
        except asyncio.TimeoutError as exc:
            raise DoubaoError(f"等待服务器响应超时（{timeout:g}s）") from exc
        except Exception as exc:                             # noqa: BLE001
            raise DoubaoError(f"接收失败: {exc}") from exc
        message = parse_frame(frame)
        if message.get("message_type") == "SERVER_ERROR":
            raise DoubaoError(f"服务端错误: {_error_text(message)}")
        return message


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def _response_logid(ws) -> str:
    headers = getattr(ws, "response_headers", None)
    if headers is None:
        response = getattr(ws, "response", None)
        headers = getattr(response, "headers", None)
    if headers is None:
        return ""
    try:
        return str(headers.get("X-Tt-Logid") or "")
    except Exception:                                        # noqa: BLE001
        return ""


def _error_text(message: dict[str, Any]) -> str:
    body = message.get("payload_msg")
    code = message.get("code")
    if isinstance(body, (bytes, bytearray)):
        body = bytes(body).decode("utf-8", "replace")
    if isinstance(body, dict):
        detail = body.get("error") or body.get("message") or body
        if isinstance(detail, dict):
            detail = json.dumps(detail, ensure_ascii=False)
    else:
        detail = str(body or "")
    prefix = f"code={code} " if code else ""
    return f"{prefix}{detail}".strip() or "（无错误详情）"


def mask_token(token: str, keep: int = 4) -> str:
    """``abcd…wxyz`` for safe logging; never print a full credential."""
    token = str(token or "")
    if len(token) <= keep * 2:
        return "*" * len(token)
    return f"{token[:keep]}…{token[-keep:]}"
