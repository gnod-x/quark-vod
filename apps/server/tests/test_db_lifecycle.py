"""Database lifecycle and access accounting regressions use isolated state only."""
import os
from contextlib import closing
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
TMP = tempfile.TemporaryDirectory(prefix='vod-db-lifecycle-')
os.environ.update(VOD_BASE_DIR=TMP.name,VOD_DATA_DIR=str(Path(TMP.name)/'data'),VOD_CINEMA2_DIR=str(Path(TMP.name)/'cinema'),AI_PARSE_ENABLED='0',SELFHEAL_ENABLED='0')
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from quark_vod.infrastructure.config import config
sys.path.insert(0, str(Path(__file__).resolve().parent))
import transfer_fixtures as history
from quark_vod.infrastructure.database import connection, db, library_state, season_queue_queries, source_audits

class DatabaseLifecycleTests(unittest.TestCase):
    def setUp(self):
        con=db._conn()
        for table in ('plays', 'playback_access', 'transfers', 'strm_map', 'user_pinned',
                      'source_audits', 'name_parse_cache', 'airing_calendar', 'staging_media'):
            con.execute('DELETE FROM '+table)
        con.commit()

    def test_range_requests_refresh_protection_without_inflating_sessions(self):
        tid=history.seed('电影','Fixture (2026)',0,0,status='done',remote_path='/fixture')
        with patch.object(db,'now',return_value=10000):
            db.record_access(tid)
            db.record_access(tid)
        with patch.object(db,'now',return_value=10001):
            db.record_access(tid)
        self.assertEqual(db.stats()['playback_access_sessions'],1)
        self.assertEqual(db._conn().execute('SELECT accessed_at FROM playback_access').fetchone()[0],10001)
        with patch.object(db,'now',return_value=10001+db.ACCESS_SESSION_SECONDS):
            db.record_access(tid)
        self.assertEqual(db.stats()['plays'],2)
        self.assertEqual(db._conn().execute('SELECT MAX(finished) FROM plays').fetchone()[0],0)

    def test_clock_rollback_cannot_reduce_access_protection_timestamp(self):
        tid=history.seed('电影','Clock (2026)',0,0,status='done',remote_path='/fixture')
        with patch.object(db,'now',return_value=20000):db.record_access(tid)
        with patch.object(db,'now',return_value=10000):db.record_access(tid)
        self.assertEqual(db._conn().execute('SELECT accessed_at FROM playback_access').fetchone()[0],20000)
        self.assertEqual(db.stats()['playback_access_sessions'],1)

    def test_automatic_marker_never_overwrites_explicit_pin(self):
        for explicit in ('manual','favorited','unknown-safe-reason'):
            db.pin_item('电影','Fixture (2026)',reason=explicit)
            for automatic in ('preheated','manual_add','played'):
                db.pin_item('电影','Fixture (2026)',reason=automatic)
                self.assertEqual(db._conn().execute('SELECT reason FROM user_pinned').fetchone()[0],explicit)
            self.assertIn('Fixture (2026)', db.get_all_pinned_titles())

    def test_legacy_title_mapping_is_one_query_and_preserves_year_identity(self):
        for i in range(20):
            history.seed('电影','Other '+str(i),0,0,status='done',remote_path='/other')
        tid=history.seed('电影','Fixture',0,0,status='done',remote_path='/fixture')
        db.save_strm_map('电影','Fixture',0,0,str(Path(config.CINEMA2_DIR)/'电影'/'Fixture (2026)'/'main.strm'))
        statements=[]
        db._conn().set_trace_callback(statements.append)
        try:
            self.assertEqual(db.find_done_transfer('电影','Fixture (2026)',0,0)['id'],tid)
        finally:
            db._conn().set_trace_callback(None)
        self.assertEqual(len([q for q in statements if q.startswith('SELECT')]),1)
        self.assertIsNone(db.find_done_transfer('电影','Fixture (2025)',0,0))

    def test_critical_writes_propagate_without_logging_sensitive_values(self):
        bad=Mock()
        bad.execute.side_effect=sqlite3.OperationalError('secret signed-url cookie')
        for operation in (
            lambda: db.save_source_audit('电影','secret title',0,0,True,True,'secret-url'),
            lambda: db.mark_dead_source('secret-url'),
        ):
            with patch.object(db,'_conn',return_value=bad),self.assertLogs(db._log,level='ERROR') as logs:
                with self.assertRaises(sqlite3.OperationalError):operation()
            self.assertNotIn('secret', '\n'.join(logs.output))
        with patch.object(db,'_conn',side_effect=sqlite3.OperationalError('private')):
            with self.assertRaises(sqlite3.OperationalError):db.is_pinned('Fixture')

    def test_audit_write_commit_failure_rolls_back_pending_state(self):
        con=db._conn()
        proxy=Mock(wraps=con)
        proxy.commit.side_effect=sqlite3.OperationalError("private")
        with patch.object(db,"_conn",return_value=proxy),self.assertLogs(db._log,level="ERROR"):
            with self.assertRaises(sqlite3.OperationalError):
                db.save_source_audit("电影","Fixture",0,0,True,True)
        self.assertFalse(con.in_transaction)
        self.assertEqual(con.execute("SELECT COUNT(*) FROM source_audits").fetchone()[0],0)
        history.seed("电影","After rollback",0,0,status="done",remote_path="/fixture")

    def test_direct_modules_share_state_without_facade_overrides(self):
        work = ("tv", "Fixture", 1, 1)
        connection.close()
        with patch.object(db, "_conn", side_effect=AssertionError("unexpected facade")), \
                patch.object(db, "now", return_value=-1):
            with self.assertRaises(AssertionError):
                db.save_strm_map(*work, "/ignored.strm")
            library_state.save_strm_map(*work, "/shows/main.strm")
            source_audits.save_source_audit(*work, True, True, "fixture")
            staged = season_queue_queries.upsert_staging_media(7, "tv", "Fixture", "2026", "tv")
            self.assertEqual(library_state.get_strm_path(*work), "/shows/main.strm")
            self.assertGreater(source_audits.get_source_audit(*work)["checked_at"], 0)
            self.assertEqual(season_queue_queries.list_staging_media(), [staged])
            self.assertGreater(staged["created_at"], 0)
        self.assertIs(db._conn(), connection._conn())
        self.assertEqual(db.get_locked_4k_share(*work), ("fixture", True, ""))

    def test_direct_commit_failures_rollback_and_release_writer(self):
        work = ("tv", "Fixture", 1, 1)
        con = connection._conn()
        for table, save in (
            ("strm_map", lambda: library_state.save_strm_map(*work, "/shows/main.strm")),
            ("source_audits", lambda: source_audits.save_source_audit(*work, True, False)),
            ("staging_media", lambda: season_queue_queries.upsert_staging_media(7, "tv", "Fixture", "2026", "tv")),
        ):
            with self.subTest(table=table):
                proxy = Mock(wraps=con)
                proxy.commit.side_effect = sqlite3.OperationalError("commit failed")
                with patch.object(connection, "_conn", return_value=proxy):
                    with self.assertRaisesRegex(sqlite3.OperationalError, "commit failed"):
                        save()
                proxy.rollback.assert_called_once_with()
                self.assertFalse(con.in_transaction)
                self.assertEqual(con.execute("SELECT COUNT(*) FROM " + table).fetchone()[0], 0)
                with closing(sqlite3.connect(config.STATE_DB, timeout=0)) as peer:
                    peer.execute("BEGIN IMMEDIATE")
                    peer.rollback()

    def test_facade_resolves_nested_business_hooks(self):
        work = ("tv", "Fixture", 1, 1)
        audit = dict(has_quark_source=True, best_share_url="fixture", check_status="valid_hd",
                     is_4k=False, best_share_title="label")
        with patch.object(db, "get_source_audit", return_value=audit), \
                patch.object(db, "is_dead_source", return_value=False) as dead:
            self.assertEqual(db.get_locked_4k_share(*work), ("fixture", False, "label"))
            dead.assert_called_once_with("fixture")
            self.assertEqual(source_audits.get_locked_4k_share(*work), (None, False, ""))
        db.save_strm_map(*work, "/fixture.strm")
        with patch.object(db, "library_title", return_value="Fixture (2026)") as title:
            self.assertEqual(db.list_season_strm_episodes("tv", "Fixture (2026)", 1), {1: "/fixture.strm"})
            title.assert_called()

    def test_queue_uses_facade_clock_and_selector(self):
        with patch.object(db, "chase_rows", return_value=[]) as select, patch.object(db, "now", return_value=42):
            self.assertEqual(db.list_airing_calendar("2026-12-28", 2000, fair=True), [])
        select.assert_called_once_with(db._conn(), "2026-12-28", 1000, 42)

    def test_registration_failure_closes_unpublished_connection_and_allows_retry(self):
        db.close()
        failed = Mock()
        failed.create_function.side_effect = sqlite3.OperationalError("registration failed")
        with patch.object(sqlite3, "connect", return_value=failed):
            with self.assertRaises(db.DatabaseUpgradeError):
                db.init_db()
        failed.close.assert_called_once_with()
        self.assertFalse(hasattr(db._local, "conn"))
        con = db.init_db()
        self.assertEqual(con.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertIs(db.init_db(), con)

    def test_cache_batch_failure_is_atomic_and_releases_writer(self):
        con = db._conn()
        with self.assertRaises(sqlite3.IntegrityError):
            db.put_name_parse_cache([("first", "ok", 1, 1, 1), ("last", None, 1, 2, 1)])
        self.assertFalse(con.in_transaction)
        self.assertEqual(db.get_name_parse_cache(["first"]), {})
        with closing(sqlite3.connect(config.STATE_DB, timeout=0)) as peer:
            peer.execute("BEGIN IMMEDIATE")
            peer.rollback()

    def test_mapping_failure_and_borrowed_transaction_ownership(self):
        con = db._conn()
        work = ("movie", "Fixture", 0, 0)
        with self.assertRaises(sqlite3.IntegrityError):
            db.save_strm_map(*work, None)
        self.assertFalse(con.in_transaction)
        db.save_strm_map(*work, "/shows/a/b.strm")
        con.execute("BEGIN IMMEDIATE")
        try:
            db.remove_strm_maps_below("/shows/a", connection=con)
            self.assertIsNone(db.get_strm_path(*work))
            for write in (lambda: db.pin_item("movie", "Fixture"),
                          lambda: db.notification_claim("key", "event", "P1")):
                with self.assertRaises(sqlite3.OperationalError):
                    write()
                self.assertTrue(con.in_transaction)
                self.assertIsNone(db.get_strm_path(*work))
        finally:
            con.rollback()
        self.assertEqual(db.get_strm_path(*work), "/shows/a/b.strm")

    def test_failed_map_removal_commit_restores_mapping(self):
        con = db._conn()
        work = ("movie", "Fixture", 0, 0)
        db.save_strm_map(*work, "/shows/a/b.strm")
        proxy = Mock(wraps=con)
        proxy.commit.side_effect = sqlite3.OperationalError("failed")
        with patch.object(db, "_conn", return_value=proxy):
            with self.assertRaises(sqlite3.OperationalError):
                db.remove_strm_maps_below("/shows/a")
        self.assertFalse(con.in_transaction)
        self.assertEqual(db.get_strm_path(*work), "/shows/a/b.strm")

    def test_legacy_json_preserves_raw_evidence_and_rejects_invalid_claims(self):
        db.upsert_airing_calendar(1, "tv", "Fixture", 1, "2026-12-28")
        for raw in ("null", "[]", "42", "{"):
            with self.subTest(raw=raw):
                with db._conn() as con:
                    con.execute("UPDATE airing_calendar SET metadata_json=?", (raw,))
                row = db.list_airing_calendar()[0]
                self.assertEqual(row["metadata"], {})
                self.assertEqual(row["metadata_json"], raw)
                with self.assertRaisesRegex(ValueError, "metadata unavailable"):
                    db.record_airing_attempt(row)
                self.assertFalse(con.in_transaction)

    def test_sql_values_are_bound_and_dynamic_columns_are_closed(self):
        title = "O'Neil ? --"
        db.upsert_staging_media(1, "tv", title, "2026", "tv")
        db.upsert_staging_media(2, "tv", "Other", "2026", "tv")
        db.update_staging_media(1, "tv", title=title)
        for key in ("title=?", "now", "write"):
            with self.assertRaises(ValueError):
                db.update_staging_media(1, "tv", **{key: "unexpected"})
        with self.assertRaises(ValueError):
            db.update_airing_delivery(1, 1, attempted_at=None, revision=0, **{"revision=?": 3})
        self.assertCountEqual([r["title"] for r in db.list_staging_media()], [title, "Other"])

    def test_invalid_share_keys_cannot_replace_a_manual_selection(self):
        first, second = "https://example.invalid/one", "https://example.invalid/two"
        db.save_source_audit("tv", "Fixture", 1, 1, True, False, first, check_status="selected_file")
        entries = [{"episode": 1, "has_quark_source": True, "best_share_url": second}]
        self.assertEqual(db.save_source_audit_batch("tv", "Fixture", 1, entries, preserve_manual=True), 0)
        self.assertEqual(db.get_source_audit("tv", "Fixture", 1, 1)["best_share_url"], first)


def tearDownModule():
    db.close()
    TMP.cleanup()


if __name__ == "__main__":
    unittest.main(verbosity=2)
