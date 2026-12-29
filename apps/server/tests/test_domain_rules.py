"""The extracted rules run with supplied values and no runtime collaborators."""

from pathlib import Path
import sys
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from quark_vod.domain import candidate_rules, media_quality, season_coverage
from quark_vod.domain.drive_paths import DrivePaths, safe_name, valid_target_path
from quark_vod.domain.transfer_errors import TransferFailed, TransferNotReady
from quark_vod.domain.transfer_state import (
    TargetReadback, TransferConflict, can_verify_reset, empty_destination_recovery,
    incomplete_save, pending_save, persisted_drive_id, poll_save_action, verified_target,
)


class DrivePathRulesTests(unittest.TestCase):
    def test_root_mapping_precedes_mount_fallback(self):
        paths = DrivePaths("/write/managed/", "/write", "/read", "/read/custom/")
        target = "/write/managed/vod_01/影片.mkv"
        self.assertEqual(paths.play(target), "/read/custom/vod_01/影片.mkv")
        self.assertEqual(paths.write(paths.play(target)), target)
        self.assertEqual(set(paths.aliases(target)), {target, paths.play(target), "/read/managed/vod_01/影片.mkv"})
        self.assertEqual(paths.leaf_parts(paths.play(target)), ("vod_01", "影片.mkv"))
        self.assertEqual(paths.write("/reader/managed/file.mkv"), "/reader/managed/file.mkv")
        self.assertFalse(paths.contains("/write/managed"))
        self.assertFalse(paths.contains("/write/managed-sibling/vod_01/影片.mkv"))
        self.assertEqual(paths.leaf_parts("/write/managed/vod_01/sub/影片.mkv"), ())

    def test_invalid_paths_and_leaf_names(self):
        for path in (None, 7, "/", "a/b", "//a/b", "/a//b", "/a/../b", "/a/./b", "/a/b/", "/a\\b", "/a/\x00b"):
            with self.subTest(path=path):
                self.assertFalse(valid_target_path(path))
        for name in (None, " . ", "..", "a/b", "a\\b", "a\x7fb", "a\x85b", "\ud800", "a" * 1025):
            with self.subTest(name=name):
                self.assertFalse(safe_name(name))
        self.assertTrue(safe_name("a" * 1024))


class SaveRulesTests(unittest.TestCase):
    def intent(self, **fields):
        return dict({"status": "saving", "save_started_at": 100, "save_target": "/a/film.bin",
                     "file_size": 10, "save_task_id": None, "save_file_fid": None, "remote_path": None}, **fields)

    def test_legacy_drive_and_save_state(self):
        for row in ({}, None, {"pan_type": ""}, {"pan_type": None}):
            self.assertEqual(persisted_drive_id(row), "quark")
        self.assertEqual(persisted_drive_id({"pan_type": "other"}), "other")
        for status in ("done", "cleaned"):
            self.assertFalse(pending_save({"status": status, "save_file_fid": "f"}))
        for status in ("failed", "unexpected"):
            row = {"status": status, "save_file_fid": "f"}
            self.assertTrue(pending_save(row))
            self.assertTrue(incomplete_save(row))
            self.assertFalse(can_verify_reset(row))
        self.assertTrue(can_verify_reset(self.intent(save_task_id="queued")))
        self.assertFalse(can_verify_reset(self.intent(save_started_at=True, save_task_id="queued")))
        self.assertFalse(can_verify_reset(self.intent()))

    def test_next_action_preserves_uncertainty(self):
        self.assertEqual(poll_save_action(None, submitted=False), "manual_review")
        self.assertEqual(poll_save_action(None, submitted=True), "wait_readback")
        self.assertEqual(poll_save_action(7, submitted=False), "query_task")
        for task in ("", "0", True, " task ", -1):
            self.assertEqual(poll_save_action(task, submitted=True), "invalid_task")
        row = self.intent()
        self.assertEqual(empty_destination_recovery(row, [], exact_target=False), "inspect_source")
        for entries in (None, (), [{"name": "other"}]):
            self.assertEqual(empty_destination_recovery(row, entries, exact_target=False), "manual_review")
        self.assertEqual(empty_destination_recovery(self.intent(save_file_fid="f"), [], exact_target=False), "manual_review")
        self.assertEqual(empty_destination_recovery(self.intent(save_task_id="t"), [], exact_target=False), "resume")
        self.assertEqual(empty_destination_recovery(row, [], exact_target=True), "resume")
        with self.assertRaises(TransferConflict):
            empty_destination_recovery(self.intent(status="unknown"), [], exact_target=True)

    def test_readback_rejects_conflicting_identity(self):
        file = {"name": "film.mkv", "fid": "f", "size": 10, "is_dir": False}
        self.assertIs(verified_target([file], "film.bin", 10, "f"), file)
        self.assertIsNone(verified_target([file], "film.bin", 10))
        for conflicting in ([file, {**file, "name": "other.mkv"}], [file, {**file, "name": "FILM.MKV", "fid": "g"}]):
            with self.assertRaises(TransferNotReady):
                verified_target(conflicting, "film.mkv", 10)
        with self.assertRaises(TransferNotReady):
            verified_target([file], "film.mp4", 10, "f")
        with self.assertRaises(TransferNotReady):
            verified_target([{**file, "size": True}], "film.mkv", 1)
        with self.assertRaises(TransferFailed):
            verified_target([{**file, "is_dir": True}], "film.mkv", 10)
        TargetReadback("/a/film.mkv", 10, "f").verify(self.intent(save_file_fid="f"))
        with self.assertRaises(TransferConflict):
            TargetReadback("/a-sibling/film.mkv", 10, "f").verify(self.intent(save_file_fid="f"))
        with self.assertRaises(TransferConflict):
            TargetReadback("/a/film.mkv", 2**63, "f")


class CandidateRulesTests(unittest.TestCase):
    def test_rank_boundaries_kind_and_stable_ties(self):
        def candidate(name, url):
            return SimpleNamespace(name=name, share_url=url)

        exact = candidate("精确文件 1080p", "b")
        high = candidate("有资格 2160p", "a")
        barely = candidate("最低门槛", "c")
        wrong = candidate("真人剧版 2160p", "d")
        poor = candidate("低分 2160p", "e")
        no_share = candidate("无来源 2160p", "")
        scores = [(84, high), (85, exact), (30, barely), (99, wrong), (29, poor), (99, no_share)]
        level = lambda name: media_quality.quality_hint(name)["level"]
        self.assertEqual(candidate_rules.rank_scored_candidates(scores, "动漫", level), [exact, high, barely])
        rows = [("1080p", 40, high), ("1080p", 40, exact)]
        self.assertEqual(candidate_rules.order_ranked_candidates([exact, high, barely], rows), [exact, high, barely])
        rows.append(("4k", 99, barely))
        self.assertEqual(candidate_rules.order_ranked_candidates(
            [exact, high, barely], rows, {"preferred_tier": "1080p"}), [exact, high, barely])
        self.assertEqual(candidate_rules.tier_preference_key("invalid", "invalid"), (0, 0, 0))
        self.assertEqual(candidate_rules.dir_affinity(r"Season 02\HEVC\ep.mkv", "season 02/HEVC"), 2)
        self.assertEqual(candidate_rules.dir_affinity("Season 02/AV1/ep.mkv", "season 02/HEVC"), 1)

    def test_exact_quality_evidence_and_variant(self):
        self.assertEqual(media_quality.classify_dimensions(3840, 1600), "4k")
        self.assertEqual(media_quality.classify_dimensions(3839, 1600), "2k")
        self.assertEqual(media_quality.classify_dimensions(float("inf"), 1080), "unknown")
        hint = media_quality.video_quality_hint({"name": "release.2160p.mkv", "video_width": 1920, "video_height": 1080})
        self.assertEqual((hint["tier"], hint["evidence"]), ("1080p", "quark_meta"))
        hint = media_quality.video_quality_hint({"name": "release.mkv", "video_height": "invalid"}, share_title="2160p")
        self.assertEqual((hint["tier"], hint["evidence"], hint["verified"]), ("4k", "share_title", False))
        tags = {"resolution": 2160, "dynamic_range": "dv", "dv_requires_support": True, "audio": "original", "remux": False}
        for variant in ("hdr", "sdr", "dubbed", "remux"):
            self.assertFalse(media_quality.matches_variant(tags, variant))
        self.assertTrue(media_quality.matches_variant(tags, ""))

    def test_season_and_programme_labels_are_distinct(self):
        self.assertEqual(season_coverage.season_coverage("例片 全三季"), {1, 2, 3})
        self.assertIsNone(season_coverage.season_coverage("未标季 2160p"))
        self.assertEqual(season_coverage.classify_by_rules("/parent/series.S02E03.mkv", 2)[0], 3)
        self.assertIsNone(season_coverage.classify_by_rules("/parent/series.S01E03.mkv", 2)[0])
        self.assertEqual([value for _, value in season_coverage.air_date_markers(
            "2024-02-29 2025-02-29 20262160p")], ["20240229", ""])


if __name__ == "__main__":
    unittest.main()
