"""Programme issue/part mapping must agree across inspection and exact cloud save."""
import copy
import os
from pathlib import Path
import sys
import tempfile
import unittest
from datetime import date, timedelta
import xml.etree.ElementTree as ET
import time
from unittest.mock import Mock, patch

BOOT = tempfile.TemporaryDirectory(prefix='vod-variety-')
os.environ.update(VOD_BASE_DIR=BOOT.name, VOD_DATA_DIR=BOOT.name+'/data',
                  VOD_CINEMA2_DIR=BOOT.name+'/cinema', AI_PARSE_ENABLED='0', QUARK_COOKIE='')
sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'src'))

from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import db
from quark_vod.engine.quality import share_profile
from quark_vod.engine.matching import source_selection
from quark_vod.engine.transfer import library_context
from quark_vod.engine.matching.episode_rules import air_date_markers, classify_by_rules, variety_episode_label
from quark_vod.application.cinema import catalog as portal, sources
from quark_vod.workers.automation import daily_update_and_prune
from quark_vod.integrations.hometheater import tmdb_populate
from quark_vod.application.automation import programme_updates
from quark_vod.domain.identity import Work
from quark_vod.engine.drives.providers.quark_drive import QuarkDrive
from quark_vod.engine.transfer.share_inspection import ShareInspection
from quark_vod.engine.transfer.transfer import TransferService
from quark_vod.infrastructure.http.request_context import request_context as _request_context

TITLE = '偏爱样例 (2025)'
PARENT = 'P【亻扁!@愛!#样!&例】/S02'
METADATA = {'aired': '2026-11-24', 'episode_title': '第6期上：合成的分集标题'}


def file(name, parent=PARENT, fid='main'):
    return {'file_name': name, 'relative_path': parent+'/'+name, 'fid': fid,
            'size': 1024**3, 'video_duration': 3600}


class VarietyIdentityTests(unittest.TestCase):
    def setUp(self):
        self.tr = TransferService(QuarkDrive(None))
        self.net = patch('urllib.request.urlopen', side_effect=AssertionError('network forbidden'))
        self.net.start()
        self.addCleanup(self.net.stop)

    def select(self, files, episode=11, **kwargs):
        options = dict(METADATA, **kwargs)
        return self.tr.select_share_video(files, TITLE, 2, episode, **options)

    def test_calendar_dates_never_fragment_into_episode_numbers(self):
        for name in ('20261124_4K.mp4', '2026.11.24_4K.mp4', '2026-11-24.mp4',
                     '2026.12.01_第七期上_4K.mp4', '2026.13.40_4K.mp4'):
            with self.subTest(name=name):
                self.assertIsNone(classify_by_rules(name, 2)[0])
        self.assertEqual(classify_by_rules('节目.2026.11.24.S02E11.4K.mp4', 2), (11, 'strong'))

    def test_release_year_and_resolution_are_not_calendar_dates(self):
        for separator in ('.', '-', '_'):
            for resolution in ('2160p', '1440p', '1080p', '720p', '480p'):
                name = f'2026{separator}{resolution}.WEB-DL.H265.mkv'
                with self.subTest(name=name):
                    self.assertEqual(air_date_markers(name), [])
                    self.assertIsNone(classify_by_rules(name)[0])
        for value, expected in (('20261124', '20261124'), ('2026.11.24', '20261124'),
                                ('2026-11-24', '20261124'), ('2026_11_24', '20261124'),
                                ('2026.13.40', ''), ('20260230', '')):
            with self.subTest(value=value):
                self.assertEqual([date for _, date in air_date_markers(value)], [expected])

    def test_chinese_issue_numbers_and_parts_use_metadata_not_arithmetic(self):
        self.assertEqual(variety_episode_label('第七期（下）：合成标题'), (7, '下'))
        self.assertEqual(variety_episode_label('第十一期中'), (11, '中'))
        self.assertIsNone(variety_episode_label('第一二期上'))
        files = [file('2026.11.24_第6期上_4K.mp4'),
                 file('2026.11.25_第6期下_4K.mp4', fid='lower')]
        self.assertEqual(self.select(files)['share']['fid'], 'main')
        lower = self.select(files, episode=17, aired='20261125', episode_title='第六期下：合成标题')
        self.assertEqual(lower['share']['fid'], 'lower')
        self.assertIsNone(self.select(files, episode_title='第6期下'))
        self.assertIsNone(self.select(files, episode_title='第六期'))

    def test_missing_metadata_wrong_date_or_wrong_part_stops_selection(self):
        target = file('2026.11.24_第6期上_4K.mp4')
        self.assertIsNone(self.tr.select_share_video([target], TITLE, 2, 6))
        self.assertIsNone(self.select([target], aired=''))
        self.assertIsNone(self.select([target], aired='20261125'))
        self.assertIsNone(self.select([target], episode_title=''))
        self.assertIsNone(self.select([file('2026.13.40_第6期上_4K.mp4')]))
        self.assertIsNone(self.select([file('2026.11.24_2026.11.25_第6期上.mp4')]))

    def test_exact_bonus_and_behind_labels_do_not_satisfy_main(self):
        for label in ('第6期上加更', '第6期上花絮'):
            video = file(f'2026.11.24_{label}_4K.mp4')
            self.assertIsNone(self.select([video]))
            self.assertIsNone(self.select([video], aired='20261125', episode_title=label))
            self.assertIsNone(self.select([video], episode_title='第6期上幕后'))
            self.assertIsNotNone(self.select([video], episode_title=label + '：合成标题'))
            self.assertIsNone(self.select([file(f'2026.11.24_{label}_其它作品.mp4')],
                                          episode_title=label))

    def test_exact_programme_and_season_identity_remain_required(self):
        for parent in ('其他作品/S02', PARENT+'/其他作品', '偏爱样例 第二季/真人版',
                       'P【亻扁愛样例续集】/S02', 'P【亻扁愛样例】/S01', '偏爱【Z】L 第二季'):
            with self.subTest(parent=parent):
                self.assertIsNone(self.select([file('2026.11.24_第6期上.mp4', parent)]))
        self.assertIsNone(self.select([file('2026.11.24_第6期上_S02E12.mp4')]))

    def test_bonus_editions_and_partial_programmes_do_not_become_main_episode(self):
        for name in ('2026.11.24_第6期上_纯享.mp4', '2026.11.24_第6期上下.mp4',
                     '2026.11.24_第6期上_第7期下.mp4', '2026.11.24_加更.mp4',
                     '2026.11.24_偏爱日记_4K.mp4', '2026.11.24_岛民可见_4K.mp4',
                     '2026.11.24_第6期上_偏爱日记_4K.mp4',
                     '2026.11.24_其他作品_第6期上.mp4'):
            with self.subTest(name=name):
                self.assertIsNone(self.select([file(name)]))

    def test_date_only_main_file_accepts_only_a_technical_remainder(self):
        self.assertIsNotNone(self.select([file('2026.11.24_4K.mp4')]))
        self.assertIsNotNone(self.select([file('2026.11.24_S02E11_4K.mp4')]))
        self.assertIsNone(self.select([file('2026.11.24_S02E12_4K.mp4')]))
        self.assertIsNone(self.select([file('2026.11.24_会员独享.mp4')]))
        named = file('样例.2026.11.24.S02E11.4K.mp4', '样例 第二季')
        self.assertIsNotNone(self.tr.select_share_video([named], '样例 (2025)', 2, 11, aired='20261124'))

    def test_selected_fid_cannot_bypass_metadata(self):
        files = [file('2026.11.24_第6期上.mp4'),
                 file('2026.11.25_第6期下.mp4', fid='wrong')]
        self.assertIsNone(self.select(files, selected_fid='wrong'))
        self.assertEqual(self.select(files, selected_fid='main')['share']['fid'], 'main')

    def test_chinese_numbered_filename_and_no_date_still_require_exact_part(self):
        target = file('第七期下_4K.mp4')
        chosen = self.select([target], episode=31, episode_title='第7期下：合成标题')
        self.assertEqual(chosen['share']['fid'], 'main')
        self.assertIsNone(self.select([target], episode_title='第7期上'))

    def test_profile_and_real_inspector_return_the_same_exact_file(self):
        files = [file('2026.11.24_第6期上_4K.mp4'),
                 file('2026.11.25_第6期下_4K.mp4', fid='lower')]
        before = copy.deepcopy(files)
        profile = share_profile._empty('ok')
        profile['files'] = files
        work = {'folder': TITLE, 'season': 2, 'episode': 11, 'variant': '',
                'item': {'title': '偏爱样例', 'original_title': '偏爱样例'}, 'detail': {},
                'episode_data': {'air_date': METADATA['aired'], 'name': METADATA['episode_title']}}
        summary = sources._profile_summary(profile, work, '偏爱样例 第二季', include_tree=True)
        self.tr.drive.resolve_share = Mock(return_value=('synthetic', 'synthetic', []))
        self.tr.share_files = Mock(return_value=files)
        chosen = self.tr.inspect_share_video('https://pan.quark.cn/s/synthetic', TITLE, 2, 11, **METADATA)
        self.assertEqual(summary['match_count'], 1)
        self.assertEqual(summary['matched_files'][0]['share']['fid'], chosen['share']['fid'])
        reasons = {f['name']: f['filter_reason'] for group in summary['tree'] for f in group['files']}
        self.assertEqual(reasons[files[1]['file_name']], '期数或分段不符')
        self.assertEqual(files, before)

    def test_second_season_metadata_survives_missing_first_season(self):
        with tempfile.TemporaryDirectory(dir=BOOT.name) as root, patch.object(config, 'CINEMA2_DIR', root):
            season = Path(root)/'综艺'/TITLE/'Season 02'
            season.mkdir(parents=True)
            path = season/'Sample - S02E11.nfo'
            path.write_text('<episodedetails><season>2</season><episode>11</episode>'
                            '<title>第6期上：合成标题</title><aired>2026-11-24</aired></episodedetails>')
            self.assertEqual(library_context.episode_context('综艺', TITLE, 2, 11), (0, '20261124'))
            self.assertEqual(library_context.episode_metadata('综艺', TITLE, 2, 11)['episode_title'], '第6期上：合成标题')
            path.with_name('conflict.nfo').write_text(path.read_text().replace('第6期上', '第6期下'))
            self.assertEqual(library_context.episode_metadata('综艺', TITLE, 2, 11), {})

    def test_actual_transfer_rechecks_exact_file_using_local_episode_evidence(self):
        class StopBeforeCloudWrite(Exception):
            pass

        with tempfile.TemporaryDirectory(dir=BOOT.name) as root, \
                patch.object(config, 'DATA_DIR', root+'/data'), \
                patch.object(config, 'CINEMA2_DIR', root+'/cinema'), \
                patch.object(config, 'QUARK_SCOUT_COOKIES', ()):
            db.close()
            self.addCleanup(db.close)
            db.init_db()
            directory = Path(config.CINEMA2_DIR)/'综艺'/TITLE/'Season 02'
            directory.mkdir(parents=True)
            (directory/'sample.nfo').write_text(
                '<episodedetails><season>2</season><episode>11</episode><title>第6期上</title>'
                '<aired>2026-11-24</aired></episodedetails>')
            files = [file('2026.11.24_第6期上_4K.mp4'),
                     file('2026.11.25_第6期下_4K.mp4', fid='lower')]
            self.tr.drive.ensure_ready = Mock()
            self.tr.drive.resolve_share = Mock(return_value=('synthetic', 'synthetic', []))
            self.tr.share_files = Mock(return_value=files)
            self.tr.drive.list_share_children = Mock(return_value=files)
            self.tr.drive.ensure_root = Mock(side_effect=StopBeforeCloudWrite)
            with self.assertRaises(StopBeforeCloudWrite):
                self.tr._do_transfer('综艺', TITLE, 2, 11, 'https://pan.quark.cn/s/synthetic', selected_fid='main')
            self.assertEqual(_request_context.last_selected_video['share']['fid'], 'main')
            self.tr.share_files.assert_called_once_with('synthetic', 'synthetic', [], season=2)
            self.assertFalse(db.get_transfer('综艺', TITLE, 2, 11)['save_started_at'])


class ProgrammeUpdateTests(unittest.TestCase):
    def _proof_prefix_fixture(self):
        entries = []
        files = {}
        number = 11
        for issue, start in ((6, date(2026, 11, 25)), (7, date(2026, 12, 2)),
                             (8, date(2026, 12, 9))):
            for offset, part in enumerate(("上", "下")):
                day = start + timedelta(days=offset)
                entries.append((number, f"第{issue}期{part}：节目名", day.isoformat()))
                files[number] = file(f"{day:%Y.%m.%d}_第{issue}期{part}_4K.mp4",
                                     parent="偏爱样例/S02", fid=f"fid-{number}")
                number += 1
        today = date(2026, 12, 17)
        predictions = programme_updates.expected(tuple(entries), today)
        files[17] = file("2026.12.16_第9期上_4K.mp4", parent="偏爱样例/S02", fid="fid-17")
        files[18] = file("2026.12.17_第9期下_4K.mp4", parent="偏爱样例/S02", fid="fid-18")
        context = source_selection.work_context(
            TITLE, 2, 16, (), tmdb_id=998, media_type="tv", table=tuple(entries),
        )
        preference = {
            "cat": "综艺", "title": TITLE, "season": 2, "variant": "",
            "source": "manual", "share_url": "https://pan.quark.cn/s/fixture",
            "share_title": "样例第二季", "dir_prefix": "偏爱样例/S02",
            "preferred_tier": "4k",
        }
        profile = {"status": "ok", "truncated": False, "scan_season": None,
                   "checked_at": time.time(), "files": list(files.values())}
        return entries, predictions, files, context, preference, profile, today

    def _run_proof_prefix(self, *, missing=(), ambiguous=()):
        entries, predictions, files, context, preference, profile, today = self._proof_prefix_fixture()
        with tempfile.TemporaryDirectory(dir=BOOT.name) as scratch:
            mapped = {}
            for number, name, aired in entries:
                nfo = Path(scratch) / f"E{number}.nfo"
                nfo.write_text(
                    f"<episodedetails><title>{name}</title><season>2</season>"
                    f"<episode>{number}</episode><aired>{aired}</aired></episodedetails>",
                    encoding="utf-8",
                )
                mapped[number] = nfo.with_suffix(".strm")

            def match(_service, _files, _title, _season, episode, **_kwargs):
                if episode in missing:
                    return []
                item = files.get(episode)
                if item is None:
                    return []
                matches = [{"share": item}]
                if episode in ambiguous:
                    matches.append({"share": dict(item, fid=f"{item['fid']}-duplicate")})
                return matches

            with patch.object(source_selection, "preference", return_value=preference), \
                 patch.object(db, "is_dead_source", return_value=False), \
                 patch.object(db, "get_source_audit", return_value={
                     "has_quark_source": 1,
                     "best_share_url": preference["share_url"],
                 }), patch.object(ShareInspection, "match_share_videos", new=match):
                return programme_updates._proof(
                    (context, preference, profile), predictions, mapped,
                    lambda *args: True, "综艺", today,
                )

    def test_proof_approves_only_a_verified_continuous_prediction_prefix(self):
        self.assertEqual([ep.number for ep, _ in self._run_proof_prefix(missing=(18,))], [17])
        self.assertEqual(self._run_proof_prefix(missing=(17,)), [])
        self.assertEqual(self._run_proof_prefix(ambiguous=(18,)), [])

    def test_next_issue_requires_three_exact_cycles_and_a_due_date(self):
        rows = []
        number = 11
        starts = [date(2026, 11, 24), date(2026, 12, 1), date(2026, 12, 8)]
        for issue, start in enumerate(starts, 6):
            for offset, part in enumerate(("上", "下")):
                day = start + timedelta(days=offset)
                rows.append((number, f"第{issue}期{part}：节目名", day.isoformat()))
                number += 1
        today = date(2026, 12, 15)
        result = programme_updates.expected(tuple(rows), today)
        self.assertEqual(
            [(item.number, item.title, item.date) for item in result],
            [(17, "第9期上", date(2026, 12, 15))],
        )
        self.assertEqual(programme_updates.expected(tuple(rows), date(2026, 12, 14)), ())
        self.assertEqual(programme_updates.expected(tuple(rows[:-1]), today), ())
        self.assertEqual(programme_updates.expected(tuple(rows[:4] + rows[6:]), today), ())
        mismatch = list(rows)
        mismatch[5] = (16, mismatch[5][1], "2026-12-10")
        self.assertEqual(programme_updates.expected(tuple(mismatch), today), ())

    def test_exact_historical_parts_and_next_file_are_required(self):
        entries = []
        files = {}
        numbers = 11
        for issue, start in ((6, date(2026, 11, 24)), (7, date(2026, 12, 1)),
                             (8, date(2026, 12, 8))):
            for offset, part in enumerate(("上", "下")):
                day = start + timedelta(days=offset)
                name = f"{day:%Y.%m.%d}_第{issue}期{part}_4K.mp4"
                entries.append((numbers, f"第{issue}期{part}：节目名", day.isoformat()))
                files[numbers] = file(name, parent="偏爱样例/S02", fid=f"fid-{numbers}")
                numbers += 1
        today = date(2026, 12, 15)
        forecasts = programme_updates.expected(tuple(entries), today)
        future = file("2026.12.15_第9期上_4K.mp4", parent="偏爱样例/S02", fid="fid-17")
        files[17] = future
        table = tuple(entries)
        context = source_selection.work_context(
            TITLE, 2, 16, (), tmdb_id=998, media_type="tv", table=table,
        )
        preference = {
            "cat": "综艺", "title": TITLE, "season": 2, "variant": "",
            "source": "manual", "share_url": "https://pan.quark.cn/s/fixture",
            "share_title": "样例第二季",
            "dir_prefix": "偏爱样例/S02", "preferred_tier": "4k",
        }
        profile = {"status": "ok", "truncated": False, "scan_season": None,
                   "checked_at": time.time(), "files": list(files.values())}
        with tempfile.TemporaryDirectory(dir=BOOT.name) as scratch:
            mapped = {}
            for number, name, aired in entries:
                nfo = Path(scratch) / f"E{number}.nfo"
                nfo.write_text(
                    "<episodedetails><title>" + name + "</title><season>2</season><episode>"
                    + str(number) + "</episode><aired>" + aired + "</aired></episodedetails>",
                    encoding="utf-8",
                )
                mapped[number] = nfo.with_suffix(".strm")
            with patch.object(source_selection, "preference", return_value=preference), \
                 patch.object(db, "is_dead_source", return_value=False), \
                 patch.object(db, "get_source_audit", return_value={
                     "has_quark_source": 1,
                     "best_share_url": "https://pan.quark.cn/s/fixture",
                 }):
                proven = programme_updates._proof(
                    (context, preference, profile), forecasts, mapped,
                    lambda *args: True, "综艺", today,
                )
                self.assertEqual([(ep.number, item["fid"]) for ep, item in proven], [(17, "fid-17")])
                wrong = dict(profile, files=profile["files"][:-1])
                self.assertEqual(programme_updates._proof(
                    (context, preference, wrong), forecasts, mapped,
                    lambda *args: True, "综艺", today,
                ), [])

    def test_stale_or_partial_share_inventory_fails_closed_without_approval(self):
        entries = []
        files = []
        number = 11
        for issue, start in ((6, date(2026, 11, 24)), (7, date(2026, 12, 1)),
                             (8, date(2026, 12, 8))):
            for offset, part in enumerate(("上", "下")):
                day = start + timedelta(days=offset)
                entries.append((number, f"第{issue}期{part}：节目名", day.isoformat()))
                files.append(file(f"{day:%Y.%m.%d}_第{issue}期{part}_4K.mp4",
                                  parent="偏爱样例/S02", fid=f"fid-{number}"))
                number += 1
        future = file("2026.12.15_第9期上_4K.mp4", parent="偏爱样例/S02", fid="fid-17")
        context = source_selection.work_context(
            TITLE, 2, 16, (), tmdb_id=998, media_type="tv", table=tuple(entries),
        )
        preference = {
            "cat": "综艺", "title": TITLE, "season": 2, "variant": "",
            "source": "manual", "share_url": "https://pan.quark.cn/s/fixture",
            "dir_prefix": "偏爱样例/S02", "preferred_tier": "4k",
        }
        mapped = {}
        with tempfile.TemporaryDirectory(dir=BOOT.name) as scratch:
            for ep, name, aired in entries:
                nfo = Path(scratch) / f"E{ep}.nfo"
                nfo.write_text(
                    f"<episodedetails><title>{name}</title><season>2</season>"
                    f"<episode>{ep}</episode><aired>{aired}</aired></episodedetails>",
                    encoding="utf-8",
                )
                mapped[ep] = nfo.with_suffix(".strm")
            with patch.object(source_selection, "preference", return_value=preference), \
                 patch.object(db, "is_dead_source", return_value=False), \
                 patch.object(db, "get_source_audit", return_value={
                     "has_quark_source": 1,
                     "best_share_url": preference["share_url"],
                 }):
                for profile in (
                    {"status": "ok", "truncated": False, "scan_season": None,
                     "checked_at": time.time() - 601, "files": [*files, future]},
                    {"status": "ok", "truncated": True, "scan_season": None,
                     "checked_at": time.time(), "files": [*files, future]},
                    {"status": "ok", "truncated": False, "scan_season": 2,
                     "checked_at": time.time(), "files": [*files, future]},
                ):
                    self.assertEqual(programme_updates._proof(
                        (context, preference, profile),
                        programme_updates.expected(tuple(entries), date(2026, 12, 15)),
                        mapped, lambda *args: True, "综艺", date(2026, 12, 15),
                    ), [])

    def test_duplicate_or_missing_minimal_metadata_fields_cannot_be_reconciled(self):
        episode = programme_updates.Segment(17, 9, "上", date(2026, 12, 15))
        for xml in (
            "<episodedetails><title>第9期上</title><season>2</season><episode>17</episode>"
            "<aired>2026-12-15</aired><plot></plot><plot></plot><rating>0</rating>"
            "<lockdata>false</lockdata></episodedetails>",
            "<episodedetails><title>第9期上</title><season>2</season><episode>17</episode>"
            "<aired>2026-12-15</aired><rating>0</rating></episodedetails>",
        ):
            self.assertFalse(programme_updates._minimal(ET.fromstring(xml), episode))

    def test_official_metadata_reconciles_only_marked_minimal_pending_issue(self):
        with tempfile.TemporaryDirectory(dir=BOOT.name) as scratch:
            root = Path(scratch) / "综艺" / "安全样例 (2025)"
            season = root / "Season 02"
            season.mkdir(parents=True)
            (root / "tvshow.nfo").write_text(
                "<tvshow><title>安全样例</title><year>2025</year><tmdbid>998</tmdbid></tvshow>",
                encoding="utf-8",
            )
            (season / "season.nfo").write_text(
                "<season><seasonnumber>2</seasonnumber></season>", encoding="utf-8",
            )
            nfo = season / "安全样例 - S02E17.nfo"
            provisional = ET.Element("episodedetails")
            for tag, value in (("title", "第9期上"), ("season", "2"), ("episode", "17"),
                               ("plot", ""), ("aired", "2026-12-15"), ("rating", "0"),
                               ("lockdata", "false"), ("qvprovisional", "998")):
                ET.SubElement(provisional, tag).text = value
            nfo.write_bytes(ET.tostring(provisional, encoding="utf-8"))
            entry = season / "安全样例 - S02E17.strm"
            entry.write_text("https://example.invalid/pending")
            row = {"tmdb_id": 998, "cat": "综艺", "title": "安全样例 (2025)",
                   "revision": 1, "attempted_at": 7}
            official = {17: {"episode_number": 17, "season_number": 2,
                              "name": "第9期上：官方发布的完整标题",
                              "air_date": "2026-12-15",
                              "overview": "经官方确认的节目介绍", "vote_average": 8.1}}

            def update(path, title, s, e, info):
                actual = ET.parse(path).getroot()
                self.assertEqual(actual.findtext("qvprovisional"), "998")
                actual.find("title").text = title
                actual.find("plot").text = info["overview"]
                actual.remove(actual.find("qvprovisional"))
                Path(path).write_bytes(ET.tostring(actual))

            with patch.object(config, "CINEMA2_DIR", scratch), \
                 patch.object(db, "get_source_audit", return_value={
                     "check_status": "verified_programme",
                     "best_share_url": "https://pan.quark.cn/s/fixture",
                 }), patch.object(db, "find_done_transfer", return_value=None), \
                 patch.object(source_selection, "preference",
                              return_value={"share_url": "https://pan.quark.cn/s/fixture"}), \
                 patch.object(programme_updates, "_claim"), \
                 patch.object(programme_updates, "_refresh"), \
                 patch.object(tmdb_populate, "gen_episode_nfo", side_effect=update):
                changed = programme_updates._calibrate(
                    row, 2, {17: entry}, official, lambda *args: True,
                )
            self.assertEqual(changed, 1)
            result = ET.parse(nfo).getroot()
            self.assertEqual(result.findtext("title"), official[17]["name"])
            self.assertEqual(result.findtext("plot"), official[17]["overview"])
            self.assertIsNone(result.find("qvprovisional"))
            self.assertEqual(entry.read_text(), "https://example.invalid/pending")

    def test_custom_or_unmarked_metadata_is_never_rewritten(self):
        with tempfile.TemporaryDirectory(dir=BOOT.name) as scratch:
            path = Path(scratch) / "episode.nfo"
            path.write_text(
                "<episodedetails><title>我的剪辑</title><season>2</season><episode>17</episode>"
                "<aired>2026-12-15</aired><plot>用户自定义介绍</plot></episodedetails>",
                encoding="utf-8",
            )
            before = path.read_bytes()
            row = {"tmdb_id": 998, "cat": "综艺", "title": "安全样例 (2025)"}
            with patch.object(db, "get_source_audit", return_value=None), \
                 patch.object(db, "find_done_transfer", return_value=None), \
                 patch.object(source_selection, "preference", return_value=None), \
                 patch.object(programme_updates, "_claim") as claim, \
                 patch.object(programme_updates, "_refresh") as refresh, \
                 patch.object(tmdb_populate, "gen_episode_nfo") as generate:
                changed = programme_updates._calibrate(
                    row, 2, {17: path},
                    {17: {"episode_number": 17, "name": "第9期上",
                          "air_date": "2026-12-15", "overview": "official"}},
                    lambda *args: True,
                )
            self.assertEqual(changed, 0)
            self.assertEqual(path.read_bytes(), before)
            claim.assert_not_called()
            refresh.assert_not_called()
            generate.assert_not_called()

    def test_marked_but_custom_metadata_is_never_rewritten(self):
        with tempfile.TemporaryDirectory(dir=BOOT.name) as scratch:
            path = Path(scratch) / "episode.nfo"
            path.write_text(
                "<episodedetails><title>第9期上</title><season>2</season><episode>17</episode>"
                "<aired>2026-12-15</aired><plot>人工补充说明</plot><rating>0</rating>"
                "<lockdata>false</lockdata><qvprovisional>998</qvprovisional></episodedetails>",
                encoding="utf-8",
            )
            before = path.read_bytes()
            row = {"tmdb_id": 998, "cat": "综艺", "title": "安全样例 (2025)"}
            with patch.object(db, "get_source_audit", return_value={
                     "check_status": "verified_programme",
                     "best_share_url": "https://pan.quark.cn/s/fixture",
                 }), patch.object(source_selection, "preference", return_value={
                     "share_url": "https://pan.quark.cn/s/fixture",
                 }), patch.object(programme_updates, "_claim") as claim, \
                 patch.object(programme_updates, "_refresh") as refresh, \
                 patch.object(tmdb_populate, "gen_episode_nfo") as generate:
                changed = programme_updates._calibrate(
                    row, 2, {17: path},
                    {17: {"episode_number": 17, "season_number": 2,
                          "name": "第9期上", "air_date": "2026-12-15",
                          "overview": "official"}},
                    lambda *args: True,
                )
            self.assertEqual(changed, 0)
            self.assertEqual(path.read_bytes(), before)
            claim.assert_not_called()
            refresh.assert_not_called()
            generate.assert_not_called()


class VarietyCategoryTests(unittest.TestCase):
    def item(self, **kwargs):
        return dict({'id': 42, 'media_type': 'tv', 'name': '合成综艺',
                     'first_air_date': '2026-01-01', 'origin_country': ['CN'],
                     'genre_ids': [10764], 'poster_path': '/synthetic.jpg'}, **kwargs)

    def test_reality_and_talk_shows_share_one_series_category(self):
        for country in ('CN', 'KR', 'JP', 'US', 'TW'):
            for genre in (10764, 10767):
                item = self.item(origin_country=[country], genre_ids=[genre])
                self.assertEqual(portal.guess_category(item), '综艺')
        self.assertEqual(portal.guess_category(self.item(genre_ids=None, genres=[{'id': 10764}])), '综艺')
        self.assertEqual(portal.guess_category(self.item(genre_ids=[18])), '国产剧集')
        self.assertEqual(portal.guess_category(self.item(media_type='movie', genre_ids=[35])), '国产电影')
        self.assertEqual(portal.guess_category(self.item(genre_ids=[16, 10764])), '国产动漫')
        self.assertEqual(Work('综艺', '合成综艺', 0, 1).args[-2:], (0, 1))
        self.assertIn('综艺', daily_update_and_prune.TV_CATEGORIES)

    def test_discovery_excludes_other_content_and_daily_drama_categories(self):
        cfg = tmdb_populate.CATEGORIES['综艺']
        self.assertFalse(tmdb_populate.is_blocked(cfg, self.item(), cat='综艺'))
        for genre in (18, 16, 99):
            self.assertTrue(tmdb_populate.is_blocked(cfg, self.item(genre_ids=[genre]), cat='综艺'))
        self.assertTrue(tmdb_populate.is_blocked(cfg, self.item(genre_ids=[16, 10764]), cat='综艺'))

    def test_existing_stable_identity_keeps_legacy_path_and_blocks_duplicates(self):
        with tempfile.TemporaryDirectory(dir=BOOT.name) as root, \
                patch.object(portal, 'CINEMA2', root), patch.object(tmdb_populate, 'CINEMA2', root):
            legacy = Path(root)/'国产剧集'/'合成综艺 (2026)'
            (legacy/'Season 02').mkdir(parents=True)
            (legacy/'Season 02'/'sample.strm').write_text('/pending?synthetic')
            (legacy/'tvshow.nfo').write_text('<tvshow><tmdbid>42</tmdbid></tvshow>')
            result = portal._summary(self.item())
            self.assertEqual(result['cat'], '国产剧集')
            self.assertTrue(result['in_library'])
            self.assertEqual(portal._library_folder('综艺', '合成综艺', '2026', 42), legacy)
            self.assertIn('42', tmdb_populate.legacy_variety_ids())
            new = Path(root)/'综艺'/'另一译名'
            (new/'Season 02').mkdir(parents=True)
            (new/'Season 02'/'sample.strm').write_text('/pending?synthetic')
            (new/'tvshow.nfo').write_text('<tvshow><tmdbid>42</tmdbid></tvshow>')
            with self.assertRaises(ValueError):
                portal._library_folder('综艺', '合成综艺', '2026', 42)

    def test_new_programme_is_placed_in_variety_and_wrong_work_cannot_supply_legacy_path(self):
        with tempfile.TemporaryDirectory(dir=BOOT.name) as root, patch.object(portal, 'CINEMA2', root):
            legacy = Path(root)/'国产剧集'/'合成综艺 (2026)'
            (legacy/'Season 01').mkdir(parents=True)
            (legacy/'Season 01'/'sample.strm').write_text('/pending?synthetic')
            (legacy/'tvshow.nfo').write_text('<tvshow><tmdbid>99</tmdbid></tvshow>')
            result = portal._summary(self.item())
            self.assertEqual(result['cat'], '综艺')
            self.assertFalse(result['in_library'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
