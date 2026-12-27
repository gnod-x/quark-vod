"""Discovery reuses already-read NFO/calendar art without extra I/O or fetches."""
from contextlib import ExitStack
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch


_TMP = tempfile.TemporaryDirectory(prefix="vod-discovery-posters-")
os.environ.update(VOD_BASE_DIR=_TMP.name, VOD_DATA_DIR=_TMP.name + "/data")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from quark_vod.integrations.hometheater.cinema import catalog as portal


class DiscoveryPosterTests(unittest.TestCase):
    def setUp(self):
        self.library = tempfile.TemporaryDirectory(dir=_TMP.name)
        self.addCleanup(self.library.cleanup)

    def discover(self, *, saved=(), watching=()):
        connection = Mock()
        connection.execute.return_value = saved
        with ExitStack() as stack:
            stack.enter_context(patch.object(portal, "CINEMA2", self.library.name))
            stack.enter_context(patch.object(portal.db, "_conn", return_value=connection))
            calendar = stack.enter_context(patch.object(portal.db, "watching_seasons", return_value=watching))
            trending = stack.enter_context(patch.object(portal, "_tmdb", return_value={"results": []}))
            network = stack.enter_context(patch("urllib.request.urlopen", side_effect=AssertionError("no new fetches")))
            stack.enter_context(patch.object(Path, "iterdir", side_effect=AssertionError("no directory scans")))
            stack.enter_context(patch.object(Path, "glob", side_effect=AssertionError("no directory scans")))
            result = portal.discovery()
            calendar.assert_called_once_with()
            trending.assert_called_once_with("trending/all/day")
            network.assert_not_called()
        return result

    def nfo(self, kind, ident, thumb):
        folder = Path(self.library.name) / "Fixture" / (kind + str(ident))
        folder.mkdir(parents=True)
        tag = "movie" if kind == "movie" else "tvshow"
        (folder / f"{tag}.nfo").write_text(
            f"<{tag}><title>{folder.name}</title><tmdbid>{ident}</tmdbid><year>2026</year>{thumb}</{tag}>",
            encoding="utf-8",
        )
        return {"cat": "Fixture", "title": folder.name}

    def watching(self, ident, metadata=None):
        return {"tmdb_id": ident, "cat": "Fixture", "title": "Synthetic series",
                "next_air_date": "2026-12-06", "metadata": metadata or {}}

    def test_saved_reuses_existing_nfo_poster_and_normalizes_size(self):
        row = self.nfo("movie", 42,
            '<thumb aspect="landscape">https://image.tmdb.org/t/p/w780/backdrop.jpg</thumb>'
            '<thumb aspect="poster">https://image.tmdb.org/t/p/original/Fixture_art-2.jpg</thumb>')
        result = self.discover(saved=[row])
        self.assertEqual(result["saved"][0]["poster"],
                         "https://image.tmdb.org/t/p/w500/Fixture_art-2.jpg")
        self.assertEqual(result["saved"][0]["source_status"], "saved")
        self.assertEqual(result["saved"][0]["year"], "2026")

    def test_watching_reuses_calendar_item_or_detail_without_nfo_reads(self):
        rows = [
            self.watching(1, {"item": {"id": 1, "poster_path": "/calendar.jpg"}}),
            self.watching(2, {"item": {"id": 999, "poster_path": "/wrong.jpg"},
                              "detail": {"id": 2, "poster_path": "/detail.png"}}),
        ]
        with patch.object(portal.ET, "parse", side_effect=AssertionError("no extra NFO reads")):
            result = self.discover(watching=rows)
        self.assertEqual([row["poster"] for row in result["watching"]], [
            "https://image.tmdb.org/t/p/w500/calendar.jpg",
            "https://image.tmdb.org/t/p/w500/detail.png",
        ])

    def test_watching_reuses_same_tv_identity_from_already_read_saved_nfo(self):
        movie = self.nfo("movie", 8, '<thumb>https://image.tmdb.org/t/p/w500/movie.jpg</thumb>')
        tv = self.nfo("tv", 9, '<thumb>https://image.tmdb.org/t/p/w185/series.webp</thumb>')
        result = self.discover(saved=[movie, tv], watching=[self.watching(8), self.watching(9)])
        self.assertEqual([row["poster"] for row in result["watching"]], [
            "", "https://image.tmdb.org/t/p/w500/series.webp",
        ])

    def test_unknown_missing_or_cross_identity_calendar_metadata_stays_empty(self):
        metadata = [None, "not an object", {"item": []},
                    {"item": {"id": 99, "poster_path": "/other.jpg"}},
                    {"item": {"id": 7, "media_type": "movie", "poster_path": "/movie.jpg"}},
                    {"item": {"id": 7, "poster_path": "https://outside.invalid/image.jpg"}}]
        rows = [self.watching(7, value) for value in metadata]
        result = self.discover(watching=rows)
        self.assertTrue(all(row["poster"] == "" for row in result["watching"]))

    def test_missing_art_keeps_local_work_discoverable(self):
        result = self.discover(saved=[self.nfo("tv", 17, "")])
        self.assertEqual(result["saved"][0]["id"], 17)
        self.assertEqual(result["saved"][0]["poster"], "")

    def test_local_urls_reject_credentials_origins_queries_traversal_and_scripts(self):
        invalid = [
            "http://image.tmdb.org/t/p/w500/art.jpg",
            "https://image.tmdb.org.evil.invalid/t/p/w500/art.jpg",
            "https://outside.invalid/t/p/w500/art.jpg",
            "https://user:secret@image.tmdb.org/t/p/w500/art.jpg",
            "https://image.tmdb.org:443/t/p/w500/art.jpg",
            "https://image.tmdb.org/t/p/w500/art.jpg?token=synthetic",
            "https://image.tmdb.org/t/p/w500/art.jpg#fragment",
            "https://image.tmdb.org/t/p/w500/../art.jpg",
            "https://image.tmdb.org/t/p/w500/%2e%2e/art.jpg",
            "https://image.tmdb.org/t/p/w500/art.svg",
            "data:image/png;base64,AA==", "/t/p/w500/art.jpg", None, {},
            "https://image.tmdb.org/t/p/w500/" + "a" * 1024 + ".jpg",
        ]
        for value in invalid:
            with self.subTest(value=value):
                self.assertEqual(portal._local_tmdb_poster(value), "")


if __name__ == "__main__":
    unittest.main()
