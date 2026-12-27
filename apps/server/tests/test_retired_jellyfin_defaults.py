"""Isolated retirement contracts: no actual paths, credentials or outgoing work."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest

class RetiredInstanceTests(unittest.TestCase):
    def script(self, body, **overrides):
        with tempfile.TemporaryDirectory(prefix='retired-jellyfin-fixture-') as root:
            env=os.environ.copy()
            for key in list(env):
                if key.startswith(('VOD_', 'HOMETHEATER_', 'JELLYFIN', 'OPENLIST', 'TMDB_', 'AI_', 'QUARK_')):
                    env.pop(key,None)
            env.update(VOD_BASE_DIR=root,VOD_DATA_DIR=root+'/data',VOD_STATE_DB=root+'/data/state.db',PYTHONDONTWRITEBYTECODE='1')
            env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
            env.update(overrides)
            result=subprocess.run([sys.executable,'-B','-c',textwrap.dedent(body)],env=env,capture_output=True,text=True,timeout=35)
            self.assertEqual(result.returncode,0,result.stdout+result.stderr)

    def test_retired_defaults_are_not_exported(self):
        self.script("""
            from quark_vod.integrations.hometheater import paths
            for name in ('CINEMA_DIR','JELLYFIN_CONFIG','JELLYFIN_DB','TRADITIONAL_API'):
                assert not hasattr(paths,name), name
        """)

    def test_tmdb_has_no_retired_configuration_root(self):
        self.script("""
            from quark_vod.integrations.hometheater import tmdb_populate as tmdb
            assert not hasattr(tmdb, 'CFG_DIR')
            assert tmdb.TMDB_XML == '/explicit/tmdb.xml'
        """, VOD_HOST_TMDB_XML='/explicit/tmdb.xml')

    def test_all_host_modules_import_without_io_or_state_creation(self):
        self.script("""
            import importlib,pkgutil,os,socket
            from pathlib import Path
            from unittest.mock import patch
            from quark_vod.integrations import hometheater
            with patch('urllib.request.urlopen',side_effect=AssertionError('no HTTP')),patch.object(socket.socket,'connect',side_effect=AssertionError('no connect')):
                for module in pkgutil.iter_modules(hometheater.__path__):
                    importlib.import_module(hometheater.__name__+'.'+module.name)
            assert list(Path(os.environ['VOD_BASE_DIR']).rglob('*'))==[]
        """, VOD_HOST_TRADITIONAL_ENABLED='1')

    def test_legacy_sync_is_permanently_side_effect_free(self):
        self.script("""
            import os
            from unittest.mock import patch
            from quark_vod.integrations.hometheater import auto_sync,sync_all
            for enabled in ('0','1'):
                with patch.dict(os.environ,VOD_HOST_TRADITIONAL_ENABLED=enabled),patch('subprocess.run',side_effect=AssertionError('no process')),patch('os.makedirs',side_effect=AssertionError('no mkdir')),patch('builtins.open',side_effect=AssertionError('no open')):
                    for fn in (auto_sync.main,sync_all.run_sync,sync_all.run_post_scan_worker):
                        try:fn()
                        except RuntimeError as exc:assert 'retired' in str(exc)
                        else:raise AssertionError('retired path executed')
        """)

    def test_legacy_calibration_never_scans_or_writes_any_library(self):
        self.script("""
            from unittest.mock import patch
            from quark_vod.integrations.hometheater import ai_extractor as names
            with patch('os.path.exists',side_effect=AssertionError('no scan')),patch('shutil.rmtree',side_effect=AssertionError('no delete')):
                for root in (None,'/synthetic-current-library'):
                    try:names.apply_calibration_to_cinema('raw','clean',is_ad=True,cinema_base=root)
                    except RuntimeError as exc:assert 'retired' in str(exc)
                    else:raise AssertionError('legacy calibration executed')
        """)

    def test_people_uses_only_jellyfin2_paths_and_key(self):
        self.script("""
            from unittest.mock import patch
            from quark_vod.infrastructure.config import config
            from quark_vod.integrations.hometheater import paths,people_manager as people
            assert people.JELLYFIN_API_BASE==config.JELLYFIN2_API
            assert people.JF_DB==paths.JELLYFIN2_DB and people.JF_CONFIG==paths.JELLYFIN2_CONFIG
            with patch.object(config,'get_jellyfin2_key',return_value='synthetic-key') as key:
                assert people._jellyfin_key()=='synthetic-key';key.assert_called_once()
        """, JELLYFIN_API_BASE='https://retired.invalid')

    def test_people_mismatch_never_reads_or_forwards_a_credential(self):
        self.script("""
            from unittest.mock import patch
            from quark_vod.infrastructure.config import config
            from quark_vod.integrations.hometheater import people_manager as people
            with patch.object(people,'JELLYFIN_API_BASE','https://retired.invalid'),patch.object(config,'get_jellyfin2_key',side_effect=AssertionError('no key')) as key,patch('urllib.request.urlopen',side_effect=AssertionError('no request')):
                try:people._api('GET','/Users')
                except RuntimeError:pass
                else:raise AssertionError('mismatched endpoint accepted')
                key.assert_not_called()
        """)

    def test_skip_refuses_old_server_and_endpoint_before_credentials(self):
        self.script("""
            from unittest.mock import patch
            from quark_vod.infrastructure.config import config
            from quark_vod.integrations.hometheater import skip_manager as skip
            for changes in ({'SERVER':'jellyfin'},{'JELLYFIN_API_BASE':'https://retired.invalid'}):
                with patch.multiple(skip,**changes),patch.object(config,'get_jellyfin2_key',side_effect=AssertionError('no key')) as key:
                    try:skip._api('GET','/Items')
                    except RuntimeError:pass
                    else:raise AssertionError('old skip endpoint accepted')
                    key.assert_not_called()
            try:skip.main(['--server','jellyfin','status'])
            except SystemExit as exc:assert exc.code==2
            else:raise AssertionError('old CLI accepted')
        """)

    def test_skip_maps_only_configured_current_library(self):
        self.script("""
            import os
            from pathlib import Path
            from unittest.mock import patch
            from quark_vod.infrastructure.config import config
            from quark_vod.integrations.hometheater import skip_manager as skip
            root=Path(os.environ['VOD_BASE_DIR'])/'active';root.mkdir()
            (root/'item.strm').write_text('https://playback.invalid/play')
            with patch.object(config,'CINEMA2_DIR',str(root)),patch.object(config,'JELLYFIN_LIBRARY_ROOT','/active'),patch.object(config,'PENDING_BASE_URL','https://playback.invalid'):
                assert skip.read_strm_url('/active/item.strm')=='https://playback.invalid/play'
                assert skip.read_strm_url('/cinema/item.strm') is None
        """)

    def test_subtitle_batch_requires_an_explicit_absolute_root(self):
        self.script("""
            import inspect
            from quark_vod.integrations.hometheater import subtitle_ad_cleaner as sub
            assert inspect.signature(sub.scan_and_clean_cinema_subtitles).parameters['cinema_dir'].default is inspect.Parameter.empty
            for root in ('','relative'):
                try:sub.scan_and_clean_cinema_subtitles(root)
                except ValueError:pass
                else:raise AssertionError('implicit/relative root accepted')
        """)

if __name__=='__main__':unittest.main(verbosity=2)
