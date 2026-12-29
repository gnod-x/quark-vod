"""Offline v1 corpus shared by the Python suite and the real SDK wire test."""

from functools import cache
from inspect import signature
import json
import os
from pathlib import Path

from pydantic import TypeAdapter, ValidationError

from quark_vod.api.client import contracts_v1 as v1
from schema_subset import SchemaSubset

try:
    from jsonschema import Draft202012Validator
except ModuleNotFoundError as exc:
    if exc.name != "jsonschema":
        raise
    if os.getenv("CI"):
        raise RuntimeError("CI requires jsonschema. Install 'apps/server[test]' before testing.") from exc
    Draft202012Validator = None

CONTRACTS = Path(__file__).resolve().parents[2] / "contracts"
SCHEMAS = {
    path.name: json.loads(path.read_text(encoding="utf-8"))
    for path in sorted((CONTRACTS / "schemas/v1").glob("*.schema.json"))
}
DOCUMENTS = {
    doc.get("$id", "https://quark-vod.invalid/schemas/v1/" + file): doc
    for file, doc in SCHEMAS.items()
}
SELECTION = {
    "capabilities": "EngineCapabilities",
    "page": "ChoicePage",
    "intent": "PlaybackIntent",
    "ready": "PlaybackJob",
    "session": "PlaybackSession",
}


def cases():
    for path in sorted((CONTRACTS / "fixtures/v1").glob("*.json")):
        groups = json.loads(path.read_text(encoding="utf-8"))
        if path.name == "selection.json":
            for field, name in SELECTION.items():
                yield f"{path.name}/{field}", name, groups[field], "legacy-compat"
            continue
        for group, models in groups.items():
            if group not in {"valid", "legacy-compat", "invalid"} or not models:
                raise ValueError(f"unknown or empty group {path.name}/{group}")
            for name, rows in models.items():
                if not rows or not isinstance(rows, list):
                    raise ValueError(f"empty cases for {name}")
                for index, value in enumerate(rows):
                    yield f"{path.name}/{group}/{name}/{index}", name, value, group


if Draft202012Validator is not None:
    if "registry" in signature(Draft202012Validator).parameters:
        from referencing import Registry, Resource

        # The default Registry has no retrieval callback, even for HTTP(S) IDs.
        _registry = Registry().with_resources(
            (uri, Resource.from_contents(doc)) for uri, doc in DOCUMENTS.items()
        )
    else:
        # jsonschema 4.10–4.17 predates the registry argument.
        from jsonschema import RefResolver

        class _LocalResolver(RefResolver):
            def resolve_remote(self, uri):
                raise ValueError(f"unregistered schema URI {uri}")

        _registry = None


@cache
def _entry(name):
    [(uri, schema)] = [
        (uri, doc if doc["title"] == name else doc["$defs"][name])
        for uri, doc in DOCUMENTS.items() if doc["title"] == name or name in doc.get("$defs", {})
    ]
    return uri, schema


@cache
def subset_for(name):
    return SchemaSubset(DOCUMENTS, *_entry(name))


@cache
def schema_for(name):
    if Draft202012Validator is None:
        return subset_for(name)
    base, schema = _entry(name)
    document = DOCUMENTS[base]
    if _registry is None:
        resolver = _LocalResolver.from_schema(document, store=DOCUMENTS)
        return Draft202012Validator(schema, resolver=resolver)
    # Enter through the root resource so nested local refs retain the file's base URI.
    uri = base if document is schema else f"{base}#/$defs/{name}"
    return Draft202012Validator({"$ref": uri}, registry=_registry)


@cache
def adapter(name):
    return TypeAdapter(getattr(v1, name))


def verdict(name, value):
    """Both independent checks must agree, including on the serialized Python DTO."""
    accepted = schema_for(name).is_valid(value)
    try:
        model = adapter(name).validate_python(value)
    except ValidationError:
        if accepted:
            raise AssertionError(f"{name}: schema accepted, Python rejected") from None
        return False
    if not accepted:
        raise AssertionError(f"{name}: Python accepted, schema rejected")
    encoded = model.model_dump(mode="json")
    if encoded != value or not schema_for(name).is_valid(encoded):
        raise AssertionError(f"{name}: fields changed in Python round trip")
    return True
