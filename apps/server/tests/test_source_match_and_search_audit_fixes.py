import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

BOOT = tempfile.TemporaryDirectory(prefix='vod-match-audit-fixes-')
os.environ.update(
    VOD_BASE_DIR=BOOT.name,
    VOD_DATA_DIR=BOOT.name + '/data',
    AI_PARSE_ENABLED='0',
    QUARK_COOKIE='synthetic-account',
)
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from quark_vod.engine.transfer import library_context
from quark_vod.application.playback import coordinator
from quark_vod.domain import playback as playback_outcome
from quark_vod.application.playback import resolution as playback_resolution
from quark_vod.workers.maintenance import auditor
from quark_vod.engine.matching import episode_rules
from quark_vod.engine.search import panshare_matrix, search, search_providers
from quark_vod.engine.matching import source_identity as identity
from quark_vod.engine.drives.providers.quark_drive import QuarkDrive
from quark_vod.engine.transfer.transfer import TransferService
from quark_vod.domain.transfer_errors import TransferFailed
from quark_vod.engine.transfer.transfer_runtime import _is_structural_subdir


def make_item(name, parent='目标剧', fid='f1', size=2 * 1024**3, duration=2600):
    rel = f'{parent}/{name}' if parent else name
    return {
        'fid': fid,
        'file_name': name,
        'relative_path': rel,
        'size': size,
        'duration': duration,
        'season_structure': [],
    }


class SourceMatchAndSearchAuditFixesTests(unittest.TestCase):
    def setUp(self):
        self.runtime = self.enterContext(coordinator.Playback())
        self.tr = TransferService(QuarkDrive(None))

    def test_tv_sxxexx_with_release_year_and_modern_codec_suffix_matches(self):
        ctx = identity.WorkContext('书卷一梦', 1, 40, aliases=('A Dream Within a Dream',))
        row = make_item(
            'A.Dream.within.a.Dream.S01E40.2025.2160p.WEB-DL.H265.DDP5.1.mkv',
            parent='书卷一梦',
        )
        res = identity.resolve_inventory(self.tr, [row], ctx)
        self.assertEqual(res.state, 'matched')

        ctx2 = identity.WorkContext('与晋长安', 1, 38, aliases=('Shadow Love',))
        row2 = make_item(
            'Shadow.Love.2025.S01E38.2160p.WEB-DL.H.265.HDR.Vivid.AV3A5.1.mp4',
            parent='与晋长安',
        )
        res2 = identity.resolve_inventory(self.tr, [row2], ctx2)
        self.assertEqual(res2.state, 'matched')

    def test_prefix_bracket_and_traditional_glyph_with_zero_width_match_safely(self):
        cases = (
            (identity.WorkContext('在暴雪时分', 1, 29), make_item('29.mp4', parent='【国剧】ZB.在暴雪时分 ')),
            (identity.WorkContext('初三的六一儿童节', 1, 2), make_item('02.mp4', parent='CS.初三的六一儿童节')),
            (identity.WorkContext('第一声啼哭 母子救命急救班', 1, 1), make_item('01.mp4', parent='D 第一声啼哭.母子救命急救班1080日语中字2026')),
            (identity.WorkContext('两京十五日', 1, 1), make_item('01.mkv', parent='兩京十五日\u200e (2026) 4K HDR/4K HDR 高码率')),
        )
        for ctx, row in cases:
            with self.subTest(title=ctx.title):
                self.assertEqual(identity.resolve_inventory(self.tr, [row], ctx).state, 'matched')

        # Numeric title preservation + obfuscation red line + Latin title untouched
        ctx_num = identity.WorkContext('731 (2025)')
        self.assertEqual(
            identity.resolve_inventory(self.tr, [make_item('731.2025.1080p.mkv', parent='731 (2025)')], ctx_num).state,
            'matched',
        )
        obfuscated = make_item('01.mkv', parent='L 兩亰·十伍·曰/4K HDR 高码率')
        self.assertEqual(
            identity.resolve_inventory(self.tr, [obfuscated], identity.WorkContext('两京十五日', 1, 1)).state,
            'needs_resolution',
        )
        latin_ctx = identity.WorkContext('A Silent Voice (2016)', aliases=('声之形',))
        wrong_latin = make_item('Silent.Voice.2016.1080p.mkv', parent='Silent.Voice')
        self.assertEqual(identity.resolve_inventory(self.tr, [wrong_latin], latin_ctx).state, 'needs_resolution')

    def test_movie_pure_tech_under_trusted_parent_matches_and_redlines_reject(self):
        for title, fn, parent in (
            ('假爸爸 (2025)', '4K.HQ.mkv', '假爸爸(2025)'),
            ('今晚正好 (2026)', '4K.mkv', '今晚正好'),
            ('侦战 (2026)', '1080.mp4', '侦战'),
        ):
            ctx = identity.WorkContext(title, media_type='movie')
            row = make_item(fn, parent=parent, size=4 * 1024**3)
            with self.subTest(title=title):
                self.assertEqual(identity.resolve_inventory(self.tr, [row], ctx).state, 'matched')

        # Multi-tech features pick 4K cleanly instead of guessing exception
        ctx_731 = identity.WorkContext('731 (2025)', media_type='movie')
        multi = [
            make_item('4K SDR 60帧.mkv', parent='731 (2025)', fid='sdr', size=6 * 1024**3),
            make_item('4K HDR 高码率.mkv', parent='731 (2025)', fid='hdr', size=8 * 1024**3),
        ]
        res = identity.resolve_inventory(self.tr, multi, ctx_731)
        self.assertEqual(res.state, 'matched')
        self.assertEqual(len(res.matches), 2)

        # Negative red-line checks
        ctx_neg = identity.WorkContext('目标电影 (2026)', media_type='movie')
        for bad_name, bad_parent in (
            ('未知.2026.mkv', '目标电影 (2026)'),
            ('其他电影.2026.mkv', '目标电影 (2026)'),
            ('2026.mkv', '目标电影 (2026)'),
            ('4K.SDR.mp4', '目z标z电z影'),
        ):
            with self.subTest(bad_name=bad_name, bad_parent=bad_parent):
                row = make_item(bad_name, parent=bad_parent, size=3 * 1024**3)
                self.assertEqual(identity.resolve_inventory(self.tr, [row], ctx_neg).state, 'needs_resolution')

    def test_edition_conflict_separator_and_colon_normalization(self):
        ctx_red = identity.WorkContext('红毯先生 (2024)', aliases=('The Movie Emperor',), media_type='movie')
        row_red = make_item(
            'The.Movie.Emperor.2024.2160p.WEB-DL.HEVC.60fps.DDP2.0-PanWEB.mkv',
            parent='红毯先生 (2024)',
            size=6 * 1024**3,
        )
        self.assertEqual(identity.resolve_inventory(self.tr, [row_red], ctx_red).state, 'matched')

        ctx_xian = identity.WorkContext('仙逆剧场版：神临之战 (2025)', media_type='movie')
        row_xian = make_item('仙逆剧场版：神临之战.2025.2160p.mp4', parent='仙逆剧场版:神临之战(完整版)', size=3 * 1024**3)
        self.assertEqual(identity.resolve_inventory(self.tr, [row_xian], ctx_xian).state, 'matched')

        # Unrelated edition still rejected
        conflict = make_item('红毯先生.2024.剪辑版.mkv', parent='红毯先生 (2024)', size=4 * 1024**3)
        self.assertEqual(identity.resolve_inventory(self.tr, [conflict], ctx_red).state, 'conflict')

    def test_bare_numbered_tech_chinese_numeral_and_upload_date_tags(self):
        ctx_tv = identity.WorkContext('我是家庭教师岸骑士', 1, 10)
        self.assertEqual(
            identity.resolve_inventory(self.tr, [make_item('10完结.mp4', parent='我是家庭教师岸骑士')], ctx_tv).state,
            'matched',
        )
        self.assertEqual(
            identity.resolve_inventory(self.tr, [make_item('10删减片段.mp4', parent='我是家庭教师岸骑士')], ctx_tv).state,
            'needs_resolution',
        )

        # Chinese numeral episode + tech left tag
        self.assertEqual(episode_rules.classify_by_rules('中字 第二集.mp4', 1), (2, 'strong'))
        self.assertEqual(episode_rules.classify_by_rules('第十二话.mkv', 1), (12, 'strong'))
        ctx_cn = identity.WorkContext('你在夏日之中', 1, 2)
        self.assertEqual(
            identity.resolve_inventory(self.tr, [make_item('中字 第二集.mp4', parent='你在夏日之中/中字')], ctx_cn).state,
            'matched',
        )
        self.assertEqual(
            identity.resolve_inventory(self.tr, [make_item('其他剧 第二集.mp4', parent='你在夏日之中/中字')], ctx_cn).state,
            'needs_resolution',
        )

        # Compact resolution not misparsed as date, true invalid compact date stays explicit
        self.assertEqual(episode_rules.air_date_markers('Sense.and.Sensibility.20261080p.中英字幕.mp4'), [])
        self.assertEqual(
            [(m.group(0), d) for m, d in episode_rules.air_date_markers('20260230')],
            [('20260230', '')],
        )
        ctx_movie = identity.WorkContext('理智与情感 (2026)', media_type='movie')
        self.assertEqual(
            identity.resolve_inventory(
                self.tr,
                [make_item('20261080p.中英字幕.mkv', parent='理智与情感 (2026)/Sense.20261080p')],
                ctx_movie,
            ).state,
            'needs_resolution',  # intermediate unknown dir blocks pure-tech inheritance
        )
        self.assertEqual(
            identity.resolve_inventory(
                self.tr,
                [make_item('20261080p.中英字幕.mkv', parent='理智与情感 (2026)')],
                ctx_movie,
            ).state,
            'matched',
        )

        # Trailing bracket upload date in explicit anime release
        ctx_anime = identity.WorkContext('启运丹田：开局签到至尊丹田', 1, 43)
        row_anime = make_item('43~[1080p][HEVC.AAC][2026.12.18].mp4', parent='Q 启运丹田：开局签到至尊丹田')
        self.assertEqual(identity.resolve_inventory(self.tr, [row_anime], ctx_anime).state, 'matched')

    def test_structural_subdir_whitelist_and_negative_controls(self):
        for good in (
            '4K60FPS',
            '1080P 38集全',
            '第 1 季 - 2160p WEB-DL H265 DDP 2.0',
            '1080P【全40集 同步更新中】',
            '4K臻彩MAX',
            '01-100',
            '中字',
            '[桜都字幕组][01-14][1080P][简体内嵌]',
            '[绿茶字幕组][1080p][简日内嵌]n0range.fun',
        ):
            with self.subTest(good=good):
                self.assertTrue(_is_structural_subdir(good, 1))

        for bad in (
            '动漫',
            '衍生',
            '漫画',
            '音频',
            '直播+vlog',
            '小剧场和彩蛋',
            'Reaction',
            '原著小说',
            '太@P瓶#连最新4K高清完整版',
            '39',
            '2',
        ):
            with self.subTest(bad=bad):
                self.assertFalse(_is_structural_subdir(bad, 1))

    def test_search_dub_suffix_spam_filter_and_miosou_drop(self):
        dub = search.SearchResult('panshare', 'huban', '1999！神秘学对策部中配版', '', '', [], 'https://pan.quark.cn/s/ef557d7f267a')
        self.assertGreaterEqual(search._score_name(dub, '1999！神秘学对策部', season=1, episode=1), 85.0)

        spam = search.SearchResult('panshare', 'pansou_local', '余罪有声剧.txt', '', '', [], 'https://pan.quark.cn/s/eb4e62d1aff7')
        self.assertLess(search._score_name(spam, '余罪', season=1, episode=1), 0)

        body = {
            'code': 0,
            'data': {
                'merged_by_type': {
                    'quark': [
                        {'url': 'https://pan.quark.cn/s/eb4e62d1aff7', 'note': '测试剧', 'source': 'plugin:miosou'},
                        {'url': 'https://pan.quark.cn/s/ef557d7f267a', 'note': '测试剧', 'source': 'plugin:huban'},
                    ]
                }
            },
        }
        rows = search_providers.pansou_rows(body, '测试剧', 'pansou_local', 50)
        self.assertEqual([r['share_url'] for r in rows], ['https://pan.quark.cn/s/ef557d7f267a'])

    def test_dead_codes_and_auditor_viable_slot_continuation(self):
        for code in ('41010', '41011', '41012', '41031'):
            self.assertTrue(auditor._confirmed_dead(f'TransferFailed: upstream HTTP 404 [bcode={code}]'))
            self.assertIn(code, playback_resolution.DEAD_SHARE_MARKERS)
        self.assertIn('分享链接内没有文件', playback_resolution.DEAD_SHARE_MARKERS)

        # Auditor skips 7 dead/0-video shares and still evaluates 8th viable share!
        cands = [
            search.SearchResult('panshare', 'p', f'目标剧-{i}', '', '', [], f'https://pan.quark.cn/s/dead{i:04d}')
            for i in range(5)
        ] + [
            search.SearchResult('panshare', 'p', f'目标剧-nv-{i}', '', '', [], f'https://pan.quark.cn/s/empty{i:03d}')
            for i in range(2)
        ] + [
            search.SearchResult('panshare', 'p', '目标剧-ok', '', '', [], 'https://pan.quark.cn/s/good0001')
        ]

        def fake_inventory(transfer, url, season):
            if 'dead' in url:
                raise TransferFailed('upstream HTTP 403 [bcode=41031]')
            if 'empty' in url:
                return []
            return [make_item('目标剧.S01E01.2160p.mkv', parent='目标剧')]

        aud = auditor.VodAuditor(transfer=self.tr)
        with patch.object(auditor.db, 'get_source_audit', return_value=None), \
                patch.object(auditor.db, 'is_dead_source', return_value=False), \
                patch.object(auditor.db, 'mark_dead_source') as mark_dead, \
                patch.object(auditor.db, 'save_source_audit_batch'), \
                patch.object(auditor.strm_manager, 'library_search_identity', return_value=('目标剧', ())), \
                patch.object(library_context, 'library_work_context', return_value=identity.WorkContext('目标剧', 1, 1)), \
                patch.object(auditor.search_mod, 'search_report', return_value={'results': cands, 'nodes': [], 'partial': False}), \
                patch('quark_vod.engine.matching.source_selection.preference', return_value=None), \
                patch('quark_vod.engine.matching.source_selection.complete_search', return_value=True), \
                patch('quark_vod.engine.matching.source_selection.ranked', return_value=cands), \
                patch('quark_vod.engine.transfer.transfer.TransferService.for_share', return_value=self.tr), \
                patch('quark_vod.engine.matching.source_selection.share_inventory', side_effect=fake_inventory):
            complete, is4k, url, _ = aud.audit_tv_season('国产剧集', '目标剧', 1, [1], force=False)
        self.assertTrue(complete)
        self.assertTrue(is4k)
        self.assertEqual(url, 'https://pan.quark.cn/s/good0001')
        self.assertEqual(mark_dead.call_count, 5)
        self.assertEqual(panshare_matrix._search_slots._initial_value, 4)

    def test_auditor_unmatched_video_packages_do_not_starve_eighth_candidate(self):
        cands = [
            search.SearchResult('panshare', 'fixture', '目标剧 (2024)', '', '', [],
                                f'https://pan.quark.cn/s/unmatched{i:03d}')
            for i in range(7)
        ] + [search.SearchResult('panshare', 'fixture', '目标剧 (2024)', '', '', [],
                                'https://pan.quark.cn/s/matched008')]
        result, checked, deep, _ = self._audit_budget_fixture(cands)
        self.assertTrue(result[0])
        self.assertEqual(result[2], cands[7].share_url)
        self.assertEqual(len(checked), 8)
        deep.assert_not_called()

    def test_auditor_fast_pass_reserves_checks_for_new_deep_candidates(self):
        fast = [
            search.SearchResult('panshare', 'fixture', '目标剧 (2024)', '', '', [],
                                f'https://pan.quark.cn/s/unmatched{i:03d}')
            for i in range(18)
        ]
        good = search.SearchResult('panshare', 'fixture', '目标剧 (2024)', '', '', [],
                                   'https://pan.quark.cn/s/matcheddeep')
        result, checked, deep, _ = self._audit_budget_fixture(fast, [*fast, good])
        self.assertTrue(result[0])
        self.assertEqual(result[2], good.share_url)
        self.assertEqual(checked, [row.share_url for row in fast[:12]] + [good.share_url])
        deep.assert_called_once()

    def test_auditor_raw_limit_never_persists_unchecked_targets_as_no_source(self):
        fast = [
            search.SearchResult('panshare', 'fixture', '目标剧 (2024)', '', '', [],
                                f'https://pan.quark.cn/s/unmatched{i:03d}')
            for i in range(19)
        ]
        with patch('quark_vod.engine.matching.source_selection.select_file', return_value=(None, 'conflict')):
            result, checked, _, saved = self._audit_budget_fixture(fast)
        self.assertFalse(result[0])
        self.assertEqual(len(checked), 18)
        self.assertEqual(saved, [[]])

    def _audit_budget_fixture(self, fast, deep=None):
        context = identity.WorkContext('目标剧 (2024)', 1, 1)
        aud = auditor.VodAuditor(transfer=self.tr)
        checked = []

        def read(_service, url, season):
            checked.append(url)
            if '/matched' in url:
                return [make_item('目标剧.S01E01.2160p.mkv', parent='4K')]
            return [make_item('其他作品.S01E01.2160p.mkv', parent='其他作品')]

        report = {'results': fast, 'configured': True, 'partial': False}
        deep_report = {'results': deep or [], 'configured': True, 'partial': False}
        with patch.object(auditor.db, 'get_source_audit', return_value=None), \
                patch.object(auditor.db, 'is_dead_source', return_value=False), \
                patch.object(auditor.db, 'save_source_audit_batch') as save, \
                patch.object(auditor.strm_manager, 'library_search_identity', return_value=(context.title, ())), \
                patch.object(library_context, 'library_work_context', return_value=context), \
                patch.object(auditor.search_mod, 'search_report', return_value=report), \
                patch.object(auditor.search_mod, 'deep_search_allowed', return_value=deep is not None), \
                patch.object(auditor.search_mod, 'search_report_with_deep', return_value=deep_report) as deep_call, \
                patch('quark_vod.engine.matching.source_selection.preference', return_value=None), \
                patch('quark_vod.engine.matching.source_selection.complete_search', return_value=True), \
                patch('quark_vod.engine.matching.source_selection.ranked', side_effect=lambda report, *args: report['results']), \
                patch('quark_vod.engine.transfer.transfer.TransferService.for_share', return_value=self.tr), \
                patch('quark_vod.engine.matching.source_selection.share_inventory', side_effect=read):
            result = aud.audit_tv_season('剧集', context.title, 1, [1])
        return result, checked, deep_call, [call.args[3] for call in save.call_args_list]

    def test_server_resolve_once_skips_dead_and_empty_beyond_8_candidates(self):
        cands = [
            search.SearchResult('panshare', 'p', f'目标剧-{i}', '', '', [], f'https://pan.quark.cn/s/sdead{i:03d}')
            for i in range(6)
        ] + [
            search.SearchResult('panshare', 'p', f'目标剧-sempty-{i}', '', '', [], f'https://pan.quark.cn/s/semp{i:04d}')
            for i in range(4)
        ] + [
            search.SearchResult('panshare', 'p', '目标剧-ok', '', '', [], 'https://pan.quark.cn/s/sok00001')
        ]
        result, checked = self._server_budget_fixture(cands)
        self.assertEqual(result.transfer_id, 99)
        self.assertEqual(result.remote_path, '/vod/目标剧/S01E01.mkv')
        self.assertEqual(len(checked), 11)

    def test_server_unmatched_video_packages_do_not_starve_candidates(self):
        for count in (7, 19):
            cands = [
                search.SearchResult('panshare', 'fixture', '目标剧', '', '', [],
                                    f'https://pan.quark.cn/s/unmatched{i:03d}')
                for i in range(count)
            ] + [search.SearchResult('panshare', 'fixture', '目标剧', '', '', [],
                                    'https://pan.quark.cn/s/sok00001')]
            with self.subTest(position=count + 1):
                result, checked = self._server_budget_fixture(cands)
                self.assertEqual(result.transfer_id, 99)
                self.assertEqual(len(checked), count + 1)

    def test_server_preserves_twenty_raw_and_eight_viable_attempt_limits(self):
        for prefix, limit in (('unmatched', 20), ('viable', 8)):
            cands = [
                search.SearchResult('panshare', 'fixture', '目标剧', '', '', [],
                                    f'https://pan.quark.cn/s/{prefix}{i:03d}')
                for i in range(limit)
            ] + [search.SearchResult('panshare', 'fixture', '目标剧', '', '', [],
                                    'https://pan.quark.cn/s/sok00001')]
            checked = []
            with self.subTest(limit=limit):
                with self.assertRaises(playback_outcome.PlaybackUnavailable):
                    self._server_budget_fixture(cands, checked)
                self.assertEqual(len(checked), limit)

    def _server_budget_fixture(self, cands, checked=None):
        from quark_vod.domain.identity import Work
        if checked is None:
            checked = []

        class FakeDriver:
            drive_id = 'quark'
            def __init__(self, url):
                self.url = url
            def is_ready(self):
                return True
            def transfer(self, cat, title, season, ep, url, **kw):
                from quark_vod.engine.matching.source_identity import Resolution, MatchDecision
                from quark_vod.infrastructure.http.request_context import request_context as _request_context
                if kw.get('share_title') != '目标剧' and not str(kw.get('share_title', '')).startswith('目标剧-'):
                    raise AssertionError('share title was not forwarded to save-time selection')
                checked.append(url)
                if 'sdead' in url:
                    raise TransferFailed('upstream HTTP 404 [bcode=41010]')
                if 'semp' in url:
                    _request_context.last_match_resolution = Resolution([], {}, 'missing', 'rev')
                    raise TransferFailed('分享内没有匹配的正片或目标集')
                if 'unmatched' in url:
                    _request_context.last_match_resolution = Resolution(
                        [], {('other', '其他作品.mkv'): MatchDecision('conflict', 'identity', '')},
                        'conflict', 'rev',
                    )
                    raise TransferFailed('分享内没有匹配的正片或目标集')
                if 'viable' in url:
                    _request_context.last_match_resolution = Resolution(
                        [{'name': '目标剧.S01E01.mkv'}], {}, 'matched', 'rev'
                    )
                    raise TransferFailed('合成保存失败')
                return 99, '/vod/目标剧/S01E01.mkv'

        work = Work('国产剧集', '目标剧', 1, 1)
        with patch.object(coordinator.db, 'get_transfer', return_value=None), \
                patch.object(coordinator.db, 'get_locked_4k_share', return_value=(None, None, None)), \
                patch.object(coordinator.db, 'is_dead_source', return_value=False), \
                patch.object(coordinator.db, 'mark_dead_source'), \
                patch.object(coordinator.db, 'get_transfer_by_id', return_value={'status': 'done', 'id': 99}), \
                patch.object(coordinator.db, 'save_source_audit'), \
                patch.object(playback_resolution.strm_manager, 'library_search_identity', return_value=('目标剧', ())), \
                patch.object(library_context, 'episode_metadata', return_value={}), \
                patch.object(library_context, 'library_work_context', return_value=identity.WorkContext('目标剧', 1, 1)), \
                patch.object(playback_resolution.share_profile, 'get_cached_profile', return_value=None), \
                patch('quark_vod.engine.matching.source_selection.season_candidates', return_value=[]), \
                patch('quark_vod.engine.matching.source_selection.preference', return_value=None), \
                patch('quark_vod.application.playback.playback_candidates.plan_candidates', return_value=({'partial': False, 'configured': True}, cands)), \
                patch('quark_vod.application.playback.playback_candidates.remember_selection'), \
                patch.object(playback_resolution.TransferService, 'for_share', side_effect=lambda url, ol, **kw: FakeDriver(url)), \
                patch.object(self.runtime, 'finish', side_effect=lambda w, tid, rem, *, stamp: playback_outcome.PlaybackResult('http://ok', tid, rem)), \
                patch.object(self.runtime.backend, '_transfer', return_value=self.tr), \
                patch('quark_vod.infrastructure.drives.catalogue.parse_share', return_value=type('Ref', (), {'drive_id': 'quark', 'scope_key': 'k'})()), \
                patch.object(playback_resolution, '_supported_candidate', side_effect=lambda c, cap: type('Ref', (), {'drive_id': 'quark', 'scope_key': c.share_url})()):
            res = playback_resolution.resolve_once(self.runtime._plan(), work)
        return res, checked

    def test_episode_title_fullwidth_and_prefix_and_range_regressions(self):
        # 1. Fullwidth punctuation in episode_title normalized identically to filename
        ctx_ep = identity.WorkContext('乡下大叔成为剑圣', 1, 1, episode_title='乡下大叔，前往首都！')
        for fn in ('01 - 乡下大叔，前往首都！ [1080p].mp4', '01 - 乡下大叔,前往首都! [1080p].mp4'):
            with self.subTest(fn=fn):
                res = identity.resolve_inventory(self.tr, [make_item(fn, parent='乡下大叔成为剑圣')], ctx_ep)
                self.assertEqual(res.state, 'matched')
        res_bad = identity.resolve_inventory(
            self.tr,
            [make_item('01 - 完全无关的副标题 [1080p].mp4', parent='乡下大叔成为剑圣')],
            ctx_ep,
        )
        self.assertEqual(res_bad.state, 'needs_resolution')

        # 2. Single-letter + punctuation/emoji directory prefixes
        self.assertEqual(
            identity.resolve_inventory(
                self.tr,
                [make_item('真田十勇士：十忍之影.2016.1080p.mp4', parent='Z - 真田十勇士：十忍之影 2016')],
                identity.WorkContext('真田十勇士：十忍之影 (2016)', media_type='movie'),
            ).state,
            'matched',
        )
        self.assertEqual(
            identity.resolve_inventory(
                self.tr,
                [make_item('黑色诡计～操控审判的辩护人.S01E01.mp4', parent='H -黑色诡计～操控审判的辩护人')],
                identity.WorkContext('黑色诡计～操控审判的辩护人', 1, 1),
            ).state,
            'matched',
        )
        self.assertEqual(
            identity.resolve_inventory(
                self.tr,
                [make_item('失业魔王.S01E01.mp4', parent='S 🌈 失业魔王')],
                identity.WorkContext('失业魔王', 1, 1),
            ).state,
            'matched',
        )

        # 3. Numeric episode-range structural subdirs (>=10 end) vs ambiguous low ranges
        self.assertTrue(_is_structural_subdir('1-23', 1))
        self.assertTrue(_is_structural_subdir('01-24', 1))
        self.assertFalse(_is_structural_subdir('1-2', 1))
        self.assertFalse(_is_structural_subdir('1-3', 1))
        self.assertEqual(
            identity.resolve_inventory(
                self.tr,
                [make_item('缥缈剑仙传.S01E01.mp4', parent='P-缥缈剑仙传/1-23')],
                identity.WorkContext('缥缈剑仙传', 1, 1),
            ).state,
            'matched',
        )


if __name__ == '__main__':
    unittest.main(verbosity=2)
