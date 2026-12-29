"""Standalone resolver integration with real SQLite and loopback media HTTP."""
import concurrent.futures
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
import urllib.request
from unittest.mock import patch

TMP = tempfile.TemporaryDirectory(prefix='vod-standalone-')
os.environ.update(VOD_BASE_DIR=TMP.name, VOD_DATA_DIR=TMP.name+'/data',
                  VOD_CINEMA2_DIR=TMP.name+'/library', VOD_JELLYFIN_ENABLED='0',
                  VOD_MAINTENANCE_ENABLED='0', AI_PARSE_ENABLED='0')
sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'src'))
from quark_vod.application.playback import coordinator
from quark_vod.domain import playback as playback_outcome
from quark_vod.application.playback import backend as playback_backend
from quark_vod.application.playback import resolution as playback_resolution
from quark_vod.infrastructure.config import config
sys.path.insert(0, str(Path(__file__).resolve().parent))
import transfer_fixtures as history
from quark_vod.infrastructure.database import db, coordination
from quark_vod.engine.transfer import strm_activation
from quark_vod.domain.identity import Work
config.ensure_dirs()
db.init_db()
MEDIA = b'\x1a\x45\xdf\xa3' + b'synthetic-media' * 20

class Media(BaseHTTPRequestHandler):
    def log_message(self, *args): pass
    def do_GET(self):
        body = MEDIA[:64] if self.headers.get('Range') else MEDIA
        self.send_response(206 if self.headers.get('Range') else 200)
        self.send_header('Content-Type', 'video/x-matroska')
        self.send_header('Content-Length', str(len(body)))
        if self.headers.get('Range'):
            self.send_header('Content-Range', f'bytes 0-{len(body)-1}/{len(MEDIA)}')
        self.end_headers()
        self.wfile.write(body)

class StandaloneTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.http = ThreadingHTTPServer(('127.0.0.1', 0), Media)
        cls.thread = threading.Thread(target=cls.http.serve_forever, daemon=True)
        cls.thread.start()
        cls.public = 'http://127.0.0.1:' + str(cls.http.server_port)

    @classmethod
    def tearDownClass(cls):
        cls.http.shutdown(); cls.http.server_close(); cls.thread.join()

    def setUp(self):
        self.runtime = self.enterContext(coordinator.Playback())
        self.work = Work('电影', '独立样例 (2026)')
        self.remote = config.QUARK_VOD_ROOT + '/sample/video.mkv'
        self.tid = history.seed(*self.work.args, status='done', remote_path=self.remote)
        self.patches = [patch.object(config, 'OPENLIST_PUBLIC', self.public),
                        patch.object(config, 'VOD_JELLYFIN_ENABLED', False),
                        patch.object(self.runtime.backend, 'remote_still_exists', return_value=True),
                        patch.object(self.runtime.backend.probes, 'clean_url_if_obfuscated', side_effect=lambda u:u)]
        for p in self.patches: p.start()

    def tearDown(self):
        for p in reversed(self.patches): p.stop()

    def test_first_install_without_strm_returns_actually_readable_url(self):
        self.assertEqual(db._conn().execute('SELECT COUNT(*) FROM strm_map').fetchone()[0], 0)
        with patch.object(strm_activation, 'activate', side_effect=AssertionError('unexpected library mutation')):
            result = playback_resolution.resolve_once(self.runtime._plan(), self.work)
        self.assertEqual(result.transfer_id, self.tid)
        with urllib.request.urlopen(result.url) as response:
            self.assertEqual(response.read(), MEDIA)
        self.assertFalse(list(Path(config.CINEMA2_DIR).rglob('*.strm')))
        self.assertEqual(db._conn().execute('SELECT COUNT(*) FROM playback_access WHERE transfer_id=?', (self.tid,)).fetchone()[0], 1)

    def test_saved_identity_accepts_casefold_equivalent_title_for_head_and_get(self):
        from quark_vod.domain.identity import Work
        row = db.get_transfer_by_id(self.tid)
        equivalent = Work(self.work.cat, self.work.title.upper(), self.work.season, self.work.episode)
        self.assertIs(playback_backend.validate_saved_identity(equivalent, row, self.remote), row)

    def test_existing_symlink_and_outside_mapping_are_never_written(self):
        outside = Path(TMP.name)/'outside.strm'
        outside.write_text('preserve me')
        Path(config.CINEMA2_DIR).mkdir(parents=True, exist_ok=True)
        link = Path(config.CINEMA2_DIR)/'linked.strm'
        if not link.is_symlink(): link.symlink_to(outside)
        db.save_strm_map(*self.work.args, str(link))
        try:
            playback_resolution.resolve_once(self.runtime._plan(), self.work)
            self.assertTrue(link.is_symlink())
            self.assertEqual(outside.read_text(), 'preserve me')
            db.save_strm_map(*self.work.args, str(outside))
            playback_resolution.resolve_once(self.runtime._plan(), self.work)
            self.assertEqual(outside.read_text(), 'preserve me')
        finally:
            db._conn().execute('DELETE FROM strm_map'); db._conn().commit()
            link.unlink(); outside.unlink()

    def test_enabled_jellyfin_retains_missing_mapping_failure(self):
        with patch.object(config, 'VOD_JELLYFIN_ENABLED', True):
            with self.assertRaises(playback_outcome.PlaybackUnavailable) as failed:
                playback_resolution.resolve_once(self.runtime._plan(), self.work)
        self.assertEqual(failed.exception.code, 'activation_failed')

    def test_unreadable_saved_file_still_fails_before_access_or_activation(self):
        with patch.object(self.runtime.backend, 'wait_direct_url_ready', return_value=False), \
             patch.object(db, 'record_access') as access:
            with self.assertRaises(playback_outcome.PlaybackUnavailable) as failed:
                playback_resolution.resolve_once(self.runtime._plan(), self.work)
        self.assertEqual(failed.exception.code, 'saved_not_ready')
        access.assert_not_called()

    def test_playback_keeps_shared_lease_and_maintenance_stays_fail_closed(self):
        def probe(*args, **kwargs):
            def exclusive():
                with coordination.file_lock('library', exclusive=True): pass
            with concurrent.futures.ThreadPoolExecutor(1) as pool:
                with self.assertRaises(coordination.Busy): pool.submit(exclusive).result()
            return True
        with patch.object(self.runtime.backend, 'wait_direct_url_ready', side_effect=probe):
            playback_resolution.resolve_once(self.runtime._plan(), self.work)
        with patch.object(config, 'VOD_MAINTENANCE_ENABLED', True):
            with self.assertRaises(coordination.Busy): coordination.ensure_idle()

if __name__ == '__main__': unittest.main()
