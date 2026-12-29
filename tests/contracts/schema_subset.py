"""Offline Draft 2020-12 subset for the v1 documents. No package or network access."""

import math
import re
from urllib.parse import unquote, urldefrag, urljoin


_MAPS = ("properties", "$defs")
_SINGLE = ("items", "additionalProperties", "not", "if", "then", "else")
_GROUPS = ("oneOf", "anyOf", "allOf")
_KEYWORDS = {
    "$schema", "$id", "$ref", "title", "description", "type", "const", "enum",
    "required", "dependentRequired", "minLength", "maxLength", "pattern", "minimum",
    "maximum", "exclusiveMinimum", "exclusiveMaximum", "minItems", "maxItems",
    "uniqueItems", *_MAPS, *_SINGLE, *_GROUPS,
}


def _key(value):
    """JSON equality, including objects in uniqueItems and booleans distinct from 0/1."""
    if isinstance(value, dict):
        return ("object", frozenset((k, _key(v)) for k, v in value.items()))
    if isinstance(value, list):
        return ("array", tuple(map(_key, value)))
    if isinstance(value, bool):
        return ("boolean", value)
    return value


class SchemaSubset:
    """References use the containing document as their base, including inside $defs."""

    def __init__(self, documents, base, schema):
        self.documents = documents
        self.base = base
        self.schema = schema
        self._check_schema(schema)

    def _resolve(self, base, ref):
        uri, fragment = urldefrag(urljoin(base, ref))
        if uri not in self.documents:
            raise ValueError(f"unregistered schema URI {uri}")
        target = self.documents[uri]
        if fragment:
            pointer = unquote(fragment)
            if not pointer.startswith("/"):
                raise ValueError(f"unsupported schema fragment {fragment}")
            for part in pointer[1:].split("/"):
                part = part.replace("~1", "/").replace("~0", "~")
                target = target[int(part) if isinstance(target, list) else part]
        return uri, target

    def _check_schema(self, schema):
        """Check coverage even for unused definitions and unreachable branches."""
        if isinstance(schema, bool):
            return
        if not isinstance(schema, dict) or schema.keys() - _KEYWORDS:
            raise ValueError(f"unsupported v1 schema {schema!r}")
        if "$ref" in schema:
            self._resolve(self.base, schema["$ref"])
        if "pattern" in schema:
            re.compile(schema["pattern"])
        for name in _MAPS:
            for child in schema.get(name, {}).values():
                self._check_schema(child)
        for name in _SINGLE:
            if name in schema:
                self._check_schema(schema[name])
        for name in _GROUPS:
            for child in schema.get(name, ()):
                self._check_schema(child)

    def is_valid(self, value):
        return self._valid(self.base, self.schema, value)

    def _valid(self, base, schema, value):
        if isinstance(schema, bool):
            return schema
        if "$ref" in schema and not self._valid(*self._resolve(base, schema["$ref"]), value):
            return False
        number = type(value) is int or (type(value) is float and math.isfinite(value))
        if "type" in schema:
            matches = {
                "null": value is None, "boolean": type(value) is bool,
                "number": number, "integer": number and (type(value) is int or value.is_integer()),
                "string": isinstance(value, str), "array": isinstance(value, list),
                "object": isinstance(value, dict),
            }
            kinds = schema["type"]
            if not any(matches[k] for k in ([kinds] if isinstance(kinds, str) else kinds)):
                return False
        if "const" in schema and _key(value) != _key(schema["const"]):
            return False
        if "enum" in schema and _key(value) not in map(_key, schema["enum"]):
            return False
        if number:
            if not schema.get("minimum", -math.inf) <= value <= schema.get("maximum", math.inf):
                return False
            if not schema.get("exclusiveMinimum", -math.inf) < value < schema.get("exclusiveMaximum", math.inf):
                return False
        if isinstance(value, str):
            if not schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", math.inf):
                return False
            if "pattern" in schema and not re.search(schema["pattern"], value):
                return False
        if isinstance(value, list):
            if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", math.inf):
                return False
            if schema.get("uniqueItems") and len(set(map(_key, value))) != len(value):
                return False
            if "items" in schema and not all(self._valid(base, schema["items"], v) for v in value):
                return False
        if isinstance(value, dict):
            if not set(schema.get("required", ())) <= value.keys():
                return False
            for key, required in schema.get("dependentRequired", {}).items():
                if key in value and not set(required) <= value.keys():
                    return False
            properties = schema.get("properties", {})
            extra = schema.get("additionalProperties", True)
            if not all(self._valid(base, properties.get(k, extra), v) for k, v in value.items()):
                return False

        def valid(child):
            return self._valid(base, child, value)

        if "not" in schema and valid(schema["not"]):
            return False
        if "if" in schema and not valid(schema.get("then" if valid(schema["if"]) else "else", True)):
            return False
        return (all(map(valid, schema.get("allOf", ())))
                and ("anyOf" not in schema or any(map(valid, schema["anyOf"])))
                and ("oneOf" not in schema or sum(map(valid, schema["oneOf"])) == 1))
