"""Bounded, read-only metadata requests for the catalogue."""
import json
import urllib.parse
import urllib.request

from quark_vod.integrations.hometheater import tmdb_populate


def fetch(path, **query):
    try:
        key = tmdb_populate.read_tmdb_key()
    except (Exception, SystemExit):
        raise ValueError("TMDB 尚未配置，无法确认作品资料") from None
    if not key:
        raise ValueError("TMDB 尚未配置，无法确认作品资料")
    params = urllib.parse.urlencode({"api_key": key, "language": "zh-CN", **query})
    try:
        req = urllib.request.Request(
            "https://api.themoviedb.org/3/" + path + "?" + params, headers=tmdb_populate.UA
        )
        with urllib.request.urlopen(req, timeout=12) as response:
            raw = response.read(2 * 1024 * 1024 + 1)
            if len(raw) > 2 * 1024 * 1024:
                raise ValueError("metadata too large")
            data = json.loads(raw)
        if not isinstance(data, dict) or data.get("success") is False:
            raise ValueError()
        return data
    except Exception:
        raise ValueError("片目信息服务暂时不可用，请稍后重试") from None
