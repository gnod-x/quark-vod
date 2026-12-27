"""Offline safeguards for the optional package-identity adjudicator."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

BOOT = tempfile.TemporaryDirectory(prefix='vod-source-identity-ai-')
os.environ.update(
    VOD_BASE_DIR=BOOT.name,
    VOD_DATA_DIR=str(Path(BOOT.name) / 'data'),
    AI_PARSE_ENABLED='0',
    QUARK_COOKIE='synthetic-cookie',
)
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from quark_vod.infrastructure.config import config
from quark_vod.engine.search import search_ai
from quark_vod.engine.quality import share_profile
from quark_vod.engine.matching import source_identity as identity
from quark_vod.engine.matching import source_identity_ai as adjudicator
from quark_vod.engine.matching import source_bindings
from quark_vod.application.cinema import sources


class SourceIdentityAITests(unittest.TestCase):
    def setUp(self):
        search_ai.reset_state()

    def tearDown(self):
        search_ai.reset_state()

    @staticmethod
    def file(name='S02E01.mkv', directory='目标剧 第二季', *, fid='synthetic-fid', size=1024**3):
        path = f'{directory}/{name}' if directory else name
        return {
            'fid': fid,
            'parent_fid': 'synthetic-parent-fid',
            'file_name': name,
            'relative_path': path,
            'size': size,
            'duration': 1800,
        }

    @staticmethod
    def pending(files, revision='a' * 64):
        decisions = {
            identity.file_key(item): identity.MatchDecision('needs_resolution', 'identity', '待核对')
            for item in files
        }
        return identity.Resolution([], decisions, 'needs_resolution', revision)

    @staticmethod
    def answer(directory, confidence=0.99, **overrides):
        value = {
            'same_work': True,
            'confidence': confidence,
            'matched_dir': directory,
            'anti_censor_note': '反审核同音替字',
            'reason': '目录作品名为同一作品',
        }
        value.update(overrides)
        return value

    @staticmethod
    def checked(files):
        videos = [
            {'path': item['relative_path'], 'name': item['file_name'], 'size': item['size'], 'share': item}
            for item in files
        ]
        decisions = {
            identity.file_key(item): identity.MatchDecision('matched', 'matched', '')
            for item in files
        }
        return identity.Resolution(videos, decisions, 'matched', 'a' * 64)

    def run_model(self, context, files, answer, *, checked=None, share_title='分享', cache_get=None):
        resolution = self.pending(files)
        with patch.object(config, 'AI_PARSE_ENABLED', True), \
                patch.object(config, 'AI_PARSE_BASE_URL', 'https://model.invalid/v1'), \
                patch.object(config, 'AI_PARSE_MODEL', 'offline-fixture'), \
                patch.object(adjudicator.search_ai, 'is_available', return_value=True), \
                patch.object(adjudicator.search_ai, '_chat_completion', return_value=answer) as chat, \
                patch.object(adjudicator.search_ai, '_cache_get', side_effect=cache_get or (lambda *_: None)), \
                patch.object(adjudicator.search_ai, '_cache_put'), \
                patch.object(adjudicator.search_ai, '_record_success'), \
                patch.object(adjudicator.search_ai, '_record_failure') as failed, \
                patch.object(adjudicator, 'resolve_inventory', return_value=checked or self.checked(files)) as resolve:
            result = adjudicator.adjudicate_identity(
                object(), files, context, resolution, share_title=share_title,
            )
        return result, chat, failed, resolve

    def test_ai_disabled_makes_no_calls_and_preserves_deterministic_result(self):
        context = identity.WorkContext('目标剧', 2, 1)
        files = [self.file()]
        resolution = self.pending(files)
        with patch.object(config, 'AI_PARSE_ENABLED', False), \
                patch.object(adjudicator.search_ai, '_chat_completion') as chat:
            first = adjudicator.adjudicate_identity(object(), files, context, resolution)
            second = adjudicator.adjudicate_identity(object(), files, context, resolution)
        self.assertIs(first, resolution)
        self.assertIs(second, resolution)
        chat.assert_not_called()

    def test_obfuscated_directory_watermark_numeric_episode_and_cross_year_season_auto_match(self):
        context = identity.WorkContext('偏爱之脸 (2024)', 2, 1)
        directory = '偏爱【Z】L 第二季（4K）\u200b www.xxx.com'
        files = [self.file('2026.E01.mp4', directory, fid='synthetic-fid-1')]
        shown_dir = '偏爱【Z】L 第二季（4K）'
        result, chat, _, _ = self.run_model(
            context, files, self.answer(shown_dir),
        )
        self.assertEqual(result.state, 'matched')
        self.assertEqual(result.ai_identity['mode'], 'auto')
        self.assertGreaterEqual(result.ai_identity['confidence'], 0.85)
        self.assertEqual(result.ai_identity['matched_dir'], shown_dir)
        self.assertEqual(chat.call_count, 1)

        numeric_context = identity.WorkContext('偏爱之脸 (2024)', 2, 1)
        for filename in ('01.mp4', '01中字.mp4'):
            with self.subTest(filename=filename):
                numeric = [self.file(filename, '偏爱【Z】L 第二季', fid='numeric-' + filename)]
                matched, _, _, _ = self.run_model(
                    numeric_context, numeric, self.answer('偏爱【Z】L 第二季'),
                )
                self.assertEqual(matched.state, 'matched')
                self.assertEqual(matched.ai_identity['mode'], 'auto')

    def test_same_season_second_episode_reuses_cached_identity(self):
        directory = '偏爱【Z】L 第二季'
        files = [
            self.file('01.mp4', directory, fid='cache-episode-1'),
            self.file('02.mp4', directory, fid='cache-episode-2'),
        ]
        first_context = identity.WorkContext('偏爱之脸 (2024)', 2, 1)
        second_context = identity.WorkContext('偏爱之脸 (2024)', 2, 2)
        answer = self.answer(directory)
        calls = []

        def cache_get(kind, key):
            return answer if calls else None

        resolution1 = self.pending(files)
        resolution2 = self.pending(files)
        with patch.object(config, 'AI_PARSE_ENABLED', True), \
                patch.object(config, 'AI_PARSE_BASE_URL', 'https://model.invalid/v1'), \
                patch.object(config, 'AI_PARSE_MODEL', 'offline-fixture'), \
                patch.object(adjudicator.search_ai, 'is_available', return_value=True), \
                patch.object(adjudicator.search_ai, '_cache_get', side_effect=cache_get), \
                patch.object(adjudicator.search_ai, '_cache_put', side_effect=lambda *args: calls.append(args)), \
                patch.object(adjudicator.search_ai, '_chat_completion', return_value=answer) as chat, \
                patch.object(adjudicator.search_ai, '_record_success'), \
                patch.object(adjudicator.search_ai, '_record_failure'), \
                patch.object(adjudicator, 'resolve_inventory', side_effect=[self.checked(files), self.checked(files)]):
            one = adjudicator.adjudicate_identity(object(), files, first_context, resolution1)
            two = adjudicator.adjudicate_identity(object(), files, second_context, resolution2)
        self.assertEqual(one.state, 'matched')
        self.assertEqual(two.state, 'matched')
        self.assertEqual(chat.call_count, 1)

    def test_hard_conflicts_override_high_confidence_model_answer(self):
        cases = (
            ('剧场版', identity.WorkContext('偏爱之脸', 2, 1), '偏爱之脸 剧场版', 'S02E01.mkv'),
            ('真人版', identity.WorkContext('偏爱之脸', 2, 1), '偏爱之脸 真人版', 'S02E01.mkv'),
            ('OVA', identity.WorkContext('偏爱之脸', 2, 1), '偏爱之脸 OVA', 'S02E01.mkv'),
            ("Director's Cut", identity.WorkContext('偏爱之脸', 2, 1), '偏爱之脸', "S02E01 Director's Cut.mkv"),
            ('数字续集', identity.WorkContext('沙丘 (2024)'), '沙丘2', '正片.mkv'),
            ('Part 2', identity.WorkContext('沙丘 (2024)'), '沙丘', '沙丘 Part 2.mkv'),
            ('错季', identity.WorkContext('偏爱之脸', 2, 1), '偏爱之脸 S01', 'S01E01.mkv'),
            ('电影年份冲突', identity.WorkContext('作品 (2024)'), '作品 (2025)', '正片.mkv'),
            ('微短剧', identity.WorkContext('目标剧', 2, 1), '目标剧 微短剧', 'S02E01.mkv'),
        )
        for label, context, directory, filename in cases:
            with self.subTest(label=label):
                files = [self.file(filename, directory, fid='conflict-' + label)]
                result, _, _, resolve = self.run_model(
                    context, files, self.answer(directory),
                )
                self.assertFalse(result.matches)
                self.assertIsNone(result.ai_identity)
                resolve.assert_not_called()

    def test_movie_with_multiple_unknown_features_is_not_selected(self):
        context = identity.WorkContext('未知电影 (2024)', media_type='movie')
        files = [
            self.file('FeatureAlpha.mkv', '未知电影目录', fid='feature-a', size=500 * 1024**2),
            self.file('FeatureBeta.mkv', '未知电影目录', fid='feature-b', size=600 * 1024**2),
        ]
        result, _, _, resolve = self.run_model(context, files, self.answer('未知电影目录'))
        self.assertFalse(result.matches)
        resolve.assert_not_called()

    def test_variety_part_conflict_beats_matching_air_date(self):
        context = identity.WorkContext(
            '旅行节目', 2, 17, aired='2026-11-24', episode_title='第6期上：合成标题', media_type='tv',
        )
        files = [self.file('2026.11.24-第6期下.mp4', '旅行节目目录', fid='variety-lower')]
        result, _, _, resolve = self.run_model(context, files, self.answer('旅行节目目录'))
        self.assertFalse(result.matches)
        resolve.assert_not_called()

    def test_unknown_matched_directory_is_rejected(self):
        context = identity.WorkContext('偏爱之脸', 2, 1)
        files = [self.file('S02E01.mkv', '偏爱【Z】L 第二季')]
        result, _, _, resolve = self.run_model(context, files, self.answer('不存在的目录'))
        self.assertFalse(result.matches)
        self.assertIsNone(result.ai_identity)
        resolve.assert_not_called()

    def test_invalid_json_or_remote_error_records_one_failure(self):
        context = identity.WorkContext('偏爱之脸', 2, 1)
        files = [self.file()]
        resolution = self.pending(files)
        for error in (ValueError('invalid JSON'), TimeoutError('request timed out'), OSError('network down')):
            with self.subTest(error=type(error).__name__), \
                    patch.object(config, 'AI_PARSE_ENABLED', True), \
                    patch.object(config, 'AI_PARSE_BASE_URL', 'https://model.invalid/v1'), \
                    patch.object(config, 'AI_PARSE_MODEL', 'offline-fixture'), \
                    patch.object(adjudicator.search_ai, 'is_available', return_value=True), \
                    patch.object(adjudicator.search_ai, '_cache_get', return_value=None), \
                    patch.object(adjudicator.search_ai, '_chat_completion', side_effect=error), \
                    patch.object(adjudicator.search_ai, '_record_failure') as failure:
                result = adjudicator.adjudicate_identity(object(), files, context, resolution)
                self.assertIs(result, resolution)
                failure.assert_called_once_with()

    def test_local_exception_does_not_increment_shared_circuit(self):
        context = identity.WorkContext('偏爱之脸', 2, 1)
        files = [self.file()]
        resolution = self.pending(files)
        with patch.object(adjudicator.search_ai, 'is_available', return_value=True), \
                patch.object(adjudicator, 'is_candidate_video', side_effect=RuntimeError('local filter')), \
                patch.object(adjudicator.search_ai, '_record_failure') as failure:
            result = adjudicator.adjudicate_identity(object(), files, context, resolution)
        self.assertIs(result, resolution)
        failure.assert_not_called()

    def test_medium_confidence_stays_hint_and_reaches_public_summary(self):
        context = identity.WorkContext('偏爱之脸', 2, 1)
        files = [self.file('S02E01.mkv', '偏爱【Z】L 第二季')]
        result, _, _, _ = self.run_model(
            context, files, self.answer('偏爱【Z】L 第二季', confidence=0.72),
        )
        self.assertFalse(result.matches)
        self.assertEqual(result.ai_identity['mode'], 'hint')
        self.assertEqual(share_profile.public_summary({'ai_identity': result.ai_identity})['ai_identity']['mode'], 'hint')

    def test_identity_options_recommend_only_the_ai_matched_directory(self):
        context = identity.WorkContext('偏爱之脸', 2, 1)
        directory = '偏爱【Z】L 第二季'
        files = [
            self.file('S02E01.mkv', directory),
            self.file('S02E01.mkv', '另一目录', fid='other-fid'),
        ]
        selected = {
            'candidate': SimpleNamespace(share_url='https://pan.quark.cn/s/synthetic'),
            'work': {},
        }
        result, _, _, _ = self.run_model(context, files, self.answer(directory, confidence=0.72))
        summary = {'_resolution': result, 'ai_identity': result.ai_identity}
        with patch.object(share_profile, 'get_cached_profile', return_value={'status': 'ok', 'files': files}), \
                patch.object(sources, '_source_context', return_value=context), \
                patch.object(source_bindings, 'binding_status', return_value=('a' * 64, [])), \
                patch.dict(sources._identity_options, clear=True):
            options = sources._source_identity_options(selected, summary)
        self.assertEqual(
            [(option['directory'], option.get('name')) for option in options if option['ai_recommended']],
            [(directory, None)],
        )

    def test_prompt_omits_share_credentials_and_fids(self):
        context = identity.WorkContext('偏爱之脸', 2, 1, aliases=('偏爱【Z】L',))
        files = [self.file('S02E01.mkv', '偏爱【Z】L 第二季', fid='synthetic-secret-fid-xyz')]
        _, chat, _, _ = self.run_model(
            context, files, self.answer('偏爱【Z】L 第二季'),
            share_title=('share_url=https://private.invalid/s/abc cookie=secret-cookie '
                         'token=secret-token fid=synthetic-secret-fid-xyz'),
        )
        messages = json.dumps(chat.call_args.args[0], ensure_ascii=False).casefold()
        for secret in ('https://private.invalid', 'secret-cookie', 'secret-token', 'synthetic-secret-fid-xyz'):
            self.assertNotIn(secret, messages)
        self.assertNotIn('share_url', messages)
        self.assertNotIn('cookie', messages)
        self.assertNotIn('token', messages)
        self.assertNotIn('"fid"', messages)
        self.assertNotIn('fid=', messages)

    def test_safe_relative_preserves_watermark_and_space_paths_but_rejects_unsafe_structure(self):
        for path in (' 偏爱之脸 www.xxx.com ', '零\u200b宽字符目录', '作品/季二'):
            self.assertTrue(adjudicator._safe_relative(path))
        for path in ('/absolute', 'a\\b', 'a/./b', 'a/../b', 'https://invalid/path', 'a\x01b', 'x' * 1025):
            self.assertFalse(adjudicator._safe_relative(path))
        ambiguous = [
            self.file('a.mp4', '名称\u200b', fid='ambiguous-a'),
            self.file('b.mp4', ' 名称 ', fid='ambiguous-b'),
        ]
        self.assertEqual(adjudicator._directory_display_map(ambiguous), {})


if __name__ == '__main__':
    unittest.main()
