"""Local cinematic artwork and mixed catalogue, used only by browser fixtures."""
from html import escape
from urllib.parse import parse_qs, urlsplit


TITLES = (
    ('星际航线', 'ORBIT', 'tv', '8.6', '#102537', '#6f9a9d'),
    ('远山来信', 'LETTERS FROM AFAR', 'movie', '8.2', '#353c38', '#b2aa83'),
    ('雨夜调查', 'AFTER THE RAIN', 'tv', '7.9', '#253141', '#7196a3'),
    ('无声海岸', 'THE SILENT COAST', 'movie', '8.4', '#173332', '#6b9485'),
    ('极昼之后', 'AFTERLIGHT', 'movie', '7.6', '#392f2c', '#c1a17c'),
    ('春日留声', 'A SPRING MEMORY', 'movie', '8.1', '#263d37', '#9eae85'),
    ('深海回响', 'ECHOES BELOW', 'tv', '8.7', '#142f3e', '#468696'),
    ('夜行列车', 'THE NIGHT TRAIN', 'movie', '7.8', '#343042', '#9a83a0'),
    ('月面旅人', 'MOONWALKER', 'movie', '8.0', '#263449', '#a1b0be'),
    ('旧城往事', 'THE OLD QUARTER', 'tv', '8.5', '#3d3631', '#b8a483'),
    ('风起时', 'WHEN THE WIND RISES', 'movie', '8.3', '#263c3b', '#91b3a3'),
    ('最后一班渡轮', 'THE LAST FERRY', 'movie', '7.7', '#283945', '#aaa18e'),
)


def catalogue():
    return [
        {'id': 42 + index, 'title': title, 'media_type': kind,
         'year': str(2026 - index % 3), 'rating': float(rating),
         'poster': '' if index in (2, 5, 8, 9) else
             f'https://image.tmdb.org/t/p/w500/synthetic-media-{index}.svg',
         'overview': '合成验收作品，用于核对海报混排、作品选择与点播布局。'}
        for index, (title, _, kind, rating, _, _) in enumerate(TITLES)
    ]


def library_page(url, items):
    query = parse_qs(urlsplit(url).query)
    offset = int(query.get("offset", [0])[0])
    limit = int(query.get("limit", [60])[0])
    keyword = query.get("q", [""])[0].casefold()
    category = query.get("category", ["all"])[0]
    filtered = [item for item in items if keyword in item["title"].casefold()
                and category in ("all", "variety" if item.get("variety") else item["media_type"])
                and (query.get("saved_only") != ["1"] or item.get("saved"))]
    if query.get("sort") == ["year"]:
        filtered.sort(key=lambda item: item.get("year") or "", reverse=True)
    elif query.get("sort") == ["title"]:
        filtered.sort(key=lambda item: item["title"])
    return {"code": 0, "items": filtered[offset:offset + limit], "total": len(filtered),
            "offset": offset, "limit": limit, "has_more": len(filtered) > offset + limit}


def poster_svg(url):
    suffix = url.rsplit('/', 1)[-1]
    index = int(suffix.removeprefix('synthetic-media-').removesuffix('.svg')) if suffix.startswith('synthetic-media-') else 0
    title, english, _, _, ink, light = TITLES[index % len(TITLES)]
    # Abstract film-key-art fixtures: locally rendered SVG, no remote artwork.
    scenes = (
        '<circle cx="235" cy="290" r="113" fill="url(#light)"/>'
        '<ellipse cx="215" cy="296" rx="220" ry="32" fill="none" stroke="#c6d9d6" stroke-opacity=".6" stroke-width="3" transform="rotate(-28 215 296)"/>',
        '<path d="M0 385 110 190 200 310 305 140 450 400v130H0Z" fill="#23352f"/>'
        '<path d="m0 440 145-190 100 140 70-60 135 170H0" fill="#9ca68c" opacity=".6"/>',
        '<path d="M0 290h450v190H0z" fill="#111e28"/>'
        '<path d="M40 290h56V125H40zm90 0h78V180h-78zm120 0h62V90h-62zm102 0h70V155h-70z" fill="#182733"/>',
        '<path d="M0 325q115-30 225 0t225 0v250H0" fill="#182f33"/>'
        '<path d="M0 382q125-30 225 0t225 0M0 410q125-30 225 0t225 0" fill="none" stroke="#9cbdb0" stroke-opacity=".4" stroke-width="3"/>',
    )
    scene = scenes[index % len(scenes)]
    return f'''<svg xmlns="http://www.w3.org/2000/svg" width="500" height="750" viewBox="0 0 450 675">
<defs>
  <linearGradient id="sky" x2=".7" y2="1"><stop stop-color="{ink}"/><stop offset="1" stop-color="{light}"/></linearGradient>
  <radialGradient id="light"><stop stop-color="#dce6da"/><stop offset="1" stop-color="{light}"/></radialGradient>
  <linearGradient id="shade" x2="0" y2="1"><stop offset=".35" stop-color="#060b12" stop-opacity="0"/><stop offset="1" stop-color="#060b12" stop-opacity=".94"/></linearGradient>
</defs>
<path fill="url(#sky)" d="M0 0h450v675H0z"/>
<circle cx="340" cy="138" r="64" fill="url(#light)" opacity=".78"/>
{scene}
<path fill="url(#shade)" d="M0 0h450v675H0z"/>
<text x="225" y="57" text-anchor="middle" fill="#edf2e9" opacity=".75" font-family="sans-serif" font-size="10" letter-spacing="4">A SYNTHETIC CINEMA COLLECTION</text>
<text x="225" y="525" text-anchor="middle" fill="#f7f4e9" font-family="sans-serif" font-size="41" font-weight="600" letter-spacing="6">{escape(title)}</text>
<text x="225" y="559" text-anchor="middle" fill="#e3e6dd" font-family="sans-serif" font-size="12" letter-spacing="4">{escape(english)}</text>
<path d="M185 592h80" stroke="#d4ded5" stroke-opacity=".5"/>
<text x="225" y="620" text-anchor="middle" fill="#c4cec7" font-family="sans-serif" font-size="9" letter-spacing="2">LOCAL ARTWORK · BROWSER ACCEPTANCE</text>
</svg>'''
