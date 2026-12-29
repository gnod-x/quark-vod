"""Service status, capability probes, source registry and read-only views."""

import time

from quark_vod.workers.maintenance.auditor import is_4k_candidate
from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

from quark_vod import __version__
from quark_vod.api.admin import admin_assets
from quark_vod.workers.cleanup import cleanup
from quark_vod.application import connections
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import db
from quark_vod.engine.search import search_plugins, search_status
from quark_vod.workers.maintenance import selfheal
from quark_vod.integrations.strm import strm_manager
from quark_vod.engine.search import search as search_mod
from quark_vod.api.dependencies import AdminJSONRoute, PlaybackDep, paired_route
from quark_vod.domain.playback import PlaybackUnavailable
from quark_vod.infrastructure.drives.runtime import DrivePluginError
from quark_vod.domain.shares import DriveError
from quark_vod.engine.drives.sessions import DriveSession

router = APIRouter(route_class=AdminJSONRoute)


@router.get("/health", tags=["Core VOD"])
@router.head("/health", tags=["Core VOD"])
async def health(request: Request):
    if request.method == "HEAD":
        return Response(status_code=200, media_type="application/json")
    return {
        "status": "ok",
        "service": config.SERVICE_NAME,
        "engine": "fastapi-v3",
        "version": __version__,
        "needs_setup": not bool(config.get_admin_token()),
    }


@router.get("/stats", tags=["Core VOD"])
@router.head("/stats", tags=["Core VOD"])
def stats(request: Request):
    if request.method == "HEAD":
        return Response(status_code=200, media_type="application/json")
    return db.stats()


@router.get("/capability", tags=["Core VOD"])
@router.head("/capability", tags=["Core VOD"])
def capability(request: Request, *, playback: PlaybackDep):
    if request.method == "HEAD":
        return Response(status_code=200, media_type="application/json")
    return _capability_view(playback)


def _capability_view(playback):
    registry = search_plugins.get_registry().status()
    checked = playback.latest_capability()
    return {
        "cookie_ready": bool(config.get_quark_cookie()),
        "cookie_hint": config.redact_cookie(config.get_quark_cookie()),
        "cookie_alive": checked.get("cookie_alive"),
        "cookie_status": checked.get("cookie_status", "尚未执行连接验证"),
        "openlist_write": checked.get("openlist_write"),
        "openlist_reason": checked.get("openlist_reason", "尚未执行连接验证"),
        "panshare_ready": bool(registry.get("enabled_count")),
        "ready": bool(checked.get("ready") and registry.get("enabled_count")),
        "probe_time": checked.get("probe_time"),
        "plugins": registry,
    }


def probe_capability(backend):
    from quark_vod.infrastructure.drives.runtime import operation

    write_ok, write_reason = False, "夸克驱动未接单"
    cookie_alive, cookie_status = False, "夸克驱动未接单"
    try:
        transfer = DriveSession.for_row({"pan_type": "quark"})
        with operation(transfer):
            ol = backend.get_openlist()
            write_reason = backend.login_error or "未初始化"
            if ol:
                try:
                    write_ok, write_reason = ol.check_write_capable()
                except Exception as exc:
                    write_reason = type(exc).__name__
            cookie_alive, cookie_status = transfer.drive.check_cookie_alive()
    except (DriveError, DrivePluginError):
        pass
    cur_cookie = config.get_quark_cookie()
    registry = search_plugins.get_registry().status()
    result = {
        "cookie_ready": bool(cur_cookie),
        "cookie_alive": cookie_alive,
        "cookie_status": cookie_status,
        "cookie_hint": config.redact_cookie(cur_cookie),
        "openlist_write": write_ok,
        "openlist_reason": write_reason,
        "panshare_ready": bool(registry.get("enabled_count")),
        "ready": bool(cookie_alive and write_ok and registry.get("enabled_count")),
        "probe_time": int(time.time()),
    }
    return result


@router.post("/api/admin/capability/probe", tags=["Administration"])
def admin_probe_capability(*, playback: PlaybackDep):
    """Explicit authenticated probe; may create and remove a unique drive probe."""
    try:
        return playback.probe_capability(probe_capability)
    except PlaybackUnavailable as exc:
        return JSONResponse(status_code=503, content={"error": str(exc), "code": exc.code})


@router.get("/api/admin/plugins", tags=["Administration"])
def admin_plugins():
    registry = search_plugins.get_registry()
    snapshot = registry.snapshot()
    from quark_vod.engine.search.panshare_matrix import node_health

    return {
        **registry.status(refresh=False),
        "health": node_health(),
        "sidecars": search_status.sidecar_health(snapshot),
        "freshness": search_status.freshness_status(),
    }


@router.post("/api/admin/plugins/reload", tags=["Administration"])
def admin_reload_plugins():
    try:
        return search_plugins.get_registry().reload()
    except search_plugins.PluginConfigError:
        return JSONResponse(
            status_code=422,
            content={
                "error": "invalid_plugin_configuration",
                "active": search_plugins.get_registry().status(),
            },
        )


class CookieUpdateReq(BaseModel):
    cookie: str = Field(max_length=32768)


@router.get("/", include_in_schema=False)
def root_redirect():
    return RedirectResponse(url="admin")


@paired_route(router, "/admin", "HEAD", "admin_page_admin", response_class=HTMLResponse, tags=["Whitebox Admin"])
def admin_page():
    return admin_assets.page_response()


@router.api_route("/admin-assets/{name}", methods=["GET", "HEAD"], include_in_schema=False)
def admin_asset(name: str):
    return admin_assets.asset_response(name)


@router.get("/api/admin/overview", tags=["Whitebox Admin"])
def admin_overview(*, playback: PlaybackDep):
    """获取管理台全景概览：能力状态 + 统计数据 + 最近转存 + 最近播放 + 锁源统计。"""
    cap = _capability_view(playback)
    st = db.stats()
    con = db._conn()

    recent_transfers = [
        dict(r)
        for r in con.execute(
            "SELECT t.id, t.cat, t.title, t.season, t.episode, t.status, "
            "ROUND(COALESCE(t.file_size, 0)/1073741824.0, 2) AS size_gb, t.created_at, t.updated_at, "
            "(SELECT COUNT(*) FROM plays p WHERE p.transfer_id = t.id) AS play_count "
            "FROM transfers t ORDER BY t.updated_at DESC LIMIT 30"
        ).fetchall()
    ]

    recent_plays = [
        dict(r)
        for r in con.execute(
            "SELECT id, cat, title, season, episode, transfer_id, played_at "
            "FROM plays ORDER BY id DESC LIMIT 20"
        ).fetchall()
    ]

    audit_summary = {}
    try:
        for st_name, cnt in con.execute(
            "SELECT check_status, COUNT(*) FROM source_audits GROUP BY check_status"
        ).fetchall():
            audit_summary[st_name or "unknown"] = cnt
    except Exception:
        pass

    live_strm_count = 0
    total_strm_map = 0
    try:
        total_strm_map = con.execute("SELECT COUNT(*) FROM strm_map").fetchone()[0]
        live_strm_count = con.execute("SELECT COUNT(*) FROM transfers WHERE status='done'").fetchone()[
            0
        ]
    except Exception:
        pass

    return {
        "capability": cap,
        "stats": st,
        "audit_summary": audit_summary,
        "strm_summary": {"registered": total_strm_map, "active_done": live_strm_count},
        "recent_transfers": recent_transfers,
        "recent_plays": recent_plays,
        "playback_metric": "access_sessions",
        "server_time": int(time.time()),
    }


@router.get("/api/admin/search-debug", tags=["Whitebox Admin"])
def admin_search_debug(
    title: str = Query(..., description="要测试搜索的片名"),
    cat: str = Query("", description="专区分类（可选，用于判断电影/剧集/动漫）"),
    season: int = Query(0, description="季数 (0=电影)"),
    episode: int = Query(0, description="集数 (0=电影)"),
    aliases: list[str] = Query(default=[]),
    deep: bool = Query(False, description="显式启用 22 秒深搜"),
):
    """白盒搜索与五维打分调试器：展示所有盘搜候选、得分高低与淘汰原因。"""
    t0 = time.time()
    clean_t = search_mod.sanitize_title(title) or title
    locked_url, is_4k, l_title = db.get_locked_4k_share(cat, title, season, episode)

    candidates = []
    identity_title, library_aliases = strm_manager.library_search_identity(cat, title, season)
    report = search_mod.search_report(
        identity_title,
        aliases=tuple(
            dict.fromkeys([*library_aliases, *(aliases if isinstance(aliases, list) else [])])
        ),
        season=season,
        episode=episode,
        deep=deep,
    )
    raw_results = report["results"]
    for r in raw_results:
        sc = search_mod.score_search_result(
            r, title, season=season, episode=episode,
            aliases=tuple(dict.fromkeys([*library_aliases,
                                         *(aliases if isinstance(aliases, list) else [])])),
        )
        candidates.append(
            {
                "name": r.name,
                "source": r.source,
                "engine": r.engine,
                "year": r.year,
                "share_url": r.share_url,
                "score": round(sc, 2),
                "qualified": sc >= 30.0,
                "is_4k_hint": is_4k_candidate(r.name or ""),
            }
        )
    candidates.sort(key=lambda x: (-x["score"], -int(x["is_4k_hint"])))
    elapsed = round(time.time() - t0, 3)
    return {
        "query": {
            "raw_title": title,
            "clean_title": clean_t,
            "cat": cat,
            "season": season,
            "episode": episode,
        },
        "elapsed_sec": elapsed,
        "configured": report.get("configured", True),
        "partial": report.get("partial", False),
        "deep": deep,
        "deep_triggered": report.get("deep_triggered", False),
        "locked_share": {"url": locked_url, "is_4k": bool(is_4k), "title": l_title}
        if locked_url
        else None,
        "total_candidates": len(candidates),
        "qualified_count": sum(1 for c in candidates if c["qualified"]),
        "nodes": report.get("nodes", []),
        "query_reports": report.get("query_reports", []),
        "unexecuted_queries": report.get("unexecuted_queries", []),
        "candidates": candidates,
    }


@router.post("/api/admin/cookie", tags=["Whitebox Admin"])
def admin_update_cookie(req: CookieUpdateReq, *, playback: PlaybackDep):
    """在线热更新 QUARK_COOKIE 并立即校验有效性。"""
    try:
        config.set_quark_cookie(req.cookie)
    except ValueError:
        return JSONResponse(status_code=422, content={"error": "invalid_cookie_header"})
    except OSError:
        return JSONResponse(status_code=503, content={"error": "cookie_persistence_failed"})
    # 重置转存器缓存以应用新 Cookie
    playback.reset_clients()
    alive, status_msg = connections.check_quark_cookie()
    return {
        "ok": alive,
        "cookie_hint": config.redact_cookie(config.get_quark_cookie()),
        "cookie_alive": alive,
        "cookie_status": status_msg,
    }


@router.post("/api/admin/selfheal", tags=["Whitebox Admin"])
def admin_trigger_selfheal():
    """手动触发一次全库 live strm 自愈巡检。"""
    if not config.VOD_MAINTENANCE_ENABLED:
        return JSONResponse(status_code=409, content={"error": "maintenance_disabled"})
    t0 = time.time()
    res = selfheal.scan_and_heal(verbose=True)
    return {"ok": True, "elapsed_sec": round(time.time() - t0, 2), "result": res}


@router.get("/api/admin/quota", tags=["Whitebox Admin"])
def admin_check_quota(*, playback: PlaybackDep):
    """实时递归统计网盘 `/点播` 目录占用容量。"""
    ol = playback.backend.get_openlist()
    if not ol:
        return JSONResponse(
            status_code=503, content={"error": "OpenList 未就绪", "code": "openlist_not_ready"}
        )
    try:
        total_bytes, items = cleanup.get_vod_disk_usage(ol)
        trigger, target, account_total, account_used = cleanup.resolve_quotas()
        return {
            "total_gb": round(total_bytes / (1024**3), 2),
            "quota_limit_gb": round(trigger / (1024**3), 2),
            "quota_target_gb": round(target / (1024**3), 2),
            "quota_scope": "account" if account_total else "vod_fallback",
            "account_total_gb": round(account_total / (1024**3), 2),
            "account_used_gb": round(account_used / (1024**3), 2),
            "folder_count": len(items),
            "top_folders": [
                {
                    "name": it["name"],
                    "size_gb": round(it["size"] / (1024**3), 2),
                    "modified": it.get("modified", ""),
                }
                for it in sorted(items, key=lambda x: x["size"], reverse=True)[:15]
            ],
        }
    except Exception:
        return JSONResponse(
            status_code=500, content={"error": "无法核实网盘占用", "code": "quota_lookup_failed"}
        )


@router.get("/api/admin/plugins/config")
def admin_plugin_config():
    snapshot = search_plugins.get_registry().snapshot()
    return {
        "version": 1,
        "revision": snapshot.fingerprint,
        "nodes": [
            {k: v for k, v in node.as_dict().items() if k not in {"key", "_spider_rule_sha256"}}
            for node in snapshot.nodes
        ],
    }


@router.put("/api/admin/plugins/config")
def admin_save_plugin_config(document: dict):
    registry = search_plugins.get_registry()
    if not registry.path:
        return JSONResponse(
            status_code=409, content={"error": "搜索配置文件未设置", "code": "search_config_not_set"}
        )
    try:
        if set(document) - {"version", "nodes", "revision"} or not {"version", "nodes"} <= set(
            document
        ):
            raise search_plugins.PluginConfigError("invalid_plugin_configuration")
        payload = {key: document[key] for key in ("version", "nodes")}
        return registry.save(payload, revision=document.get("revision"))
    except search_plugins.PluginConfigError as exc:
        if exc.code == "search_revision_conflict":
            return JSONResponse(
                status_code=409,
                content={"error": "搜索配置已被其他页面修改，请重新读取后核对", "code": exc.code},
            )
        return JSONResponse(status_code=422, content={"error": exc.code, "code": exc.code})
    except OSError:
        return JSONResponse(
            status_code=503,
            content={
                "error": "配置目录不可写，请在宿主配置后重载",
                "code": "search_config_not_writable",
            },
        )


@router.post("/api/admin/plugins/test-node")
def admin_test_node(payload: dict):
    from quark_vod.engine.search.panshare_matrix import PanshareMatrix

    registry = search_plugins.get_registry()
    snapshot = registry.snapshot()
    node = next((n for n in snapshot.nodes if n.id == payload.get("id")), None)
    keyword = str(payload.get("keyword") or "流浪地球")[:100]
    if not node:
        return JSONResponse(
            status_code=404, content={"error": "搜索节点不存在", "code": "plugin_node_not_found"}
        )
    from dataclasses import replace

    node = replace(node, enabled=True)
    single = search_plugins.SearchSnapshot(
        (node,), snapshot.fingerprint + "-" + node.id, snapshot.generation
    )
    started = time.monotonic()
    report = PanshareMatrix.search_report(keyword, use_cache=False, snapshot=single)
    return {
        "elapsed_ms": round((time.monotonic() - started) * 1000),
        "count": len(report.get("items", [])),
        "nodes": report.get("nodes", []),
        "partial": report.get("partial", False),
    }


@router.get("/api/admin/staging")
def admin_staging(include_retired: bool = False):
    from quark_vod.infrastructure.database.season_queue_queries import staging_snapshot

    with db._conn() as con:
        con.execute("BEGIN")
        totals, calendar = staging_snapshot(con, db.now(), include_retired=include_retired)
        items = [
            dict(row)
            for row in con.execute("""
                SELECT tmdb_id,media_type,cat,title,year,status,retry_count,next_check_at
                FROM staging_media WHERE status='pending'
                ORDER BY next_check_at,tmdb_id,media_type LIMIT 500
            """)
        ]
    return {"items": items, "calendar": calendar, "schedule": totals}
