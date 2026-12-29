"""Smoke an installed distribution outside its source tree, using local state only."""
import importlib
import importlib.util
from importlib.metadata import version
from importlib.resources import files
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


def main():
    import quark_vod

    expected = sys.argv[1] if len(sys.argv) > 1 else version("quark-vod")
    assert quark_vod.__version__ == version("quark-vod") == expected
    assert Path(quark_vod.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
    for module in (
        "domain.candidate_rules", "domain.drive_paths", "domain.media_quality",
        "domain.season_coverage", "domain.source_identity_rules", "domain.transfer_state",
        "engine.matching.release_tokens", "engine.matching.source_identity",
        "engine.matching.source_identity_candidates", "engine.matching.source_identity_index",
        "engine.matching.source_identity_labels", "engine.matching.source_resolution",
        "application.automation.airing", "application.automation.diagnostics",
        "application.automation.digest", "application.automation.ghost_retirement",
        "application.automation.quality_upgrade", "application.automation.source_evidence",
        "application.automation.staging", "application.automation.dependencies",
        "infrastructure.database.connection", "infrastructure.database.db", "infrastructure.database.library_state",
        "infrastructure.database.source_audits", "infrastructure.database.season_queue_queries",
    ):
        implementation = importlib.import_module("quark_vod." + module)
        assert Path(implementation.__file__).resolve().is_relative_to(Path(sys.prefix).resolve()), module
    for module in ("plugin_api", "drive_common", "drive_protocol", "drives", "transfer_runtime", "init_volumes",
                   "domain.identity", "domain.transfer_state", "infrastructure.database.transfer_ledger",
                   "infrastructure.database.season_queue_queries", "infrastructure.config.douban_feed",
                   "infrastructure.library.work_metadata", "application.library.work_metadata",
                   "infrastructure.database.lock_maintenance", "infrastructure.library.protection",
                   "infrastructure.library.metadata_cleanup", "integrations.strm.strm_manager",
                   "integrations.strm.library_entry", "engine.transfer.library_context",
                   "engine.transfer.strm_activation", "engine.transfer.share_inspection",
                   "infrastructure.logging.notifier", "application.automation.notifier",
                   "engine.matching.season_preferences", "application.automation.season_preferences",
                   "engine.transfer.verified_delete", "engine.search.search_runtime", "engine.search.ranking",
                   "engine.search.spider_adapters", "integrations.hometheater.aniskip",
                   "integrations.hometheater.skip_manager", "integrations.hometheater.sync_aniskip",
                   "infrastructure.storage.private", "infrastructure.storage.job_store",
                   "infrastructure.storage.subtitle_intents", "infrastructure.config.runtime_document",
                   "infrastructure.config.drive_accounts", "engine.drives.drive_settings",
                   "application.connections", "engine.transfer.replacement_journal", "application.library.skip_journal",
                   "infrastructure.database.init_volumes", "engine.drives.drive_protocol", "engine.drives.drive_common", "engine.drives.sessions", "engine.drives.admission",
                   "domain.shares", "domain.transfer_errors", "infrastructure.http.request_context",
                   "infrastructure.drives.document", "engine.matching.programme_labels",
                   "infrastructure.drives.runtime", "infrastructure.drives.catalogue", "infrastructure.drives.manifest",
                   "engine.drives.providers.quark_accounts", "engine.drives.drive_plugins",
                   "engine.drives.providers.quark_drive", "engine.transfer.transfer", "engine.transfer.transfer_confirmation", "engine.transfer.transfer_runtime",
                   "engine.drives.drive_owners", "application.library.storage_status", "infrastructure.database.state_schema", "application.automation.season_queue", "engine.matching.source_selection", "engine.matching.variety",
                   "domain.playback", "application.playback.coordinator", "application.playback.backend",
                   "application.playback.media", "application.playback.resolution", "api.dependencies",
                   "infrastructure.http.cleaner", "engine.transfer.companions", "application.playback.subtitles",
                   "application.playback.playback_jobs", "application.playback.playback_ready", "application.playback.playback_candidates", "workers.cleanup.metadata_cleanup",
                   "engine.matching.text_normalization", "application.library.nfo_aliases", "engine.matching.source_identity_ai",
                   "api.admin.settings_api", "api.admin.operations_api", "api.media.media_api", "api.admin.transfer_admin_api"):
        implementation = importlib.import_module("quark_vod." + module)
        assert Path(implementation.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
    assert importlib.util.find_spec("quark_vod.integrations.hometheater.vod_search_and_add") is None
    assert importlib.util.find_spec("quark_vod.backends") is None
    assert importlib.util.find_spec("quark_vod.engine.matching.identity") is None
    assert importlib.util.find_spec("quark_vod.infrastructure.config.drive_settings") is None
    assert importlib.util.find_spec("quark_vod.application.playback.server") is None
    assert importlib.util.find_spec("quark_vod.workers.cleanup.cleaner") is None
    from quark_vod.main import create_app

    assert create_app() is not create_app()
    resources = files("quark_vod")
    page = resources.joinpath("static/admin.html").read_text()
    manifest = json.loads(resources.joinpath("static/admin-manifest.json").read_text())
    assert manifest["version"] == 1 and manifest["entry"] == "admin.html"
    packaged_assets = {entry.name for entry in resources.joinpath("static").iterdir()
                       if entry.is_file()}
    assert packaged_assets == {"admin.html", "admin-manifest.json", *manifest["assets"]}, \
        "Installed distribution contains stale or unexpected frontend assets"
    from quark_vod.api.admin.admin_assets import manifest as validate_manifest
    assert validate_manifest()["assets"] == tuple(manifest["assets"])
    scripts = "\n".join(resources.joinpath("static/" + name).read_text() for name in manifest["assets"] if name.endswith(".js"))
    assert "api/admin/cinema" in scripts and "api/admin/automation" in scripts
    assert "api/admin/workbench" in scripts
    assert "admin-assets/" in page
    assert not resources.joinpath("integrations/hometheater/category_governor.py").is_file()

    # Never inherit operator account, service, library or AI settings.
    environment = {key: value for key, value in os.environ.items()
                   if key in {"PATH", "LANG", "LC_ALL", "SYSTEMROOT", "SSL_CERT_FILE"}}
    environment.update(PYTHONDONTWRITEBYTECODE="1", PYTHONUNBUFFERED="1")
    executable = Path(sys.prefix) / "bin/quark-vod"
    token = "installed-distribution-fixture"
    for module in ("engine.drives.providers.alipan_drive", "engine.drives.providers.p115_drive", "engine.drives.providers.cloud189_drive", "engine.drives.providers.baidu_drive",
                   "engine.drives.drive_settings", "engine.drives.drive_owners", "engine.drives.drive_plugins", "engine.drives.drive_plugin_bundle",
                   "workers.maintenance.drive_runtime_maintenance"):
        importlib.import_module("quark_vod." + module)
    from cryptography.hazmat.primitives.asymmetric import ec
    assert ec.generate_private_key(ec.SECP256K1()).key_size == 256
    checks = ["installed_origin", "version", "ui_resources", "native_drive_runtime_dependencies"]

    with tempfile.TemporaryDirectory(prefix="vod-installed-") as temporary:
        root = Path(temporary)
        runtime = root / "runtime"
        configuration = root / "runtime.env"
        configuration.write_text(
            "VOD_ADMIN_TOKEN=" + token + "\n"
            "VOD_JELLYFIN_ENABLED=false\nVOD_MAINTENANCE_ENABLED=false\n"
            "VOD_STARTUP_SCAN=false\nVOD_STARTUP_WRITE_PROBE=false\n"
            "SELFHEAL_ENABLED=false\nAI_PARSE_ENABLED=false\n"
            "VOD_HOST_TRADITIONAL_ENABLED=false\n"
        )
        configuration.chmod(0o600)
        common = ["--env", str(configuration), "--data-dir", str(runtime)]

        def cli(*arguments):
            result = subprocess.run([str(executable), *arguments], cwd=root, env=environment,
                                    text=True, capture_output=True, timeout=30)
            assert result.returncode == 0, ("CLI failed", arguments, result.returncode)
            return result.stdout

        assert cli("--version").strip() == "Quark VOD " + expected
        assert "jobs" in cli("--help")
        assert "nfo" in cli("--help")
        assert "rebind-locks" in cli("drives", *common, "--help")
        nfo_help = cli("nfo", "backfill-aliases", "--help")
        assert "--root" in nfo_help and "--apply" in nfo_help and "--output-json" in nfo_help
        jobs = json.loads(cli("jobs", *common, "list"))
        assert len(jobs["jobs"]) == 9
        settings = jobs["settings"]
        assert not settings["enabled"] and not settings["ai"]["enabled"]
        assert all(not spec["enabled"] for spec in settings["tasks"].values())
        checks.extend(["cli", "nine_tasks_disabled"])

        with socket.socket() as address:
            address.bind(("127.0.0.1", 0))
            port = address.getsockname()[1]
        base = "http://127.0.0.1:" + str(port)

        def request(path, body=None, *, auth=True, method=None):
            headers = {"Authorization": "Bearer " + token} if auth else {}
            if body is not None:
                headers["Content-Type"] = "application/json"
            req = Request(base + path, data=None if body is None else json.dumps(body).encode(),
                          headers=headers, method=method)
            try:
                with urlopen(req, timeout=5) as response:
                    raw = response.read()
                    content = response.headers.get("Content-Type", "")
                    return response.status, json.loads(raw) if "json" in content else raw.decode()
            except HTTPError as error:
                return error.code, json.loads(error.read())

        with (root / "api.log").open("wb") as log:
            server = subprocess.Popen([str(executable), "serve", *common,
                                       "--host", "127.0.0.1", "--port", str(port)],
                                      cwd=root, env=environment, stdout=log, stderr=log)
            try:
                deadline = time.monotonic() + 25
                while True:
                    assert server.poll() is None, "Installed HTTP process exited"
                    try:
                        status, health = request("/health", auth=False)
                        assert status == 200 and health["status"] == "ok"
                        assert health["version"] == expected
                        break
                    except (URLError, OSError):
                        if time.monotonic() >= deadline:
                            raise AssertionError("Installed HTTP process did not become healthy")
                        time.sleep(0.1)
                assert request("/admin", auth=False)[0] == 200
                for name in manifest["assets"]:
                    assert request("/admin-assets/" + name, auth=False)[0] == 200
                assert request("/admin-assets/admin-manifest.json", auth=False)[0] == 404
                for endpoint in ("/api/admin/drive-plugins", "/api/admin/drives", "/api/admin/automation", "/api/admin/automation/jobs",
                                 "/api/admin/automation/runs", "/api/admin/cinema/discovery",
                                 "/api/admin/workbench/features", "/api/admin/workbench/works"):
                    assert request(endpoint, auth=False)[0] == 401
                database = runtime / "data" / "quark_plays.db"
                assert database.is_file()
                with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as con:
                    assert con.execute("PRAGMA user_version").fetchone()[0] == 5
                    assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
                con.close()
                assert request("/api/admin/staging")[1]["schedule"]["eligible"] == 0
                assert request("/api/admin/lifecycle")[1]["summary"]["unresolved"] == 0
                assert request("/api/admin/transfers")[1]["items"] == []
                checks.append("schema5_and_admin_views")
                status, drives = request("/api/admin/drives")
                assert status == 200
                assert {drive["id"] for drive in drives["drives"]} == {"alipan", "p115", "cloud189", "baidu"}
                assert all(not drive["enabled"] for drive in drives["drives"])
                assert all(isinstance(value, bool) for drive in drives["drives"] for value in drive["secrets"].values())
                checks.append("native_drives_disabled_and_secrets_not_returned")
                status, plugins = request("/api/admin/drive-plugins")
                assert status == 200 and plugins["revision"] == 0 and not plugins["candidates"]
                assert {item["id"] for item in plugins["plugins"]} == {
                    "quark", "alipan", "p115", "cloud189", "baidu"}
                assert all(item["state"] == "active" and not item["busy"] for item in plugins["plugins"])
                status, stopped = request("/api/admin/drive-plugins/baidu", {
                    "revision": 0, "action": "drain"}, method="PUT")
                assert status == 200 and stopped["revision"] == 1
                status, unloaded = request("/api/admin/drive-plugins/baidu", {
                    "revision": 1, "action": "unload"}, method="PUT")
                assert status == 200 and any(item["id"] == "baidu" and item["state"] == "unloaded"
                                             for item in unloaded["plugins"])
                status, loaded = request("/api/admin/drive-plugins/baidu", {
                    "revision": 2, "action": "load"}, method="PUT")
                assert status == 200 and loaded["revision"] == 3
                checks.append("installed_hotplug_without_restart")
                assert len(request("/api/admin/automation/jobs")[1]["jobs"]) == 9
                assert len(request("/api/admin/workbench/features")[1]["features"]) >= 27
                assert request("/api/admin/workbench/works")[1]["items"] == []
                status, discovery = request("/api/admin/cinema/discovery")
                assert status == 200 and discovery["code"] == 0
                checks.extend(["http_health", "bearer_auth", "cinema_empty_library"])

                status, document = request("/api/admin/automation")
                assert status == 200
                payload = {key: value for key, value in document.items()
                           if key not in {"source", "version"}}
                payload["tasks"]["digest"]["enabled"] = True
                payload["ai"].update(base_url="https://example.invalid/v1",
                                     primary_model="fixture-primary",
                                     fallback_models=["fixture-fallback"])
                status, saved = request("/api/admin/automation", payload, method="PUT")
                assert status == 200 and saved["revision"] == payload["revision"] + 1
                assert request("/api/admin/automation", payload, method="PUT")[0] == 409
                status, queued = request("/api/admin/automation/tasks/digest/run",
                                         {"revision": saved["revision"], "dry_run": True})
                assert status == 202 and queued["dry_run"] is True
                result = json.loads(cli("jobs", *common, "worker", "--once"))
                assert result["status"] == "dry_run"
                status, history = request("/api/admin/automation/runs")
                row = next(row for row in history["runs"] if row["id"] == queued["run_id"])
                assert status == 200 and row["status"] == "dry_run"
                assert row["settings_revision"] == saved["revision"]
                checks.extend(["model_configuration", "revision_conflict",
                               "shared_cli_api_state", "worker_dry_run"])
            finally:
                server.terminate()
                try:
                    server.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait(timeout=5)

        # The API process has stopped. Exercise the explicit offline CLI using
        # only this fixture's runtime; account settings and owners are untouched.
        plan = json.loads(cli("drives", *common, "rebind-locks"))
        assert plan["mode"] == "dry-run" and plan["target_schema"] == 2
        rebound = json.loads(cli("drives", *common, "rebind-locks", "--apply",
                                "--writers-stopped", "--expected-sha256",
                                plan["source_sha256"]))
        assert rebound["result"] == "rebound"
        assert rebound["revision"] == plan["next_revision"]
        checks.append("installed_offline_runtime_rebind")

        # Import the shipped integration from site-packages without external I/O.
        os.environ.clear()
        os.environ.update(environment, VOD_BASE_DIR=str(runtime), VOD_ENV_FILE=str(configuration))
        for name in (
            "application.cinema.state", "application.cinema.catalog", "application.cinema.sources",
            "application.cinema.confirmation", "application.cinema.library", "application.cinema.jobs",
            "application.cinema.receipts", "application.cinema.gateway", "application.cinema.wishlist",
            "workers.automation.ai_night_worker", "workers.automation.rss_subscriber",
            "integrations.hometheater.auto_sync", "workers.automation.daily_update_and_prune",
            "workers.automation.airing_chase", "workers.automation.vod_automation",
            "workers.scheduler.execute", "workers.automation.douban_watchlist_sync",
            "workers.automation.wishlist_bot", "integrations.hometheater.tmdb_populate",
            "application.automation.vod_automation", "application.automation.programme_updates",
            "application.automation.episode_artwork", "engine.transfer.media_probe",
            "infrastructure.config.workbench_settings", "workers.maintenance.vod_precheck",
            "workers.scheduler.tmdb_discovery", "workers.scheduler.workbench_child",
        ):
            module = importlib.import_module("quark_vod." + name)
            assert Path(module.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
        execute = importlib.import_module("quark_vod.workers.scheduler.execute")
        assert set(execute.TASKS) == set(settings["tasks"])
        for target, _ in execute.TASKS.values():
            module = importlib.import_module(target)
            assert Path(module.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
        wrappers = root / "wrappers"
        subprocess.run([sys.executable, "-BI", "-m", "quark_vod.integrations.jellyfin",
                        "--output", str(wrappers)], env=environment, cwd=root,
                       check=True, capture_output=True, timeout=10)
        for name in ("ffmpeg", "ffprobe"):
            wrapper = wrappers / name
            assert wrapper.read_bytes().startswith(b"#!")
            assert os.access(wrapper, os.X_OK)
        checks.extend(["package_local_job_imports", "wrapper_export"])
    print(json.dumps({"version": expected, "checks": checks, "result": "passed"}))


if __name__ == "__main__":
    main()
