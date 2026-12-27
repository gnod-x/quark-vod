"""Offline regressions for variety gap repair, legacy claims and season quality."""

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_continuous_round4 as staging
import test_continuous_round1_track_a as drives

from quark_vod.infrastructure.database import db
from quark_vod.workers.maintenance import quark_owner_backfill
from quark_vod.engine.quality import share_profile
from quark_vod.integrations.hometheater import vod_automation as vod


class VarietyGapTests(staging.OfflineState):
    cat = "综艺"

    def test_ready_main_episodes_advance_filtered_season_and_rotate(self):
        self.detail.update(status="Ended", seasons=[
            {"season_number": season, "episode_count": 2} for season in (1, 2)
        ])
        episodes = [
            {"episode_number": 1, "name": "第1期", "air_date": "2020-01-01"},
            {"episode_number": 2, "name": "幕后花絮", "air_date": "2020-01-02"},
        ]
        db.upsert_staging_media(
            42, self.cat, self.title, 2020, "tv", status="live", next_check_at=1,
            metadata={"item": self.item, "detail": self.detail},
        )
        for season in (1, 2):
            db.save_strm_map(self.cat, self.title, season, 1, str(self.library / f"{season}.strm"))
        self.mock(vod, "_present_strm", side_effect=lambda *args: args[-1] == 1)
        self.mock(vod, "_episode_nfo_present", True)
        gate = self.mock(vod, "gate_media")

        for scans, expected_round in (({}, 1), ({"1": [9, 3], "2": [4, 3]}, 4)):
            with self.subTest(scans=scans):
                meta = {"item": self.item, "detail": self.detail, "source_scans": scans}
                db.update_staging_media(42, "tv", metadata=meta, retry_count=6, next_check_at=1)
                row, = db.partial_finished_series(1, 1)
                self.assertEqual(row["partial_season"], 1)
                self.tmdb.side_effect = [self.detail, {"episodes": episodes}]
                vod.publish_staged(row, only_season=1)
                gate.assert_not_called()
                saved, = db.list_staging_media(status="live")
                self.assertEqual(saved["retry_count"], 0)
                self.assertEqual(saved["metadata"].get("source_scans"), {**scans, "1": [0, expected_round]})
                following, = db.partial_finished_series(saved["next_check_at"], 1)
                self.assertEqual(following["partial_season"], 2)


class LegacyInventoryTests(drives.QuarkFixture):
    def test_cleaned_claims_block_adoption_without_counting_as_intents(self):
        path = self.file("vod_reused", "new-fid")
        moved = self.file("vod_moved", "old-fid")
        self.transfer("已清理", path, status="cleaned", save_file_fid="old-fid")
        pending = self.file("vod_pending", "pending-fid")
        self.transfer("保存未决", pending, status="cleaned", save_started_at=1)

        report = quark_owner_backfill.backfill_quark_owners(adopt_legacy=True)
        inventory = report["reconciliation"]
        self.assertEqual(inventory["unresolved_intent_match"], {"count": 1, "bytes": 100})
        self.assertEqual(inventory["untracked_orphan"]["count"], 2)
        self.assertEqual(inventory["unowned_done"]["count"], 0)

        self.transfer("路径冲突", path)
        self.transfer("文件标识冲突", moved)
        report = quark_owner_backfill.backfill_quark_owners(adopt_legacy=True)
        self.assertEqual(report["eligible"], 0)
        self.assertEqual(report["reasons"], {"conflicting_claim": 2})
        self.assertEqual(report["reconciliation"]["unowned_done"]["count"], 2)


class SeasonQualityTests(unittest.TestCase):
    def test_unlabelled_season_one_excludes_4k_extras_from_scope_only(self):
        profile = {"status": "ok", "files": [
            {"fid": "main", "file_name": "晨星.E01.1080p.mkv", "size": 600_000_000},
            {"fid": "extra", "file_name": "花絮.4K.mkv", "size": 900_000_000},
        ]}
        summary = share_profile.summarize_profile(profile, title="晨星", season=1, episode=1)
        self.assertEqual(summary["best_quality"]["tier"], "4k")
        self.assertEqual(summary["quality_counts"]["4k"], 1)
        self.assertEqual(summary["scope_best_quality"]["tier"], "1080p")
        self.assertEqual(summary["scope_quality_counts"]["1080p"], 1)
        self.assertEqual(summary["scope_quality_counts"]["4k"], 0)


if __name__ == "__main__":
    unittest.main()
