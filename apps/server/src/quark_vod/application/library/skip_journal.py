"""Durable Intro Skipper submissions. Caller holds work lock, then rules lock."""

from contextlib import contextmanager
import os
import re

from quark_vod.application.library.workbench_library import WorkbenchError
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.storage import private

_RULES = "workbench-skip-rules.json"
_INTENT = re.compile(r"workbench-skip-intent-([0-9a-f]{32})\.json")
_LIMIT = 1024**2


@contextmanager
def _store(*, write=False):
    try:
        with private.directory(config.DATA_DIR, create=write) as directory:
            yield directory
    except OSError:
        raise WorkbenchError("workbench_skip_intent_unavailable", 409) from None


def _name(key):
    name = f"workbench-skip-intent-{key}.json"
    if not _INTENT.fullmatch(name):
        raise WorkbenchError("workbench_invalid_work")
    return name


def pending(key):
    with _store() as directory:
        return directory is not None and private.exists(directory, _name(key))


def _valid_rule(scope, parameters):
    if (
        not isinstance(scope, dict)
        or set(scope) - {"work_key", "season", "episode"}
        or not isinstance(scope.get("work_key"), str)
        or not re.fullmatch("[0-9a-f]{32}", scope["work_key"])
        or any(type(scope[n]) is not int for n in scope if n != "work_key")
        or not isinstance(parameters, dict)
        or not private.revision_valid(parameters.get("revision"))
    ):
        return False
    if set(parameters) == {"revision", "mal_id"}:
        return type(parameters["mal_id"]) is int and 1 <= parameters["mal_id"] <= 10000000
    times = {"intro_start", "intro_end", "outro_duration"}
    return (
        set(parameters) == times | {"revision"}
        and all(type(parameters[k]) in (float, int) and 0 <= parameters[k] <= 3600 for k in times)
        and parameters["intro_end"] >= parameters["intro_start"]
    )


def _rules(directory):
    if directory is None:
        return {"revision": 0, "rules": []}
    try:
        value = private.read_json(directory, _RULES, _LIMIT)
    except private.StateError:
        raise WorkbenchError("workbench_skip_rules_unavailable", 409) from None
    if value is None:
        return {"revision": 0, "rules": []}
    if (
        set(value) != {"revision", "rules"}
        or not private.revision_valid(value["revision"])
        or not isinstance(value["rules"], list)
        or any(
            not isinstance(row, dict)
            or set(row) != {"scope", "parameters"}
            or not _valid_rule(row["scope"], row["parameters"])
            for row in value["rules"]
        )
    ):
        raise WorkbenchError("workbench_skip_rules_unavailable", 409)
    return value


def rules():
    with _store() as directory:
        return _rules(directory)


def _check(value, key):
    invalid = WorkbenchError("workbench_skip_intent_unavailable", 409)
    if (
        not value
        or value.get("work_key") != key
        or value.get("status") not in ("unknown", "submitting")
        or not _valid_rule(value.get("scope"), value.get("parameters"))
        or value["scope"]["work_key"] != key
        or not private.revision_valid(value.get("revision"))
        or value["revision"] != value["parameters"]["revision"]
        or not isinstance(value.get("items"), list)
        or not value["items"]
        or type(value.get("completed", 0)) is not int
        or not 0 <= value.get("completed", 0) <= len(value["items"])
    ):
        raise invalid
    for item in value["items"]:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("id"), str)
            or not 1 <= len(item["id"]) <= 128
            or not {"intro", "outro"} <= item.keys()
        ):
            raise invalid
        for part in ("intro", "outro"):
            span = item[part]
            if span is not None and (
                not isinstance(span, list)
                or len(span) != 2
                or not all(type(t) in (int, float) and 0 <= t < 2**53 for t in span)
                or span[0] >= span[1]
            ):
                raise invalid
    return value


def _read(directory, key):
    if directory is None:
        raise WorkbenchError("workbench_skip_intent_unavailable", 409)
    return _check(private.read_json(directory, _name(key), _LIMIT), key)


def status():
    result = []
    with _store() as directory:
        if directory is None:
            return []
        for name in sorted(os.listdir(directory)):
            match = _INTENT.fullmatch(name)
            if not match:
                continue
            value = _read(directory, match[1])
            result.append(
                {k: value[k] for k in ("status", "work_key", "revision", "completed") if k in value}
            )
            if len(result) == 256:
                break
    return result


def read(key, revision):
    with _store() as directory:
        if _rules(directory)["revision"] != revision:
            raise WorkbenchError("workbench_revision_conflict", 409)
        return _read(directory, key)


def start(scope, parameters, snapshot):
    key = scope["work_key"]
    value = _check(
        {
            "status": "submitting",
            "work_key": key,
            "revision": snapshot["revision"],
            "scope": scope,
            "parameters": parameters,
            "items": snapshot["items"],
        },
        key,
    )
    with _store(write=True) as directory:
        if _rules(directory)["revision"] != value["revision"] or not private.revision_valid(
            value["revision"] + 1
        ):
            raise WorkbenchError("workbench_revision_conflict", 409)
        private.write_json(directory, _name(key), value, _LIMIT, create_only=True)
    return value


def uncertain(value, completed):
    key = value["work_key"]
    with _store() as directory:
        if _read(directory, key) != value:
            raise WorkbenchError("workbench_revision_conflict", 409)
        private.write_json(
            directory, _name(key), {**value, "status": "unknown", "completed": completed}, _LIMIT
        )


def confirm(value, revision):
    """Publish rules first. A lost reply after publication can only clear a matching receipt."""
    key, scope = value["work_key"], value["scope"]
    entry = {"scope": scope, "parameters": value["parameters"]}
    with _store() as directory:
        current = _rules(directory)
        if current["revision"] != revision or _read(directory, key) != value:
            raise WorkbenchError("workbench_revision_conflict", 409)
        previous = [r for r in current["rules"] if r["scope"] == scope]
        if previous != [entry]:
            if not private.revision_valid(revision + 1) or any(
                r["parameters"]["revision"] >= value["revision"] for r in previous
            ):
                raise WorkbenchError("workbench_revision_conflict", 409)
            current["rules"] = [r for r in current["rules"] if r["scope"] != scope] + [entry]
            current["revision"] += 1
            private.write_json(directory, _RULES, current, _LIMIT)
        private.remove(directory, _name(key))
        return current["revision"]
