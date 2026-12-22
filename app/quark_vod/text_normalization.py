"""Shared, deterministic text normalization for work identity and search."""

import unicodedata
from functools import lru_cache

from opencc import OpenCC


_ZERO_WIDTH = dict.fromkeys((0x200B, 0x200C, 0x200D, 0x200E, 0x200F, 0xFEFF), None)
_GLYPH_FIXES = str.maketrans({"亰": "京", "裏": "里", "説": "说", "髮": "发"})


@lru_cache(maxsize=4)
def _converter(direction):
    return OpenCC(direction)


@lru_cache(maxsize=8192)
def _normalize_cached(text, direction):
    text = unicodedata.normalize("NFKC", text).translate(_ZERO_WIDTH)
    if text.isascii():
        return text
    text = _converter(direction).convert(text)
    if direction == "t2s":
        text = text.translate(_GLYPH_FIXES)
    return unicodedata.normalize("NFKC", text)


def normalize_title_text(value, *, direction="t2s"):
    """Apply NFKC, remove zero-width controls, convert Chinese glyphs, then fix variants."""
    if direction not in {"t2s", "s2t"}:
        raise ValueError("unsupported Chinese conversion direction")
    raw = str(value or "")
    if len(raw) <= 512:
        return _normalize_cached(raw, direction)
    text = unicodedata.normalize("NFKC", raw).translate(_ZERO_WIDTH)
    if text.isascii():
        return text
    text = _converter(direction).convert(text)
    if direction == "t2s":
        text = text.translate(_GLYPH_FIXES)
    return unicodedata.normalize("NFKC", text)


def is_low_information_alias(value):
    """Names that need independent year or season/episode evidence."""
    text = normalize_title_text(value).strip().casefold()
    compact = "".join(char for char in text if char.isalnum())
    if not compact:
        return True
    if compact.isdigit():
        return True
    if compact.isascii() and compact.isalpha() and len(compact) <= 3:
        return True
    words = text.split()
    if len(words) == 1 and words[0].isascii() and words[0].isalpha():
        return len(words[0]) <= 5 or words[0] in {
            "a", "an", "the", "it", "her", "him", "his", "our", "your", "one",
            "home", "love", "life", "story", "movie", "film", "show", "world",
            "man", "day", "time", "light", "dark", "secret", "return", "house",
            "last", "king", "queen", "heart", "city", "dream", "night", "family",
        }
    return False
