"""The Compose initializer only owns fresh, root-owned volume roots."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from quark_vod import init_volumes as public
from quark_vod.infrastructure.database import init_volumes as implementation
from quark_vod.infrastructure.database.init_volumes import prepare


class VolumeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.first, self.second = self.root / "first", self.root / "second"
        self.first.mkdir()
        self.second.mkdir()

    def test_compose_entrypoint_shares_one_implementation_and_failure_policy(self):
        self.assertIs(public.prepare, prepare)
        self.assertIs(public.main, implementation.main)
        self.assertIs(public.VOLUMES, implementation.VOLUMES)
        self.assertEqual(public.VOLUMES, (("/init/openlist", 1001), ("/init/cinema", 10001)))
        with patch.object(implementation, "prepare", side_effect=ValueError("keep existing data")) as check:
            with self.assertRaisesRegex(SystemExit, "Volume initialization stopped: keep existing data"):
                public.main()
            check.assert_called_once_with(public.VOLUMES)

    def test_existing_owner_preserves_private_content(self):
        marker = self.first / ".private"
        marker.write_text("keep")
        self.first.chmod(0o700)
        with patch.object(os, "fchown") as change:
            prepare([(self.first, os.getuid())])
            change.assert_not_called()
        self.assertEqual(marker.read_text(), "keep")

    def test_unexpected_owner_or_symlink_is_never_adopted(self):
        (self.second / ".private").touch()
        link = self.root / "link"
        link.symlink_to(self.first)
        with patch.object(os, "fchown") as change:
            for path in [self.second, link]:
                with self.assertRaises(ValueError):
                    prepare([(path, os.getuid() + 1)])
            change.assert_not_called()

    def test_preflight_both_empty_roots_before_chown(self):
        targets = [(self.first, 1001), (self.second, 10001)]
        stat_path, stat_fd = os.stat, os.fstat

        def root_owned(info):
            values = list(info)
            values[4] = 0
            return os.stat_result(values)

        with patch.object(os, "stat", side_effect=lambda *a, **kw: root_owned(stat_path(*a, **kw))), \
             patch.object(os, "fstat", side_effect=lambda fd: root_owned(stat_fd(fd))), \
             patch.object(os, "fchown") as change:
            (self.second / ".hidden").touch()
            with self.assertRaises(ValueError):
                prepare(targets)
            change.assert_not_called()
            (self.second / ".hidden").unlink()
            prepare(targets)
            self.assertEqual([c.args[1:] for c in change.call_args_list], [(1001, 1001), (10001, 10001)])


if __name__ == "__main__":
    unittest.main()
