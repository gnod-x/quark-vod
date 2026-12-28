"""Resolve a wishlist request to staged metadata or an explicit cinema job."""

import re
import secrets

from quark_vod.infrastructure.database import db
from quark_vod.engine.search import search

from .catalog import _work, search_all
from .jobs import add_to_library
from .sources import _pan_type, source_search
from .state import _candidates, _remember


def _wishlist_query(text, links):
    """Remove only recognized, enabled share spans and their extraction codes."""
    import html

    from quark_vod.domain.shares import DriveError
    from quark_vod.infrastructure.drives.catalogue import parse_share
    from quark_vod.infrastructure.drives.catalogue import canonical_share

    normalized = html.unescape(text).replace("\\/", "/")
    accepted = {canonical_share(link) for link in links}
    codes = {canonical_share(link): parse_share(link).password for link in links}
    matches = list(re.finditer(r"""https?://[^\s"'<>，；】》」』]+""", normalized, re.I))
    spans = []
    for anchor in re.finditer(
        r"""<a\b[^>]*\bhref\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))[^>]*>.*?</a\s*>""",
        normalized,
        re.I | re.S,
    ):
        href = next(value for value in anchor.groups() if value is not None)
        if canonical_share(href) in accepted:
            spans.append(anchor.span())
    delimiters = ".,。;；,，:：)）]}\\" + chr(34) + "'" + chr(96) + "】》」』"
    for index, match in enumerate(matches):
        raw = match.group().rstrip(delimiters)
        try:
            ref = parse_share(raw)
        except (DriveError, ValueError):
            continue
        if ref.canonical_url not in accepted:
            continue
        spans.append((match.start(), match.start() + len(raw)))
        end = matches[index + 1].start() if index + 1 < len(matches) else len(normalized)
        tail = normalized[match.end() : min(end, match.end() + 120)]
        code = re.search(
            r"(?:提取码|访问码|密码)\s*[:：=]?\s*([A-Za-z0-9]{4,8})(?![A-Za-z0-9])",
            re.sub(r"<[^>]*>", lambda match: " " * len(match[0]), tail),
        )
        if code and code[1] == codes.get(ref.canonical_url):
            spans.append((match.end() + code.start(), match.end() + code.end()))
    merged = []
    for begin, end in sorted(spans):
        if merged and begin <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((begin, end))
    for begin, end in reversed(merged):
        normalized = normalized[:begin] + " " + normalized[end:]
    return " ".join(re.sub(r"<[^>]*>", " ", normalized).split()).strip(" :：,，")


def submit_wishlist(text, source="bot"):
    text = str(text).strip()
    if not text or len(text) > 500:
        raise ValueError("请发送片名或已启用网盘的分享链接")
    from quark_vod.engine.search.panshare_matrix import extract_drive_links_and_pwd

    links = extract_drive_links_and_pwd(text)
    query = _wishlist_query(text, links) if links else text
    if links and not query:
        return {"status": "needs_title", "message": "请在分享链接旁附上片名和年份，用于确认作品身份"}
    results = search_all(query[:100])
    exact = [
        item
        for item in results
        if search.sanitize_title(item["title"]).casefold() == search.sanitize_title(query).casefold()
        or f"{item['title']} ({item['year']})".casefold() == query.casefold()
    ]
    if len(exact) != 1:
        return {
            "status": "needs_choice",
            "candidates": results[:5],
            "message": "请补充年份或完整片名后重试",
        }
    item = exact[0]
    db.upsert_staging_media(
        item["id"],
        item["cat"],
        item["title"],
        item["year"],
        item["media_type"],
        metadata={"wishlist_source": source, "item": item, "share_urls": links},
    )
    # Real saves still pass the server-side TMDB identity and transfer selector.
    try:
        if links:
            from quark_vod.infrastructure.drives.catalogue import canonical_share

            work = _work({"id": item["id"], "media_type": item["media_type"]})
            candidates = []
            for link in links[:5]:
                if not canonical_share(link):
                    continue
                candidate = search.SearchResult(
                    engine="panshare",
                    source="wishlist",
                    name=work["folder"],
                    year=item["year"],
                    poster="",
                    episodes=[],
                    share_url=link,
                    pan_type=_pan_type(link),
                    sources=[source],
                )
                ident = secrets.token_urlsafe(18)
                _remember(
                    _candidates, ident, {"work": work, "candidate": candidate}, ttl=1200, limit=320
                )
                candidates.append({"token": ident})
        else:
            candidates = source_search({"id": item["id"], "media_type": item["media_type"]}).get(
                "candidates", []
            )
        if candidates:
            result = add_to_library({"token": candidates[0]["token"]})
            return {"status": "queued", "job": result["job"], "item": item}
    except ValueError:
        pass
    return {"status": "staged", "item": item, "message": "已加入心愿单，出源后自动上架"}
