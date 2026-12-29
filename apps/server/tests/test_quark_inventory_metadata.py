"""Quark's real pagination envelope must preserve strict inventory checks."""

import copy
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

if os.environ.get('QV_TEST_INSTALLED') != '1':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from quark_vod.engine.drives.providers import quark_accounts
from quark_vod.engine.drives.providers.quark_drive import QuarkDrive
from quark_vod.domain.transfer_errors import TransferFailed
from quark_vod.infrastructure.http.request_context import request_context as _request_context


class QuarkInventoryMetadataTests(unittest.TestCase):
    def test_page_limit_and_rename_receipts(self):
        drive = QuarkDrive()
        with patch.object(drive, "_request", return_value=self.response([self.entry()], 51)) as peer:
            with self.assertRaises(TransferFailed):
                drive.list_folder("folder", size=1)
            peer.assert_called_once()
            for reply in ({}, {"code": False}, {"status": 200, "code": 1},
                          {"code": 0, "status": 403}, {"code": 0, "data": {"fid": "other"}}):
                peer.return_value = reply
                self.assertFalse(drive.rename_file("one", "one.mkv"))
            peer.return_value = {"code": 0, "status": 200, "data": {"fid": "one", "file_name": "one.mkv"}}
            self.assertTrue(drive.rename_file("one", "one.mkv"))
            peer.reset_mock()
            self.assertFalse(drive.rename_file("one", "../outside"))
            peer.assert_not_called()

    @staticmethod
    def entry(fid='one', name='one.mkv'):
        return {'fid': fid, 'file_name': name, 'dir': False, 'size': 100}

    @staticmethod
    def response(entries, total):
        return {'status': 200, 'code': 0, 'data': {'list': entries},
                'metadata': {'_page': 1, '_size': 100, '_total': total}}

    def test_top_level_metadata_accepts_empty_and_populated_inventory(self):
        for entries in ([], [self.entry()]):
            with self.subTest(entries=entries):
                response = self.response(entries, str(len(entries)))
                before = copy.deepcopy(response)
                self.assertEqual(QuarkDrive._inventory_page(response, None, set(), set()),
                                 (entries, len(entries)))
                self.assertEqual(response, before)

    def test_legacy_data_totals_remain_supported(self):
        for key in ('_total', 'total'):
            with self.subTest(key=key):
                response = {'code': 0, 'data': {'list': [self.entry()], key: 1}}
                self.assertEqual(QuarkDrive._inventory_page(response, None, set(), set())[1], 1)

    def test_all_declared_totals_must_agree(self):
        response = self.response([self.entry()], 1)
        response['data'].update(_total='1', total=1)
        response['metadata']['total'] = '1'
        self.assertEqual(QuarkDrive._inventory_page(response, None, set(), set())[1], 1)
        for container, key in (('data', '_total'), ('data', 'total'), ('metadata', 'total')):
            with self.subTest(container=container, key=key):
                conflicting = copy.deepcopy(response)
                conflicting[container][key] = 2
                with self.assertRaises(TransferFailed):
                    QuarkDrive._inventory_page(conflicting, None, set(), set())

    def test_missing_malformed_and_changing_metadata_cannot_prove_absence(self):
        malformed = (None, [], '', {'_total': None}, {'_total': True},
                     {'_total': -1}, {'_total': 10001}, {'_total': '1.0'},
                     {'_total': '１'}, {'_total': '000000001'}, {'_count': 0})
        for metadata in malformed:
            with self.subTest(metadata=metadata), self.assertRaises(TransferFailed):
                response = self.response([], 0)
                response['metadata'] = metadata
                QuarkDrive._inventory_page(response, None, set(), set())
        with self.assertRaises(TransferFailed):
            QuarkDrive._inventory_page(self.response([], 0), 1, set(), set())
        with self.assertRaises(TransferFailed):
            QuarkDrive._inventory_page({'code': 0, 'data': {'list': []}}, None, set(), set())

    def test_metadata_keeps_entry_identity_and_duplicate_guards(self):
        first = self.entry()
        invalid = (dict(first, fid=''), dict(first, dir=None), dict(first, size=True),
                   dict(first, file_name='../escape'))
        for entry in invalid:
            with self.subTest(entry=entry), self.assertRaises(TransferFailed):
                QuarkDrive._inventory_page(self.response([entry], 1), None, set(), set())
        for repeated in (first, self.entry('two'), self.entry(name='two.mkv')):
            with self.subTest(repeated=repeated):
                names, fids = set(), set()
                QuarkDrive._inventory_page(self.response([first], 2), None, names, fids)
                with self.assertRaises(TransferFailed):
                    QuarkDrive._inventory_page(self.response([repeated], 2), 2, names, fids)

    def test_owned_and_shared_directories_read_all_metadata_pages(self):
        drive = QuarkDrive()
        pool = Mock()
        pool.generation.return_value = 'synthetic-generation'
        pool.token_cookie.return_value = 'session=synthetic'
        for shared in (False, True):
            pages = [self.response([self.entry()], '2'),
                     self.response([self.entry('two', 'two.mkv')], 2)]
            pages[1]['metadata']['_page'] = 2
            with self.subTest(shared=shared), patch.object(drive, '_request', side_effect=pages) as request, \
                    patch.object(drive, 'get_cookie', return_value='session=synthetic'), \
                    patch.object(quark_accounts, 'pool', pool), \
                    patch.object(_request_context, 'read_cookie', None, create=True), \
                    patch.object(_request_context, 'read_generation', None, create=True):
                rows = (drive.list_share_children('synthetic-token', 'synthetic-share', '0')
                        if shared else drive.list_folder('synthetic-folder', size=1))
                self.assertEqual([row['fid'] for row in rows], ['one', 'two'])
                self.assertEqual(request.call_count, 2)

    def test_owned_and_shared_directories_reject_incomplete_or_changed_pages(self):
        drive = QuarkDrive()
        pool = Mock()
        pool.generation.return_value = 'synthetic-generation'
        for shared in (False, True):
            for second in (self.response([], 2), self.response([self.entry('two', 'two.mkv')], 3)):
                with self.subTest(shared=shared, second=second), \
                        patch.object(drive, '_request', side_effect=[self.response([self.entry()], 2), second]), \
                        patch.object(drive, 'get_cookie', return_value='session=synthetic'), \
                        patch.object(quark_accounts, 'pool', pool), \
                        patch.object(_request_context, 'read_cookie', None, create=True), \
                        patch.object(_request_context, 'read_generation', None, create=True):
                    with self.assertRaises(TransferFailed):
                        if shared:
                            drive.list_share_children('synthetic-token', 'synthetic-share', '0')
                        else:
                            drive.list_folder('synthetic-folder', size=1)


if __name__ == '__main__':
    unittest.main()
