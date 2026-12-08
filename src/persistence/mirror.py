"""本地 SQLite 为权威源，事务 outbox 经有序、可重试批次同步到专用 D1。

业务线程从不访问网络。触发器与业务写入同事务，远端 checkpoint 与镜像写入同批次。
跨进程同步锁使用独立 SQLite 文件，不持有业务库的写锁等待 HTTP。
"""

import json
import sqlite3
import uuid

from .database import D1Database, D1Error, SQLiteDatabase, initialize_schema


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


class BothDatabase(SQLiteDatabase):
    def __init__(self, path: str, settings: dict):
        super().__init__(path)
        self.remote = D1Database(settings)
        self.target = f"{settings['account_id'].lower()}/{settings['database_id'].lower()}"
        self._remote_ready = False

    def initialize_mirror(self) -> None:
        """首次附加时，原子安装触发器并将全部历史行入队；不要求 D1 在线。"""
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
                state = conn.execute("SELECT owner,target FROM _d1_mirror_state WHERE id=1").fetchone()
                if state and state[1] != self.target:
                    raise D1Error("both 的 SQLite 已绑定其他 D1；请保留原配置，勿直接改目标数据库")
                if not state:
                    conn.execute("INSERT INTO _d1_mirror_state(id,owner,target) VALUES(1,?,?)",
                                 (str(uuid.uuid4()), self.target))
                triggers = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
                for table, columns in TABLES.items():
                    for event, alias, op in (("INSERT", "NEW", "upsert"), ("UPDATE", "NEW", "upsert"),
                                             ("DELETE", "OLD", "delete")):
                        values = ",".join(f'{alias}."{col}"' for col in columns)
                        # 若主键本身变化，先移除旧键；普通 UPDATE 不删除父行，避免破坏外键。
                        remove_old = ""
                        if event == "UPDATE":
                            changed_key = " OR ".join(f'OLD."{c}" IS NOT NEW."{c}"'
                                                      for c in columns[:KEYS[table]])
                            old_values = ",".join(f'OLD."{col}"' for col in columns)
                            remove_old = ("INSERT INTO _d1_outbox(table_name,op,row_json) "
                                          f"SELECT '{table}','delete',json_array({old_values}) WHERE {changed_key};")
                        conn.execute(f'CREATE TRIGGER IF NOT EXISTS "_d1_{table}_{event.lower()}" '
                                     f'AFTER {event} ON "{table}" BEGIN {remove_old} '
                                     "INSERT INTO _d1_outbox(table_name,op,row_json) "
                                     f"VALUES('{table}','{op}',json_array({values})); END")
                    if not state or f"_d1_{table}_insert" not in triggers:
                        values = ",".join(f'"{col}"' for col in columns)
                        order = ",".join(f'"{col}"' for col in columns[:KEYS[table]])
                        conn.execute("INSERT INTO _d1_outbox(table_name,op,row_json) "
                                     f"SELECT '{table}','upsert',json_array({values}) FROM \"{table}\" ORDER BY {order}")
        finally:
            conn.close()

    def pending_count(self) -> int:
        return self.execute("SELECT count(*) FROM _d1_outbox").fetchone()[0]

    def _state(self) -> tuple:
        state = self.execute("SELECT owner,target,acked_seq FROM _d1_mirror_state WHERE id=1").fetchone()
        if not state or state[1] != self.target:
            raise D1Error("both 的本地同步标识缺失或目标不匹配；请核对数据库和配置")
        return state

    def _prepare_remote(self, schema: str, owner: str) -> None:
        initialize_schema(self.remote, schema)
        # 首次认领仅允许空业务库，避免覆盖其他实例或纯 D1 模式已有的数据。
        empty = " AND ".join(f'NOT EXISTS (SELECT 1 FROM "{table}" LIMIT 1)' for table in TABLES)
        results = self.remote.batch([
            ("CREATE TABLE IF NOT EXISTS _notify_bridge_mirror ("
             "id INTEGER PRIMARY KEY CHECK(id=1), owner TEXT NOT NULL, last_seq INTEGER NOT NULL)", ()),
            ("INSERT OR IGNORE INTO _notify_bridge_mirror(id,owner,last_seq) "
             f"SELECT 1,?,0 WHERE {empty}", (owner,)),
            ("SELECT owner FROM _notify_bridge_mirror WHERE id=1", ()),
        ])
        if results[-1].fetchone() != (owner,):
            raise D1Error("both 的 D1 已有业务数据或属于其他 SQLite；请使用新的专用空 D1 数据库")
        self._remote_ready = True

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
            if not self.pending_count():
                return 0
            if not self._remote_ready:
                self._prepare_remote(schema, owner)
            row = self.remote.execute("SELECT owner,last_seq FROM _notify_bridge_mirror WHERE id=1").fetchone()
            if not row or row[0] != owner:
                raise D1Error("D1 镜像标识不匹配；暂停同步，请核对云端数据库")
            remote_seq = row[1]
            maximum = self.execute("SELECT coalesce(max(seq),?) FROM _d1_outbox", (acked,)).fetchone()[0]
            if not acked <= remote_seq <= maximum:
                raise D1Error("D1/SQLite 同步序号回退或越界；暂停同步，恢复后请重新建立镜像")
            # 处理上次远端成功、本地尚未确认就退出的情况。
            if remote_seq > acked:
                self._acknowledge(remote_seq)
            queued = self.execute("SELECT seq,table_name,op,row_json FROM _d1_outbox ORDER BY seq LIMIT ?",
                                  (limit,)).fetchall()
            if not queued:
                return remote_seq - acked
            end = queued[-1][0]
            guard = "EXISTS (SELECT 1 FROM _notify_bridge_mirror WHERE id=1 AND owner=? AND last_seq=?)"
            statements = []
            for _, table, op, encoded in queued:
                columns = TABLES[table]
                keys = columns[:KEYS[table]]
                values = json.loads(encoded)
                if op == "delete":
                    where = " AND ".join(f'"{col}" IS ?' for col in keys)
                    statements.append((f'DELETE FROM "{table}" WHERE {where} AND {guard}',
                                       (*values[:len(keys)], owner, remote_seq)))
                else:
                    names = ",".join(f'"{col}"' for col in columns)
                    conflicts = ",".join(f'"{col}"' for col in keys)
                    updates = ",".join(f'"{col}"=excluded."{col}"' for col in columns[len(keys):])
                    action = f"DO UPDATE SET {updates}" if updates else "DO NOTHING"
                    placeholders = ",".join("?" for _ in columns)
                    statements.append((f'INSERT INTO "{table}"({names}) SELECT {placeholders} WHERE {guard} '
                                       f'ON CONFLICT({conflicts}) {action}', (*values, owner, remote_seq)))
            statements.extend([
                ("UPDATE _notify_bridge_mirror SET last_seq=? WHERE id=1 AND owner=? AND last_seq=?",
                 (end, owner, remote_seq)),
                ("SELECT owner,last_seq FROM _notify_bridge_mirror WHERE id=1", ()),
            ])
            result = self.remote.batch(statements)
            if result[-1].fetchone() != (owner, end):
                raise D1Error("D1 镜像批次确认失败；保留本地待同步记录")
            self._acknowledge(end)
            return len(queued) + remote_seq - acked
        finally:
            lock.close()

    def _acknowledge(self, seq: int) -> None:
        self.batch([
            ("DELETE FROM _d1_outbox WHERE seq<=?", (seq,)),
            ("UPDATE _d1_mirror_state SET acked_seq=? WHERE id=1", (seq,)),
        ])
