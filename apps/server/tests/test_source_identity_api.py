"""Frozen self-service identity flows exercise the real API and selector together."""
import copy
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
BOOT = tempfile.TemporaryDirectory(prefix='source-api-')
os.environ.update(VOD_BASE_DIR=BOOT.name, VOD_DATA_DIR=BOOT.name+'/data', AI_PARSE_ENABLED='0',
                  QUARK_COOKIE='synthetic-account', VOD_JELLYFIN_ENABLED='0')
sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'src'))
from fastapi import FastAPI
from fastapi.testclient import TestClient
from quark_vod.api.admin import cinema_api
from quark_vod.infrastructure.config import config
from quark_vod.engine.quality import share_profile
from quark_vod.engine.matching import source_bindings, source_identity
from quark_vod.application.cinema import sources as portal, state
from quark_vod.engine.drives.providers.quark_drive import QuarkDrive
from quark_vod.engine.transfer.transfer import TransferService


class SourceIdentityApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=BOOT.name)
        self.addCleanup(self.temp.cleanup)
        self.stack = self.enterContext(__import__('contextlib').ExitStack())
        self.stack.enter_context(patch.object(config, 'DATA_DIR', self.temp.name))
        self.stack.enter_context(patch('urllib.request.urlopen', side_effect=AssertionError('network forbidden')))
        self.profile = share_profile._empty('ok')
        self.profile['files'] = [share_profile._clean_file({
            'file_name': f'E{ep:02}.mp4', 'relative_path': f'未知分享/E{ep:02}.mp4',
            'size': 1024**3, 'fid': str(ep), 'parent_fid': 'synthetic'}) for ep in (1, 2)]
        self.profile['dirs'] = ['未知分享']
        self.stack.enter_context(patch.object(share_profile, 'get_cached_profile', side_effect=lambda *a: copy.deepcopy(self.profile)))
        self.inspect = self.stack.enter_context(patch.object(share_profile, 'inspect_share_profile', side_effect=lambda *a, **kw: copy.deepcopy(self.profile)))
        self.selected = {'work': {'folder': '合成剧 (2026)', 'season': 1, 'episode': 1, 'variant': '',
            'item': {'id': 42, 'title': '合成剧', 'original_title': '合成剧', 'year': '2026', 'media_type': 'tv'},
            'detail': {}, 'episode_data': {'name': '第一集', 'air_date': '2026-01-01'}},
            'candidate': SimpleNamespace(share_url='https://pan.quark.cn/s/synthetic', name='合成剧全集')}
        self.token = 'a'*24
        portal._candidates.clear()
        state._identity_options.clear()
        state._identity_previews.clear()
        state._identity_tasks.clear()
        portal._details.clear()
        portal._remember(portal._details, ('tv', 42, 1), {'episodes': [
            {'episode_number': ep, 'name': name, 'air_date': f'2026-01-0{ep}'}
            for ep, name in ((1, '第一集'), (2, '第二集'))]})
        portal._remember(portal._candidates, self.token, self.selected)
        app = FastAPI()
        app.include_router(cinema_api.create_router(lambda: None))
        self.client = self.enterContext(TestClient(app))

    def post(self, operation, token):
        return self.client.post('/api/admin/cinema/'+operation, json={'token': token})

    def preview(self):
        response = self.post('files', self.token)
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result['state'], 'needs_resolution')
        self.assertTrue(result['identity_options'])
        option = result['identity_options'][0]
        response = self.post('identity-preview', option['token'])
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(response.json()['files']), 2)
        return response.json()['preview_token']

    def test_confirmation_reuses_both_episodes_and_revokes_without_transfer(self):
        preview = self.preview()
        response = self.post('identity-confirm', preview)
        self.assertEqual(response.status_code, 200, response.text)
        result = self.post('files', self.token).json()
        self.assertEqual(result['state'], 'matched')
        self.assertEqual(result['files'][0]['name'], 'E01.mp4')
        self.selected['work']['episode'] = 2
        result = self.post('files', self.token).json()
        self.assertEqual(result['files'][0]['name'], 'E02.mp4')
        option = next(row for row in result['identity_options'] if row['bound'])
        self.assertEqual(self.post('identity-revoke', option['token']).status_code, 200)
        self.assertEqual(self.post('files', self.token).json()['state'], 'needs_resolution')
        self.assertFalse(Path(self.temp.name, 'quark_plays.db').exists())

    def test_obfuscated_movie_with_year_resolution_can_be_reviewed_and_confirmed(self):
        name = '2026.2160p.WEB-DL.H265.HDR.60fps.FLAC.6Audios-Fixture.mkv'
        directory = '合z成z电z影 (2026) 4K 60帧 HDR'
        self.profile['files'] = [share_profile._clean_file({
            'file_name': name, 'relative_path': directory+'/'+name,
            'size': 12*1024**3, 'fid': 'movie', 'parent_fid': 'synthetic',
            'video_width': 3840, 'video_height': 1610})]
        self.profile['dirs'] = [directory]
        self.selected['work'].update(folder='合成电影 (2026)', season=0, episode=0,
            item={'id': 43, 'title': '合成电影', 'original_title': '合成电影',
                  'year': '2026', 'media_type': 'movie'}, episode_data={})
        self.selected['candidate'].name = '合成电影 2026 4K'

        result = self.post('files', self.token).json()
        self.assertEqual(result['state'], 'needs_resolution')
        self.assertEqual(result['files'], [])
        self.assertEqual(result['tree'][0]['files'][0]['filter_reason'], '作品身份尚待确认')
        self.assertEqual(result['quality']['tier'], '4k')
        self.assertEqual(result['quality']['verified'], False)
        option = next(row for row in result['identity_options'] if row.get('name') == name)
        response = self.post('identity-preview', option['token'])
        self.assertEqual(response.status_code, 200, response.text)
        preview = response.json()
        self.assertEqual(preview['files'], [{'name': name, 'episode': 0, 'size': 12*1024**3}])
        self.assertFalse(Path(self.temp.name, 'source-bindings.json').exists())
        self.assertEqual(self.post('identity-confirm', preview['preview_token']).status_code, 200)
        result = self.post('files', self.token).json()
        self.assertEqual(result['state'], 'matched')
        self.assertEqual([row['path'] for row in result['files']], [directory+'/'+name])
        self.assertFalse(Path(self.temp.name, 'quark_plays.db').exists())

    def test_file_replacement_after_preview_returns_conflict_and_saves_nothing(self):
        preview = self.preview()
        self.profile['files'][0]['size'] += 1
        self.assertEqual(self.post('identity-confirm', preview).status_code, 409)
        self.assertFalse(Path(self.temp.name, 'source-bindings.json').exists())

    def test_root_directory_confirmation_reuses_episodes_and_stays_scoped(self):
        self.selected['candidate'].name = '合成剧 未核验标签'
        for row in self.profile['files']:
            row['relative_path'] = row['file_name']
        nested = dict(self.profile['files'][0], fid='nested', relative_path='邻居/E01.mp4')
        self.profile['files'].append(nested)
        self.profile['dirs'] = ['邻居']
        preview = self.preview()
        self.assertEqual(self.post('identity-confirm', preview).status_code, 200)
        result = self.post('files', self.token).json()
        self.assertEqual([row['path'] for row in result['files']], ['E01.mp4'])
        self.selected['work']['episode'] = 2
        result = self.post('files', self.token).json()
        self.assertEqual([row['path'] for row in result['files']], ['E02.mp4'])
        option = next(row for row in result['identity_options'] if row['bound'])
        self.assertEqual(option['directory'], '根目录')
        self.assertEqual(option['files'], 2)
        self.assertEqual(self.post('identity-revoke', option['token']).status_code, 200)
        self.assertEqual(self.post('files', self.token).json()['state'], 'needs_resolution')
        self.assertFalse(Path(self.temp.name, 'quark_plays.db').exists())

    def test_trusted_share_title_matches_root_leaves_without_lending_identity_to_neighbours(self):
        for row in self.profile['files']:
            row['relative_path'] = row['file_name']
        self.profile['files'].append(dict(
            self.profile['files'][0], fid='neighbour', relative_path='邻居/E01.mp4'
        ))
        self.profile['dirs'] = ['邻居']
        for episode in (1, 2):
            self.selected['work']['episode'] = episode
            result = self.post('files', self.token).json()
            self.assertEqual(result['state'], 'matched')
            self.assertEqual([row['path'] for row in result['files']], [f'E{episode:02}.mp4'])
        self.assertFalse(Path(self.temp.name, 'source-bindings.json').exists())
        self.assertFalse(Path(self.temp.name, 'quark_plays.db').exists())

    def test_confirmation_survives_independent_worker_process_restarts(self):
        preview = self.preview()
        self.assertEqual(self.post('identity-confirm', preview).status_code, 200)
        cinema = Path(self.temp.name, 'cinema')
        work = cinema/'测试'/'合成剧 (2026)'
        season = work/'Season 01'
        season.mkdir(parents=True)
        (work/'tvshow.nfo').write_text('<tvshow><title>合成剧</title><year>2026</year>'
                                     '<tmdbid>42</tmdbid></tvshow>')
        (season/'E02.nfo').write_text('<episodedetails><title>第二集</title><season>1</season>'
                                    '<episode>2</episode><aired>2026-01-02</aired></episodedetails>')
        payload = {'cat': '测试', 'title': '合成剧 (2026)', 'files': self.profile['files'],
                   'share_url': self.selected['candidate'].share_url}
        program = '''
import json
import sys
from quark_vod.engine.transfer import library_context
from quark_vod.engine.drives.providers.quark_drive import QuarkDrive
from quark_vod.engine.transfer.transfer import TransferService
data = json.load(sys.stdin)
context = library_context.library_work_context(data['cat'], data['title'], 1, 2)
matches = TransferService(QuarkDrive(None)).match_share_videos(data['files'], context.title,
    context.season, context.episode, work_context=context, share_url=data['share_url'])
print(json.dumps([row['name'] for row in matches]))
'''
        environment = dict(os.environ, VOD_BASE_DIR=self.temp.name,
                           VOD_DATA_DIR=self.temp.name, VOD_ENV_FILE='',
                           VOD_CINEMA2_DIR=str(cinema),
                           AI_PARSE_ENABLED='0', QUARK_COOKIE='synthetic-account')
        environment['PYTHONPATH'] = str(ROOT / 'src') + os.pathsep + environment.get('PYTHONPATH', '')
        for _ in range(2):
            result = subprocess.run([sys.executable, '-B', '-c', program],
                input=json.dumps(payload), text=True, capture_output=True,
                env=environment, timeout=10, check=True)
            self.assertEqual(json.loads(result.stdout), ['E02.mp4'])
        self.assertFalse(Path(self.temp.name, 'quark_plays.db').exists())

    def test_trusted_metadata_changes_invalidate_confirmation(self):
        preview = self.preview()
        self.assertEqual(self.post('identity-confirm', preview).status_code, 200)
        context = portal._source_context(self.selected['work'])
        url = self.selected['candidate'].share_url

        def bindings(current):
            return source_bindings.get_bindings(url, current, self.profile['files'])

        self.assertEqual(len(bindings(context)), 2)
        self.assertEqual(len(bindings(replace(context, episode_table=context.episode_table[::-1]))), 2)
        for current in (replace(context, tmdb_id=43), replace(context, media_type='movie'),
                        replace(context, aliases=('另一个官方别名',)),
                        replace(context, episode_table=((1, '第一集', '2026-01-01'),
                                                        (2, '修订第二集', '2026-01-02')))):
            with self.subTest(context=current):
                self.assertFalse(bindings(current))
        worker = replace(context, episode=2, episode_table=(), aliases=(),
                         episode_title='第二集', aired='20260102')
        self.assertEqual(len(bindings(worker)), 2)
        for current in (replace(worker, episode_title='修订第二集'),
                        replace(worker, aired='20260103'),
                        replace(worker, episode_title='', aired='')):
            with self.subTest(worker=current):
                self.assertFalse(bindings(current))

    def test_confirmation_is_isolated_by_account_share_and_parser(self):
        with patch.object(config, 'get_quark_cookie', return_value='__uid=account-one; session=old'):
            preview = self.preview()
            self.assertEqual(self.post('identity-confirm', preview).status_code, 200)
        context = portal._source_context(self.selected['work'])
        url = self.selected['candidate'].share_url
        with patch.object(config, 'get_quark_cookie', return_value='__uid=account-one; session=renewed'):
            self.assertEqual(len(source_bindings.get_bindings(url, context, self.profile['files'])), 2)
            self.assertFalse(source_bindings.get_bindings(url+'other', context, self.profile['files']))
            with patch.object(source_bindings, 'PARSER_VERSION', source_identity.PARSER_VERSION+1):
                self.assertFalse(source_bindings.get_bindings(url, context, self.profile['files']))
        with patch.object(config, 'get_quark_cookie', return_value='__uid=account-two; session=other'):
            self.assertFalse(source_bindings.get_bindings(url, context, self.profile['files']))

    def test_account_change_after_preview_cannot_save_frozen_confirmation(self):
        with patch.object(config, 'get_quark_cookie', return_value='__uid=account-one; session=old'):
            preview = self.preview()
        with patch.object(config, 'get_quark_cookie', return_value='__uid=account-two; session=other'):
            self.assertEqual(self.post('identity-confirm', preview).status_code, 409)
        self.assertFalse(Path(self.temp.name, 'source-bindings.json').exists())

    def test_same_account_cookie_renewal_can_confirm_existing_preview(self):
        with patch.object(config, 'get_quark_cookie', return_value='__uid=account-one; session=old'):
            preview = self.preview()
        with patch.object(config, 'get_quark_cookie', return_value='__uid=account-one; session=renewed'):
            self.assertEqual(self.post('identity-confirm', preview).status_code, 200)
            self.assertEqual(self.post('files', self.token).json()['state'], 'matched')

    def test_individual_confirmations_accumulate_and_revoke_as_one_directory(self):
        for ep, row in enumerate(self.profile['files'], 1):
            row['file_name'] = f'{"甲" if ep == 1 else "乙"}作品.E{ep:02}.mp4'
            row['relative_path'] = '未知分享/'+row['file_name']
        for row in self.profile['files']:
            self.selected['work']['episode'] = int(row['fid'])
            result = self.post('files', self.token).json()
            option = next(option for option in result['identity_options']
                          if option.get('name') == row['file_name'])
            response = self.post('identity-preview', option['token'])
            self.assertEqual(response.status_code, 200, response.text)
            preview = response.json()['preview_token']
            self.assertEqual(self.post('identity-confirm', preview).status_code, 200)
        self.selected['work']['episode'] = 1
        result = self.post('files', self.token).json()
        self.assertEqual([row['name'] for row in result['files']], ['甲作品.E01.mp4'])
        context = portal._source_context(self.selected['work'])
        url = self.selected['candidate'].share_url
        self.assertEqual(len(source_bindings.get_bindings(url, context, self.profile['files'])), 2)
        self.selected['work']['episode'] = 2
        result = self.post('files', self.token).json()
        self.assertEqual([row['name'] for row in result['files']], ['乙作品.E02.mp4'])
        option = next(row for row in result['identity_options'] if row['bound'])
        self.assertEqual(self.post('identity-revoke', option['token']).status_code, 200)
        self.assertFalse(source_bindings.get_bindings(url, context, self.profile['files']))

    def test_existing_signature_cannot_be_silently_remapped(self):
        preview = self.preview()
        self.assertEqual(self.post('identity-confirm', preview).status_code, 200)
        context = portal._source_context(self.selected['work'])
        url = self.selected['candidate'].share_url
        revision, _ = source_bindings.binding_status(url, context, self.profile['files'])
        changed = [{'signature': source_bindings.signature(self.profile['files'][0]), 'episode': 2}]
        with self.assertRaises(source_bindings.BindingConflict):
            source_bindings.confirm(url, context, self.profile['files'], '未知分享', changed, revision)
        bindings = source_bindings.get_bindings(url, context, self.profile['files'])
        self.assertEqual(bindings[source_identity.file_key(self.profile['files'][0])]['episode'], 1)

    def test_tokens_are_scoped_to_the_operation_and_client_cannot_supply_fid_or_path(self):
        self.assertEqual(self.post('identity-confirm', self.token).status_code, 400)
        for key in ('fid', 'path', 'share_url', 'tmdb_id', 'episode'):
            response = self.client.post('/api/admin/cinema/identity-preview',
                json={'token': self.token, key: 'untrusted'})
            self.assertEqual(response.status_code, 400)

    def test_wrong_year_cannot_be_confirmed_as_current_work(self):
        self.profile['files'][0].update(file_name='未知.2024.E01.mp4', relative_path='未知分享/未知.2024.E01.mp4')
        result = self.post('files', self.token).json()
        for option in result.get('identity_options', []):
            if option.get('name', '').startswith('未知.2024'):
                self.assertEqual(self.post('identity-preview', option['token']).status_code, 400)


if __name__ == '__main__':
    unittest.main(verbosity=2)
