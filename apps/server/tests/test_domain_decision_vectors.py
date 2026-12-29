"""Portable input/output examples for Python and future Rust decision tests."""

from pathlib import Path
import sys
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from quark_vod.domain.candidate_rules import order_ranked_candidates
from quark_vod.domain.drive_paths import DrivePaths, valid_target_path
from quark_vod.domain.source_identity_rules import (
    MatchDecision, media_rejection, programme_rejection, release_year_conflicts, resolution_state,
)
from quark_vod.domain.transfer_errors import TransferFailed, TransferNotReady
from quark_vod.domain.transfer_state import (
    TransferConflict, empty_destination_recovery, pending_save, poll_save_action, verified_target,
)

# Fixtures contain only values, with arrays projected to tuples for Python APIs.
MEDIA = (
    ("blocked before format or duration", {"ban": True, "file_name": "x.txt", "duration": 30}, 1, "blocked"),
    ("missing name", {"file_name": None, "size": 600_000_000}, 1, "not_video"),
    ("archive before duration", {"file_name": "x.rar", "size": 0, "duration": 40}, 1, "not_video"),
    ("short episode", {"file_name": "x.mkv", "size": 100_000_000, "duration": 299}, 1, "short"),
    ("duration boundary", {"file_name": "x.mkv", "size": 100_000_000, "duration": 300}, 1, None),
)
PROGRAMME_INPUT = {
    "ambiguous": False, "issue": [7, "上"], "target_issue": [6, "上"],
    "kind": "extra", "target_kind": "main", "dates": ["20261124"],
    "aired": "20261125", "episode": 11,
}
PROGRAMME = (
    ("ambiguous before all other evidence", {"ambiguous": True}, "ambiguous_episode"),
    ("missing target issue before kind", {"target_issue": None}, "issue_unknown"),
    ("segment kind before issue and date", {}, "extras"),
    ("issue before date", {"kind": "main"}, "issue"),
    ("wrong date", {"kind": "main", "issue": [6, "上"]}, "date"),
    ("matched", {"kind": "main", "issue": [6, "上"], "dates": ["20261125"]}, None),
)
YEARS = (
    ("same-name remake", "2024", ["2025"], 0, False, False, False, True),
    ("cross-year premiere", "2024", ["2025"], 1, True, False, False, False),
    ("adaptation overrides TV drift", "2024", ["2025"], 1, True, False, True, True),
    ("later season within ten years", "2014", ["2024"], 2, True, True, False, False),
    ("later season beyond ten years", "2014", ["2025"], 2, True, True, False, True),
)
OUTCOMES = (
    (True, False, [["conflict", "year"]], "matched"),
    (False, False, [["needs_resolution", "identity"]], "incomplete"),
    (False, True, [["conflict", "year"], ["needs_resolution", "identity"]], "needs_resolution"),
    (False, True, [["conflict", "year"], ["conflict", "episode"]], "conflict"),
    (False, True, [["conflict", "episode"]], "missing"),
)
CANDIDATES = ("first", "second", "fallback", "hd")
INSPECTED = (("4k", 80, "second"), ("1080p", 90, "hd"), ("4k", 80, "first"))
ORDERS = (
    (None, ["hd", "first", "second", "fallback"]),
    ({"preferred_tier": "4k"}, ["first", "second", "hd", "fallback"]),
)
MOUNT = ["/write/managed", "/write", "/read", "/read/custom"]
PATHS = (
    ("/read/custom/vod_01/片.mkv", "/write/managed/vod_01/片.mkv", True, ["vod_01", "片.mkv"]),
    ("/read/managed/vod_01/片.mkv", "/write/managed/vod_01/片.mkv", True, ["vod_01", "片.mkv"]),
    ("/read/custom-sibling/vod_01/片.mkv", "/write/custom-sibling/vod_01/片.mkv", False, []),
    ("/read/custom/vod_01/../片.mkv", "/write/managed/vod_01/../片.mkv", False, []),
    ("/write/managed/vod_01/sub/片.mkv", "/write/managed/vod_01/sub/片.mkv", True, []),
)
INTENT = {
    "status": "saving", "save_started_at": 100, "save_target": "/write/managed/vod_01/片.bin",
    "file_size": 120, "save_task_id": None, "save_file_fid": None, "remote_path": None,
}
READBACK = {"name": "片.mkv", "fid": "f", "size": 120, "is_dir": False}
READBACKS = (
    ([READBACK], "片.mkv", None, "f"),
    ([READBACK], "片.bin", None, None),
    ([READBACK], "片.bin", "f", "f"),
    ([READBACK, {**READBACK, "fid": "g"}], "片.mkv", None, "TransferNotReady"),
    ([{**READBACK, "is_dir": True}], "片.mkv", None, "TransferFailed"),
)
RECOVERIES = (
    ({}, [], False, "inspect_source"),
    ({"save_file_fid": "f"}, [], False, "manual_review"),
    ({"save_task_id": "t"}, [], False, "resume"),
    ({}, [READBACK], True, "resume"),
    ({}, None, False, "manual_review"),
    ({"save_started_at": None}, [], True, "TransferConflict"),
)


class DomainDecisionVectors(unittest.TestCase):
    def test_identity_gate_codes_and_order(self):
        for label, item, season, expected in MEDIA:
            with self.subTest(label=label):
                self.assertEqual(media_rejection(item, season), expected)
        for label, overrides, expected in PROGRAMME:
            with self.subTest(label=label):
                evidence = PROGRAMME_INPUT | overrides
                for field in ("issue", "target_issue", "dates"):
                    if evidence[field] is not None:
                        evidence[field] = tuple(evidence[field])
                self.assertEqual(programme_rejection(**evidence), expected)

    def test_identity_year_and_resolution_order(self):
        for label, wanted, found, season, tv, season_proven, edition, expected in YEARS:
            with self.subTest(label=label):
                self.assertEqual(release_year_conflicts(
                    wanted, found, season=season, tv_evidence=tv, season_evidence=season_proven,
                    edition=edition,
                ), expected)
        for matched, complete, evidence, expected in OUTCOMES:
            decisions = {i: MatchDecision(state, code, "") for i, (state, code) in enumerate(evidence)}
            with self.subTest(expected=expected):
                self.assertEqual(resolution_state(matched, decisions, complete), expected)

    def test_equal_rankings_follow_original_order(self):
        rows = {key: SimpleNamespace(key=key) for key in CANDIDATES}
        ranked = [(tier, score, rows[key]) for tier, score, key in INSPECTED]
        for preference, expected in ORDERS:
            with self.subTest(preference=preference):
                result = order_ranked_candidates(list(rows.values()), ranked, preference)
                self.assertEqual([row.key for row in result], expected)

    def test_mount_and_target_path_boundaries(self):
        paths = DrivePaths(*MOUNT)
        for raw, write, contained, leaf in PATHS:
            with self.subTest(path=raw):
                self.assertEqual(paths.write(raw), write)
                self.assertEqual(paths.contains(raw), contained)
                self.assertEqual(list(paths.leaf_parts(raw)), leaf)
        for path, expected in (("/a/b", True), ("/a//b", False), ("/a/../b", False), ("/a/b/", False)):
            with self.subTest(path=path):
                self.assertEqual(valid_target_path(path), expected)

    def test_save_unique_readback_and_recovery(self):
        for status, expected in (("done", False), ("cleaned", False), ("failed", True), ("saving", True)):
            with self.subTest(status=status):
                self.assertEqual(pending_save({"status": status, "save_file_fid": "f"}), expected)
        for entries, name, fid, expected in READBACKS:
            with self.subTest(name=name, fid=fid, expected=expected):
                try:
                    result = verified_target(entries, name, 120, fid)
                    output = None if result is None else result["fid"]
                except (TransferNotReady, TransferFailed) as exc:
                    output = type(exc).__name__
                self.assertEqual(output, expected)
        for fields, entries, exact, expected in RECOVERIES:
            with self.subTest(fields=fields, expected=expected):
                try:
                    output = empty_destination_recovery(INTENT | fields, entries, exact_target=exact)
                except TransferConflict as exc:
                    output = type(exc).__name__
                self.assertEqual(output, expected)
        for task, submitted, expected in ((None, False, "manual_review"),
                                          (None, True, "wait_readback"),
                                          ("t", False, "query_task"), ("0", True, "invalid_task")):
            with self.subTest(task=task, submitted=submitted):
                self.assertEqual(poll_save_action(task, submitted=submitted), expected)


if __name__ == "__main__":
    unittest.main()
