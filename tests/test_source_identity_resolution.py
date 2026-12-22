"""Actual naming grammars, conflicting evidence and persisted scope isolation."""
import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

BOOT = tempfile.TemporaryDirectory(prefix='vod-source-identity-')
os.environ.update(VOD_BASE_DIR=BOOT.name, VOD_DATA_DIR=BOOT.name+'/data',
                  AI_PARSE_ENABLED='0', QUARK_COOKIE='synthetic-account')
sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'app'))
from quark_vod import config, source_bindings, source_identity as identity, source_resolution, search_ai
from quark_vod.quark_drive import QuarkDrive
from quark_vod.transfer import TransferService

TITLE = '甄嬛传 (2011)'
ALIASES = ('后宫·甄嬛传', 'Empresses in the Palace', 'The Legend of Zhen Huan')
URL = 'https://pan.quark.cn/s/synthetic'


def item(episode=1, name=None, parent='甄嬛传 4K【2025-04-15】/甄嬛传 4K', fid=None):
    name = name or f'后宫·甄嬛传.Empresses.in.the.Palace.2011.E{episode:02}.WEB-DL.4k.H265.10bit.AAC-AIU.mp4'
    return {'fid': fid or str(episode), 'parent_fid': 'synthetic-folder', 'file_name': name,
            'relative_path': parent+'/'+name if parent else name, 'size': 3*1024**3}


class IdentityResolutionTests(unittest.TestCase):
    def setUp(self):
        self.transfer = TransferService(QuarkDrive(None))
        self.network = patch('urllib.request.urlopen', side_effect=AssertionError('no network'))
        self.network.start()
        self.addCleanup(self.network.stop)

    def context(self, episode=1, **kwargs):
        return identity.WorkContext(TITLE, 1, episode, ALIASES, tmdb_id=50878, **kwargs)

    def resolve(self, files, episode=1, **kwargs):
        return identity.resolve_inventory(self.transfer, files, self.context(episode), **kwargs)

    def test_original_76_episode_inventory_and_versions(self):
        files = [item(number) for number in range(1, 77)]
        for number in range(1, 77):
            result = self.resolve(files, number)
            self.assertEqual([video['share']['fid'] for video in result.matches], [str(number)])

    def test_episode_parser_runs_once_per_inventory_not_once_per_target(self):
        files = [item(number) for number in range(1, 81)]
        original_parse = self.transfer.extract_episode_num
        original_vid = identity.is_candidate_video
        original_lbl = identity.label_identity
        inv_rev = identity.inventory_fingerprint(files)
        with patch.object(self.transfer, 'extract_episode_num', wraps=original_parse) as parser, \
                patch.object(identity, 'is_candidate_video', wraps=original_vid) as video_check, \
                patch.object(identity, 'label_identity', wraps=original_lbl) as label_check:
            for number in range(1, 81):
                result = self.resolve(files, number, inventory_revision=inv_rev)
                self.assertEqual([v['share']['fid'] for v in result.matches], [str(number)])
        self.assertEqual(parser.call_count, len(files))
        self.assertLessEqual(video_check.call_count, len(files) * 2)
        self.assertLessEqual(label_check.call_count, len(files) * 3)

    def test_directory_index_isolates_different_transfer_parsers(self):
        files = [item(1), item(2)]
        inv_rev = identity.inventory_fingerprint(files)
        class CustomTransfer:
            def extract_episode_num(self, name, season=1):
                return 999
        idx_default = identity.directory_index(files, self.context(1), transfer=self.transfer, revision=inv_rev)
        idx_custom = identity.directory_index(files, self.context(1), transfer=CustomTransfer(), revision=inv_rev)
        self.assertIsNot(idx_default, idx_custom)
        self.assertEqual(set(idx_custom.episode_numbers.values()), {999})

    def test_explicit_episode_survives_1080p_audio_suffix_cleanup(self):
        for number in (1, 5, 7, 15, 25, 57):
            result = self.resolve([item(name=f'甄嬛传.S01E{number:02d}.1080p.mkv', fid=str(number))], number)
            self.assertEqual([video['share']['fid'] for video in result.matches], [str(number)])
        for name, expected in (('甄嬛传.S01E5.1080p.mkv', 5), ('甄嬛传.S01E5.1.mkv', 5), ('甄嬛传.S01E7.1080p.mkv', 7)):
            from quark_vod.episode_rules import classify_by_rules
            self.assertEqual(classify_by_rules(name, 1), (expected, 'strong'))

    def test_title_languages_order_punctuation_and_alias_repetition(self):
        for prefix in ('后宫·甄嬛传.Empresses.in.the.Palace',
                       'Empresses in the Palace - 后宫·甄嬛传',
                       '後宮·甄嬛傳／Empresses.in.the.Palace',
                       '甄嬛传.后宫·甄嬛传.The.Legend.of.Zhen.Huan'):
            with self.subTest(prefix=prefix):
                result = self.resolve([item(name=prefix+'.2011.E01.4K.mp4')])
                self.assertEqual(result.state, 'matched')

    def test_missing_is_different_from_unresolved_and_truncated(self):
        self.assertEqual(self.resolve([item(number) for number in (10, 14, 42, 56, 76)]).state, 'missing')
        unknown = item(name='陌生标题.E01.mp4', parent='未知分享')
        self.assertEqual(self.resolve([unknown]).state, 'needs_resolution')
        self.assertEqual(self.resolve([unknown], complete=False).state, 'incomplete')

    def test_alias_composition_cannot_hide_remake_sequel_or_other_work(self):
        for name in ('后宫·甄嬛传.Other.Work.2011.E01.mp4',
                     '后宫·甄嬛传.Empresses.in.the.Palace.2015.E01.mp4',
                     '后宫·甄嬛传.Empresses.in.the.Palace.2011.2015.E01.mp4',
                     '后宫·甄嬛传2.Empresses.in.the.Palace.2011.E01.mp4',
                     '后宫·甄嬛传.Empresses.in.the.Palace.2011.S02E01.mp4',
                     '后宫·甄嬛传.Empresses.in.the.Palace.2011.E01.OVA.mp4'):
            with self.subTest(name=name):
                self.assertFalse(self.resolve([item(name=name)]).matches)

    def test_mixed_package_does_not_lend_identity(self):
        files = [item(1), item(2, name='Other.Series.E01.mp4', parent='甄嬛传/Other.Series', fid='other')]
        self.assertEqual([row['share']['fid'] for row in self.resolve(files).matches], ['1'])

    def test_index_reuse_has_no_tokens_and_changes_invalidate(self):
        files = [dict(item(), share_fid_token='synthetic-do-not-cache')]
        first = identity.directory_index(files, self.context())
        self.assertIs(first, identity.directory_index(files, self.context(2)))
        self.assertNotIn('synthetic-do-not-cache', repr(first))
        changed = [dict(files[0], size=10)]
        self.assertNotEqual(first.revision, identity.directory_index(changed, self.context()).revision)
        original = self.resolve(files)
        renewed = [dict(files[0], share_fid_token='renewed-synthetic-token')]
        selected = self.resolve(renewed)
        self.assertEqual(selected.matches[0]['share']['share_fid_token'], 'renewed-synthetic-token')

    def test_repeated_resolution_uses_decisions_and_fresh_file_objects(self):
        files = [item(fid='cache-reuse-specific')]
        self.assertEqual(self.resolve(files).state, 'matched')
        renewed = [dict(files[0], share_fid_token='fresh-synthetic-token')]
        with patch.object(identity, '_select_candidates', side_effect=AssertionError('cache miss')):
            selected = self.resolve(renewed)
        self.assertIs(selected.matches[0]['share'], renewed[0])
        self.assertEqual(selected.matches[0]['share']['share_fid_token'], 'fresh-synthetic-token')

    def test_native_resolution_hint_change_invalidates_ranking_cache(self):
        files = [item(fid='hint-reuse-specific')]
        first = self.resolve(files)
        changed = [dict(files[0], video_max_resolution='4k')]
        self.assertNotEqual(first.inventory_revision, self.resolve(changed).inventory_revision)

    def test_editions_cannot_hide_before_or_after_episode_or_in_confirmed_directory(self):
        for label in ('真人版', '电影版', '剧场版', '动画版', '剪辑版', '加长版', '美版', '翻拍版',
                      "Director's.Cut", 'Directors.Cut', 'Extended.Edition'):
            for name in (f'后宫·甄嬛传.{label}.2011.E01.mp4',
                         f'后宫·甄嬛传.2011.E01.{label}.mp4'):
                row = item(name=name)
                with self.subTest(name=name):
                    for bindings in (None, {identity.file_key(row): {'episode': 1}}):
                        result = self.resolve([row], bindings=bindings)
                        self.assertEqual(result.state, 'conflict')
                        self.assertEqual(result.decisions[identity.file_key(row)].code, 'edition')
            row = item(name='E01.mp4', parent=f'未知目录/{label}')
            self.assertFalse(self.resolve([row], bindings={identity.file_key(row): {'episode': 1}}).matches)

    def test_unexplained_suffix_requires_confirmation_and_official_episode_title_is_valid(self):
        unknown = item(name='后宫·甄嬛传.2011.E01.Other.Work.mp4')
        self.assertEqual(self.resolve([unknown]).state, 'needs_resolution')
        for suffix in ('WEB-DL', 'WEB-DL.4k.H265.10bit.AAC-AIU',
                       '1080p.DTS-HD.MA.5.1', 'Remastered', 'Part2', '-桜都字幕组'):
            with self.subTest(suffix=suffix):
                row = item(name=f'后宫·甄嬛传.2011.E01.{suffix}.mp4')
                self.assertEqual(self.resolve([row]).state, 'matched')
        titled = item(name='后宫·甄嬛传.2011.E01.初入宫廷.mp4')
        self.assertEqual(self.resolve([titled]).state, 'needs_resolution')
        context = self.context(episode_title='初入宫廷')
        self.assertEqual(identity.resolve_inventory(self.transfer, [titled], context).state, 'matched')

    def test_bindings_persist_cas_revoke_and_do_not_accept_replaced_files(self):
        with tempfile.TemporaryDirectory(dir=BOOT.name) as root, patch.object(config, 'DATA_DIR', root):
            files = [item(number, name=f'E{number:02}.mp4', parent='未知分享') for number in (1, 2)]
            context = self.context()
            revision, rows = source_bindings.binding_status(URL, context, files)
            self.assertFalse(rows)
            self.assertFalse(list(Path(root).iterdir()))
            mapping = [{'signature': source_bindings.signature(row), 'episode': index+1} for index, row in enumerate(files)]
            ident = source_bindings.confirm(URL, context, files, '未知分享', mapping, revision)
            bindings = source_bindings.get_bindings(URL, self.context(2), files)
            self.assertEqual(len(bindings), 2)
            self.assertEqual(self.resolve(files, 2, bindings=bindings).state, 'matched')
            self.assertEqual(source_bindings.confirm(URL, context, files, '未知分享', mapping, revision), ident)
            with self.assertRaises(source_bindings.BindingConflict):
                source_bindings.confirm(URL, context, files, '未知分享', mapping[:1], revision)
            self.assertFalse(source_bindings.get_bindings(URL, context, [dict(files[0], size=123), files[1]]))
            self.assertFalse(source_bindings.get_bindings(URL+'different', context, files))
            revision, _ = source_bindings.binding_status(URL, context, files)
            source_bindings.revoke(URL, context, ident, revision)
            self.assertFalse(source_bindings.get_bindings(URL, context, files))
            self.assertEqual((Path(root)/'source-bindings.json').stat().st_mode & 0o777, 0o600)

    def test_confirmation_cannot_bypass_explicit_episode_or_year(self):
        for row in (item(name='未知.2015.E01.mp4'), item(name='未知.S02E01.mp4'),
                    item(name='未知.E02.mp4'), item(name='未知.E01.OVA.mp4')):
            binding = {identity.file_key(row): {'episode': 1}}
            self.assertFalse(self.resolve([row], bindings=binding).matches)

    def test_numeric_titles_are_consumed_before_release_year_validation(self):
        titles = (
            ('1917', 2019),
            ('2012', 2009),
            ('2001: A Space Odyssey', 1968),
            ('请回答1988', 2015),
            ('1923', 2022),
        )
        for title, year in titles:
            context = identity.WorkContext(f'{title} ({year})')
            row = {
                'fid': f'numeric-{year}',
                'file_name': f'{title} ({year}).1080p.mkv',
                'relative_path': f'电影/{title} ({year})/{title} ({year}).1080p.mkv',
                'size': 2 * 1024**3,
            }
            with self.subTest(title=title):
                self.assertEqual(identity.resolve_inventory(self.transfer, [row], context).state, 'matched')

        wrong = {
            'fid': 'numeric-remake-conflict',
            'file_name': '1917 (2020).mkv',
            'relative_path': '电影/1917 (2020).mkv',
            'size': 2 * 1024**3,
        }
        self.assertEqual(
            identity.resolve_inventory(self.transfer, [wrong], identity.WorkContext('1917 (2019)')).state,
            'conflict',
        )

    def test_same_work_parent_year_conflict_is_rejected_with_or_without_binding(self):
        cases = (
            (identity.WorkContext('目标电影 (2026)'),
             {'fid': 'movie-parent-year', 'file_name': '目标电影.2026.1080p.mkv',
              'relative_path': '目标电影 (2025)/目标电影.2026.1080p.mkv', 'size': 2 * 1024**3}),
            (identity.WorkContext('目标剧 (2026)', 1, 1),
             {'fid': 'tv-parent-year', 'file_name': '目标剧.2026.S01E01.mkv',
              'relative_path': '目标剧 (2025)/Season 01/目标剧.2026.S01E01.mkv', 'size': 2 * 1024**3}),
        )
        for context, row in cases:
            with self.subTest(title=context.title):
                for bindings in ({}, {identity.file_key(row): {'episode': context.episode}}):
                    resolution = identity.resolve_inventory(
                        self.transfer, [row], context, bindings=bindings
                    )
                    self.assertEqual(resolution.state, 'conflict')
                    self.assertEqual(resolution.decisions[identity.file_key(row)].code, 'year')

    def test_numeric_tv_titles_match_without_parent_title_evidence(self):
        for title, year in (('1923', 2022), ('请回答1988', 2015)):
            context = identity.WorkContext(f'{title} ({year})', 1, 1)
            for parent in ('', f'{title} ({year})'):
                row = item(name=f'{title}.{year}.S01E01.1080p.mkv', parent=parent)
                with self.subTest(title=title, parent=parent):
                    resolution = identity.resolve_inventory(self.transfer, [row], context)
                    self.assertEqual(resolution.state, 'matched')
                    self.assertEqual(resolution.matches[0]['share']['fid'], row['fid'])

    def test_later_season_release_year_allows_split_season_directories(self):
        context = identity.WorkContext('目标剧 (2020)', 2, 1)
        for parent in ('目标剧 (2022)/S02', '目标剧 S02 (2022)'):
            row = item(name='目标剧.2022.S02E01.1080p.mkv', parent=parent)
            with self.subTest(parent=parent):
                resolution = identity.resolve_inventory(self.transfer, [row], context)
                self.assertEqual(resolution.state, 'matched')
        for parent in ('目标剧 (2022)/S01', '目标剧 S01 (2022)'):
            row = item(name='目标剧.2022.S01E01.1080p.mkv', parent=parent)
            with self.subTest(parent=parent, wrong_season=True):
                self.assertFalse(identity.resolve_inventory(self.transfer, [row], context).matches)

    def test_collection_year_does_not_override_exact_work_identity(self):
        context = identity.WorkContext('目标电影 (2026)')
        row = item(name='目标电影.2026.1080p.mkv', parent='2025年度合集')
        for bindings in ({}, {identity.file_key(row): {'episode': 0}}):
            with self.subTest(confirmed=bool(bindings)):
                resolution = identity.resolve_inventory(
                    self.transfer, [row], context, bindings=bindings
                )
                self.assertEqual(resolution.state, 'matched')

    def test_model_receives_names_and_metadata_without_cloud_identifiers(self):
        files = [dict(item(name='未知命名.mp4'), share_fid_token='private-test-token')]
        with patch.object(search_ai, '_cache_get', return_value=None), patch.object(search_ai, '_cache_put'), \
                patch.object(search_ai, 'is_available', return_value=True), \
                patch.object(search_ai, '_chat_completion', return_value={'items': [{'i': 0, 'episode': 1}]}) as chat:
            result = source_resolution.contextual_suggestions(self.context(), files)
        self.assertEqual(result['state'], 'complete')
        serialized = json.dumps(chat.call_args.args)
        self.assertNotIn('private-test-token', serialized)
        self.assertNotIn('synthetic-folder', serialized)
        self.assertNotIn(URL, serialized)
        self.assertIn('aliases', serialized)

    def test_model_cannot_invent_references_or_control_unknown_write_fields(self):
        files = [item(name='未知命名.mp4')]
        for response in ({'items': [{'i': 9, 'episode': 1}]}, {'items': []},
                         {'items': [{'i': 0, 'episode': True}]},
                         {'items': [{'i': 0, 'episode': 1, 'fid': 'invented'}]}):
            with self.subTest(response=response), patch.object(search_ai, '_cache_get', return_value=None), \
                    patch.object(search_ai, 'is_available', return_value=True), \
                    patch.object(search_ai, '_chat_completion', return_value=response):
                self.assertEqual(source_resolution.contextual_suggestions(self.context(), files)['state'], 'error')

    def test_standard_episode_naming_never_calls_model(self):
        with patch.object(search_ai, 'is_available', return_value=True), \
                patch.object(search_ai, '_chat_completion', side_effect=AssertionError('unneeded model')) as chat:
            result = source_resolution.contextual_suggestions(self.context(), [item()])
        chat.assert_not_called()
        self.assertEqual(result['state'], 'complete')

    def test_single_unnumbered_file_can_only_map_to_exact_current_episode(self):
        file = item(name='无法推断的名称.mp4', parent='未知分享')
        context = self.context()
        mapping, preview, _ = source_resolution.plan_confirmation(self.transfer, [file], context,
            '未知分享', single_key=identity.file_key(file))
        self.assertEqual(preview[0]['episode'], 1)
        self.assertEqual(len(mapping), 1)
        with self.assertRaises(source_resolution.IdentityResolutionError):
            source_resolution.plan_confirmation(self.transfer, [file], context, '未知分享')

    def test_single_movie_needs_proven_identity_and_cannot_override_editions(self):
        context = identity.WorkContext('目标电影 (2026)', media_type='movie', tmdb_id=42)
        for name in ('未知.2026.mkv', '其他电影.2026.mkv'):
            row = item(name=name, parent='目标电影 (2026)')
            result = identity.resolve_inventory(self.transfer, [row], context)
            self.assertEqual(result.state, 'needs_resolution')
            self.assertFalse(result.matches)
            result = identity.resolve_inventory(self.transfer, [row], context,
                bindings={identity.file_key(row): {'episode': 0}})
            self.assertEqual(result.state, 'matched')
        for label in ("Director's.Cut", '美版', '剪辑版'):
            row = item(name=f'目标电影.2026.{label}.mkv')
            result = identity.resolve_inventory(self.transfer, [row], context,
                bindings={identity.file_key(row): {'episode': 0}})
            self.assertEqual(result.state, 'conflict')
        row = item(name='目标电影.2026.WEB-DL.4K.H265.AAC-AIU.mkv')
        self.assertEqual(identity.resolve_inventory(self.transfer, [row], context).state, 'matched')

    def test_mixed_unresolved_titles_require_individual_confirmation(self):
        files = [item(name='甲作品.E01.mp4', parent='未知分享'),
                 item(name='乙作品.E02.mp4', parent='未知分享', fid='other')]
        with self.assertRaises(source_resolution.IdentityResolutionError):
            source_resolution.plan_confirmation(self.transfer, files, self.context(), '未知分享')


if __name__ == '__main__':
    unittest.main(verbosity=2)
