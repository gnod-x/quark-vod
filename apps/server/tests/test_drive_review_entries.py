"""Regression evidence for reviewed multi-drive entry points; no real upstreams."""
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
import os
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from quark_vod.engine.transfer import library_context
from quark_vod.application.playback import coordinator
from quark_vod.application import connections
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import db
from quark_vod.infrastructure.drives import runtime as drive_runtime
from quark_vod.domain.shares import UnsupportedDriveError
from quark_vod.engine.drives import drive_plugins
from quark_vod.workers.maintenance import auditor
from quark_vod.engine.search import search_plugins
from quark_vod.application.cinema import wishlist as portal
from quark_vod.engine.drives.providers.quark_drive import QuarkDrive
from quark_vod import main


class ReviewedEntryTests(unittest.TestCase):
    def setUp(self):
        self.runtime = self.enterContext(coordinator.Playback())
        self.temporary = tempfile.TemporaryDirectory(prefix="vod-review-entry-")
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.multiple(
            config, DATA_DIR=str(root / "data"), BASE_DIR=str(root),
            STATE_DB=str(root / "data/state.db"), VOD_JELLYFIN_ENABLED=False,
            AI_PARSE_ENABLED=False, OPENLIST_ADMIN_PASS="synthetic-password",
        ))
        self.stack.enter_context(patch.object(config, "get_quark_cookie", return_value="synthetic-cookie"))
        self.stack.enter_context(patch.dict(os.environ, {"VOD_DRIVE_PLUGIN_DIR": str(root / "plugins")}))
        self.registry = self.stack.enter_context(patch.object(search_plugins, "get_registry"))
        self.registry.return_value.status.return_value = {"enabled_count": 1}
        self.openlist = self.stack.enter_context(patch.object(self.runtime.backend, "get_openlist"))
        self.openlist.return_value.check_write_capable.return_value = True, "synthetic write probe"
        self.readonly_client = self.stack.enter_context(patch("quark_vod.integrations.openlist.openlist_client.OpenListClient"))
        self.readonly_client.return_value.list.return_value = []
        self.request = self.stack.enter_context(patch.object(QuarkDrive, "_request", return_value={"code": 0}))
        self.stack.enter_context(patch("httpx.Client", side_effect=AssertionError("network forbidden")))
        self.stack.enter_context(patch("urllib.request.urlopen", side_effect=AssertionError("network forbidden")))
        self.addCleanup(db.close)

    def change(self, action):
        return drive_plugins.update("quark", {
            "revision": drive_plugins.public_view()["revision"], "action": action,
        })

    def test_stopped_quark_diagnostics_never_probe_cookie_or_write_mount(self):
        for state in ("draining", "unloaded"):
            with self.subTest(state=state):
                if state == "draining":
                    self.change("drain")
                else:
                    self.change("unload")
                self.request.reset_mock()
                self.openlist.reset_mock()
                self.readonly_client.reset_mock()
                result = self.runtime.probe_capability(main.operations_api.probe_capability)
                self.assertFalse(result["ready"])
                self.assertFalse(result["cookie_alive"])
                self.assertFalse(result["openlist_write"])
                self.assertIn("未接单", result["cookie_status"])
                self.assertFalse(connections.check_quark_cookie()[0])
                checked = connections.test_connections()
                self.assertFalse(checked["quark"]["ok"])
                self.assertFalse(checked["openlist"]["ok"])
                self.request.assert_not_called()
                self.openlist.assert_not_called()
                self.readonly_client.assert_not_called()

    def test_stopped_cookie_update_persists_configuration_without_cloud_check(self):
        self.change("drain")
        with patch.object(config, "set_quark_cookie") as persist:
            result = main.operations_api.admin_update_cookie(main.operations_api.CookieUpdateReq(cookie="synthetic-new-cookie"), playback=self.runtime)
        persist.assert_called_once_with("synthetic-new-cookie")
        self.assertFalse(result["cookie_alive"])
        self.request.assert_not_called()
        self.openlist.assert_not_called()

    def test_active_quark_diagnostics_keep_existing_checks(self):
        result = self.runtime.probe_capability(main.operations_api.probe_capability)
        self.assertTrue(result["cookie_alive"])
        self.assertTrue(result["openlist_write"])
        self.assertEqual(self.request.call_count, 1)
        self.openlist.return_value.check_write_capable.assert_called_once()
        checked = connections.test_connections()
        self.assertTrue(checked["quark"]["ok"])
        self.assertTrue(checked["openlist"]["ok"])
        self.assertEqual(self.request.call_count, 2)
        self.readonly_client.return_value.list.assert_called_once_with(config.QUARK_MOUNT)

    def test_capability_probe_holds_lease_across_openlist_and_cookie_checks(self):
        def probe():
            self.change("drain")
            with self.assertRaises(drive_runtime.DrivePluginError) as caught:
                self.change("unload")
            self.assertEqual(caught.exception.status, 409)
            return True, "synthetic"
        self.openlist.return_value.check_write_capable.side_effect = probe
        result = self.runtime.probe_capability(main.operations_api.probe_capability)
        self.assertTrue(result["cookie_alive"])
        self.request.assert_called_once()
        self.change("unload")

    def test_auditor_skips_stopped_locked_share_and_checks_active_alternative(self):
        self.change("drain")
        cached = {
            "check_status": "valid_hd", "has_quark_source": 1, "is_4k": 0,
            "best_share_url": "https://pan.quark.cn/s/stopped", "best_share_title": "Sample",
            "checked_at": 0,
        }
        candidate = SimpleNamespace(share_url="https://pan.baidu.com/s/1alternative", name="Sample")
        service = Mock()
        service.resolve_share.return_value = "session", "share", []
        service.share_files.return_value = [{"fid": "synthetic-file"}]
        service.select_share_video.return_value = {"name": "Sample.1080p.mkv", "share": {}, "size": 1024}
        engine = auditor.VodAuditor(Mock(ol=None))
        with patch.object(auditor.db, "get_source_audit", return_value=cached), \
                patch.object(auditor.db, "is_dead_source", return_value=False), \
                patch.object(auditor.strm_manager, "library_search_identity", return_value=("Sample", ())), \
                patch.object(library_context, "episode_metadata", return_value={}), \
                patch("quark_vod.application.automation.season_preferences.get_season_preference", return_value=None), \
                patch.object(auditor.search_mod, "search_report", return_value={"results": [candidate], "configured": True}), \
                patch("quark_vod.engine.search.ranking.rank_candidates", return_value=[candidate]), \
                patch("quark_vod.engine.drives.drive_settings.effective", return_value={"enabled": True}), \
                patch("quark_vod.engine.transfer.transfer.TransferService.for_share", side_effect=[
                    UnsupportedDriveError("stopped"),
                    service,
                ]) as factory, \
                patch.object(auditor.db, "save_source_audit_batch") as save:
            complete, _is4k, _url, _status = engine._audit_targets("电影", "Sample", 0, [0], True)
        self.assertTrue(complete)
        self.assertEqual(factory.call_count, 2)
        self.assertEqual(service.share_files.call_count, 1)
        self.assertFalse(any(row.get("check_status") == "no_source" for row in save.call_args.args[3]) if save.called else False)

    def test_wishlist_removes_original_share_spans_without_removing_other_urls(self):
        cases = (
            ("https://pan.baidu.com/s/1bd?pwd=ab12", "https://pan.baidu.com/s/1bd#pwd=ab12"),
            ("https://www.alipan.com/s/ali?pwd=ab12", "https://alipan.com/s/ali#pwd=ab12"),
            ("https://anxia.com/s/abc#abcd", "https://115.com/s/abc#pwd=abcd"),
            ("https://cloud.189.cn/t/ct 提取码：ab12", "https://cloud.189.cn/t/ct#pwd=ab12"),
            ('<a href="https://pan.baidu.com/s/1bd?pwd=ab12&amp;">分享</a>', None),
        )
        item = {"id": 42, "cat": "电影", "title": "Sample", "year": "2026", "media_type": "movie"}
        with patch("quark_vod.engine.drives.drive_settings.effective", return_value={"enabled": True}), \
                patch.object(portal, "search_all", return_value=[item]) as search, \
                patch.object(portal.db, "upsert_staging_media"), \
                patch.object(portal, "_work", return_value={"folder": "Sample (2026)"}), \
                patch.object(portal, "_remember"), \
                patch.object(portal, "add_to_library", return_value={"job": "synthetic-job"}):
            for raw, expected in cases[:-1]:
                with self.subTest(raw=raw):
                    result = portal.submit_wishlist("Sample (2026) " + raw)
                    self.assertEqual(result["status"], "queued")
                    self.assertEqual(search.call_args.args[0], "Sample (2026)")
            result = portal.submit_wishlist(
                'Sample (2026) <a href="https://pan.baidu.com/s/1bd?pwd=ab12">分享</a><span>提取码</span>：ab12')
            self.assertEqual(result["status"], "queued")
            self.assertEqual(search.call_args.args[0], "Sample (2026)")
            result = portal.submit_wishlist(
                '<a href="https://pan.baidu.com/s/1bd?pwd=ab12">分享 提取码：ab12</a>')
            self.assertEqual(result["status"], "needs_title")
            result = portal.submit_wishlist("https://pan.baidu.com/s/1bd?pwd=ab12 提取码：ab12")
            self.assertEqual(result["status"], "needs_title")
            portal.submit_wishlist("Sample (2026) https://pan.baidu.com/s/1bd?pwd=ab12 https://other.invalid/article")
            self.assertIn("https://other.invalid/article", search.call_args.args[0])

    def test_cached_stopped_hint_is_rechecked_and_does_not_skip_other_drives(self):
        self.change("drain")
        cached = {
            "check_status": "valid_hd", "has_quark_source": 1, "is_4k": 0,
            "best_share_url": "https://pan.quark.cn/s/stopped", "best_share_title": "Sample",
            "checked_at": db.now(),
        }
        candidate = SimpleNamespace(share_url="https://pan.baidu.com/s/1alternative", name="Sample")
        service = Mock()
        service.resolve_share.return_value = "session", "share", []
        service.share_files.return_value = [{"fid": "synthetic-file"}]
        service.select_share_video.return_value = {"name": "Sample.1080p.mkv", "share": {}, "size": 1024}
        engine = auditor.VodAuditor(Mock(ol=None))
        from quark_vod.engine.transfer.transfer import TransferService
        select = TransferService.for_share

        def factory(url, *_args, **_kwargs):
            if url == cached["best_share_url"]:
                return select(url)
            return service

        with patch.object(auditor.db, "get_source_audit", return_value=cached), \
                patch.object(auditor.db, "is_dead_source", return_value=False), \
                patch.object(auditor.strm_manager, "library_search_identity", return_value=("Sample", ())), \
                patch.object(library_context, "episode_metadata", return_value={}), \
                patch("quark_vod.application.automation.season_preferences.get_season_preference", return_value=None), \
                patch.object(auditor.search_mod, "search_report",
                             return_value={"results": [candidate], "configured": True}) as search, \
                patch("quark_vod.engine.search.ranking.rank_candidates", return_value=[candidate]), \
                patch("quark_vod.engine.drives.drive_settings.effective", return_value={"enabled": True}), \
                patch("quark_vod.engine.transfer.transfer.TransferService.for_share", side_effect=factory), \
                patch.object(auditor.db, "save_source_audit_batch") as save:
            complete, _is4k, _url, status = engine._audit_targets("电影", "Sample", 0, [0], False)
        self.assertTrue(complete)
        self.assertNotEqual(status, "cached hints")
        search.assert_called_once()
        self.assertEqual(save.call_args.args[3][0]["best_share_url"], candidate.share_url)
        self.assertEqual(cached["check_status"], "valid_hd")
        self.assertEqual(cached["best_share_url"], "https://pan.quark.cn/s/stopped")

    def test_active_native_cached_hints_remain_usable_with_quark_stopped(self):
        self.change("drain")
        active = {
            "check_status": "valid_4k", "has_quark_source": 1, "is_4k": 1,
            "best_share_url": "https://pan.baidu.com/s/1active", "best_share_title": "Sample",
            "checked_at": db.now(),
        }
        stopped = dict(active, best_share_url="https://pan.quark.cn/s/stopped", is_4k=0)
        engine = auditor.VodAuditor(Mock(ol=None))
        with patch.object(auditor.db, "get_source_audit", return_value=active), \
                patch.object(auditor.db, "is_dead_source", return_value=False), \
                patch("quark_vod.engine.drives.drive_settings.effective", return_value={"enabled": True}), \
                patch.object(auditor.search_mod, "search_report") as search:
            self.assertEqual(engine._audit_targets("剧集", "Sample", 1, [2], False),
                             (True, True, "", "cached hints"))
        search.assert_not_called()
        service = Mock()
        service.resolve_share.return_value = "session", "share", []
        service.share_files.return_value = [{"fid": "synthetic-file"}]
        service.select_share_video.side_effect = lambda _files, _title, _season, episode, **_kwargs: (
            {"name": "Sample.2160p.mkv", "share": {}, "size": 1024} if episode == 2 else None)
        from quark_vod.engine.transfer.transfer import TransferService
        select = TransferService.for_share

        def factory(url, *_args, **_kwargs):
            return select(url) if url == stopped["best_share_url"] else service

        with patch.object(auditor.db, "get_source_audit", side_effect=[stopped, active]), \
                patch.object(auditor.db, "is_dead_source", return_value=False), \
                patch.object(auditor.strm_manager, "library_search_identity", return_value=("Sample", ())), \
                patch.object(library_context, "episode_metadata", return_value={}), \
                patch("quark_vod.application.automation.season_preferences.get_season_preference", return_value=None), \
                patch.object(auditor.search_mod, "search_report",
                             return_value={"results": [], "configured": True}), \
                patch("quark_vod.engine.search.ranking.rank_candidates", return_value=[]), \
                patch("quark_vod.engine.drives.drive_settings.effective", return_value={"enabled": True}), \
                patch("quark_vod.engine.transfer.transfer.TransferService.for_share", side_effect=factory), \
                patch.object(auditor.db, "save_source_audit_batch") as save:
            complete, _is4k, _url, _status = engine._audit_targets("剧集", "Sample", 1, [1, 2], False)
        self.assertFalse(complete)
        entries = {entry["episode"]: entry for entry in save.call_args.args[3]}
        self.assertNotIn(1, entries)
        self.assertEqual(entries[2]["best_share_url"], active["best_share_url"])
        self.assertEqual(entries[2]["has_quark_source"], 1)
        self.assertEqual(stopped["check_status"], "valid_4k")


if __name__ == "__main__":
    unittest.main()
