"""源码内审核的 Spider DSL 规则注册表。

规则正文只允许由 Python 源码随版本发布。运行时搜索配置没有读取规则文件、
动态注册或远程加载入口；新增站点规则前应先提交 fixture 与对应测试。
"""
from dataclasses import dataclass
import hashlib
import json
from types import MappingProxyType
import re

from .spider_dsl import RuleError, validate_rule


_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
_ADAPTERS = frozenset({"dsl_html", "cms_json", "cms_xml", "panwebshare"})
_MAX_RULES = 128
_MAX_RULE_BYTES = 32 * 1024


class RegistryError(ValueError):
    """静态 Spider 规则清单无效或引用未审核规则。"""


@dataclass(frozen=True)
class RuleRef:
    name: str
    version: int
    adapter: str
    sha256: str
    fixture_only: bool = False


class StaticRuleRegistry:
    """Validate and freeze rules supplied by trusted source code only."""

    def __init__(self, definitions=()):
        if not isinstance(definitions, (list, tuple)) or len(definitions) > _MAX_RULES:
            raise RegistryError("invalid static rule registry")
        entries = {}
        for definition in definitions:
            ref, payload = _audit_definition(definition)
            key = (ref.name, ref.version)
            if key in entries:
                raise RegistryError("duplicate static rule")
            entries[key] = (ref, payload)
        self._entries = MappingProxyType(entries)

    def names(self):
        return tuple(sorted({name for name, _ in self._entries}))

    def references(self):
        return tuple(self._entries[key][0] for key in sorted(self._entries))

    def resolve(self, name, version, *, adapter=None):
        if (not isinstance(name, str) or not _NAME.fullmatch(name) or
                isinstance(version, bool) or not isinstance(version, int) or version < 1):
            raise RegistryError("invalid static rule reference")
        entry = self._entries.get((name, version))
        if entry is None:
            raise RegistryError("unknown static rule")
        ref, payload = entry
        if adapter is not None and adapter != ref.adapter:
            raise RegistryError("static rule adapter mismatch")
        return ref, json.loads(payload.decode("utf-8"))


def _audit_definition(definition):
    if (not isinstance(definition, dict) or
            set(definition) not in (
                {"name", "version", "adapter", "rule"},
                {"name", "version", "adapter", "rule", "fixture_only"},
            )):
        raise RegistryError("invalid static rule definition")
    name = definition["name"]
    version = definition["version"]
    adapter = definition["adapter"]
    fixture_only = definition.get("fixture_only", False)
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise RegistryError("invalid static rule name")
    if isinstance(version, bool) or not isinstance(version, int) or not 1 <= version <= 9999:
        raise RegistryError("invalid static rule version")
    if not isinstance(adapter, str) or adapter not in _ADAPTERS:
        raise RegistryError("unsupported static rule adapter")
    if not isinstance(fixture_only, bool):
        raise RegistryError("invalid static rule scope")
    try:
        field_kind = "html" if adapter in {"dsl_html", "panwebshare"} else adapter.split("_", 1)[1]
        rule = validate_rule(definition["rule"],
                             path_kind="xml" if adapter == "cms_xml" else "json",
                             field_kind=field_kind)
        if rule["name"] != name:
            raise RegistryError("static rule name mismatch")
        _audit_adapter_shape(adapter, rule)
        payload = json.dumps(rule, sort_keys=True, ensure_ascii=False,
                             separators=(",", ":")).encode("utf-8")
    except RuleError as exc:
        raise RegistryError("static rule failed DSL audit") from exc
    if len(payload) > _MAX_RULE_BYTES:
        raise RegistryError("static rule too large")
    ref = RuleRef(name=name, version=version, adapter=adapter,
                  sha256=hashlib.sha256(payload).hexdigest(),
                  fixture_only=fixture_only)
    return ref, payload


def _audit_adapter_shape(adapter, rule):
    """Require selector/path types appropriate for the named parser family."""
    search = rule["search"]
    detail = rule["detail"]
    if (not _request_uses(search, "keyword") or not _request_uses(search, "page") or
            not _request_uses(detail, "id")):
        raise RegistryError("Spider request templates must use their fixed inputs")
    if adapter in {"dsl_html", "panwebshare"}:
        search_fields = search.get("fields", {})
        detail_fields = detail.get("fields", {})
        if (not isinstance(search.get("selector"), str) or
                not isinstance(detail.get("selector"), str) or
                "path" in search or "path" in detail or
                not {"vod_id", "vod_name"} <= set(search_fields) or
                not {"vod_id", "vod_play_url"} <= set(detail_fields) or
                "next_selector" in detail):
            raise RegistryError("HTML rules need search and detail selectors")
        return
    search_fields = search.get("fields", {})
    detail_fields = detail.get("fields", {})
    if (not isinstance(search.get("path"), str) or
            not isinstance(detail.get("path"), str) or
            not {"vod_id", "vod_name"} <= set(search_fields) or
            not {"vod_id", "vod_play_url"} <= set(detail_fields)):
        raise RegistryError("document rules need paths, templates and VOD fields")
    # validate_rule already parses the paths using the adapter's format.


def _request_uses(section, variable):
    marker = "{" + variable + "}"
    if marker in section.get("url_template", ""):
        return True
    return any(
        isinstance(value, str) and marker in value
        for value in section.get("body", {}).values()
    )


def audit_registry(definitions):
    """Build a validated snapshot for source-controlled rule declarations.

    This function is intended for module-level code declarations and tests.
    It is not exposed through an API, search-node JSON, or a file loader.
    """
    return StaticRuleRegistry(definitions)


# Rules are imported from a source-controlled declaration only after their
# reviewed fixture is committed. The fixture rule is intentionally useful for
# deterministic runtime checks; it does not imply that a live site is enabled.
from .spider_rules import STATIC_RULE_DEFINITIONS

REGISTRY = StaticRuleRegistry(STATIC_RULE_DEFINITIONS)


def rule_names():
    return REGISTRY.names()


def get_rule(name, version, *, adapter=None):
    return REGISTRY.resolve(name, version, adapter=adapter)
