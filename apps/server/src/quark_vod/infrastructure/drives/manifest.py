"""Validate a plugin declaration without importing a loader or executing adapter code."""

import ipaddress
import keyword
import re

from quark_vod.domain.shares import BUILTINS, CAPABILITIES
from quark_vod.infrastructure.config.drive_accounts import COMMON_KEYS

_MAX_FIELDS = 32
_MAX_HOSTS = 16
_DRIVE_ID = re.compile(r"[a-z][a-z0-9_-]{1,31}\Z", re.ASCII)
_FIELD = re.compile(r"[a-z][a-z0-9_]{0,63}\Z", re.ASCII)
_ENTRY = re.compile(r"adapter:([A-Za-z][A-Za-z0-9_]{0,63})\Z", re.ASCII)
_VERSION = re.compile(r"(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}\Z", re.ASCII)
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z", re.ASCII)
_BUILTIN_SHARE_HOSTS = tuple(host for entry in BUILTINS.values() for host in entry.hosts)
_REQUIRED_MANIFEST = frozenset((
    "schema", "api_version", "id", "name", "version", "share_hosts",
    "api_hosts", "share_prefix", "entry", "fields", "capabilities",
))
_RESERVED_FIELDS = COMMON_KEYS | {"schema", "revision", "values", "clear_secrets"}
_CREDENTIALS = frozenset(("cookie", "password", "access_token", "refresh_token", "api_key", "token"))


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
            or value != value.strip() or not value.isprintable()):
        _invalid()
    return value


def _hostname(value):
    value = _text(value, 253)
    if value != value.lower() or "." not in value or value.rsplit(".", 1)[1].isdigit() or not all(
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


def validate_manifest(document):
    if (type(document) is not dict or not _REQUIRED_MANIFEST <= document.keys()
            or document.keys() - _REQUIRED_MANIFEST - {"pansou_type"}
            or type(document.get("schema")) is not int or document["schema"] != 1
            or type(document.get("api_version")) is not int or document["api_version"] != 1):
        _invalid()
    ident = _text(document["id"], 32)
    if not _DRIVE_ID.fullmatch(ident) or ident in BUILTINS:
        _invalid()
    _text(document["name"], 96)
    if not _VERSION.fullmatch(_text(document["version"], 32)):
        _invalid()
    _hosts(document["share_hosts"])
    _hosts(document["api_hosts"])
    if document["share_prefix"] not in ("/s/", "/t/"):
        _invalid()
    entry = _ENTRY.fullmatch(_text(document["entry"], 80))
    if not entry or keyword.iskeyword(entry[1]):
        _invalid()
    capabilities = document["capabilities"]
    if (type(capabilities) is not list or not 1 <= len(capabilities) <= len(CAPABILITIES)
            or any(type(item) is not str or item not in CAPABILITIES for item in capabilities)
            or len(set(capabilities)) != len(capabilities)):
        _invalid()
    fields = document["fields"]
    if type(fields) is not dict or len(fields) > _MAX_FIELDS:
        _invalid()
    for key, field in fields.items():
        if (type(key) is not str or not _FIELD.fullmatch(key) or key in _RESERVED_FIELDS
                or type(field) is not dict or field.keys() != {"label", "secret", "help"}
                or type(field["secret"]) is not bool or key in _CREDENTIALS and not field["secret"]):
            _invalid()
        _text(field["label"], 96)
        _text(field["help"], 512, empty=True)
    if "pansou_type" in document:
        if not _DRIVE_ID.fullmatch(_text(document["pansou_type"], 32)):
            _invalid()
    return document
