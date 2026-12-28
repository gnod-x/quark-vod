"""Resolve one provider catalogue per account operation and enforce drive policy."""

import hashlib

from quark_vod.engine.drives.providers import quark_accounts
from quark_vod.infrastructure.drives import runtime
from quark_vod.infrastructure.config import config, drive_accounts
from quark_vod.infrastructure.config.drive_accounts import DriveSettingsError


def providers():
    try:
        return {**drive_accounts.PROVIDERS, **runtime.configured_providers()}
    except runtime.DrivePluginError:
        raise DriveSettingsError("网盘驱动状态无法安全读取", status=503) from None


def _effective_all(doc, catalogue):
    # Read plugin declarations once per evaluation, rather than reopening the
    # runtime tree for every field in every account. Execution still rereads
    # current configuration and lifecycle state on each admission.
    values = {
        drive_id: drive_accounts.validate_item(
            drive_id,
            {**drive_accounts.defaults(drive_id, catalogue=catalogue), **doc["drives"].get(drive_id, {})},
            catalogue=catalogue,
        )
        for drive_id in catalogue
    }
    roots = [(config.QUARK_VOD_ROOT, "quark"), (config.QUARK_PLAY_ROOT, "quark")]
    for ident, item in values.items():
        if item["enabled"]:
            for root in (item["write_root"], item["play_root"]):
                if any(
                    owner != ident
                    and (root == other or root.startswith(other + "/") or other.startswith(root + "/"))
                    for other, owner in roots
                ):
                    raise DriveSettingsError("网盘点播路径存在重叠")
                roots.append((root, ident))
    return values


def effective(drive_id, *, catalogue=None):
    if catalogue is None:
        catalogue = providers()
    drive_accounts.fields_for(drive_id, catalogue=catalogue)
    return _effective_all(drive_accounts.read(catalogue), catalogue)[drive_id]


def search_scope():
    """Hash one account snapshot. Never mix revisions or include write-only fields."""
    catalogue = providers()
    try:
        accounts = _effective_all(drive_accounts.read(catalogue), catalogue)
    except DriveSettingsError:
        scopes = [(ident, "unavailable") for ident in catalogue]
    else:
        keys = ("account_id", "drive_id", "root_id", "write_mount", "write_root", "play_mount", "play_root")
        scopes = [
            (ident, bool(item.get("enabled")), *(str(item.get(key) or "") for key in keys))
            for ident, item in accounts.items()
        ]
    return hashlib.sha256(repr(scopes).encode()).hexdigest()


def public_view():
    catalogue = providers()
    doc = drive_accounts.read(catalogue)
    return _public(doc["revision"], catalogue, _effective_all(doc, catalogue))


def _public(revision, catalogue, effective_values):
    result = []
    for drive_id, provider in catalogue.items():
        item = effective_values[drive_id]
        fields = drive_accounts.fields_for(drive_id, catalogue=catalogue)
        result.append(
            {
                "id": drive_id,
                "name": provider["name"],
                "enabled": item["enabled"],
                "values": {key: value for key, value in item.items() if key in fields and not fields[key][1]},
                "secrets": {key: bool(item.get(key)) for key in fields if fields[key][1]},
                "fields": [
                    {"key": key, "label": value[0], "secret": value[1], "help": value[2]}
                    for key, value in fields.items()
                ],
            }
        )
    return {"revision": revision, "drives": result}


def update(drive_id, payload):
    catalogue = providers()
    fields = drive_accounts.fields_for(drive_id, catalogue=catalogue)
    if type(payload) is not dict or set(payload) - {"revision", "values", "clear_secrets", "enabled"}:
        raise DriveSettingsError()
    values = payload.get("values", {})
    cleared = payload.get("clear_secrets", [])
    if (
        type(values) is not dict
        or set(values) - fields.keys()
        or type(cleared) is not list
        or any(not isinstance(key, str) or key not in fields or not fields[key][1] for key in cleared)
        or any(key in values and values[key] for key in cleared)
    ):
        raise DriveSettingsError()
    with drive_accounts.edit(catalogue) as (directory, doc):
        if type(payload.get("revision")) is not int or payload["revision"] != doc["revision"]:
            raise DriveSettingsError("配置已变化，请重新读取后合并", status=409)
        merged = {**drive_accounts.defaults(drive_id, catalogue=catalogue), **doc["drives"].get(drive_id, {})}
        for key, value in values.items():
            if fields[key][1] and value == "":
                continue
            merged[key] = value
        for key in cleared:
            merged[key] = ""
        if "enabled" in payload:
            merged["enabled"] = payload["enabled"]
        cleaned = drive_accounts.validate_item(drive_id, merged, catalogue=catalogue)
        doc["drives"][drive_id] = cleaned
        accounts = _effective_all(doc, catalogue)
        doc["revision"] += 1
        drive_accounts.commit(directory, doc)
    return _public(doc["revision"], catalogue, accounts)


def rotate_secret(drive_id, key, old, new):
    """CAS rotate an existing credential; never replace a user's newer value.

    Provider token renewal does not change the public settings revision. All
    updates reread secrets under the same lock, so old UI drafts with blank
    secret fields preserve the newest value. Environment secrets are read-only.
    """
    catalogue = providers()
    fields = drive_accounts.fields_for(drive_id, catalogue=catalogue)
    if (
        key not in fields
        or not fields[key][1]
        or not isinstance(old, str)
        or not isinstance(new, str)
        or not new
        or len(new) > 32768
        or any(ord(char) < 32 or ord(char) == 127 for char in new)
    ):
        raise DriveSettingsError()
    if old == new:
        return False
    # Read-only environments must not create a configuration file.
    if not drive_accounts.read(catalogue)["drives"].get(drive_id, {}).get(key):
        return False
    with drive_accounts.edit(catalogue) as (directory, doc):
        item = doc["drives"].get(drive_id, {})
        if item.get(key) != old:
            return False
        item[key] = new
        drive_accounts.commit(directory, doc)
        return True


def account_key(drive_id):
    if drive_id == "quark":
        original = config.get_quark_cookie()
        cookie = quark_accounts.pool.main(original)
        return quark_accounts.account_scope(cookie, original)
    catalogue = providers()
    account = effective(drive_id, catalogue=catalogue).get("account_id", "") if drive_id in catalogue else ""
    return hashlib.sha256(repr((drive_id, account, runtime.fingerprint(drive_id))).encode()).hexdigest()
