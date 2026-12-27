"""Offline episode artwork tests with a live WAL view of a synthetic Jellyfin DB."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = tempfile.TemporaryDirectory()
os.environ.update(VOD_BASE_DIR=ROOT.name, VOD_ENV_FILE="", SELFHEAL_ENABLED="0", AI_PARSE_ENABLED="0")
if os.environ.get("QV_TEST_INSTALLED") != "1":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import db
from quark_vod.integrations.hometheater import episode_artwork as art, vod_automation as jobs
from quark_vod.integrations.hometheater import daily_update_and_prune as daily

JPEG = b"\xff\xd8\xff\xc0" + b"x" * 1200 + b"\xff\xda\x01\x02\xff\xd9"
TITLE = "Sample (2025)"


class ArtworkTest(unittest.TestCase):
    def setUp(self):
        db.close()
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir=ROOT.name)))
        for key, value in dict(DATA_DIR=str(tmp / "data"), STATE_DB=str(tmp / "data/state.db"),
                               CINEMA2_DIR=str(tmp / "library"), JELLYFIN2_DB=str(tmp / "jf.db"),
                               JELLYFIN_LIBRARY_ROOT="/media", VOD_JELLYFIN_ENABLED=True,
                               VOD_MAINTENANCE_ENABLED=True).items():
            self.enterContext(patch.object(config, key, value))
        config.ensure_dirs()
        db.init_db()
        self.addCleanup(db.close)
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("offline")))
        self.jf = self.enterContext(closing(sqlite3.connect(config.JELLYFIN2_DB, isolation_level=None)))
        self.jf.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE BaseItems(Id PRIMARY KEY, Type, Path, SeriesId, SeasonId, ParentIndexNumber,
                                   IndexNumber, IsVirtualItem DEFAULT 0, IsLocked DEFAULT 0);
            CREATE TABLE BaseItemProviders(ItemId, ProviderId, ProviderValue);
            CREATE TABLE BaseItemImageInfos(ItemId, ImageType, Path);
        """)
        self.folder = Path(config.CINEMA2_DIR) / "TV" / TITLE / "Season 01"
        self.folder.mkdir(parents=True)
        (self.folder.parent / "tvshow.nfo").write_text("<tvshow><tmdbid>10</tmdbid></tvshow>")
        (self.folder / "season.nfo").write_text("<season><seasonnumber>1</seasonnumber></season>")
        self.base = "/media/TV/" + TITLE
        self.jf.execute("INSERT INTO BaseItems(Id,Type,Path) VALUES('s',?,?)",
                        ("MediaBrowser.Controller.Entities.TV.Series", self.base))
        self.jf.execute("INSERT INTO BaseItems(Id,IndexNumber,Path) VALUES('season',1,?)",
                        (self.base + "/Season 01",))
        self.jf.execute("INSERT INTO BaseItemProviders VALUES('s','Tmdb','10')")
        self.table = {}
        self.add(1)
        self.idle = self.enterContext(patch.object(art, "ensure_idle"))
        self.fetch_season = art._season
        self.season = self.enterContext(patch.object(art, "_season", return_value=self.table))
        self.image = self.enterContext(patch.object(art, "_request", return_value=JPEG))
        self.refresh = self.enterContext(patch.object(art.library, "_jf_request", side_effect=self.index))

    def add(self, n):
        path = self.folder / f"Sample - S01E{n:02d}.strm"
        path.write_text("fixture")
        path.with_suffix(".nfo").write_text(
            f"<episodedetails><season>1</season><episode>{n}</episode>"
            "<aired>2025-01-01</aired></episodedetails>")
        db.save_strm_map("TV", TITLE, 1, n, str(path))
        self.jf.execute("""INSERT INTO BaseItems(Id,Type,Path,SeriesId,SeasonId,ParentIndexNumber,IndexNumber)
            VALUES(?,?,?,'s','season',1,?)""", (f"{n:032x}", "MediaBrowser.Controller.Entities.TV.Episode",
                                              self.base + "/Season 01/" + path.name, n))
        self.jf.execute("INSERT INTO BaseItemProviders VALUES(?,'Tmdb',?)", (f"{n:032x}", str(n + 100)))
        self.table[n] = dict(id=n + 100, season_number=1, episode_number=n, show_id=10,
                             air_date="2025-01-01", still_path=f"/image{n}.jpg")

    def thumb(self, n=1):
        return self.folder / f"Sample - S01E{n:02d}-thumb.jpg"

    def test_variant_artwork_requires_exact_registered_path_and_matching_spelling(self):
        folder = self.folder.parent.with_name("示例？ (2025)") / "Season 01"
        folder.mkdir(parents=True)
        (folder.parent / "tvshow.nfo").write_text("<tvshow><tmdbid>10</tmdbid></tvshow>")
        (folder / "season.nfo").write_bytes((self.folder / "season.nfo").read_bytes())
        path = folder / "示例？ - S01E01 - 4K HDR 原声.strm"
        path.write_text("fixture")
        path.with_suffix(".nfo").write_bytes((self.folder / "Sample - S01E01.nfo").read_bytes())
        base = Path("/media/TV") / folder.parent.name
        season = base / folder.name
        ep = art.Episode("1", str(season / path.name), str(base), str(season), 1, 1, "10", "101")
        db.save_strm_map("TV", "示例? (2025)", 1, 1, str(path), variant="sdr")
        db.save_strm_map("TV", "示例? (2025)", 1, 1, str(path.with_name("other.strm")), variant="hdr")
        with self.assertRaises(ValueError):
            art._validate(ep, self.table[1])
        db.save_strm_map("TV", "示例? (2025)", 1, 1, str(path), variant="hdr")
        self.assertEqual(art._validate(ep, self.table[1]), art._thumbnail(path))

    def index(self, path, method):
        self.assertEqual(method, "POST")
        self.assertIn("Recursive=false", path)
        self.assertIn("ReplaceAllImages=false", path)
        self.assertIn("MetadataRefreshMode=None", path)
        self.jf.execute("INSERT INTO BaseItemImageInfos VALUES(?,0,'local')", (path.split("/")[2],))
        return {}

    def test_one_query_per_season_confirmed_replay_and_user_images(self):
        self.add(2)
        self.add(3)
        self.jf.execute("INSERT INTO BaseItemImageInfos VALUES(?,0,'manual')", (f"{3:032x}",))
        original = {p: p.read_bytes() for p in self.folder.iterdir()}
        report = art.run()
        self.assertEqual((report["written"], report["added"], report["errors"]), (2, 2, 0))
        self.assertEqual(art.run()["checked"], 0)
        self.assertEqual((self.season.call_count, self.refresh.call_count), (1, 2))
        self.assertEqual(self.thumb().read_bytes(), JPEG)
        self.assertFalse(self.thumb(3).exists())
        self.assertTrue(all(p.read_bytes() == data for p, data in original.items()))
        for name in ("plays", "transfers", "airing_calendar", "cleanup_queue"):
            self.assertEqual(db._conn().execute("SELECT count(*) FROM " + name).fetchone()[0], 0)

    def test_no_still_backs_off_but_new_cached_art_wins(self):
        self.table[1]["still_path"] = None
        self.assertEqual(art.run()["skipped"], 1)
        before = art._load()["10:1"]
        self.assertEqual(before[1] - before[0], 86400)
        self.assertEqual(art.run()["backoff"], 1)
        self.table[1]["still_path"] = "/added.jpg"
        report = art.run(cached={"10:1": self.table})
        self.assertEqual((report["queries"], report["added"]), (0, 1))
        self.season.assert_called_once()
        self.assertEqual(art._load(), {})
        self.assertEqual((Path(config.DATA_DIR) / art.STATE).stat().st_mode & 0o777, 0o600)

    def test_retry_intervals_capped_and_distinct(self):
        for reason, delays in (("absent", [1, 3, 7, 14, 30, 30]), ("failed", [15, 60, 360, 1440, 1440])):
            state = None
            for delay in delays:
                state = art._record(state, reason, 10)
                self.assertEqual(state[1] - 10, delay * (86400 if reason == "absent" else 60))

    def test_http_accepted_without_index_retries_without_replacing(self):
        with patch.object(art, "_confirmed", return_value=0):
            self.refresh.side_effect = None
            self.refresh.return_value = {}
            report = art.run()
        self.assertEqual((report["added"], report["pending"], report["status"]), (0, 1, "partial"))
        inode = self.thumb().stat().st_ino
        self.assertEqual(art.run()["checked"], 0)
        self.refresh.side_effect = self.index
        with patch.object(art.time, "time", return_value=time.time() + 1000):
            self.assertEqual(art.run()["added"], 1)
        self.assertEqual(self.thumb().stat().st_ino, inode)
        self.image.assert_called_once()
        self.season.assert_called_once()

    def test_priority_prefers_watched_season_and_never_replaces_other_artwork(self):
        db.upsert_airing_calendar(10, "TV", TITLE, 1, "2025-02-01", is_user_watching=True)
        groups = art._missing()
        self.thumb().with_suffix(".png").write_bytes(b"manual")
        with patch.object(art, "_missing", return_value={"1:1": groups["10:1"], **groups}):
            report = art.run(max_seasons=1)
        self.assertEqual(report["remaining"], 1)
        self.assertIn("10:1", art._load())
        self.assertNotIn("1:1", art._load())
        self.image.assert_not_called()

    def test_tmdb_duplicate_or_wrong_season_is_rejected(self):
        ep = art._missing()["10:1"][0]
        for season, items in [(2, [self.table[1]]), (1, [self.table[1]] * 2),
                              (1, [dict(self.table[1], show_id=33)]), (1, [])]:
            self.image.return_value = json.dumps(dict(season_number=season, episodes=items)).encode()
            with patch.object(art.tm, "read_tmdb_key", return_value="fixture"):
                with self.assertRaises(ValueError):
                    self.fetch_season(ep, time.monotonic() + 1)

    def test_refresh_failure_keeps_completed_download_for_retry(self):
        self.refresh.side_effect = OSError("unavailable")
        first = art.run()
        self.assertEqual((first["added"], first["errors"], first["status"]), (0, 1, "partial"))
        self.assertEqual(self.thumb().read_bytes(), JPEG)
        self.refresh.side_effect = self.index
        with patch.object(art.time, "time", return_value=time.time() + 1000):
            self.assertEqual(art.run()["added"], 1)
        self.image.assert_called_once()
        self.season.assert_called_once()

    def test_chase_never_falls_back_to_other_seasons(self):
        self.assertEqual(art.run(cached={})["checked"], 0)
        self.assertEqual(art.run(cached={"12:3": self.table})["checked"], 0)
        self.season.assert_not_called()
        self.image.assert_not_called()

    def test_existing_indexed_entry_reuses_real_chase_table(self):
        detail = dict(id=10, name="Sample", first_air_date="2025-01-01",
                      seasons=[dict(season_number=1, episode_count=1)], status="Returning Series")
        db.upsert_airing_calendar(10, "TV", TITLE, 1, "2024-01-01", metadata=dict(item=detail, detail=detail))
        with (patch.object(jobs, "_present_strm", return_value=True),
              patch.object(jobs, "stage"), patch.object(jobs, "notify"),
              patch.object(jobs, "_deliver_airing") as preheat,
              patch.object(art.tm, "read_tmdb_key", return_value="fixture"),
              patch.object(art.tm, "tmdb_object", side_effect=[
                  detail, {"season_number": 1, "episodes": list(self.table.values())}]) as metadata):
            result = jobs.airing_chase()
        self.assertEqual((result["errors"], result["added"], result["artwork"]["added"]), (0, 0, 1))
        self.assertEqual(metadata.call_count, 2)
        self.season.assert_not_called()
        preheat.assert_not_called()

    def test_budget_resumes_season_and_zero_budget_sends_nothing(self):
        self.add(2)
        self.assertEqual(art.run(seconds=0)["remaining"], 1)
        self.image.assert_not_called()
        report = art.run(max_images=1)
        self.assertEqual((report["remaining"], report["added"]), (1, 1))
        self.assertEqual(art.run(max_images=1)["added"], 1)
        self.assertEqual(art.run()["remaining"], 0)

    def test_conflict_or_provisional_does_not_download(self):
        self.add(2)
        self.add(3)
        self.table[1]["id"] = 777
        (self.folder / "Sample - S01E02.nfo").write_text(
            "<episodedetails><season>1</season><episode>2</episode><qvprovisional/></episodedetails>")
        db.save_strm_map("TV", TITLE, 1, 3, str(self.folder / "unrelated.strm"))
        report = art.run()
        self.assertEqual(report["errors"], 3)
        self.image.assert_not_called()
        self.refresh.assert_not_called()

    def test_local_art_and_jellyfin_change_during_download(self):
        self.add(2)
        self.add(3)
        self.thumb(3).symlink_to(self.folder / "other.jpg")

        def concurrent(url, *args):
            if url.endswith("image1.jpg"):
                self.thumb().write_bytes(b"manual")
            else:
                self.jf.execute("INSERT INTO BaseItemImageInfos VALUES(?,0,'manual')", (f"{2:032x}",))
            return JPEG

        self.image.side_effect = concurrent
        self.assertEqual(art.run()["added"], 0)
        self.assertEqual(self.thumb().read_bytes(), b"manual")
        self.assertFalse(self.thumb(2).exists())
        self.assertTrue(self.thumb(3).is_symlink())
        self.assertFalse(list(self.folder.glob(".episode-art-*")))
        self.refresh.assert_not_called()

    def test_invalid_url_and_body_do_not_create_files(self):
        self.add(2)
        self.table[1]["still_path"] = "//other.invalid/image.jpg"
        self.image.return_value = b"<html>" + b"x" * 2000
        self.assertEqual(art.run()["errors"], 2)
        self.image.assert_called_once()
        self.assertFalse(list(self.folder.glob("*.jpg")))
        self.refresh.assert_not_called()

    def test_disabled_busy_and_unavailable_library(self):
        with patch.object(config, "VOD_MAINTENANCE_ENABLED", False):
            self.assertEqual(art.run()["status"], "disabled")
        self.idle.side_effect = art.Busy()
        self.assertEqual(art.run()["status"], "deferred")
        with patch.object(config, "JELLYFIN2_DB", config.JELLYFIN2_DB + ".absent"):
            self.assertEqual(art.run()["status"], "partial")
            self.assertFalse(Path(config.JELLYFIN2_DB).exists())
        self.image.assert_not_called()
        self.refresh.assert_not_called()

    def test_daily_summary_counts_only_confirmed_images(self):
        report = art.run()
        summary = daily._stage_summary(dict(name="episode_artwork", status="complete", result=report))
        self.assertEqual((summary["count"], summary["changed"], summary["failed"]), (1, 1, 0))
        self.assertNotIn(TITLE, json.dumps(report))


if __name__ == "__main__":
    unittest.main()
