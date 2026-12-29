"""Offline automation share routing and complete-operation drain regressions."""
from contextlib import nullcontext
import json
from pathlib import Path
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests")]

from quark_vod.engine.transfer.transfer import TransferService
from quark_vod.infrastructure.config import config
sys.path.insert(0, str(Path(__file__).resolve().parent))
import transfer_fixtures as history
from quark_vod.infrastructure.database import db
from quark_vod.engine.transfer import replacement, replacement_journal
from quark_vod.infrastructure.library import protection
from quark_vod.application.automation import vod_automation as automation
from quark_vod.application.cinema import gateway as portal
import test_drive_hotplug as hotplug_fixture

TITLE = hotplug_fixture.TITLE
URL = hotplug_fixture.URL
QUARK_URL = "https://pan.quark.cn/s/automation-fixture"
SOURCE = hotplug_fixture.SOURCE.replace("1080p.mkv", "2160p.mkv")


class AutomationDriveHotplugTests(unittest.TestCase):
    def setUp(self):
        self.fixture = hotplug_fixture.DriveHotplugTests("runTest")
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.fixture.write_bundle(source=SOURCE)
        self.fixture.load()
        self.fixture.configure()
        config.ensure_dirs()
        db.init_db()
        self.start(patch.object(automation, "OpenListClient", return_value=None))
        self.start(patch.object(automation, "maintenance_window", side_effect=nullcontext))
        self.start(patch.object(protection, "pruning_titles", return_value={TITLE}))
        self.start(patch.object(automation, "_old_upgrade_quality", return_value={"score": 0}))
        self.start(patch.object(automation, "notify"))

    def start(self, patcher):
        value = patcher.start()
        self.addCleanup(patcher.stop)
        return value

    def candidates(self, quark=False):
        values = [SimpleNamespace(share_url=URL, name=TITLE + " 2160p")]
        if quark:
            values.insert(0, SimpleNamespace(share_url=QUARK_URL, name=TITLE + " 2160p"))
        return values

    def search(self, candidates):
        report = {"configured": True, "partial": False, "results": candidates}
        self.start(patch.object(automation.search, "search_report", return_value=report))
        self.start(patch.object(automation.search, "rank_candidates", return_value=candidates))
        self.start(patch("quark_vod.engine.search.ranking.rank_candidates", return_value=candidates))

    def unload_quark(self):
        self.fixture.change("drain", "quark")
        self.fixture.change("unload", "quark")

    def audit(self):
        history.seed("电影", TITLE, 0, 0, status="done",
                           share_url=QUARK_URL, remote_path=config.QUARK_VOD_ROOT + "/vod_synthetic/original.1080p.mkv",
                           file_size=hotplug_fixture.SIZE)
        db.save_source_audit("电影", TITLE, 0, 0, has_quark_source=1, is_4k=0,
                             best_share_url=QUARK_URL, best_share_title=TITLE,
                             check_status="valid_hd")

    def test_source_evidence_preserves_preferred_fixture_but_obeys_unload_and_routes_other_drive(self):
        candidates = self.candidates(quark=True)
        self.search(candidates[:1])
        preferred = Mock(spec=TransferService, drive=Mock(), drive_id="quark")
        preferred.resolve_share.return_value = ("token", "share", [])
        preferred.walk_share_tree.return_value = {"status": "ok", "files": []}
        preferred.select_share_video.return_value = {
            "name": TITLE + ".2160p.mkv", "size": hotplug_fixture.SIZE,
            "share": {"fid": "quark-exact", "file_name": TITLE + ".2160p.mkv",
                      "size": hotplug_fixture.SIZE},
        }
        before = automation.source_evidence("电影", TITLE, 0, [0], transfer=preferred)
        self.assertEqual(before["found"][0]["share_url"], QUARK_URL)
        preferred.resolve_share.assert_called_once_with(QUARK_URL)
        preferred.reset_mock()
        self.unload_quark()
        with patch("quark_vod.engine.search.ranking.rank_candidates", return_value=candidates):
            result = automation.source_evidence("电影", TITLE, 0, [0], transfer=preferred)
        self.assertEqual(result["errors"], 1)
        self.assertFalse(result["complete"])
        self.assertFalse(result["no_source"])
        self.assertEqual(result["found"][0]["share_url"], URL)
        self.assertEqual(result["found"][0]["file"]["share"]["fid"], "source")
        self.assertTrue(result["found"][0]["is_4k"])
        preferred.resolve_share.assert_not_called()
        self.assertFalse((self.fixture.data / "synthetic-plugin-cloud.json").exists())

    def test_quality_upgrade_routes_available_drive_and_preserves_shared_cross_drive_rejection(self):
        self.audit()
        tid = history.seed("电影", TITLE, 0, 0, status="done",
            share_url=QUARK_URL, pan_type="quark",
            remote_path=config.QUARK_VOD_ROOT + "/vod_synthetic/original.1080p.mkv",
            file_size=hotplug_fixture.SIZE)
        before = dict(db.get_transfer_by_id(tid))
        self.search(self.candidates(quark=True))
        self.unload_quark()
        rejected = []

        def resolve(selected, *, replace=False, reason=""):
            self.assertTrue(replace)
            self.assertEqual(reason, "quality_upgrade")
            work = selected["work"]
            request = SimpleNamespace(
                cat=work["item"]["cat"], title=work["folder"],
                season=work["season"], episode=work["episode"],
                variant=work["variant"], share_url=selected["candidate"].share_url,
                selected_fid=selected["selected_fid"], reason=reason,
            )
            service = self.fixture.service()
            with self.assertRaises(replacement_journal.ReplacementUnavailable) as caught:
                replacement.replace(request, service, Mock(), Mock())
            rejected.append(caught.exception.code)
            return {"ok": False, "state": "not_ready"}

        with patch.object(portal, "_core_resolve", side_effect=resolve) as resolve_call:
            result = automation.quality_upgrade()
        self.assertEqual(result["checked"], 1)
        self.assertEqual(result["upgraded"], 0)
        self.assertEqual(rejected, ["cross_drive_replacement"])
        resolve_call.assert_called_once()
        selected = resolve_call.call_args.args[0]
        self.assertEqual(selected["candidate"].share_url, URL)
        self.assertEqual(selected["selected_fid"], "source")
        self.assertEqual(dict(db.get_transfer_by_id(tid)), before)
        self.assertFalse((self.fixture.data / "synthetic-plugin-cloud.json").exists())

    def test_both_automation_inspections_keep_admission_across_cross_process_drain(self):
        self.audit()
        self.search(self.candidates())
        child_script = """from contextlib import ExitStack, nullcontext
import json
import sys
from types import SimpleNamespace
from unittest.mock import patch
from quark_vod.engine.drives import drive_plugin_bundle
from quark_vod.application.automation import vod_automation as automation
from quark_vod.infrastructure.library import protection
from quark_vod.application.cinema import gateway as portal
title = "合成影片 (2026)"
url = "https://share.hotplug.invalid/s/fixture"
candidate = SimpleNamespace(share_url=url, name=title+" 2160p")
adapter = drive_plugin_bundle.load_class(drive_plugin_bundle.read_bundle("fixture"))
original = adapter.resolve_share
def paused(self, *args, **kwargs):
    result = original(self, *args, **kwargs)
    print("resolved", flush=True)
    input()
    return result
with ExitStack() as stack:
    stack.enter_context(patch.object(adapter, "resolve_share", paused))
    stack.enter_context(patch.object(automation, "OpenListClient", return_value=None))
    stack.enter_context(patch.object(automation, "maintenance_window", side_effect=nullcontext))
    stack.enter_context(patch.object(protection, "pruning_titles", return_value={title}))
    stack.enter_context(patch.object(automation, "_old_upgrade_quality", return_value={"score":0}))
    stack.enter_context(patch.object(automation, "notify"))
    stack.enter_context(patch.object(portal, "replace_source", return_value={"ok":True,"state":"ready"}))
    stack.enter_context(patch.object(automation.search, "search_report", return_value={
        "configured":True,"partial":False,"results":[candidate]}))
    stack.enter_context(patch.object(automation.search, "rank_candidates", return_value=[candidate]))
    stack.enter_context(patch("quark_vod.engine.search.ranking.rank_candidates", return_value=[candidate]))
    if sys.argv[1] == "source":
        result = automation.source_evidence("电影",title,0,[0])
        print(json.dumps({"found":bool(result["found"]),"errors":result["errors"]}), flush=True)
    else:
        print(json.dumps(automation.quality_upgrade()), flush=True)
"""
        for index, entry in enumerate(("source", "quality")):
            with self.subTest(entry=entry):
                if index:
                    self.fixture.change("unload")
                    self.fixture.load()
                self.audit()
                process = self.fixture.process(child_script, entry)
                self.assertEqual(self.fixture.line(process), "resolved")
                self.fixture.change("drain")
                self.assertTrue(self.fixture.state()["busy"])
                self.fixture.assert_status(409, self.fixture.change, "unload")
                blocked = automation.source_evidence("电影", TITLE, 0, [0])
                self.assertFalse(blocked["found"])
                self.assertFalse(blocked["no_source"])
                self.assertEqual(blocked["errors"], 1)
                self.fixture.release(process)
                output, error = process.communicate(timeout=8)
                self.assertEqual(process.returncode, 0, error[-1500:])
                result = json.loads(output.strip().splitlines()[-1])
                if entry == "source":
                    self.assertTrue(result["found"])
                    self.assertEqual(result["errors"], 0)
                else:
                    self.assertEqual(result["upgraded"], 1)
                self.assertFalse(self.fixture.state()["busy"])
                self.assertFalse((self.fixture.data / "synthetic-plugin-cloud.json").exists())


if __name__ == "__main__":
    unittest.main()
