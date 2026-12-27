"""Frozen identity previews, application, revocation and model suggestions."""

import secrets

from quark_vod.infrastructure.database import db
from quark_vod.engine.quality import share_profile
from quark_vod.engine.transfer.transfer import TransferService

from .sources import (
    _batch_pool,
    _batch_slots,
    _selected,
    _share_service,
    _source_context,
)
from .state import (
    _identity_options,
    _identity_previews,
    _identity_tasks,
    _lock,
    _recall,
    _remember,
)


def _suggestion_key(scope, inventory, context):
    from quark_vod.engine.matching.source_identity import fingerprint
    return fingerprint([scope, inventory, context.revision, context.episode,
                        context.episode_title, context.aired])


def _identity_choice(token):
    from quark_vod.engine.matching import source_bindings

    choice = _recall(_identity_options, token)
    if choice is None:
        raise ValueError("身份确认已过期，请重新查包")
    if choice["scope"] != source_bindings.share_scope(choice["selected"]["candidate"].share_url):
        raise source_bindings.BindingConflict("分享访问账号已变化，请重新查包并预览")
    return choice


def preview_source_identity(payload):
    from quark_vod.engine.matching import source_resolution

    choice = _identity_choice(payload["token"])
    selected = choice["selected"]
    task = (
        _recall(_identity_tasks, _suggestion_key(choice["scope"], choice["snapshot"], choice["context"]))
        or {}
    )
    mapping, files, excluded = source_resolution.plan_confirmation(
        TransferService(None),
        choice["profile"]["files"],
        choice["context"],
        choice["directory"],
        single_key=choice["single_key"],
        suggestions=task.get("suggestions"),
    )
    token = secrets.token_urlsafe(18)
    frozen = dict(choice, mapping=mapping)
    _remember(_identity_previews, token, frozen, ttl=300, limit=64)
    item = selected["work"]["item"]
    return {
        "code": 0,
        "preview_token": token,
        "title": item["title"],
        "year": item.get("year", ""),
        "season": choice["context"].season,
        "directory": choice["directory"] or "根目录",
        "files": files,
        "excluded": excluded,
        "expires_in": 300,
        "message": "确认只保存当前分享目录的身份和分集映射，不转存或播放",
    }


def confirm_source_identity(payload):
    from quark_vod.engine.matching import source_bindings
    from quark_vod.engine.matching.source_identity import inventory_fingerprint

    choice = _recall(_identity_previews, payload["token"])
    if choice is None:
        raise ValueError("预览已过期，请重新核对映射")
    selected = choice["selected"]
    if choice["scope"] != source_bindings.share_scope(selected["candidate"].share_url):
        raise source_bindings.BindingConflict("分享访问账号已变化，请重新查包并预览")
    transfer = _share_service(selected["candidate"].share_url)
    profile = share_profile.inspect_share_profile(
        transfer,
        selected["candidate"].share_url,
        title=choice["context"].title,
        season=choice["context"].season,
        force=True,
        timeout=12,
        allow_truncated=False,
    )
    if profile.get("status") != "ok" or profile.get("truncated"):
        raise ValueError("分享目录未能完整重新核验，未保存确认")
    if inventory_fingerprint(profile["files"]) != choice["snapshot"]:
        raise source_bindings.BindingConflict("目录内容已变化，请重新查包并预览")
    if (
        choice["scope"] != source_bindings.share_scope(selected["candidate"].share_url)
        or _source_context(selected["work"]).revision != choice["context"].revision
    ):
        raise source_bindings.BindingConflict("作品资料或分享访问账号已变化，请重新预览")
    # The preview contains exact immutable signatures, no browser-selected path or fid.
    binding_id = source_bindings.confirm(
        selected["candidate"].share_url,
        choice["context"],
        profile["files"],
        choice["directory"],
        choice["mapping"],
        choice["revision"],
    )
    selected.pop("inspection", None)
    selected.pop("selection", None)
    return {
        "code": 0,
        "binding_saved": True,
        "binding_id": binding_id,
        "msg": "已记住当前目录的身份，尚未转存或播放",
    }


def revoke_source_identity(payload):
    from quark_vod.engine.matching import source_bindings

    choice = _identity_choice(payload["token"])
    if not choice["binding_id"]:
        raise ValueError("当前目录没有可撤销的确认")
    source_bindings.revoke(
        choice["selected"]["candidate"].share_url,
        choice["context"],
        choice["binding_id"],
        choice["revision"],
    )
    choice["selected"].pop("inspection", None)
    choice["selected"].pop("selection", None)
    return {"code": 0, "msg": "已撤销目录身份确认，未删除任何媒体"}


def resolve_source_identity(payload):
    from quark_vod.engine.matching import source_bindings, source_resolution
    from quark_vod.engine.matching.source_identity import inventory_fingerprint

    selected = _selected(payload)
    candidate = selected.get("candidate")
    if not candidate:
        raise ValueError("已保存文件无需解析分享")
    profile = share_profile.get_cached_profile(candidate.share_url)
    if not profile or profile.get("status") != "ok" or profile.get("truncated"):
        raise ValueError("请先完整检查包内文件")
    context = _source_context(selected["work"])
    scope = source_bindings.share_scope(candidate.share_url)
    key = _suggestion_key(scope, inventory_fingerprint(profile["files"]), context)
    with _lock:
        current = _recall(_identity_tasks, key)
        if current is not None and current["state"] in ("running", "complete"):
            return {"code": 0, "state": current["state"], "message": current.get("message", "")}
        if not _batch_slots.acquire(blocking=False):
            raise ValueError("解析任务繁忙，请稍后重试")
        task = {"state": "running", "message": "正在解析命名，尚未修改身份映射"}
        _remember(_identity_tasks, key, task, ttl=600, limit=64)

    def run():
        try:
            from quark_vod.engine.matching import source_bindings

            result = source_resolution.contextual_suggestions(
                context, profile["files"], scope=scope, share_title=candidate.name,
                bindings=source_bindings.get_bindings(candidate.share_url, context, profile["files"]),
            )
            with _lock:
                task.update(result)
        except Exception:
            with _lock:
                task.update(state="error", message="智能解析暂不可用，请单独确认文件")
        finally:
            _batch_slots.release()
            db.close()

    try:
        _batch_pool.submit(run)
    except BaseException:
        _batch_slots.release()
        raise
    return {"code": 0, "state": task["state"], "message": task["message"]}


def source_identity_status(payload):
    from quark_vod.engine.matching import source_bindings
    from quark_vod.engine.matching.source_identity import inventory_fingerprint

    selected = _selected(payload)
    candidate = selected.get("candidate")
    profile = share_profile.get_cached_profile(candidate.share_url) if candidate else None
    context = _source_context(selected["work"])
    key = (
        _suggestion_key(source_bindings.share_scope(candidate.share_url),
                        inventory_fingerprint(profile["files"]), context)
        if profile
        else ""
    )
    task = _recall(_identity_tasks, key)
    return {
        "code": 0,
        "state": task["state"] if task else "expired",
        "message": task.get("message", "") if task else "解析已过期，请重新检查",
    }
