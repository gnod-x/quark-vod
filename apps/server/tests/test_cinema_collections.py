"""Isolated admin API regressions for subscriptions and the local STRM catalogue."""
import os
from pathlib import Path
import secrets
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = tempfile.TemporaryDirectory(prefix="cinema-collections-")
os.environ.update(
    VOD_BASE_DIR=ROOT.name, VOD_CINEMA2_DIR=ROOT.name + "/library",
    VOD_STATE_DB=ROOT.name + "/data/state.db", VOD_DATA_DIR=ROOT.name + "/data",
    SELFHEAL_ENABLED="0", VOD_ENV_FILE="", AI_PARSE_ENABLED="0", VOD_JELLYFIN_ENABLED="0",
)
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fastapi.testclient import TestClient
from quark_vod import main
from quark_vod.infrastructure.config import config
sys.path.insert(0, str(Path(__file__).resolve().parent))
import transfer_fixtures as history
from quark_vod.infrastructure.database import coordination, db
from quark_vod.application.automation import season_queue
from quark_vod.application.cinema import catalog

API = "/api/admin/cinema/"
TV = {"id": 10, "media_type": "tv", "season": 1, "episode": 1, "variant": ""}
TITLES = {10: "漫游Ａ", 11: "合成旅行秀", 12: "有风的海岸", 13: "旧日历", 14: "已完结的剧"}


def synthetic_tmdb(path, **kwargs):
    if path == "trending/all/day":
        return {"results": [dict(synthetic_tmdb("tv/10"), media_type="tv")]}
    parts = path.split("/")
    if len(parts) == 4:
        season = int(parts[-1])
        return {"season_number": season, "episodes": [
            {"season_number": season, "episode_number": 1, "air_date": "2021-01-01", "name": "第一集"},
        ]}
    ident = int(parts[1])
    return {
        "id": ident, "name": TITLES[ident], "first_air_date": "2021-01-01",
        "origin_country": ["CN"], "genre_ids": [10764] if ident == 11 else [18],
        "seasons": [{"season_number": n, "episode_count": 1} for n in (1, 2)],
    }


def add_work(ident, title, cat="国产电影", year=2024, saved=False):
    folder = f"{title} ({year})"
    directory = Path(catalog.CINEMA2) / cat / folder
    directory.mkdir(parents=True, exist_ok=True)
    movie = "电影" in cat
    kind = "movie" if movie else "tvshow"
    nfo = directory / (kind + ".nfo")
    nfo.write_text(
        f'<{kind}><title>{title}</title><uniqueid type="tmdb">{ident}</uniqueid>'
        f'<year>{year}</year><rating>8.5</rating>'
        f'<thumb>https://image.tmdb.org/t/p/original/test.jpg</thumb></{kind}>', encoding="utf-8",
    )
    entry = directory / "movie.strm" if movie else directory / "Season 01/S01E01.strm"
    entry.parent.mkdir(exist_ok=True)
    entry.write_text("fixture", encoding="utf-8")
    number = 0 if movie else 1
    db.save_strm_map(cat, folder, number, number, str(entry))
    if saved:
        history.seed(cat, folder, number, number, status="done", remote_path=f"/test/{ident}.mkv")
    return nfo


class CinemaCollections(unittest.TestCase):
    def setUp(self):
        db.close()
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=ROOT.name)))
        for key, subdir in (("DATA_DIR", "data"), ("STATE_DB", "data/test.db"), ("CINEMA2_DIR", "library")):
            self.enterContext(patch.object(config, key, str(root / subdir)))
        self.enterContext(patch.object(catalog, "CINEMA2", config.CINEMA2_DIR))
        self.enterContext(patch.object(catalog, "_tmdb", side_effect=synthetic_tmdb))
        self.enterContext(patch.object(catalog.variety, "scan", return_value={"status": "ok", "pending": []}))
        self.enterContext(patch.object(config, "get_admin_token", return_value=secrets.token_hex(20)))
        self.client = TestClient(main.create_app())
        self.addCleanup(self.client.close)
        self.addCleanup(db.close)
        self.headers = {"Authorization": "Bearer " + config.get_admin_token()}
        db.init_db()

    def post(self, operation, work, status=200):
        response = self.client.post(API + operation, json=work, headers=self.headers)
        self.assertEqual(response.status_code, status, response.text)
        return response.json()

    def pins(self):
        return [row[0] for row in db._conn().execute("SELECT reason FROM user_pinned")]

    def test_future_subscription_needs_no_aired_episode_and_rejects_specials(self):
        for ident in (10, 11):
            detail = dict(synthetic_tmdb(f"tv/{ident}"), media_type="tv")
            detail["seasons"] = [{"season_number": n, "episode_count": 0} for n in (0, 3)]
            detail["next_episode_to_air"] = {"season_number": 3, "air_date": "2099-01-01"}
            with patch.object(catalog, "_recall", return_value=detail), \
                    patch.object(catalog, "_tmdb", side_effect=AssertionError("unexpected episode lookup")):
                work = dict(TV, id=ident, season=3, episode=0, variant="hdr")
                self.post("subscribe", work)
                with self.assertRaisesRegex(ValueError, "请在正季选择整季追更"):
                    catalog.subscribe_season(dict(work, season=0))
        rows = {r["tmdb_id"]: r for r in db.list_airing_calendar()}
        self.assertEqual(rows[10]["next_air_date"], "2099-01-01")
        self.assertEqual(rows[11]["metadata"]["variety_follow"], "main")
        self.assertEqual(self.pins(), ["subscribed", "subscribed"])

    def test_subscription_writes_respect_exclusive_library_lock(self):
        # TestClient dispatches the write on a different thread from the lock holder.
        def shared_lease():
            return coordination.file_lock("library", exclusive=False, timeout=0)

        with patch.object(coordination, "playback_lease", side_effect=shared_lease):
            with coordination.file_lock("library"):
                self.assertEqual(self.post("subscribe", TV, 409)["error"], "cinema_busy")
                self.assertEqual(db.list_airing_calendar(), [])
                self.assertEqual(self.pins(), [])
            self.post("subscribe", TV)
            with coordination.file_lock("library"):
                self.assertEqual(self.post("unsubscribe", TV, 409)["error"], "cinema_busy")
                self.assertEqual(self.pins(), ["subscribed"])
                self.assertTrue(db.list_airing_calendar()[0]["is_user_watching"])
            self.post("unsubscribe", TV)
            self.assertEqual(self.pins(), [])

    def test_multiseason_subscription_preserves_history_and_last_pin(self):
        self.assertFalse(self.post("catalogue", TV)["subscribed"])
        self.post("subscribe", TV)
        second = dict(TV, season=2)
        self.assertTrue(self.post("catalogue", TV)["subscribed"])
        self.assertFalse(self.post("catalogue", second)["subscribed"])
        self.post("subscribe", second)
        with db._conn() as con:
            con.execute("UPDATE airing_calendar SET title='漫游A (2021)' WHERE season=1")
        self.assertTrue(self.post("catalogue", TV)["subscribed"])
        before = db.season_subscription(10, "国产剧集", "漫游Ａ (2021)", 1)
        self.post("unsubscribe", dict(TV, episode=0))
        self.assertFalse(self.post("catalogue", TV)["subscribed"])
        self.assertEqual(self.pins(), ["subscribed"])
        row = next(r for r in db.list_airing_calendar() if r["season"] == 1)
        self.assertEqual(row["metadata"], before["metadata"])
        self.assertEqual(row["is_user_watching"], 0)
        self.assertEqual(row["revision"], 1)
        self.post("unsubscribe", second)
        self.post("unsubscribe", second)
        self.assertEqual(self.pins(), [])
        self.assertEqual(len(db.list_airing_calendar()), 2)

    def test_variety_follow_changes_and_only_explicit_subscription_marker_is_removed(self):
        programme = dict(TV, id=11)
        for reason in ("manual_add", "pinned", "manual", "favorited"):
            with db._conn() as con:
                con.execute("DELETE FROM user_pinned")
            db.pin_item("综艺", TITLES[11], reason)
            for scope in ("main", "bonus", "all"):
                self.post("subscribe", dict(programme, follow=scope))
                detail = self.post("catalogue", programme)
                self.assertTrue(detail["subscribed"] and detail["programme"]["subscribed"])
                self.assertEqual(detail["programme"]["follow"], scope)
                pins = db.get_all_pinned_titles()
                self.assertTrue(pins.matches(TITLES[11], "综艺"))
                self.assertTrue(pins.matches(f"{TITLES[11]} (2021)", "综艺"))
                if reason == "manual_add":
                    self.assertFalse(pins.matches(f"{TITLES[11]} (1999)", "综艺"))
            self.post("unsubscribe", programme)
            detail = self.post("catalogue", programme)
            self.assertFalse(detail["subscribed"] or detail["programme"]["subscribed"])
            self.assertEqual(self.pins(), [reason])
            self.assertEqual(db.get_all_pinned_titles().matches(TITLES[11], "综艺"), reason != "manual_add")

    def test_cancel_rejects_other_titles_categories_invalid_seasons_and_movies(self):
        for cat, title in (("欧美剧集", "漫游Ａ (2021)"), ("国产剧集", "漫游Ａ (1999)")):
            db.upsert_airing_calendar(10, cat, title, 1, "2026-12-01", is_user_watching=True)
            self.assertFalse(self.post("catalogue", TV)["subscribed"])
            self.post("unsubscribe", TV, 400)
            self.assertTrue(db.list_airing_calendar()[0]["is_user_watching"])
        for invalid in (dict(TV, season=9), dict(TV, media_type="movie"), dict(TV, follow="main"),
                        {"id": 10, "media_type": "tv"}):
            self.post("unsubscribe", invalid, 400)

    def test_only_active_watched_seasons_appear_even_beyond_thirty(self):
        for ident in range(31):
            db.upsert_airing_calendar(100 + ident, "剧集", "剧集", 1, "2000-01-01", is_user_watching=True)
        db.upsert_airing_calendar(10, "国产剧集", "漫游Ａ (2021)", 1, "9999-12-31", is_user_watching=True)
        db.upsert_airing_calendar(11, "综艺", "合成旅行秀", 1, "2021-01-01")
        self.assertFalse(self.post("catalogue", TV)["subscribed"])
        self.assertEqual([r["id"] for r in catalog.discovery()["watching"]], list(range(100, 131)))
        staging = "/api/admin/staging"
        rows = self.client.get(staging, headers=self.headers).json()["calendar"]
        self.assertNotIn("retired", {r["lane"] for r in rows})
        all_rows = self.client.get(staging + "?include_retired=1", headers=self.headers).json()["calendar"]
        self.assertEqual([r["tmdb_id"] for r in all_rows if r["lane"] == "retired"], [10])

    def library(self, **params):
        response = self.client.get(API + "library", headers=self.headers, params=params)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_retired_page_is_bounded_and_never_displaces_discovery(self):
        with db._conn() as con:
            con.executemany("""
                INSERT INTO airing_calendar(tmdb_id,cat,title,season,next_air_date,is_user_watching,updated_at)
                VALUES(?,'剧集','旧剧',1,'9999-12-31',1,0)
            """, ((i,) for i in range(1, 2003)))
        db.upsert_airing_calendar(3000, "剧集", "新剧", 1, "2026-01-01")
        db.upsert_staging_media(3000, "剧集", "新剧", "2026", "tv", metadata={"item": {"id": 3000}})
        for limit, expected in ((2, 2000), (2001, 2001)):
            totals, rows = season_queue.staging_snapshot(con, db.now(), limit, include_retired=True)
            self.assertEqual((totals["retired"], totals["discovery"]), (2002, 1))
            self.assertEqual(len(rows), expected)
            self.assertEqual(rows[0]["lane"], "discovery")
            self.assertTrue(all(row["lane"] == "retired" for row in rows[1:]))

    def test_library_filters_order_pagination_cache_and_fresh_transfer_state(self):
        add_work(10, "Alpha", "国产剧集", 2021, saved=True)
        movie = add_work(20, "beta", year=2025)
        add_work(11, "旅行秀", "综艺", 2020)
        add_work(0, "无效")
        add_work(1, "缺失").unlink()
        db.save_strm_map("国产剧集", "Alpha (2021)", 2, 6, "/fixture")
        with patch.object(Path, "iterdir", side_effect=AssertionError("unexpected directory scan")), \
                patch("os.walk", side_effect=AssertionError("unexpected recursive scan")):
            page = self.library(limit=2)
            self.assertEqual((page["total"], page["offset"], page["limit"], page["has_more"]), (3, 0, 2, True))
            self.assertEqual([i["id"] for i in page["items"]], [10, 11])
            self.assertEqual(page["items"][0]["source_status"], "saved")
            self.assertTrue(page["items"][1]["variety"])
            self.assertEqual(page["items"][1]["source_status"], "in_library")
            with patch.object(catalog.ET, "parse", side_effect=AssertionError("cache miss")):
                tail = self.library(offset=2)
                self.assertEqual(tail["items"][0]["poster"], "https://image.tmdb.org/t/p/w500/test.jpg")
                self.assertEqual(tail["items"][0]["rating"], 8.5)
                self.assertFalse(tail["has_more"])
                self.assertEqual(tail["limit"], 60)
                for category, ident in (("tv", 10), ("variety", 11), ("movie", 20)):
                    self.assertEqual([i["id"] for i in self.library(category=category)["items"]], [ident])
                self.assertEqual([i["id"] for i in self.library(sort="year")["items"]], [20, 10, 11])
                self.assertEqual([i["id"] for i in self.library(sort="title")["items"]], [10, 20, 11])
                self.assertEqual(self.library(q="ＡＬＰ")["total"], 1)
                self.assertEqual(self.library(saved_only=1)["total"], 1)
                self.assertEqual(self.library(q="旅行", saved_only=1)["total"], 0)
            movie.write_text("<movie><title>beta</title><tmdbid>32</tmdbid></movie>")
            history.seed("国产电影", "beta (2025)", 0, 0, status="done", remote_path="/new")
            self.assertEqual(self.library(q="beta", saved_only=1)["items"][0]["id"], 32)

    def test_library_excludes_pathless_and_retired_transfers_from_saved(self):
        for ident, title, path in ((31, "空路径", ""), (32, "无路径", None), (33, "旧源", "/old.mkv")):
            add_work(ident, title)
            tid = history.seed("国产电影", f"{title} (2024)", 0, 0, status="done", remote_path=path)
            if path:
                with db._conn() as con:
                    con.execute("INSERT INTO replacement_commits(candidate_id,old_transfer_id,committed_at) "
                                "VALUES(?,?,?)", (99, tid, db.now()))
        add_work(34, "正常", saved=True)
        self.assertEqual([item["id"] for item in self.library(saved_only=1)["items"]], [34])
        self.assertEqual([item["id"] for item in catalog.discovery()["saved"]], [34])
        self.assertEqual({item["id"] for item in self.library()["items"] if item["source_status"] == "in_library"},
                         {31, 32, 33})

    def test_library_requires_one_nfo_of_the_mapped_kind_and_matching_title(self):
        for offset, (cat, tag, other) in enumerate((
            ("国产剧集", "tvshow", "movie"), ("国产电影", "movie", "tvshow")
        )):
            base = 40 + offset * 10
            wrong = add_work(base, f"错误类型{base}", cat)
            wrong.rename(wrong.with_name(other + ".nfo"))
            dual = add_work(base + 1, f"双存{base}", cat)
            dual.with_name(other + ".nfo").write_text(
                f"<{other}><title>双存{base}</title><tmdbid>60</tmdbid></{other}>"
            )
            link = add_work(base + 2, f"悬空{base}", cat)
            link.with_name(other + ".nfo").symlink_to("missing")
            root = add_work(base + 3, f"错误根{base}", cat)
            root.write_text(f"<{other}><title>错误根{base}</title><tmdbid>61</tmdbid></{other}>")
            title = add_work(base + 4, f"片名{base}", cat)
            title.write_text(f"<{tag}><tmdbid>62</tmdbid><title>另一部</title></{tag}>")
            valid = add_work(base + 5, "Ａ 旅途", cat)
            valid.write_text(f"<{tag}><tmdbid>{base+5}</tmdbid><title>a:旅途 (2024)</title></{tag}>")
        self.assertEqual({row["id"] for row in self.library()["items"]}, {45, 55})

    def test_library_requires_admin_and_valid_filters(self):
        self.assertEqual(self.client.get(API + "library").status_code, 401)
        for params in ({"q": "长" * 101}, {"category": "other"}, {"saved_only": "on"},
                       {"limit": 121}, {"limit": 0}, {"offset": -1}, {"sort": "other"}):
            result = self.client.get(API + "library", headers=self.headers, params=params)
            self.assertEqual(result.status_code, 400)

    def test_library_skips_conflicting_metadata_symlinks_and_ambiguous_legacy_saves(self):
        add_work(20, "同名", year=2020)
        add_work(21, "同名", year=2021)
        history.seed("国产电影", "同名", 0, 0, status="done", remote_path="/old")
        conflict = add_work(22, "冲突")
        conflict.write_text(
            '<movie><title>冲突</title><tmdbid>22</tmdbid><uniqueid type="tmdb">33</uniqueid></movie>'
        )
        link = add_work(24, "链接")
        link.unlink()
        link.symlink_to(conflict)
        abandoned = add_work(26, "损坏")
        abandoned.write_text("<movie>")
        with patch.object(db, "_conn", side_effect=AssertionError("expected read-only connection")):
            self.assertEqual([r["id"] for r in self.library()["items"]], [21, 20])
            self.assertEqual(self.library(q="2020", saved_only=1)["total"], 0)
        history.seed("国产电影", "同名 (2021)", 0, 0, status="done", remote_path="/new")
        self.assertEqual([r["id"] for r in self.library(saved_only=1)["items"]], [21])


if __name__ == "__main__":
    unittest.main()
