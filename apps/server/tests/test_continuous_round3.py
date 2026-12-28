"""Round 3 regressions for the adversarial audit fixes.

Every case uses synthetic state and local paths. No live service or media
directory is read by this file.
"""

from contextlib import nullcontext
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch


ROOT = tempfile.TemporaryDirectory(prefix="round3-suite-")
os.environ.update(
    VOD_BASE_DIR=ROOT.name,
    VOD_DATA_DIR=ROOT.name + "/data",
    VOD_STATE_DB=ROOT.name + "/data/state.db",
    VOD_ENV_FILE="",
    AI_PARSE_ENABLED="0",
    SELFHEAL_ENABLED="0",
    VOD_JELLYFIN_ENABLED="0",
)
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from quark_vod.application.playback import coordinator
from quark_vod.infrastructure.storage import private
from quark_vod.infrastructure.config import config
sys.path.insert(0, str(Path(__file__).resolve().parent))
import transfer_fixtures as history
from quark_vod.infrastructure.database import db
from quark_vod.api.media import media_api
from quark_vod.infrastructure.cache import media_cache
from quark_vod.workers.maintenance import quark_owner_backfill as owners# noqa: E402
from quark_vod.engine.quality import share_profile# noqa: E402
from quark_vod.integrations.hometheater import daily_update_and_prune as daily  # noqa: E402
from quark_vod.application.cinema import catalog, library  # noqa: E402


class Round3State(unittest.TestCase):
    def setUp(self):
        db.close()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=ROOT.name)))
        self.library_root = self.root / "cinema"
        self.state = self.root / "data" / "state.db"
        self.enterContext(
            patch.multiple(
                config,
                DATA_DIR=str(self.root / "data"),
                STATE_DB=str(self.state),
                CINEMA2_DIR=str(self.library_root),
                VOD_JELLYFIN_ENABLED=False,
            )
        )
        self.enterContext(
            patch.multiple(
                daily,
                DATA_DIR=str(self.root / "data"),
                CINEMA2=str(self.library_root),
                QUARK_DB=str(self.state),
            )
        )
        self.con = db.init_db()
        self.addCleanup(db.close)


class DomainATests(Round3State):
    def test_a1_removes_database_maps_before_disk_and_stops_after_failure(self):
        target = self.library_root / "剧集" / "待删"
        target.mkdir(parents=True)
        order = []
        with patch.object(daily, "_require_state_db"), \
                patch.object(daily, "is_item_active_or_done", return_value=False), \
                patch.object(daily, "_live_protection", return_value=False), \
                patch.object(
                    daily.vod_db,
                    "remove_strm_maps_below",
                    side_effect=lambda path, con: order.append("db"),
                ), \
                patch.object(
                    daily.shutil,
                    "rmtree",
                    side_effect=lambda path: order.append("disk"),
                ):
            self.assertTrue(daily._prune_pending(str(target), "剧集", "待删"))
        self.assertEqual(order, ["db", "disk"])

        cat_dir = self.library_root / "剧集"
        for name in ("甲", "乙", "丙"):
            (cat_dir / name).mkdir(parents=True)
        calls = []

        def failing_remove(path, cat, title):
            calls.append(title)
            if len(calls) == 1:
                Path(path).rmdir()
                raise OSError("synthetic rmtree failure after removal")
            return True

        with patch.object(daily, "get_item_year", return_value=2026), \
                patch.object(daily, "is_item_active_or_done", return_value=False), \
                patch.object(daily, "_eviction_rank", return_value=(False, 0, 0, "x")), \
                patch.object(daily, "_prune_pending", side_effect=failing_remove), \
                patch.object(daily, "log"):
            with self.assertRaises(RuntimeError):
                daily.prune_category("剧集", (), limit=1, current_year=2026)
        self.assertEqual(len(calls), 1)

    def test_a2_pending_done_claim_is_intent_and_folder_id_is_rechecked_uncached(self):
        row_id = history.seed(
            "剧集", "待保存", 1, 1, status="done", pan_type="quark",
            remote_path="/root/video.mkv", save_target="/root/video.mkv",
        )
        service = SimpleNamespace(paths=SimpleNamespace(write=lambda value: value))
        with patch.object(owners.drive_owners, "_location", return_value=(str(self.root / "owners"), "")), \
                patch.object(private, "open_directory", return_value=None):
            claims = owners._Claims(self.con, service, None)
        self.assertIn("/root/video.mkv", claims.intent_paths)
        self.assertNotIn("/root/video.mkv", claims.done_paths)
        self.assertEqual(
            claims.classify("/root/video.mkv", {"fid": "fid", "size": 1}, {}),
            "unresolved_intent_match",
        )
        self.assertGreater(row_id, 0)

        parent = "/root"
        drive = SimpleNamespace(_path_fids={parent: "cached"})
        drive.folder_id = Mock(side_effect=["folder", "folder"])
        inspect_service = SimpleNamespace(drive=drive, list_remote=lambda parent: [])
        row = {
            "id": 1,
            "remote_path": "/root/video.mkv",
            "file_size": 10,
            "save_file_fid": "fid",
        }
        with patch.object(owners, "_remote", return_value="/root/video.mkv"), \
                patch.object(owners, "pending_save", return_value=False), \
                patch.object(owners, "valid_remote_id", return_value=True), \
                patch.object(owners.drive_owners, "folder_identity", return_value="folder"), \
                patch.object(owners.drive_owners, "verify_destination"), \
                patch.object(owners.cleanup, "exact_remote_file", return_value={"fid": "fid"}):
            owners._inspect(inspect_service, row, {"binding": True}, None, adopt_legacy=False)
        self.assertNotIn(parent, drive._path_fids)
        self.assertEqual(drive.folder_id.call_count, 2)

    def test_a3_explicit_unpin_requires_same_subscription_identity_and_subscribed_pin_has_no_cross_id_scope(self):
        db.pin_item("动漫", "星河", reason="manual")
        pin_id = self.con.execute("SELECT id FROM user_pinned").fetchone()[0]
        with self.assertRaises(db.PinConflict) as conflict:
            db.unpin_item("动漫", "星河 (OVA)", pin_id=pin_id)
        self.assertEqual(conflict.exception.code, "lifecycle_changed")
        with self.con:
            self.con.execute("DELETE FROM user_pinned")

        db.upsert_airing_calendar(
            21, "动漫", "星河", 1, "2027-01-01",
            is_user_watching=True, pin_subscription=True,
        )
        self.assertTrue(db.has_scoped_watch_interest("动漫", "任意标题", 21))
        self.assertFalse(db.has_scoped_watch_interest("动漫", "星河 (2027)", 22))

    def test_a4_preserve_progress_keeps_non_empty_staging_metadata(self):
        db.upsert_staging_media(
            42, "动漫", "星河", "2026", "tv", popularity=8.5,
            release_date="2026-01-02", status="done",
        )
        saved = db.upsert_staging_media(
            42, "动漫", "星河", "", "tv", popularity=0,
            release_date="", status="pending", preserve_progress=True,
        )
        self.assertEqual(
            (saved["year"], saved["release_date"], saved["popularity"]),
            ("2026", "2026-01-02", 8.5),
        )

    def test_a5_cache_write_errors_do_not_break_hit_or_live_profile(self):
        cached = {"status": "ok", "files": [], "scan_season": None, "truncated": False}
        with patch.object(share_profile, "get_cached_profile", return_value=cached), \
                patch.object(share_profile, "_touch", side_effect=sqlite3.OperationalError("busy")):
            self.assertEqual(
                share_profile._reusable_profile("https://pan.quark.cn/s/cache", ("cache",), False),
                cached,
            )

        transfer = SimpleNamespace(
            resolve_share=lambda url: ("token", "pwd", []),
            walk_share_tree=lambda *args, **kwargs: {"status": "ok", "files": []},
        )
        inspect = share_profile.inspect_share_profile.__wrapped__
        with patch.object(share_profile, "_cache_path", return_value=self.root / "cache.db"), \
                patch.object(share_profile, "_key", return_value=("pwd", "hash")), \
                patch.object(share_profile, "get_cached_profile", return_value=None), \
                patch.object(share_profile, "_store_profile", side_effect=sqlite3.OperationalError("read-only")):
            profile = inspect(transfer, "https://pan.quark.cn/s/live", timeout=1)
        self.assertEqual(profile["status"], "ok")


class DomainBTests(Round3State):
    def setUp(self):
        super().setUp()
        self.runtime = self.enterContext(coordinator.Playback())

    def _season_work(self):
        return {
            "item": {"id": 42, "cat": "剧集", "title": "星河", "media_type": "tv"},
            "folder": "星河",
            "season": 1,
            "detail": {"name": "星河", "seasons": [{"season_number": 1}]},
            "variant": "",
        }

    def test_b1_conflicting_nfo_is_rechecked_under_lock_before_any_episode_write(self):
        root = self.library_root / "剧集" / "星河 (2026)"
        candidate = SimpleNamespace(share_url="https://pan.quark.cn/s/season", name="星河")
        transfer = SimpleNamespace(
            match_share_videos=Mock(return_value=[{"fid": "f", "path": "S01E01.mkv", "size": 10}]),
            is_ready=Mock(return_value=True),
        )
        source_context = SimpleNamespace(with_episode=lambda episode: object())
        checks = Mock(side_effect=[False, ValueError("conflicting nfo")])
        register = Mock()
        with patch.object(library, "CINEMA2", str(self.library_root)), \
                patch.object(library, "_tmdb", return_value={"episodes": [{"episode_number": 1, "name": "E1", "air_date": "2026-01-01"}]}), \
                patch.object(library, "_recall", return_value=None), \
                patch.object(library, "_remember"), \
                patch.object(library.tmdb_populate, "is_episode_aired", return_value=True), \
                patch.object(library, "_source_context", return_value=source_context), \
                patch.object(library, "_aliases", return_value=[]), \
                patch.object(library, "_share_service", return_value=transfer), \
                patch.object(library, "video_quality_hint", return_value={"tier": "1080p", "label": "1080p", "level": "1080p"}), \
                patch.object(library, "has_work_nfo", checks), \
                patch.object(library, "_register_pending", register), \
                patch.object(library, "_pending_entry_lock", return_value=nullcontext()):
            with self.assertRaises(ValueError):
                library._sync_season_entries(
                    root, self._season_work(), candidate,
                    profile={"status": "ok", "files": [{"file_name": "S01E01.mkv"}], "dirs": []},
                )
        self.assertEqual(checks.call_count, 2)
        register.assert_not_called()

    def test_b1_cache_miss_inspection_uses_shared_slot_and_drive_operation(self):
        transfer = SimpleNamespace(is_ready=Mock(return_value=True))
        candidate = SimpleNamespace(share_url="https://pan.quark.cn/s/season", name="星河")
        slot = Mock(return_value=nullcontext())
        lease = Mock(return_value=nullcontext())
        with patch.object(library, "_tmdb", return_value={"episodes": [{"episode_number": 1, "air_date": "2026-01-01"}]}), \
                patch.object(library, "_recall", return_value=None), \
                patch.object(library, "_remember"), \
                patch.object(library.tmdb_populate, "is_episode_aired", return_value=True), \
                patch.object(library, "_share_service", return_value=transfer), \
                patch.object(library.share_profile, "get_cached_profile", return_value=None), \
                patch.object(library.share_profile, "inspect_share_profile", return_value={"status": "error", "files": []}), \
                patch.object(library, "_inspection_slot", slot), \
                patch.object(library, "operation", lease):
            result = library._sync_season_entries(
                self.library_root / "剧集" / "星河 (2026)",
                self._season_work(), candidate, profile=None,
            )
        self.assertEqual(result["populated_count"], 0)
        slot.assert_called_once_with()
        lease.assert_called_once_with(transfer)

    def test_b2_size_mismatch_discards_scope_and_small_slots_disable_prefetch(self):
        store = media_cache._BlockStore(1024, 300)
        scope = (0, "identity", "url", 0)
        store.put(scope + (0,), b"a", 10)
        store.put(scope + (1,), b"b", 20)
        store.discard_scope(scope)
        self.assertEqual(store.entries, {})

        cache = media_cache.RangeCache(block_size=4, max_bytes=1024, fetch_slots=3, prefetch_blocks=1)
        self.addCleanup(cache.close)
        cache._store.put((0, "v", "url", 0, 0), b"old", 10)
        with patch.object(cache, "_fetch", return_value=(b"new!", 20)):
            cache.block("v", "url", 0, 1)
        self.assertNotIn((0, "v", "url", 0, 0), cache._store.entries)
        self.assertIn((0, "v", "url", 0, 1), cache._store.entries)

        for slots in (1, 2):
            small = media_cache.RangeCache(block_size=4, max_bytes=1024, fetch_slots=slots)
            self.addCleanup(small.close)
            self.assertIsNone(small._prefetch_slots)
            self.assertEqual(small.prefetch_blocks, 0)

    def test_b2_known_416_evicts_the_same_media_scope(self):
        cache = media_cache.RangeCache(block_size=4, max_bytes=1024, fetch_slots=3)
        self.addCleanup(cache.close)
        scope = (0, "v", "url", 0)
        cache._store.put(scope + (0,), b"old", 12)
        with patch.object(cache, "block", side_effect=media_cache.cleaner.CleanStreamError(416, "bad")):
            with self.assertRaisesRegex(media_cache.cleaner.CleanStreamError, "media size mismatch"):
                cache._resolve_range("v", "url", 0, (0, None), 20, 0)
        self.assertNotIn(scope + (0,), cache._store.entries)

    def test_b3_variety_summary_survives_conflicting_library_folder(self):
        item = {"id": 42, "media_type": "tv", "name": "综艺星河", "first_air_date": "2026-01-01"}
        with patch.object(catalog, "guess_category", return_value="综艺"), \
                patch.object(catalog, "_library_folder", side_effect=ValueError("conflict")), \
                patch.object(catalog.tmdb_populate, "sanitize", return_value="综艺星河"), \
                patch.object(catalog.tmdb_populate, "fmt_title", return_value="综艺星河"), \
                patch.object(catalog.tmdb_populate, "fmt_date", return_value="2026"):
            summary = catalog._summary(item)
        self.assertEqual(summary["cat"], "综艺")

    def test_b4_discovery_uses_library_metadata_ssot(self):
        folder = self.library_root / "剧集" / "星河 (2026)"
        folder.mkdir(parents=True)
        (folder / "entry.strm").write_text("pending")
        (folder / "tvshow.nfo").write_text("<tvshow><tmdbid>42</tmdbid></tvshow>")
        history.seed("剧集", folder.name, 1, 1, status="done", remote_path="/saved.mkv")
        with patch.object(catalog, "CINEMA2", str(self.library_root)), \
                patch.object(catalog, "_tmdb", return_value={"results": []}):
            self.assertEqual(catalog.discovery()["saved"], [])

    def test_b5_explicit_episode_zero_rejects_tv_and_selects_only_explicit_movie(self):
        db.save_strm_map("剧集", "星河", 1, 1, str(self.root / "s1e1.strm"))
        self.assertFalse(
            coordinator._resolve_strm_row(
                "剧集", "星河", 1, 0, season_explicit=True, episode_explicit=True,
            )[3]
        )
        db.save_strm_map("电影", "电影名", 0, 0, str(self.root / "movie.strm"))
        resolved = coordinator._resolve_strm_row("电影", "电影名", 0, 0, episode_explicit=True)
        self.assertEqual(resolved, ("电影", 0, 0, True))

        trigger = Mock(return_value=(True, "started"))
        with patch.object(self.runtime, "trigger_preheat_task", trigger):
            media_api.preheat(
                cat="", t="", s=None, e=None, variant="",
                body={"title": "星河", "s": 1, "e": 0},
                playback=self.runtime,
            )
        self.assertTrue(trigger.call_args.kwargs["episode_explicit"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
