"""Select exact companion files and persist intent inside the save workflow."""

import os
import re

from quark_vod.infrastructure.database.coordination import file_lock
from quark_vod.infrastructure.storage import subtitle_intents


def matching_subtitles(transfer, files, selected, season, episode):
    selected_path = selected.get("relative_path") or selected.get("file_name", "")
    parent = selected_path.rsplit("/", 1)[0] if "/" in selected_path else ""
    video_stem = os.path.splitext(selected.get("file_name", ""))[0]
    out = []
    for item in files:
        name = item.get("file_name", "")
        ext = os.path.splitext(name)[1].lower()
        path = item.get("relative_path") or name
        folder = path.rsplit("/", 1)[0] if "/" in path else ""
        if ext not in (".ass", ".ssa", ".srt") or not 0 < int(item.get("size") or 0) < 15 * 1024**2:
            continue
        if folder != parent and folder not in tuple(
            (parent + "/" + part).lstrip("/") for part in ("Subs", "subs", "字幕")
        ):
            continue
        if episode:
            if transfer.extract_episode_num(name, season) != episode:
                continue
        elif not os.path.splitext(name)[0].startswith(video_stem):
            continue
        # Prefer explicit Chinese/bilingual labels. A same-stem unlabeled subtitle
        # is acceptable; unrelated English-only tracks do not displace it.
        chinese = re.search("简中|简体|CHS|zh-cn|双语|中字|中文|繁中|繁体|CHT|zh-tw", name, re.I)
        if not chinese and re.search(r"(?i)(?:^|[ ._\[(-])(?:eng|english|en)(?:$|[ ._\])-])|英文|英语", name):
            continue
        rank = 3 if re.search("简中|简体|CHS|zh-cn", name, re.I) else 2 if chinese else 1
        out.append((rank, item))
    chosen = []
    destinations = set()
    for _, item in sorted(out, key=lambda pair: pair[0], reverse=True):
        name = item["file_name"]
        destination = (subtitle_language(name), os.path.splitext(name)[1].lower())
        if destination in destinations:
            continue
        destinations.add(destination)
        chosen.append(item)
        if len(chosen) >= 2:
            break
    return chosen


def subtitle_language(name):
    return "zh-Hant" if re.search(r"繁中|繁体|CHT|zh-tw", name, re.I) else "zh-Hans"


def queue_companions(transfer, work, transfer_id, files, selected, share_url, slot):
    """Persist source context. Never persist a share session."""
    with file_lock("subtitle:" + str(transfer_id), timeout=5):
        for source in matching_subtitles(transfer, files, selected, work.season, work.episode):
            if not re.fullmatch("[A-Za-z0-9_-]+", str(source.get("fid", ""))):
                continue
            subtitle_intents.enqueue(work, transfer_id, source, selected, share_url, slot)
