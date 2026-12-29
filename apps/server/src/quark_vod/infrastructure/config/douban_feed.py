"""Validate public Douban wishlist feeds before saving, fetching or following redirects."""

import re
import urllib.parse


def validate_feed(url):
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != 'https' or parsed.hostname != 'www.douban.com' or parsed.port not in (None, 443):
        raise ValueError('only official public Douban RSS URLs are allowed')
    if parsed.username or parsed.password or not re.fullmatch(r'/feed/people/[A-Za-z0-9_-]{1,100}/interests/?', parsed.path):
        raise ValueError('invalid public Douban wishlist RSS path')
    return url
