"""Legacy transfer keys, real directory names and remakes share no mutable identity."""
from collections import OrderedDict
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

TMP = tempfile.TemporaryDirectory()
os.environ.update(VOD_BASE_DIR=TMP.name, VOD_ENV_FILE="", VOD_JELLYFIN_ENABLED="1",
                  VOD_MAINTENANCE_ENABLED="1", SELFHEAL_ENABLED="0", AI_PARSE_ENABLED="0")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from quark_vod.workers.cleanup import cleanup
from quark_vod.infrastructure.config import config
sys.path.insert(0, str(Path(__file__).resolve().parent))
import transfer_fixtures as history
from quark_vod.infrastructure.database import db
from quark_vod.engine.transfer import replacement
from quark_vod.integrations.strm import strm_manager
from quark_vod.api.admin import transfer_admin_api
from quark_vod.domain.identity import Work, normalize
from quark_vod.integrations.hometheater import daily_update_and_prune as daily
from quark_vod.application.cinema import catalog, jobs
from quark_vod.engine.drives.providers.quark_drive import QuarkDrive
from quark_vod.engine.transfer.transfer import TransferService


CAT = "日本动漫"
LEGACY = "能帮我弄干净吗?"
DISK = "能帮我弄干净吗？ (2026)"
REMAKE = "能帮我弄干净吗？ (2008)"


class LibraryTitleTests(unittest.TestCase):
    def setUp(self):
        db.close()
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TMP.name)))
        self.library = root / "cinema"
        for key, value in (("DATA_DIR", root / "data"), ("STATE_DB", root / "data/state.db"),
                           ("CINEMA2_DIR", self.library)):
            self.enterContext(patch.object(config, key, str(value)))
        self.enterContext(patch.object(catalog, "CINEMA2", str(self.library)))
        self.enterContext(patch.object(catalog, "_details", OrderedDict()))
        self.enterContext(patch.object(catalog, "_tmdb", side_effect=self.tmdb))
        db.init_db()
        self.addCleanup(db.close)
        self.folder = self.library / CAT / DISK
        self.folder.mkdir(parents=True)
        self.nfo = self.folder / "tvshow.nfo"
        self.nfo.write_text(f"<tvshow><title>{LEGACY}</title><year>2026</year><tmdbid>409</tmdbid></tvshow>")
        self.paths = {}
        self.transfers = {}
        for ep in range(4, 10):
            remote = f"{config.QUARK_VOD_ROOT}/fixture/S01E{ep:02d}.mkv"
            path = self.folder / "Season 01" / f"分集{ep}.strm"
            path.parent.mkdir(exist_ok=True)
            path.write_text(config.PENDING_BASE_URL + "/play?" + urlencode({"r": remote}))
            tid = history.seed(CAT, LEGACY, 1, ep, status="done", remote_path=remote, file_size=123)
            db.save_strm_map(CAT, DISK, 1, ep, str(path))
            self.transfers[ep] = dict(db.get_transfer_by_id(tid))
            self.paths[ep] = path

    def tmdb(self, path, **kwargs):
        if path == "tv/409":
            return {"id": 409, "name": LEGACY, "first_air_date": "2026-01-01", "genre_ids": [16],
                    "seasons": [{"season_number": 1, "episode_count": 10}]}
        if path == "tv/409/season/1":
            return {"season_number": 1, "episodes": [
                {"episode_number": i, "season_number": 1, "air_date": "2026-01-01"} for i in range(1, 11)]}
        if path == "movie/510":
            return {"id": 510, "title": "新版标题", "release_date": "2025-01-01", "origin_country": ["JP"]}
        self.assertEqual(path, "trending/all/day")
        return {"results": []}

    def test_six_legacy_rows_visible_and_restorable_without_rekeying(self):
        result = catalog.catalogue({"id": 409, "media_type": "tv", "season": 1})
        self.assertEqual(result["item"]["folder"], DISK)
        self.assertEqual([ep["number"] for ep in result["episodes"] if ep["saved"]], list(range(4, 10)))
        self.assertEqual(result["season_lock"]["saved_episodes"], 6)
        self.assertEqual([row["id"] for row in catalog.discovery()["saved"]], [409])
        for ep, row in self.transfers.items():
            for title in (LEGACY, normalize(DISK), DISK):
                self.assertEqual(db.library_title(CAT, title, 1, ep), DISK)
                found = db.find_done_transfer(CAT, title, 1, ep)
                self.assertEqual(found["id"], row["id"])
                self.assertEqual(found["identity_strm_path"], str(self.paths[ep]))
            self.assertIsNone(db.find_done_transfer(CAT, REMAKE, 1, ep))
            self.assertIsNone(db.find_done_transfer(CAT, DISK, 1, ep, variant="hdr"))
            self.assertIsNone(db.find_done_transfer("日本剧集", DISK, 1, ep))
            self.assertEqual(cleanup._entry_paths(row), [str(self.paths[ep])])
            self.assertTrue(cleanup._restore_all(row, verbose=False, verify_only=False))
            self.assertTrue(cleanup._restore_all(row, verbose=False, verify_only=True))
            pending = strm_manager.parse_pending_params(self.paths[ep].read_text().strip())
            self.assertEqual(pending, dict(cat=CAT, title=DISK, season=1, episode=ep, variant=""))
            self.assertEqual(dict(db.get_transfer_by_id(row["id"])), row)

    def test_dated_transfers_do_not_cross_categories_of_the_same_kind(self):
        title = "同名 (2026)"
        for episode, (saved, other) in enumerate((("欧美剧集", "国产剧集"), ("国产剧集", "欧美剧集")), 1):
            tid = history.seed(saved, title, 1, episode, status="done", remote_path=f"/{episode}.mkv")
            self.assertIsNone(db.find_done_transfer(other, title, 1, episode))
            self.assertEqual(db.find_done_transfer(saved, title, 1, episode)["id"], tid)
            self.assertEqual(db.find_done_transfer(f"　{saved}　", title, 1, episode)["id"], tid)

    def test_replacement_compares_normalized_disk_identity(self):
        row = self.transfers[4]
        self.assertTrue(replacement._belongs_to(row, Work(CAT, DISK, 1, 4)))
        self.assertFalse(replacement._belongs_to(row, Work(CAT, REMAKE, 1, 4)))

    def assert_protection(self, title, protected, expected=True):
        self.assertEqual(cleanup.protected_title(title, protected), expected)
        self.assertEqual(daily.title_protected(title, daily._protection_keys(protected)), expected)

    def test_pin_keeps_disk_punctuation_and_protects_normalized_transfer(self):
        db.pin_item(CAT, DISK, "manual")
        pins = db.get_all_pinned_titles()
        self.assertEqual(pins, {DISK})
        self.assert_protection(self.transfers[4]["title"], pins)
        self.assertTrue(db.is_pinned(LEGACY, CAT))
        self.assertFalse(db.is_pinned(REMAKE, CAT))
        self.assertTrue(db.is_pinned(LEGACY))
        self.assertFalse(db.is_pinned(LEGACY, "国产剧集"))
        req = transfer_admin_api.LifecycleRequest(action="unpin", cat=CAT, title=LEGACY)
        self.assertEqual(transfer_admin_api.admin_lifecycle_update(req), {"ok": True})
        self.assertFalse(db.is_pinned(DISK))

    def test_dated_pin_priority_and_unpin_do_not_cross_remakes_or_categories(self):
        with db._conn() as con:
            con.executemany("INSERT INTO user_pinned(cat,title,reason,pinned_at) VALUES(?,?,'manual',?)",
                            ((cat, DISK, db.now()) for cat in (CAT, "其他")))
        self.assertTrue(db.is_pinned(LEGACY, CAT))
        self.assertTrue(db.is_pinned(LEGACY + "（2026）", CAT))
        self.assertFalse(db.is_pinned(REMAKE, CAT))
        for i, title in enumerate(("旧片", LEGACY + " (2008)", LEGACY + " (2026)"), 1):
            db.upsert_staging_media(i, CAT, title, "", "tv", next_check_at=i)
        self.assertEqual([r["tmdb_id"] for r in db.list_due_staging_media(db.now(), 3)], [3, 1, 2])
        with con:
            con.execute("INSERT INTO user_pinned(cat,title,reason,pinned_at) VALUES(?,?,'manual',?)",
                        (CAT, REMAKE, db.now()))
        req = transfer_admin_api.LifecycleRequest(action="unpin", cat=CAT, title=LEGACY + " (2026)")
        self.assertEqual(transfer_admin_api.admin_lifecycle_update(req), {"ok": True})
        self.assertFalse(db.is_pinned(DISK, CAT))
        self.assertTrue(db.is_pinned(REMAKE, CAT))
        self.assertTrue(db.is_pinned(DISK, "其他"))
        db.pin_item("", "Ｆｏｏ", "manual")
        self.assertTrue(db.is_pinned("foo (OVA) (2026)", CAT))

    def test_pin_keeps_non_year_suffix_and_honours_legacy_pin(self):
        db.pin_item(CAT, "片名 (OVA)", "manual")
        pins = db.get_all_pinned_titles()
        self.assertEqual(pins, {"片名 (OVA)"})
        self.assert_protection("片名 (OVA)", pins)
        self.assert_protection("片名 (ova)（2026）", pins)
        self.assert_protection("片名", pins, False)
        self.assert_protection("片名 (OVA)", {"片名"})
        self.assertEqual(db._pin_title("片名 (OVA)（2026）"), "片名 (OVA)")
        self.assertTrue(db.is_pinned("片名 (OVA)（2026）", CAT))

    def test_protection_matches_normalized_year_without_protecting_remakes(self):
        dated = {"同名 (2020)"}
        self.assert_protection("同名（2020）", dated)
        self.assert_protection("同名 (2020)", {"同名（2020）"})
        self.assert_protection("同名", dated)
        self.assert_protection("同名（2008）", dated, False)
        self.assert_protection("同名 (2008)", {"同名（2020）"}, False)

    def test_ambiguous_remake_is_neither_saved_nor_restored(self):
        folder = self.library / CAT / REMAKE
        folder.mkdir()
        (folder / "tvshow.nfo").write_text("<tvshow><year>2008</year><tmdbid>808</tmdbid></tvshow>")
        other = folder / "other.strm"
        other.write_text(self.paths[4].read_text())
        db.save_strm_map(CAT, REMAKE, 1, 4, str(other))
        self.assertEqual(db.library_title(CAT, LEGACY, 1, 4), LEGACY)
        self.assertEqual(db.library_title(CAT, normalize(DISK), 1, 4), DISK)
        for title in (DISK, REMAKE, LEGACY):
            self.assertIsNone(db.find_done_transfer(CAT, title, 1, 4))
        self.assertFalse(cleanup._restore_all(self.transfers[4], verbose=False))
        self.assertTrue(all(strm_manager.is_live(p.read_text()) for p in (other, self.paths[4])))
        self.assertEqual(catalog.discovery()["saved"], [])
        self.assertIsNotNone(db.find_done_transfer(CAT, DISK, 1, 5))
        exact = history.seed(CAT, normalize(REMAKE), 1, 4, status="done", remote_path="/remake")
        found = db.find_done_transfer(CAT, REMAKE, 1, 4)
        self.assertEqual(found["id"], exact)
        self.assertEqual(found["identity_strm_path"], str(other))
        self.assertIsNone(db.find_done_transfer(CAT, DISK, 1, 4))

    def test_rollback_respects_nfo_conflicts_and_uses_disk_pending_title(self):
        row = self.transfers[4]
        service = TransferService(QuarkDrive())
        path = self.paths[4]
        original = path.read_text()
        snapshots = cleanup._live_snapshots(row, service)
        self.assertEqual(snapshots, {str(path): original})
        for content in ("<title>别的作品</title>", "<year>2008</year>"):
            self.nfo.write_text(f"<tvshow>{content}</tvshow>")
            self.assertFalse(cleanup._restore_all(row, verbose=False))
            self.assertEqual(path.read_text(), original)
        self.nfo.write_text("<tvshow><tmdbid>409</tmdbid><year>2026</year></tvshow>")
        self.assertTrue(cleanup._restore_all(row, verbose=False))
        with patch.object(cleanup, "_registered_leaf", return_value=True):
            self.nfo.write_text("<tvshow><year>2008</year></tvshow>")
            cleanup._restore_live_snapshots(row, service, row["remote_path"], snapshots)
            self.assertTrue(strm_manager.is_pending(path.read_text()))
            self.nfo.write_text("<tvshow><year>2026</year></tvshow>")
            cleanup._restore_live_snapshots(row, service, row["remote_path"], snapshots)
        self.assertEqual(path.read_text().strip(), original)

    def test_movie_reuses_verified_folder_and_discovery_aggregates_before_deduplication(self):
        folder = self.library / "日本电影" / "旧标题"
        folder.mkdir(parents=True)
        (folder / "movie.nfo").write_text("<movie><tmdbid>510</tmdbid><year>2025</year></movie>")
        (folder / "old.strm").write_text("fixture")
        request = {"id": 510, "media_type": "movie"}
        item = catalog.catalogue(request)["item"]
        self.assertTrue(item["in_library"])
        self.assertEqual(item["folder"], folder.name)
        self.assertEqual(catalog._work(request)["folder"], item["folder"])
        history.seed("日本电影", folder.name, 0, 0, status="done", remote_path="/movie")
        history.seed(CAT, normalize(DISK), 1, 10, status="done", remote_path="/alias")
        history.seed(CAT, DISK, 1, 11, status="done", remote_path="")
        with db._conn() as con:
            con.execute("UPDATE transfers SET updated_at=CASE WHEN episode=11 THEN 90 "
                        "WHEN cat='日本电影' THEN 80 WHEN episode=7 THEN 60 ELSE 10 END")
        # Discovery shares library's strict metadata SSOT, so the legacy
        # movie NFO without a title is excluded from saved results.
        self.assertEqual([row["id"] for row in catalog.discovery()["saved"]], [409])

    def test_job_reads_failed_and_running_canonical_rows(self):
        for status, state in (("failed", "failed"), ("searching", "preparing")):
            history.seed(CAT, normalize(DISK), 1, 3, variant="hdr", status=status)
            job = {"key": (CAT, DISK, 1, 3), "stage": "submitted", "variant": "hdr",
                   "refresh_ok": False, "updated_at": time.time()}
            with patch.object(jobs, "_recall", return_value=job):
                self.assertEqual(jobs.job_status("fixture")["state"], state)


if __name__ == "__main__":
    unittest.main()
