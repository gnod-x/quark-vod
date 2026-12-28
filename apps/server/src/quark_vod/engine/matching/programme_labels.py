"""Exact programme labels used during share matching, independent of drive discovery."""

import re
import unicodedata

from quark_vod.engine.matching.episode_rules import air_date_markers, variety_episode_label


_KINDS = (
    ("preview", r"先导|预告|抢先看|试看"),
    ("special", r"直播|回看|回顾|会员专享|特别篇|特辑|纯享|彩蛋|陪看|衍生|番外"),
    ("behind", r"花絮|幕后|日记|岛民可见|加载中|未播|采访"),
    ("bonus", r"加更|加码|加长|会员版|PLUS版"),
)
_EXTRA_LABEL = re.compile(r"(?i)(?:" + "|".join(pattern for _, pattern in _KINDS) + r")")
MEDIA_TAGS = r"(?i)(?:[ ._\-（）()【】\[\]]|4k|1080p|2160p|HDR|SDR|HEVC|正片|完整版)*"


def segment(name, season):
    # Descriptive subtitles after the separator can mention other issues or
    # behind-the-scenes events without changing the programme format.
    label = re.split(r"[:：]", unicodedata.normalize("NFKC", name or ""), 1)[0]
    issue = variety_episode_label(label)
    kind = next((k for k, pattern in _KINDS if re.search(pattern, label, re.I)),
                "main" if season else "special")
    return {"issue": issue[0] if issue else None, "part": issue[1] if issue else "",
            "kind": kind}


def named_extra(filename, episode_title, season, aired_date):
    """Consume only the exact official programme label on a matching dated file."""
    dates = air_date_markers(filename)
    if not season or not aired_date or len(dates) != 1 or dates[0][1] != aired_date:
        return ""
    title = re.split(r"[:：]", episode_title or "", 1)[0].strip()
    if not title or not _EXTRA_LABEL.search(title):
        return ""
    if not variety_episode_label(title):
        return ""
    match = dates[0][0]
    stem = (filename[:match.start()] + filename[match.end():]).rsplit(".", 1)[0]
    if stem.count(title) != 1 or not re.fullmatch(MEDIA_TAGS, stem.replace(title, "")):
        return ""
    return title
