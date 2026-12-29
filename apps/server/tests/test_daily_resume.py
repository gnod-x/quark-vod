"""Offline daily checkpoints, restart scheduling and bounded staging discovery."""
import datetime as dt
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

if os.environ.get('QV_TEST_INSTALLED') != '1':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from quark_vod.application.automation import automation_events
from quark_vod.workers.scheduler import automation_runner as runner
from quark_vod.infrastructure.config import automation_settings as settings
from quark_vod.infrastructure.storage import job_store, private
from quark_vod.workers.cleanup import cleanup
from quark_vod.infrastructure.config import config
from quark_vod.infrastructure.database import coordination, db
from quark_vod.workers.automation import daily_update_and_prune as daily
from quark_vod.application.automation import vod_automation as vod
from quark_vod.integrations.hometheater import tmdb_populate as tm
from quark_vod.engine.matching.source_selection import ScanPosition


class IsolatedData(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='daily-resume-')))
        self.enterContext(patch.object(config, 'DATA_DIR', str(self.root)))
        self.enterContext(patch.object(config, 'STATE_DB', str(self.root / 'test.db')))
        self.enterContext(patch.dict(os.environ, {'TZ': 'Asia/Shanghai'}))

    def mock(self, module, name, result=None):
        return self.enterContext(patch.object(module, name, return_value=result))


class StagingTests(IsolatedData):
    def setUp(self):
        super().setUp()
        db.close()
        db.init_db()
        self.addCleanup(db.close)
        self.now = db.now()
        self.today = dt.date.fromtimestamp(self.now)
        self.real_publish = vod.publish_staged
        self.publish = self.mock(vod, 'publish_staged', {'published': 0, 'partial': False})
        self.enterContext(patch.object(vod._request_context, 'deadline', None, create=True))

    def add(self, key, *, kind='movie', age=500, popularity=0, due=None, retries=0, status='pending'):
        release = self.today - dt.timedelta(days=age)
        db.upsert_staging_media(key, '作品', f'片名{key} (2026)', '2026', kind,
                                release_date=release.isoformat(), popularity=popularity,
                                metadata={'item': {'id': key}, 'detail': {'id': key}},
                                next_check_at=self.now - 1 if due is None else due, status=status)
        if retries:
            db.update_staging_media(key, kind, retry_count=retries)

    def test_default_expands_only_for_due_pending_and_respects_explicit_limit(self):
        self.add(900, due=self.now + 86400)
        self.add(901, status='live')
        for n in range(1, 387):
            self.add(n)
            if n not in (40, 41, 386):
                continue
            expected = {40: 20, 41: 22, 386: 60}[n]
            result = vod.run_staging()
            self.assertEqual((result['due_count'], result['limit'], result['checked']),
                             (n, expected, expected))
            with db._conn() as con:
                con.execute("UPDATE staging_media SET next_check_at=1 WHERE tmdb_id<900")
        with patch.object(db, 'count_due_staging_media', side_effect=AssertionError):
            for cap in (0, 1, 7, 20):
                self.assertEqual(vod.run_staging(limit=cap)['checked'], cap)

    def test_five_repairs_are_inside_the_sixty_item_cap(self):
        for key in range(1, 387):
            self.add(key)
        partial = [{'partial_season': 2, 'tmdb_id': 400 + i, 'media_type': 'tv'} for i in range(5)]
        selector = self.mock(db, 'partial_finished_series', partial)
        self.mock(vod, '_partial_series_identity_matches', True)
        result = vod.run_staging()
        self.assertEqual(selector.call_args.args[1], 5)
        self.assertEqual((result['checked'], result['backfill_checked'], result['discovery_checked']),
                         (60, 5, 55))

    def test_priority_interleaves_watching_pins_and_fresh_hot_with_oldest(self):
        for key in range(1, 101):
            self.add(key, due=key, retries=10)
        self.add(200, kind='tv', retries=9)
        db.upsert_airing_calendar(200, '作品', '片名200 (2026)', 1, '2026-01-01', is_user_watching=True)
        self.add(201, retries=4)
        db.pin_item('', '片名201 (2026)', 'manual')
        self.add(202, age=90)
        self.add(203, popularity=500)
        self.add(204, age=1, popularity=999, retries=3)
        self.add(205, age=91)
        self.add(206, age=-1)
        self.add(207, kind='tv')
        db.upsert_airing_calendar(207, '作品', '退订', 1, '9999-12-31', is_user_watching=True)
        db.pin_item('其他分类', '片名205', 'manual')
        rows = db.list_due_staging_media(self.now, 10)
        self.assertEqual([row['tmdb_id'] for row in rows], [201, 1, 200, 2, 203, 3, 202, 4, 5, 6])
        self.assertEqual(vod.run_staging(limit=4)['checked'], 4)
        self.assertEqual([call.args[0]['tmdb_id'] for call in self.publish.call_args_list], [201, 1, 200, 2])

    def test_both_lanes_progress_under_continuous_new_arrivals(self):
        self.mock(vod, 'gate_media', ({}, True))
        self.publish.side_effect = self.real_publish
        for key in range(1, 11):
            self.add(key, due=key, retries=8)
        for round_number in range(3):
            for key in range(10):
                self.add(100 + round_number * 10 + key, age=0, popularity=100 + round_number)
            vod.run_staging(limit=4)
        selected = [call.args[0]['tmdb_id'] for call in self.publish.call_args_list]
        self.assertEqual(selected[1::2], list(range(1, 7)))
        self.assertTrue(all(key >= 100 for key in selected[::2]))

    def test_budget_propagates_stops_without_delaying_unvisited_and_restores_context(self):
        self.mock(vod, 'gate_media', ({}, True))
        for key in range(1, 5):
            self.add(key, due=key)
        monotonic = Mock(return_value=100)
        vod._request_context.deadline = 105

        def slow(row, **kwargs):
            self.assertEqual(vod._request_context.deadline, 105)
            self.assertEqual(vod._remaining_budget(22), 5)
            result = self.real_publish(row, **kwargs)
            monotonic.return_value = 106
            return result

        self.publish.side_effect = slow
        with patch.object(vod, 'time', Mock(monotonic=monotonic, time=lambda: self.now)):
            stats = vod.run_staging(job_deadline=160)
            self.assertEqual(vod._request_context.deadline, 105)
            self.assertTrue(stats['budget_exhausted'] and stats['partial'])
            self.assertEqual((stats['checked'], stats['remaining']), (1, 3))
            self.assertEqual(vod.run_staging()['checked'], 0)
        untouched = db.list_due_staging_media(self.now, 4)
        self.assertEqual([(r['next_check_at'], r['retry_count']) for r in untouched], [(2, 0), (3, 0), (4, 0)])
        self.publish.assert_called_once()

    def test_active_timeout_defers_without_failure_backoff(self):
        self.add(1, due=1)
        monotonic = Mock(return_value=100)

        def timeout(row, **kwargs):
            self.assertEqual(vod._request_context.deadline, 110)
            monotonic.return_value = 110
            raise TimeoutError()

        self.publish.side_effect = timeout
        with patch.dict(os.environ, {'VOD_AUTOMATION_TIMEOUT_SECONDS': '60'}), \
                patch.object(vod, 'time', Mock(monotonic=monotonic, time=lambda: self.now)):
            stats = vod.run_staging()
        self.assertTrue(stats['partial'])
        self.assertEqual(stats['errors'], 0)
        self.assertIsNone(vod._request_context.deadline)
        self.assertEqual(db.list_due_staging_media(self.now, 1)[0]['next_check_at'], 1)

    def test_staging_uses_remaining_job_time_after_pruning(self):
        self.add(1, due=1)
        deadlines = []

        def publish(*args, **kwargs):
            deadlines.append(vod._request_context.deadline)
            return {'partial': False, 'published': 1}

        self.publish.side_effect = publish
        with patch.object(vod, 'time', Mock(monotonic=lambda: 115, time=lambda: self.now)):
            self.assertEqual(vod.run_staging(job_deadline=145)['published'], 1)
            self.assertTrue(vod.run_staging(job_deadline=114)['budget_exhausted'])
            vod.run_staging(job_deadline=12000)
        self.assertEqual(deadlines, [120, 1015])


class StagingScanTests(IsolatedData):
    def setUp(self):
        super().setUp()
        db.close()
        db.init_db()
        self.addCleanup(db.close)
        self.enterContext(patch.object(config, 'CINEMA2_DIR', str(self.root / 'library')))
        self.enterContext(patch.object(vod._request_context, 'deadline', None, create=True))
        self.mock(tm, 'read_tmdb_key', 'fixture')
        self.mock(tm, 'tmdb_object', {'episodes': [
            {'episode_number': 1, 'name': '第一集', 'air_date': '2025-01-01'},
        ]})
        self.mock(tm, 'is_episode_aired', True)
        self.mock(tm, 'download_poster')
        self.mock(tm, 'download_fanart')
        self.mock(vod, 'notify')
        item = {'id': 41, 'name': '轮转', 'first_air_date': '2025-01-01'}
        detail = dict(item, status='Ended', seasons=[
            {'season_number': n, 'episode_count': 1} for n in (1, 2)
        ])
        self.row = db.upsert_staging_media(41, '国产剧集', '轮转 (2025)', 2025, 'tv', metadata={
            'item': item, 'detail': detail, 'archive': 'fixture',
            'source_scans': {'1': [3, 4], '2': [True, 1]},
        })

    def test_per_season_positions_survive_empty_and_partial_publications_until_live(self):
        row = db.update_staging_media(41, 'tv', retry_count=2)
        seen = {}
        available = set()

        def inspect(cat, title, season, episodes, aliases, *, scan, **kwargs):
            seen[season] = scan
            return {'found': {1: {}} if season in available else {}, 'complete': True,
                    'next_scan': ScanPosition(scan.offset + season, scan.round + 1)}

        self.mock(vod, 'source_evidence').side_effect = inspect
        self.assertEqual(vod.publish_staged(row)['published'], 0)
        self.assertEqual(seen, {1: ScanPosition(3, 4), 2: ScanPosition.for_staging(2)})
        row, = db.list_staging_media()
        self.assertEqual(row['metadata']['source_scans'], {'1': [4, 5], '2': [18, 3]})

        available.add(1)
        self.assertTrue(vod.publish_staged(row)['partial'])
        self.assertEqual(seen, {1: ScanPosition(4, 5), 2: ScanPosition(18, 3)})
        row, = db.list_staging_media()
        self.assertEqual(row['metadata']['source_scans'], {'1': [5, 6], '2': [20, 4]})

        available.add(2)
        self.assertFalse(vod.publish_staged(row)['partial'])
        self.assertEqual(seen[2], ScanPosition(20, 4))
        live, = db.list_staging_media(status='live')
        self.assertNotIn('source_scans', live['metadata'])
        self.assertEqual(live['metadata']['archive'], 'fixture')

    def test_already_complete_staging_clears_positions_without_search(self):
        self.mock(vod, '_present_strm', True)
        self.mock(vod, '_episode_nfo_present', True)
        inspect = self.mock(vod, 'source_evidence')
        vod.publish_staged(self.row)
        inspect.assert_not_called()
        live, = db.list_staging_media(status='live')
        self.assertNotIn('source_scans', live['metadata'])

    def test_publish_timeout_after_gate_preserves_schedule_and_scan_positions(self):
        self.mock(vod, 'source_evidence', {'found': {1: {}}, 'complete': True,
                                          'next_scan': ScanPosition(7, 5)})
        row = db.update_staging_media(41, 'tv', next_check_at=123, retry_count=3)
        for module, name in ((vod, 'file_lock'), (tm, 'add_pending_strm')):
            with self.subTest(point=name), patch.object(module, name, side_effect=TimeoutError()):
                with self.assertRaises(TimeoutError):
                    vod.publish_staged(row)
                saved, = db.list_staging_media()
                self.assertEqual((saved['next_check_at'], saved['retry_count']), (123, 3))
                self.assertEqual(saved['metadata']['source_scans'], row['metadata']['source_scans'])

    def test_last_write_exhausts_budget_without_deferring_staged_show(self):
        self.mock(vod, 'source_evidence', {'found': {1: {}}, 'complete': True})
        db.update_staging_media(41, 'tv', next_check_at=123, retry_count=3)
        clock = Mock(monotonic=Mock(return_value=100), time=db.now)

        def spend_budget(*args):
            clock.monotonic.return_value = vod._request_context.deadline

        with patch.object(vod, 'time', clock), patch.object(tm, 'download_fanart', side_effect=spend_budget):
            stats = vod.run_staging(limit=1)
        self.assertTrue(stats['budget_exhausted'])
        self.assertEqual(stats['errors'], 0)
        saved, = db.list_due_staging_media(db.now(), 1)
        self.assertEqual((saved['next_check_at'], saved['retry_count']), (123, 3))
        self.assertEqual(len(list((self.root / 'library').rglob('*.strm'))), 2)

    def test_empty_results_and_direct_gate_still_schedule_rechecks(self):
        self.mock(vod, 'source_evidence', {'found': {}, 'complete': True})
        row = self.row
        meta = row['metadata']
        delay = vod.retry_delay(meta['item']['first_air_date'])
        with patch.object(vod, 'time', Mock(time=lambda: 500)):
            vod.gate_media(meta['item'], meta['detail'], row['cat'], row['title'], 'series', {1: [1]})
            saved, = db.list_staging_media()
            self.assertEqual(saved['next_check_at'], 500 + delay)
            for aired in (True, False):
                row = db.update_staging_media(41, 'tv', next_check_at=123)
                with patch.object(tm, 'is_episode_aired', return_value=aired):
                    self.assertEqual(vod.publish_staged(row)['published'], 0)
                saved, = db.list_staging_media()
                self.assertEqual(saved['next_check_at'], 500 + delay)

    def test_retry_count_saturates_for_missing_and_failed_staging(self):
        cap = 2**31 - 1
        self.mock(vod, 'source_evidence', {'found': {}, 'complete': True})
        row = db.update_staging_media(41, 'tv', retry_count=cap, next_check_at=1)
        self.assertEqual(vod.publish_staged(row)['published'], 0)
        saved, = db.list_staging_media()
        self.assertEqual(saved['retry_count'], cap)
        db.defer_failed_staging(saved, saved['next_check_at'] + 1)
        failed, = db.list_staging_media()
        self.assertEqual(failed['retry_count'], cap)
        self.assertEqual(failed['next_check_at'], saved['next_check_at'] + 1)


class DailyWorkerTests(IsolatedData):
    def setUp(self):
        super().setUp()
        self.task = runner.DAILY_TASK
        self.stamp = dt.datetime(2026, 12, 26, 5, 0, tzinfo=ZoneInfo('Asia/Shanghai'))
        self.clock = self.enterContext(patch.object(runner, 'datetime', wraps=dt.datetime))
        self.clock.now.side_effect = lambda zone=None: self.stamp.astimezone(zone)
        conf = settings.defaults()
        conf['enabled'] = True
        conf['tasks'][self.task]['enabled'] = True
        settings.update_settings(conf)
        self.original, = runner.tick(dry_run=False)['queued']
        self.stamp += dt.timedelta(minutes=17)

    def state(self):
        with job_store.locked() as directory:
            return runner._state(directory)

    def save(self, state):
        with job_store.locked() as directory:
            runner._save(directory, state)

    def start(self, dry_run=False):
        stop = threading.Event()
        stop.set()  # Exercise real startup/heartbeat without dispatching a child.
        runner.worker(stop_event=stop, dry_run=dry_run)

    def test_real_recover_then_requeue_only_once(self):
        state = self.state()
        state['runs'][0].update(status='running', owner_pid=99999999, owner_identity='missing',
                                **runner.execution_context())
        self.save(state)
        with patch.object(runner, '_owned_processes', return_value=[]):
            self.start()
        state = self.state()
        original, retry = state['runs']
        self.assertEqual(original['error'], 'execution_owner_lost')
        self.assertEqual(retry['resume_of'], self.original)
        self.assertEqual(retry['source'], 'schedule')
        self.assertEqual(retry['status'], 'queued')
        self.assertFalse(retry['dry_run'])
        self.assertNotIn('resume_of', runner._public_run(retry))
        self.assertEqual(state['slots'][self.task], '2026-12-26T05:00')
        self.start()
        self.assertEqual(len(self.state()['runs']), 2)
        runner._finish(retry['id'], 'interrupted', error='worker_stopped')
        self.start()
        self.assertEqual(len(self.state()['runs']), 2)

    def test_child_completed_before_owner_loss_does_not_requeue(self):
        state = self.state()
        state['runs'][0].update(status='running', owner_pid=99999999, owner_identity='missing',
                                **runner.execution_context())
        self.save(state)
        with patch.object(daily, 'DATA_DIR', str(self.root)):
            daily._save_run_report({'run_id': self.original, 'status': 'complete', 'prune_only': False})
        with patch.object(runner, '_owned_processes', return_value=[]):
            self.start()
        original, = self.state()['runs']
        self.assertEqual(original['error'], 'execution_owner_lost')
        self.assertIsNone(runner._resume_interrupted_daily(self.stamp))

    def test_only_an_exact_safe_complete_report_can_block_recovery(self):
        runner._finish(self.original, 'interrupted', error='worker_stopped')
        state = self.state()
        report = {'run_id': self.original, 'status': 'complete', 'prune_only': False}
        valid = json.dumps(report)
        path = self.root / private.DAILY_REPORT
        for raw in (json.dumps(dict(report, run_id='other')), json.dumps(dict(report, status='partial')),
                    json.dumps(dict(report, prune_only=True)), valid[:-1] + ', "status":"complete"}',
                    valid + ' ' * (1024 * 1024), None):
            self.save(state)
            if raw is None:
                path.unlink()
                original = self.root / 'original.json'
                original.write_text(valid)
                path.symlink_to(original)
            else:
                path.write_text(raw)
            self.assertIsNotNone(runner._resume_interrupted_daily(self.stamp))

    def test_worker_stopped_respects_dry_run_switches_and_window_at_claim(self):
        runner._finish(self.original, 'interrupted', error='worker_stopped')
        self.start(dry_run=True)
        self.assertEqual(len(self.state()['runs']), 1)
        config = settings.defaults()
        for scheduler, task in [(False, True), (True, False), (True, True)]:
            config['enabled'] = scheduler
            config['tasks'][self.task]['enabled'] = task
            config['revision'] = settings.get_settings()['revision']
            settings.update_settings(config)
            self.start()
            self.assertEqual(len(self.state()['runs']), 2 if scheduler and task else 1)
        self.stamp = self.stamp.replace(hour=8, minute=0)
        with patch.object(runner.subprocess, 'Popen') as spawn:
            self.assertEqual(runner.run_next()['error'], 'resume_window_closed')
            spawn.assert_not_called()

    def test_manual_dry_run_old_day_stale_slot_and_unresolved_writer_never_requeue(self):
        runner._finish(self.original, 'interrupted', error='worker_stopped')
        state = self.state()
        original, = state['runs']
        for changes in ({'source': 'manual'}, {'dry_run': True}, {'error': 'task_disabled'},
                        {'status': 'running', 'error': 'recovery_required'},
                        {'queued_at': '2026-12-25T15:59:59+00:00'}, {'queued_at': 'malformed'}):
            with self.subTest(changes=changes):
                state['runs'] = [{**original, **changes}]
                self.save(state)
                self.assertIsNone(runner._resume_interrupted_daily())
        state['runs'] = [original]
        self.save(state)
        for stamp in (self.stamp.replace(hour=4), self.stamp.replace(hour=8),
                      self.stamp + dt.timedelta(days=1)):
            self.assertIsNone(runner._resume_interrupted_daily(stamp))
        state['slots'][self.task] = '2026-12-26T05:10'
        self.save(state)
        self.assertIsNone(runner._resume_interrupted_daily())
        conf = settings.defaults()
        conf.update(enabled=True, revision=1)
        conf['tasks'][self.task].update(enabled=True, schedules=['0 23 * * *'])
        settings.update_settings(conf)
        state['slots'][self.task] = '2026-12-26T23:00'
        self.save(state)
        self.assertIsNone(runner._resume_interrupted_daily(self.stamp.replace(hour=23)))

    def test_later_success_or_active_and_full_queue_block_restart(self):
        runner._finish(self.original, 'interrupted', error='worker_stopped')
        state = self.state()
        original, = state['runs']
        for status in ('queued', 'running', 'complete'):
            state['runs'] = [original, {**original, 'id': 'e' * 32, 'source': 'manual', 'status': status}]
            self.save(state)
            self.assertIsNone(runner._resume_interrupted_daily())
        state['runs'] = [original] + [
            {**original, 'id': f'{n:032x}', 'task': 'digest', 'status': 'queued'}
            for n in range(runner.MAX_QUEUE)
        ]
        self.save(state)
        self.assertIsNone(runner._resume_interrupted_daily())
        self.assertEqual(len(self.state()['runs']), 1 + runner.MAX_QUEUE)

    def test_schedule_uses_configured_zone_and_restores_a_missing_slot(self):
        runner._finish(self.original, 'interrupted', error='worker_stopped')
        conf = settings.defaults()
        conf.update(enabled=True, revision=1, timezone='Asia/Tokyo')
        conf['tasks'][self.task].update(enabled=True, schedules=['15 5 * * *'], timeout_seconds=1200)
        settings.update_settings(conf)
        state = self.state()
        state['slots'].clear()
        state['runs'][0]['queued_at'] = '2026-12-25T20:15:00+00:00'
        self.save(state)
        restart = dt.datetime.fromisoformat('2026-12-25T20:30:00+00:00')
        self.assertIsNone(runner._resume_interrupted_daily(restart + dt.timedelta(minutes=5)))
        self.assertTrue(runner._resume_interrupted_daily(restart))
        self.assertEqual(self.state()['slots'][self.task], '2026-12-26T05:15')


class DailyReportTests(IsolatedData):
    def setUp(self):
        super().setUp()
        self.path = self.root / private.DAILY_REPORT
        self.enterContext(patch.object(daily, 'DATA_DIR', str(self.root)))
        self.enterContext(patch.object(daily, 'CINEMA2', str(self.root / 'cinema')))
        self.enterContext(patch.object(sys, 'argv', ['daily']))
        self.mock(daily, 'log')
        self.mock(coordination, 'ensure_idle')
        self.mock(daily, 'prune_ai_shows', 0)
        self.mock(daily, 'prune_unaired_pending_strms', 0)
        self.protection = self.mock(daily, 'get_protected_titles', set())
        self.staging = self.mock(vod, 'run_staging', {'published': 0})
        self.tmdb = self.mock(daily, 'run_update')
        self.episodes = self.mock(vod, 'airing_chase', {'added': 0})
        self.artwork = self.mock(vod.episode_artwork, 'run', {'added': 1})
        self.ghosts = self.mock(vod, 'retire_ghosts', {'retired': 0})
        self.sources = self.mock(daily, 'precheck_newly_added')
        self.refresh = self.mock(daily, 'refresh_jellyfin', {'confirmed': True})
        self.orphans = self.mock(daily, 'clean_orphan_people')
        self.canary = self.mock(daily, 'run_vod_canary_test', {'sampled': 1, 'readable': 1})
        self.cleanup = self.mock(cleanup, 'clean_mismatched_short_dramas', 0)
        self.mock(cleanup, 'enforce_vod_quota', (0, 0, 0))
        self.mock(cleanup, 'run_cleanup', (0, 0, 0))
        self.enterContext(patch('quark_vod.integrations.openlist.openlist_client.OpenListClient'))
        self.enterContext(patch('quark_vod.application.automation.notifier.notify'))
        self.emit = self.mock(automation_events, 'emit')

    def report(self):
        return json.loads(self.path.read_text())

    def test_sigterm_and_second_interruption_preserve_proven_stages(self):
        def terminate(**kwargs):
            os.kill(os.getpid(), signal.SIGTERM)

        pid = os.fork()
        if pid == 0:
            signal.signal(signal.SIGTERM, signal.SIG_DFL)
            self.sources.side_effect = terminate
            try:
                daily.main()
            finally:
                os._exit(90)
        _, status = os.waitpid(pid, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status), -signal.SIGTERM)
        report = self.report()
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(report['status'], 'running')
        self.assertEqual(report['stages'][-1], {'name': 'sources', 'status': 'running'})
        self.assertTrue(all(s['status'] == 'complete' for s in report['stages'][:-1]))
        self.protection.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            daily.main()
        self.assertEqual(self.report()['stages'], [{'name': 'pruning', 'status': 'running'}])
        self.protection.side_effect = None
        self.assertEqual(daily.main(), 0)
        report = self.report()
        self.assertEqual(report['status'], 'complete')
        self.assertNotIn('resume_pending', report)
        expected = {'staging', 'tmdb', 'episodes', 'episode_artwork', 'ghosts'}
        self.assertEqual({s['name'] for s in report['stages'] if s.get('resumed')}, expected)
        events = [automation_events.clean(c.args[0]) for c in self.emit.call_args_list]
        self.assertEqual({e['stage'] for e in events if e.get('reason') == 'resumed'}, expected)
        for action in (self.staging, self.tmdb, self.episodes, self.artwork, self.ghosts):
            action.assert_not_called()
        for action in (self.sources, self.refresh, self.orphans, self.canary, self.cleanup):
            action.assert_called_once()

    def test_partial_retries_writes_and_never_trusts_previous_refresh(self):
        self.staging.side_effect = [{'partial': True}, {'published': 3}]
        self.tmdb.side_effect = [TimeoutError(), None]
        self.episodes.side_effect = [{'errors': 1}, {'added': 1}]
        self.refresh.side_effect = [{'confirmed': True}, {'confirmed': False}, {'confirmed': True}]
        self.assertEqual(daily.main(), 1)
        self.assertEqual(daily.main(), 1)
        stages = {s['name']: s for s in self.report()['stages']}
        self.assertTrue(stages['canary']['resumed'])
        self.assertEqual(stages['jellyfin_refresh']['status'], 'unconfirmed')
        self.assertEqual(stages['orphan_metadata']['reason'], 'scan_not_confirmed')
        self.orphans.assert_called_once()
        self.assertEqual(daily.main(), 0)
        for action in (self.staging, self.tmdb, self.episodes, self.orphans):
            self.assertEqual(action.call_count, 2)
        self.assertEqual(self.refresh.call_count, 3)
        self.assertEqual(self.cleanup.call_count, 3)
        self.canary.assert_called_once()

    def test_live_protection_under_lock_is_required_each_time(self):
        seen = []

        def guard():
            seen.append(coordination._local.held.get('library'))
            if len(seen) in (2, 3):
                raise RuntimeError('protection unavailable')
            return {'protected'}

        self.protection.side_effect = guard
        self.assertEqual(daily.main(), 1)
        self.assertEqual(self.report()['stages'][-1]['name'], 'cleanup')
        self.assertEqual(daily.main(), 1)
        self.assertEqual(len(self.report()['stages']), 1)
        self.cleanup.assert_not_called()
        self.assertEqual(daily.main(), 0)
        self.assertEqual(seen, [True] * 5)
        self.cleanup.assert_called_once()
        self.staging.assert_called_once()

    def test_day_boundary_fresh_prune_only_and_complete(self):
        today = dt.datetime.now(ZoneInfo('Asia/Shanghai')).replace(hour=1)
        previous = {'started_at': today.astimezone(dt.timezone.utc).isoformat(),
                    'status': 'running', 'stages': [{'name': 'tmdb', 'status': 'complete'}]}
        self.path.write_text(json.dumps(previous))
        self.path.chmod(0o664)
        self.assertEqual(daily.main(), 0)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.tmdb.assert_not_called()
        self.assertEqual(daily.main(), 0)
        self.tmdb.assert_called_once()
        for flags, data in [
            (['--fresh'], previous),
            ([], {**previous, 'started_at': (today - dt.timedelta(days=1)).isoformat()}),
            ([], {**previous, 'prune_only': True}),
            ([], {'started_at': 'broken', 'status': 'partial'}),
        ]:
            with self.subTest(flags=flags, data=data):
                self.path.write_text(json.dumps(data))
                self.tmdb.reset_mock()
                with patch.object(sys, 'argv', ['daily', *flags]):
                    self.assertEqual(daily.main(), 0)
                self.tmdb.assert_called_once()
        self.path.write_text(json.dumps(previous))
        with patch.object(sys, 'argv', ['daily', '--prune-only']):
            self.assertEqual(daily.main(), 0)
        self.assertEqual([s['name'] for s in self.report()['stages']],
                         ['pruning', 'jellyfin_refresh', 'orphan_metadata', 'cleanup'])

    def test_atomic_failure_leaves_last_checkpoint_intact(self):
        daily._save_run_report({'status': 'running'})
        with patch.object(os, 'replace', side_effect=OSError('disk unavailable')):
            with self.assertRaises(OSError):
                daily._save_run_report({'status': 'complete'})
        self.assertEqual(self.report(), {'status': 'running'})
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_corrupt_or_ambiguous_report_cannot_skip_work(self):
        stamp = dt.datetime.now(ZoneInfo('Asia/Shanghai'))
        payload = json.dumps({'started_at': stamp.isoformat(), 'status': 'partial',
                              'stages': [{'name': 'tmdb', 'status': 'complete'}]})
        for raw in (payload[:-1], payload[:-1] + ', "status": "partial"}',
                    payload[:-1] + ', "progress": NaN}', 'null'):
            self.path.write_text(raw)
            self.assertEqual(daily._resume_entries(stamp), {})
        original = self.root / 'original'
        self.path.rename(original)
        original.write_text(payload)
        self.path.symlink_to(original)
        self.assertEqual(daily._resume_entries(stamp), {})


if __name__ == '__main__':
    unittest.main()
