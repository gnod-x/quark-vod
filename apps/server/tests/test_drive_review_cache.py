"""Native cached inventories must rebuild each new share session before saving.

Exercise actual factories, TransferService, private settings, owner sidecars and
SQLite. Only provider HTTP and OpenList are synthetic; no real account is used.
"""
from copy import deepcopy
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import test_native_drive_lifecycle as fixture
from test_cloud189_baidu_drives import baidu_item, cloud_item, cloud_page
from quark_vod.infrastructure.database import db
from quark_vod.engine.transfer.transfer import TransferService
from quark_vod.domain.transfer_errors import TransferNotReady


class CachedNativeSessionTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixture.NativeDriveLifecycleTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        network = patch("httpx.Client", side_effect=AssertionError("external network forbidden"))
        network.start()
        self.addCleanup(network.stop)

    def configure_nested(self, provider, *, depth=2):
        service, transport, url = self.fixture.configure(provider)
        names = [fixture.TITLE] if depth == 1 else [fixture.TITLE, "1080p"]
        if provider == "cloud189":
            parents = ["share-root"] + ["folder-" + str(index) for index in range(depth)]
            source = [cloud_item("21", fixture.NAME, fixture.SIZE)]

            def listing(query, _data):
                position = parents.index(query["fileId"])
                if position < depth:
                    return cloud_page(folders=[cloud_item(parents[position + 1], names[position], 0)])
                return cloud_page(files=deepcopy(source))

            endpoint = "/api/open/share/listShareDir.action"
        else:
            paths = ["/" + "/".join(names[:index]) for index in range(depth + 1)]
            source = [dict(baidu_item(21, paths[-1] + "/" + fixture.NAME), size=fixture.SIZE)]

            def listing(query, _data):
                current = "/" if query.get("root") == "1" else query["dir"]
                position = paths.index(current)
                if position < depth:
                    return {"errno": 0, "list": [baidu_item(
                        30 + position, paths[position + 1], folder=True)]}
                return {"errno": 0, "list": deepcopy(source)}

            endpoint = "/share/list"
        transport.handlers[endpoint] = listing
        return service, transport, url, source, endpoint

    def fresh_cached_inventory(self, first, transport, url, endpoint):
        token, share_id, roots = first.resolve_share(url)
        warm = first.share_files(token, share_id, roots)
        self.assertEqual(len(warm), 1)
        self.assertGreater(warm[0]["relative_path"].count("/"), 0)
        second = TransferService.for_share(url, self.fixture.openlist, capability="save")
        token, share_id, roots = second.resolve_share(url)
        calls_before = len([call for call in transport.calls if call[1] == endpoint])
        cached = second.share_files(token, share_id, roots)
        self.assertEqual(cached, warm)
        self.assertEqual(len([call for call in transport.calls if call[1] == endpoint]), calls_before)
        return second, token, share_id, cached[0]

    def assert_cached_transfer(self, provider, *, depth):
        first, transport, url, _source, endpoint = self.configure_nested(provider, depth=depth)
        second, _token, _share_id, selected = self.fresh_cached_inventory(
            first, transport, url, endpoint)
        tid, remote = second.transfer(*self.fixture.work.args, url)
        self.assertEqual(db.get_transfer_by_id(tid)["status"], "done")
        self.assertTrue(remote.endswith("/" + selected["file_name"]))
        self.assertEqual(transport.save_count, 1)
        # Another factory for the same cached share/work must still recheck the
        # source and reuse the existing target, with no second cloud save.
        third = TransferService.for_share(url, self.fixture.openlist, capability="save")
        self.assertEqual(third.transfer(*self.fixture.work.args, url), (tid, remote))
        self.assertEqual(transport.save_count, 1)

    def test_cloud189_cached_directory_inspection_then_full_transfer(self):
        self.assert_cached_transfer("cloud189", depth=1)

    def test_baidu_cached_directory_inspection_then_full_transfer(self):
        self.assert_cached_transfer("baidu", depth=1)

    def test_cloud189_deep_cached_inventory_and_later_factory_reuse(self):
        self.assert_cached_transfer("cloud189", depth=2)

    def test_baidu_deep_cached_inventory_and_later_factory_reuse(self):
        self.assert_cached_transfer("baidu", depth=2)

    def assert_cached_later_episode(self, provider):
        first, transport, url, source, endpoint = self.configure_nested(provider)
        series_title = fixture.TITLE
        episode_names = [series_title + ".S01E0" + str(episode) + ".1080p.mkv"
                         for episode in (1, 2)]
        if provider == "cloud189":
            source[:] = [cloud_item(str(20 + episode), name, fixture.SIZE)
                         for episode, name in enumerate(episode_names, 1)]

            def save(_query, data):
                self.assertEqual(data["type"], "SHARE_SAVE")
                entries = json.loads(data["taskInfos"])
                self.assertEqual(len(entries), 1)
                ident = entries[0]["fileId"]
                selected = next(item for item in source if item["id"] == ident)
                self.assertEqual(entries[0]["fileName"], selected["name"])
                self.assertTrue(db._conn().execute(
                    "SELECT 1 FROM transfers WHERE status='saving' AND save_started_at IS NOT NULL"
                ).fetchone())
                transport.save_count += 1
                transport.folders[data["targetFolderId"]].append(
                    cloud_item("saved-" + ident, selected["name"], fixture.SIZE))
                return {"res_code": 0, "taskId": "saved-task-" + ident}

            transport.handlers["/api/open/batch/createBatchTask.action"] = save
        else:
            parent = source[0]["path"].rsplit("/", 1)[0]
            source[:] = [dict(baidu_item(20 + episode, parent + "/" + name), size=fixture.SIZE)
                         for episode, name in enumerate(episode_names, 1)]

            def save(_query, data):
                identifiers = json.loads(data["fsidlist"])
                self.assertEqual(len(identifiers), 1)
                ident = identifiers[0]
                selected = next(item for item in source if item["fs_id"] == ident)
                self.assertTrue(db._conn().execute(
                    "SELECT 1 FROM transfers WHERE status='saving' AND save_started_at IS NOT NULL"
                ).fetchone())
                transport.save_count += 1
                transport.folders[data["path"]].append(dict(
                    baidu_item(100 + ident, data["path"] + "/" + selected["server_filename"]),
                    size=fixture.SIZE))
                return {"errno": 0, "taskid": "saved-task-" + str(ident)}

            transport.handlers["/share/transfer"] = save
        token, share_id, roots = first.resolve_share(url)
        self.assertEqual(len(first.share_files(token, share_id, roots)), 2)
        for episode in (1, 2):
            service = TransferService.for_share(url, self.fixture.openlist, capability="save")
            token, share_id, roots = service.resolve_share(url)
            before = len([call for call in transport.calls if call[1] == endpoint])
            self.assertEqual(len(service.share_files(token, share_id, roots, season=1)), 2)
            self.assertEqual(len([call for call in transport.calls if call[1] == endpoint]), before)
            tid, remote = service.transfer("剧集", series_title, 1, episode, url)
            self.assertEqual(db.get_transfer_by_id(tid)["status"], "done")
            self.assertTrue(remote.endswith("/" + episode_names[episode - 1]))
        self.assertEqual(transport.save_count, 2)

    def test_cloud189_next_episode_uses_shared_inventory_with_new_session(self):
        self.assert_cached_later_episode("cloud189")

    def test_baidu_next_episode_uses_shared_inventory_with_new_session(self):
        self.assert_cached_later_episode("baidu")

    def assert_changed_cache_rejected(self, provider):
        first, transport, url, source, endpoint = self.configure_nested(provider)
        _second, _token, _share_id, selected = self.fresh_cached_inventory(
            first, transport, url, endpoint)
        original = deepcopy(source[0])
        mutations = []
        if provider == "cloud189":
            mutations = [
                lambda: source[0].update(id="replacement-id"),
                lambda: source[0].update(size=fixture.SIZE + 1),
                lambda: source.append(deepcopy(source[0])),
            ]
        else:
            mutations = [
                lambda: source[0].update(fs_id=200),
                lambda: source[0].update(size=fixture.SIZE + 1),
                lambda: source.append(deepcopy(source[0])),
            ]
        for index, mutate in enumerate(mutations):
            source[:] = [deepcopy(original)]
            second = TransferService.for_share(url, self.fixture.openlist, capability="save")
            token, share_id, roots = second.resolve_share(url)
            self.assertEqual(second.share_files(token, share_id, roots)[0], selected)
            mutate()
            with self.subTest(index=index), self.assertRaises(TransferNotReady):
                second.drive.prepare_save(url, token, share_id, selected)
            self.assertEqual(transport.save_count, 0)
        # A successful prepare must not authorize a later changed source.
        source[:] = [deepcopy(original)]
        second = TransferService.for_share(url, self.fixture.openlist, capability="save")
        token, share_id, roots = second.resolve_share(url)
        cached = second.share_files(token, share_id, roots)[0]
        token, share_id, checked = second.drive.prepare_save(url, token, share_id, cached)
        slot = second.paths.root + "/vod_fixture_recheck"
        self.assertTrue(second.drive.mkdir(slot))
        destination = second.drive.folder_id(slot)
        source[0]["size"] = fixture.SIZE + 1
        with self.assertRaises(TransferNotReady):
            second.drive.submit_save(token, share_id, checked, destination)
        self.assertEqual(transport.save_count, 0)

    def test_cloud189_cached_source_changed_or_ambiguous_never_saves(self):
        self.assert_changed_cache_rejected("cloud189")

    def test_baidu_cached_source_changed_or_ambiguous_never_saves(self):
        self.assert_changed_cache_rejected("baidu")


if __name__ == "__main__":
    unittest.main()
