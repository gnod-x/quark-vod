"""Offline regressions for frozen ownership, season delivery and exact work identity."""

import json
from pathlib import Path
import sqlite3
import stat
import sys
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_continuous_round1_track_a as fixtures

from quark_vod.application.playback import coordinator
from quark_vod.infrastructure.config import config
sys.path.insert(0, str(Path(__file__).resolve().parent))
import transfer_fixtures as history
from quark_vod.infrastructure.database import coordination, db
from quark_vod.engine.drives import drive_owners
from quark_vod.engine.matching import source_selection
from quark_vod.workers.maintenance import quark_owner_backfill as owners
from quark_vod.api.admin import transfer_admin_api as admin
from quark_vod.integrations.hometheater import daily_update_and_prune as daily
from quark_vod.integrations.hometheater import tmdb_populate as tm, vod_automation as vod
from quark_vod.application.cinema import catalog, library
from quark_vod.domain.transfer_errors import TransferNotReady


class FrozenAdoptionTests(fixtures.QuarkFixture):
    command = ("drives", "backfill-quark-owners", "--json", "--adopt-legacy")

    def preview(self, **kwargs):
        return owners.backfill_quark_owners(adopt_legacy=True, **kwargs)

    def apply(self, digest, **kwargs):
        return owners.backfill_quark_owners(
            dry_run=False, adopt_legacy=True, expected_digest=digest, **kwargs,
        )

    def test_batch_of_38_unowned_transfers_is_frozen_and_verified_individually(self):
        rows = [
            self.transfer(f"历史记录-{n}", self.file(f"vod_{n}", f"fid-{n}"))
            for n in range(38)
        ]
        self.assertEqual(owners.backfill_quark_owners()["reasons"], {"missing_owner_evidence": 38})
        plan = self.preview()
        self.assertEqual((plan["eligible"], plan["applied"]), (38, 0))
        self.tree[self.remote].reverse()
        applied = self.apply(plan["adoption_digest"])
        self.assertEqual((applied["applied"], applied["rejected"]), (38, 0))
        self.assertEqual(applied["reconciliation"]["owned_done"], {"count": 38, "bytes": 3800})
        for n, row in enumerate(rows):
            self.assertEqual(drive_owners.deletion_fid(row, self.service), f"fid-{n}")

    def test_strict_by_default_then_exact_frozen_apply_and_replay(self):
        path = self.file("vod_legacy", "native-movie")
        legacy = self.transfer("旧片", self.service.paths.play(path), pan_type="")
        partial = self.transfer("仅账号", self.file("vod_partial", "native-other"))
        drive_owners.bind(partial["id"], self.service)
        original = self.owner_path(partial).read_bytes()
        for dry in (True, False):
            report = owners.backfill_quark_owners(dry_run=dry)
            self.assertFalse(report["adopt_legacy"])
            self.assertEqual(report["adoption_digest"], "")
            self.assertEqual(report["reasons"], {"missing_owner_evidence": 1, "missing_target_evidence": 1})
            self.assertEqual(report["applied"], 0)

        plan = self.cli_json(*self.command, "--dry-run")
        self.assertTrue(plan["adopt_legacy"])
        self.assertEqual((plan["eligible"], plan["applied"]), (2, 0))
        digest = plan["adoption_digest"]
        self.assertRegex(digest, r"^[0-9a-f]{64}$")
        self.assertEqual(self.preview()["adoption_digest"], digest)
        for private in ("native-movie", "旧片", path, "offline-fixture"):
            self.assertNotIn(private, json.dumps(plan, ensure_ascii=False))
        self.assertFalse(self.owner_path(legacy).exists())
        self.assertEqual(self.owner_path(partial).read_bytes(), original)
        with self.assertRaises(TransferNotReady):
            drive_owners.deletion_fid(legacy, self.service)
        with coordination.playback_lease():
            self.cli_json(*self.command, "--apply", "--expected-digest", digest, status=1)
        self.assertFalse(self.owner_path(legacy).exists())

        report = self.cli_json(*self.command, "--apply", "--expected-digest", digest)
        self.assertEqual((report["applied"], report["rejected"]), (2, 0))
        self.assertEqual(report["adoption_digest"], digest)
        for row, fid in ((legacy, "native-movie"), (partial, "native-other")):
            self.assertEqual(stat.S_IMODE(self.owner_path(row).stat().st_mode), 0o600)
            self.assertEqual(drive_owners.deletion_fid(row, self.service), fid)
            self.assertEqual(dict(db.get_transfer_by_id(row["id"])), row)
        replay = self.cli_json(*self.command, "--apply", "--expected-digest", digest, status=1)
        self.assertEqual(replay["code"], "digest_mismatch")
        self.assertEqual((replay["already_owned"], replay["adoption_digest"]), (2, ""))

    def test_invalid_consent_is_rejected_before_drive_or_db_inspection(self):
        for digest in (None, "", "a" * 63, "a" * 65, "A" * 64, "z" * 64):
            with self.subTest(digest=digest):
                args = () if digest is None else ("--expected-digest", digest)
                self.invalid_cli(*self.command, "--apply", *args)
                message = "--adopt-legacy --apply requires --expected-digest from dry-run"
                with self.assertRaisesRegex(ValueError, message):
                    self.apply(digest)
        self.invalid_cli("drives", "backfill-quark-owners", "--expected-digest", "a" * 64)
        with self.assertRaisesRegex(ValueError, "requires --adopt-legacy"):
            owners.backfill_quark_owners(expected_digest="a" * 64)
        self.factory.assert_not_called()

    def test_digest_guards_the_whole_batch_before_the_first_owner_write(self):
        self.transfer("第一部", self.file("vod_first", "first"))
        last = self.transfer("最后一部", self.file("vod_last", "last"))
        parent = last["remote_path"].rsplit("/", 1)[0]
        digest = self.preview()["adoption_digest"]
        bind = self.mock(drive_owners, "bind", side_effect=AssertionError("premature publication"))

        def mismatch(expected):
            report = self.apply(expected)
            self.assertEqual((report["code"], report["applied"]), ("digest_mismatch", 0))
            bind.assert_not_called()
            self.assertFalse((self.root / "drive-owners").exists())

        mismatch("0" * 64)
        with patch.dict(self.tree[parent][0], fid="new-object"):
            mismatch(digest)
        with patch.dict(self.folders, {parent: "other-folder"}):
            mismatch(digest)
        with patch.object(self.service.drive, "account_scope", return_value="another-account"):
            mismatch(digest)
        with self.con:
            self.con.execute("UPDATE transfers SET title='改名' WHERE id=?", (last["id"],))
        mismatch(digest)
        with self.con:
            self.con.execute("UPDATE transfers SET status='cleaned' WHERE id=?", (last["id"],))
        mismatch(digest)

    def test_all_native_and_recorded_claims_participate_before_eligibility(self):
        for slot in ("a", "b"):
            self.transfer(slot, self.file("vod_" + slot, "same-object"))
        self.transfer("占用", self.file("vod_claim", "claimed"))
        self.transfer("保存中", None, status="saving", save_file_fid="claimed")
        path = self.file("vod_nested", "nested")
        self.transfer("子文件", path)
        self.transfer("未决目录", None, status="saving", save_target=self.service.paths.play(path.rsplit("/", 1)[0]))
        retained = self.file("vod_retained", "current-fid")
        self.transfer("旧路径", retained, status="cleaned")
        self.transfer("仍在引用", retained)
        self.transfer("历史引用", self.file("vod_again", "restored"))
        detached = self.transfer("旧库对象", self.file("vod_prior", "restored"))
        self.bind(detached, "restored")
        with self.con:
            self.con.execute("DELETE FROM transfers WHERE id=?", (detached["id"],))
        plan = self.preview()
        self.assertEqual(plan["reasons"], {"conflicting_claim": 6})
        self.assertEqual((plan["eligible"], plan["adoption_digest"]), (0, ""))

    def test_invalid_targets_and_partial_evidence_cannot_be_adopted(self):
        self.transfer("根外", "/other/video.mkv")
        self.transfer("越界", self.remote + "/../file.mkv")
        self.transfer("无大小", self.file("vod_zero", "zero"), file_size=0)
        self.transfer("大小变化", self.file("vod_size", "size", size=101))
        self.transfer("无编号", self.file("vod_bad", None))
        self.transfer("意图", self.file("vod_save", "save"), save_task_id="pending")
        self.transfer("仅编号", self.file("vod_fid", "target"), save_file_fid="target")
        self.transfer("不是文件", self.file("vod_dir", "directory"))
        self.tree[self.remote + "/vod_dir"][0]["is_dir"] = True
        self.transfer("不完整", self.file("vod_list", "list"))
        self.tree[self.remote + "/vod_list"].append({"name": "../bad"})
        self.transfer("重名", self.file("vod_dup", "left"))
        self.file("vod_dup", "right")
        self.transfer("缺父目录", self.file("vod_parent", "parent"))
        self.folders[self.remote + "/vod_parent"] = "0"
        wrong = self.transfer("目录已换", self.file("vod_moved", "moved"))
        drive_owners.bind(wrong["id"], self.service)
        drive_owners.bind_destination(wrong, self.service, self.remote + "/vod_moved", "old-folder")
        other = self.transfer("不同账号", self.file("vod_account", "other"))
        with patch.object(self.service.drive, "account_scope", return_value="another-account"):
            drive_owners.bind(other["id"], self.service)
        plan = self.preview()
        self.assertEqual(plan["scanned"], 13)
        self.assertEqual((plan["eligible"], plan["rejected"]), (0, 13))
        self.assertEqual(plan["reasons"]["owner_unconfirmed"], 2)
        self.assertEqual(plan["reasons"]["missing_owner_evidence"], 1)
        self.assertEqual(plan["adoption_digest"], "")

    def test_archive_scope_destination_and_target_evidence_cannot_be_overridden(self):
        root = self.root / "backup"
        for mode in ("scope", "folder", "object"):
            remote = self.file("vod_" + mode, mode)
            row = self.transfer(mode, remote)
            if mode == "scope":
                with patch.object(self.service.drive, "account_scope", return_value="different-account"):
                    drive_owners.bind(row["id"], self.service)
            elif mode == "folder":
                drive_owners.bind(row["id"], self.service)
                drive_owners.bind_destination(row, self.service, remote.rsplit("/", 1)[0], "stale")
            else:
                self.bind(row, "prior-fid")
            src = self.owner_path(row)
            directory = root / src.parent.name
            directory.mkdir(parents=True, exist_ok=True)
            src.rename(directory / src.name)
        report = self.preview(owner_backup_dir=root)
        self.assertEqual(report["eligible"], 0)
        self.assertEqual(report["reasons"], {
            "backup_scope_mismatch": 1, "owner_unconfirmed": 1, "fid_mismatch": 1,
        })

    def test_live_row_and_parent_must_remain_stable_during_inspection(self):
        row = self.transfer("变化", self.file("vod_row", "row"))
        self.transfer("父目录", self.file("vod_folder", "folder"))

        def listing(parent):
            if parent.endswith("/vod_row"):
                with self.con:
                    self.con.execute("UPDATE transfers SET file_size=200 WHERE id=?", (row["id"],))
            if parent.endswith("/vod_folder"):
                self.folders[parent] = "replaced"
            return self.tree[parent]

        self.listing.side_effect = listing
        self.assertEqual(self.preview()["reasons"], {"transfer_changed": 1, "folder_changed": 1})

    def test_final_reinspection_refuses_new_fid_or_folder_and_rollback_restores_partial_owner(self):
        row = self.transfer("旧片", self.file("vod_check", "original"))
        parent = row["remote_path"].rsplit("/", 1)[0]
        digest = self.preview()["adoption_digest"]
        for field in ("fid", "folder"):
            calls = 0

            def listing(path):
                nonlocal calls
                if path == parent:
                    calls += 1
                    if calls == 2:
                        if field == "fid":
                            return [dict(self.tree[path][0], fid="replaced")]
                        self.folders[path] = "replaced"
                return self.tree[path]

            with self.subTest(field=field), patch.dict(self.folders), patch.object(
                self.service, "list_remote", side_effect=listing,
            ):
                result = self.apply(digest)
                self.assertEqual((result["applied"], result["rejected"]), (0, 1))
                self.assertFalse(self.owner_path(row).exists())

        for partial in (False, True):
            if partial:
                drive_owners.bind(row["id"], self.service)
                original = self.owner_path(row).read_bytes()
            plan = self.preview()
            with patch.object(drive_owners, "deletion_fid", side_effect=TransferNotReady("changed")):
                self.assertEqual(self.apply(plan["adoption_digest"])["applied"], 0)
            if partial:
                self.assertEqual(self.owner_path(row).read_bytes(), original)
            else:
                self.assertFalse(self.owner_path(row).exists())


class CalendarAuthorizationTests(fixtures.IsolatedState):
    cat = "国产剧集"
    title = "镜湖 (2025)"

    def seed(self, ident=42):
        item = {"id": ident, "name": "镜湖"}
        detail = {"status": "Returning Series", "seasons": [{"season_number": 2, "episode_count": 4}]}
        vod.seed_calendar(item, detail, self.cat, self.title)
        return self.con.execute(
            "SELECT is_user_watching FROM airing_calendar WHERE tmdb_id=? AND season=2", (ident,),
        ).fetchone()[0]

    def test_saved_movie_automatic_markers_and_other_category_pins_never_authorize_tv(self):
        history.seed("电影", self.title, 0, 0, status="done", remote_path="/saved.mkv")
        db.pin_item("电影", self.title, "manual")
        db.pin_item(self.cat, self.title, "played")
        broad = self.mock(daily, "get_protected_titles", db.ProtectedTitles([self.title]))
        self.assertFalse(self.seed())
        broad.assert_not_called()
        db.pin_item(self.cat, self.title, "manual")
        self.assertTrue(self.seed(43))
        self.assertFalse(self.seed(42), "discovery must not replace a prior calendar decision")

    def test_watching_an_earlier_season_authorizes_a_new_season(self):
        db.upsert_airing_calendar(42, self.cat, self.title, 1, "2025-01-01", is_user_watching=True)
        self.assertTrue(self.seed())

    def test_global_protection_and_a_matching_id_in_another_category_are_not_consent(self):
        db.pin_item("", self.title, "manual")
        self.assertTrue(db.is_pinned(self.title, self.cat))
        self.assertFalse(self.seed(41))
        db.upsert_airing_calendar(42, "综艺", self.title, 1, "2025-01-01", is_user_watching=True)
        self.assertTrue(db.is_pinned(self.title, self.cat, watching_tmdb_id=42))
        self.assertFalse(self.seed(42))

    def test_jellyfin_only_authorizes_favorite_or_unfinished_series_items(self):
        self.enterContext(patch.object(config, "VOD_JELLYFIN_ENABLED", True))
        with sqlite3.connect(self.jellyfin) as jf:
            jf.executescript("""
                CREATE TABLE BaseItems(Id INTEGER, Type TEXT, Name TEXT, SeriesName TEXT);
                CREATE TABLE UserData(
                    ItemId INTEGER, IsFavorite INTEGER, PlaybackPositionTicks INTEGER, Played INTEGER
                );
            """)
            for kind, name, parent, favorite, position, played, authorized in (
                ("Movie", "镜湖", None, 1, 0, 0, False),
                ("MediaBrowser.Controller.Entities.Movies.Movie", "镜湖", "镜湖", 0, 9, 0, False),
                ("Audio", "镜湖", "镜湖", 1, 0, 0, False),
                ("Episode", "镜湖", "另一部", 1, 0, 0, False),
                ("Episode", "分集", "镜湖", 0, 9, 1, False),
                ("Series", "镜湖 (2024)", None, 1, 0, 0, False),
                ("Series", "镜湖", None, 1, 0, 1, True),
                ("Season", "第二季", "镜湖", 1, 0, 0, True),
                ("MediaBrowser.Controller.Entities.TV.Episode", "分集", "镜湖（2025）", 0, 9, None, True),
            ):
                with self.subTest(kind=kind, name=name, parent=parent, position=position):
                    jf.execute("DELETE FROM BaseItems")
                    jf.execute("DELETE FROM UserData")
                    jf.execute("INSERT INTO BaseItems VALUES(1,?,?,?)", (kind, name, parent))
                    jf.execute("INSERT INTO UserData VALUES(1,?,?,?)", (favorite, position, played))
                    jf.commit()
                    with self.con:
                        self.con.execute("DELETE FROM airing_calendar")
                    self.assertEqual(self.seed(), authorized)
                    self.assertFalse(vod._auto_watch_authorized(self.cat, "镜湖 (OVA)", 43))
        with patch.object(config, "VOD_JELLYFIN_ENABLED", False):
            self.assertFalse(vod._auto_watch_authorized(self.cat, self.title, 43))

    def test_missing_unreadable_or_disabled_data_does_not_grant_consent(self):
        with patch.object(config, "VOD_JELLYFIN_ENABLED", True):
            self.assertFalse(self.seed())
            self.assertFalse(self.jellyfin.exists())
            self.jellyfin.write_bytes(b"invalid database")
            self.assertFalse(self.seed(43))
        with patch.object(db, "is_pinned", side_effect=sqlite3.OperationalError()):
            self.assertFalse(self.seed(44))


class AiringDeliveryTests(fixtures.IsolatedState):
    cat = "国产剧集"
    title = "镜湖 (2025)"
    ident = 42
    season = 2

    def setUp(self):
        self.runtime = self.enterContext(coordinator.Playback())
        super().setUp()
        self.item = {"id": self.ident, "name": "镜湖", "first_air_date": "2025-01-01"}
        self.detail = dict(self.item, status="Returning Series", seasons=[
            {"season_number": number, "episode_count": 1} for number in (1, 2)
        ])
        self.directory = self.library / self.cat / self.title
        self.enterContext(patch.object(library, "CINEMA2", str(self.library)))
        self.mock(tm, "read_tmdb_key", "fixture")
        self.mock(tm, "tmdb_object", side_effect=self.tmdb)
        self.mock(tm, "download_poster")
        self.mock(tm, "download_fanart")
        self.source = self.mock(vod, "source_evidence", {"found": {1: {}}, "complete": True})
        self.playback = self.mock(coordinator.Playback, "resolve_playback")
        self.request = self.mock(library, "_jf_request", {"Items": [], "TotalRecordCount": 0})

    def tmdb(self, url, field):
        if field == "seasons":
            return self.detail
        self.assertEqual(field, "episodes")
        number = int(url.split("/season/")[1].split("?")[0])
        return {
            "season_number": number,
            "episodes": [{"season_number": number, "episode_number": 1, "air_date": "2025-01-01"}],
        }

    def calendar(self, *, refresh=False, episode=None):
        row = db.upsert_airing_calendar(
            self.ident, self.cat, self.title, self.season, "2025-01-01",
            is_user_watching=True, metadata={"item": self.item},
        )
        db.update_airing_delivery(
            self.ident, self.season, attempted_at=None, revision=row["revision"],
            refresh_pending=refresh, preheat_episode=episode,
        )
        return db.list_airing_calendar()[0]

    def stage(self):
        db.upsert_staging_media(
            self.ident, self.cat, self.title, 2025, "tv", status="pending", next_check_at=123,
            metadata={"item": self.item, "detail": self.detail, "source_scans": {"1": [13, 4], "2": [7, 3]}},
        )
        return db.update_staging_media(self.ident, "tv", retry_count=6)

    def assert_staging_unchanged(self, before):
        after, = db.list_staging_media(status=None)
        for key in ("status", "retry_count", "next_check_at"):
            self.assertEqual(after[key], before[key])
        self.assertEqual(after["metadata"]["source_scans"], before["metadata"]["source_scans"])

    def test_missing_directory_is_republished_then_notified_and_preheated(self):
        self.calendar(refresh=True, episode=1)
        before = self.stage()
        self.assertFalse(self.directory.exists())
        with patch.object(vod, "refresh_series", wraps=vod.refresh_series) as refresh:
            stats = vod.airing_chase()
        self.assertEqual((stats["added"], stats["errors"]), (1, 0))
        self.assertEqual(refresh.call_count, 2)
        path = Path(db.get_strm_path(self.cat, self.title, self.season, 1))
        self.assertTrue(vod._present_entry(path, self.cat, self.title, self.season, 1))
        self.assertTrue((self.directory / "tvshow.nfo").is_file())
        self.assertEqual(self.request.call_count, 2)
        self.assertEqual(self.request.call_args.args[0], "/Library/Media/Updated")
        self.playback.assert_called_once()
        self.assertEqual(self.playback.call_args.args[0].args, (self.cat, self.title, 2, 1))
        row, = db.list_airing_calendar()
        self.assertFalse(row["refresh_pending"])
        self.assertIsNone(row["preheat_episode"])
        self.assert_staging_unchanged(before)
        self.assertIsNone(db.get_strm_path(self.cat, self.title, 1, 1))

    def test_missing_strms_retry_after_publication_even_without_new_entries(self):
        self.calendar(refresh=True, episode=1)
        self.directory.mkdir(parents=True)
        tm.gen_tv_nfo(str(self.directory), self.item, self.detail)
        self.source.return_value = {"found": {}, "complete": False}
        with patch.object(vod, "refresh_series", wraps=vod.refresh_series) as refresh:
            stats = vod.airing_chase()
        self.assertEqual(refresh.call_count, 2)
        self.source.assert_called_once()
        self.assertEqual(stats["errors"], 1)
        self.assertTrue(stats["partial"])
        row, = db.list_airing_calendar()
        self.assertTrue(row["refresh_pending"])
        self.assertEqual(row["preheat_episode"], 1)
        self.playback.assert_not_called()
        self.request.assert_not_called()

    def test_missing_show_nfo_with_intact_episodes_is_repaired_without_resaving(self):
        self.calendar()
        self.assertEqual(vod.airing_chase()["added"], 1)
        self.playback.reset_mock()
        self.request.reset_mock()
        self.source.reset_mock()
        self.calendar(refresh=True)
        (self.directory / "tvshow.nfo").unlink()
        stats = vod.airing_chase()
        self.assertEqual((stats["added"], stats["errors"]), (0, 0))
        self.assertTrue(catalog.has_work_nfo(self.directory, "tv", self.ident))
        self.assertFalse(db.list_airing_calendar()[0]["refresh_pending"])
        self.assertEqual(self.request.call_args.args[0], "/Library/Media/Updated")
        self.source.assert_not_called()
        self.playback.assert_not_called()

    def test_conflicting_show_nfo_blocks_initial_publication_even_without_pending_refresh(self):
        self.calendar()
        self.directory.mkdir(parents=True)
        nfo = self.directory / "tvshow.nfo"
        xml = "<tvshow><tmdbid>42</tmdbid><tmdbid>83</tmdbid></tvshow>"
        nfo.write_text(xml)
        self.assertEqual(vod.airing_chase()["error_counts"], {"metadata_invalid": 1})
        self.assertEqual(nfo.read_text(), xml)
        self.assertFalse((self.directory / "Season 02").exists())
        self.playback.assert_not_called()
        self.request.assert_not_called()

    def test_identity_conflict_and_network_error_are_not_deferred(self):
        self.calendar(refresh=True, episode=1)
        self.directory.mkdir(parents=True)
        (self.directory / "tvshow.nfo").write_text("<tvshow><tmdbid>99</tmdbid></tvshow>")
        publish = self.mock(vod, "publish_staged")
        self.assertEqual(vod.airing_chase()["error_counts"], {"metadata_invalid": 1})
        with patch.object(vod, "refresh_series", side_effect=TimeoutError()):
            self.assertEqual(vod.airing_chase()["error_counts"], {"upstream_unavailable": 1})
        publish.assert_not_called()
        self.playback.assert_not_called()
        self.assertTrue(db.list_airing_calendar()[0]["refresh_pending"])

    def test_unsubscribe_during_refresh_aborts_delivery_without_a_stale_save(self):
        self.calendar(refresh=True, episode=1)
        self.mock(vod, "refresh_series", side_effect=lambda *_: db.unsubscribe_season(
            self.ident, self.cat, self.title, self.season,
        ))
        stats = vod.airing_chase()
        self.assertEqual(stats["errors"], 0)
        self.playback.assert_not_called()
        self.source.assert_not_called()
        row, = db.list_airing_calendar()
        self.assertFalse(row["is_user_watching"])
        self.assertTrue(row["refresh_pending"])

    def test_preheat_requires_current_attempt_revision_episode_and_active_subscription(self):
        for change in (
            "UPDATE airing_calendar SET revision=revision+1",
            "UPDATE airing_calendar SET is_user_watching=0",
            "UPDATE airing_calendar SET next_air_date='9999-12-31'",
            "UPDATE airing_calendar SET preheat_episode=2",
            "UPDATE airing_calendar SET last_attempt_at=last_attempt_at+1",
            "DELETE FROM airing_calendar",
        ):
            with self.subTest(change=change):
                with self.con:
                    self.con.execute("DELETE FROM airing_calendar")
                row = self.calendar(episode=1)
                attempt = db.record_airing_attempt(row)
                with self.con:
                    self.con.execute(change)
                vod._deliver_airing(row, attempt, resolve_playback=self.runtime.resolve_playback)
                self.playback.assert_not_called()
                if "is_user_watching=0" in change:
                    self.assertIsNone(db.list_airing_calendar()[0]["preheat_episode"])
                if "preheat_episode=2" in change:
                    self.assertEqual(db.list_airing_calendar()[0]["preheat_episode"], 2)

    def test_calendar_success_noop_and_partial_search_preserve_all_staging_progress(self):
        before = self.stage()
        self.calendar()
        self.assertFalse(vod.airing_chase()["partial"])
        self.assert_staging_unchanged(before)
        self.calendar()
        self.assertEqual(vod.airing_chase()["added"], 0)
        self.assert_staging_unchanged(before)
        self.calendar()
        Path(db.get_strm_path(self.cat, self.title, 2, 1)).unlink()
        self.source.return_value = {
            "found": {}, "complete": False, "next_scan": source_selection.ScanPosition(11, 3),
        }
        self.assertTrue(vod.airing_chase()["partial"])
        self.assert_staging_unchanged(before)
        self.assertEqual(db.list_airing_calendar()[0]["metadata"]["source_scan"], [11, 3])

    def test_gap_repair_does_not_promote_pending_series_or_discard_other_cursors(self):
        self.detail["status"] = "Ended"
        row = self.stage()
        self.mock(vod, "_partial_series_identity_matches", True)
        for published in (1, 0):
            with self.subTest(published=published):
                result = vod.publish_staged(dict(row, partial_season=2), only_season=2)
                self.assertEqual(result["published"], published)
                row, = db.list_staging_media(status=None)
                self.assertEqual(row["status"], "pending")
                self.assertEqual(row["metadata"]["source_scans"], {"1": [13, 4]})
        self.assertFalse(vod.publish_staged(row)["partial"])
        completed, = db.list_staging_media(status="live")
        self.assertNotIn("source_scans", completed["metadata"])


class PreheatIdentityTests(fixtures.IsolatedState):
    cat = "日本动漫"
    title = "镜湖 (2025)"

    def setUp(self):
        super().setUp()
        from quark_vod import main

        self.client = self.enterContext(TestClient(main.create_app()))
        self.runtime = self.client.app.state.playback
        self.mock(config, "get_admin_token", "offline-fixture")
        self.submit = self.mock(self.runtime, "_submit", (None, False))

    def register(self, season, episode, *, cat=None, variant="", title=None):
        cat, title = cat or self.cat, title or self.title
        file = self.library / cat / title / f"{season}-{episode}-{variant}.strm"
        db.save_strm_map(cat, title, season, episode, str(file), variant=variant)

    def post(self, expected, **body):
        self.submit.reset_mock()
        response = self.client.post(
            "/preheat", json={"t": self.title, **body},
            headers={"Authorization": "Bearer " + "offline-fixture"},
        )
        if expected is None:
            self.assertEqual(response.status_code, 400)
            self.submit.assert_not_called()
        else:
            self.assertEqual(response.status_code, 202)
            self.submit.assert_called_once()
            work = self.submit.call_args.args[0]
            self.assertEqual(work.args, (expected[0], self.title, *expected[1:]))
            self.assertEqual(work.variant, body.get("variant", ""))

    def test_explicit_movie_and_special_do_not_fall_through_to_regular_season(self):
        self.register(1, 1)
        self.register(1, 2)
        self.register(0, 2)
        self.post(None, cat=self.cat, s=0, e=0)
        self.post(None, season=0, episode=0)
        self.register(0, 0)
        self.post((self.cat, 0, 0), cat=self.cat, s=0, e=0)
        self.post((self.cat, 0, 0), season=0, episode=0)
        self.post((self.cat, 0, 2), s=0, e=2)
        self.post((self.cat, 1, 2), e=2)
        self.post(None, cat=self.cat)
        self.post(None)
        self.assertEqual(coordinator._resolve_strm_row(self.cat, self.title), (self.cat, 0, 0, False))

    def test_movie_category_selects_only_movies_and_respects_versions_and_years(self):
        cat = "国产电影"
        self.register(1, 1, cat=cat)
        self.register(0, 0, cat=cat, title="镜湖 (1995)")
        self.register(0, 0, cat=cat, variant="hdr")
        self.post(None, cat=cat)
        self.post((cat, 0, 0), cat=cat, variant="hdr")
        self.register(0, 0, cat=cat)
        self.post((cat, 0, 0), cat=cat)
        self.post(None, cat=cat, variant="sdr", s=0, e=0)

    def test_infer_only_one_work_or_one_matching_category_at_exact_coordinates(self):
        self.register(2, 2)
        self.register(1, 3)
        self.post((self.cat, 1, 3))
        self.post((self.cat, 2, 2), s=2)
        self.register(1, 1, cat="国产剧集")
        self.post(None)
        self.post((self.cat, 2, 2), s=2, e=2)
        self.register(2, 2, cat="国产剧集")
        self.post(None, s=2, e=2)
        self.post(("国产剧集", 3, 6), cat="国产剧集", s=3, e=6)

    def test_unique_omitted_movie_and_duplicate_movie_categories(self):
        self.register(0, 0)
        self.post((self.cat, 0, 0))
        self.register(0, 0, cat="国产电影")
        self.post(None, s=0, e=0)
        self.post(None)


class PinAndNfoTests(fixtures.IsolatedState):
    cat = "剧集"

    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(catalog, "CINEMA2", str(self.library)))

    def unpin(self, title):
        return admin.admin_lifecycle_update(admin.LifecycleRequest(action="unpin", cat=self.cat, title=title))

    def test_repeated_idless_ova_unpin_is_a_conflict_and_keeps_the_main_work(self):
        db.pin_item(self.cat, "星河", "manual")
        db.pin_item(self.cat, "星河 (OVA)", "manual")
        self.assertEqual(self.unpin("星河 (OVA)"), {"ok": True})
        for title in ("星河 (OVA)", "星河 （ｏｖａ）", "星河 (OVA) (2025)"):
            with self.subTest(title=title):
                result = self.unpin(title)
                self.assertEqual(result.status_code, 409)
                self.assertEqual(json.loads(result.body)["code"], "lifecycle_changed")
                self.assertTrue(db.is_pinned(title, self.cat))
                self.assertEqual([row["title"] for row in db.explicit_pins(self.con)], ["星河"])

    def test_normalized_core_requires_compatible_unambiguous_year(self):
        with self.con:
            self.con.executemany(
                "INSERT INTO user_pinned(cat,title,reason,pinned_at) VALUES(?,?,'manual',1)",
                [(self.cat, f"星河 (OVA) ({year})") for year in (2020, 2025)],
            )
        for title, code in (("星河 (ova)", "ambiguous_pin_match"), ("星河 (ova) (2022)", "lifecycle_changed")):
            result = self.unpin(title)
            self.assertEqual(result.status_code, 409)
            self.assertEqual(json.loads(result.body)["code"], code)
        self.assertEqual(self.unpin("星河 （ＯＶＡ） （2025）"), {"ok": True})
        self.assertEqual(db.explicit_pins(self.con)[0]["title"], "星河 (OVA) (2020)")

    def folder(self, name):
        path = self.library / self.cat / name
        path.mkdir(parents=True, exist_ok=True)
        (path / "entry.strm").write_text("fixture")
        return path

    def test_bad_expected_metadata_blocks_both_fallback_and_overwrite(self):
        root = self.folder("星河 (2025)")
        neighbor = self.folder("曾用名")
        (neighbor / "tvshow.nfo").write_text("<tvshow><tmdbid>42</tmdbid></tvshow>")
        nfo = root / "tvshow.nfo"
        for xml in (
            "<tvshow><tmdbid>42</tmdbid><tmdbid>43</tmdbid></tvshow>",
            '<tvshow><uniqueid type="TMDB">43</uniqueid><tmdbid>42</tmdbid></tvshow>',
            '<tvshow><uniqueid type="tmdb">42</uniqueid><uniqueid type="tmdb">99</uniqueid></tvshow>',
            "<tvshow><tmdbid>42</tmdbid><tmdbid/></tvshow>",
            "<tvshow><tmdbid>42</tmdbid>",
            "<movie><tmdbid>42</tmdbid></movie>",
            "<tvshow><tmdbid>0</tmdbid></tvshow>",
            "<tvshow><tmdbid>nan</tmdbid></tvshow>",
            "<tvshow/>",
        ):
            with self.subTest(xml=xml):
                nfo.write_text(xml)
                self.assertFalse(catalog._nfo_tmdb_ids(root))
                self.assertIsNone(catalog._local_item(root, True))
                with self.assertRaises(ValueError):
                    catalog._library_folder(self.cat, "星河", "2025", 42)
                self.assertEqual(nfo.read_text(), xml)

    def test_dual_nfos_even_with_same_id_are_never_one_work(self):
        root = self.folder("星河 (2025)")
        movie = root / "movie.nfo"
        show = root / "tvshow.nfo"
        show.write_text('<tvshow><title>星河</title><tmdbid>42</tmdbid><uniqueid type="tmdb">42</uniqueid></tvshow>')
        self.assertEqual(catalog._nfo_tmdb_ids(root), {"42"})
        self.assertEqual(catalog._library_folder(self.cat, "星河", "2025", 42), root)
        self.assertEqual(catalog._local_item(root, True)["id"], 42)
        with self.assertRaises(ValueError):
            catalog._library_folder(self.cat, "星河", "2025", 42, "movie")
        self.assertIsNone(catalog._library_folder(self.cat, "别名", "", 42, "movie"))
        for other in ("42", "43"):
            movie.write_text(f"<movie><tmdbid>{other}</tmdbid></movie>")
            self.assertFalse(catalog._nfo_tmdb_ids(root))
            self.assertIsNone(catalog._local_item(root, True))
            self.assertFalse(catalog.check_in_library(self.cat, "星河", "2025", 42))
            with self.assertRaises(ValueError):
                catalog._library_folder(self.cat, "星河", "2025", 42)
            self.assertIsNone(catalog._library_folder(self.cat, "别名", "2025", 42))
        movie.unlink()
        show.unlink()
        self.assertEqual(catalog._library_folder(self.cat, "星河", "2025", 42), root)

    def test_malformed_neighbor_is_skipped_and_cannot_supply_a_saved_poster(self):
        invalid = self.folder("旧译名")
        (invalid / "tvshow.nfo").write_text("<tvshow><tmdbid>42</tmdbid><tmdbid>43</tmdbid></tvshow>")
        valid = self.folder("新译名")
        (valid / "tvshow.nfo").write_text("<tvshow><tmdbid>42</tmdbid></tvshow>")
        self.assertEqual(catalog._library_folder(self.cat, "星河", "", 42), valid)
        history.seed(self.cat, invalid.name, 1, 1, status="done", remote_path="/saved.mkv")
        self.mock(catalog, "_tmdb", {"results": []})
        self.assertEqual(catalog.discovery()["saved"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
