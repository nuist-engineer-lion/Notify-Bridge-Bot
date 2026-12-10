"""单活 SQLite / D1 双向同步：本地待上传修改优先，空本地库启动时从云端恢复。

本地 outbox 与云端变更日志各自随业务事务提交；回拉不产生新的 outbox。
恢复会轮换 writer，隔离旧实例的上传。网络请求不持有本地业务写锁（启动恢复除外）。
"""

from contextlib import contextmanager
import json
import logging
import os
import sqlite3
import tempfile
import uuid

from .database import D1Database, D1Error, SQLiteDatabase, Statement, initialize_schema

log = logging.getLogger("Notify-Bridge-Bot.persistence.mirror")

TABLES = {
    "sessions": ("id", "customer_uid", "status", "started_at", "ended_at", "duration", "close_reason"),
    "session_events": ("id", "session_id", "time", "event_type", "actor_uid", "message_id", "payload"),
    "friend_daily_stats": ("day", "added", "removed", "total", "friend_ids", "pending"),
    "group_daily_stats": ("group_id", "day", "total", "change", "added", "removed", "member_ids"),
    "morning_report_deliveries": ("day", "group_id"),
    "repair_records": ("document_id", "sheet_id", "view_id", "record_id", "customer_qq",
                       "submitted_at_ms", "technician_name", "values_json", "visible"),
    "repair_sources": ("source_url", "document_id", "sheet_id", "view_id", "revision", "fields_json", "scheduled_for"),
    "repair_complaints": ("message_id", "customer_qq", "complaint_at_ms", "document_id", "sheet_id",
                          "view_id", "record_id", "technician_name", "technician_qq"),
}
KEYS = {"sessions": 1, "session_events": 1, "friend_daily_stats": 1,
        "group_daily_stats": 2, "morning_report_deliveries": 2,
        "repair_records": 4, "repair_sources": 1, "repair_complaints": 1}


def _upsert(table: str) -> str:
    columns = TABLES[table]
    keys = columns[:KEYS[table]]
    updates = ",".join(f'"{col}"=excluded."{col}"' for col in columns[len(keys):])
    action = f"DO UPDATE SET {updates}" if updates else "DO NOTHING"
    return (f'INSERT INTO "{table}"({",".join(columns)}) '
            f'VALUES({",".join("?" for _ in columns)}) '
            f'ON CONFLICT({",".join(keys)}) {action}')


def _triggers(table: str, *, remote: bool) -> list[Statement]:
    columns = TABLES[table]
    destination = "_notify_bridge_changes" if remote else "_d1_outbox"
    prefix = "_notify_bridge" if remote else "_d1"
    extra_columns = ",origin" if remote else ""
    extra_values = ",(SELECT origin FROM _notify_bridge_sync_context WHERE id=1)" if remote else ""
    condition = "" if remote else " WHEN (SELECT pulling FROM _d1_mirror_state WHERE id=1)=0"
    statements = []
    for event, alias, op in (("INSERT", "NEW", "upsert"), ("UPDATE", "NEW", "upsert"),
                             ("DELETE", "OLD", "delete")):
        name = f"{prefix}_{table}_{event.lower()}"
        values = ",".join(f'{alias}."{col}"' for col in columns)
        remove_old = ""
        if event == "UPDATE":
            changed = " OR ".join(f'OLD."{c}" IS NOT NEW."{c}"' for c in columns[:KEYS[table]])
            old = ",".join(f'OLD."{col}"' for col in columns)
            remove_old = (f"INSERT INTO {destination}(table_name,op,row_json{extra_columns}) "
                          f"SELECT '{table}','delete',json_array({old}){extra_values} WHERE {changed};")
        if not remote:
            statements.append((f'DROP TRIGGER IF EXISTS "{name}"', ()))
        statements.append((
            f'CREATE TRIGGER IF NOT EXISTS "{name}" AFTER {event} ON "{table}"{condition} BEGIN '
            f"{remove_old} INSERT INTO {destination}(table_name,op,row_json{extra_columns}) "
            f"VALUES('{table}','{op}',json_array({values}){extra_values}); END", ()))
    return statements


class BothDatabase(SQLiteDatabase):
    def __init__(self, path: str, settings: dict):
        super().__init__(path)
        self.remote = D1Database(settings)
        self.target = f"{settings['account_id'].lower()}/{settings['database_id'].lower()}"
        self._remote_ready = False

    def initialize_mirror(self, schema: str) -> None:
        """升级本地事务队列；首次空库必须完成云端检查/恢复后才允许业务启动。"""
        conn = sqlite3.connect(self.path, timeout=30)
        try:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("CREATE TABLE IF NOT EXISTS _d1_mirror_state ("
                             "id INTEGER PRIMARY KEY CHECK(id=1), owner TEXT NOT NULL, "
                             "target TEXT NOT NULL, acked_seq INTEGER NOT NULL DEFAULT 0)")
                conn.execute("CREATE TABLE IF NOT EXISTS _d1_outbox ("
                             "seq INTEGER PRIMARY KEY AUTOINCREMENT, table_name TEXT NOT NULL, "
                             "op TEXT NOT NULL, row_json TEXT NOT NULL)")
                existing = {row[1] for row in conn.execute("PRAGMA table_info(_d1_mirror_state)")}
                for column, kind in (("writer", "TEXT NOT NULL DEFAULT ''"),
                                     ("pulled_seq", "INTEGER NOT NULL DEFAULT 0"),
                                     ("pulling", "INTEGER NOT NULL DEFAULT 0"),
                                     ("needs_snapshot", "INTEGER NOT NULL DEFAULT 1"),
                                     ("bootstrap", "INTEGER NOT NULL DEFAULT 0")):
                    if column not in existing:
                        conn.execute(f"ALTER TABLE _d1_mirror_state ADD COLUMN {column} {kind}")
                state = conn.execute("SELECT owner,target FROM _d1_mirror_state WHERE id=1").fetchone()
                if state and state[1] != self.target:
                    raise D1Error("both 的 SQLite 已绑定其他 D1；请保留原配置，勿直接改目标数据库")
                if not state:
                    empty = not any(conn.execute(f'SELECT 1 FROM "{table}" LIMIT 1').fetchone()
                                    for table in TABLES)
                    conn.execute("INSERT INTO _d1_mirror_state(id,owner,target,bootstrap) VALUES(1,?,?,?)",
                                 (str(uuid.uuid4()), self.target, int(empty)))
                conn.execute("UPDATE _d1_mirror_state SET writer=? WHERE id=1 AND writer=''",
                             (str(uuid.uuid4()),))
                triggers = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
                for table, columns in TABLES.items():
                    for sql, params in _triggers(table, remote=False):
                        conn.execute(sql, params)
                    if not state or f"_d1_{table}_insert" not in triggers:
                        values = ",".join(f'"{col}"' for col in columns)
                        order = ",".join(f'"{col}"' for col in columns[:KEYS[table]])
                        conn.execute("INSERT INTO _d1_outbox(table_name,op,row_json) "
                                     f"SELECT '{table}','upsert',json_array({values}) FROM \"{table}\" ORDER BY {order}")
        finally:
            conn.close()
        if self.execute("SELECT bootstrap FROM _d1_mirror_state WHERE id=1").fetchone()[0]:
            log.info("本地库尚未初始化，正在检查 D1 并恢复业务数据；完成前不处理消息")
            self._bootstrap(schema)
            log.info("D1 恢复完成，当前实例已取得同步写入权")

    def pending_count(self) -> int:
        return self.execute("SELECT count(*) FROM _d1_outbox").fetchone()[0]

    def _state(self) -> tuple:
        state = self.execute("SELECT owner,target,acked_seq FROM _d1_mirror_state WHERE id=1").fetchone()
        if not state or state[1] != self.target:
            raise D1Error("both 的本地同步标识缺失或目标不匹配；请核对数据库和配置")
        return state

    def _initialize_remote(self, schema: str) -> None:
        initialize_schema(self.remote, schema)
        self.remote.execute("CREATE TABLE IF NOT EXISTS _notify_bridge_mirror ("
                            "id INTEGER PRIMARY KEY CHECK(id=1), owner TEXT NOT NULL, "
                            "last_seq INTEGER NOT NULL, writer TEXT NOT NULL DEFAULT '')")
        columns = {row[1] for row in self.remote.execute("PRAGMA table_info(_notify_bridge_mirror)")}
        if "writer" not in columns:
            self.remote.execute("ALTER TABLE _notify_bridge_mirror ADD COLUMN writer TEXT NOT NULL DEFAULT ''")
        statements = [
            ("CREATE TABLE IF NOT EXISTS _notify_bridge_changes ("
             "seq INTEGER PRIMARY KEY AUTOINCREMENT, table_name TEXT NOT NULL, "
             "op TEXT NOT NULL, row_json TEXT NOT NULL, origin TEXT NOT NULL)", ()),
            ("CREATE TABLE IF NOT EXISTS _notify_bridge_sync_context ("
             "id INTEGER PRIMARY KEY CHECK(id=1), origin TEXT NOT NULL)", ()),
            ("INSERT OR IGNORE INTO _notify_bridge_sync_context(id,origin) VALUES(1,'')", ()),
        ]
        for table in TABLES:
            statements.extend(_triggers(table, remote=True))
        # 日志和所有触发器原子安装，升级前的云端改动由首次全量核对接收。
        self.remote.batch(statements)

    def _prepare_remote(self, schema: str, owner: str) -> None:
        self._initialize_remote(schema)
        writer = self.execute("SELECT writer FROM _d1_mirror_state WHERE id=1").fetchone()[0]
        empty = " AND ".join(f'NOT EXISTS (SELECT 1 FROM "{table}" LIMIT 1)' for table in TABLES)
        results = self.remote.batch([
            ("INSERT OR IGNORE INTO _notify_bridge_mirror(id,owner,last_seq,writer) "
             f"SELECT 1,?,0,? WHERE {empty}", (owner, writer)),
            ("UPDATE _notify_bridge_mirror SET writer=? WHERE id=1 AND owner=? AND writer=''", (writer, owner)),
            ("SELECT owner,writer FROM _notify_bridge_mirror WHERE id=1", ()),
        ])
        if results[-1].fetchone() != (owner, writer):
            raise D1Error("D1 属于其他本地库或已由灾备实例接管；停止旧实例，使用空本地库恢复")
        self._remote_ready = True

    def _marker(self) -> tuple:
        row = self.remote.execute(
            "SELECT owner,last_seq,writer,coalesce((SELECT seq FROM sqlite_sequence "
            "WHERE name='_notify_bridge_changes'),0) FROM _notify_bridge_mirror WHERE id=1"
        ).fetchone()
        if not row:
            raise D1Error("D1 同步标识缺失；停止同步以免覆盖数据")
        return row

    @contextmanager
    def _snapshot(self, schema: str):
        """分页下载到临时库；首尾日志水位一致才接收，避免跨请求的混合快照。"""
        marker = self._marker()
        with tempfile.TemporaryDirectory(prefix="notifybot-d1-restore-") as directory:
            path = os.path.join(directory, "snapshot.db")
            snapshot = SQLiteDatabase(path)
            initialize_schema(snapshot, schema)
            for table, columns in TABLES.items():
                keys = columns[:KEYS[table]]
                last = None
                while True:
                    where = "" if last is None else f'WHERE ({",".join(keys)}) > ({",".join("?" for _ in keys)})'
                    rows = self.remote.execute(
                        f'SELECT {",".join(columns)} FROM "{table}" {where} '
                        f'ORDER BY {",".join(keys)} LIMIT 100', () if last is None else last,
                    ).fetchall()
                    if not rows:
                        break
                    if any(value is None for value in rows[-1][:len(keys)]):
                        raise D1Error("D1 业务表包含空主键，无法可靠恢复")
                    snapshot.batch([(_upsert(table), row) for row in rows])
                    last = rows[-1][:len(keys)]
            sequences = self.remote.execute(
                "SELECT name,seq FROM sqlite_sequence WHERE name IN ('sessions','session_events')"
            ).fetchall()
            for table, seq in sequences:
                snapshot.batch([("DELETE FROM sqlite_sequence WHERE name=?", (table,)),
                                ("INSERT INTO sqlite_sequence(name,seq) VALUES(?,?)", (table, seq))])
            if self._marker() != marker:
                raise D1Error("D1 在下载期间发生变更，稍后重试一致性快照")
            yield path, marker

    def _bootstrap(self, schema: str) -> None:
        """空本地库恢复并轮换 writer；旧磁盘即使重新上线也无法继续上传。"""
        self._initialize_remote(schema)
        owner, _, _ = self._state()
        writer = self.execute("SELECT writer FROM _d1_mirror_state WHERE id=1").fetchone()[0]
        self.remote.execute("INSERT OR IGNORE INTO _notify_bridge_mirror(id,owner,last_seq,writer) "
                            "VALUES(1,?,0,?)", (owner, writer))
        with self._snapshot(schema) as (path, marker):
            remote_owner, remote_seq, old_writer, journal_seq = marker
            result = self.remote.batch([
                ("UPDATE _notify_bridge_mirror SET owner=?,writer=? WHERE id=1 AND owner=? AND last_seq=? "
                 "AND writer=? AND coalesce((SELECT seq FROM sqlite_sequence "
                 "WHERE name='_notify_bridge_changes'),0)=?",
                 (owner, writer, remote_owner, remote_seq, old_writer, journal_seq)),
                ("SELECT owner,last_seq,writer FROM _notify_bridge_mirror WHERE id=1", ()),
            ])
            if result[0].rowcount != 1 or result[-1].fetchone() != (owner, remote_seq, writer):
                raise D1Error("D1 在灾备接管时发生变更，恢复未完成，请重试")
            self._apply_snapshot(path, (owner, remote_seq, writer, journal_seq), bootstrap=True)

    def _pending_keys(self, conn) -> set[tuple]:
        return {(table, *json.loads(encoded)[:KEYS[table]]) for table, encoded in conn.execute(
            "SELECT table_name,row_json FROM _d1_outbox")}

    @contextmanager
    def _pull_transaction(self):
        conn = sqlite3.connect(self.path, timeout=30)
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("PRAGMA defer_foreign_keys=ON")
                conn.execute("UPDATE _d1_mirror_state SET pulling=1 WHERE id=1")
                yield conn
                conn.execute("UPDATE _d1_mirror_state SET pulling=0 WHERE id=1")
        except sqlite3.IntegrityError:
            raise D1Error("D1 回拉与本地数据存在外键或唯一键冲突；本地事务已回滚，请核对冲突") from None
        finally:
            conn.close()

    def _apply_snapshot(self, path: str, marker: tuple, *, bootstrap: bool = False) -> None:
        source = sqlite3.connect(path)
        try:
            with self._pull_transaction() as conn:
                pending = self._pending_keys(conn)
                if bootstrap and pending:
                    raise D1Error("恢复期间出现本地写入，拒绝覆盖；请停止机器人后重试")
                # 删除按子表到父表处理；未上传的本地修改和删除均受保护。
                for table in reversed(TABLES):
                    keys = TABLES[table][:KEYS[table]]
                    remote_keys = set(source.execute(f'SELECT {",".join(keys)} FROM "{table}"'))
                    local_keys = conn.execute(f'SELECT {",".join(keys)} FROM "{table}"').fetchall()
                    for key in local_keys:
                        if key not in remote_keys and (table, *key) not in pending:
                            where = " AND ".join(f'"{col}" IS ?' for col in keys)
                            conn.execute(f'DELETE FROM "{table}" WHERE {where}', key)
                for table, columns in TABLES.items():
                    for row in source.execute(f'SELECT {",".join(columns)} FROM "{table}"'):
                        if (table, *row[:KEYS[table]]) not in pending:
                            conn.execute(_upsert(table), row)
                for table, seq in source.execute("SELECT name,seq FROM sqlite_sequence"):
                    current = conn.execute("SELECT seq FROM sqlite_sequence WHERE name=?", (table,)).fetchone()
                    conn.execute("DELETE FROM sqlite_sequence WHERE name=?", (table,))
                    conn.execute("INSERT INTO sqlite_sequence(name,seq) VALUES(?,?)",
                                 (table, max(seq, current[0] if current else 0)))
                conn.execute("UPDATE _d1_mirror_state SET pulled_seq=?,needs_snapshot=0 WHERE id=1", (marker[3],))
                if bootstrap:
                    conn.execute("UPDATE _d1_mirror_state SET owner=?,acked_seq=?,bootstrap=0 WHERE id=1",
                                 (marker[0], marker[1]))
                    conn.execute("DELETE FROM sqlite_sequence WHERE name='_d1_outbox'")
                    conn.execute("INSERT INTO sqlite_sequence(name,seq) VALUES('_d1_outbox',?)", (marker[1],))
        finally:
            source.close()

    def _pull(self, highwater: int, limit: int) -> tuple[int, bool]:
        cursor = self.execute("SELECT pulled_seq FROM _d1_mirror_state WHERE id=1").fetchone()[0]
        if cursor > highwater:
            raise D1Error("D1 变更日志发生回退；请停止实例并从一致备份恢复")
        rows = self.remote.execute(
            "SELECT seq,table_name,op,row_json,origin FROM _notify_bridge_changes "
            "WHERE seq>? AND seq<=? ORDER BY seq LIMIT ?", (cursor, highwater, limit),
        ).fetchall() if cursor < highwater else []
        if cursor < highwater and (not rows or any(row[0] != cursor + i + 1 for i, row in enumerate(rows))):
            raise D1Error("D1 变更日志缺失，停止同步；请从空本地库重新恢复")
        if rows:
            with self._pull_transaction() as conn:
                pending = self._pending_keys(conn)
                for seq, table, op, encoded, _origin in rows:
                    if table not in TABLES or op not in ("delete", "upsert"):
                        raise D1Error("D1 变更日志包含未知表或操作")
                    try:
                        values = json.loads(encoded)
                    except (ValueError, TypeError):
                        raise D1Error("D1 变更日志包含无效行数据") from None
                    if not isinstance(values, list) or len(values) != len(TABLES[table]):
                        raise D1Error("D1 变更日志行结构与本地表不匹配")
                    keys = values[:KEYS[table]]
                    # 自己上传的日志也要按顺序回放：上传前可能插入了新的云端修改。
                    # 跳过自己的日志会留下较旧的云端值；仍在 outbox 的键才应受保护。
                    if (table, *keys) in pending:
                        continue
                    if op == "delete":
                        where = " AND ".join(f'"{col}" IS ?' for col in TABLES[table][:KEYS[table]])
                        conn.execute(f'DELETE FROM "{table}" WHERE {where}', keys)
                    else:
                        conn.execute(_upsert(table), values)
                conn.execute("UPDATE _d1_mirror_state SET pulled_seq=? WHERE id=1", (rows[-1][0],))
        return len(rows), not rows or rows[-1][0] == highwater

    def sync_once(self, schema: str, *, limit: int = 50) -> int:
        """同步至多一个批次。错误保留队列，网络结果未知时也可安全再次调用。"""
        if not 1 <= limit <= 50:
            raise ValueError("同步批次大小须为 1..50")
        # 独立文件锁自动随连接/进程退出释放；不阻塞业务库的本地写入。
        lock = sqlite3.connect(self.path + ".d1-sync-lock", timeout=0)
        try:
            try:
                lock.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                    return 0
                raise
            owner, _, acked = self._state()
            writer, needs_snapshot, bootstrap = self.execute(
                "SELECT writer,needs_snapshot,bootstrap FROM _d1_mirror_state WHERE id=1").fetchone()
            if bootstrap:
                raise D1Error("本地恢复未完成，不允许后台同步或业务写入")
            if not self._remote_ready:
                self._prepare_remote(schema, owner)
            marker = self._marker()
            if marker[0] != owner or marker[2] != writer:
                raise D1Error("D1 写入权已由其他实例接管；请停止旧实例并从空本地库恢复")
            remote_seq = marker[1]
            maximum = self.execute("SELECT coalesce(max(seq),?) FROM _d1_outbox", (acked,)).fetchone()[0]
            if not acked <= remote_seq <= maximum:
                raise D1Error("D1/SQLite 同步序号回退或越界；暂停同步，恢复后请重新建立镜像")
            # 处理上次远端成功、本地尚未确认就退出的情况。
            if remote_seq > acked:
                self._acknowledge(remote_seq)
            if needs_snapshot:
                with self._snapshot(schema) as (path, marker):
                    if marker[0] != owner or marker[1] != remote_seq or marker[2] != writer:
                        raise D1Error("D1 写入权或同步序号发生变化，停止本次核对")
                    self._apply_snapshot(path, marker)
            pulled, caught_up = self._pull(marker[3], limit)
            if not caught_up:
                return pulled
            queued = self.execute("SELECT seq,table_name,op,row_json FROM _d1_outbox ORDER BY seq LIMIT ?",
                                  (limit,)).fetchall()
            if not queued:
                return pulled + remote_seq - acked
            end = queued[-1][0]
            guard = "EXISTS (SELECT 1 FROM _notify_bridge_mirror WHERE id=1 AND owner=? AND last_seq=? AND writer=?)"
            statements = [("UPDATE _notify_bridge_sync_context SET origin=? WHERE id=1", (writer,))]
            for _, table, op, encoded in queued:
                columns = TABLES[table]
                keys = columns[:KEYS[table]]
                values = json.loads(encoded)
                if op == "delete":
                    where = " AND ".join(f'"{col}" IS ?' for col in keys)
                    statements.append((f'DELETE FROM "{table}" WHERE {where} AND {guard}',
                                       (*values[:len(keys)], owner, remote_seq, writer)))
                else:
                    names = ",".join(f'"{col}"' for col in columns)
                    conflicts = ",".join(f'"{col}"' for col in keys)
                    updates = ",".join(f'"{col}"=excluded."{col}"' for col in columns[len(keys):])
                    action = f"DO UPDATE SET {updates}" if updates else "DO NOTHING"
                    placeholders = ",".join("?" for _ in columns)
                    statements.append((f'INSERT INTO "{table}"({names}) SELECT {placeholders} WHERE {guard} '
                                       f'ON CONFLICT({conflicts}) {action}', (*values, owner, remote_seq, writer)))
            statements.extend([
                ("UPDATE _notify_bridge_mirror SET last_seq=? WHERE id=1 AND owner=? AND last_seq=? AND writer=?",
                 (end, owner, remote_seq, writer)),
                ("UPDATE _notify_bridge_sync_context SET origin='' WHERE id=1", ()),
                ("SELECT owner,last_seq,writer FROM _notify_bridge_mirror WHERE id=1", ()),
            ])
            result = self.remote.batch(statements)
            if result[-1].fetchone() != (owner, end, writer):
                raise D1Error("D1 镜像批次确认失败；保留本地待同步记录")
            self._acknowledge(end)
            return pulled + len(queued) + remote_seq - acked
        finally:
            lock.close()

    def _acknowledge(self, seq: int) -> None:
        self.batch([
            ("DELETE FROM _d1_outbox WHERE seq<=?", (seq,)),
            ("UPDATE _d1_mirror_state SET acked_seq=? WHERE id=1", (seq,)),
        ])
