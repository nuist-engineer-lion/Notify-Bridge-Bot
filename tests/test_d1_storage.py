"""存储契约同时跑 SQLite 和 D1 HTTP 协议模拟；不读取真实配置、无需云端凭据。"""

from concurrent.futures import ThreadPoolExecutor
import asyncio
import copy
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from src.database import D1Database, D1Error, SQLiteDatabase, normalize_storage_config
from src.mirror import BothDatabase, TABLES, KEYS


ROOT = Path(__file__).resolve().parents[1]
# config 当前在 import 时初始化；仅在独立目录放入公开示例，绝不加载真实凭据。
previous_cwd = Path.cwd()
with tempfile.TemporaryDirectory() as directory:
    shutil.copyfile(ROOT / "config.example.yaml", Path(directory) / "config.yaml")
    os.chdir(directory)
    try:
        from src import config as cfg, storage
    finally:
        os.chdir(previous_cwd)

spec = importlib.util.spec_from_file_location("migrate_d1", ROOT / "scripts/migrate_d1.py")
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)

SETTINGS = {"account_id": "a" * 32, "database_id": "12345678-1234-1234-1234-123456789012",
            "api_token": "test-token-never-log", "timeout_seconds": 35}


class D1Simulator:
    """SQLite 执行实际 SQL，模拟 /raw batch 响应；显式拒绝远程事务控制。"""
    def __init__(self, path):
        self.path = path
        self.requests = []

    def open(self, req, *, timeout):
        body = json.loads(req.data)
        self.requests.append(body)
        assert req.full_url.endswith("/raw")
        assert req.get_header("Authorization") == "Bearer " + SETTINGS["api_token"]
        assert timeout == 35
        conn = sqlite3.connect(self.path, timeout=30)
        conn.execute("PRAGMA foreign_keys=ON")
        results = []
        try:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                for statement in body["batch"]:
                    sql, params = statement["sql"], statement["params"]
                    assert not any(isinstance(value, bool) for value in params)
                    assert not sql.strip().upper().startswith(("BEGIN", "COMMIT", "ROLLBACK"))
                    before = conn.total_changes
                    cursor = conn.execute(sql, params)
                    columns = [col[0] for col in cursor.description] if cursor.description else []
                    # Cloudflare 的 JSON number 会将 100.0 返回为 100；不要依赖 Python repr。
                    rows = [[int(value) if isinstance(value, float) and value.is_integer() else value
                             for value in row] for row in cursor.fetchall()] if columns else []
                    results.append({"success": True, "results": {"columns": columns, "rows": rows},
                                    "meta": {"changes": conn.total_changes - before,
                                             "last_row_id": cursor.lastrowid}})
        except sqlite3.Error:
            results = []
        finally:
            conn.close()
        return io.BytesIO(json.dumps({"success": bool(results), "result": results}).encode())


class SQLiteContract(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "db.sqlite"
        self.addCleanup(patch.stopall)
        patch.object(cfg, "STORAGE", {"backend": "sqlite"}).start()
        patch.object(storage, "DB_PATH", str(self.path)).start()
        self.configure_backend()
        storage.init_db_sync()

    def configure_backend(self):
        pass

    def test_session_lifecycle_dedup_and_atomic_rollback(self):
        sid = storage.open_session_sync(123, 100.0)
        self.assertEqual(storage.get_open_session_sync(123), sid)
        self.assertEqual(storage.find_session_id_sync(123, 100.0), sid)
        events = [{"time": 101, "event_type": "message", "message_id": 900, "payload": {"text": "中文"}},
                  {"time": 102, "event_type": "audit"},
                  {"time": 103, "event_type": "audit"}]
        self.assertEqual(storage.record_events_sync(sid, events), 3)
        self.assertFalse(storage.record_event_sync(sid, "duplicate", time=104, message_id=900))
        self.assertTrue(storage.has_message_sync(900))
        self.assertEqual(storage.get_session_message_ids_sync(sid), {900})
        db = storage.get_database()
        with self.assertRaises(sqlite3.Error):
            db.batch([
                ("INSERT INTO session_events(session_id,time,event_type,message_id) VALUES (?,?,?,?)",
                 (sid, 105, "should-rollback", 901)),
                ("INSERT INTO session_events(session_id,time,event_type) VALUES (?,?,?)", (9999, 106, "bad-fk")),
            ])
        self.assertFalse(storage.has_message_sync(901))
        storage.close_session_by_window_sync(sid, 100, 110.1234, "done")
        self.assertIsNone(storage.get_open_session_sync(123))
        self.assertEqual(storage.load_recent_durations_sync(10), [10.123])
        self.assertEqual(storage.cleanup_expired_sync(1, 100000), 1)
        self.assertFalse(storage.has_message_sync(900))

    def test_friend_snapshots_and_report_delivery_idempotence(self):
        a = storage.FriendDailyStats("20261201", 0, 0, 2)
        b = storage.FriendDailyStats("20261202", 1, 0, 3)
        self.assertTrue(storage._record_friend_snapshot(a, {1, 2}, True))
        self.assertTrue(storage._record_friend_snapshot(b, {1, 2, 3}, True))
        self.assertFalse(storage._record_friend_snapshot(b, {999}, False))
        self.assertEqual(storage._latest_friend_snapshot(), (b, {1, 2, 3}, True))
        old = storage.get_database().execute("SELECT friend_ids,pending FROM friend_daily_stats WHERE day=?",
                                             (a.day,)).fetchone()
        self.assertEqual(old, (None, 0))
        storage._mark_friend_summary_sent(b.day)
        self.assertFalse(storage._latest_friend_snapshot()[2])
        storage._record_morning_report_delivery(b.day, 123)
        storage._record_morning_report_delivery(b.day, 123)
        self.assertEqual(storage._delivered_morning_report_groups(b.day), {123})
        self.assertEqual(storage._recent_friend_stats(1), [(b.day, 1, 0, 3)])

    def test_group_diff_duplicate_sample_cascade_and_legacy_baseline(self):
        first = storage._record_group_snapshot(123, "20261201", {1, 2})
        self.assertEqual(first, ("20261201", 2, None, None, None))
        second = storage._record_group_snapshot(123, "20261202", {2, 3, 4})
        self.assertEqual(second, ("20261202", 3, 1, 2, 1))
        self.assertEqual(storage._record_group_snapshot(123, "20261202", {999}), second)
        self.assertEqual(storage._latest_group_snapshot(123), (second, {2, 3, 4}))
        self.assertEqual(storage._preview_group_snapshot(123, {2, 4}), ("", 2, -1, 0, 1))
        key = storage.cascade_key((123, 456))
        storage._record_group_snapshot(key, "20261201", {"123:1", "456:1"})
        self.assertEqual(storage._record_group_snapshot(key, "20261202", {"123:1", "456:2"}),
                         ("20261202", 2, 0, 1, 1))
        self.assertEqual(len(storage._recent_group_stats(key, 7)), 2)
        storage.get_database().execute(
            "INSERT INTO group_daily_stats(group_id,day,total) VALUES (?,?,?)", (789, "20261201", 10))
        self.assertEqual(storage._record_group_snapshot(789, "20261202", {1, 2}),
                         ("20261202", 2, -8, None, None))

    def test_concurrent_duplicate_group_samples_preserve_original_members(self):
        storage._record_group_snapshot(123, "20261201", {1})
        with ThreadPoolExecutor(max_workers=4) as pool:
            rows = list(pool.map(lambda _: storage._record_group_snapshot(123, "20261202", {1, 2}), range(8)))
        self.assertTrue(all(row == ("20261202", 2, 1, 1, 0) for row in rows))

    def test_stale_cleanup_handles_more_than_100_ids(self):
        ids = {storage.open_session_sync(1000 + n, n) for n in range(105)}
        stale = storage.open_session_sync(999, 1)
        self.assertEqual(storage.close_stale_open_sessions_sync(ids, 10, "restart"), 1)
        self.assertIsNone(storage.get_open_session_sync(999))
        self.assertEqual(storage.get_database().execute("SELECT status FROM sessions WHERE id=?", (stale,)).fetchone(),
                         ("closed",))

    def test_existing_group_schema_upgraded_without_losing_rows(self):
        db = storage.get_database()
        db.execute("DROP TABLE group_daily_stats")
        db.execute("CREATE TABLE group_daily_stats(group_id INTEGER,day TEXT,total INTEGER,change INTEGER,"
                   "PRIMARY KEY(group_id,day))")
        db.execute("INSERT INTO group_daily_stats VALUES(1,'20261203',10,1)")
        storage.init_db_sync()
        self.assertEqual(db.execute("SELECT * FROM group_daily_stats").fetchall(),
                         [(1, "20261203", 10, 1, None, None, None)])


class D1Contract(SQLiteContract):
    def configure_backend(self):
        self.simulator = D1Simulator(self.path)
        patch("src.database.request.build_opener", return_value=self.simulator).start()
        patch.object(storage, "DB_PATH", None).start()
        patch.object(cfg, "STORAGE", {"backend": "d1", "d1": SETTINGS}).start()

    def test_explicit_local_db_override_uses_sqlite(self):
        with patch.object(storage, "DB_PATH", str(self.path)):
            self.assertIsInstance(storage.get_database(), SQLiteDatabase)


class BothContract(SQLiteContract):
    def configure_backend(self):
        self.path = Path(self.tmp.name) / "archive.db"
        self.cloud = Path(self.tmp.name) / "cloud.db"
        self.simulator = D1Simulator(self.cloud)
        patch("src.database.request.build_opener", return_value=self.simulator).start()
        patch.object(storage, "DB_PATH", None).start()
        patch.object(cfg, "ARCHIVE_DIR", self.tmp.name).start()
        patch.object(cfg, "STORAGE", {"backend": "both", "d1": SETTINGS}).start()

    def drain(self, db=None, limit=50):
        db = db or storage.get_database()
        for _ in range(100):
            if not db.pending_count():
                return db
            db.sync_once(storage._SCHEMA, limit=limit)
        self.fail("outbox did not drain")

    def assert_mirrored(self):
        local = SQLiteDatabase(str(self.path))
        remote = SQLiteDatabase(str(self.cloud))
        for table, columns in TABLES.items():
            names = ",".join(f'"{column}"' for column in columns)
            sql = f'SELECT {names} FROM "{table}"'
            self.assertEqual(migration.index_rows(local.execute(sql).fetchall(), KEYS[table]),
                             migration.index_rows(remote.execute(sql).fetchall(), KEYS[table]), table)

    def test_explicit_ids_snapshots_updates_deletes_and_small_batches(self):
        sid = storage.open_session_sync(123, 100)
        storage.record_events_sync(sid, [{"event_type": "audit", "time": 101},
                                         {"event_type": "audit", "time": 102}])
        self.test_friend_snapshots_and_report_delivery_idempotence()
        self.test_group_diff_duplicate_sample_cascade_and_legacy_baseline()
        storage.close_session_by_window_sync(sid, 100, 110, "done")
        self.drain(limit=2)
        self.assert_mirrored()
        self.assertEqual(SQLiteDatabase(str(self.cloud)).execute("SELECT count(*) FROM session_events").fetchone(), (2,))
        storage.cleanup_expired_sync(1, 100000)
        self.drain(limit=1)
        self.assert_mirrored()

    def test_atomic_rollback_and_ignored_duplicates_do_not_queue(self):
        sid = storage.open_session_sync(123, 100)
        storage.record_event_sync(sid, "msg", time=101, message_id=900)
        db = storage.get_database()
        count = db.pending_count()
        self.assertFalse(storage.record_event_sync(sid, "dup", time=102, message_id=900))
        self.assertEqual(db.pending_count(), count)
        with self.assertRaises(sqlite3.Error):
            db.batch([("UPDATE sessions SET status='closed' WHERE id=?", (sid,)),
                      ("INSERT INTO session_events(session_id,time,event_type) VALUES(9999,1,'bad')", ())])
        self.assertEqual(db.pending_count(), count)
        self.assertEqual(storage.get_open_session_sync(123), sid)
        self.drain(db)
        self.assert_mirrored()

    def test_offline_writes_restart_and_recovery(self):
        with patch("src.database.request.build_opener") as opener:
            opener.return_value.open.side_effect = URLError("offline")
            storage.init_db_sync()
            sid = storage.open_session_sync(123, 100)
            storage.record_event_sync(sid, "audit", time=101)
            self.assertEqual(storage.get_open_session_sync(123), sid)
            opener.assert_not_called()
            db = storage.get_database()
            with self.assertRaises(D1Error):
                db.sync_once(storage._SCHEMA)
            self.assertEqual(db.pending_count(), 2)
        storage.init_db_sync()
        restarted = storage.get_database()
        self.assertEqual(restarted.pending_count(), 2)
        self.drain(restarted)
        self.assert_mirrored()

    def test_existing_history_seeded_once_and_sqlite_mode_writes_captured(self):
        # 全新本地库先以 sqlite 模式运行，再启用 both，历史自动入队。
        path = Path(self.tmp.name) / "existing.db"
        with patch.object(storage, "DB_PATH", str(path)):
            storage.init_db_sync()
            sid = storage.open_session_sync(123, 100)
            storage.record_event_sync(sid, "audit", time=101)
        db = BothDatabase(str(path), SETTINGS)
        db.initialize_mirror()
        self.assertEqual(db.pending_count(), 2)
        db.initialize_mirror()
        self.assertEqual(db.pending_count(), 2)
        # 回到 sqlite 后原触发器仍捕获新增行，之后可再次切到 both 补齐。
        SQLiteDatabase(str(path)).execute("UPDATE sessions SET status='closed' WHERE id=?", (sid,))
        self.assertEqual(db.pending_count(), 3)
        self.drain(db)
        self.assertEqual(SQLiteDatabase(str(self.cloud)).execute("SELECT id,status FROM sessions").fetchone(), (sid, "closed"))

    def test_lost_response_after_commit_does_not_duplicate_null_message_ids(self):
        sid = storage.open_session_sync(123, 100)
        storage.record_events_sync(sid, [{"event_type": "audit", "time": 101},
                                         {"event_type": "audit", "time": 102}])
        db = storage.get_database()
        db._prepare_remote(storage._SCHEMA, db._state()[0])
        original = self.simulator.open

        def lost_response(req, *, timeout):
            response = original(req, timeout=timeout)
            if any(s["sql"].startswith('INSERT INTO "session_events"') for s in json.loads(req.data)["batch"]):
                response.close()
                raise URLError("committed but response lost")
            return response

        with patch.object(self.simulator, "open", side_effect=lost_response):
            with self.assertRaises(D1Error):
                db.sync_once(storage._SCHEMA)
        self.assertEqual(db.pending_count(), 3)
        self.drain(storage.get_database())
        self.assert_mirrored()
        self.assertEqual(SQLiteDatabase(str(self.cloud)).execute("SELECT count(*) FROM session_events").fetchone(), (2,))

    def test_lost_local_ack_after_parent_deletion_retries_without_fk_failure(self):
        sid = storage.open_session_sync(123, 100)
        storage.close_session_by_window_sync(sid, 100, 110, "done")
        db = self.drain()
        storage.record_event_sync(sid, "audit", time=101)
        storage.cleanup_expired_sync(1, 100000)
        with patch.object(db, "_acknowledge", side_effect=sqlite3.OperationalError("disk temporarily unavailable")):
            with self.assertRaises(sqlite3.Error):
                db.sync_once(storage._SCHEMA)
        self.assertEqual(db.pending_count(), 3)
        self.drain(db)
        self.assert_mirrored()

    def test_remote_failure_rolls_back_data_checkpoint_and_retains_queue(self):
        sid = storage.open_session_sync(123, 100)
        storage.record_event_sync(sid, "message", time=101, message_id=900)
        db = storage.get_database()
        db._prepare_remote(storage._SCHEMA, db._state()[0])
        remote = SQLiteDatabase(str(self.cloud))
        remote.batch([("INSERT INTO sessions(id,customer_uid,started_at) VALUES(999,1,1)", ()),
                      ("INSERT INTO session_events(id,session_id,time,event_type,message_id) VALUES(999,999,1,'conflict',900)", ())])
        with self.assertRaises(D1Error):
            db.sync_once(storage._SCHEMA)
        self.assertEqual(remote.execute("SELECT id FROM sessions WHERE id=?", (sid,)).fetchall(), [])
        self.assertEqual(remote.execute("SELECT last_seq FROM _notify_bridge_mirror").fetchone(), (0,))
        self.assertEqual(db.pending_count(), 2)
        remote.batch([("DELETE FROM session_events", ()), ("DELETE FROM sessions", ())])
        self.drain(db)
        self.assert_mirrored()

    def test_slow_http_does_not_block_local_writes_and_sync_workers_are_serialized(self):
        storage.open_session_sync(123, 100)
        db = storage.get_database()
        db._prepare_remote(storage._SCHEMA, db._state()[0])
        entered, release = threading.Event(), threading.Event()
        original = self.simulator.open

        def slow(req, *, timeout):
            if any(s["sql"].startswith('INSERT INTO "sessions"') for s in json.loads(req.data)["batch"]):
                entered.set()
                if not release.wait(10):
                    raise TimeoutError("test worker timed out")
            return original(req, timeout=timeout)

        with patch.object(self.simulator, "open", side_effect=slow), ThreadPoolExecutor(max_workers=3) as pool:
            sync = pool.submit(db.sync_once, storage._SCHEMA)
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(pool.submit(storage.open_session_sync, 456, 200).result(timeout=3), 2)
                self.assertEqual(pool.submit(storage.get_database().sync_once, storage._SCHEMA).result(timeout=3), 0)
            finally:
                release.set()
            sync.result(timeout=5)
        self.drain(db)
        self.assert_mirrored()

    def test_nonempty_or_other_owner_target_refused_and_local_target_bound(self):
        storage.open_session_sync(123, 100)
        from src.database import initialize_schema
        initialize_schema(D1Database(SETTINGS), storage._SCHEMA)
        remote = SQLiteDatabase(str(self.cloud))
        remote.execute("INSERT INTO sessions(customer_uid,started_at) VALUES(999,1)")
        db = storage.get_database()
        with self.assertRaises(D1Error):
            db.sync_once(storage._SCHEMA)
        self.assertEqual(remote.execute("SELECT customer_uid FROM sessions").fetchall(), [(999,)])
        self.assertEqual(db.pending_count(), 1)
        other = BothDatabase(str(self.path), {**SETTINGS, "database_id": "87654321-1234-1234-1234-123456789012"})
        with self.assertRaises(D1Error):
            other.initialize_mirror()
        remote.execute("DELETE FROM sessions")
        self.drain(db)
        remote.execute("UPDATE _notify_bridge_mirror SET owner='other'")
        storage.open_session_sync(456, 200)
        with self.assertRaises(D1Error):
            db.sync_once(storage._SCHEMA)
        self.assertEqual(db.pending_count(), 1)

    def test_remote_or_local_restore_sequence_regression_stops_sync(self):
        storage.open_session_sync(123, 100)
        db = self.drain()
        storage.open_session_sync(456, 200)
        remote = SQLiteDatabase(str(self.cloud))
        remote.execute("UPDATE _notify_bridge_mirror SET last_seq=0")
        with self.assertRaises(D1Error):
            db.sync_once(storage._SCHEMA)
        remote.execute("UPDATE _notify_bridge_mirror SET last_seq=999")
        with self.assertRaises(D1Error):
            db.sync_once(storage._SCHEMA)
        self.assertEqual(db.pending_count(), 1)

    def test_concurrent_local_writers_preserve_queue_order_and_ids(self):
        def record(n):
            sid = storage.open_session_sync(1000 + n, n)
            storage.record_events_sync(sid, [{"event_type": "audit", "time": n + 1},
                                             {"event_type": "audit", "time": n + 2}])
            return sid

        with ThreadPoolExecutor(max_workers=4) as pool:
            ids = list(pool.map(record, range(12)))
        self.assertEqual(len(set(ids)), 12)
        self.drain(limit=3)
        self.assert_mirrored()

    def test_background_worker_retries_and_propagates_cancellation(self):
        db = storage.get_database()
        waits = []

        async def sleep(delay):
            waits.append(delay)
            if len(waits) == 3:
                raise asyncio.CancelledError

        with patch.object(storage, "get_database", return_value=db), \
                patch.object(db, "sync_once", side_effect=[D1Error("offline"), 1, 0]) as sync, \
                patch.object(storage.asyncio, "sleep", side_effect=sleep):
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(storage.mirror_sync_loop())
        self.assertEqual(waits, [60, 0.1, 5])
        self.assertEqual(sync.call_count, 3)


class D1TransportTests(unittest.TestCase):
    def test_http_and_network_errors_are_redacted_without_retry(self):
        for error in (HTTPError("url", 403, "secret SQL", None, None), URLError("test-token-never-log")):
            with self.subTest(error=type(error).__name__), patch("src.database.request.build_opener") as opener:
                opener.return_value.open.side_effect = error
                with self.assertRaises(D1Error) as caught:
                    D1Database(SETTINGS).execute("SELECT ?", ("private text",))
                self.assertNotIn("secret", str(caught.exception))
                self.assertNotIn("test-token", str(caught.exception))
                self.assertEqual(opener.return_value.open.call_count, 1)

    def test_invalid_response_cannot_look_like_success(self):
        for payload in (b"not-json", b'{"success":true,"result":[]}',
                        b'{"success":false,"errors":[{"message":"secret"}]}',
                        b'{"success":true,"result":[{"success":false}]}'):
            with self.subTest(payload=payload), patch("src.database.request.build_opener") as opener:
                opener.return_value.open.return_value = io.BytesIO(payload)
                with self.assertRaises(D1Error) as caught:
                    D1Database(SETTINGS).execute("SELECT 1")
                self.assertNotIn("secret", str(caught.exception))

    def test_d1_limits_and_unsafe_integer_rejected_before_network(self):
        with patch("src.database.request.build_opener") as opener:
            for sql, params in (("SELECT 1", tuple(range(101))), ("x" * 100001, ()),
                                ("SELECT ?", (2**60,)), ("SELECT ?", (float("nan"),)),
                                ("SELECT ?", ({"invalid": "unserialized"},))):
                with self.assertRaises(D1Error):
                    D1Database(SETTINGS).execute(sql, params)
            opener.assert_not_called()


class ConfigurationTests(unittest.TestCase):
    def test_default_env_credentials_validation_and_restart_required(self):
        self.assertEqual(normalize_storage_config(None), {"backend": "sqlite"})
        with patch.dict(os.environ, {"CLOUDFLARE_ACCOUNT_ID": SETTINGS["account_id"],
                                     "CLOUDFLARE_D1_DATABASE_ID": SETTINGS["database_id"],
                                     "CLOUDFLARE_API_TOKEN": SETTINGS["api_token"]}):
            self.assertEqual(normalize_storage_config({"backend": "d1"})["d1"], SETTINGS)
            self.assertEqual(normalize_storage_config({"backend": "both"}), {"backend": "both", "d1": SETTINGS})
        for settings in ({"backend": "bad"}, {"backend": "d1", "d1": {**SETTINGS, "account_id": "../bad"}},
                         {"backend": "d1", "d1": {**SETTINGS, "timeout_seconds": float("inf")}}):
            with self.assertRaises(ValueError):
                normalize_storage_config(settings)
        current = copy.deepcopy(cfg.config)
        candidate = copy.deepcopy(current)
        candidate["storage"] = {"backend": "d1", "d1": SETTINGS}
        try:
            changes = cfg._apply_config(candidate, initial=False)
            self.assertIn("storage", changes)
            self.assertEqual(cfg.STORAGE, {"backend": "sqlite"})
        finally:
            cfg._apply_config(current, initial=True)


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.source = Path(self.tmp.name) / "source.db"
        self.target = Path(self.tmp.name) / "target.db"
        local = SQLiteDatabase(str(self.source))
        from src.database import initialize_schema
        initialize_schema(local, storage._SCHEMA)
        local.execute("INSERT INTO sessions(id,customer_uid,status,started_at) VALUES(?,?,?,?)", (42, 123, "open", 100))
        local.execute("INSERT INTO session_events(id,session_id,time,event_type,message_id,payload) VALUES(?,?,?,?,?,?)",
                      (51, 42, 101, "message", 900, '{"text":"中文"}'))
        local.execute("INSERT INTO friend_daily_stats VALUES(?,?,?,?,?,?)", ("20261203", 1, 0, 2, "[1,2]", 0))
        local.execute("INSERT INTO group_daily_stats VALUES(?,?,?,?,?,?,?)", ("cascade-sum:1,2", "20261203", 2, 0, 1, 1, '["1:1","2:2"]'))
        self.simulator = D1Simulator(self.target)
        self.addCleanup(patch.stopall)
        patch("src.database.request.build_opener", return_value=self.simulator).start()
        self.db = D1Database(SETTINGS)

    def test_dry_run_then_full_migration_and_restart_preserve_ids(self):
        data = migration.source_rows(self.source)
        report = migration.migrate(self.db, data, dry_run=True)
        self.assertTrue(report["dry_run"])
        self.assertEqual(self.db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(), [])
        report = migration.migrate(self.db, data, dry_run=False)
        self.assertTrue(report["verified"])
        self.assertEqual(self.db.execute("SELECT id,session_id FROM session_events").fetchall(), [(51, 42)])
        self.assertEqual(migration.migrate(self.db, data, dry_run=False)["sha256"], report["sha256"])
        next_id = self.db.execute("INSERT INTO sessions(customer_uid,started_at) VALUES(?,?)", (124, 200)).lastrowid
        self.assertGreater(next_id, 42)
        with self.assertRaises(ValueError):
            migration.migrate(self.db, data, dry_run=False)

    def test_conflict_rejected_before_event_data_written(self):
        from src.database import initialize_schema
        initialize_schema(self.db, storage._SCHEMA)
        self.db.execute("INSERT INTO sessions(id,customer_uid,started_at) VALUES(?,?,?)", (42, 999, 100))
        with self.assertRaises(ValueError):
            migration.migrate(self.db, migration.source_rows(self.source), dry_run=False)
        self.assertEqual(self.db.execute("SELECT count(*) FROM session_events").fetchone(), (0,))

    def test_legacy_group_columns_are_mapped_to_null(self):
        c = sqlite3.connect(self.source)
        try:
            c.execute("DROP TABLE group_daily_stats")
            c.execute("CREATE TABLE group_daily_stats(group_id INTEGER,day TEXT,total INTEGER,change INTEGER)")
            c.execute("INSERT INTO group_daily_stats VALUES(1,'20261203',10,1)")
            c.commit()
        finally:
            c.close()
        rows = migration.source_rows(self.source)["group_daily_stats"]
        self.assertEqual(rows, [(1, "20261203", 10, 1, None, None, None)])

    def test_interrupted_import_resumes_with_identical_existing_rows(self):
        data = migration.source_rows(self.source)
        execute_batch = self.db.batch
        failed = False

        def interrupt(statements):
            nonlocal failed
            if statements and statements[0][0].startswith('INSERT INTO "session_events"') and not failed:
                failed = True
                raise D1Error("interrupted")
            return execute_batch(statements)

        with patch.object(self.db, "batch", side_effect=interrupt):
            with self.assertRaises(D1Error):
                migration.migrate(self.db, data, dry_run=False)
        self.assertEqual(self.db.execute("SELECT count(*) FROM sessions").fetchone(), (1,))
        self.assertEqual(self.db.execute("SELECT count(*) FROM session_events").fetchone(), (0,))
        self.assertTrue(migration.migrate(self.db, data, dry_run=False)["verified"])

    def test_source_snapshot_includes_committed_wal_without_changing_live_database(self):
        conn = sqlite3.connect(self.source)
        try:
            conn.execute("pragma journal_mode=wal")
            conn.execute("pragma wal_autocheckpoint=0")
            conn.execute("INSERT INTO sessions(id,customer_uid,started_at) VALUES(43,125,200)")
            conn.commit()
            conn.execute("INSERT INTO sessions(id,customer_uid,started_at) VALUES(44,126,300)")
            rows = migration.source_rows(self.source)["sessions"]
            self.assertEqual({row[0] for row in rows}, {42, 43})
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
