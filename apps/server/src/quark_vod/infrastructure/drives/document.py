"""Shared format for normal admission and offline lock repair. No plugin code is loaded."""

import re

from quark_vod.domain.shares import BUILTINS
from quark_vod.domain.transfer_errors import TransferNotReady
from quark_vod.infrastructure.config.drive_accounts import COMMON
from quark_vod.infrastructure.drives.manifest import PluginBundleError, validate_manifest
from quark_vod.infrastructure.storage import private

SCHEMA = 2
CONTROL = "__control__"
MAX_BYTES = 256 * 1024
MAX_DRIVES = 69
_ID = re.compile(r"[a-z][a-z0-9_-]{1,31}\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_GENERATION = re.compile(r"[0-9a-f]{32}\Z")
_BUNDLE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")


class DrivePluginError(TransferNotReady):
    code = "drive_plugin_invalid"

    def __init__(self, message="驱动接入状态无法确认", status=400):
        super().__init__(message)
        self.status = status


def parse_document(raw, *, offline=False):
    """Check the persistent shape. Only stopped-writer repair accepts the legacy schema."""
    doc = private.parse_json(raw, limit=MAX_BYTES)
    schema = doc.get("schema")
    expected_keys = {"schema", "revision", "plugins"}
    if type(schema) is not int or schema not in ((1, SCHEMA) if offline else (SCHEMA,)):
        raise DrivePluginError(status=503)
    if schema == SCHEMA:
        expected_keys.add("gates")
    if (set(doc) != expected_keys or not private.revision_valid(doc.get("revision"))
            or type(doc.get("plugins")) is not dict or len(doc["plugins"]) > MAX_DRIVES):
        raise DrivePluginError(status=503)
    claimed = {}
    for ident, item in doc["plugins"].items():
        if (not _ID.fullmatch(ident) or type(item) is not dict
                or item.get("state") not in ("active", "draining", "unloaded")
                or type(item.get("generation")) is not str
                or not _GENERATION.fullmatch(item["generation"])):
            raise DrivePluginError(status=503)
        fields = {"state", "generation"}
        if ident not in BUILTINS:
            fields.update(("manifest", "bundle", "digest"))
            if (type(item.get("manifest")) is not dict
                    or item["manifest"].get("id") != ident
                    or type(item.get("digest")) is not str
                    or not _SHA256.fullmatch(item["digest"])
                    or type(item.get("bundle")) is not str
                    or not _BUNDLE.fullmatch(item["bundle"])):
                raise DrivePluginError(status=503)
            try:
                manifest = validate_manifest(item["manifest"])
                if COMMON.keys() & manifest["fields"].keys():
                    raise DrivePluginError(status=503)
                for host in manifest["share_hosts"]:
                    claimed.setdefault(host, set()).add(ident)
            except PluginBundleError:
                raise DrivePluginError(status=503) from None
        if set(item) != fields:
            raise DrivePluginError(status=503)
    # A descendant may only belong to the same plugin as its ancestor.
    for host, owners in claimed.items():
        labels = host.split(".")
        if len(owners) != 1 or any(claimed.get(".".join(labels[i:]), owners) != owners
                                   for i in range(1, len(labels))):
            raise DrivePluginError(status=503)
    if schema == SCHEMA:
        gates = doc["gates"]
        if (type(gates) is not dict or len(gates) > MAX_DRIVES + len(BUILTINS) + 1
                or CONTROL not in gates or not set(doc["plugins"]) <= gates.keys()):
            raise DrivePluginError(status=503)
        for ident, identity in gates.items():
            if (ident != CONTROL and ident not in BUILTINS
                    and ident not in doc["plugins"]
                    or type(identity) is not list or len(identity) != 2
                    or any(type(part) is not int or part < 0 for part in identity)
                    or identity[1] == 0):
                raise DrivePluginError(status=503)
    return doc
