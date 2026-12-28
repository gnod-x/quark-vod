"""Validated, atomic search-provider configuration.

Only explicitly installed, trusted entry points execute Python. JSON files
select providers and their HTTP endpoints; they never contain executable code.
"""
from dataclasses import dataclass
from contextlib import contextmanager
import fcntl
from importlib import metadata
import hashlib
import json
import math
import os
from pathlib import Path
import re
import threading
from typing import Callable
from urllib.parse import urlsplit

from quark_vod.infrastructure.config import config

MAX_CONFIG_BYTES = 256 * 1024
MAX_NODES = 32
_ID = re.compile(r"[a-zA-Z][a-zA-Z0-9_.-]{0,63}\Z")
_PROVIDERS = {}
_PROVIDER_LOCK = threading.RLock()
_ENTRYPOINT_ATTEMPTS = set()
_ENTRYPOINT_ERRORS = {}


class PluginConfigError(ValueError):
    """Safe for API responses: messages contain no input values or paths."""
    def __init__(self, code="invalid_configuration"):
        self.code = code
        super().__init__(code)


@contextmanager
def _persistent_config_lock(path):
    if path is None:
        raise PluginConfigError('search_config_not_set')
    lock_path = Path(str(path) + '.lock')
    lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(
        lock_path,
        os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0),
        0o600,
    )
    try:
        if not os.path.isfile(lock_path) or os.path.islink(lock_path):
            raise PluginConfigError('search_config_unavailable')
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


@dataclass(frozen=True)
class SearchNode:
    id: str
    name: str
    provider: str
    base: str
    timeout: float = 4.0
    enabled: bool = True
    path: str = "/search"
    query_param: str = "q"
    channels: tuple = ()
    categories: tuple = ()
    spider: str = ""
    spider_rule: str = ""
    spider_rule_version: int | None = None
    spider_rule_sha256: str = ""

    def as_dict(self):
        result = {"id": self.id, "key": self.id, "name": self.name,
                "provider": self.provider, "base": self.base,
                "timeout": self.timeout, "enabled": self.enabled,
                "path": self.path, "query_param": self.query_param,
                "channels": list(self.channels), "categories": list(self.categories)}
        if self.spider:
            result["spider"] = self.spider
        if self.spider_rule:
            result["spider_rule"] = self.spider_rule
            result["spider_rule_version"] = self.spider_rule_version
            result["_spider_rule_sha256"] = self.spider_rule_sha256
        return result

    def public_dict(self):
        result = {"id": self.id, "name": self.name, "provider": self.provider,
                  "timeout": self.timeout, "enabled": self.enabled}
        if self.spider:
            result["spider"] = self.spider
        if self.spider_rule:
            result["spider_rule"] = self.spider_rule
            result["spider_rule_version"] = self.spider_rule_version
        return result


@dataclass(frozen=True)
class SearchSnapshot:
    nodes: tuple
    fingerprint: str
    generation: int = 0

    @property
    def enabled_nodes(self):
        return tuple(n for n in self.nodes if n.enabled)


def provider_names():
    with _PROVIDER_LOCK:
        return tuple(sorted({"html", "json", "tg_web", "pansou", "fongmi", "spider"} | set(_PROVIDERS)))


def register_provider(name: str, fetch: Callable):
    """Register trusted code: fetch(node, keyword, limit, max_pages)->(rows, report).

    Built-ins cannot be replaced. Registration is startup-only; configuration
    hot reload changes nodes, not the code of an executing provider.
    """
    if not isinstance(name, str) or not _ID.fullmatch(name) or name in ("html", "json", "tg_web", "pansou", "fongmi", "spider") or not callable(fetch):
        raise PluginConfigError("invalid_provider_registration")
    with _PROVIDER_LOCK:
        if name in _PROVIDERS and _PROVIDERS[name] is not fetch:
            raise PluginConfigError("duplicate_provider_registration")
        _PROVIDERS[name] = fetch


def get_provider(name):
    with _PROVIDER_LOCK:
        return _PROVIDERS.get(name)


def load_entrypoints(names=None):
    """Load only names explicitly selected by VOD_SEARCH_PLUGINS."""
    names = names if names is not None else config._value("VOD_SEARCH_PLUGINS").split(",")
    names = tuple(dict.fromkeys(n.strip() for n in names if n.strip()))
    if any(not _ID.fullmatch(n) or n in ("html", "json", "tg_web", "pansou", "fongmi", "spider") for n in names):
        raise PluginConfigError("invalid_entrypoint_selection")
    if not names:
        return {}
    with _PROVIDER_LOCK:
        pending = tuple(n for n in names if n not in _ENTRYPOINT_ATTEMPTS)
        if not pending:
            return {n: _ENTRYPOINT_ERRORS[n] for n in names if n in _ENTRYPOINT_ERRORS}
    # Public plugin registration group, independent of the internal module path.
    entries = metadata.entry_points(group="quark_vod.search")
    for name in pending:
        with _PROVIDER_LOCK:
            if name in _ENTRYPOINT_ATTEMPTS:
                continue
            _ENTRYPOINT_ATTEMPTS.add(name)
        try:
            found = [ep for ep in entries if ep.name == name]
            if len(found) != 1:
                raise PluginConfigError("entrypoint_not_unique")
            register_provider(name, found[0].load())
        except Exception:
            with _PROVIDER_LOCK:
                _ENTRYPOINT_ERRORS[name] = "entrypoint_load_failed"
    with _PROVIDER_LOCK:
        return {n: _ENTRYPOINT_ERRORS[n] for n in names if n in _ENTRYPOINT_ERRORS}


def _is_quark_share_host(hostname):
    if not isinstance(hostname, str):
        return False
    normalized = hostname.casefold().rstrip(".")
    return normalized == "pan.quark.cn" or normalized.endswith(".pan.quark.cn")


def _is_drive_share_host(hostname):
    from quark_vod.infrastructure.drives import catalogue
    from quark_vod.domain.shares import matches_host
    if not isinstance(hostname, str):
        return False
    host = hostname.casefold().rstrip(".")
    return any(matches_host(host, item.descriptor.hosts) for item in catalogue.current().entries)


def _valid_base(value):
    if not isinstance(value, str) or not value or len(value) > 2048 or any(ord(c) < 33 for c in value):
        raise PluginConfigError("invalid_node_url")
    try:
        parts = urlsplit(value)
        if (parts.scheme not in ("http", "https") or not parts.hostname
            or parts.username is not None or parts.password is not None
            or parts.query or parts.fragment):
            raise PluginConfigError("invalid_node_url")
        if _is_drive_share_host(parts.hostname):
            raise PluginConfigError("invalid_node_url")
        if parts.port is not None and not 1 <= parts.port <= 65535:
            raise PluginConfigError("invalid_node_url")
    except ValueError:
        raise PluginConfigError("invalid_node_url") from None
    return value.rstrip("/")


def _node(raw):
    if not isinstance(raw, dict) or set(raw) - {"id", "key", "name", "provider", "base", "timeout", "enabled", "path", "query_param", "channels", "categories", "spider", "spider_rule", "spider_rule_version"}:
        raise PluginConfigError("invalid_node_fields")
    identifier = raw.get("id", raw.get("key"))
    if not isinstance(identifier, str) or not _ID.fullmatch(identifier):
        raise PluginConfigError("invalid_node_id")
    if "key" in raw and raw["key"] != identifier:
        raise PluginConfigError("conflicting_node_id")
    name = raw.get("name", identifier)
    if not isinstance(name, str) or not name.strip() or len(name) > 100 or any(ord(c) < 32 for c in name):
        raise PluginConfigError("invalid_node_name")
    provider = raw.get("provider", "html")
    if not isinstance(provider, str) or not _ID.fullmatch(provider):
        raise PluginConfigError("invalid_provider")
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise PluginConfigError("invalid_enabled")
    if enabled and provider not in provider_names():
        raise PluginConfigError("unknown_provider")
    spider = raw.get("spider", "panwebshare" if provider == "spider" else "")
    if provider == "spider":
        from quark_vod.engine.search.search_spiders import spider_names
        if not isinstance(spider, str) or spider not in spider_names():
            raise PluginConfigError("invalid_spider")
    elif spider:
        raise PluginConfigError("invalid_spider")
    spider_rule = raw.get("spider_rule", "")
    spider_rule_version = raw.get("spider_rule_version")
    spider_rule_sha256 = ""
    rule_required = spider == "dsl_html"
    rule_capable = spider in {"dsl_html", "cms_json", "cms_xml"}
    if rule_required or (rule_capable and (spider_rule or spider_rule_version is not None)):
        if (not isinstance(spider_rule, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", spider_rule)
                or isinstance(spider_rule_version, bool) or
                not isinstance(spider_rule_version, int) or spider_rule_version < 1):
            raise PluginConfigError("invalid_spider_rule")
        try:
            from quark_vod.engine.search.spider_registry import get_rule
            ref, _ = get_rule(spider_rule, spider_rule_version, adapter=spider,
                              base=raw.get("base"))
        except ValueError:
            raise PluginConfigError("invalid_spider_rule") from None
        spider_rule_sha256 = ref.sha256
    elif spider_rule or spider_rule_version is not None:
        raise PluginConfigError("invalid_spider_rule")
    timeout = raw.get("timeout", 4.0)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or not .1 <= timeout <= 7:
        raise PluginConfigError("invalid_timeout")
    spider_default_path = ("/index.php/vod/search.html" if spider in ("panwebshare", "panwebshare_hj")
                           else "/search" if spider == "dsl_html" else
                           "/api.php/provide/vod")
    path = raw.get("path", "/api/search" if provider == "pansou" else
                   "/api.php/provide/vod" if provider == "fongmi" else
                   spider_default_path if provider == "spider" else "/search")
    if (not isinstance(path, str) or not path.startswith("/") or path.startswith("//")
        or len(path) > 1024 or any(ord(c) < 33 for c in path) or "?" in path or "#" in path):
        raise PluginConfigError("invalid_search_path")
    query_param = raw.get("query_param", "wd" if provider in ("fongmi", "spider") else "q")
    if not isinstance(query_param, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", query_param):
        raise PluginConfigError("invalid_query_parameter")
    channels = raw.get("channels", [])
    categories = raw.get("categories", [])
    if (not isinstance(channels, (list, tuple)) or len(channels) > 64
        or any(not isinstance(c, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,63}", c) for c in channels)):
        raise PluginConfigError("invalid_channels")
    if (not isinstance(categories, (list, tuple)) or len(categories) > 32
        or any(not isinstance(c, str) or not c.strip() or len(c) > 80
               or any(ord(ch) < 32 for ch in c) for c in categories)):
        raise PluginConfigError("invalid_categories")
    base = raw.get("base", "https://t.me" if provider == "tg_web" else None)
    return SearchNode(identifier, name.strip(), provider, _valid_base(base),
                      float(timeout), enabled, path, query_param,
                      tuple(dict.fromkeys(channels)), tuple(dict.fromkeys(c.strip() for c in categories)),
                      spider, spider_rule, spider_rule_version, spider_rule_sha256)


def snapshot_from_nodes(nodes, generation=0):
    if not isinstance(nodes, (list, tuple)) or len(nodes) > MAX_NODES:
        raise PluginConfigError("invalid_node_count")
    parsed = tuple(_node(raw) for raw in nodes)
    if len({n.id for n in parsed}) != len(parsed):
        raise PluginConfigError("duplicate_node_id")
    semantic = [{k: v for k, v in n.as_dict().items() if k != "key"} for n in parsed]
    fingerprint = hashlib.sha256(json.dumps(
        {"version": 1, "nodes": semantic}, sort_keys=True,
        ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
    return SearchSnapshot(parsed, fingerprint, generation)


def _configured_snapshot(nodes, generation=0):
    """Persistent/API configs may reference only reviewed production rules.

    ``snapshot_from_nodes`` also constructs synthetic .invalid snapshots for
    offline parser tests. That narrow test capability is never persisted by
    the registry or exposed as a selectable rule in management responses.
    """
    snapshot = snapshot_from_nodes(nodes, generation)
    from quark_vod.engine.search.spider_registry import get_rule

    for node in snapshot.nodes:
        if node.spider_rule:
            ref, _ = get_rule(node.spider_rule, node.spider_rule_version,
                              adapter=node.spider, base=node.base)
            if ref.tier != "production":
                raise PluginConfigError("invalid_spider_rule")
    return snapshot


class SearchRegistry:
    def __init__(self, path=None):
        self.path = Path(path) if path else None
        self._lock = threading.RLock()
        self._snapshot = snapshot_from_nodes([])
        self._seen_signature = object()
        self._error = None

    def _signature(self):
        if self.path is None:
            return None
        try:
            s = self.path.stat()
            return (s.st_dev, s.st_ino, s.st_mtime_ns, s.st_size)
        except OSError:
            return ("unavailable",)

    def _read(self):
        if self.path is None:
            raise PluginConfigError("search_config_not_set")
        try:
            with self.path.open("rb") as f:
                raw = f.read(MAX_CONFIG_BYTES + 1)
            if len(raw) > MAX_CONFIG_BYTES:
                raise PluginConfigError("search_config_too_large")
            document = json.loads(raw.decode("utf-8"))
        except PluginConfigError:
            raise
        except OSError:
            raise PluginConfigError("search_config_unavailable") from None
        except (ValueError, UnicodeError):
            raise PluginConfigError("search_config_invalid_json") from None
        if (not isinstance(document, dict) or set(document) != {"version", "nodes"}
            or type(document["version"]) is not int or document["version"] != 1):
            raise PluginConfigError("search_config_invalid_schema")
        return _configured_snapshot(document["nodes"], self._snapshot.generation + 1)

    def reload(self, *, strict=True):
        with self._lock:
            observed_signature = self._signature()
            try:
                candidate = self._read()
                if candidate.fingerprint != self._snapshot.fingerprint:
                    self._snapshot = candidate
                self._error = None
            except PluginConfigError as exc:
                self._error = exc.code
                if strict:
                    raise
            finally:
                # A replacement during reading must be observed next request.
                self._seen_signature = observed_signature
            return self.status(refresh=False)

    def save(self, document, *, revision=None):
        """Serialize API edits with reloads; old callers may omit the revision.

        The revision is the semantic snapshot fingerprint, not a new disk schema.
        The registry lock serializes request threads and the adjacent file lock
        coordinates edits with the host synchronizer process.
        """
        import os
        import tempfile
        with self._lock, _persistent_config_lock(self.path):
            if self.path is None:
                raise PluginConfigError('search_config_not_set')
            if revision is not None:
                if not isinstance(revision, str) or not re.fullmatch(r'[0-9a-f]{64}', revision):
                    raise PluginConfigError('invalid_plugin_configuration')
                current = self._read() if self.path.exists() else _configured_snapshot([])
                if current.fingerprint != revision:
                    raise PluginConfigError('search_revision_conflict')
            if (not isinstance(document, dict) or set(document) != {'version', 'nodes'}
                    or type(document['version']) is not int or document['version'] != 1):
                raise PluginConfigError('invalid_plugin_configuration')
            _configured_snapshot(document['nodes'])
            raw = json.dumps(document, ensure_ascii=False, indent=2).encode()
            if len(raw) > MAX_CONFIG_BYTES:
                raise PluginConfigError('search_config_too_large')
            descriptor, temporary = tempfile.mkstemp(dir=self.path.parent, prefix='.search-')
            try:
                with os.fdopen(descriptor, 'wb') as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.chmod(temporary, 0o600)
                os.replace(temporary, self.path)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
            return self.reload()

    def snapshot(self):
        with self._lock:
            signature = self._signature()
            if self.path is not None and signature != self._seen_signature:
                self.reload(strict=False)
            return self._snapshot

    def status(self, *, refresh=True):
        with self._lock:
            snapshot = self.snapshot() if refresh else self._snapshot
            from quark_vod.engine.search.search_spiders import spider_capability_map, spider_names
            from quark_vod.engine.search.spider_registry import REGISTRY as spider_rule_registry
            return {"configured": bool(snapshot.enabled_nodes),
                    "config_file_set": self.path is not None,
                    "generation": snapshot.generation,
                    "fingerprint": snapshot.fingerprint,
                    "node_count": len(snapshot.nodes),
                    "enabled_count": len(snapshot.enabled_nodes),
                    "nodes": [n.public_dict() for n in snapshot.nodes],
                    "providers": list(provider_names()),
                    "spiders": list(spider_names()),
                    "spider_capabilities": spider_capability_map(),
                    "spider_rules": [
                        {"name": ref.name, "version": ref.version, "adapter": ref.adapter}
                        for ref in spider_rule_registry.references()
                        if ref.tier == "production"
                    ],
                    "error": self._error,
                    "entrypoint_errors": dict(_ENTRYPOINT_ERRORS)}


_DEFAULT_LOCK = threading.RLock()
_DEFAULT_REGISTRY = None


def get_registry():
    global _DEFAULT_REGISTRY
    with _DEFAULT_LOCK:
        load_entrypoints()
        path = config._value("VOD_SEARCH_CONFIG") or None
        if _DEFAULT_REGISTRY is None or str(_DEFAULT_REGISTRY.path or "") != str(path or ""):
            _DEFAULT_REGISTRY = SearchRegistry(path)
        return _DEFAULT_REGISTRY


def seed_default_pansou_if_missing():
    """Seed an initial search.json pointing to VOD_DEFAULT_PANSOU_URL if absent."""
    cfg_path_raw = config._value("VOD_SEARCH_CONFIG")
    pansou_raw = config._value("VOD_DEFAULT_PANSOU_URL")
    if not cfg_path_raw or not pansou_raw:
        return False
    cfg_path = Path(cfg_path_raw)
    if os.path.lexists(cfg_path):
        return False
    try:
        base_url = _valid_base(pansou_raw)
    except PluginConfigError:
        return False
    doc = {
        "version": 1,
        "nodes": [
            {
                "id": "pansou_local",
                "name": "PanSou 聚合搜索",
                "provider": "pansou",
                "base": base_url,
                "path": "/api/search",
                "timeout": 5.5,
                "enabled": True,
            }
        ],
    }
    cfg_path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    get_registry().save(doc)
    return True
