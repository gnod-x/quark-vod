"""Regression tests for exact, work-scoped Jellyfin notifications."""

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

if os.environ.get("QV_TEST_INSTALLED") != "1":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from quark_vod.application.playback import coordinator
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import coordination, db
from quark_vod.application.cinema import library
from quark_vod.integrations.hometheater import vod_automation as automation


class SeriesDelivery(unittest.TestCase):
    def setUp(self):
        self.runtime = self.enterContext(coordinator.Playback())
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(library, "CINEMA2", self.base))
        self.enterContext(patch.object(config, "JELLYFIN_LIBRARY_ROOT", "/mounted"))
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("offline")))
        self.cat, self.title, self.tmdb = "剧集", "示例 (2026)", 42
        self.root = self.base / self.cat / self.title
        self.mounted = str(Path("/mounted") / self.cat / self.title)
        self.season = self.root / "Season 01"
        self.season.mkdir(parents=True)
        (self.season / "episode.strm").write_text("fixture")
        self.nfo = self.root / "tvshow.nfo"
        self.nfo.write_text('<tvshow><uniqueid type="tmdb">42</uniqueid></tvshow>')
        self.request = self.enterContext(patch.object(library, "_jf_request"))
        self.match = dict(Id="a" * 32, Path=self.mounted, Type="Series", ProviderIds={"Tmdb": "42"})

    def refresh(self):
        return automation.refresh_series(self.tmdb, self.title, self.cat)

    def respond(self, items, total=None):
        self.request.side_effect = [
            {"Items": items, "TotalRecordCount": len(items) if total is None else total},
            {},
        ]

    def test_same_title_requires_exact_provider_and_path(self):
        other = dict(self.match, Id="b" * 32, Path=self.mounted + "2")
        self.respond([other, self.match])
        self.assertEqual(self.refresh(), self.match["Id"])
        query = parse_qs(urlsplit(self.request.call_args_list[0].args[0]).query)
        self.assertNotIn("AnyProviderIdEquals", query)
        self.assertEqual(query["SearchTerm"], ["示例"])
        self.assertEqual(query["IncludeItemTypes"], ["Series"])
        self.assertEqual(self.request.call_count, 2)
        self.request.assert_called_with(
            "/Library/Media/Updated",
            method="POST",
            payload={"Updates": [{"Path": self.mounted, "UpdateType": "Created"}]},
        )

    def test_manual_series_add_uses_the_same_scoped_event(self):
        self.respond([self.match])
        self.assertTrue(
            library._refresh_work(
                {
                    "item": {"cat": self.cat, "id": self.tmdb, "media_type": "tv"},
                    "folder": self.title,
                    "season": 1,
                }
            )
        )
        self.request.assert_called_with(
            "/Library/Media/Updated",
            method="POST",
            payload={"Updates": [{"Path": self.mounted, "UpdateType": "Created"}]},
        )

    def test_new_series_notifies_only_verified_container_directory(self):
        self.respond([])
        self.assertIsNone(self.refresh())
        self.request.assert_called_with(
            "/Library/Media/Updated",
            method="POST",
            payload={"Updates": [{"Path": self.mounted, "UpdateType": "Created"}]},
        )

    def test_truncated_response_cannot_authorize_fallback(self):
        self.respond([self.match], total=1161)
        with self.assertRaises(coordination.Busy):
            self.refresh()
        self.assertEqual(self.request.call_count, 1)

    def test_duplicate_or_conflicting_identity_stops_before_notification(self):
        for items in (
            [self.match, self.match],
            [dict(self.match, ProviderIds={"Tmdb": "999"})],
            [dict(self.match, Id="../Refresh")],
        ):
            self.request.reset_mock()
            self.respond(items)
            with self.assertRaises(ValueError):
                self.refresh()
            self.assertEqual(self.request.call_count, 1)

    def test_mismatched_nfo_and_untrusted_directory_cannot_trigger_refresh(self):
        self.nfo.write_text("<tvshow><tmdbid>99</tmdbid></tvshow>")
        with self.assertRaises(ValueError):
            self.refresh()
        with self.assertRaises(ValueError):
            automation.refresh_series(self.tmdb, self.title, "..")
        self.request.assert_not_called()

    def test_symlinked_season_is_not_local_media(self):
        sibling = self.base / "sibling"
        self.season.rename(sibling)
        self.season.symlink_to(sibling, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.refresh()
        self.request.assert_not_called()

    def test_failed_notification_retains_delivery_for_same_attempt(self):
        db.close()
        self.enterContext(patch.object(config, "STATE_DB", str(self.base / "test.db")))
        self.addCleanup(db.close)
        row = db.upsert_airing_calendar(self.tmdb, self.cat, self.title, 1, "2026-01-01")
        attempt = db.record_airing_attempt(row)
        db.update_airing_delivery(self.tmdb, 1, attempted_at=attempt, revision=0, refresh_pending=True)
        self.request.side_effect = [{"Items": [self.match], "TotalRecordCount": 1}, TimeoutError()]
        with self.assertRaises(TimeoutError):
            automation._deliver_airing(db.list_airing_calendar()[0], attempt, resolve_playback=self.runtime.resolve_playback)
        self.assertTrue(db.list_airing_calendar()[0]["refresh_pending"])
        self.respond([self.match])
        automation._deliver_airing(db.list_airing_calendar()[0], attempt, resolve_playback=self.runtime.resolve_playback)
        self.assertFalse(db.list_airing_calendar()[0]["refresh_pending"])


if __name__ == "__main__":
    unittest.main()
