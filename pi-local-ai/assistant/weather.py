"""Tiny online-weather helper with an honest offline fallback.

The assistant is primarily local, but "今天天气怎么样" is a question a local
language model cannot answer without inventing data.  This module adds one
narrow, auditable network path:

* :func:`is_weather_query` recognises weather intent before any LLM request;
* :func:`fetch_weather` checks TCP connectivity with :mod:`socket`, then reads
  the free ``wttr.in`` JSON endpoint;
* :class:`WeatherInfo` always carries a ready-to-inject prompt fragment.  When
  the network or the API fails, that fragment tells the model to admit it
  cannot check live weather instead of hallucinating.

Only the standard library and ``requests`` (already a project dependency) are
used.
"""

from __future__ import annotations

import re
import socket
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import requests

#: Questions that need live weather data.  "室内温度" is deliberately excluded:
#: that is answered from the local DHT/sim sensor snapshot instead.
_WEATHER_RE = re.compile(
    r"(天气|气温|几度|多少度|下雨|降雨|下雪|刮风|风大|冷不冷|热不热|"
    r"冷吗|热吗|穿什么|带伞|空气质量|雾霾|要不要开窗)")
_INDOOR_RE = re.compile(r"(室内|屋里|房间|传感器|湿度)")

#: Prefixes that are easy to capture accidentally as part of a city name.
_CITY_PREFIXES = ("请问", "帮我", "帮忙", "查一下", "查下", "查询", "看看",
                  "想知道", "告诉我", "今天", "明天", "后天", "现在",
                  "这边", "那里", "外面", "一下")
_CITY_SUFFIXES = ("的", "市", "今天", "明天", "后天", "现在", "天气", "气温",
                  "怎么样", "如何", "多少度", "几度")

#: wttr.in's English descriptions -> natural spoken Chinese.
_DESC_ZH = {
    "sunny": "晴",
    "clear": "晴",
    "partly cloudy": "多云",
    "cloudy": "多云",
    "overcast": "阴天",
    "mist": "薄雾",
    "fog": "有雾",
    "freezing fog": "冻雾",
    "haze": "有霾",
    "smog": "有霾",
    "smoke": "有烟尘",
    "dust": "浮尘",
    "sand": "沙尘",
    "patchy rain nearby": "附近有零星小雨",
    "patchy rain possible": "可能有零星小雨",
    "light drizzle": "毛毛雨",
    "patchy light drizzle": "零星毛毛雨",
    "light rain": "小雨",
    "patchy light rain": "零星小雨",
    "moderate rain": "中雨",
    "heavy rain": "大雨",
    "light rain shower": "阵雨",
    "moderate or heavy rain shower": "较强阵雨",
    "torrential rain shower": "暴雨",
    "thunderstorm": "雷阵雨",
    "patchy light rain with thunder": "雷阵雨",
    "light snow": "小雪",
    "moderate snow": "中雪",
    "heavy snow": "大雪",
    "snow": "下雪",
    "sleet": "雨夹雪",
    "blizzard": "暴风雪",
}


@dataclass
class WeatherInfo:
    """Result of one weather lookup, including the prompt text to inject."""

    ok: bool
    city: str
    summary: str = ""
    detail: str = ""
    error: str = ""
    source: str = "wttr.in"
    fetched_at: float = field(default_factory=time.time)

    @property
    def prompt(self) -> str:
        """Fragment appended to the current user message to ground the answer.

        It is deliberately *not* part of the system prompt: that must stay
        byte-identical for Ollama's prompt cache to work across turns.
        """
        if self.ok:
            return (
                "【实时天气（来自 wttr.in，可信）】"
                f"{self.detail}\n"
                "用户问的是天气。必须直接使用上面的真实数据回答，先说城市、"
                "当前温度和天气状况，再补一句适合老人的关心或出行建议；"
                "绝对不要编造天气，也不要说自己无法联网。"
            )
        return (
            "【联网状态】当前网络不可用，无法读取实时天气。\n"
            "用户问天气时，必须诚实地说“现在没网，查不到天气，但我可以陪您聊聊天”，"
            "绝对不许猜测或编造天气。"
        )


def is_weather_query(text: str) -> bool:
    """True when *text* asks for live outdoor weather, not indoor sensor data."""
    value = (text or "").strip()
    if not value:
        return False
    if _INDOOR_RE.search(value) and not re.search(r"(室外|外面|户外|天气)", value):
        return False
    return bool(_WEATHER_RE.search(value))


def city_from_text(text: str, default: str) -> str:
    """Best-effort city extraction (``深圳天气`` -> ``深圳``), else *default*.

    The goal is not full NLP; it only avoids answering with the configured city
    when the user explicitly named another one.  Anything suspicious falls back
    to the configured default, which is safer than querying a random fragment.
    """
    value = (text or "").strip()
    match = re.search(r"([\u4e00-\u9fa5]{2,10})"
                      r"(?:今天|明天|后天)?(?:的)?(?:天气|气温)", value)
    if match:
        city = match.group(1)
        for prefix in _CITY_PREFIXES:
            if city.startswith(prefix):
                city = city[len(prefix):]
        for suffix in _CITY_SUFFIXES:
            if city.endswith(suffix):
                city = city[:-len(suffix)]
        city = city.strip()
        if 2 <= len(city) <= 8 and city not in _CITY_PREFIXES:
            return city
    return (default or "").strip() or "Shenzhen"


def _reachable(host: str = "wttr.in", port: int = 443,
               timeout: float = 3.0) -> bool:
    """Cheap offline check: resolve + TCP connect before the HTTP request."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _translate_desc(raw: str) -> str:
    text = (raw or "").strip()
    if not text:
        return "天气情况未知"
    # wttr.in is called with lang=zh: descriptions are already Chinese on many
    # deployments.  Do not run them through the English table (that used to
    # turn "多云" into "天气情况未知").
    if re.search(r"[\u4e00-\u9fa5]", text):
        return text
    lowered = text.lower()
    for key in sorted(_DESC_ZH, key=len, reverse=True):
        if key in lowered:
            return _DESC_ZH[key]
    return "天气情况未知"


def _num(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _fmt(value: float | None) -> str:
    if value is None:
        return "?"
    return f"{value:g}"



def fetch_weather(city: str, timeout: float = 8.0,
                  session: requests.Session | None = None) -> WeatherInfo:
    """Fetch current + today's weather for *city* from wttr.in.

    Network failures are normal on an offline Pi and are returned as
    ``WeatherInfo(ok=False)`` instead of raising; the caller then uses the
    honest fallback prompt.
    """
    name = (city or "").strip() or "Shenzhen"
    probe_timeout = min(max(1.0, float(timeout) / 2.0), 3.0)
    if not _reachable(timeout=probe_timeout):
        return WeatherInfo(ok=False, city=name, error="网络不可用")
    url = f"https://wttr.in/{quote(name)}?format=j1&lang=zh"
    try:
        http = session or requests.Session()
        r = http.get(url, timeout=timeout,
                     headers={"User-Agent": "pi-local-ai/1.0 (offline Pi helper)"})
        if r.status_code != 200:
            return WeatherInfo(ok=False, city=name,
                               error=f"天气服务 HTTP {r.status_code}")
        data = r.json()
    except requests.exceptions.RequestException as exc:
        return WeatherInfo(ok=False, city=name, error=f"天气请求失败: {exc}")
    except ValueError as exc:
        return WeatherInfo(ok=False, city=name, error=f"天气响应格式错误: {exc}")

    try:
        current = data["current_condition"][0]
        today = data.get("weather", [{}])[0]
    except (KeyError, IndexError, TypeError) as exc:
        return WeatherInfo(ok=False, city=name,
                           error=f"天气数据不完整: {exc}")

    temp = _num(current.get("temp_C"))
    feels = _num(current.get("FeelsLikeC"))
    humidity = _num(current.get("humidity"))
    wind = _num(current.get("windspeedKmph"))
    desc_raw = (current.get("weatherDesc") or [{}])[0].get("value", "")
    desc = _translate_desc(str(desc_raw))
    high = _num(today.get("maxtempC"))
    low = _num(today.get("mintempC"))
    rain_chance = 0
    for hour in today.get("hourly") or []:
        chance = _num(hour.get("chanceofrain"))
        if chance is not None:
            rain_chance = max(rain_chance, int(chance))

    summary = (f"{name}现在{_fmt(temp)}摄氏度，{desc}，"
               f"体感{_fmt(feels)}度，湿度{_fmt(humidity)}%")
    if high is not None and low is not None:
        summary += f"，今天{_fmt(low)}到{_fmt(high)}度"
    if rain_chance >= 30:
        summary += f"，降雨概率{rain_chance}%"
    if wind is not None and wind >= 25:
        summary += f"，风有点大，约{_fmt(wind)}公里每小时"

    detail = (f"城市：{name}；当前温度 {_fmt(temp)}°C；天气：{desc}；"
              f"体感 {_fmt(feels)}°C；湿度 {_fmt(humidity)}%；"
              f"风速 {_fmt(wind)} km/h；今日最低 {_fmt(low)}°C，"
              f"最高 {_fmt(high)}°C；降雨概率 {rain_chance}%。"
              f"观测时间：{current.get('observation_time', '未知')}。")
    return WeatherInfo(ok=True, city=name, summary=summary, detail=detail)
