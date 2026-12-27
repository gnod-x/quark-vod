"""Structured release hints; no filename or upstream metadata certifies decoding."""
import re
from quark_vod.infrastructure.config import config

TIERS = ('4k', '2k', '1080p', '720p', 'sd', 'unknown')
TIER_LABELS = dict(zip(TIERS, ('4K', '2K', '1080P', '720P', 'SD', '未知')))
_DIMENSIONS = re.compile(r'(?<!\d)(\d{3,5})\s*[xX×]\s*(\d{3,5})(?!\d)')


def classify_dimensions(width, height):
    """Classify actual dimensions, including cropped landscape releases."""
    try:
        w, h = int(width), int(height)
    except (ValueError, TypeError, OverflowError):
        return 'unknown'
    if w <= 0 or h <= 0:
        return 'unknown'
    if w < h:
        return '2k' if w >= 1440 else '1080p' if w >= 1080 else '720p' if w >= 720 else 'sd'
    if (w >= 3840 and h >= 1600) or (h >= 2160 and w >= 2880):
        return '4k'
    if (w >= 2560 and h >= 1080) or (h >= 1440 and w >= 1920):
        return '2k'
    if (w >= 1920 and h >= 800) or (h >= 1080 and w >= 1280):
        return '1080p'
    if (w >= 1280 and h >= 540) or (h >= 720 and w >= 960):
        return '720p'
    return 'sd'


def _hint(tier, label, evidence):
    return {'level': '4k' if tier == '4k' else 'unknown' if tier == 'unknown' else 'hd',
            'tier': tier, 'label': label, 'evidence': evidence, 'verified': False}


def quality_hint(name, parent=''):
    text = name or ''
    dimensions = _DIMENSIONS.search(text)
    if dimensions:
        width, height = map(int, dimensions.groups())
        return _hint(classify_dimensions(width, height), f'{width}×{height} 标注', 'dimensions')
    low = re.search(r'(?i)(?<!\d)(1080|720|576|480)\s*[pi](?![a-z])', text)
    if low:
        tier = {'1080': '1080p', '720': '720p', '576': 'sd', '480': 'sd'}[low.group(1)]
        return _hint(tier, low.group(1) + 'p 标注', 'filename')
    if re.search(r'(?i)(?<![\da-z])(?:uhd\s*)?4\s*k(?=$|[^\da-z]|HDR|DV|\d{2,3}(?:FPS|帧))|(?<![\da-z])uhd(?![\da-z])|(?<!\d)2160\s*p?(?![\dx×])', text):
        return _hint('4k', '4K 标注·待实测', 'filename')
    if re.search(r'(?i)(?<![\da-z])2\s*k(?![\da-z])|(?<!\d)1440\s*[pi](?![a-z])', text):
        return _hint('2k', '2K 标注', 'filename')
    if re.search(r'(?i)(?<![\da-z])FHD(?![\da-z])', text):
        return _hint('1080p', '1080p 标注', 'filename')
    if parent:
        hint = quality_hint(parent)
        if hint['level'] == '4k':
            return {**hint, 'label': '分享标注 4K·文件未标注', 'evidence': 'share_title'}
    return _hint('unknown', '分辨率未标注', 'none')


def _positive(value):
    try:
        number = float(value)
        return number if 0 < number < float('inf') else 0
    except (TypeError, ValueError, OverflowError):
        return 0


def video_quality_hint(item_or_name, *, relative_path='', share_title=''):
    item = item_or_name if isinstance(item_or_name, dict) else {}
    name = item.get('file_name') or item.get('name') or (item_or_name if isinstance(item_or_name, str) else '')
    w, h = int(_positive(item.get('video_width'))), int(_positive(item.get('video_height')))
    if w and h:
        tier = classify_dimensions(w, h)
        hint = _hint(tier, f'{TIER_LABELS[tier]} ({w}×{h})·夸克信息', 'quark_meta')
        hint.update(width=w, height=h)
        for key in ('duration', 'fps'):
            value = _positive(item.get(key) or item.get('video_' + key))
            if value:
                hint[key] = value
        return hint
    hint = quality_hint(name)
    if hint['tier'] != 'unknown':
        return hint
    for parent in relative_path.split('/')[:-1][::-1]:
        hint = quality_hint(parent)
        if hint['tier'] != 'unknown':
            return _hint(hint['tier'], f"目录标注 {TIER_LABELS[hint['tier']]}·文件未标注", 'folder_path')
    if str(item.get('video_max_resolution') or '').casefold() == '4k':
        return _hint('4k', '4K·夸克清晰度提示', 'quark_meta_hint')
    hint = quality_hint(share_title)
    if hint['tier'] != 'unknown':
        return _hint(hint['tier'], f"分享标注 {TIER_LABELS[hint['tier']]}·文件未标注", 'share_title')
    return quality_hint('')


def parse_media_tags(name, size_bytes=0, media_type='movie', *, meta=None, relative_path=''):
    """Parse release dimensions without claiming local probe verification."""
    text = name or ''
    hint = video_quality_hint(dict(meta, file_name=text) if isinstance(meta, dict) else text,
                              relative_path=relative_path)
    match = re.search(r'(?i)(?<!\d)(2160|1440|1080|720|576|480)\s*[pi]?', text)
    resolution = int(match.group(1)) if match else (2160 if hint['level'] == '4k' else 0)
    dimensions = _DIMENSIONS.search(text)
    if dimensions:
        width, height = map(int, dimensions.groups())
        resolution = 2160 if width >= 3840 and height >= 1600 else min(height, 1080)
    if meta is not None or relative_path or hint['tier'] == '2k':
        resolution = {'4k': 2160, '2k': 1440, '1080p': 1080, '720p': 720,
                      'sd': 480, 'unknown': 0}[hint['tier']]
    dv = bool(re.search(r'(?i)(?<![a-z])(?:DV|DoVi|Dolby[ ._-]*Vision)(?![a-z])|杜比视界', text))
    hdr = bool(re.search(r'(?i)HDR(?:10\+?)?|HLG', text))
    profile5 = dv and not hdr
    audio = ('dual' if re.search(r'国粤双语|多音轨|双音轨|双语', text) else
             'dubbed' if re.search(r'国语|国配', text) else 'original')
    subtitles = ('effects' if re.search(r'特效字幕|简繁特效', text) else
                 'chinese' if re.search(r'内封简繁|中字|中文字幕|简中|CHS', text, re.I) else 'unknown')
    remux = bool(re.search(r'(?i)REMUX|原盘', text))
    max_size = getattr(config, 'MAX_FILE_SIZE', 30*1024**3)
    size = max(0, int(size_bytes or 0))
    resolution_score = (400 if resolution >= 2160 else 350 if resolution >= 1440 else
                        300 if resolution >= 1080 else 180 if resolution >= 720 else 50 if resolution else 120)
    score = resolution_score + (45 if dv and hdr else -30 if profile5 else 40 if hdr else 20 if re.search(r'(?i)SDR', text) else 0)
    score += 25 if audio == 'dual' else 15 if audio == 'dubbed' else 0
    score += 10 if re.search(r'(?i)Atmos|杜比全景声', text) else 0
    score += 20 if subtitles == 'effects' else 10 if subtitles == 'chinese' else 0
    low, high = ((1.2, 6) if media_type in ('tv', 'anime') else (6, 28))
    gib = size/1024**3
    score += 15 if low <= gib <= high else 0
    score += 8 if re.search(r'(?i)HEVC|H[ .]?265|x265', text) and re.search(r'(?i)10[ ._-]?bit', text) else 0
    if max_size and size > max_size:
        score -= 65
    badges = []
    if resolution:
        badges.append('4K' if resolution >= 2160 else '2K' if resolution >= 1440 else f'{resolution}P')
    if dv:
        badges.append('DV·需设备支持' if profile5 else 'DV+HDR')
    elif hdr:
        badges.append('HDR10')
    if audio != 'original':
        badges.append('国粤双语' if audio == 'dual' else '国语')
    if subtitles == 'effects':
        badges.append('特效字幕')
    if remux:
        badges.append('REMUX')
    return {'resolution': resolution, 'tier': hint['tier'],
            'dynamic_range': 'dv_profile5' if profile5 else 'dv_hdr' if dv else 'hdr' if hdr else 'sdr' if re.search('SDR', text, re.I) else 'unknown',
            'dv_requires_support': profile5, 'audio': audio, 'subtitles': subtitles, 'remux': remux,
            'size_bytes': size, 'oversized': bool(max_size and size > max_size),
            'badges': badges, 'score': score, 'verified': False}


def _display_resolution(name, tags):
    # Ranking accepts bare numbers; an episode such as E720 is not a resolution.
    if _DIMENSIONS.search(name):
        return f"{tags['resolution']}p" if tags["tier"] != "unknown" else None
    marker = re.search(r'(?i)(?<!\d)(2160|1440|1080|720|576|480)\s*([pi])(?![a-z])', name)
    if marker:
        return marker[1] + marker[2].lower()
    if tags["tier"] == "4k" and not re.search(r'(?i)4\s*k|uhd|(?<![a-z\d])2160(?!\d)', name):
        return None
    return {"4k": "2160p", "2k": "1440p", "1080p": "1080p", "720p": "720p"}.get(tags["tier"])


def filename_spec(name):
    """Public display hints, not ranking, matching or decoder guarantees."""
    tags = parse_media_tags(name)
    resolution = _display_resolution(name or '', tags)
    dynamic = tags["dynamic_range"]
    if dynamic == "unknown" or (dynamic != "sdr" and re.search(r"(?i)SDR", name)):
        dynamic = None
    elif dynamic == "dv_profile5":
        # A DV label alone is not evidence of a particular profile.
        dynamic = "dv"
    elif dynamic == "hdr":
        if re.search(r"(?i)HDR10\+", name):
            dynamic = "hdr10+"
        elif re.search(r"(?i)HDR10", name):
            dynamic = "hdr10"
        elif re.search(r"(?i)HLG", name):
            dynamic = "hlg"

    def hint(value):
        return {"value": value, "evidence": "filename"} if value else None

    return {"resolution": hint(resolution), "dynamic_range": hint(dynamic), "video_codec": None}


def matches_variant(tags, variant):
    if variant == 'hdr':
        return tags['resolution'] >= 2160 and tags['dynamic_range'] in ('hdr', 'dv_hdr')
    if variant == 'sdr':
        return not tags['dv_requires_support'] and tags['dynamic_range'] not in ('hdr', 'dv_hdr')
    if variant == 'dubbed':
        return tags['audio'] in ('dual', 'dubbed')
    if variant == 'remux':
        return tags['remux']
    return True


def video_rank(video):
    name = video.get('name') or video.get('file_name') or video.get('path', '')
    tags = parse_media_tags(name, video.get('size') or 0, video.get('media_type', 'movie'),
                            meta=video.get('share') or video,
                            relative_path=video.get('path') or video.get('relative_path', ''))
    return tags['score'], -(video.get('size') or 0) if tags['oversized'] else (video.get('size') or 0)
