"""Bounded read-only account rotation and API admission; secrets never enter diagnostics."""

from collections import OrderedDict
from contextlib import nullcontext
from http.cookies import SimpleCookie
import hashlib
import json
from pathlib import Path
import re
import threading
import time

from quark_vod.domain.transfer_errors import TransferNotReady
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.storage import private

_MAX_STATE = 1024 * 1024


def account_identity(cookie, *, fallback=""):
    """Stable account component shared by private ownership and selection keys."""
    uid = re.search(r"(?:^|;)\s*__uid=([^;]+)", cookie or "")
    return "uid:" + uid.group(1) if uid else "cookie:" + (fallback or cookie or "")


def account_scope(cookie, original):
    return hashlib.sha256(account_identity(cookie, fallback=original).encode()).hexdigest()


class TokenBucket:
    def __init__(self, rate=3, burst=5):
        self.rate, self.burst = rate, burst
        self.tokens = float(burst)
        self.updated = time.monotonic()
        self.lock = threading.Lock()

    def acquire(self, timeout=60):
        deadline = time.monotonic() + timeout
        while True:
            with self.lock:
                now = time.monotonic()
                self.tokens = min(self.burst, self.tokens + (now - self.updated) * self.rate)
                self.updated = now
                if self.tokens >= 1:
                    self.tokens -= 1
                    return True
                delay = (1 - self.tokens) / self.rate
            if time.monotonic() + delay > deadline:
                return False
            time.sleep(delay)


bucket = TokenBucket(config.QUARK_REQUEST_RATE, config.QUARK_REQUEST_BURST)


class AccountPool:
    def __init__(self):
        # The first operation reads and validates the current file under the
        # business lock. Importing providers must not open private state.
        self.lock = threading.RLock()
        self.cursor = 0
        self.cookies = {}
        self.tokens = OrderedDict()
        self.sources = {}
        self.invalid_tokens = OrderedDict()

    @staticmethod
    def _read(directory, name):
        try:
            data = private.read_json(directory, name, _MAX_STATE)
            if data is None:
                return {}, {}
            if data.get("schema") == 2:
                cookies, sources = data.get("cookies"), data.get("sources")
                if (
                    set(data) != {"schema", "sources", "cookies"}
                    or type(data["schema"]) is not int
                    or not isinstance(cookies, dict)
                    or not isinstance(sources, dict)
                    or len(cookies) > 33
                    or len(sources) > 33
                    or not cookies.keys() <= sources.keys()
                    or any(
                        not isinstance(v, str) or len(v) > 65536 or any(c in v for c in "\r\n\0")
                        for v in cookies.values()
                    )
                    or any(not isinstance(v, str) or not re.fullmatch("[0-9a-f]{64}", v)
                           for v in sources.values())
                ):
                    raise ValueError()
                return sources, cookies
            # Unbound legacy state is never authorization for an account.
            if ("schema" not in data and len(data) <= 33
                    and all(isinstance(v, str) and len(v) < 65536 for v in data.values())):
                return {}, {}
            raise ValueError()
        except (private.StateError, ValueError):
            raise ValueError("QUARK_COOKIE_STATE_FILE is not a private valid cookie state") from None

    @staticmethod
    def _digest(value):
        return hashlib.sha256(value.encode()).hexdigest()

    @staticmethod
    def _configured(main):
        accounts = {"main": main}
        accounts.update((f"scout:{i}", value) for i, value in enumerate(config.QUARK_SCOUT_COOKIES))
        return accounts

    def read_only_scope(self):
        """Look up the bound account for diagnostics without syncing or rotating it."""
        with self.lock:
            main = config.get_quark_cookie()
            sources, cookies = self.sources, self.cookies
            if config.QUARK_COOKIE_STATE_FILE:
                path = Path(config.QUARK_COOKIE_STATE_FILE)
                with private.directory(path.parent) as directory:
                    sources, cookies = self._read(directory, path.name) if directory is not None else ({}, {})
            if not main:
                return None
            current = cookies.get("main", main) if sources.get("main") == self._digest(main) else main
            return account_scope(current, main) if current else None

    def _sync(self, main, *, rotation=None):
        configured = self._configured(main)
        sources = {key: self._digest(value) for key, value in configured.items()}
        path = Path(config.QUARK_COOKIE_STATE_FILE) if config.QUARK_COOKIE_STATE_FILE else None
        lock = private.locked(path.parent, ".quark-cookie-state.lock") if path else nullcontext()
        with lock as directory:
            previous, cookies = self._read(directory, path.name) if path else (self.sources, self.cookies)
            if (
                path
                and previous != self.sources
                and previous != sources
                and config.get_quark_cookie() != main
            ):
                raise private.StateError()
            current = {
                key: value
                for key, value in cookies.items()
                if key in sources and sources[key] == previous.get(key)
            }
            if rotation:
                original, updated = rotation
                for key, direct in configured.items():
                    if current.get(key, direct) == original:
                        current[key] = updated
                        break
            if path and (previous != sources or cookies != current):
                state = {"schema": 2, "sources": sources, "cookies": current}
                private.write_json(directory, path.name, state, _MAX_STATE)

        if sources != self.sources:
            for token in self.tokens:
                self.invalid_tokens[token] = None
            self.tokens.clear()
            while len(self.invalid_tokens) > 128:
                self.invalid_tokens.popitem(last=False)
        else:
            for key, direct in configured.items():
                old, new = self.cookies.get(key, direct), current.get(key, direct)
                if old != new:
                    for token, (expires, bound) in list(self.tokens.items()):
                        if bound == old:
                            self.tokens[token] = (expires, new)
        self.sources, self.cookies = sources, current
        return self._digest(json.dumps(sources, sort_keys=True))

    def generation(self, main):
        with self.lock:
            return self._sync(main)

    def scout(self, main):
        scouts = config.QUARK_SCOUT_COOKIES
        with self.lock:
            self._sync(main)
            if not scouts:
                return self.cookies.get("main", main)
            key = "scout:" + str(self.cursor % len(scouts))
            self.cursor += 1
            return self.cookies.get(key, scouts[(self.cursor - 1) % len(scouts)])

    def main(self, original):
        with self.lock:
            self._sync(original)
            return self.cookies.get("main", original)

    def remember_token(self, token, cookie, *, generation=None):
        with self.lock:
            if generation is not None and generation != self._sync(config.get_quark_cookie()):
                raise TransferNotReady("夸克凭据已更新，请重新解析分享")
            self.invalid_tokens.pop(token, None)
            self.tokens[token] = (time.monotonic() + 600, cookie)
            self.tokens.move_to_end(token)
            while len(self.tokens) > 128:
                self.tokens.popitem(last=False)

    def token_cookie(self, token, default):
        with self.lock:
            if token in self.invalid_tokens:
                raise TransferNotReady("夸克凭据已更新，请重新解析分享")
            row = self.tokens.get(token)
            return row[1] if row and row[0] > time.monotonic() else default

    def rolling(self, original, set_cookie_headers, main):
        if not set_cookie_headers:
            return original
        jar = SimpleCookie()
        try:
            jar.load(original)
            for header in set_cookie_headers:
                update = SimpleCookie()
                update.load(header)
                for key, value in update.items():
                    # Only cookies from Quark's own response; no metadata attributes.
                    jar[key] = value.value
            updated = "; ".join(key + "=" + value.value for key, value in jar.items())
        except Exception:
            return original
        if not updated or updated == original or len(updated) > 65536 or any(c in updated for c in "\r\n\0"):
            return original
        with self.lock:
            if not self.sources and config.QUARK_COOKIE_STATE_FILE:
                # A newly constructed pool may receive an already rotated cookie.
                self._sync(main)
            configured = self._configured(main)
            keys = [key for key, direct in configured.items() if self.cookies.get(key, direct) == original]
            self._sync(main, rotation=(original, updated))
            if not keys:
                return original
            return self.cookies.get(keys[0], configured[keys[0]])


pool = AccountPool()
