"""Parse delimited release metadata before punctuation and decimals disappear."""
from dataclasses import dataclass
from functools import lru_cache
import re


@dataclass(frozen=True)
class Token:
    start: int
    end: int
    role: str


# Technical fields must have syntactic neighbours. Bare digits, edition numbers
# and arbitrary distribution groups remain part of the identity evidence.
_CHANNELS = re.compile(
    r"(?i)(?<![a-z0-9])(?:e?ac-?3|ddp?|aac|dts(?:[ ._-]*hd)?(?:[ ._-]*ma)?|truehd|flac)"
    r"[ ._-]*(?P<channels>(?:1\.0|2\.0|5\.1|7\.1)(?:[ ._-]*ch)?)(?![a-z0-9]|版本)"
)
_PLATFORM = re.compile(
    r"(?i)(?<![a-z0-9])(?P<word>[a-z][a-z0-9]{1,23})"
    r"(?=[ ._-]+web[ ._-]*(?:dl|rip)(?![a-z0-9]))"
)
_PROVIDERS = frozenset(("itunes", "amzn", "atvp", "hulu", "dsnp", "nf", "max", "hbo",
                        "friday", "baha", "mgtv", "yk", "iq"))
_GROUP = re.compile(r"(?i)(?<=[a-z0-9])-(?:AIU|PanWEB|NTb|FLUX|CMRG|FraMeSToR|PTHome|CHD)$")
_FORMAT = re.compile(r"(?i)(?<![a-z0-9])(?:2160p|1080p|720p|4k|web[ ._-]*dl|hevc|avc|h[.]?26[45]|aac|ddp?)")
_VERSION = re.compile(r"(?i)(?:\d+\.\d+\s*版本|\bversion[ ._-]*\d+)")


@lru_cache(maxsize=2048)
def tokens(stem):
    spans = [Token(*m.span("channels"), "channels") for m in _CHANNELS.finditer(stem)]
    for match in _PLATFORM.finditer(stem):
        if match.group("word").casefold() in _PROVIDERS:
            spans.append(Token(*match.span("word"), "platform"))
        elif _FORMAT.search(stem[:match.start()]) and not _FORMAT.fullmatch(match.group("word")):
            spans.append(Token(*match.span("word"), "unknown_platform"))
    group = _GROUP.search(stem)
    if group and _FORMAT.search(stem[:group.start()]):
        spans.append(Token(*group.span(), "group"))
    return tuple(sorted(spans, key=lambda token: token.start))


def strip_specs(stem, protected=()):
    for token in reversed(tokens(stem)):
        if token.role == "unknown_platform" or any(
                left < token.end and token.start < right for left, right in protected):
            continue
        stem = stem[:token.start] + " " + stem[token.end:]
    return stem


def unresolved_reason(stem):
    if _VERSION.search(stem):
        return "ambiguous_edition"
    if any(token.role == "unknown_platform" for token in tokens(stem)):
        return "unknown_platform"
    return "identity"
