"""Exact raw Quark file identities survive portal enumeration and inspection."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

if os.environ.get("QV_TEST_INSTALLED") != "1":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from quark_vod.infrastructure.config import config
from quark_vod.application.cinema import sources


class PortalFileSelectionTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(config, "DATA_DIR", root))
        self.raw = {
            "file_name": "Sample.2024.1080p.mkv",
            "size": 600_000_000,
            "fid": "exact-file",
            "relative_path": "Sample (2024)/Sample.2024.1080p.mkv",
        }
        self.video = {
            "name": self.raw["file_name"],
            "size": self.raw["size"],
            "share": self.raw.copy(),
        }
        self.transfer = Mock()
        self.transfer.inspect_share_video.return_value = self.video
        self.selected = {
            "work": {
                "folder": "Sample (2024)",
                "season": 0,
                "episode": 0,
                "detail": {},
                "item": {"title": "Sample", "original_title": "Sample"},
            },
            "candidate": SimpleNamespace(name="Sample", share_url="https://pan.quark.cn/s/synthetic-fixture"),
        }
        self.enterContext(patch.object(sources, "_share_service", return_value=self.transfer))
        self.enterContext(patch.object(sources, "_inspect_profile", return_value={
            "state": "matched",
            "quality": {"level": "unknown"},
            "summary": {"matched_files": [self.video], "tree": []},
        }))
        self.slots = self.enterContext(patch.object(sources, "_inspect_slots"))
        self.slots.acquire.return_value = True
        self.parent = sources._candidates.issue(self.selected)
        self.addCleanup(sources._candidates.pop, self.parent, None)

    def test_enumeration_uses_selected_normalized_name_and_original_fid(self):
        result = sources.list_source_files({"token": self.parent})
        row, = result["files"]
        self.addCleanup(sources._file_candidates.pop, row["token"], None)
        self.assertEqual(row["name"], self.raw["file_name"])
        self.assertEqual(row["size"], self.raw["size"])
        child = sources._resolve_choice_token(row["token"])
        self.assertEqual(child["selected_fid"], "exact-file")
        self.assertEqual(child["inspection"]["fid"], "exact-file")
        self.assertNotIn("fid", row)
        self.assertNotIn("share_url", row)
        self.assertNotIn("share", row)
        self.assertNotIn("selection", row)

    def test_inspection_binds_default_selection_to_the_actual_share_file(self):
        result = sources._inspect(self.selected)
        self.assertEqual(result["fid"], "exact-file")
        self.assertEqual(result["name"], self.raw["file_name"])
        self.slots.acquire.assert_called_once_with(timeout=5)
        self.slots.release.assert_called_once()

    def test_enumeration_does_not_publish_an_unaddressable_file(self):
        self.raw.pop("fid")
        self.video["share"].pop("fid")
        with patch.object(sources._file_candidates, "issue") as issue:
            result = sources.list_source_files({"token": self.parent})
        self.assertEqual(result["files"], [])
        issue.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
