"""Offline regressions for source retries and exact numbered releases."""

import os
import sys
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

ROOT = tempfile.TemporaryDirectory(prefix="source-engine-")
os.environ.update(
    VOD_BASE_DIR=ROOT.name,
    VOD_ENV_FILE="",
    AI_PARSE_ENABLED="0",
    VOD_DATA_DIR=ROOT.name + "/data",
    VOD_STATE_DB=ROOT.name + "/data/state.db",
    VOD_CINEMA2_DIR=ROOT.name + "/library",
    SELFHEAL_ENABLED="0",
)
if os.environ.get("QV_TEST_INSTALLED") != "1":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import db
from quark_vod.engine.search import search
from quark_vod.application.automation import season_queue
from quark_vod.engine.matching import source_selection as selector
from quark_vod.integrations.hometheater import tmdb_populate as tm
from quark_vod.application.automation import vod_automation as jobs
from quark_vod.engine.matching.source_identity import WorkContext, resolve_inventory
from quark_vod.engine.matching.source_selection import ScanPosition
from quark_vod.engine.drives.providers.quark_drive import QuarkDrive
from quark_vod.engine.transfer.transfer import TransferService

TITLE = "远山来信 (2025)"


def media(name, parent=TITLE):
    return {
        "fid": "1",
        "file_name": name,
        "relative_path": f"{parent}/{name}" if parent else name,
        "size": 400 * 1024**2,
        "duration": 1500,
        "parent_fid": "0",
    }


class NumberedReleaseTests(unittest.TestCase):
    def resolve(self, name, parent=TITLE, *, title="归途", season=1):
        ctx = WorkContext(
            TITLE, season, 3, episode_title=title, media_type="tv", tmdb_id=71
        )
        return resolve_inventory(TransferService(QuarkDrive(None)), [media(name, parent)], ctx)

    def test_duplicate_number_and_exact_title(self):
        for name in (
            "03-第3话 归途-1080P 高码率-AVC.mp4",
            "3-第03集 归途.mkv",
            "第003話 归途.mp4",
            "03-第3回 归途-1080p.mp4",
        ):
            with self.subTest(name=name):
                result = self.resolve(name)
                self.assertEqual(result.state, "matched")
                self.assertEqual(result.matches[0]["_confirmed_episode"], 3)

    def test_technical_clean_requires_exact_title_and_codec(self):
        self.assertTrue(self.resolve("03-第3集 归途-1080p-AVC_clean.mp4").matches)
        for tail in ("归途中-AVC_clean", "归途_clean", "非正片-AVC_clean", "AVC_clean"):
            with self.subTest(tail=tail):
                self.assertFalse(self.resolve(f"03-第3集 {tail}.mp4").matches)

    def test_only_official_title_can_contain_extras_word(self):
        name = "3-第3话 幕后真凶-1080P 高码率-AVC.mp4"
        self.assertTrue(self.resolve(name, title="幕后真凶").matches)
        self.assertFalse(self.resolve(name).matches)
        self.assertFalse(self.resolve(name, TITLE + "/花絮", title="幕后真凶").matches)
        for title in ("幕后制作", "幕后花絮", "幕后访谈", "幕后揭秘"):
            self.assertFalse(self.resolve(f"3-第3集 {title}.mp4", title=title).matches)

    def test_number_conflicts_and_mixed_releases(self):
        for stem in (
            "4-第3话 归途",
            "3-第4话 归途",
            "3-第3话-4",
            "3-第3话 E04",
            "第3集+第4集",
            "第3集至4",
            "第3集 归途 花絮",
            "3-第3话 剪辑版",
        ):
            with self.subTest(stem=stem):
                self.assertFalse(self.resolve(stem + ".mp4").matches)

    def test_parent_identity_and_season_evidence(self):
        name = "03-第03话 归途.mp4"
        for parent in (
            "",
            "其他作品",
            "远山来信 (2023)",
            TITLE + "/S02",
            TITLE + "/电影版",
        ):
            with self.subTest(parent=parent):
                self.assertFalse(self.resolve(name, parent).matches)
        self.assertFalse(self.resolve(name, season=2).matches)
        self.assertTrue(self.resolve(name, TITLE + "/S02", season=2).matches)

    def test_unknown_text_and_programme_parts_do_not_authorize(self):
        self.assertFalse(self.resolve("3-第3集 途归.mp4").matches)
        self.assertFalse(self.resolve("3-第3集 归途.mp4", title="").matches)
        self.assertFalse(self.resolve("3-第3集.mp4", title="第2期上").matches)


class RotationTests(unittest.TestCase):
    def setUp(self):
        db.close()
        base = Path(self.enterContext(tempfile.TemporaryDirectory(dir=ROOT.name)))
        for key, part in (
            ("DATA_DIR", "data"),
            ("STATE_DB", "data/state.db"),
            ("CINEMA2_DIR", "library"),
        ):
            self.enterContext(patch.object(config, key, str(base / part)))
        self.enterContext(
            patch("socket.socket.connect", side_effect=AssertionError("offline"))
        )
        config.ensure_dirs()
        db.init_db()
        self.addCleanup(db.close)

    def seed(self):
        return db.upsert_airing_calendar(
            71,
            "剧集",
            TITLE,
            1,
            "2025-01-01",
            is_user_watching=True,
            metadata={
                "item": {"id": 71, "name": "远山来信", "first_air_date": "2025-01-01"},
                "custom": {"value": 1.2345678901234567},
            },
        )

    def test_stable_pool_exhausted_even_after_backoff_cap(self):
        choices = list(range(177))
        position = ScanPosition()
        seen = set()
        for _ in range(18):
            batch = position.window(choices, 2)
            self.assertEqual(batch[:2], [0, 1])
            self.assertEqual(len(set(batch)), 12)
            seen.update(batch)
            position = position.advance(len(choices), 2, len(batch))
        self.assertEqual(seen, set(choices))

    def test_partial_window_advances_by_attempted_unpinned_count(self):
        position = ScanPosition().advance(100, 2, 5)
        self.assertEqual(position.window(list(range(100)), 2)[:4], [0, 1, 5, 6])
        self.assertEqual(position.advance(100, 2, 0).offset, 3)
        self.assertEqual(position.window([1, 2], 2), [1, 2])
        self.assertEqual(position.window([], 0), [])

    def test_staging_rotation_and_query_order(self):
        queries = ["canonical", "first", "second", "third", "fourth"]
        for n in range(4):
            ordered = search.query_order(queries, n)
            self.assertEqual(ordered[:2], ["canonical", queries[n + 1]])
            self.assertCountEqual(ordered, queries)
        self.assertEqual(ScanPosition.for_staging(2).window(list(range(50)), 2)[2], 18)

    def test_invalid_resume_state_is_discarded(self):
        for invalid in (None, [True, 1], [1], {}, [-1, 2], [2**31, 2], ["0", 2]):
            self.assertEqual(
                ScanPosition.resume(
                    {"source_failures": 1, "metadata": {"source_scan": invalid}}
                ),
                ScanPosition(),
            )

    def test_retry_resume_and_success_reset(self):
        row = self.seed()
        for n in range(1, 11):
            at = db.record_airing_attempt(row)
            self.assertTrue(
                season_queue.defer_source(
                    db._conn(),
                    row,
                    "source_candidate_limit",
                    at,
                    db.now(),
                    scan=ScanPosition(10 * n, n),
                )
            )
            db.close()
            row = db.list_airing_calendar()[0]
            self.assertEqual(row["source_failures"], min(n, 8))
            self.assertEqual(ScanPosition.resume(row), ScanPosition(10 * n, n))
            self.assertEqual(row["metadata"]["custom"]["value"], 1.2345678901234567)
        at = db.record_airing_attempt(row)
        self.assertTrue(
            db.update_airing_calendar(
                71,
                1,
                attempted_at=at,
                revision=row["revision"],
                metadata=row["metadata"],
                next_air_date="2030-01-01",
            )
        )
        self.assertNotIn("source_scan", db.list_airing_calendar()[0]["metadata"])

    def test_resubscription_rejects_late_and_duplicate_updates(self):
        row = self.seed()
        attempt = db.record_airing_attempt(row)

        def defer():
            return season_queue.defer_source(
                db._conn(),
                row,
                "source_budget",
                attempt,
                db.now(),
                scan=ScanPosition(3, 1),
            )

        self.assertTrue(defer())
        self.assertFalse(defer())
        self.seed()
        self.assertFalse(defer())
        self.assertNotIn("source_scan", db.list_airing_calendar()[0]["metadata"])

    def test_chase_reopens_database_and_finds_thirteenth_share(self):
        self.seed()
        detail = {
            "id": 71,
            "status": "Returning Series",
            "seasons": [{"season_number": 1, "episode_count": 1}],
            "last_episode_to_air": {"season_number": 1, "episode_number": 3},
        }
        body = {
            "season_number": 1,
            "episodes": [
                {
                    "season_number": 1,
                    "episode_number": 3,
                    "name": "归途",
                    "air_date": "2025-01-01",
                }
            ],
        }
        self.enterContext(patch.object(tm, "read_tmdb_key", return_value="fixture"))
        self.enterContext(
            patch.object(tm, "tmdb_object", side_effect=[detail, body, detail, body])
        )
        for method in ("download_poster", "download_fanart"):
            self.enterContext(patch.object(tm, method))
        self.enterContext(patch.object(jobs, "notify"))
        self.enterContext(patch.object(jobs, "refresh_series"))
        self.enterContext(patch("quark_vod.application.playback.coordinator.Playback.resolve_playback"))
        self.enterContext(patch.object(jobs, "OpenListClient", return_value=None))
        rows = [
            search.SearchResult(
                "panshare",
                "fixture",
                TITLE,
                "",
                "",
                [],
                share_url=f"https://pan.quark.cn/s/fixture{i}",
            )
            for i in range(14)
        ]
        report = self.enterContext(
            patch.object(
                search,
                "search_report",
                return_value={"configured": True, "partial": False, "results": rows},
            )
        )
        self.enterContext(patch("quark_vod.engine.search.ranking.rank_candidates", return_value=rows))
        self.enterContext(
            patch.object(selector, "season_candidates", return_value=rows[:2])
        )
        self.enterContext(
            patch(
                "quark_vod.infrastructure.drives.runtime.operation",
                side_effect=lambda *_: nullcontext(),
            )
        )
        service = TransferService(QuarkDrive(None))
        self.enterContext(
            patch("quark_vod.engine.transfer.share_inspection.ShareInspection.for_share", return_value=service)
        )
        calls = []
        service.drive.resolve_share = lambda url: (url, "", [])

        def read(url, _pwd, _items, *, season):
            calls.append((url, season))
            return (
                [media("03-第03话 归途-1080p.mp4")] if url == rows[12].share_url else []
            )

        service.share_files = read
        self.assertTrue(jobs.airing_chase(1)["partial"])
        self.assertEqual(len(calls), 12)
        self.assertEqual(
            db._conn().execute("SELECT COUNT(*) FROM source_audits").fetchone()[0], 0
        )
        self.assertEqual(
            ScanPosition.resume(db.list_airing_calendar()[0]), ScanPosition(10, 1)
        )
        db.close()
        with patch.object(db, "now", return_value=db.now() + 1000):
            stats = jobs.airing_chase(1)
        self.assertEqual(stats["added"], 1, stats)
        self.assertFalse(stats["partial"])
        self.assertEqual(calls[12:], [(rows[n].share_url, 1) for n in (0, 1, 12)])
        self.assertEqual(
            [call.kwargs["retry_round"] for call in report.call_args_list], [0, 1]
        )
        self.assertNotIn("source_scan", db.list_airing_calendar()[0]["metadata"])
        self.assertEqual(
            db._conn().execute("SELECT episode FROM strm_map").fetchone()[0], 3
        )


if __name__ == "__main__":
    unittest.main()
