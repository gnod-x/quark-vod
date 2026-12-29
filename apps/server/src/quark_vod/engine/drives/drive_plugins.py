"""Discovery and administrator commands for the cross-process drive runtime."""

import re
import secrets
from contextlib import contextmanager

from quark_vod.domain.shares import BUILTINS, CAPABILITIES
from quark_vod.engine.drives import drive_plugin_bundle
from quark_vod.infrastructure.drives import runtime
from quark_vod.infrastructure.drives.runtime import DrivePluginError


def public_view():
    revision, records = runtime.status()
    plugins = []
    for ident, item, busy in records:
        manifest = item.get("manifest", {})
        plugins.append({
            "id": ident, "name": BUILTINS[ident].name if ident in BUILTINS else manifest["name"],
            "version": manifest.get("version"),
            "origin": "builtin" if ident in BUILTINS else "plugin",
            "state": item["state"], "busy": busy,
            "capabilities": manifest.get("capabilities", list(CAPABILITIES)),
        })
    return {"revision": revision, "plugins": plugins, **drive_plugin_bundle.scan()}


def _overlap(left, right):
    return left == right or left.endswith("." + right) or right.endswith("." + left)


def _check_manifest(plugins, candidate):
    manifest = candidate["manifest"]
    for ident, other in plugins.items():
        if ident != manifest["id"] and ident not in BUILTINS and any(
                _overlap(a, b) for a in other["manifest"]["share_hosts"]
                for b in manifest["share_hosts"]):
            raise DrivePluginError("分享域名与已登记驱动重叠")


def update(ident, payload):
    if (type(ident) is not str or not re.fullmatch(r"[a-z][a-z0-9_-]{1,31}", ident) or type(payload) is not dict
            or set(payload) - {"revision", "action", "bundle", "digest"}
            or payload.get("action") not in ("load", "drain", "unload", "resume")):
        raise DrivePluginError()

    payload = dict(payload)
    action = payload["action"]

    def transition(old, plugins, busy):
        if action == "load":
            if old and old["state"] != "unloaded":
                raise DrivePluginError("请先停止接单并卸载当前版本", 409)
            if busy():
                raise DrivePluginError("仍有网盘操作执行中", 409)
            item = {"state": "active", "generation": secrets.token_hex(16)}
            if ident not in BUILTINS:
                candidate = drive_plugin_bundle.read_bundle(payload.get("bundle"))
                if candidate["manifest"]["id"] != ident or candidate["digest"] != payload.get("digest"):
                    raise DrivePluginError("候选驱动已变化，请重新发现", 409)
                _check_manifest(plugins, candidate)
                if old and candidate["manifest"] != old["manifest"] and any(
                        candidate["manifest"][key] != old["manifest"][key]
                        for key in ("share_hosts", "api_hosts", "share_prefix", "fields")):
                    raise DrivePluginError("新版本改变了账号或分享协议，请使用新的驱动 ID")
                item.update(candidate)
            elif set(payload) & {"bundle", "digest"}:
                raise DrivePluginError()
        else:
            if old is None:
                raise DrivePluginError("驱动尚未加载", 409)
            if set(payload) & {"bundle", "digest"}:
                raise DrivePluginError()
            item = dict(old)
            if action == "drain":
                if old["state"] == "unloaded":
                    raise DrivePluginError("驱动已经卸载", 409)
                item["state"] = "draining"
            elif action == "unload":
                if old["state"] == "active" or busy():
                    raise DrivePluginError("请先停止接单并等待操作完成", 409)
                item["state"] = "unloaded"
            elif action == "resume":
                if old["state"] != "draining":
                    raise DrivePluginError("只有停止接单中的驱动可恢复", 409)
                item["state"] = "active"
        return item

    @contextmanager
    def stage(item):
        generation = item["generation"]
        if action in ("load", "resume"):
            candidate = {key: item[key] for key in ("bundle", "manifest", "digest")}
            drive_plugin_bundle.load_class(candidate, generation=generation)
        try:
            yield
        except BaseException:
            if action == "load":
                drive_plugin_bundle.forget(ident, generation=generation)
            raise
        if action == "unload":
            drive_plugin_bundle.forget(ident)

    runtime.commit(ident, payload.get("revision"), transition, stage=None if ident in BUILTINS else stage)
    return public_view()
