"""Administration of connection profiles, public readiness and explicit probes."""

import json
import urllib.error
import urllib.request

from quark_vod.infrastructure.drives.runtime import DrivePluginError, operation
from quark_vod.domain.shares import DriveError
from quark_vod.engine.drives.sessions import DriveSession
from quark_vod.engine.search import search_plugins
from quark_vod.infrastructure.config import config, runtime_settings
from quark_vod.engine.drives import drive_plugins, drive_settings
from quark_vod.infrastructure.http import api_http


def _probe_json(response):
    raw = response.read(65537)
    if len(raw) > 65536:
        return None
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _has_env_ai_token() -> bool:
    try:
        return bool(config.load_cliproxy_token())
    except Exception:
        return False


def _tmdb_key_configured(doc) -> bool:
    """Use the same credential resolver as TMDB requests, returning a flag only."""
    if bool(doc.get("tmdb_api_key")):
        return True
    try:
        from quark_vod.integrations.hometheater import tmdb_populate

        return bool(tmdb_populate.read_tmdb_key())
    except Exception:
        return False


def _project_public(doc):
    try:
        cookie_configured = bool(config.get_quark_cookie())
    except ValueError:
        cookie_configured = False
    reg_status = search_plugins.get_registry().status(refresh=True)
    enabled_count = int(reg_status.get("enabled_count") or 0)
    openlist_pass_ok = bool(doc["openlist_admin_pass"])
    tmdb_ok = _tmdb_key_configured(doc)
    jellyfin_key_ok = bool(doc["jellyfin_api_key"])
    ai_enabled = bool(doc.get("ai_enabled"))
    ai_base_url = doc.get("ai_base_url", "")
    ai_model = doc.get("ai_model", "")
    ai_key_ok = bool(doc.get("ai_api_key")) or _has_env_ai_token()
    oauth_token_ok = bool(doc.get("quark_official_access_token") or config.QUARK_OFFICIAL_ACCESS_TOKEN)
    openlist_ok = bool(doc["openlist_api"] and doc["openlist_admin_user"] and openlist_pass_ok)
    search_ok = enabled_count > 0
    jellyfin_ok = bool(doc["jellyfin_enabled"] and doc["jellyfin_api_base"] and jellyfin_key_ok)
    ai_ok = bool(ai_enabled and ai_base_url and ai_model)
    return {
        "revision": doc["revision"],
        "source": doc["source"],
        "openlist_api": doc["openlist_api"],
        "openlist_public": doc["openlist_public"],
        "openlist_admin_user": doc["openlist_admin_user"],
        "quark_mount": doc["quark_mount"],
        "quark_play_mount": doc["quark_play_mount"],
        "quark_vod_root": doc["quark_vod_root"],
        "quark_play_root": doc["quark_play_root"],
        "pending_base_url": doc["pending_base_url"],
        "jellyfin_enabled": doc["jellyfin_enabled"],
        "jellyfin_api_base": doc["jellyfin_api_base"],
        "jellyfin_public_url": doc["jellyfin_public_url"],
        "ai_enabled": ai_enabled,
        "ai_base_url": ai_base_url,
        "ai_model": ai_model,
        "secrets": {
            "openlist_pass_configured": openlist_pass_ok,
            "quark_cookie_configured": cookie_configured,
            "tmdb_key_configured": tmdb_ok,
            "jellyfin_key_configured": jellyfin_key_ok,
            "ai_key_configured": ai_key_ok,
            "quark_official_configured": oauth_token_ok,
            "quark_official_token_source": getattr(config, "QUARK_OFFICIAL_TOKEN_SOURCE", "none"),
        },
        "readiness": {
            "openlist_configured": openlist_ok,
            "quark_cookie_configured": cookie_configured,
            "search_sources_configured": search_ok,
            "search_enabled_count": enabled_count,
            "tmdb_configured": tmdb_ok,
            "jellyfin_configured": jellyfin_ok,
            "ai_configured": ai_ok,
            "core_ready": bool(openlist_ok and cookie_configured and search_ok),
        },
    }


def public_view():
    return _project_public(runtime_settings.snapshot())


def update_settings(value, *, reset_clients):
    saved = runtime_settings.save_settings(value)
    reset_clients()
    return _project_public(saved)


def update_drive(drive_id, payload, *, reset_clients):
    result = drive_settings.update(drive_id, payload)
    reset_clients()
    return result


def update_plugin(drive_id, payload, *, reset_clients):
    result = drive_plugins.update(drive_id, payload)
    reset_clients()
    return result


def check_quark_cookie():
    """Explicit checks still obey the managed drive's admission and lease."""
    try:
        transfer = DriveSession.for_row({"pan_type": "quark"})
        with operation(transfer):
            return transfer.drive.check_cookie_alive()
    except (DriveError, DrivePluginError):
        return False, "夸克驱动未接单，请先恢复接单再检测"


def _test_quark_connections(transfer):
    from quark_vod.integrations.openlist.openlist_client import OpenListClient, OpenListError

    settings = config.playback_settings()
    if not settings.api or not settings.password:
        openlist_result = {"ok": False, "detail": "请先配置 OpenList 地址与管理员密码"}
    else:
        try:
            ol = OpenListClient(
                base=settings.api,
                user=settings.user,
                password=settings.password,
            )
            entries = ol.list(settings.mount)
            if isinstance(entries, list):
                openlist_result = {"ok": True, "detail": f"登录正常，挂载目录可读（{len(entries)} 项）"}
            else:
                openlist_result = {"ok": True, "detail": "OpenList 登录与挂载检查通过"}
        except OpenListError as exc:
            msg = str(exc)
            openlist_result = {"ok": False, "detail": "OpenList 验证失败：" + msg[:60]}
        except Exception as exc:
            openlist_result = {"ok": False, "detail": f"OpenList 连接失败（{type(exc).__name__}）"}

    cookie = ""
    try:
        cookie = config.get_quark_cookie()
    except ValueError:
        pass
    if not cookie:
        quark_result = {"ok": False, "detail": "尚未配置夸克 Cookie"}
    else:
        try:
            alive, status_msg = transfer.drive.check_cookie_alive()
            quark_result = {
                "ok": bool(alive),
                "detail": "有效" if alive else (str(status_msg)[:60] or "Cookie 已失效"),
            }
        except Exception as exc:
            quark_result = {"ok": False, "detail": f"夸克校验异常（{type(exc).__name__}）"}

    return openlist_result, quark_result


def test_connections():
    """Explicit read-only connectivity check for OpenList, Quark Cookie, search and Jellyfin."""

    openlist_result = {"ok": False, "detail": "夸克驱动未接单，未检测挂载"}
    quark_result = {"ok": False, "detail": "夸克驱动未接单，请先恢复接单再检测"}
    try:
        transfer = DriveSession.for_row({"pan_type": "quark"})
        with operation(transfer):
            openlist_result, quark_result = _test_quark_connections(transfer)
    except (DriveError, DrivePluginError):
        pass

    settings = config.playback_settings()
    if not settings.jellyfin_enabled:
        jellyfin_result = {"enabled": False, "ok": True, "detail": "未启用（独立点播模式）"}
    elif not settings.jellyfin_api:
        jellyfin_result = {"enabled": True, "ok": False, "detail": "未配置 Jellyfin 地址"}
    else:
        key = config.get_jellyfin2_key(expected_api=settings.jellyfin_api)
        try:
            endpoint = "/System/Info" if key else "/System/Info/Public"
            req = urllib.request.Request(settings.jellyfin_api + endpoint)
            if key:
                req.add_header("Authorization", f'MediaBrowser Token="{key}"')
            with api_http.urlopen(req, timeout=4) as resp:
                if resp.status == 200:
                    body = _probe_json(resp)
                    valid_server = (
                        body is not None
                        and isinstance(body.get("Id"), str)
                        and isinstance(body.get("Version"), str)
                        and bool(body["Id"].strip())
                        and bool(body["Version"].strip())
                    )
                    jellyfin_result = {
                        "enabled": True,
                        "ok": bool(key) and valid_server,
                        "detail": (
                            "Jellyfin 连接与密钥有效"
                            if key and valid_server
                            else "服务可达，但尚未填写 API Key"
                            if not key
                            else "Jellyfin 响应格式无效"
                        ),
                    }
                else:
                    jellyfin_result = {"enabled": True, "ok": False, "detail": f"HTTP {resp.status}"}
        except urllib.error.HTTPError as exc:
            jellyfin_result = {"enabled": True, "ok": False, "detail": f"HTTP {exc.code}"}
        except Exception as exc:
            jellyfin_result = {"enabled": True, "ok": False, "detail": f"连接失败（{type(exc).__name__}）"}

    reg_status = search_plugins.get_registry().status(refresh=True)
    enabled_nodes = int(reg_status.get("enabled_count") or 0)
    search_result = {
        "ok": enabled_nodes > 0,
        "enabled_count": enabled_nodes,
        "detail": f"已启用 {enabled_nodes} 个搜索节点"
        if enabled_nodes > 0
        else "尚未启用搜索源，请前往搜索源配置",
    }

    if not config.AI_PARSE_ENABLED:
        ai_result = {"enabled": False, "ok": True, "detail": "未启用（使用拼音与规则检索）"}
    elif not config.AI_PARSE_BASE_URL or not config.AI_PARSE_MODEL:
        ai_result = {"enabled": True, "ok": False, "detail": "请先填写 AI 接口地址与模型名称"}
    else:
        try:
            ai_tok = config.load_cliproxy_token()
        except ValueError:
            ai_tok = ""
        try:
            req = urllib.request.Request(config.AI_PARSE_BASE_URL.rstrip("/") + "/models")
            if ai_tok:
                req.add_header("Authorization", f"Bearer {ai_tok}")
            with api_http.urlopen(req, timeout=4) as resp:
                if resp.status == 200:
                    body = _probe_json(resp)
                    models = body.get("data") if body is not None else None
                    valid_models = (
                        isinstance(models, list)
                        and bool(models)
                        and all(
                            isinstance(row, dict)
                            and isinstance(row.get("id"), str)
                            and bool(row["id"].strip())
                            for row in models
                        )
                    )
                    model_listed = valid_models and any(row["id"] == config.AI_PARSE_MODEL for row in models)
                    ai_result = {
                        "enabled": True,
                        "ok": valid_models,
                        "model_listed": model_listed,
                        "detail": (
                            f"AI 接口可达（模型: {config.AI_PARSE_MODEL[:32]}）"
                            if model_listed
                            else "AI 接口可达；配置模型未列出，调用能力待验证"
                            if valid_models
                            else "AI 接口响应格式无效"
                        ),
                    }
                else:
                    ai_result = {"enabled": True, "ok": False, "detail": f"HTTP {resp.status}"}
        except urllib.error.HTTPError as exc:
            ai_result = {"enabled": True, "ok": False, "detail": f"HTTP {exc.code}"}
        except Exception as exc:
            ai_result = {"enabled": True, "ok": False, "detail": f"连接失败（{type(exc).__name__}）"}

    return {
        "openlist": openlist_result,
        "quark": quark_result,
        "jellyfin": jellyfin_result,
        "search": search_result,
        "ai": ai_result,
        "ok": bool(openlist_result["ok"] and quark_result["ok"] and search_result["ok"]),
    }
