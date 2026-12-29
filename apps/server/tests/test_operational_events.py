"""Fault events stay redacted; all notification transports are intercepted."""
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock,patch
import urllib.error

TMP=tempfile.TemporaryDirectory(prefix='vod-ops-events-')
os.environ.update(VOD_BASE_DIR=TMP.name,VOD_DATA_DIR=TMP.name+'/data',VOD_JELLYFIN_ENABLED='0')
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from quark_vod.application.playback import coordinator
from quark_vod.infrastructure.logging import operational_events
from quark_vod.infrastructure.database import db
from quark_vod.workers.cleanup import cleanup
from quark_vod.engine.drives.providers.quark_drive import QuarkDrive
from quark_vod.engine.transfer.transfer import TransferService
from quark_vod.domain.transfer_errors import TransferFailed
from quark_vod.engine.drives.providers.quark_accounts import bucket

class Response:
    headers={}
    def __enter__(self):return self
    def __exit__(self,*args):pass
    def read(self,n):return json.dumps({'code':14018,'message':'secret-cookie https://private.invalid/token'}).encode()

class OperationalEventTests(unittest.TestCase):
    def setUp(self):
        self.runtime = self.enterContext(coordinator.Playback())

    def test_delivery_is_wired_without_startup_and_failures_are_redacted(self):
        from quark_vod.application.automation import notifier

        self.assertIs(operational_events.notifier, notifier)
        with patch.object(operational_events._executor, "submit", side_effect=lambda fn: fn()), \
                patch.object(notifier, "notify", side_effect=[
                    RuntimeError("sensitive detail"), {"configured": True, "failed_channels": ["synthetic"]},
                ]) as send, self.assertLogs(operational_events.__name__, "WARNING") as warnings:
            for _ in range(2):
                self.assertTrue(operational_events.emit("main_cookie_invalid"))
        self.assertEqual(send.call_count, 2)
        self.assertEqual(len(warnings.output), 2)
        self.assertNotIn("sensitive detail", str(warnings.output))
        self.assertNotIn("synthetic", str(warnings.output))

    def test_all_events_only_deliver_fixed_text_and_exception_class(self):
        with patch.object(operational_events._executor,'submit',side_effect=lambda fn:fn()),patch.object(
                operational_events.notifier,'notify',return_value={}) as notify:
            for event in operational_events._EVENTS:
                self.assertTrue(operational_events.emit(event,RuntimeError('secret-cookie https://private.invalid/token')))
            self.assertEqual(notify.call_count,5)
            for call in notify.call_args_list:
                payload=str(call)
                self.assertNotIn('secret-cookie',payload)
                self.assertNotIn('private.invalid',payload)
                self.assertIn('RuntimeError',payload)
            self.assertEqual(notify.call_args_list[0].args[3],'P0')
            self.assertEqual(notify.call_args_list[-1].args[3],'P1')

    def test_risk_response_and_main_http_auth_emit_without_upstream_details(self):
        tr=TransferService(QuarkDrive())
        tr.drive.get_cookie=Mock(return_value='main=secret')
        with patch.object(operational_events,'emit') as emit,patch.object(
                bucket,'acquire',return_value=True),patch('quark_vod.infrastructure.http.api_http.urlopen',return_value=Response()):
            self.assertEqual(tr.drive._request('https://drive.quark.cn/fixture')['code'],14018)
            emit.assert_called_once_with('quark_risk_control')
        error=urllib.error.HTTPError('https://private.invalid/token',401,'secret-cookie',{},io.BytesIO())
        with patch.object(operational_events,'emit') as emit,patch.object(
                bucket,'acquire',return_value=True),patch('quark_vod.infrastructure.http.api_http.urlopen',side_effect=error):
            with self.assertRaises(TransferFailed):tr.drive._request('https://drive.quark.cn/fixture')
            self.assertEqual(emit.call_args.args[0],'main_cookie_invalid')

    def test_capacity_and_probe_failure_have_separate_events(self):
        tr=TransferService(QuarkDrive())
        tr.drive._request=Mock(return_value={'data':{'total_capacity':1024,'use_capacity':1024}})
        with patch.object(operational_events,'emit') as emit:
            self.assertEqual(tr.drive.check_capacity(2048),(False,0))
            emit.assert_called_once_with('quark_quota_exhausted')
            emit.reset_mock()
            self.assertFalse(self.runtime.backend.wait_direct_url_ready('https://private.invalid/token',max_wait=0))
            emit.assert_called_once_with('playback_backend_failed')


    def test_quota_protection_block_alerts_but_dry_run_stays_quiet(self):
        gb=1024**3
        with patch.object(cleanup,'get_vod_disk_usage',return_value=(100*gb,[])),patch.object(
                cleanup,'resolve_quotas',return_value=(850*gb,700*gb,1000*gb,900*gb)),patch.object(
                operational_events,'emit') as emit:
            result=cleanup.enforce_vod_quota.__wrapped__(ol=Mock(),verbose=False)
            self.assertEqual(result,(0,0,100*gb))
            emit.assert_called_once_with('quota_cleanup_blocked')
            emit.reset_mock()
            cleanup.enforce_vod_quota.__wrapped__(ol=Mock(),dry_run=True,verbose=False)
            emit.assert_not_called()

    def test_cookie_health_failure_returns_only_exception_class(self):
        tr=TransferService(QuarkDrive())
        tr.drive.get_cookie=Mock(return_value='main=secret')
        tr.drive._request=Mock(side_effect=OSError('secret-cookie'))
        with patch.object(operational_events,'emit') as emit:
            alive,message=tr.drive.check_cookie_alive()
            self.assertFalse(alive)
            self.assertNotIn('secret-cookie',message)
            self.assertIn('OSError',message)
            self.assertEqual(emit.call_args.args[0],'main_cookie_invalid')

def tearDownModule():
    db.close()
    TMP.cleanup()

if __name__=='__main__':unittest.main(verbosity=2)
