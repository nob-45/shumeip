"""Ollama chat client (HTTP, no SDK dependency beyond ``requests``).

Two things matter for the voice UX and both live here:

* **Streaming** -- :meth:`OllamaClient.chat_stream` yields the reply sentence by
  sentence while the model is still writing, so TTS starts on sentence #1
  instead of waiting for the whole answer (~1 s saved on a Pi 4).
* **Live sensor context** -- the current sensor snapshot is appended to the
  *current user message*, never to the system prompt; without it a small text
  model cheerfully explains that it cannot see the temperature.  Keeping the
  system prompt byte-for-byte stable is what lets Ollama reuse its prompt cache
  on later turns (a changing system prompt forces a full re-evaluation).
* **Persona + online weather** -- :meth:`OllamaClient.get_llm_response` is the
  single entry point used by the assistant.  It keeps the "小康" caregiver
  persona, injects sensor state, recognises weather intent, adds real data from
  wttr.in when online, and refuses to invent weather when offline.
"""

from __future__ import annotations

import json
import re
import threading
import time
from typing import Any, Callable, Iterator

import requests

from .config import Config
from .events import EventLog
from .textnorm import normalize_for_speech
from .weather import (WeatherInfo, city_from_text, fetch_weather,
                      is_weather_query)

# Sentence boundaries: every character here ends a *spoken* sentence, so TTS can
# start the moment the model has produced it (this is what makes the first
# words audible ~1 s earlier than a whole-reply hand-off).
SENTENCE_STOPS = "。！？!?；;\n"
CLAUSE_STOPS = "，,、：:…"

#: Indoor/environment questions that need the live sensor snapshot.  The
#: snapshot is appended to the user message only when one of these appears, so
#: greetings (and other small talk) keep a byte-identical prompt that the
#: startup warm-up already prefilled.
_SENSOR_INTENT_RE = re.compile(
    r"(温度|湿度|几度|多少度|冷|热|闷|干燥|潮湿|空气|雾霾|水位|水箱|"
    r"雷达|有人|没人|在不在|距离|传感器|室内|屋里|房间|家里|环境|开窗)")
#: Outdoor questions are answered by :mod:`assistant.weather`; injecting indoor
#: readings into them would only make the prompt longer and less cacheable.
#: Keep the ``冷吗/热吗`` phrases aligned with ``weather._WEATHER_RE``: otherwise
#: such a question would lose both the indoor block and the weather lookup.
_OUTDOOR_RE = re.compile(
    r"(室外|外面|户外|天气|气温|几度|多少度|下雨|降雨|下雪|刮风|风大|"
    r"冷不冷|热不热|冷吗|热吗|带伞|穿什么|空气质量)")


def wants_sensor_context(text: str) -> bool:
    """True when *text* asks about the room/environment rather than outdoors.

    Deliberately keyword-based: it only decides whether to attach a data block,
    never whether to answer.  A missed keyword costs one context-free reply;
    a false positive costs prompt-cache reuse.
    """
    value = (text or "").strip()
    if not value:
        return False
    if _OUTDOOR_RE.search(value) and not re.search(r"(室内|屋里|房间|家里)", value):
        return False
    return bool(_SENSOR_INTENT_RE.search(value))


def split_sentences(buffer: str, min_chars: int = 2,
                    max_chars: int = 26) -> tuple[list[str], str]:
    """Cut ready-to-speak sentences out of a growing model-output buffer.

    Returns ``(sentences, remainder)``.  ``sentences`` can go straight to Piper;
    ``remainder`` stays buffered until more tokens (or the end of the stream)
    arrive.

    * a sentence ends at the first stop character;
    * a fragment shorter than ``min_chars`` ("好。") is glued to the next one so
      the speaker never produces choppy one-word utterances;
    * a long run without punctuation is cut at the last comma (or hard-cut at
      ``max_chars``) so the first sentence never waits for the whole reply.
    """
    pieces: list[str] = []
    text = buffer or ""
    while text:
        cut = 0
        for i, ch in enumerate(text):
            if ch in SENTENCE_STOPS:
                cut = i + 1
                break
        if cut and cut < min_chars and len(text) > cut:
            later = 0
            for i, ch in enumerate(text[cut:], start=cut):
                if ch in SENTENCE_STOPS:
                    later = i + 1
                    break
            if later:
                cut = later
        if not cut and len(text) >= max_chars:
            window = text[:max_chars]
            idx = max((window.rfind(c) for c in CLAUSE_STOPS), default=-1)
            cut = idx + 1 if idx >= min_chars else max_chars
        if not cut:
            break
        piece = text[:cut].strip()
        text = text[cut:]
        if piece:
            pieces.append(piece)
    return pieces, text


class LLMError(RuntimeError):
    """Raised when Ollama cannot answer; the message is user-actionable."""


class OllamaClient:
    """Minimal, dependency-light client for the local Ollama server."""

    def __init__(self, cfg: Config, log: EventLog) -> None:
        self.cfg = cfg
        self.log = log
        self.host = cfg.ollama_host.rstrip("/")
        self.history: list[dict[str, str]] = []
        self.turns = 0
        self.total_ms = 0.0
        self.last_error = ""
        self.last_reply: dict[str, Any] = {}
        self.last_weather: WeatherInfo | None = None
        self._session = requests.Session()

    # ------------------------------------------------------------- health
    def version(self) -> str:
        r = self._session.get(f"{self.host}/api/version", timeout=5)
        r.raise_for_status()
        return str(r.json().get("version", "?"))

    def models(self) -> list[str]:
        r = self._session.get(f"{self.host}/api/tags", timeout=10)
        r.raise_for_status()
        return [m.get("name", "") for m in r.json().get("models", [])]

    def health(self) -> dict:
        """Return a dict describing the server; ``ok`` is False when unreachable."""
        try:
            ver = self.version()
        except Exception as exc:                              # noqa: BLE001
            return {"ok": False, "host": self.host, "error": str(exc),
                    "hint": "启动服务：./tools/start_ollama.sh"}
        names = []
        try:
            names = self.models()
        except Exception:                                     # noqa: BLE001
            pass
        want = self.cfg.model
        have = any(n == want or n.startswith(want + ":") or n.split(":")[0] == want
                   for n in names)
        return {"ok": True, "host": self.host, "version": ver, "models": names,
                "model": want, "model_present": have,
                "hint": "" if have else f"拉取模型：ollama pull {want}"}

    def warmup(self, timeout: float | None = None) -> dict[str, Any]:
        """Load the model into RAM with a one-token chat request.

        This is deliberately *not* part of :meth:`health`: the dashboard must
        stay responsive even while a cold model is being paged in.  Call it in
        a background thread at startup; the result is safe to log either way.
        """
        t0 = time.perf_counter()
        # Use the same static system prompt and the same greeting as a typical
        # first voice turn, with /api/chat rather than /api/generate.  Besides
        # paging the weights in, this leaves the persona + "你好" token sequence
        # in Ollama's prompt cache, so a greeting after wake is an exact-cache
        # hit.  Sensor questions still pay for their own data block, but later
        # turns reuse the conversation prefix.
        payload = {
            "model": self.cfg.model,
            "messages": [{"role": "system",
                          "content": self.build_system_prompt()},
                         {"role": "user", "content": "你好"}],
            "stream": False,
            "keep_alive": self.cfg.llm_keep_alive,
            "options": {"num_predict": 1, "temperature": 0.0},
        }
        try:
            # A module-level request keeps warm-up off the chat Session.
            r = requests.post(f"{self.host}/api/chat", json=payload,
                              timeout=timeout or self.cfg.llm_warmup_timeout)
            r.raise_for_status()
            data = r.json()
        except Exception as exc:                              # noqa: BLE001
            self.last_error = str(exc)
            return {"ok": False, "ms": round((time.perf_counter() - t0) * 1000.0, 1),
                    "model": self.cfg.model, "error": str(exc)}
        return {
            "ok": True,
            "ms": round((time.perf_counter() - t0) * 1000.0, 1),
            "model": data.get("model", self.cfg.model),
            "load_ms": round(float(data.get("load_duration", 0)) / 1e6, 1),
            "prompt_eval_count": int(data.get("prompt_eval_count", 0)),
            "prompt_eval_ms": round(
                float(data.get("prompt_eval_duration", 0)) / 1e6, 1),
            "eval_ms": round(float(data.get("eval_duration", 0)) / 1e6, 1),
        }

    # --------------------------------------------------------------- chat
    def reset(self) -> None:
        self.history.clear()

    def build_system_prompt(self) -> str:
        """Return the static persona.

        This string must stay byte-identical across turns: Ollama 0.40 only
        reuses its prompt cache when the new token sequence extends the old one
        exactly.  A dynamic system prompt (the old sensor-age sentence) made
        every turn a fresh full prompt evaluation (measured: 362 tokens, 23.9 s
        on this Pi).  Live data therefore belongs in the current user message.
        """
        return (self.cfg.system_prompt or "").strip()

    def _user_content(self, text: str, sensor_text: str = "",
                      extra_context: str = "") -> str:
        """Build the current user message with optional live data.

        Data blocks go *before* the question so the small model sees the
        constraint first, while the stable system prompt + history remain an
        exact prefix that Ollama can reuse.
        """
        parts: list[str] = []
        if sensor_text and wants_sensor_context(text):
            parts.append(f"【实时环境数据】{sensor_text.strip()}")
        if extra_context:
            parts.append(extra_context.strip())
        if not parts:
            return text
        return "\n\n".join(parts) + "\n\n" + text

    def _messages(self, text: str, sensor_text: str = "",
                  extra_context: str = "",
                  user_content: str | None = None) -> list[dict[str, str]]:
        if user_content is None:
            user_content = self._user_content(text, sensor_text,
                                              extra_context)
        messages = [{"role": "system",
                     "content": self.build_system_prompt()}]
        messages += self.history[-(self.cfg.history_turns * 2):]
        messages.append({"role": "user", "content": user_content})
        return messages

    def _payload(self, text: str, sensor_text: str, stream: bool,
                 extra_context: str = "",
                 user_content: str | None = None) -> dict[str, Any]:
        return {
            "model": self.cfg.model,
            "messages": self._messages(text, sensor_text, extra_context,
                                       user_content),
            "stream": stream,
            "keep_alive": self.cfg.llm_keep_alive,   # resident: no cold reload
            "options": {"num_predict": self.cfg.llm_num_predict,
                        "temperature": self.cfg.llm_temperature,
                        "repeat_penalty": 1.1},
        }

    def _deltas(self, payload: dict[str, Any], timeout: float | None,
                meta: dict[str, Any],
                cancel: threading.Event | None = None) -> Iterator[str]:
        """Yield content deltas from ``/api/chat`` (``stream: true``).

        ``cancel`` is polled between lines; setting it closes the HTTP response,
        which makes Ollama stop generating immediately instead of finishing a
        reply nobody is listening to any more (barge-in).
        """
        try:
            with self._session.post(
                    f"{self.host}/api/chat", json=payload, stream=True,
                    timeout=timeout or self.cfg.llm_timeout) as r:
                r.raise_for_status()
                for line in r.iter_lines():
                    if cancel is not None and cancel.is_set():
                        r.close()
                        return
                    if not line:
                        continue
                    try:
                        data = json.loads(line)
                    except json.JSONDecodeError:              # pragma: no cover
                        continue
                    if data.get("error"):
                        raise LLMError(f"Ollama 返回错误: {data['error']}")
                    piece = (data.get("message") or {}).get("content", "")
                    if piece:
                        yield piece
                    if data.get("done"):
                        meta.update(data)
                        return
        except requests.exceptions.RequestException as exc:
            self.last_error = str(exc)
            raise LLMError(f"Ollama 请求失败: {exc} "
                           f"(服务是否在 {self.host} 运行？)") from exc

    def _complete(self, payload: dict[str, Any], timeout: float | None,
                  meta: dict[str, Any]) -> str:
        """Non-streaming request (``--no-stream`` / self-test only)."""
        try:
            r = self._session.post(f"{self.host}/api/chat", json=payload,
                                   timeout=timeout or self.cfg.llm_timeout)
            r.raise_for_status()
            data = r.json()
        except requests.exceptions.RequestException as exc:
            self.last_error = str(exc)
            raise LLMError(f"Ollama 请求失败: {exc} "
                           f"(服务是否在 {self.host} 运行？)") from exc
        except json.JSONDecodeError as exc:                   # pragma: no cover
            self.last_error = str(exc)
            raise LLMError(f"Ollama 返回了非 JSON 响应: {exc}") from exc
        meta.update(data)
        return (data.get("message") or {}).get("content", "")

    def chat_stream(self, text: str, timeout: float | None = None,
                    sensor_text: str = "",
                    cancel: threading.Event | None = None,
                    extra_context: str = "") -> Iterator[str]:
        """Yield the reply **sentence by sentence** while Ollama is still writing.

        Every yielded string is already normalised for speech and can go straight
        to ``tts.speak()``, so the first sentence is audible ~1 s before the
        model would have finished the whole reply.  ``self.last_reply`` holds the
        aggregated result (with a latency breakdown) after the last yield.

        Setting ``cancel`` (a :class:`threading.Event`, e.g. on barge-in) aborts
        the HTTP stream at the next line: the generator stops yielding, keeps
        whatever was already spoken, and marks ``last_reply["cancelled"]``.
        """
        text = (text or "").strip()
        if not text:
            raise LLMError("empty prompt")
        stream = bool(self.cfg.llm_stream)
        # Keep exactly what was sent: the cacheable prefix for the next turn
        # includes this data block, so storing only ``text`` would change the
        # history tokens and invalidate Ollama's prompt cache.
        user_content = self._user_content(text, sensor_text, extra_context)
        payload = self._payload(text, sensor_text, stream, extra_context,
                                user_content)
        t0 = time.perf_counter()
        raw_parts: list[str] = []
        spoken: list[str] = []
        budget = max(8, int(self.cfg.llm_max_chars))
        first_ms = 0.0
        meta: dict[str, Any] = {}
        buf = ""

        def take(sentence: str) -> str:
            """Normalise one sentence and respect the spoken-text budget."""
            nonlocal budget, first_ms
            if budget <= 0:
                return ""
            clean = normalize_for_speech(sentence, max_chars=budget)
            if not clean:
                return ""
            budget -= len(clean)
            if first_ms <= 0:
                first_ms = (time.perf_counter() - t0) * 1000.0
            spoken.append(clean)
            return clean

        if stream:
            source: Iterator[str] = self._deltas(payload, timeout, meta, cancel)
            for delta in source:
                if cancel is not None and cancel.is_set():
                    break
                if not delta:
                    continue
                raw_parts.append(delta)
                buf += delta
                ready, buf = split_sentences(buf)
                for sentence in ready:
                    clean = take(sentence)
                    if clean:
                        yield clean
                if budget <= 0:
                    break
        else:                                   # one big chunk, then split
            whole = self._complete(payload, timeout, meta)
            raw_parts.append(whole)
            ready, buf = split_sentences(whole)
            for sentence in ready:
                clean = take(sentence)
                if clean:
                    yield clean
                if budget <= 0:
                    break
        # Flush the tail: the last sentence normally has no trailing 标点.
        cancelled = bool(cancel is not None and cancel.is_set())
        if not cancelled and budget > 0 and buf.strip():
            tail = take(buf)
            buf = ""
            if tail:
                yield tail

        wall_ms = (time.perf_counter() - t0) * 1000.0
        raw = "".join(raw_parts).strip()
        reply = "".join(spoken).strip()
        if cancelled:
            # Barge-in: keep what was already said, do not treat the truncated
            # answer as an error, and do not grow the spoken-text budget.
            self.log.emit("llm_cancelled", text=reply, raw_text=raw[:200],
                          first_ms=round(first_ms, 1),
                          summary=f"(打断，已说 {len(reply)} 字)")
        elif not raw:
            raise LLMError("Ollama 返回了空回复")
        if not cancelled and not reply:
            raise LLMError("Ollama 的回复没有可朗读内容")
        if reply != raw:
            self.log.emit("llm_normalize", text=reply, raw_text=raw,
                          summary=f"(清洗 {len(raw)}→{len(reply)} 字)")
        # Store the model's *raw* answer, not the TTS-normalised one: the next
        # request replays this message, and any normalisation difference would
        # break the exact prompt prefix Ollama caches.
        self.history += [{"role": "user", "content": user_content},
                         {"role": "assistant", "content": raw or reply}]
        keep = self.cfg.history_turns * 2
        if len(self.history) > keep:
            self.history = self.history[-keep:]
        self.turns += 1
        self.total_ms += wall_ms
        self.last_reply = {
            "text": reply,
            "raw_text": raw,
            "wall_ms": round(wall_ms, 1),
            "first_ms": round(first_ms, 1),
            "pieces": len(spoken),
            "stream": stream,
            "cancelled": cancelled,
            "total_ms": round(float(meta.get("total_duration", 0)) / 1e6, 1),
            "load_ms": round(float(meta.get("load_duration", 0)) / 1e6, 1),
            "prompt_eval_count": int(meta.get("prompt_eval_count", 0)),
            "prompt_eval_ms": round(
                float(meta.get("prompt_eval_duration", 0)) / 1e6, 1),
            "eval_count": int(meta.get("eval_count", 0)),
            "eval_ms": round(float(meta.get("eval_duration", 0)) / 1e6, 1),
            "model": meta.get("model", self.cfg.model),
        }

    def _weather_context(self, text: str) -> tuple[str, WeatherInfo | None]:
        """Return ``(prompt_fragment, info)`` for weather questions only."""
        if not is_weather_query(text):
            return "", None
        city = city_from_text(text, self.cfg.weather_city)
        self.log.emit("weather_query", text=text, city=city,
                      summary=f"（{city}）")
        if not getattr(self.cfg, "weather_enabled", True):
            info = WeatherInfo(ok=False, city=city, error="天气联网已关闭")
        else:
            timeout = float(getattr(self.cfg, "weather_timeout", 8.0))
            info = fetch_weather(city, timeout=timeout)
        self.last_weather = info
        if info.ok:
            self.log.emit("weather_ok", city=info.city, detail=info.detail,
                          summary=info.summary)
        else:
            self.log.emit("weather_offline", city=city, error=info.error,
                          summary=f"（{info.error}，使用诚实兜底）")
        return info.prompt, info

    def _remember_fallback(self, text: str, reply: str, reason: str) -> None:
        """Keep history/stats coherent when a deterministic safety reply is used."""
        self.history += [{"role": "user", "content": text},
                         {"role": "assistant", "content": reply}]
        keep = self.cfg.history_turns * 2
        if len(self.history) > keep:
            self.history = self.history[-keep:]
        self.turns += 1
        self.last_reply = {
            "text": reply,
            "raw_text": reply,
            "wall_ms": 0.0,
            "first_ms": 0.0,
            "pieces": 1,
            "stream": False,
            "cancelled": False,
            "total_ms": 0.0,
            "load_ms": 0.0,
            "prompt_eval_count": 0,
            "prompt_eval_ms": 0.0,
            "eval_count": 0,
            "eval_ms": 0.0,
            "model": "offline-fallback",
            "fallback": True,
            "reason": reason,
        }

    def get_llm_response(
            self, user_text: str, timeout: float | None = None,
            sensor_text: str = "",
            cancel: threading.Event | None = None,
            on_sentence: Callable[[str], Any] | None = None) -> dict[str, Any]:
        """Unified turn entry: persona + sensor + weather + Ollama.

        * weather intent is detected *before* the request;
        * online weather is fetched once and injected as trusted context;
        * offline/API failure returns an exact honest sentence instead of
          letting a 1.5B model guess;
        * ``on_sentence`` receives each sentence as it becomes ready, preserving
          the low-latency streaming + barge-in behaviour.
        """
        text = (user_text or "").strip()
        if not text:
            raise LLMError("empty prompt")
        extra, weather = self._weather_context(text)
        if weather is not None and not weather.ok:
            reply = "现在没网，查不到天气，但我可以陪您聊聊天。"
            if on_sentence is not None:
                on_sentence(reply)
            self._remember_fallback(text, reply, weather.error)
            self.log.emit("llm_fallback", text=reply, reason=weather.error,
                          summary="（断网天气兜底）")
            return dict(self.last_reply)

        source = self.chat_stream(text, timeout=timeout, sensor_text=sensor_text,
                                  cancel=cancel, extra_context=extra)
        if on_sentence is None:
            for _ in source:
                pass
        else:
            for sentence in source:
                on_sentence(sentence)
        return dict(self.last_reply)

    def chat(self, text: str, timeout: float | None = None,
             sensor_text: str = "") -> dict[str, Any]:
        """Send one user turn; returns the aggregated ``{text, ms, ...}`` dict."""
        return self.get_llm_response(text, timeout=timeout,
                                     sensor_text=sensor_text)

    def stats(self) -> dict:
        avg = (self.total_ms / self.turns) if self.turns else 0.0
        return {"turns": self.turns, "avg_ms": round(avg, 1),
                "last_error": self.last_error,
                "last_first_ms": self.last_reply.get("first_ms"),
                "stream": bool(self.cfg.llm_stream),
                "history_len": len(self.history)}
