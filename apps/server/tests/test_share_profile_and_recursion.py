"""Share inventory, recursion and token-only API regressions; synthetic data only."""
import copy
import io
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
import urllib.error
from unittest.mock import Mock, patch

BOOT = tempfile.TemporaryDirectory(prefix='vod-share-profile-')
os.environ.update(VOD_BASE_DIR=BOOT.name, VOD_DATA_DIR=BOOT.name + '/data',
                  AI_PARSE_ENABLED='0', QUARK_COOKIE='')
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from fastapi import FastAPI, Header, HTTPException
from fastapi.testclient import TestClient
from quark_vod.application.playback import coordinator
from quark_vod.application.playback import resolution as playback_resolution
from quark_vod.api.admin import cinema_api
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import db
from quark_vod.engine.matching import name_parser
from quark_vod.engine.search import search
from quark_vod.engine.quality import share_profile
from quark_vod.integrations.strm import strm_manager
from quark_vod.workers.maintenance.auditor import VodAuditor
from quark_vod.domain.identity import Work
from quark_vod.application.cinema import sources as portal
from quark_vod.engine.quality.quality import (TIERS, classify_dimensions, parse_media_tags, quality_hint,
                               video_quality_hint, video_rank)
from quark_vod.engine.drives.providers.quark_drive import QuarkDrive
from quark_vod.engine.transfer.transfer import TransferService
from quark_vod.domain.transfer_errors import TransferFailed
from quark_vod.infrastructure.http.request_context import request_context as _request_context
from quark_vod.engine.transfer.transfer_runtime import _SHARE_TREE_CACHE, _SHARE_TREE_CACHE_LOCK

GIB = 1024**3
URL = 'https://pan.quark.cn/s/syntheticshare'
TITLE = '单身即地狱'
ALIASES = ("Single's Inferno", 'Single’s Inferno')


def file(path, fid='video', size=GIB, **metadata):
    return {'file_name': path.rsplit('/', 1)[-1], 'relative_path': path,
            'fid': fid, 'size': size, **metadata}


def folder(name, fid):
    return {'file_name': name, 'fid': fid, 'dir': True}


def candidate(name=TITLE, url=URL):
    return search.SearchResult('fixture', 'fixture', name, '', '', [], share_url=url,
                               pan_type='quark', sources=['synthetic'])


class IsolatedCase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.TemporaryDirectory(prefix='vod-profile-case-', dir=BOOT.name)
        self.addCleanup(self.root.cleanup)
        self.addCleanup(db.close)
        self.data = Path(self.root.name) / 'data'
        self.patch = patch.object(config, 'DATA_DIR', str(self.data))
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.net = patch('urllib.request.urlopen', side_effect=AssertionError('external network forbidden'))
        self.net.start()
        self.addCleanup(self.net.stop)
        with _SHARE_TREE_CACHE_LOCK:
            _SHARE_TREE_CACHE.clear()
        share_profile._ERROR_COOLDOWN.clear()
        _request_context.deadline = None
        _request_context.read_cookie = None
        self.tr = TransferService(QuarkDrive(None))
        self.tr.drive.get_cookie = Mock(return_value='synthetic-cookie')
        self.tr.drive.resolve_share = Mock(return_value=('synthetic-stoken', 'syntheticshare', []))
        self.tr.drive.list_share_children = Mock(return_value=[])

    def inspect(self, files=(), **kwargs):
        pages = {'0': []}
        for item in files:
            parent = '0'
            parts = item['relative_path'].split('/')
            for i, name in enumerate(parts[:-1]):
                fid = 'directory-' + '/'.join(parts[:i+1])
                if fid not in pages:
                    pages[parent].append(folder(name, fid))
                    pages[fid] = []
                parent = fid
            pages[parent].append(item)
        self.tr.drive.list_share_children.side_effect = lambda token, pwd, fid: pages[fid]
        self.tr.drive.resolve_share.return_value = ('synthetic-stoken', 'syntheticshare', pages['0'])
        return share_profile.inspect_share_profile(self.tr, URL, **kwargs)


class QualityTests(IsolatedCase):
    def test_native_resolution_and_portrait(self):
        for dimensions, tier in [((3840, 2160), '4k'), ((3840, 1600), '4k'),
                                 ((2560, 1440), '2k'), ((2560, 1080), '2k'),
                                 ((1920, 1080), '1080p'), ((1280, 720), '720p'),
                                 ((854, 480), 'sd'), ((1080, 1920), '1080p')]:
            with self.subTest(dimensions=dimensions):
                w, h = dimensions
                self.assertEqual(classify_dimensions(w, h), tier)
                hint = video_quality_hint({'file_name': '01.mp4', 'video_width': w,
                                           'video_height': h, 'duration': 3600, 'fps': 24})
                self.assertEqual(hint['tier'], tier)
                self.assertEqual(hint['evidence'], 'quark_meta')
                self.assertFalse(hint['verified'])
                self.assertEqual((hint['width'], hint['height'], hint['duration'], hint['fps']), (w, h, 3600, 24))
        for dimensions in ((0, 1080), (-1, 1080), (None, 1080)):
            self.assertEqual(classify_dimensions(*dimensions), 'unknown')

    def test_attached_tokens_and_false_positives(self):
        for name in ('4KHDR', '4KDV', '4K60FPS', '4K120帧', '4K高码', '4K臻彩', 'UHD4K'):
            self.assertEqual(quality_hint(name)['tier'], '4k', name)
        for name in ('14k', 'h4k', 'HDR.REMUX.mkv'):
            self.assertEqual(quality_hint(name)['tier'], 'unknown', name)
        for name, tier in [('2K', '2k'), ('1440p', '2k'), ('1440i', '2k'), ('2560×1080', '2k'),
                           ('1080i', '1080p'), ('FHD', '1080p'), ('720p', '720p'),
                           ('576p', 'sd'), ('480p', 'sd'), ('2160x1080.mp4', '1080p')]:
            self.assertEqual(quality_hint(name)['tier'], tier, name)

    def test_evidence_order_and_honest_inheritance(self):
        raw = file('分享4K/1080P官中/01.mp4', video_width=1280, video_height=720)
        self.assertEqual(video_quality_hint(raw, relative_path=raw['relative_path'])['tier'], '720p')
        raw.pop('video_width')
        raw.pop('video_height')
        hint = video_quality_hint(raw, relative_path=raw['relative_path'], share_title='4K')
        self.assertEqual((hint['tier'], hint['evidence']), ('1080p', 'folder_path'))
        self.assertIn('文件未标注', hint['label'])
        for marker in ('4K', '2K', '1080P', '720P', '480P'):
            hint = video_quality_hint('01.mp4', share_title=marker)
            self.assertEqual(hint['evidence'], 'share_title')
        self.assertEqual(video_quality_hint({'file_name': '01.mp4', 'video_max_resolution': '4k'})['evidence'], 'quark_meta_hint')
        self.assertEqual(video_quality_hint('01.1080P.mp4', share_title='4K')['tier'], '1080p')

    def test_metadata_drives_rank_and_variant(self):
        low = {'name': '样例.S01E01.4K.HDR.mp4', 'size': 10*GIB,
               'share': {'video_width': 1920, 'video_height': 1080}}
        high = {'name': '样例.S01E01.mp4', 'size': GIB,
                'share': {'video_width': 3840, 'video_height': 2160}}
        self.assertGreater(video_rank(high), video_rank(low))
        self.assertEqual(parse_media_tags('01.mp4', meta={'video_width': 2560, 'video_height': 1440})['score'], 350)
        self.assertEqual(parse_media_tags('01.mp4', relative_path='4K高码/01.mp4')['resolution'], 2160)


class IdentityTests(IsolatedCase):
    def test_collection_ancestors_do_not_override_proven_identity(self):
        for path in ('韩综大合集/单身即地狱/S05/单身即地狱.S05E01.1080P.mp4',
                     '韩综大合集/单身即地狱/S05/01.mp4',
                     '韩综大合集/单身即地狱.S05E01.1080P.mp4'):
            self.assertIsNotNone(self.tr.select_share_video([file(path)], TITLE, 5, 1), path)
        for path in ('韩综大合集/单身即地狱/S05/其他作品/01.mp4',
                     '韩综大合集/未知目录/S05/01.mp4',
                     '庆余年 (2019)/其他作品 (2019)/Joy.of.Life.S01E01.mp4'):
            title, season = ('庆余年 (2019)', 1) if '庆余年' in path else (TITLE, 5)
            self.assertIsNone(self.tr.select_share_video([file(path)], title, season, 1,
                                                       aliases=('Joy of Life',)), path)

    def test_season_status_notes_and_release_group_prefixes(self):
        for label in ('S05（4点后上传）', 'S05（持续更新）', '第五季（完结）',
                      '第5季(持续更新)', 'Season 5(Complete)'):
            self.assertIsNotNone(self.tr.select_share_video([file(f'{TITLE}/{label}/01.mp4')], TITLE, 5, 1), label)
        for label in ('S05（番外）', 'S05（真人版）', 'S05（Movie）', 'S05（更新SP）',
                      'S05（Anime更新）', 'S05（S04）', 'S05（第四季）'):
            self.assertIsNone(self.tr.select_share_video([file(f'{TITLE}/{label}/01.mp4')], TITLE, 5, 1), label)
        for tag in ('[Encode-Team]', '【人人字幕组】', '【韩综综合吧】', '[SomeFansub]', '【优质影视】'):
            for marker in ('E01', 'EP01', 'S05E01', '第1集'):
                path = f'{TITLE}/S05/{tag}{marker}.mkv'
                self.assertIsNotNone(self.tr.select_share_video([file(path)], TITLE, 5, 1), path)
        for tag in ('【其他作品】', '【花絮】', '【庆余年2】', '【电影字幕组】'):
            self.assertIsNone(self.tr.select_share_video([file(f'{TITLE}/S05/{tag}E01.mkv')], TITLE, 5, 1), tag)
        for path in ('陌生作品/S05/[Encode-Team]E01.mkv', f'{TITLE}/[Encode-Team]E01.mkv'):
            self.assertIsNone(self.tr.select_share_video([file(path)], TITLE, 5, 1), path)

    def test_multiseason_coverage_and_single_season(self):
        for name, count in [('第一季-第五季', 5), ('第1-5季', 5), ('第1~4季', 4),
                            ('1-2季', 2), ('S01-S05', 5), ('S1~S5', 5), ('全五季', 5), ('五季合集', 5)]:
            self.assertIsNone(search._extract_season_from_name(name), name)
            self.assertEqual(search._extract_season_coverage(name), set(range(1, count+1)), name)
        self.assertEqual(search._extract_season_from_name('S05（4点后上传）'), 5)
        for i in range(1, 31):
            self.assertEqual(search._extract_season_coverage(f'S{i:02d}'), {i})

    def test_possessive_alias_keeps_strict_boundaries(self):
        for alias in ALIASES:
            self.assertTrue(search._matches_full_alias('Singles.Inferno.S01E01.1080p.mp4', alias))
            self.assertFalse(search._matches_full_alias('Singles.Inferno.Other.S01E01.mp4', alias))
            self.assertFalse(search._matches_full_alias('Singles.InfernoX.S01E01.mp4', alias))

    def test_real_world_nested_single_inferno_paths(self):
        fixtures = [
            ('单身即地狱/S05（4点后上传）/01.mp4', 5),
            ('单身即地狱/单身即地狱/1-2季/第一季/Singles.Inferno.S01E01.1080p.官中（繁转简）.mp4', 1),
            ('单身即地狱/单身即地狱/第三季/Singles.Inferno.S03E01.1080p.官中.mp4', 3),
            ('16539-单身即地狱/S01/【tvzongheba】E01.mkv', 1),
            ('001_【韩综】单身即地狱/S01/【tv综合吧】E01.mkv', 1),
            ('[1234]单身即地狱 全五季/S01-S05/第五季/4K高码/01.mp4', 5),
        ]
        for path, season in fixtures:
            with self.subTest(path=path):
                self.assertIsNotNone(self.tr.select_share_video([file(path)], TITLE, season, 1, aliases=ALIASES))
        hint = video_quality_hint('01.mp4', relative_path=fixtures[-1][0])
        self.assertEqual((hint['tier'], hint['evidence']), ('4k', 'folder_path'))

    def test_extra_conflict_and_release_group_safety(self):
        for path in ('单身即地狱/S05/2.14番外 中字/01中字.mp4',
                     '单身即地狱/其他作品/S05/01.mp4',
                     '单身即地狱2/S05/01.mp4', '单身即地狱 真人版/S05/01.mp4',
                     '单身即地狱/Anime/S05/01.mp4', '单身即地狱/Movie/S05/01.mp4',
                     '单身即地狱/OVA/S05/01.mp4', '单身即地狱/S04/01.mp4',
                     '单身即地狱/S05/【其他作品】E01.mkv', '单身即地狱/S05/【花絮】E01.mkv'):
            self.assertIsNone(self.tr.select_share_video([file(path)], TITLE, 5, 1, aliases=ALIASES), path)

    def test_bare_episode_cannot_cross_seasons(self):
        root = file('单身即地狱/01.mp4')
        siblings = [file(f'单身即地狱/S{s:02d}/02.mp4', fid=str(s)) for s in range(1, 5)]
        self.assertIsNone(self.tr.select_share_video([root, *siblings], TITLE, 5, 1, share_title='单身即地狱 S05'))
        root['season_structure'] = [1, 2, 3, 4]
        self.assertIsNone(self.tr.select_share_video([root], TITLE, 5, 1))
        self.assertIsNotNone(self.tr.select_share_video([file('单身即地狱/S05/01.mp4')], TITLE, 5, 1))

    def test_blank_episode_title_requires_trusted_parent(self):
        for path in ('E01.mkv', 'Foreign Work/S05/E01.mkv', 'Foreign Work/S05/【tvzongheba】E01.mkv'):
            self.assertIsNone(self.tr.select_share_video([file(path)], TITLE, 5, 1), path)

    def test_ban_and_short_video_filters(self):
        good = file('单身即地狱/S05/01.mp4')
        for metadata in ({'ban': True}, {'bad_content': True}, {'duration': 299, 'size': 199*1024**2}):
            self.assertEqual(self.tr.match_share_videos([dict(good, **metadata)], TITLE, 5, 1), [])
        self.assertIsNotNone(self.tr.select_share_video([dict(good, duration=301, size=199*1024**2)], TITLE, 5, 1))

    def test_match_all_sorted_and_exact_fid_enforced(self):
        files = [file('单身即地狱/S05/01.mp4', fid='low', video_width=1920, video_height=1080),
                 file('单身即地狱/S05/01.mkv', fid='high', video_width=3840, video_height=2160)]
        self.assertEqual([v['share']['fid'] for v in self.tr.match_share_videos(files, TITLE, 5, 1)], ['high', 'low'])
        self.assertEqual(self.tr.select_share_video(files, TITLE, 5, 1, selected_fid='low')['share']['fid'], 'low')
        self.assertIsNone(self.tr.select_share_video(files, TITLE, 5, 1, selected_fid='foreign'))


class TraversalTests(IsolatedCase):
    def test_range_folder_not_pruned_and_metadata_preserved(self):
        roots = [folder(TITLE, 'work')]
        pages = {'work': [folder('S01-S05', 'range')], 'range': [folder('第五季', 's5')],
                 's5': [folder('4K高码', 'quality')],
                 'quality': [file('01.mp4', video_width=3840, video_height=2160)]}
        self.tr.drive.list_share_children.side_effect = lambda token, pwd, fid: pages[fid]
        tree = self.tr.walk_share_tree('token', 'range-id', roots, season=5)
        self.assertEqual(tree['dir_count'], 4)
        self.assertEqual(tree['files'][0]['parent_fid'], 'quality')
        self.assertEqual(tree['files'][0]['video_width'], 3840)
        self.assertIsNotNone(self.tr.select_share_video(tree['files'], TITLE, 5, 1))

    def test_cache_shared_across_instances_and_full_scan_reused(self):
        self.tr.drive.list_share_children.return_value = [file('01.mp4')]
        tree = self.tr.walk_share_tree('one', 'cache-id', [folder('S05', 's5')])
        other = TransferService(QuarkDrive(None))
        other.drive.get_cookie = self.tr.drive.get_cookie
        other.drive.list_share_children = Mock(side_effect=AssertionError('cached scan must not request'))
        self.assertEqual(other.share_files('two', 'cache-id', [], season=5), tree['files'])
        tree['files'][0]['file_name'] = 'mutated'
        self.assertEqual(other.share_files('two', 'cache-id', [], season=5)[0]['file_name'], '01.mp4')

    def test_cache_account_isolation_ttl_and_lru(self):
        self.tr.walk_share_tree('token', 'shared', [file('a.mp4')])
        other = TransferService(QuarkDrive(None))
        other.drive.get_cookie = Mock(return_value='another-synthetic-account')
        self.assertEqual(other.share_files('token', 'shared', [file('b.mp4')])[0]['file_name'], 'b.mp4')
        with _SHARE_TREE_CACHE_LOCK:
            for key, (_, value) in list(_SHARE_TREE_CACHE.items()):
                _SHARE_TREE_CACHE[key] = (0, value)
        self.assertEqual(self.tr.share_files('token', 'shared', [file('fresh.mp4')])[0]['file_name'], 'fresh.mp4')
        for i in range(130):
            self.tr.walk_share_tree('token', 'bounded' + str(i), [])
        self.assertLessEqual(len(_SHARE_TREE_CACHE), 128)

    def test_all_truncation_bounds_are_honest_and_strict_callers_fail(self):
        for options, reason in [({'max_depth': 0}, 'max_depth'), ({'max_dirs': 0}, 'max_dirs'),
                                ({'max_entries': 1}, 'max_entries')]:
            with self.subTest(reason=reason):
                with _SHARE_TREE_CACHE_LOCK:
                    _SHARE_TREE_CACHE.clear()
                tree = self.tr.walk_share_tree('token', reason, [file('root.mp4'), folder('deep', 'deep')],
                                               allow_truncated=True, **options)
                self.assertTrue(tree['truncated'])
                self.assertEqual(tree['truncation_reason'], reason)
                self.assertEqual(len(tree['files']), 1)
                with self.assertRaises(TransferFailed):
                    self.tr.walk_share_tree('token', reason, [file('root.mp4'), folder('deep', 'deep')], **options)
        with self.assertRaises(TransferFailed):
            self.tr.share_files('token', 'strict', [folder('deep', 'deep')], max_depth=0)

    def test_priority_and_deadline_and_extras(self):
        roots = [folder('无关目录', 'unrelated'), folder('单身即地狱 S05', 'target'), folder('花絮', 'extra')]
        self.tr.walk_share_tree('token', 'priority', roots, season=5, priority_terms=(TITLE,))
        self.assertEqual(self.tr.drive.list_share_children.call_args_list[0].args[-1], 'target')
        self.assertNotIn('extra', [c.args[-1] for c in self.tr.drive.list_share_children.call_args_list])
        self.tr.drive.list_share_children.reset_mock()
        tree = self.tr.walk_share_tree('token', 'full-extras', roots, season=None)
        self.assertIn('花絮', tree['dirs'])
        _request_context.deadline = time.monotonic() + 0.01
        tree = self.tr.walk_share_tree('token', 'deadline', roots, allow_truncated=True)
        self.assertEqual(tree['truncation_reason'], 'deadline')
        _request_context.deadline = None

    def test_full_inventory_prioritizes_target_season_without_pruning(self):
        self.tr.walk_share_tree('token', 'full-priority',
            [folder('第一季', 's1'), folder('第五季', 's5')], priority_terms=('S05',))
        self.assertEqual([call.args[-1] for call in self.tr.drive.list_share_children.call_args_list], ['s5', 's1'])

    def test_paginated_partial_files_are_visible_but_never_strict_cached(self):
        error = TransferFailed('分享目录分页不完整')
        error.partial_items = [file('01.mp4')]
        self.tr.drive.list_share_children.side_effect = error
        roots = [folder(TITLE, 'root')]
        tree = self.tr.walk_share_tree('token', 'partial-page', roots, allow_truncated=True)
        self.assertEqual(tree['truncation_reason'], 'pagination')
        self.assertEqual(len(tree['files']), 1)
        with self.assertRaises(TransferFailed):
            self.tr.share_files('token', 'partial-page', roots)


class PersistentProfileTests(IsolatedCase):
    def test_pure_lookup_creates_nothing_and_never_uses_network(self):
        self.assertIsNone(share_profile.get_cached_profile(URL))
        self.assertFalse(self.data.exists())

    def test_existing_cache_lookup_leaves_database_intact_and_only_allows_wal_sidecars(self):
        self.inspect([file('01.mp4')])
        path = self.data / 'share_profile_cache.db'
        before = (path.stat().st_mtime_ns, path.read_bytes())
        self.assertIsNotNone(share_profile.get_cached_profile(URL))
        self.assertEqual(before, (path.stat().st_mtime_ns, path.read_bytes()))
        for sidecar in set(self.data.iterdir()) - {path}:
            self.assertIn(sidecar.name, (path.name + '-wal', path.name + '-shm'))
            self.assertTrue(stat.S_ISREG(sidecar.lstat().st_mode))
            self.assertEqual(stat.S_IMODE(sidecar.stat().st_mode), 0o600)
            if sidecar.name.endswith('-wal'):
                self.assertEqual(sidecar.stat().st_size, 0)

    def test_profile_summary_does_not_call_model_with_ai_enabled(self):
        profile = self.inspect([file('单身即地狱/S05/E01.mp4')])
        with patch.object(config, 'AI_PARSE_ENABLED', True), \
                patch.object(name_parser, 'parse_names_batch', side_effect=AssertionError('cached summary must stay offline')):
            summary = share_profile.summarize_profile(profile, title=TITLE, season=5, episode=1)
        self.assertEqual(summary['match_count'], 1)

    def test_truncated_or_season_pruned_cache_is_refreshed_for_full_scan(self):
        profile = share_profile._empty('truncated')
        profile.update(truncated=True, scan_season=1)
        share_profile._store_profile(URL, profile)
        result = self.inspect([file('01.mp4')])
        self.assertEqual(result['status'], 'ok')
        self.tr.drive.resolve_share.assert_called_once()

    def test_readonly_lookup_sees_committed_wal_without_checkpoint_or_lru_update(self):
        original = self.inspect([file('01.mp4')])
        path = self.data / 'share_profile_cache.db'
        before = path.read_bytes()
        con = sqlite3.connect(path)
        try:
            con.execute('PRAGMA wal_autocheckpoint=0')
            updated = dict(original, checked_at=123)
            con.execute('UPDATE profiles SET accessed_at=0, profile=?', (json.dumps(updated),))
            self.assertEqual(share_profile.get_cached_profile(URL), original)
            con.commit()
            self.assertGreater(Path(str(path) + '-wal').stat().st_size, 0)
            self.assertEqual(share_profile.get_cached_profile(URL), updated)
            self.assertEqual(con.execute('SELECT accessed_at FROM profiles').fetchone()[0], 0)
            self.assertEqual(path.read_bytes(), before)
        finally:
            con.close()
        self.assertEqual(share_profile.get_cached_profile(URL), updated)

    def test_permissions_wal_and_zero_credentials(self):
        item = file('单身即地狱/S05/01.mp4', share_fid_token='synthetic-secret-file-token',
                    stoken='synthetic-secret-stoken', cookie='synthetic-secret-cookie')
        self.assertEqual(self.inspect([item])['status'], 'ok')
        cache = self.data / 'share_profile_cache.db'
        self.assertEqual(stat.S_IMODE(cache.stat().st_mode), 0o600)
        with sqlite3.connect(cache) as con:
            self.assertEqual(con.execute('PRAGMA journal_mode').fetchone()[0], 'wal')
            stored = con.execute('SELECT profile FROM profiles').fetchone()[0]
        self.assertNotIn('synthetic-secret', stored)
        self.assertNotIn('share_fid_token', stored)
        self.assertFalse(share_profile.get_cached_profile(URL)['files'][0]['quality']['verified'])

    def test_symlink_and_sidecar_symlink_rejected(self):
        self.data.mkdir()
        target = Path(self.root.name) / 'untouched'
        target.write_text('protected')
        cache = self.data / 'share_profile_cache.db'
        cache.symlink_to(target)
        with self.assertRaises((ValueError, OSError)):
            share_profile.get_cached_profile(URL)
        with self.assertRaises((ValueError, OSError)):
            self.inspect([file('01.mp4')])
        self.assertEqual(target.read_text(), 'protected')
        cache.unlink()
        self.inspect([file('01.mp4')])
        Path(str(cache) + '-wal').symlink_to(target)
        with self.assertRaises(ValueError):
            share_profile.get_cached_profile(URL)

    def test_ttl_expiry_and_cross_instance_reuse(self):
        self.inspect([file('01.mp4')])
        other = TransferService(QuarkDrive(None))
        other.drive.resolve_share = Mock(side_effect=AssertionError('persistent hit must not use cloud'))
        result = share_profile.inspect_share_profile(other, URL)
        self.assertEqual(result['status'], 'ok')
        other.drive.resolve_share.assert_not_called()
        cache = self.data / 'share_profile_cache.db'
        with sqlite3.connect(cache) as con:
            remaining = con.execute('SELECT expires_at FROM profiles').fetchone()[0] - time.time()
            self.assertTrue(21590 < remaining <= 21600)
            con.execute('UPDATE profiles SET expires_at=0')
        self.assertIsNone(share_profile.get_cached_profile(URL))

    def test_dead_codes_and_transient_errors_never_persist(self):
        for marker in ('41011', '41012', '41031', '41010', '分享链接内没有文件', '已取消', '已失效', '已过期'):
            self.tr.drive.resolve_share.side_effect = TransferFailed(marker)
            self.assertEqual(share_profile.inspect_share_profile(self.tr, URL, force=True)['status'], 'dead')
        for marker in ('HTTP 403', 'HTTP 429', 'timeout', 'network unavailable'):
            url = URL + marker.replace(' ', '')[-6:].replace('HTTP', '')
            self.tr.drive.resolve_share.side_effect = TransferFailed(marker)
            profile = share_profile.inspect_share_profile(self.tr, url)
            self.assertEqual(profile['status'], 'error')
            self.assertIsNone(share_profile.get_cached_profile(url))
            before = self.tr.drive.resolve_share.call_count
            share_profile.inspect_share_profile(self.tr, url)
            self.assertEqual(self.tr.drive.resolve_share.call_count, before)

    def test_archive_empty_and_partial_status(self):
        self.assertEqual(self.inspect([file('media.zip')])['status'], 'zip_only')
        self.assertEqual(self.inspect([file('poster.jpg')], force=True)['status'], 'empty_media')
        self.tr.walk_share_tree = Mock(return_value={'files': [file('01.mp4')],
            'other_counts': {'archives': 0, 'images': 0, 'other': 0}, 'dirs': [], 'dir_count': 120,
            'max_depth_seen': 8, 'truncated': True, 'truncation_reason': 'max_dirs'})
        profile = self.inspect(force=True)
        self.assertEqual(profile['status'], 'truncated')
        with sqlite3.connect(self.data / 'share_profile_cache.db') as con:
            self.assertTrue(3590 < con.execute('SELECT expires_at FROM profiles').fetchone()[0] - time.time() <= 3600)

    def test_force_refreshes_memory_tree_and_url_password_keys_are_isolated(self):
        self.inspect([file('old.mp4')])
        self.assertEqual(self.inspect([file('new.mp4')], force=True)['files'][0]['file_name'], 'new.mp4')
        self.assertIsNone(share_profile.get_cached_profile(URL + '#pwd=abcd'))
        self.assertEqual(share_profile._key(URL + '?pwd=abcd'), share_profile._key(URL + '#pwd=abcd'))

    def test_invalid_url_is_rejected_before_network(self):
        for url in ('http://127.0.0.1/share', URL + '/escape', 'https://user@pan.quark.cn/s/a',
                    'https://pan.quark.cn:443/s/a', URL + '?path=/etc/passwd'):
            with self.assertRaises(ValueError):
                share_profile.inspect_share_profile(self.tr, url)
        self.tr.drive.resolve_share.assert_not_called()

    def test_persistent_cache_bounded_eviction(self):
        with patch.object(share_profile, '_CACHE_LIMIT', 2):
            for i in range(3):
                share_profile._store_profile(URL + str(i), share_profile._empty('dead'))
            self.assertIsNone(share_profile.get_cached_profile(URL + '0'))
            self.assertIsNotNone(share_profile.get_cached_profile(URL + '2'))

    def test_inventory_scope_counts_seasons_and_single_selector_call(self):
        files = [file(f'单身即地狱/S05/单身即地狱.S05E01.{tier if tier != "unknown" else ""}.mp4', fid=tier,
                      video_width=w, video_height=h) for tier, w, h in
                 [('4k', 3840, 2160), ('2k', 2560, 1440), ('1080p', 1920, 1080),
                  ('720p', 1280, 720), ('sd', 854, 480), ('unknown', 0, 0)]]
        files += [file('单身即地狱/S01/单身即地狱.S01E01.4K.mp4', fid='s1'),
                  file('单身即地狱/S05/单身即地狱.S05E02.4K.mp4', fid='banned', ban=True)]
        profile = self.inspect(files)
        with patch.object(self.tr, 'match_share_videos', wraps=self.tr.match_share_videos) as matcher:
            summary = share_profile.summarize_profile(profile, transfer=self.tr, title=TITLE, season=5,
                                                       episode=1, aliases=ALIASES, include_tree=True)
        matcher.assert_called_once()
        self.assertEqual(summary['quality_counts'], dict(zip(TIERS, (2, 1, 1, 1, 1, 1))))
        self.assertEqual(summary['scope_quality_counts'], dict.fromkeys(TIERS, 1))
        self.assertEqual(summary['match_count'], 6)
        self.assertEqual([s['season'] for s in summary['seasons']], [1, 5])
        self.assertEqual(summary['matched_best_quality']['evidence'], 'quark_meta')
        listed = [item for group in summary['tree'] for item in group['files']]
        self.assertEqual(next(item for item in listed if 'E02' in item['name'])['filter_reason'], '文件已封禁')
        self.assertEqual(next(item for item in listed if '/S01/' in item['relative_path'])['filter_reason'], '季号不符')

    def test_unlabelled_single_season_scope_and_public_summary(self):
        profile = self.inspect([file(f'{TITLE}/01.1080P.mp4'),
                                file(f'{TITLE}/02.4K.mp4', fid='second'),
                                file(f'{TITLE}/03.4K.mp4', fid='banned', ban=True),
                                file(f'{TITLE}/01.srt', fid='sub', size=1024)])
        summary = share_profile.summarize_profile(profile, title=TITLE, season=1, episode=1, include_tree=True)
        self.assertEqual(summary['scope_quality_counts']['1080p'], 1)
        self.assertEqual(summary['scope_quality_counts']['4k'], 1)
        self.assertEqual(summary['match_count'], 1)
        self.assertIn('share', summary['matched_files'][0])
        public = share_profile.public_summary(summary)
        self.assertNotIn('tree', public)
        self.assertNotIn('matched_files', public)
        self.assertEqual((public['total_videos'], public['banned_videos'], public['subtitle_count']), (3, 1, 1))
        self.assertEqual(public['checked_at'], profile['checked_at'])
        profile['files'].append(file(f'{TITLE}/S02/01.4K.mp4', fid='s2'))
        summary = share_profile.summarize_profile(profile, title=TITLE, season=1, episode=1)
        self.assertFalse(any(summary['scope_quality_counts'].values()))

    def test_truncated_raw_profile_is_reused_without_rescanning(self):
        profile = share_profile._empty('truncated')
        profile.update(truncated=True, truncation_reason='max_dirs', files=[file('01.mp4')])
        share_profile._store_profile(URL, profile)
        self.tr.drive.resolve_share.side_effect = AssertionError('truncated raw cache must be reused')
        cached = share_profile.get_cached_profile(URL)
        self.assertEqual(share_profile.inspect_share_profile(self.tr, URL, season=None,
                                                           allow_truncated=True), cached)
        self.tr.drive.resolve_share.assert_not_called()
        self.tr.drive.resolve_share.side_effect = TransferFailed('incomplete strict scan')
        self.assertEqual(share_profile.inspect_share_profile(self.tr, URL, allow_truncated=False)['status'], 'error')
        self.tr.drive.resolve_share.assert_called_once()

    def test_tree_cap_and_partial_not_scoped_absence(self):
        profile = share_profile._empty('truncated')
        profile.update(truncated=True, truncation_reason='max_entries',
                       files=[file(f'folder/{i:03}.mp4', fid=str(i)) for i in range(600)])
        summary = share_profile.summarize_profile(profile, include_tree=True)
        self.assertEqual(sum(len(g['files']) for g in summary['tree']), 500)
        self.assertTrue(summary['truncated'])


class PortalTests(IsolatedCase):
    def assert_public_dto(self, result):
        self.assertNotIn('matched_files', result['summary'])
        self.assertNotIn('tree', result['summary'])
        for group in result.get('tree', []):
            for item in group['files']:
                self.assertLessEqual(set(item), {'name', 'relative_path', 'size', 'duration', 'quality',
                    'ban', 'matched', 'filter_reason', 'season_hint', 'episode_hint'})
        self.assertNotIn('synthetic-private', json.dumps(result))

    def setUp(self):
        super().setUp()
        self.work = {'folder': TITLE, 'season': 5, 'episode': 1, 'seasons': [1, 5], 'detail': {},
                     'item': {'cat': '综艺', 'title': TITLE, 'year': '', 'media_type': 'tv'}}
        self.token = 'synthetic_candidate_token'
        self.choice = {'work': self.work, 'candidate': candidate()}
        portal._candidates.clear()
        portal._raw_candidates.clear()
        portal._remember(portal._candidates, self.token, self.choice)
        self.auth = {'Authorization': 'Bearer synthetic-admin'}

    def test_source_search_promotes_matches_and_demotes_confirmed_absence(self):
        good = candidate(TITLE + ' 1080p', URL + 'good')
        unchecked = candidate(TITLE + ' 4K', URL + 'unknown')
        dead = candidate(TITLE + ' 4K', URL + 'dead')
        missing = candidate(TITLE + ' 4K', URL + 'missing')
        profile = share_profile._empty('ok')
        profile['files'] = [share_profile._clean_file(file('单身即地狱/S05/01.mp4', video_width=3840, video_height=2160))]
        share_profile._store_profile(good.share_url, profile)
        share_profile._store_profile(dead.share_url, share_profile._empty('dead'))
        absent = copy.deepcopy(profile)
        absent['files'] = [file('单身即地狱/S01/01.mp4')]
        share_profile._store_profile(missing.share_url, absent)
        report = {'results': [dead, unchecked, missing, good], 'queries': [], 'nodes': [],
                  'partial': False, 'cached': False}
        with patch.object(portal, '_work', return_value=self.work), patch.object(portal, '_aliases', return_value=ALIASES), \
                patch.object(db, 'get_locked_4k_share', return_value=('', False, '')), \
                patch.object(db, 'find_done_transfer', return_value=None), \
                patch.object(search, 'search_report', return_value=report), \
                patch("quark_vod.engine.search.ranking.score_search_result", return_value=100), \
                patch.object(portal.search_ai, 'is_available', return_value=False), \
                patch.object(TransferService, 'is_ready', return_value=True):
            result = portal.source_search({})
        rows = result['candidates']
        self.assertEqual(rows[0]['share_url'], good.share_url)
        self.assertEqual(rows[1]['share_url'], unchecked.share_url)
        self.assertEqual(rows[0]['quality']['evidence'], 'quark_meta')
        self.assertTrue(result['batch_inspect_available'])
        self.assertEqual(rows[0]['inspection_state'], 'matched')
        self.assert_public_dto(rows[0])

    def test_source_files_tree_exact_tokens_and_full_context(self):
        self.inspect([file('单身即地狱/S05/01.mp4', video_width=3840, video_height=2160),
                      file('单身即地狱/S04/01.mp4', fid='other'),
                      file('单身即地狱/S05/番外/01.mp4', fid='extra')])
        result = portal.list_source_files({'token': self.token})
        self.assert_public_dto(result)
        self.assertEqual(result['state'], 'matched')
        self.assertEqual(len(result['files']), 1)
        row = result['files'][0]
        self.assertEqual(row['path'], '单身即地狱/S05/01.mp4')
        self.assertEqual(row['quality']['tier'], '4k')
        self.assertNotIn('fid', row)
        self.assertEqual(portal._recall(portal._candidates, row['token'])['selected_fid'], 'video')
        reasons = {f['filter_reason'] for group in result['tree'] for f in group['files']}
        self.assertTrue({'', '季号不符', '番外/花絮'}.issubset(reasons))

    def test_batch_two_concurrency_bounded_and_updates_tokens(self):
        lock = threading.Lock()
        active = peak = 0
        def inspect(selected, **kwargs):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.02)
            with lock:
                active -= 1
            self.assertLessEqual(kwargs['timeout'], 8)
            return {'state': 'matched', 'match_count': 1, 'quality': quality_hint('4K'), 'summary': {}, 'error': ''}
        tokens = []
        for i in range(8):
            token = 'synthetic_token_' + str(i)
            portal._remember(portal._candidates, token, self.choice)
            tokens.append(token)
        with patch.object(portal, '_inspect_profile', side_effect=inspect):
            result = portal.inspect_batch({'tokens': tokens, 'force': False})
        self.assertEqual(peak, 2)
        self.assertEqual([r['token'] for r in result['results']], tokens)
        self.assertEqual(len(result['results']), 8)
        self.inspect([file('单身即地狱/S05/01.mp4')])
        portal.inspect_batch({'tokens': [self.token]})
        self.assertEqual(self.choice['inspection_state'], 'matched')
        self.assert_public_dto(portal.inspect_batch({'tokens': [self.token]})['results'][0])

    def test_batch_busy_slots_return_errors_without_work(self):
        slots = SimpleNamespace(acquire=Mock(return_value=False), release=Mock())
        with patch.object(portal, '_batch_slots', slots), patch.object(portal, '_inspect_profile') as inspect:
            result = portal.inspect_batch({'tokens': [self.token]})
        self.assertEqual(result['results'][0]['state'], 'error')
        slots.release.assert_not_called()
        inspect.assert_not_called()

    def test_batch_overall_deadline_returns_without_waiting_for_worker(self):
        class PendingPool:
            def submit(self, *args, **kwargs):
                from concurrent.futures import Future
                return Future()
        def expired(*args, **kwargs):
            raise portal.FutureTimeout()
        with patch.object(portal, '_batch_pool', PendingPool()), \
                patch.object(portal, 'as_completed', side_effect=expired), \
                patch.object(portal, '_inspect_profile') as inspect:
            result = portal.inspect_batch({'tokens': [self.token]})
        self.assertEqual(result['results'][0]['state'], 'error')
        self.assertIn('超时', result['results'][0]['error'])
        inspect.assert_not_called()

    def test_raw_search_tokens_readonly_inspection_and_expiry(self):
        self.inspect([file('单身即地狱/S05/01.mp4', video_width=2560, video_height=1440)])
        report = {'items': [{'name': TITLE, 'share_url': URL}], 'partial': False, 'cached': False}
        with patch.object(portal.PanshareMatrix, 'search_report', return_value=report):
            result = portal.raw_pan_search(TITLE)
        row = result['items'][0]
        self.assert_public_dto(row)
        self.assertRegex(row['token'], r'^[A-Za-z0-9_-]{16,128}$')
        self.assertEqual(row['quality']['tier'], '2k')
        inspected = portal.inspect_raw_share({'token': row['token']})
        self.assert_public_dto(inspected)
        self.assertEqual(inspected['state'], 'matched')
        self.assertEqual(inspected['share_url'], URL)
        self.assertTrue(inspected['tree'])
        portal._raw_candidates[row['token']] = (0, candidate())
        with self.assertRaises(ValueError):
            portal.inspect_raw_share({'token': row['token']})

    def test_http_auth_payload_and_token_only_boundary(self):
        def auth(authorization: str = Header('')):
            if authorization != self.auth['Authorization']:
                raise HTTPException(401)
        app = FastAPI()
        app.include_router(cinema_api.create_router(auth))
        client = TestClient(app)
        for op in ('inspect-batch', 'raw-files'):
            self.assertEqual(client.post('/api/admin/cinema/' + op, json={}).status_code, 401)
        for payload in ({'tokens': []}, {'tokens': ['x'*16]*9}, {'tokens': 'x'*16},
                        {'tokens': [3]}, {'tokens': ['https://evil.invalid/path']},
                        {'tokens': ['x'*16], 'force': 1}, {'tokens': ['x'*16], 'share_url': URL}):
            self.assertEqual(client.post('/api/admin/cinema/inspect-batch', json=payload, headers=self.auth).status_code, 400)
        for payload in ({'token': URL}, {'token': 'x'*16, 'share_url': URL}, {'token': 5}):
            self.assertEqual(client.post('/api/admin/cinema/raw-files', json=payload, headers=self.auth).status_code, 400)
        with patch.object(portal, 'inspect_batch', return_value={'code': 0, 'results': []}) as inspect:
            response = client.post('/api/admin/cinema/inspect-batch', json={'tokens': [self.token], 'force': True}, headers=self.auth)
            self.assertEqual(response.status_code, 200)
            inspect.assert_called_once_with({'tokens': [self.token], 'force': True})
        expired = 'missing_handle_1234'
        response = client.post('/api/admin/cinema/raw-files', json={'token': expired}, headers=self.auth)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json(), {
            'error': 'cinema_candidates_expired',
            'code': 'cinema_candidates_expired',
        })

    def test_raw_candidate_cache_is_bounded(self):
        for i in range(325):
            portal._remember(portal._raw_candidates, str(i), candidate(), ttl=1200, limit=320)
        self.assertEqual(len(portal._raw_candidates), 320)
        self.assertIsNone(portal._recall(portal._raw_candidates, '0'))


class IntegrationTests(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.runtime = self.enterContext(coordinator.Playback())

    def test_auditor_uses_native_metadata(self):
        self.tr.share_files = Mock(return_value=[file('单身即地狱/S05/01.mp4', video_width=3840, video_height=2160)])
        audit = VodAuditor(self.tr)
        row = {'has_quark_source': 1, 'best_share_url': URL, 'best_share_title': TITLE,
               'check_status': 'valid_hd', 'checked_at': 0, 'is_4k': 0}
        with patch.object(db, 'get_source_audit', return_value=row), patch.object(db, 'is_dead_source', return_value=False), \
                patch.object(db, 'save_source_audit') as save, \
                patch.object(strm_manager, 'library_search_identity', return_value=(TITLE, ALIASES)):
            result = audit._audit_targets('综艺', TITLE, 5, [1], True)
        self.assertTrue(result[0])
        self.assertTrue(result[1])
        self.assertEqual(save.call_args.kwargs['is_4k'], 1)

    def test_preview_chooses_native_4k_and_reuses_cached_profiles(self):
        work = Work('综艺', TITLE, 5, 1)
        low, high, dead = [candidate(url=URL + suffix) for suffix in ('low', 'high', 'dead')]
        for cand, w, h, size in [(low, 1920, 1080, 10*GIB), (high, 3840, 2160, GIB)]:
            profile = share_profile._empty('ok')
            profile['files'] = [file('单身即地狱/S05/01.mp4', video_width=w, video_height=h, size=size)]
            share_profile._store_profile(cand.share_url, profile)
        share_profile._store_profile(dead.share_url, share_profile._empty('dead'))
        save = Mock(return_value=(123, '/synthetic/video.mp4'))
        preview = Mock(side_effect=AssertionError('cached profiles do not consume preview slots'))
        self.tr.transfer = save
        self.tr.inspect_share_video = preview
        with patch.object(self.runtime.backend, 'get_transfer', return_value=self.tr), patch.object(self.runtime, 'finish', return_value='ready'), \
                patch.object(db, 'find_done_transfer', return_value=None), patch.object(db, 'get_transfer', return_value=None), \
                patch.object(db, 'get_locked_4k_share', return_value=('', False, '')), \
                patch.object(strm_manager, 'library_search_identity', return_value=(TITLE, ALIASES)), \
                patch.object(search, 'search_report', return_value={'results': [low, high, dead], 'partial': False}), \
                patch("quark_vod.engine.search.ranking.rank_candidates", return_value=[low, high, dead]):
            self.assertEqual(playback_resolution.resolve_once(self.runtime._plan(), work), 'ready')
        self.assertEqual(save.call_args.args[-1], high.share_url)
        preview.assert_not_called()

    def test_name_parser_reasoning_retry_and_remembered_endpoint(self):
        name_parser._NO_REASONING_EFFORT.clear()
        response = {'choices': [{'message': {'content': '[{"i":0,"file_name":"a.mkv","episode":1,"confidence":1}]'}}]}
        sent = []
        class Reply:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def read(self):
                return json.dumps(response).encode()
        def transport(req, **kwargs):
            sent.append(json.loads(req.data))
            if len(sent) == 1:
                raise urllib.error.HTTPError(req.full_url, 400, 'unsupported', {}, io.BytesIO(b'{}'))
            return Reply()
        with patch.object(config, 'AI_PARSE_BASE_URL', 'https://model.invalid/v1'), \
                patch.object(config, 'AI_PARSE_MODEL', 'synthetic-model'), \
                patch.object(config, 'AI_PARSE_REASONING_EFFORT', 'low'), \
                patch.object(name_parser, '_load_token', return_value=''), \
                patch('quark_vod.infrastructure.http.api_http.urlopen', side_effect=transport):
            self.assertEqual(name_parser._ask_model(['a.mkv'], 1)[0][0], 1)
            self.assertEqual(name_parser._ask_model(['a.mkv'], 1)[0][0], 1)
        self.assertIn('reasoning_effort', sent[0])
        self.assertNotIn('reasoning_effort', sent[1])
        self.assertNotIn('reasoning_effort', sent[2])

    def test_schema_is_unchanged(self):
        db.init_db()
        self.assertEqual(db._conn().execute('PRAGMA user_version').fetchone()[0], db.SCHEMA_VERSION)


if __name__ == '__main__':
    unittest.main(verbosity=2)
