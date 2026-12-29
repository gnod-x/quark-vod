"""Safety and behavior regressions for the evolution transfer/variant/account pipeline."""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

TMP=tempfile.TemporaryDirectory(prefix='vod-transfer-evolution-')
os.environ.update(VOD_BASE_DIR=TMP.name,VOD_DATA_DIR=TMP.name+'/data',
                  VOD_CINEMA2_DIR=TMP.name+'/cinema',AI_PARSE_ENABLED='0',VOD_JELLYFIN_ENABLED='0',
                  SELFHEAL_ENABLED='0')
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from quark_vod.application.playback import coordinator
from quark_vod.application.playback import resolution as playback_resolution
from quark_vod.infrastructure.config import config
sys.path.insert(0, str(Path(__file__).resolve().parent))
import transfer_fixtures as history
from quark_vod.infrastructure.database import db
from quark_vod.engine.transfer import library_context, strm_activation
from quark_vod.integrations.strm import strm_manager
from quark_vod.workers.cleanup import cleanup
from quark_vod.workers.maintenance import selfheal
from quark_vod.domain.identity import Work
from quark_vod.engine.matching.source_identity import WorkContext
from quark_vod.engine.quality.quality import parse_media_tags
from quark_vod.engine.drives.providers.quark_drive import QuarkDrive
from quark_vod.engine.transfer.transfer import TransferService
from quark_vod.domain.transfer_errors import TransferFailed, TransferNotReady, ConfirmedNonVideo
from quark_vod.engine.transfer.transfer_runtime import is_candidate_video
from quark_vod.engine.drives.sessions import DriveSession
from quark_vod.engine.transfer import companions
from quark_vod.engine.transfer.companions import matching_subtitles
from quark_vod.engine.drives.providers.quark_accounts import AccountPool

class Response:
    status=206
    headers={'Content-Type':'application/octet-stream'}
    def __init__(self,data,*,size=1024**3,content_type='application/octet-stream',status=206,content_encoding='identity'):
        self.data=data
        self.status=status
        self.headers={
            'Content-Type':content_type,
            'Content-Range':f'bytes 0-63/{size}',
            'Content-Length':'64',
            'Content-Encoding':content_encoding,
        }
    def read(self,n=-1):return self.data[:n] if n>=0 else self.data
    def __enter__(self):return self
    def __exit__(self,*_):pass

class EvolutionTests(unittest.TestCase):
    def setUp(self):
        self.runtime = self.enterContext(coordinator.Playback())
        db.close()
        config.ensure_dirs()
        db.init_db()
        with db._conn() as con:
            for table in ('transfers','strm_map','source_audits','cleanup_queue','dead_sources','playback_access'):
                con.execute('DELETE FROM '+table)

    def item(self,name,parent='样例 (2026)',fid='v1'):
        return {'file_name':name,'relative_path':parent+'/'+name,'size':2*1024**3,'fid':fid,
                'parent_fid':'folder','share_fid_token':'synthetic'}

    def test_known_archives_docs_audio_installers_never_become_video_by_size(self):
        for extension in ('zip','rar','7z','pdf','apk','exe','mp3','flac','iso','txt'):
            self.assertFalse(is_candidate_video('S01E01.'+extension,80*1024**3),extension)
        for extension in ('mkv1','mp41','mov1','bin','dat',''):
            self.assertTrue(is_candidate_video('S01E01'+('.'+extension if extension else ''),1024**3))
        self.assertFalse(is_candidate_video('small.dat',10))

    def test_activation_repair_never_publishes_a_replacement_or_unconfirmed_intent(self):
        work = Work("剧集", "样例 (2026)", 1, 2, "hdr")
        remote = config.QUARK_VOD_ROOT + "/vod_fixture/episode.mkv"
        failed = {"id": 42, "status": "failed", "remote_path": remote}
        with (
            patch.object(db, "get_transfer", return_value=failed) as lookup,
            patch.object(strm_activation.replacement_journal, "read", return_value={"candidate_id": 42}) as read,
            patch.object(DriveSession, "for_row") as mount,
            patch.object(db.TransferLedger, "repair_activation") as repair,
        ):
            strm_activation._repair_activation(*work.args, remote, work.variant)
            read.assert_called_once_with(work)
            read.reset_mock()
            lookup.return_value = dict(failed, save_task_id="unconfirmed")
            strm_activation._repair_activation(*work.args, remote, work.variant)
            read.assert_not_called()
            mount.assert_not_called()
            repair.assert_not_called()

    def test_exact_identity_allows_episode_titles_audio_and_subtitle_groups(self):
        tr=TransferService(QuarkDrive())
        for suffix in ('风起澹州','粤语.双语.简繁.特效字幕','-桜都字幕组','-弯弯字幕组'):
            item=self.item('样例.S01E01.'+suffix+'.mkv')
            self.assertIsNotNone(tr.select_share_video([item],'样例 (2026)',1,1,
                episode_title='风起澹州' if suffix == '风起澹州' else ''),suffix)
        self.assertIsNone(tr.select_share_video([self.item('其他作品.S01E01.风起澹州.mkv')],'样例 (2026)',1,1))
        self.assertIsNone(tr.select_share_video([self.item('样例.S01E01.幕后花絮.mkv')],'样例 (2026)',1,1))

    def test_parts_and_tv_remasters_are_supported_but_explicit_parts_conflict(self):
        tr=TransferService(QuarkDrive())
        for label in ('Part1','Part2','Remastered','Remaster'):
            self.assertIsNotNone(tr.select_share_video([self.item('样例.S01E01.'+label+'.mkv')],'样例 (2026)',1,1))
        item=self.item('样例.Part2.S01E01.2160p.mkv','样例 Part1 (2026)')
        self.assertIsNone(tr.select_share_video([item],'样例 Part1 (2026)',1,1))

    def test_s00_specials_have_tv_identity_and_exact_episode(self):
        work=Work('日本动漫','样例 (2026)',0,1)
        self.assertEqual(work.args,('日本动漫','样例 (2026)',0,1))
        with self.assertRaises(ValueError):Work('电影','样例',0,1)
        item=self.item('样例.S00E01.SP.2160p.mkv','样例 (2026)/Season 00')
        self.assertIsNotNone(TransferService(QuarkDrive()).select_share_video([item],work.title,0,1))
        self.assertIsNone(TransferService(QuarkDrive()).select_share_video([item],work.title,0,2))

    def test_air_date_does_not_fragment_into_fake_episode(self):
        tr=TransferService(QuarkDrive())
        self.assertIsNone(tr.extract_episode_num('综艺.20261120.2160p.mkv'))
        item=self.item('样例.20261120.2160p.mkv')
        self.assertIsNone(tr.select_share_video([item],'样例 (2026)',1,12))
        self.assertIsNotNone(tr.select_share_video([item],'样例 (2026)',1,12,aired='20261120'))

    def test_absolute_numbering_requires_offset_and_explicit_matching_package(self):
        tr=TransferService(QuarkDrive())
        item=self.item('E13.mkv','样例 (2026) 第二季')
        self.assertIsNone(tr.select_share_video([item],'样例 (2026)',2,1))
        self.assertIsNotNone(tr.select_share_video([item],'样例 (2026)',2,1,episode_offset=12))
        self.assertIsNone(tr.select_share_video([self.item('E13.mkv','其他作品 第二季')],'样例 (2026)',2,1,episode_offset=12))
        self.assertIsNone(tr.select_share_video([self.item('E13.mkv','样例 (2026) 第三季')],'样例 (2026)',2,1,episode_offset=12))

    def test_quality_v2_resolution_dv_compatibility_and_oversized_penalty(self):
        tags=lambda name,size=2*1024**3:parse_media_tags(name,size,'tv')
        self.assertGreater(tags('1080p')['score'],tags('720p')['score'])
        self.assertGreater(tags('720p')['score'],tags('480p')['score'])
        self.assertGreater(tags('2160p HDR10')['score'],tags('2160p DV')['score'])
        self.assertTrue(tags('2160p DV')['dv_requires_support'])
        self.assertFalse(tags('2160p DV HDR10')['dv_requires_support'])
        self.assertLess(tags('2160p REMUX',80*1024**3)['score'],tags('2160p',2*1024**3)['score'])
        self.assertLess(tags('384×2160')['resolution'],2160)
        self.assertIn('特效字幕',tags('2160p 国粤双语 特效字幕')['badges'])
        self.assertFalse(tags('2160p')['verified'])

    def test_variant_selection_cannot_return_wrong_audio_or_hdr(self):
        tr=TransferService(QuarkDrive())
        files=[self.item('样例.S01E01.2160p.HDR10.mkv',fid='hdr'),
               self.item('样例.S01E01.1080p.国语.SDR.mkv',fid='dub')]
        self.assertEqual(tr.select_share_video(files,'样例 (2026)',1,1,variant='dubbed')['share']['fid'],'dub')
        self.assertEqual(tr.select_share_video(files,'样例 (2026)',1,1,variant='hdr')['share']['fid'],'hdr')
        self.assertIsNone(tr.select_share_video(files,'样例 (2026)',1,1,selected_fid='outside'))
        self.assertIsNone(tr.select_share_video(files,'样例 (2026)',1,1,variant='hdr',selected_fid='dub'))

    def test_movie_trailer_directory_is_not_selected_as_feature(self):
        tr = TransferService(QuarkDrive())
        files = [
            {**self.item('样例.2020.1080p.mkv', parent='样例 (2020)', fid='feature'),
             'size': 3 * 1024**3, 'duration': 7200},
            {**self.item('样例.2020.2160p-Trailer.mkv', parent='样例 (2020)/预告片', fid='trailer'),
             'size': 650 * 1024**2, 'duration': 115},
            {**self.item('样例.2020.官方预告.2160p.mkv', parent='样例 (2020)', fid='cn-trailer'),
             'size': 700 * 1024**2, 'duration': 120},
            {**self.item('样例.2020.Trailer1.2160p.mkv', parent='样例 (2020)', fid='num-trailer'),
             'size': 680 * 1024**2, 'duration': 110},
        ]
        selected = tr.select_share_video(
            files, '样例 (2020)', 0, 0,
            work_context=WorkContext('样例 (2020)', media_type='movie'))
        self.assertEqual(selected['share']['fid'], 'feature')

    def test_movie_title_containing_trailer_or_teaser_is_not_rejected(self):
        tr = TransferService(QuarkDrive())
        for title, fname in (
            ('Trailer Park Boys (2006)', 'Trailer.Park.Boys.2006.1080p.mkv'),
            ('The Teaser (2020)', 'The.Teaser.2020.1080p.mkv'),
            ('预告犯 (2015)', '预告犯.2015.1080p.mkv'),
        ):
            files = [{**self.item(fname, parent=title, fid='main'),
                      'size': 2 * 1024**3, 'duration': 6000}]
            selected = tr.select_share_video(
                files, title, 0, 0, work_context=WorkContext(title, media_type='movie'))
            self.assertIsNotNone(selected, title)
            self.assertEqual(selected['share']['fid'], 'main')

    def test_unavailable_cleanup_rows_back_off_and_release_next_due_slot(self):
        ids = []
        for episode in range(1, 102):
            title = f'清理队列样例{episode:03d} (2026)'
            remote = f'{config.QUARK_VOD_ROOT}/queue/{episode:03d}.mkv'
            ids.append(history.saved('剧集', title, 1, 1, remote, 1024, db.now() - 1))
        with db._conn() as con:
            con.execute('UPDATE cleanup_queue SET due_at=?', (db.now() - 1,))
        with patch.object(cleanup, 'OpenListClient', return_value=Mock()), \
                patch.object(cleanup, 'get_protected_titles', return_value=set()), \
                patch.object(cleanup.DriveSession, 'for_row', side_effect=RuntimeError('synthetic drive unavailable')):
            result = cleanup.run_cleanup.__wrapped__(dry_run=False, verbose=False)
        self.assertEqual(result[2], 100)
        remaining = db.transfers().due(limit=200)
        self.assertEqual([row['transfer_id'] for row in remaining], [ids[-1]])

    def test_retired_cleanup_rows_do_not_starve_due_queue(self):
        ids = []
        for episode in range(1, 102):
            title = f'清理队列退休样例{episode:03d} (2026)'
            remote = f'{config.QUARK_VOD_ROOT}/retired/{episode:03d}.mkv'
            ids.append(history.saved('剧集', title, 1, 1, remote, 1024, db.now() - 1))
        with db._conn() as con:
            con.execute('UPDATE cleanup_queue SET due_at=?', (db.now() - 1,))
            con.executemany("UPDATE transfers SET status='failed' WHERE id=?", [(tid,) for tid in ids[:100]])
        with patch.object(cleanup, 'OpenListClient', return_value=Mock()), \
                patch.object(cleanup, 'get_protected_titles', return_value=set()):
            result = cleanup.run_cleanup.__wrapped__(dry_run=False, verbose=False)
        self.assertEqual(result[2], 100)
        remaining = db.transfers().due(limit=200)
        self.assertEqual([row['transfer_id'] for row in remaining], [ids[-1]])

    def test_share_tree_prunes_other_seasons_and_lru_reuses_complete_snapshot(self):
        tr=TransferService(QuarkDrive())
        tr.drive.get_cookie=Mock(return_value='')
        tr.drive.list_share_children=Mock(return_value=[self.item('样例.S01E01.mkv'),dict(self.item('样例.S01E01.chs.ass'),size=1024)])
        roots=[{'dir':True,'fid':'s1','file_name':'Season 01'},
               {'dir':True,'fid':'s2','file_name':'Season 02'},
               {'dir':True,'fid':'ex','file_name':'Extras'}]
        one=tr.share_files('synthetic','id',roots,season=1)
        self.assertEqual(len(one),2)
        tr.drive.list_share_children.assert_called_once_with('synthetic','id','s1')
        two=tr.share_files('synthetic2','id',roots,season=1)
        self.assertEqual(one,two)
        self.assertEqual(tr.drive.list_share_children.call_count,1)

    def test_bad_magic_is_terminal_but_network_failure_retains_intent(self):
        tr=TransferService(QuarkDrive(Mock()))
        tr.drive.ol.direct_url.return_value='http://fixture.invalid/d/file'
        file={'fid':'f','name':'masked.dat','size':1024**3}
        with patch('quark_vod.infrastructure.http.download_http.urlopen',return_value=Response(b'%PDF-1.7'+b'0'*56)):
            with self.assertRaises(ConfirmedNonVideo):tr.sniff_and_fix_file(file,config.QUARK_VOD_ROOT+'/vod_test')
        for response in (
            Response(b'<!doctype html>'+b' '*49,content_type='text/html'),
            Response(b'{"error":"temporary"}'+b' '*43,content_type='application/json'),
            Response(b'%PDF-1.7'+b'0'*56,status=200),
            Response(b'%PDF-1.7'+b'0'*56,size=file['size']+1),
            Response(b'%PDF-1.7'+b'0'*57),
            Response(b'OggS'+b'0'*60,content_type='video/ogg'),
            Response(b'ID3'+b'0'*61),
            Response(b'%PDF-1.7'+b'0'*56,content_encoding='gzip'),
        ):
            with patch('quark_vod.infrastructure.http.download_http.urlopen',return_value=response):
                self.assertIsNone(tr.sniff_and_fix_file(file,config.QUARK_VOD_ROOT+'/vod_test'))
        with patch('quark_vod.infrastructure.http.download_http.urlopen',side_effect=OSError()):
            self.assertIsNone(tr.sniff_and_fix_file(file,config.QUARK_VOD_ROOT+'/vod_test'))
        with patch('quark_vod.infrastructure.http.download_http.urlopen',return_value=Response(b'\x89PNG\r\n\x1a\n\x1aE\xdf\xa3'+b'0'*52)),patch.object(tr.drive, 'rename_file',return_value=True):
            self.assertTrue(tr.sniff_and_fix_file(file,config.QUARK_VOD_ROOT+'/vod_test')['name'].endswith('.mkv'))

    def test_confirmed_nonvideo_only_clears_after_exact_slot_deletion(self):
        work=Work('电影','样例 (2026)')
        slot=config.QUARK_VOD_ROOT+'/vod_test'
        tid=history.seed(*work.args,status='saving',share_url='https://pan.quark.cn/s/fixture',
                               save_started_at=db.now(),save_target=slot+'/masked.dat',save_file_fid='f',file_size=1024**3)
        item={'fid':'f','name':'masked.dat','size':1024**3,'is_dir':False}
        tr=TransferService(QuarkDrive(Mock()))
        from quark_vod.engine.drives import drive_owners
        self.enterContext(patch.object(config, 'get_quark_cookie', return_value='__uid=fixture'))
        drive_owners.bind(tid, tr)
        tr.drive.folder_id=Mock(return_value='folder')
        tr.drive.list_folder=Mock(return_value=[item])
        tr.delete_remote=Mock(side_effect=TransferFailed('unconfirmed deletion'))
        with self.assertRaises(TransferFailed):
            tr._discard_confirmed_nonvideo(work,dict(db.get_transfer_by_id(tid)),item,slot)
        self.assertIsNotNone(db.get_transfer_by_id(tid)['save_started_at'])
        tr.delete_remote=Mock(return_value=True)
        tr._discard_confirmed_nonvideo(work,dict(db.get_transfer_by_id(tid)),item,slot)
        row=db.get_transfer_by_id(tid)
        self.assertIsNone(row['save_started_at'])
        self.assertTrue(db.is_dead_source('https://pan.quark.cn/s/fixture'))
        tr.delete_remote.assert_called_once_with(slot + '/masked.dat')

    def test_http_200_error_page_never_deletes_or_clears_save_intent(self):
        work = Work('电影', 'Synthetic (2026)')
        slot = config.QUARK_VOD_ROOT + '/vod_http_error'
        item = {'fid': 'synthetic-error-file', 'name': 'Synthetic.dat',
                'size': 1024**3, 'is_dir': False}
        transfer_id = history.seed(
            *work.args, status='saving', share_url='https://pan.quark.cn/s/http-error-fixture',
            save_started_at=db.now(), save_target=slot + '/' + item['name'],
            save_file_fid=item['fid'], file_size=item['size'],
        )
        storage = Mock()
        storage.direct_url.return_value = 'https://media.fixture.invalid/d/Synthetic.dat'
        tr = TransferService(QuarkDrive(storage))
        tr.drive.folder_id = Mock(return_value='synthetic-slot')
        tr.drive.list_folder = Mock(return_value=[item])
        error_page = Response(
            b'<!doctype html><html><body>Temporarily unavailable</body></html>',
            size=item['size'], content_type='text/html', status=200,
        )
        with patch('quark_vod.infrastructure.http.download_http.urlopen', return_value=error_page):
            with self.assertRaises(TransferNotReady):
                tr._resume_save(work, dict(db.get_transfer_by_id(transfer_id)))

        row = db.get_transfer_by_id(transfer_id)
        self.assertEqual(row['status'], 'saving')
        self.assertIsNotNone(row['save_started_at'])
        self.assertFalse(db.is_dead_source('https://pan.quark.cn/s/http-error-fixture'))
        storage.remove.assert_not_called()

    def test_selfheal_reuses_fid_from_parent_listing(self):
        root=config.QUARK_VOD_ROOT
        tr=TransferService(QuarkDrive())
        tr.drive.folder_id=Mock(return_value='folder')
        tr.drive.list_folder=Mock(return_value=[{'name':'episode.mkv','fid':'f','is_dir':False}])
        result=selfheal._remote_exists_batch(tr,[root+'/vod_test/episode.mkv',root+'/vod_test/missing.mkv'])
        self.assertTrue(result[root+'/vod_test/episode.mkv'])
        self.assertFalse(result[root+'/vod_test/missing.mkv'])
        tr.drive.folder_id.assert_called_once_with(root+'/vod_test')
        tr.drive.list_folder.assert_called_once_with('folder')

    def test_readiness_head_is_reused_for_obfuscation(self):
        url='http://fixture.invalid/d/probe'
        self.runtime.backend.probes.clear()
        with patch.object(self.runtime.backend,'get_openlist',return_value=None),patch('quark_vod.infrastructure.http.download_http.urlopen',return_value=Response(b'\x89PNG\r\n\x1a\n\x1aE\xdf\xa3'+b'0'*52)) as fetch:
            self.assertTrue(self.runtime.backend.wait_direct_url_ready(url,max_wait=1))
            self.assertEqual(self.runtime.backend.probes.detect_stream_obfuscation(url),(True,8,'matroska'))
        self.assertEqual(fetch.call_count,1)

    def test_scout_rotation_and_rolling_main_cookie_stays_in_memory_by_default(self):
        with patch.object(config,'QUARK_SCOUT_COOKIES',('scout=a','scout=b')),patch.object(config,'QUARK_COOKIE_STATE_FILE',''):
            pool=AccountPool()
            self.assertEqual(pool.scout('main=x'),'scout=a')
            self.assertEqual(pool.scout('main=x'),'scout=b')
            self.assertEqual(pool.scout('main=x'),'scout=a')
            pool.remember_token('main-token','main=x')
            updated=pool.rolling('main=x',['__puus=rotated; Path=/; HttpOnly'],'main=x')
            self.assertIn('__puus=rotated',updated)
            self.assertEqual(pool.main('main=x'),updated)
            self.assertEqual(pool.token_cookie('main-token','fallback'),updated)
            self.assertEqual(pool.scout('main=x'),'scout=b')

    def test_main_revalidates_account_bound_save_token_after_scout_selection(self):
        from quark_vod.engine.drives.providers.quark_drive import QUARK_SHARE_SAVE
        tr=TransferService(QuarkDrive(Mock()))
        tr.drive.ensure_ready=Mock()
        tr.drive.ensure_root=Mock()
        tr.drive.ol.mkdir.return_value = True
        tr.drive.folder_id=Mock(return_value='slot')
        scout=self.item('样例.S01E01.mkv')
        main=dict(scout,share_fid_token='main-file-token')
        tr.drive.resolve_share=Mock(side_effect=[('scout-token','share',[scout]),('main-token','share',[main])])
        tr.share_files=Mock(return_value=[scout])
        tr.drive.list_share_children=Mock(return_value=[main])
        saved = [{'name': scout['file_name'], 'fid': 'saved', 'size': scout['size'], 'is_dir': False}]
        tr.drive.list_folder = Mock(side_effect=[[], [], saved, saved])
        tr.drive.check_capacity=Mock(return_value=(True,10**12))
        captured=[]
        def request(url,**kwargs):
            if url==QUARK_SHARE_SAVE:captured.append(kwargs['payload'])
            return {'code':0,'data':{}}
        tr.drive._request=Mock(side_effect=request)
        with patch.object(config,'QUARK_SCOUT_COOKIES',('scout=a',)):
            tr._do_transfer('剧集','样例 (2026)',1,1,'https://pan.quark.cn/s/fixture')
        self.assertEqual(captured[0]['stoken'],'main-token')
        self.assertEqual(captured[0]['fid_token_list'],['main-file-token'])
        self.assertEqual(tr.drive.resolve_share.call_args.kwargs,{'account':'main'})

    def test_trusted_share_title_reaches_save_time_identity_selection(self):
        tr = TransferService(QuarkDrive(Mock()))
        row = self.item('E01.mkv', parent='S01')
        context = WorkContext('样例 (2026)', 1, 1)
        tr.drive.ensure_ready = Mock()
        tr.drive.resolve_share = Mock(return_value=('fixture-session', 'fixture-share', [row]))
        tr.share_files = Mock(return_value=[row])
        tr.drive.prepare_save = Mock(return_value=('fixture-session', 'fixture-share', row))
        with patch.object(strm_manager, 'library_search_identity', return_value=(context.title, ())), \
                patch.object(library_context, 'library_work_context', return_value=context), \
                patch.object(library_context, 'episode_metadata', return_value={}), \
                patch.object(library_context, 'episode_context', return_value=(0, '')), \
                patch('quark_vod.engine.transfer.transfer.SaveConfirmation.confirm', return_value=(99, '/fixture/E01.mkv')), \
                patch('quark_vod.engine.transfer.companions.queue_companions'):
            result = tr.transfer('剧集', context.title, 1, 1, 'https://pan.quark.cn/s/fixture',
                                 share_title='【4K】样例 (2026)【完结】')
        self.assertEqual(result, (99, '/fixture/E01.mkv'))
        self.assertEqual(tr.drive.prepare_save.call_args.args[-1]['fid'], row['fid'])

    def test_inspection_with_share_title_still_rejects_unknown_parent_and_wrong_year(self):
        tr = TransferService(QuarkDrive(Mock()))
        tr.drive.resolve_share = Mock(return_value=('fixture-session', 'fixture-share', []))
        for parent, label, matched in (
            ('S01', '样例 (2026)', True),
            ('其他作品/S01', '样例 (2026)', False),
            ('S01', '样例 (2024)', False),
        ):
            tr.share_files = Mock(return_value=[self.item('E01.mkv', parent=parent)])
            with self.subTest(parent=parent, label=label):
                result = tr.inspect_share_video('https://pan.quark.cn/s/fixture', '样例 (2026)', 1, 1,
                                               share_title=label)
                self.assertEqual(result is not None, matched)

    def test_official_11001_rejection_clears_unaccepted_save_intent(self):
        from quark_vod.engine.drives.providers.quark_official import OfficialQuarkError
        tr=TransferService(QuarkDrive(Mock()))
        tr.drive.ensure_ready=Mock()
        tr.drive.ensure_root=Mock()
        tr.drive.ol.mkdir.return_value = True
        tr.drive.folder_id=Mock(return_value='slot')
        item=self.item('样例.S01E01.mkv')
        tr.drive.resolve_share=Mock(return_value=('share-token','pwd',[item]))
        tr.share_files=Mock(return_value=[item])
        tr.drive.list_share_children = Mock(return_value=[item])
        tr.drive.list_folder=Mock(return_value=[])
        tr.drive.check_capacity=Mock(return_value=(True,10**12))
        api=Mock()
        api.save_as.side_effect=OfficialQuarkError('expired',uncertain=False,code=11001)
        tr.drive._official_writer=Mock(return_value=api)
        with self.assertRaises(TransferFailed):
            tr._do_transfer('剧集','样例 (2026)',1,1,'https://pan.quark.cn/s/fixture')
        api.save_as.assert_called_once()
        row=db.get_transfer('剧集','样例 (2026)',1,1)
        self.assertIsNone(row['save_started_at'])
        self.assertIsNone(row['save_target'])
        self.assertIsNone(row['save_task_id'])

    def test_subtitles_are_same_episode_and_same_enumerated_directory_only(self):
        tr=TransferService(QuarkDrive())
        selected=self.item('样例.S01E01.mkv')
        good=dict(self.item('样例.S01E01.chs.ass'),size=2048)
        bad=dict(self.item('样例.S01E02.chs.ass'),size=2048)
        outside=dict(good,relative_path='其他作品/'+good['file_name'])
        self.assertEqual(matching_subtitles(tr,[good,bad,outside],selected,1,1),[good])



    def test_top_three_previews_overlap_and_choose_actual_file_quality(self):
        from quark_vod.engine.search import search
        work=Work('电影','并发样例 (2026)')
        candidates=[search.SearchResult(engine='fixture',source='fixture',name=work.title,year='2026',
                       poster='',episodes=[],share_url='https://pan.quark.cn/s/'+str(i),pan_type='quark') for i in range(3)]
        barrier=threading.Barrier(3)
        tr = Mock(spec=TransferService, drive=Mock(), drive_id="quark", is_ready=Mock(return_value=True))
        def preview(url,*args,**kwargs):
            barrier.wait(timeout=2)
            index=int(url.rsplit('/',1)[1])
            return {'name':('2160p' if index==2 else '720p')+'.mkv','size':2*1024**3,'media_type':'movie'}
        def profile(service, url, **kwargs):
            self.assertIs(service, tr)
            return {"matched_files": [preview(url, **kwargs)]}
        tr.transfer.return_value=(123,config.QUARK_VOD_ROOT+'/vod_preview/file.mkv')
        with patch.object(playback_resolution.share_profile, 'inspect_share_profile', side_effect=profile) as inspect, \
             patch.object(playback_resolution.share_profile, 'summarize_profile', side_effect=lambda value, **kwargs: value), \
             patch.object(self.runtime.backend,'get_transfer',return_value=tr),patch.object(self.runtime,'finish',return_value='ready'),patch.object(
                strm_manager,'library_search_identity',return_value=(work.title,[])),patch.object(
                search,'search_report',return_value={'results':candidates,'partial':False}),patch(
                "quark_vod.engine.search.ranking.rank_candidates",return_value=candidates):
            self.assertEqual(playback_resolution.resolve_once(self.runtime._plan(), work),'ready')
        self.assertEqual(inspect.call_count, 3)
        self.assertEqual({call.args[1] for call in inspect.call_args_list}, {c.share_url for c in candidates})
        self.assertEqual(tr.transfer.call_args.args[-1],candidates[2].share_url)

    def test_subtitle_recovery_cannot_rewind_another_writers_submission(self):
        from contextlib import contextmanager
        from quark_vod.application.playback import subtitles

        work = Work('剧集', '并发字幕 (2026)', 1, 1)
        slot = config.QUARK_VOD_ROOT + '/vod_race'
        tid = history.saved(*work.args, slot + '/video.mkv', 1024, db.now() + 86400)
        tr = TransferService(QuarkDrive(Mock()))
        self.enterContext(patch.object(DriveSession, "_create", return_value=tr))
        source = dict(self.item('并发字幕.S01E01.chs.ass', fid='sub-race'), size=1024)
        video = self.item('并发字幕.S01E01.mkv')
        companions.queue_companions(tr, work, tid, [source], video, 'https://pan.quark.cn/s/race', slot)
        journal = Path(config.DATA_DIR) / 'subtitle_intents' / f'{tid}-sub-race.json'
        self.addCleanup(journal.unlink, missing_ok=True)
        tr.drive.folder_id = Mock(return_value='folder')
        tr.drive.list_folder = Mock(return_value=[])
        resolve = tr.drive.resolve_share = Mock(return_value=('token', 'share', []))
        tr.drive.list_share_children = Mock(return_value=[source])
        submit = tr.drive.submit_save = Mock(side_effect=TimeoutError())
        acquire = subtitles.file_lock

        @contextmanager
        def interleaved(name, **kwargs):
            # A peer lost its reply between directory enumeration and our lock.
            if kwargs['timeout'] == 0:
                with acquire(name):
                    row = json.loads(journal.read_text())
                    row.update(phase='submitting', name=source['file_name'])
                    journal.write_text(json.dumps(row))
            with acquire(name, **kwargs):
                yield

        with patch.object(subtitles, 'file_lock', interleaved):
            self.assertEqual(subtitles.recover_pending(lambda: tr.ol), 1)
        self.assertEqual(submit.call_count, 0)
        resolve.assert_not_called()
        self.assertEqual(json.loads(journal.read_text())['phase'], 'submitting')

    def test_durable_subtitle_recovery_never_reposts_an_unknown_submission(self):
        from quark_vod.application.playback import subtitles
        work=Work('剧集','字幕片 (2026)',1,1)
        slot=config.QUARK_VOD_ROOT+'/vod_subtitle'
        tid=history.saved(*work.args,slot+'/video.mkv',1024,db.now()+86400)
        tr=TransferService(QuarkDrive(Mock()))
        self.enterContext(patch.object(DriveSession, "_create", return_value=tr))
        source=dict(self.item('字幕片.S01E01.chs.ass',parent='字幕片 (2026)',fid='sub-recovery'),size=1024)
        selected=self.item('字幕片.S01E01.mkv',parent='字幕片 (2026)')
        companions.queue_companions(tr,work,tid,[source],selected,'https://pan.quark.cn/s/fixture',slot)
        journal=Path(config.DATA_DIR)/'subtitle_intents'/f'{tid}-sub-recovery.json'
        self.assertNotIn('share_fid_token',journal.read_text())
        tr.drive.folder_id=Mock(return_value='folder')
        listing = Mock(return_value=[])
        tr.drive.list_folder = listing
        tr.drive.resolve_share=Mock(return_value=('token','share',[]))
        tr.drive.list_share_children=Mock(return_value=[source])
        tr.drive._request=Mock(side_effect=TimeoutError())
        self.assertEqual(subtitles.recover_pending(lambda: tr.ol),1)
        self.assertEqual(tr.drive._request.call_count,1)
        state=json.loads(journal.read_text())
        self.assertEqual(state['phase'],'submitting')
        state['retry_after']=0
        journal.write_text(json.dumps(state))
        self.assertEqual(subtitles.recover_pending(lambda: tr.ol),1)
        self.assertEqual(tr.drive._request.call_count,1)
        state=json.loads(journal.read_text());state['retry_after']=0
        journal.write_text(json.dumps(state))
        listing.return_value=[{'fid':'saved','name':source['file_name'],'size':1024,'is_dir':False}]
        self.assertEqual(subtitles.recover_pending(lambda: tr.ol),1)
        self.assertFalse(journal.exists())
        self.assertEqual(tr.drive._request.call_count,1)

    def test_same_tv_episode_versions_keep_transfer_and_strm_state_independent(self):
        work=Work('欧美剧集','独立版本剧 (2026)',1,1)
        default=Path(strm_manager.strm_path_for(*work.args))
        default.parent.mkdir(parents=True,exist_ok=True)
        default.write_text(strm_manager.pending_prefix()+'?cat=欧美剧集&t=独立版本剧+(2026)&s=1&e=1')
        db.save_strm_map(*work.args,str(default))
        paths={'':default,**{variant:Path(strm_manager.ensure_variant(*work.args,variant))
                             for variant in ('hdr','dubbed')}}
        remotes={variant:config.QUARK_VOD_ROOT+'/vod_episode_'+(variant or 'default')+'/episode.mkv'
                 for variant in paths}
        ids={'hdr':history.saved(*work.args,remotes['hdr'],1024,db.now()+86400,variant='hdr')}
        # The default or dubbed request must never adopt another version's done row.
        self.assertEqual(db.find_done_transfer(*work.args,variant='hdr')['id'],ids['hdr'])
        self.assertIsNone(db.find_done_transfer(*work.args))
        self.assertIsNone(db.find_done_transfer(*work.args,variant='dubbed'))
        self.assertIsNone(db.get_transfer(*work.args))
        for variant in ('','dubbed'):
            ids[variant]=history.saved(*work.args,remotes[variant],2048,db.now()+86400,
                                              variant=variant)
        self.assertEqual(len(set(ids.values())),3)
        db.close()
        for variant in paths:
            with self.subTest(variant=variant):
                self.assertEqual(db.get_transfer(*work.args,variant=variant)['id'],ids[variant])
                self.assertEqual(db.find_done_transfer(*work.args,variant=variant)['remote_path'],remotes[variant])
                self.assertEqual(db.get_strm_path(*work.args,variant=variant),str(paths[variant]))
                self.assertIsNone(db.find_done_transfer(work.cat,work.title,1,2,variant=variant))
        with patch.object(strm_manager,'trigger_jellyfin_refresh_item'):
            for variant in ('','dubbed'):
                strm_activation.activate(*work.args,config.OPENLIST_PUBLIC+'/d'+config.play_path(remotes[variant]),
                                      variant=variant)
        untouched_text={variant:paths[variant].read_text() for variant in ('','dubbed')}
        untouched_rows={variant:dict(db.get_transfer_by_id(ids[variant])) for variant in ('','dubbed')}
        # Activation repairs only this exact episode/version, even with siblings present.
        history.seed(*work.args,variant='hdr',status='failed',error='activation retry')
        with patch.object(strm_manager,'trigger_jellyfin_refresh_item'):
            strm_activation.activate(*work.args,config.OPENLIST_PUBLIC+'/d'+config.play_path(remotes['hdr']),
                                  variant='hdr')
        self.assertEqual(db.get_transfer_by_id(ids['hdr'])['status'],'done')
        self.assertIn('variant=hdr',paths['hdr'].read_text())
        self.assertTrue(cleanup._restore_all(dict(db.get_transfer_by_id(ids['hdr'])),verbose=False))
        self.assertTrue(strm_manager.is_pending(paths['hdr'].read_text().strip()))
        for variant in ('','dubbed'):
            with self.subTest(untouched_variant=variant):
                self.assertEqual(paths[variant].read_text(),untouched_text[variant])
                self.assertEqual(dict(db.get_transfer_by_id(ids[variant])),untouched_rows[variant])
                self.assertEqual(db.get_strm_path(*work.args,variant=variant),str(paths[variant]))

    def test_multi_versions_activate_and_cleanup_independently(self):
        work=Work('电影','版本片 (2026)')
        base=Path(config.CINEMA2_DIR)/work.cat/work.title
        base.mkdir(parents=True,exist_ok=True)
        default=base/(work.title+'.strm')
        default.write_text(strm_manager.pending_prefix()+'?cat=电影&t=版本片+(2026)')
        db.save_strm_map(*work.args,str(default))
        hdr=Path(strm_manager.ensure_variant(*work.args,'hdr'))
        dubbed=Path(strm_manager.ensure_variant(*work.args,'dubbed'))
        sdr=Path(strm_manager.ensure_variant(*work.args,'sdr'))
        self.assertIn(' - 4K HDR 原声.strm',str(hdr))
        default_before=default.read_text()
        dubbed_before=dubbed.read_text()
        remote=config.QUARK_VOD_ROOT+'/vod_hdr/file.mkv'
        tid=history.seed(*work.args,variant='hdr',status='done',remote_path=remote)
        default_tid=history.seed(*work.args,status='failed',remote_path=remote)
        dubbed_tid=history.seed(*work.args,variant='dubbed',status='failed',remote_path=remote)
        with patch.object(strm_manager,'trigger_jellyfin_refresh_item'):
            strm_activation.activate(*work.args,config.OPENLIST_PUBLIC+'/d'+config.play_path(remote),variant='hdr')
        self.assertIn('variant=hdr',hdr.read_text())
        self.assertNotIn('web=', hdr.read_text())
        self.assertEqual(db.get_transfer_by_id(default_tid)['status'],'failed')
        self.assertEqual(db.get_transfer_by_id(dubbed_tid)['status'],'failed')
        self.assertEqual(default.read_text(),default_before)
        self.assertEqual(dubbed.read_text(),dubbed_before)
        self.assertTrue(cleanup._restore_all(dict(db.get_transfer_by_id(tid)),verbose=False))
        self.assertIn('variant=hdr',hdr.read_text())
        self.assertTrue(strm_manager.is_pending(hdr.read_text().strip()))
        self.assertEqual(default.read_text(),default_before)
        self.assertEqual(dubbed.read_text(),dubbed_before)
        self.assertEqual(strm_manager.scan_and_register(),4)
        self.assertEqual(db.get_strm_path(*work.args,variant='sdr'),str(sdr))
        self.assertEqual(db.get_strm_path(*work.args,variant='hdr'),str(hdr))

def tearDownModule():
    db.close()
    TMP.cleanup()

if __name__=='__main__':unittest.main(verbosity=2)
