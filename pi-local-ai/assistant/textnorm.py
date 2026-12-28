"""Turn model/UI text into something that sounds natural through Piper.

Small local models love Markdown, emoji, URLs and lists.  Piper reads those
literally ("星号星号", "括号 h t t p ..."), so every utterance is normalised
right before synthesis.  The same helper is used for the LLM reply itself so
that the conversation history also stores the *spoken* form (the model then
sees what the user actually heard, not its Markdown source).

The rules are deliberately conservative: Chinese punctuation is preserved (it
gives Piper natural pauses), ordinary punctuation is converted, and only
characters that have no useful spoken form are removed.
"""

from __future__ import annotations

import re
import unicodedata

# Code fences / inline code: spoken code is noise, so drop the whole block.
_FENCE_RE = re.compile(r"```.*?```|~~~.*?~~~", re.S)
_INLINE_CODE_RE = re.compile(r"`[^`]*`")
_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_AUTOLINK_RE = re.compile(r"<((?:https?|mailto):[^>]+)>", re.I)
_URL_RE = re.compile(
    r"(?:https?://|www\.)[^\s<>\"'，。！？；：、（）【】《》]+", re.I)
_HTML_TAG_RE = re.compile(r"</?[A-Za-z][^>]*>")
_HTML_ENTITY_RE = re.compile(r"&(?:nbsp|amp|lt|gt|quot|#\d+);", re.I)

# Markdown emphasis / headings / quote / list markers.
_HEADING_RE = re.compile(r"(?m)^\s{0,3}#{1,6}\s*")
_QUOTE_RE = re.compile(r"(?m)^\s{0,3}>\s?")
_LIST_RE = re.compile(r"(?m)^\s*(?:[-*+•·]|\d{1,2}[.)、])\s+")
_EMPHASIS_RE = re.compile(r"[*_~^]+")
_TABLE_PIPE_RE = re.compile(r"\s*\|\s*")

# Emoji and pictographs (including flags, dingbats and variation selectors).
_EMOJI_RE = re.compile(
    "["
    "\U0001F000-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U0001F1E6-\U0001F1FF"
    "\U0000FE00-\U0000FE0F"
    "\U0000200D"
    "]+",
    flags=re.UNICODE,
)

# Characters that may remain in a spoken sentence.
_ALLOWED_RE = re.compile(
    r"[^0-9A-Za-z\u4e00-\u9fff"
    r"，。！？；：、,.!?;:%°\-+/()."
    r"]+"
)

_PUNCT_MAP = {
    ",": "，", ".": "。", "!": "！", "?": "？",
    ";": "；", ":": "：",
}
_END_PUNCT = "。！？；"
_DECIMAL_RE = re.compile(r"(?<=\d)\.(?=\d)")


def _number_to_chinese(num: str) -> str:
    """Convert a non-negative decimal string to spoken Chinese.

    Supports values below 10000 (plus decimals), which covers percentages,
    temperatures and ordinary assistant answers.  Larger numbers are returned
    unchanged because Piper reads digit groups acceptably.
    """
    try:
        value = float(num)
    except ValueError:
        return num
    if value < 0 or value >= 10000:
        return num
    digits = "零一二三四五六七八九"

    def _int_part(n: int) -> str:
        if n == 0:
            return "零"
        units = ((1000, "千"), (100, "百"), (10, "十"), (1, ""))
        out: list[str] = []
        zero = False
        for base, name in units:
            d = n // base
            n %= base
            if d:
                if zero and out:
                    out.append("零")
                out.append(digits[d] + name)
                zero = False
            elif out:
                zero = True
        return "".join(out)

    whole_s, _, frac_s = num.partition(".")
    whole = _int_part(int(whole_s or "0"))
    if not frac_s:
        return whole
    frac = "".join(digits[int(ch)] for ch in frac_s if ch.isdigit())
    return f"{whole}点{frac}" if frac else whole


def _percent(match: re.Match[str]) -> str:
    return "百分之" + _number_to_chinese(match.group(1))


def _clean_markup(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "")
    text = _FENCE_RE.sub(" ", text)
    text = _INLINE_CODE_RE.sub("", text)
    text = _IMAGE_RE.sub(r"\1", text)
    text = _LINK_RE.sub(r"\1", text)
    text = _AUTOLINK_RE.sub(" ", text)
    text = _URL_RE.sub(" ", text)
    text = _HTML_TAG_RE.sub(" ", text)
    text = _HTML_ENTITY_RE.sub(" ", text)
    text = _HEADING_RE.sub("", text)
    text = _QUOTE_RE.sub("", text)
    text = _LIST_RE.sub("", text)
    # Small models sometimes put several list items on one line; after URL
    # removal those markers would otherwise be read as "2。".
    text = re.sub(r"(?<=\s)\d{1,2}[.)、]\s+", "。", text)
    text = _TABLE_PIPE_RE.sub("，", text)
    # Markdown line breaks are semantic pauses; keep them, otherwise list
    # items and headings run together ("散步30分钟瑜伽20分钟").
    text = re.sub(r"\s*\n+\s*", "。", text)
    text = _EMPHASIS_RE.sub("", text)
    text = _EMOJI_RE.sub("", text)
    return text


def _normalise_units(text: str) -> str:
    text = re.sub(r"(\d+(?:\.\d+)?)\s*%", _percent, text)
    text = re.sub(r"(\d+(?:\.\d+)?)\s*(?:℃|°\s*C)", r"\1摄氏度", text,
                  flags=re.I)
    text = text.replace("°", "度")
    replacements = (
        ("km/h", "公里每小时"), ("km", "公里"), ("cm", "厘米"),
        ("mm", "毫米"), ("kg", "公斤"), ("ml", "毫升"),
    )
    for src, dst in replacements:
        text = re.sub(rf"(?<=\d)\s*{re.escape(src)}\b", dst, text, flags=re.I)
    return text


def _normalise_punctuation(text: str) -> str:
    # Keep decimal points intact while turning sentence dots into full stops.
    decimals: list[str] = []

    def _stash(match: re.Match[str]) -> str:
        decimals.append(match.group(0))
        return f"zdec{len(decimals) - 1}z"

    text = _DECIMAL_RE.sub(_stash, text)

    text = re.sub(r"\s+", " ", text)
    # Chinese does not need spaces around Latin words/digits.
    text = re.sub(r"(?<=[\u4e00-\u9fff])\s+|\s+(?=[\u4e00-\u9fff])", "", text)
    text = "".join(_PUNCT_MAP.get(ch, ch) for ch in text)
    text = _ALLOWED_RE.sub("", text)

    # "." that belongs to a decimal number is restored after punctuation work.
    text = re.sub(r"zdec(\d+)z", lambda m: decimals[int(m.group(1))], text)

    # Collapse runs and clean up awkward punctuation pairs.
    text = re.sub(r"([，。！？；：、])\1+", r"\1", text)
    text = re.sub(r"[。；：，、]+(?=[！？])", "", text)
    text = re.sub(r"(?<=[！？])[。；：，、]+", "", text)
    text = re.sub(r"[，、；：]+(?=[。])", "", text)
    text = re.sub(r"^[，。！？；：、\s]+", "", text)
    # Drop a dangling clause mark (e.g. "骑自行车：" from a stripped URL)
    # before deciding whether the sentence needs a full stop.
    text = text.strip().rstrip("，、；：")
    if text and text[-1] not in _END_PUNCT:
        text += "。"
    return text


def _clip(text: str, max_chars: int) -> str:
    """Trim to a sentence boundary, or to a clause boundary, <= max_chars."""
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    window = text[:max_chars]
    for marks in ("。！？", "；", "，、"):
        pos = max(window.rfind(ch) for ch in marks)
        if pos >= max_chars // 3:
            return window[: pos + 1]
    return window.rstrip("，。！？；：、 ") + "。"


def normalize_for_speech(text: str, max_chars: int | None = None) -> str:
    """Return a clean, speakable version of ``text``.

    ``max_chars`` clips at a natural pause so a chatty model cannot keep the
    speaker busy for half a minute.
    """
    text = _clean_markup(text)
    text = _normalise_units(text)
    text = _normalise_punctuation(text)
    if max_chars:
        text = _clip(text, max_chars)
    return text
