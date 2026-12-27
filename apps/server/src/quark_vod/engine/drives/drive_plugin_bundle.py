"""Discover and explicitly load administrator-installed single-file drive plugins.

Bundles contain exactly manifest.json and adapter.py. Discovery never executes
plugin code. Loaded Python is trusted code with the service's full privileges;
this module provides format, filesystem, digest and interface checks, not a
sandbox. Plugins use installed dependencies and absolute imports only.
"""
from __future__ import annotations

import ast
from collections import OrderedDict
from contextlib import contextmanager
import hashlib
import hmac
import inspect
import ipaddress
import json
import os
from pathlib import PurePath
import re
import stat
import sys
import threading
import types

from quark_vod.infrastructure.config import config
from quark_vod.engine.drives.drive_common import MountedDrive

MAX_BUNDLES = 64
MAX_MANIFEST_BYTES = 16 * 1024
MAX_CODE_BYTES = 512 * 1024
_MAX_FIELDS = 32
_MAX_HOSTS = 16
_MAX_AST_NODES = 50000
_MAX_AST_DEPTH = 128
_BUNDLE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z", re.ASCII)
_DRIVE_ID = re.compile(r"[a-z][a-z0-9_-]{1,31}\Z", re.ASCII)
_FIELD = re.compile(r"[a-z][a-z0-9_]{0,63}\Z", re.ASCII)
_ENTRY = re.compile(r"adapter:([A-Za-z][A-Za-z0-9_]{0,63})\Z", re.ASCII)
_VERSION = re.compile(r"(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}\Z", re.ASCII)
_DIGEST = re.compile(r"[a-f0-9]{64}\Z", re.ASCII)
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z", re.ASCII)
_BUILTIN_IDS = frozenset(("quark", "alipan", "p115", "cloud189", "baidu"))
# Both ancestor and descendant claims would shadow built-in share matching.
_BUILTIN_SHARE_HOSTS = (
    "pan.quark.cn", "alipan.com", "aliyundrive.com", "115.com",
    "115cdn.com", "anxia.com", "cloud.189.cn", "pan.baidu.com", "yun.baidu.com",
)
_CAPABILITIES = frozenset(("inspect", "save", "resume", "playback", "remove"))
_REQUIRED_MANIFEST = frozenset((
    "schema", "api_version", "id", "name", "version", "share_hosts",
    "api_hosts", "share_prefix", "entry", "fields", "capabilities",
))
_RESERVED_FIELDS = frozenset(("schema", "revision", "enabled", "values", "clear_secrets"))
_METHODS = {
    "inspect": ("resolve_share", "list_share_children"),
    "save": (
        "resolve_share", "list_share_children", "prepare_save", "check_write_ready",
        "check_capacity", "list_folder", "create_folder", "submit_save",
        "wait_task", "rename_file",
    ),
    "resume": ("check_write_ready", "list_folder", "wait_task", "rename_file"),
    "playback": ("check_write_ready", "list_folder"),
    "remove": ("check_write_ready", "list_folder", "remove_file"),
}
# Positional arguments include self. These methods are synchronous instance APIs.
_ARITY = {
    "resolve_share": 2, "list_share_children": 4, "prepare_save": 5,
    "check_write_ready": 1, "check_capacity": 2, "list_folder": 2,
    "create_folder": 3, "submit_save": 5, "wait_task": 2,
    "rename_file": 3, "remove_file": 3,
}
_LOCK = threading.RLock()
_CACHE: OrderedDict[tuple[str, str], tuple[str, types.ModuleType, type]] = OrderedDict()


class PluginBundleError(RuntimeError):
    """Public error: no raw exception, source text, credential or absolute path."""

    code = "drive_plugin_invalid"
    status = 400

    def __init__(self):
        super().__init__("网盘驱动插件无效或已变化，请检查插件文件与权限")


def _invalid():
    raise PluginBundleError()


def _text(value, maximum, *, empty=False):
    if (type(value) is not str or len(value) > maximum or (not empty and not value.strip())
            or value != value.strip() or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        _invalid()
    return value


def _hostname(value):
    value = _text(value, 253)
    if value != value.lower() or "." not in value or not all(
            _LABEL.fullmatch(label) for label in value.split(".")):
        _invalid()
    try:
        ipaddress.ip_address(value)
    except ValueError:
        pass
    else:
        _invalid()
    if any(value == host or value.endswith("." + host) or host.endswith("." + value)
           for host in _BUILTIN_SHARE_HOSTS):
        _invalid()
    return value


def _hosts(value):
    if type(value) is not list or not 1 <= len(value) <= _MAX_HOSTS:
        _invalid()
    result = [_hostname(host) for host in value]
    if len(set(result)) != len(result):
        _invalid()
    return result


def _manifest(document):
    if (type(document) is not dict or not _REQUIRED_MANIFEST <= document.keys()
            or document.keys() - _REQUIRED_MANIFEST - {"pansou_type"}
            or type(document.get("schema")) is not int or document["schema"] != 1
            or type(document.get("api_version")) is not int or document["api_version"] != 1):
        _invalid()
    ident = _text(document["id"], 32)
    if not _DRIVE_ID.fullmatch(ident) or ident in _BUILTIN_IDS:
        _invalid()
    _text(document["name"], 96)
    if not _VERSION.fullmatch(_text(document["version"], 32)):
        _invalid()
    _hosts(document["share_hosts"])
    _hosts(document["api_hosts"])
    if document["share_prefix"] not in ("/s/", "/t/"):
        _invalid()
    if not _ENTRY.fullmatch(_text(document["entry"], 80)):
        _invalid()
    capabilities = document["capabilities"]
    if (type(capabilities) is not list or not 1 <= len(capabilities) <= len(_CAPABILITIES)
            or any(type(item) is not str or item not in _CAPABILITIES for item in capabilities)
            or len(set(capabilities)) != len(capabilities)):
        _invalid()
    fields = document["fields"]
    if type(fields) is not dict or len(fields) > _MAX_FIELDS:
        _invalid()
    for key, field in fields.items():
        if (type(key) is not str or not _FIELD.fullmatch(key) or key in _RESERVED_FIELDS
                or type(field) is not dict or field.keys() != {"label", "secret", "help"}
                or type(field["secret"]) is not bool):
            _invalid()
        _text(field["label"], 96)
        _text(field["help"], 512, empty=True)
    if "pansou_type" in document:
        if not _DRIVE_ID.fullmatch(_text(document["pansou_type"], 32)):
            _invalid()
    return document


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            _invalid()
        result[key] = value
    return result


def _decode_manifest(raw):
    document = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs,
                          parse_constant=lambda _value: _invalid())
    return _manifest(document)


def _source(raw):
    tree = ast.parse(raw.decode("utf-8"), filename="<drive-plugin>", mode="exec")
    pending = [(tree, 0)]
    nodes = 0
    while pending:
        node, depth = pending.pop()
        nodes += 1
        if nodes > _MAX_AST_NODES or depth > _MAX_AST_DEPTH:
            _invalid()
        if isinstance(node, ast.ImportFrom) and node.level:
            _invalid()
        pending.extend((child, depth + 1) for child in ast.iter_child_nodes(node))
    return tree


def _root_path():
    value = config._secret("VOD_DRIVE_PLUGIN_DIR") or os.path.join(config.BASE_DIR, "drive-plugins")
    if (type(value) is not str or not value or len(value) > 4096 or "\\" in value
            or "\x00" in value or not os.path.isabs(value)
            or value.rstrip("/") != os.path.normpath(value) or value == "/"):
        _invalid()
    return value.rstrip("/")


def _security(info, *, directory, ancestor=False):
    if (info.st_uid not in (0, os.geteuid())
            or not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))):
        _invalid()
    writable = info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
    # A root-owned sticky ancestor (e.g. /tmp) protects its owned child entries.
    sticky_ancestor = ancestor and info.st_uid == 0 and info.st_mode & stat.S_ISVTX
    if writable and not sticky_ancestor:
        _invalid()
    if not directory and info.st_nlink != 1:
        _invalid()


def _fingerprint(info):
    return (info.st_dev, info.st_ino, info.st_uid, info.st_gid, info.st_mode,
            info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


@contextmanager
def _root(*, missing=False):
    path = _root_path()
    directory = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        parts = PurePath(path).parts[1:]
        for index, part in enumerate(parts):
            try:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                                dir_fd=directory)
            except FileNotFoundError:
                if missing:
                    yield None
                    return
                raise
            os.close(directory)
            directory = child
            _security(os.fstat(directory), directory=True, ancestor=index < len(parts) - 1)
        yield directory
    finally:
        os.close(directory)


def _entries(directory, limit):
    entries = []
    with os.scandir(directory) as iterator:
        for item in iterator:
            entries.append(item.name)
            if len(entries) > limit:
                _invalid()
    return sorted(entries)


def _read_file(directory, name, maximum):
    descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
                         dir_fd=directory)
    try:
        before = os.fstat(descriptor)
        _security(before, directory=False)
        if before.st_size > maximum:
            _invalid()
        content = bytearray()
        while len(content) <= maximum:
            part = os.read(descriptor, min(16384, maximum + 1 - len(content)))
            if not part:
                break
            content.extend(part)
        after = os.fstat(descriptor)
        named = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if (len(content) > maximum or len(content) != before.st_size
                or _fingerprint(before) != _fingerprint(after)
                or _fingerprint(after) != _fingerprint(named)):
            _invalid()
        return bytes(content), _fingerprint(after)
    finally:
        os.close(descriptor)


def _read_at(root, bundle):
    if type(bundle) is not str or not _BUNDLE.fullmatch(bundle):
        _invalid()
    directory = os.open(bundle, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                        dir_fd=root)
    try:
        before = os.fstat(directory)
        _security(before, directory=True)
        if _entries(directory, 2) != ["adapter.py", "manifest.json"]:
            _invalid()
        raw_manifest, manifest_identity = _read_file(directory, "manifest.json", MAX_MANIFEST_BYTES)
        manifest = _decode_manifest(raw_manifest)
        code, code_identity = _read_file(directory, "adapter.py", MAX_CODE_BYTES)
        tree = _source(code)
        if (_fingerprint(os.stat("manifest.json", dir_fd=directory, follow_symlinks=False))
                != manifest_identity
                or _fingerprint(os.stat("adapter.py", dir_fd=directory, follow_symlinks=False))
                != code_identity
                or _fingerprint(os.fstat(directory)) != _fingerprint(before)
                or _fingerprint(os.stat(bundle, dir_fd=root, follow_symlinks=False))
                != _fingerprint(before)):
            _invalid()
        canonical = json.dumps(manifest, ensure_ascii=False, sort_keys=True,
                               separators=(",", ":"), allow_nan=False).encode("utf-8")
        digest = hashlib.sha256(canonical + code).hexdigest()
        return {"bundle": bundle, "manifest": manifest, "digest": digest}, tree
    finally:
        os.close(directory)


def scan():
    """Read at most 64 bundles without importing/executing them or creating files.

    A missing plugin directory is an empty catalog. Unsafe roots or an excessive
    entry count reject the entire scan. Individual malformed bundles produce a
    bounded safe error; duplicate provider/host conflicts belong to the caller.
    """
    result = {"candidates": [], "errors": []}
    try:
        with _root(missing=True) as root:
            if root is None:
                return result
            bundles = _entries(root, MAX_BUNDLES)
            for bundle in bundles:
                safe_bundle = bundle if _BUNDLE.fullmatch(bundle) else ""
                try:
                    candidate, _tree = _read_at(root, bundle)
                    result["candidates"].append(candidate)
                except Exception:
                    result["errors"].append({"bundle": safe_bundle, "error": str(PluginBundleError())})
        return result
    except Exception:
        return {"candidates": [], "errors": [{"bundle": "", "error": str(PluginBundleError())}]}


def read_bundle(bundle):
    """Return a fresh {bundle, manifest, digest} descriptor; never run adapter.py."""
    try:
        with _root() as root:
            candidate, _tree = _read_at(root, bundle)
            return candidate
    except Exception:
        raise PluginBundleError() from None


def _validate_class(module, manifest):
    class_name = _ENTRY.fullmatch(manifest["entry"]).group(1)
    adapter = module.__dict__.get(class_name)
    if (not isinstance(adapter, type) or adapter is MountedDrive
            or not issubclass(adapter, MountedDrive) or inspect.isabstract(adapter)
            or adapter.__module__ != module.__name__
            or inspect.getattr_static(adapter, "drive_id", None) != manifest["id"]):
        _invalid()
    # Construction is deferred, but factories always use this keyword. Reject
    # an incompatible constructor during load instead of reporting false active.
    inspect.signature(adapter).bind(openlist_client=None)
    hosts = inspect.getattr_static(adapter, "hosts", None)
    credentials = inspect.getattr_static(adapter, "credential_fields", None)
    if (type(hosts) not in (tuple, list) or list(hosts) != manifest["api_hosts"]
            or type(credentials) not in (tuple, list)
            or any(type(key) is not str for key in credentials)
            or len(set(credentials)) != len(credentials)
            or set(credentials) != {key for key, field in manifest["fields"].items() if field["secret"]}):
        _invalid()
    required = set().union(*(_METHODS[capability] for capability in manifest["capabilities"]))
    for name in required:
        method = inspect.getattr_static(adapter, name, None)
        if (not inspect.isfunction(method) or getattr(method, "__isabstractmethod__", False)
                or inspect.iscoroutinefunction(method) or inspect.isgeneratorfunction(method)
                or method is getattr(MountedDrive, name, None)):
            _invalid()
        signature = inspect.signature(method)
        signature.bind(*(None,) * _ARITY[name])
        if name == "resolve_share":
            signature.bind(None, None, account="scout")
        elif name == "check_capacity":
            signature.bind(None)
    return adapter


def _drop(key):
    name, module, _adapter = _CACHE.pop(key)
    if sys.modules.get(name) is module:
        sys.modules.pop(name, None)


def load_class(entry):
    """CAS-check {bundle, digest[, manifest]} and return its validated adapter class.

    Disk is re-read even for a cache hit. Source executes only on an explicit
    load and only after digest verification. No class is instantiated, no plugin
    path enters sys.path, and compile/exec never creates plugin bytecode files.
    """
    try:
        if (type(entry) is not dict or entry.keys() - {"bundle", "digest", "manifest"}
                or type(entry.get("digest")) is not str or not _DIGEST.fullmatch(entry["digest"])):
            _invalid()
        with _LOCK:
            with _root() as root:
                candidate, tree = _read_at(root, entry.get("bundle"))
            if (not hmac.compare_digest(candidate["digest"], entry["digest"])
                    or ("manifest" in entry and entry["manifest"] != candidate["manifest"])):
                _invalid()
            manifest = candidate["manifest"]
            key = (manifest["id"], candidate["digest"])
            if key in _CACHE:
                name, module, adapter = _CACHE[key]
                if sys.modules.get(name) is not module:
                    _invalid()
                _CACHE.move_to_end(key)
                return adapter
            name = "_quark_vod_drive_plugin_" + manifest["id"].replace("-", "_") + "_" + key[1]
            if name in sys.modules:
                _invalid()
            module = types.ModuleType(name)
            module.__file__ = "<drive-plugin:" + manifest["id"] + ":" + key[1][:12] + ">"
            module.__package__ = ""
            sys.modules[name] = module
            try:
                compiled = compile(tree, module.__file__, "exec", dont_inherit=True)
                exec(compiled, module.__dict__)
                adapter = _validate_class(module, manifest)
                if sys.modules.get(name) is not module:
                    _invalid()
            except BaseException:
                if sys.modules.get(name) is module:
                    sys.modules.pop(name, None)
                raise PluginBundleError() from None
            _CACHE[key] = (name, module, adapter)
            while len(_CACHE) > MAX_BUNDLES:
                _drop(next(iter(_CACHE)))
            return adapter
    except Exception:
        raise PluginBundleError() from None


def forget(drive_id):
    """Drop all cached classes/modules for an ID; existing references stay alive."""
    if type(drive_id) is not str or not _DRIVE_ID.fullmatch(drive_id):
        raise PluginBundleError()
    with _LOCK:
        for key in list(_CACHE):
            if key[0] == drive_id:
                _drop(key)
