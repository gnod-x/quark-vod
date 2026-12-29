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
sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'src'))
from quark_vod.infrastructure.config import config
from quark_vod.engine.matching import source_bindings, source_identity as identity, source_resolution
from quark_vod.engine.search import search_ai
from quark_vod.engine.drives.providers.quark_drive import QuarkDrive
from quark_vod.engine.transfer.transfer import TransferService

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

    def test_independent_selector_and_profile_share_ordered_rejections(self):
        from quark_vod.engine.matching.source_identity_candidates import select_candidates
        from quark_vod.engine.matching.source_identity_index import directory_index, season_profile

        context = self.context()
        files = [
            item(1), item(2), item(name="第十二话.mkv", fid="cn"),
            item(name="E01.mkv", parent="甄嬛传/S02/花絮", fid="season"),
            item(name="E01.mkv", parent="甄嬛传/其他作品", fid="directory"),
            item(name="S01E01.E02.mkv", fid="combined"),
            item(name="E01.mkv", parent="甄嬛传.S01E01", fid="ancestor"),
            item(name="2026.01.02.mkv", fid="dated"),
            item(name="第1期上.mkv", fid="issue"),
            item(name="01 第1集.mkv", fid="numbered"),
            item(name="[Sub]E01.mkv", parent="甄嬛传/S01", fid="group"),
        ]
        index = directory_index(files, context, transfer=self.transfer)
        profile = season_profile(files, context, index)
        facts = {key[0]: fact for key, fact in profile.facts.items()}
        self.assertEqual(set(facts), {"1", "2", "cn", "season", "directory", "combined"})
        self.assertEqual(facts["cn"].exact_episode, 12)
        expected = {"season": "season", "directory": "directory", "combined": "ambiguous_episode"}
        for fid, reason in expected.items():
            self.assertEqual(facts[fid].static_reject, reason)
        self.assertTrue(select_candidates(self.transfer, files, context))
        for cached in (index, None):
            rejected = {}
            matches = select_candidates(self.transfer, files, context, index=cached, rejected=rejected)
            self.assertIn("1", {video["share"]["fid"] for video in matches})
            reasons = {key[0]: reason for key, reason in rejected.items()}
            self.assertEqual({fid: reasons[fid] for fid in expected}, expected)

    def test_binding_does_not_override_bare_number_with_technical_suffix(self):
        row = item(name="01~[4K].mkv", parent="甄嬛传/S01")
        key = identity.file_key(row)
        result = self.resolve([row], episode=2, bindings={key: {"episode": 2}})
        self.assertFalse(result.matches)
        self.assertEqual(result.decisions[key].code, "episode")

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
            from quark_vod.engine.matching.episode_rules import classify_by_rules
            self.assertEqual(classify_by_rules(name, 1), (expected, 'strong'))

    def test_title_languages_order_punctuation_and_alias_repetition(self):
        for prefix in ('后宫·甄嬛传.Empresses.in.the.Palace',
                       'Empresses in the Palace - 后宫·甄嬛传',
                       '後宮·甄嬛傳／Empresses.in.the.Palace',
                       '甄嬛传.后宫·甄嬛传.The.Legend.of.Zhen.Huan'):
            with self.subTest(prefix=prefix):
                result = self.resolve([item(name=prefix+'.2011.E01.4K.mp4')])
                self.assertEqual(result.state, 'matched')

    def test_obfuscated_cjk_and_neutral_bracket_decorations_match_consistently(self):
        context = identity.WorkContext('偏爱之恋', 2, 1)
        row = item(
            name='E01.mkv',
            parent='P【亻扁!@愛!#之!&恋】/【4K高码】S02【完结】',
            fid='obfuscated',
        )
        result = identity.resolve_inventory(self.transfer, [row], context)
        self.assertEqual(result.state, 'matched')
        self.assertTrue(identity.label_identity('【4K高码】偏爱之恋【完结】', context, parent=True).matched)
        self.assertTrue(identity.label_identity('偏爱之恋【公众号资源同步更新中】', context, parent=True).matched)
        self.assertEqual(identity._compact('亻扁!@愛!#之!&恋'), identity._compact('偏爱之恋'))
        for decoration in (
            '4K', '4K高码', '高码60帧', 'HDR', '杜比视界', '杜比视界高码', '官方中字',
            '全集', '完结', '更新中', '同步更新中', '更至12集', '夸克', '建议转存',
            '防走丢资源站', '公众号资源站', '关注资源站', '无水印',
        ):
            with self.subTest(decoration=decoration):
                self.assertTrue(identity.label_identity(
                    f'【{decoration}】偏爱之恋【{decoration}】', context, parent=True
                ).matched)

    def test_neutral_subdirectories_allow_metadata_only_and_preserve_conflicts(self):
        from quark_vod.engine.transfer.transfer_runtime import _is_structural_subdir

        context = identity.WorkContext('目标剧 (2024)', 1, 1)
        for directory in (
            '高码60帧', '4K高码', '杜比视界高码', '原盘画质', '同步更新中', '资源防失联',
            '无水印版', '【公众号xxx】', '【关注xxx】', '【防走丢xxx】',
        ):
            row = item(name='E01.mkv', parent=f'目标剧 (2024)/{directory}', fid=directory)
            with self.subTest(directory=directory):
                self.assertTrue(_is_structural_subdir(directory, 1))
                self.assertEqual(identity.resolve_inventory(self.transfer, [row], context).state, 'matched')
        for directory in (
            '高码60帧其他作品', '原盘画质其他作品', '花絮', '真人版', '剪辑版', '番外', '预告',
            '特辑', 'OVA', 'Special', 'Part 2', '第2部', 'S02-S03', 'S01(其他作品)',
            '【公众号真人版】', '【关注xxx S02】',
        ):
            row = item(name='E01.mkv', parent=f'目标剧 (2024)/{directory}', fid=directory)
            with self.subTest(conflict=directory):
                self.assertFalse(_is_structural_subdir(directory, 1))
                self.assertFalse(identity.resolve_inventory(
                    self.transfer, [row], context, share_title='目标剧 (2024)'
                ).matches)

    def test_trusted_share_title_inherits_only_over_structural_paths(self):
        context = identity.WorkContext('目标剧 (2024)', 1, 1, media_type='tv')
        cases = (
            (item(name='01.mp4', parent='S01', fid='s01'), '目标剧 (2024) [4K]'),
            (item(name='E01.mkv', parent='4K', fid='quality'), '目标剧 (2024)【夸克】'),
            (item(name='20251127.mp4', parent='S1(8)', fid='aired'), '目标剧 (2025)【同步更新中】'),
        )
        for row, label in cases:
            episode_context = context
            if row['fid'] == 'aired':
                episode_context = identity.WorkContext(
                    context.title, 1, 1, media_type='tv', aired='2025-11-27'
                )
            with self.subTest(fid=row['fid']):
                result = identity.resolve_inventory(
                    self.transfer, [row], episode_context, share_title=label
                )
                self.assertEqual(result.state, 'matched')

        context_movie = identity.WorkContext('目标电影 (2026)', media_type='movie')
        for name in ('2160p.HEVC.mkv', '4K.mp4', '正片.mkv'):
            row = item(name=name, parent='4K', fid='movie-' + name)
            with self.subTest(movie=name):
                result = identity.resolve_inventory(
                    self.transfer, [row], context_movie, share_title='目标电影 (2026)'
                )
                self.assertEqual(result.state, 'matched')
        titled = item(name='目标电影.2026.1080p.mkv', parent='', fid='explicit-movie')
        unknown = item(name='4K.mp4', parent='4K', fid='unknown-movie')
        result = identity.resolve_inventory(
            self.transfer, [unknown, titled], context_movie, share_title='目标电影 (2026)'
        )
        self.assertEqual([row['share']['fid'] for row in result.matches], ['explicit-movie'])

    def test_share_title_inheritance_rejects_conflicting_identity_and_movie_ambiguity(self):
        context = identity.WorkContext('目标剧 (2024)', 1, 1)
        invalid_titles = (
            '目标剧 (2022)',
            '目标剧 S02',
            '目标剧 Part 2',
            '目标剧 剧场版',
            '目标剧 (2024)【动画版】',
            '目标剧 (2024)【导演剪辑版】',
            '目标剧 (2024)【番外】',
            '目标剧 (2024)【花絮】',
            '目标剧 (2024)【OVA】',
            '目标剧 (2024)【Special】',
            '目标剧 (2024)【第2部】',
            '目标剧 (2024)【公众号 Part 2】',
            '目标剧 (2024)【关注真!人!版】',
        )
        row = item(name='E01.mp4', parent='S01')
        for label in invalid_titles:
            with self.subTest(label=label):
                self.assertFalse(identity.resolve_inventory(
                    self.transfer, [row], context, share_title=label
                ).matches)

        for parent, name in (
            ('其他作品', 'E01.mp4'),
            ('其他作品/4K', 'E01.mp4'),
            ('4K/其他作品/S01', '01.mp4'),
            ('S01', '其他作品.S01E01.mkv'),
            ('S01', 'E01.真人版.mp4'),
            ('S01', 'E01.OVA.mp4'),
            ('S02', '01.mp4'),
            ('S01', 'E02.mp4'),
            ('S01', 'E01.2022.mp4'),
        ):
            conflict = item(name=name, parent=parent, fid='conflict-' + parent + name)
            with self.subTest(parent=parent, name=name):
                self.assertFalse(identity.resolve_inventory(
                    self.transfer, [conflict], context, share_title='目标剧 (2024)'
                ).matches)

        movie_context = identity.WorkContext('目标电影 (2026)', media_type='movie')
        multi = [
            item(name='4K.mp4', parent='4K', fid='unknown-a'),
            item(name='2160p.HEVC.mkv', parent='2160p', fid='unknown-b'),
        ]
        result = identity.resolve_inventory(
            self.transfer, multi, movie_context, share_title='目标电影 (2026)'
        )
        self.assertEqual(result.state, 'needs_resolution')
        self.assertFalse(result.matches)
        for row in multi:
            decision = result.decisions[identity.file_key(row)]
            self.assertEqual(decision.code, 'multiple_unproven_features')
            exact = identity.resolve_inventory(
                self.transfer, multi, movie_context, share_title='目标电影 (2026)',
                selected_fid=row['fid'],
            )
            self.assertFalse(exact.matches)
            self.assertEqual(exact.decisions, result.decisions)
        for label in ('目标电影 (2025)', '目标电影 Part 2', '目标电影 真人版'):
            with self.subTest(movie_label=label):
                self.assertFalse(identity.resolve_inventory(
                    self.transfer, multi[:1], movie_context, share_title=label
                ).matches)
        for parent, name in (('其他电影', '4K.mkv'), ('4K', '其他电影.mkv')):
            with self.subTest(movie_parent=parent, movie_name=name):
                self.assertFalse(identity.resolve_inventory(
                    self.transfer, [item(name=name, parent=parent)], movie_context,
                    share_title='目标电影 (2026)',
                ).matches)

    def test_season_profile_cache_keys_share_title_and_tv_year_tolerance(self):
        context = identity.WorkContext('跨年剧 (2024)', 1, 1)
        generic = item(name='E01.mp4', parent='S01', fid='same-inventory')
        first = identity.resolve_inventory(self.transfer, [generic], context)
        self.assertFalse(first.matches)
        second = identity.resolve_inventory(
            self.transfer, [generic], context, share_title='跨年剧 (2024)'
        )
        self.assertEqual(second.state, 'matched')

        for year in (2023, 2025):
            cross_year = item(
                name=f'跨年剧.{year}.S01E01.1080p.mkv',
                parent=f'跨年剧 ({year})',
                fid=f'cross-year-{year}',
            )
            with self.subTest(tv_year=year):
                self.assertEqual(identity.resolve_inventory(
                    self.transfer, [cross_year], context
                ).state, 'matched')
        too_far = dict(cross_year, fid='too-far', file_name='跨年剧.2026.S01E01.1080p.mkv',
                       relative_path='跨年剧 (2026)/跨年剧.2026.S01E01.1080p.mkv')
        self.assertEqual(identity.resolve_inventory(self.transfer, [too_far], context).state, 'conflict')

        movie = identity.WorkContext('跨年电影 (2024)', media_type='movie')
        movie_row = item(
            name='跨年电影.2025.1080p.mkv', parent='跨年电影 (2024)', fid='movie-cross-year'
        )
        self.assertEqual(identity.resolve_inventory(
            self.transfer, [movie_row], movie, share_title='跨年电影 (2024)'
        ).state, 'conflict')
        self.assertTrue(identity._share_title_trusted('跨年剧 S01 (2025)',
                         identity.WorkContext('跨年剧 (2024)', 1, 0)))

    def test_season_profile_fast_rejections_agree_with_uncached_selector(self):
        context = identity.WorkContext('跨年剧 (2024)', 1, 1)
        files = [
            item(name='E01.mkv', parent='4K', fid='inherit'),
            item(name='跨年剧.2025.S01E01.mkv', parent='跨年剧 (2025)', fid='year'),
            item(name='E01.mkv', parent='跨年剧/高码60帧', fid='directory'),
            item(name='E01.mkv', parent='跨年剧/其他作品', fid='wrong-directory'),
            item(name='跨年剧.2026.S01E01.mkv', parent='跨年剧 (2026)', fid='wrong-year'),
            item(name='E01.mkv', parent='跨年剧/S02', fid='wrong-season'),
        ]
        index = identity.directory_index(files, context, transfer=self.transfer)
        for share_title in ('', '跨年剧 (2024)', '跨年剧 S02'):
            with self.subTest(share_title=share_title):
                normal = identity.resolve_inventory(
                    self.transfer, files, context, share_title=share_title
                )
                rejected = {}
                with patch.object(identity, '_season_profile', return_value=None):
                    slow = identity._select_candidates(
                        self.transfer, files, context.title, context.season, context.episode,
                        share_title=share_title, _context=context, _index=index,
                        _rejected=rejected, _bindings={},
                    )
                self.assertEqual(
                    {row['share']['fid'] for row in normal.matches},
                    {row['share']['fid'] for row in slow},
                )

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

    def test_reordered_inventory_keeps_its_own_stable_ties(self):
        files = [item(fid='tie-first'), item(fid='tie-second')]
        first = self.resolve(files)
        current = [dict(row) for row in reversed(files)]
        second = self.resolve(current)
        self.assertEqual(first.inventory_revision, second.inventory_revision)
        self.assertEqual(list(second.decisions), [identity.file_key(row) for row in current])
        self.assertEqual([row['share']['fid'] for row in second.matches], ['tie-second', 'tie-first'])
        for video, row in zip(second.matches, current, strict=True):
            self.assertIs(video['share'], row)

    def test_null_and_legacy_inventory_fields_have_bounded_decisions(self):
        valid = item(fid='legacy-string-size', parent='')
        valid.update(relative_path=None, size=str(valid['size']), duration='unknown',
                     season_structure=[None, 1])
        empty = dict(file_name=None, relative_path=None, fid='null', size=3 * 1024**3)
        result = self.resolve([empty, valid])
        self.assertEqual(result.decisions[identity.file_key(empty)].code, 'not_video')
        self.assertEqual(result.matches[0]['size'], int(valid['size']))
        self.assertIs(result.matches[0]['share'], valid)
        self.assertIsNone(identity.parse_release(None).episode)

    def test_upload_date_never_relabels_another_episode(self):
        context = identity.WorkContext('测试动画 (2020)', 1, 43)
        files = [
            item(name='43~[1080p][2026.12.18].mp4', parent='测试动画', fid='upload-target'),
            item(name='42~[1080p][2026.12.18].mp4', parent='测试动画', fid='upload-other'),
            item(name='第42集-2026.12.18.mp4', parent='测试动画', fid='upload-numbered'),
        ]
        result = identity.resolve_inventory(self.transfer, files, context)
        self.assertEqual([video['share']['fid'] for video in result.matches], ['upload-target'])
        for row in files[1:]:
            self.assertEqual(result.decisions[identity.file_key(row)].code, 'episode')

    def test_movie_year_conflicts_cannot_inherit_or_be_confirmed(self):
        context = identity.WorkContext('同名电影 (2024)')
        movie = item(name='2025.2160p.HEVC.mkv', parent='同名电影 (2024)', fid='movie-remake')
        key = identity.file_key(movie)
        for bindings in (None, {key: {'episode': 0}}):
            result = identity.resolve_inventory(self.transfer, [movie], context, bindings=bindings)
            self.assertEqual(result.decisions[key].code, 'year')
            self.assertFalse(result.matches)

    def test_season_profile_cannot_inherit_an_alias_proven_for_another_episode(self):
        context = identity.WorkContext('样例电视剧 (2024)', 1, 1, ('ABC',))
        row = item(name='E02.mkv', parent='ABC.S01E01', fid='episode-scoped-alias')
        key = identity.file_key(row)
        first = identity.resolve_inventory(self.transfer, [row], context)
        self.assertEqual(first.decisions[key].code, 'episode')
        second = identity.resolve_inventory(self.transfer, [row], context.with_episode(2))
        self.assertEqual(second.decisions[key].code, 'identity')
        self.assertFalse(second.matches)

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
              'relative_path': '目标剧 (2024)/Season 01/目标剧.2026.S01E01.mkv', 'size': 2 * 1024**3}),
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
