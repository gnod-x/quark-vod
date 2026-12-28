"""New work notification is scoped to one existing media directory."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from quark_vod.application.cinema import library as _packaged_portal
from quark_vod.application.cinema import jobs


class PortalLibraryNotifyTests(unittest.TestCase):
    def setUp(self):
        temporary=tempfile.TemporaryDirectory(prefix='portal-notify-')
        self.addCleanup(temporary.cleanup)
        self.base=Path(temporary.name)
        self.root=self.base/'Movies'/'Sample (2024)'
        self.root.mkdir(parents=True)
        (self.root/'Sample.strm').write_text('http://engine.invalid/play')
        self.request=Mock(return_value={})
        self.ident=Mock(return_value=None)
        self.work={'item':{'cat':'Movies','id':42},'folder':'Sample (2024)'}
        self.enterContext(patch.object(_packaged_portal, "CINEMA2", str(self.base)))
        self.enterContext(patch.object(_packaged_portal.config, "JELLYFIN_LIBRARY_ROOT", "/container-library"))
        self.enterContext(patch.object(_packaged_portal, "_jf_request", self.request))
        self.enterContext(patch.object(_packaged_portal, "_jellyfin_id", self.ident))

    def test_new_work_sends_only_its_exact_container_directory(self):
        self.assertTrue(_packaged_portal._refresh_work(self.work))
        self.request.assert_called_once_with('/Library/Media/Updated',method='POST',
            payload={'Updates':[{'Path':'/container-library/Movies/Sample (2024)','UpdateType':'Created'}]})

    def test_existing_work_keeps_the_item_specific_refresh(self):
        self.ident.return_value='existing-id'
        self.assertTrue(_packaged_portal._refresh_work(self.work))
        self.request.assert_called_once_with('/Items/existing-id/Refresh?Recursive=true',method='POST')

    def test_missing_media_and_missing_folder_never_refresh_a_category(self):
        (self.root/'Sample.strm').unlink()
        self.assertFalse(_packaged_portal._refresh_work(self.work))
        self.assertFalse(_packaged_portal._refresh_work({'item':{'cat':'Movies','id':42}}))
        self.request.assert_not_called()

    def test_escaped_or_symlink_directory_is_rejected(self):
        self.assertFalse(_packaged_portal._refresh_work({**self.work,'folder':'../other'}))
        link=self.base/'Movies'/'Link'
        link.symlink_to(self.root,target_is_directory=True)
        self.assertFalse(_packaged_portal._refresh_work({**self.work,'folder':'Link'}))
        self.request.assert_not_called()

    def test_unconfigured_jellyfin_does_not_report_notification_success(self):
        self.request.return_value=None
        self.assertFalse(_packaged_portal._refresh_work(self.work))


class JellyfinJsonRequestTests(unittest.TestCase):
    def test_post_payload_uses_json_body_and_content_type(self):
        response=Mock()
        response.read.return_value=b''
        response.__enter__=Mock(return_value=response)
        response.__exit__=Mock(return_value=False)
        payload = {"Updates": [{"Path": "/library/one", "UpdateType": "Created"}]}
        with (
            patch.object(_packaged_portal.config, "JELLYFIN2_API", "http://jellyfin.invalid"),
            patch.object(_packaged_portal.config, "get_jellyfin2_key", return_value="test-only"),
            patch.object(_packaged_portal.api_http, "urlopen", return_value=response) as opened,
        ):
            self.assertEqual(_packaged_portal._jf_request("/Library/Media/Updated", "POST", payload), {})
        request=opened.call_args.args[0]
        self.assertEqual(json.loads(request.data),payload)
        self.assertEqual(request.get_header('Content-type'),'application/json')
        self.assertEqual(request.method,'POST')


class PreservedLibraryNotifyTests(unittest.TestCase):
    def test_saved_reuse_retries_library_notification_only_once_per_job(self):
        job={'key':('Movies','Sample (2024)',0,0),'stage':'preserved',
            'refresh_ok':False,'refresh_attempted':False,'work':{'fixture':True},
            'links':{'play_url':'/play','jellyfin_item_id':None}}
        refresh=Mock(return_value=True)
        with (
            patch.object(jobs, "_recall", return_value=job),
            patch.object(jobs.db, "find_done_transfer", return_value=None),
            patch.object(jobs.db, "get_transfer", return_value=None),
            patch.object(jobs, "_refresh_work", refresh),
        ):
            self.assertTrue(jobs.job_status("same-job")["refresh_ok"])
            self.assertTrue(jobs.job_status("same-job")["refresh_ok"])
        refresh.assert_called_once_with(job['work'])


if __name__=='__main__':
    unittest.main(verbosity=2)
