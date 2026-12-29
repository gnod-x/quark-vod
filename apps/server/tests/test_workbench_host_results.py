"""Synthetic partial-result propagation and maintenance switch regressions."""
from contextlib import ExitStack, nullcontext, redirect_stdout
import io
from pathlib import Path
import sys
import unittest
from unittest.mock import patch, MagicMock
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from quark_vod.infrastructure.config import config
from quark_vod.workers.maintenance import selfheal
from quark_vod.application.automation import vod_automation as va
from quark_vod.workers.automation import airing_chase as ac
from quark_vod.integrations.hometheater import tmdb_populate as tm

class HostResultTests(unittest.TestCase):
    def chase(self,published=None,error=None):
        row = {
            'revision': 0, 'tmdb_id': 1, 'season': 1, 'cat': 'series',
            'title': 'Fixture', 'next_air_date': '2025-01-01', 'is_user_watching': 0,
            'metadata': {'item': {'id': 1}}, 'metadata_json': '{"item":{"id":1}}',
            'source_failures': 0, 'retry_after': 0,
        }
        detail={'seasons':[{'season_number':1}],'next_episode_to_air':{'air_date':'2099-01-01'}}
        with ExitStack() as stack:
            stack.enter_context(patch.object(va.db,'_conn'))
            stack.enter_context(patch.object(va.db,'list_airing_calendar',return_value=[row]))
            attempt=stack.enter_context(patch.object(va.db,'record_airing_attempt',return_value=123.5))
            update=stack.enter_context(patch.object(va.db,'update_airing_calendar'))
            stack.enter_context(patch.object(tm,'read_tmdb_key',return_value='synthetic-fixture'))
            stack.enter_context(patch.object(tm,'tmdb_object',return_value=detail))
            stack.enter_context(patch.object(va,'stage'))
            stack.enter_context(patch.object(va,'file_lock',return_value=nullcontext()))
            stack.enter_context(patch.object(va,'publish_staged',return_value=published or {'published':0,'partial':False},side_effect=error))
            notify=stack.enter_context(patch.object(va,'notify'))
            result=va.airing_chase()
            attempt.assert_called_once_with(row)
            return result,update.call_args_list,notify.call_args_list

    def test_partial_publish_preserves_due_calendar(self):
        result,updated,notifications=self.chase({'published':0,'partial':True})
        self.assertEqual(result['errors'],1);self.assertTrue(result['partial'])
        self.assertEqual(updated,[]);self.assertEqual(len(notifications),1)

    def test_forbidden_or_unknown_save_is_partial(self):
        for exc in (PermissionError('fixture 403'),RuntimeError('unresolved save intent')):
            result,updated,_=self.chase(error=exc)
            self.assertTrue(result['partial']);self.assertEqual(result['errors'],1);self.assertEqual(updated,[])

    def test_complete_empty_source_remains_complete(self):
        result,updated,notifications=self.chase()
        self.assertFalse(result['partial']);self.assertEqual(result['errors'],0)
        self.assertEqual(len(updated),1);self.assertEqual(notifications,[])
        self.assertEqual(updated[0].kwargs['attempted_at'],123.5)
        self.assertNotIn('last_attempt_at', updated[0].kwargs['metadata'])

    def test_wrapper_partial_not_suppressed_when_errors_zero(self):
        with patch.object(ac,'airing_chase',return_value={'errors':0,'partial':True}),patch.object(ac.db,'close'),redirect_stdout(io.StringIO()) as out:
            self.assertEqual(ac.main(),1)
        self.assertIn('"status": "partial"',out.getvalue())

    def test_selfheal_honors_real_maintenance_flag(self):
        for enabled in (False,True):
            event=MagicMock();event.wait.side_effect=[False,True];event.is_set.return_value=False
            with patch.object(config,'VOD_MAINTENANCE_ENABLED',enabled),patch.object(config,'SELFHEAL_INITIAL_DELAY',0),patch.object(selfheal,'scan_and_heal',return_value=(0,0,0,0)) as scan,patch('quark_vod.application.playback.subtitles.SubtitleRecovery.schedule') as subtitles,patch.object(selfheal.db,'close'):
                selfheal.heal_loop(schedule_pending=subtitles, stop_event=event,verbose=False)
            self.assertEqual(scan.call_count,int(enabled));self.assertEqual(subtitles.call_count,int(enabled))

if __name__=='__main__':unittest.main()
