"""对话周期与人数历史存储层，支持 SQLite、Cloudflare D1 和双向同步。

会话（sessions）与周期事件（session_events）的表结构和读写全部集中在本模块。
同步数据库调用经 asyncio.to_thread 对外提供 async 接口；多条写入显式组成原子批次。
同步接口供独立脚本（如存量导入工具）复用。

会话时间段语义：
- started_at：对话周期起点（客户进入待回复队列的时间）
- ended_at：周期终点（会话关闭时间）；started_at/ended_at 是历史对账的权威窗口
"""

import asyncio
import json
import os
import sqlite3
from collections.abc import Iterable, Set
from typing import NamedTuple, NotRequired, TypedDict

from .. import config as cfg
from .database import D1Database, D1Error, SQLiteDatabase, initialize_schema
from .mirror import BothDatabase
from ..log_setup import get_logger

log = get_logger(__name__)


def _default_db_path() -> str:
    return os.path.join(cfg.ARCHIVE_DIR, "archive.db")


# 外部脚本显式覆盖（如 --db）时使用本地 SQLite；否则按 storage.backend 选择后端。
DB_PATH: str | None = None


class SessionEvent(TypedDict):
    event_type: str
    time: float
    actor_uid: NotRequired[int | None]
    message_id: NotRequired[int | None]
    payload: NotRequired[dict]


def get_db_path() -> str:
    return DB_PATH if DB_PATH is not None else _default_db_path()


_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_uid INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    started_at REAL NOT NULL,
    ended_at REAL,
    duration REAL,
    close_reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_sessions_uid_time ON sessions(customer_uid, started_at);
CREATE INDEX IF NOT EXISTS idx_sessions_status ON sessions(status);

CREATE TABLE IF NOT EXISTS session_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL REFERENCES sessions(id),
    time REAL NOT NULL,
    event_type TEXT NOT NULL,
    actor_uid INTEGER,
    message_id INTEGER,
    payload TEXT NOT NULL DEFAULT '{}'
);
-- message_id 全表唯一：同一条 QQ 消息多来源上报（实时采集 / 历史拉取对账）时自动去重；
-- 对账审计等无消息 ID 的事件不建索引（partial index 允许多个 NULL）
CREATE UNIQUE INDEX IF NOT EXISTS idx_events_message_id ON session_events(message_id) WHERE message_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_events_session ON session_events(session_id, time);

CREATE TABLE IF NOT EXISTS friend_daily_stats (
    day TEXT PRIMARY KEY,
    added INTEGER,
    removed INTEGER,
    total INTEGER NOT NULL,
    friend_ids TEXT,
    pending INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS group_daily_stats (
    group_id INTEGER NOT NULL,
    day TEXT NOT NULL,
    total INTEGER NOT NULL,
    change INTEGER,
    PRIMARY KEY (group_id, day)
);

CREATE TABLE IF NOT EXISTS morning_report_deliveries (
    day TEXT NOT NULL,
    group_id INTEGER NOT NULL,
    PRIMARY KEY (day, group_id)
);

CREATE TABLE IF NOT EXISTS repair_records (
    document_id TEXT NOT NULL,
    sheet_id TEXT NOT NULL,
    view_id TEXT NOT NULL,
    record_id TEXT NOT NULL,
    customer_qq TEXT,
    submitted_at_ms INTEGER,
    technician_name TEXT,
    values_json TEXT NOT NULL,
    visible INTEGER NOT NULL,
    PRIMARY KEY (document_id, sheet_id, view_id, record_id)
);
CREATE INDEX IF NOT EXISTS idx_repair_customer ON repair_records
    (document_id, sheet_id, view_id, customer_qq, submitted_at_ms DESC) WHERE visible = 1;

CREATE TABLE IF NOT EXISTS repair_sources (
    source_url TEXT PRIMARY KEY,
    document_id TEXT NOT NULL,
    sheet_id TEXT NOT NULL,
    view_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    fields_json TEXT NOT NULL,
    scheduled_for TEXT
);

CREATE TABLE IF NOT EXISTS repair_complaints (
    message_id TEXT PRIMARY KEY,
    customer_qq TEXT NOT NULL,
    complaint_at_ms INTEGER NOT NULL,
    document_id TEXT NOT NULL,
    sheet_id TEXT NOT NULL,
    view_id TEXT NOT NULL,
    record_id TEXT NOT NULL,
    technician_name TEXT NOT NULL,
    technician_qq TEXT NOT NULL
);
"""


class FriendDailyStats(NamedTuple):
    day: str
    added: int | None
    removed: int | None
    total: int


class GroupDailyStats(NamedTuple):
    day: str
    total: int
    change: int | None
    added: int | None
    removed: int | None


def cascade_key(group_ids: tuple[int, ...]) -> str:
    # SQLite 的 INTEGER affinity 会保留带前缀的文本键，与单群整数键互不冲突。
    return "cascade-sum:" + ",".join(map(str, sorted(group_ids)))


def get_database():
    if DB_PATH is None and cfg.STORAGE["backend"] == "d1":
        return D1Database(cfg.STORAGE["d1"])
    if DB_PATH is None and cfg.STORAGE["backend"] == "both":
        return BothDatabase(get_db_path(), cfg.STORAGE["d1"])
    return SQLiteDatabase(get_db_path())


def get_storage_location() -> str:
    if DB_PATH is None and cfg.STORAGE["backend"] == "d1":
        return f"d1:{cfg.STORAGE['d1']['database_id']}"
    if DB_PATH is None and cfg.STORAGE["backend"] == "both":
        return f"both:{get_db_path()} <-> d1:{cfg.STORAGE['d1']['database_id']}"
    return get_db_path()


# ======================= 同步核心接口 =======================

def init_db_sync() -> None:
    db = get_database()
    if isinstance(db, SQLiteDatabase):
        os.makedirs(os.path.dirname(db.path) or ".", exist_ok=True)
    initialize_schema(db, _SCHEMA)
    if isinstance(db, BothDatabase):
        db.initialize_mirror(_SCHEMA)
    log.info("会话库已就绪: %s", get_storage_location())


async def mirror_sync_loop() -> None:
    """独立于 OneBot 连接同步 D1；失败留队，重启后继续，不阻塞本地业务。"""
    db = get_database()
    if not isinstance(db, BothDatabase):
        return
    failed = False
    while True:
        try:
            count = await asyncio.to_thread(db.sync_once, _SCHEMA)
            if failed:
                log.info("D1 双向同步已恢复")
            failed = False
            await asyncio.sleep(0.1 if count else 5)
        except (OSError, sqlite3.Error) as exc:
            # D1Error 已去除 SQL、参数和 token；仅打印已清理的远端错误。
            detail = str(exc) if isinstance(exc, D1Error) else type(exc).__name__
            log.warning("D1 双向同步暂停，60 秒后重试；本地记录继续保存: %s", detail)
            failed = True
            await asyncio.sleep(60)


def open_session_sync(customer_uid: int, started_at: float) -> int:
    """创建一个打开状态的会话周期，返回 session_id。"""
    conn = get_database()
    cur = conn.execute(
        "INSERT INTO sessions (customer_uid, status, started_at) VALUES (?, 'open', ?)",
        (customer_uid, started_at),
    )
    return int(cur.lastrowid)


def get_open_session_sync(customer_uid: int) -> int | None:
    """查询客户最新一个打开的会话周期。"""
    conn = get_database()
    row = conn.execute(
        "SELECT id FROM sessions WHERE customer_uid = ? AND status = 'open' ORDER BY started_at DESC LIMIT 1",
        (customer_uid,),
    ).fetchone()
    return int(row[0]) if row else None


def close_session_by_window_sync(session_id: int, started_at: float, ended_at: float, close_reason: str) -> None:
    """关闭会话周期（耗时由 started_at 计算），写入终点与关闭原因。"""
    conn = get_database()
    conn.execute(
        "UPDATE sessions SET status = 'closed', ended_at = ?, duration = ?, close_reason = ? WHERE id = ?",
        (ended_at, round(ended_at - started_at, 3), close_reason, session_id),
    )


def close_stale_open_sessions_sync(exclude_ids: set[int], ended_at: float, reason: str) -> int:
    """单条条件更新避免远程读取和更新之间的竞争；JSON 参数避免 100 个绑定参数限制。"""
    return get_database().execute(
        "UPDATE sessions SET status = 'closed', ended_at = ?, close_reason = ? "
        "WHERE status = 'open' AND id NOT IN (SELECT value FROM json_each(?))",
        (ended_at, reason, json.dumps(sorted(exclude_ids))),
    ).rowcount


def record_event_sync(
    session_id: int,
    event_type: str,
    *,
    time: float,
    actor_uid: int | None = None,
    message_id: int | None = None,
    payload: dict | None = None,
) -> bool:
    """写入一条周期事件。message_id 撞唯一索引（重复上报）时忽略并返回 False。"""
    return record_events_sync(session_id, [{
        "event_type": event_type, "time": time, "actor_uid": actor_uid,
        "message_id": message_id, "payload": payload or {},
    }]) > 0


def record_events_sync(session_id: int, events: Iterable[SessionEvent]) -> int:
    """批量写入在同一个事务提交；D1 请求失败不自动重试，调用方按 message_id 去重补录。"""
    statements = [
        ("INSERT OR IGNORE INTO session_events (session_id, time, event_type, actor_uid, message_id, payload) "
         "VALUES (?, ?, ?, ?, ?, ?)",
         (session_id, event["time"], event["event_type"], event.get("actor_uid"), event.get("message_id"),
          json.dumps(event.get("payload") or {}, ensure_ascii=False, default=str)))
        for event in events
    ]
    return sum(result.rowcount for result in get_database().batch(statements))


def has_message_sync(message_id: int) -> bool:
    """复用消息唯一索引，识别重连、重启或会话关闭后重投的消息。"""
    conn = get_database()
    return conn.execute(
        "SELECT 1 FROM session_events WHERE message_id = ?",
        (message_id,),
    ).fetchone() is not None


def get_session_message_ids_sync(session_id: int) -> set[int]:
    """查询会话内已有 message_id 的事件集合（用于对账核对）。"""
    conn = get_database()
    rows = conn.execute(
        "SELECT message_id FROM session_events WHERE session_id = ? AND message_id IS NOT NULL",
        (session_id,),
    ).fetchall()
    return {int(r[0]) for r in rows}


def load_recent_durations_sync(limit: int) -> list[float]:
    """按时间正序返回最近 limit 个已完结会话的耗时（用于重启后恢复统计）。"""
    conn = get_database()
    rows = conn.execute(
        "SELECT duration FROM sessions WHERE status = 'closed' AND duration IS NOT NULL "
        "ORDER BY ended_at DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [float(r[0]) for r in reversed(rows)]


def cleanup_expired_sync(retention_days: int, now: float) -> int:
    """删除事件与会话在同一事务中完成，避免外键错误或部分清理。"""
    cutoff = now - retention_days * 86400
    results = get_database().batch([
        ("DELETE FROM session_events WHERE session_id IN "
         "(SELECT id FROM sessions WHERE status = 'closed' AND ended_at IS NOT NULL AND ended_at < ?)",
         (cutoff,)),
        ("DELETE FROM sessions WHERE status = 'closed' AND ended_at IS NOT NULL AND ended_at < ?", (cutoff,)),
    ])
    return results[-1].rowcount


def find_session_id_sync(customer_uid: int, started_at: float) -> int | None:
    """按（客户，起点时间）查找会话，供导入工具幂等判断。"""
    conn = get_database()
    row = conn.execute(
        "SELECT id FROM sessions WHERE customer_uid = ? AND started_at = ? LIMIT 1",
        (customer_uid, started_at),
    ).fetchone()
    return int(row[0]) if row else None


def _latest_friend_snapshot() -> tuple[FriendDailyStats, set[int], bool] | None:
    conn = get_database()
    row = conn.execute(
        "SELECT day, added, removed, total, friend_ids, pending FROM friend_daily_stats ORDER BY day DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    day, added, removed, total, friend_ids, pending = row
    return FriendDailyStats(day, added, removed, total), set(json.loads(friend_ids)), bool(pending)


def _record_friend_snapshot(stats: FriendDailyStats, friend_ids: set[int], pending: bool) -> bool:
    results = get_database().batch([
        ("INSERT INTO friend_daily_stats (day, added, removed, total, friend_ids, pending) "
         "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(day) DO NOTHING",
         (*stats, json.dumps(sorted(friend_ids)), pending)),
        # changes() 对应同一批次中的 INSERT，重复日期不清除其他快照。
        ("UPDATE friend_daily_stats SET friend_ids = NULL, pending = 0 "
         "WHERE changes() > 0 AND friend_ids IS NOT NULL AND day < ?", (stats.day,)),
    ])
    return bool(results[0].rowcount)


def _mark_friend_summary_sent(day: str) -> None:
    conn = get_database()
    conn.execute("UPDATE friend_daily_stats SET pending = 0 WHERE day = ?", (day,))


def _delivered_morning_report_groups(day: str) -> set[int]:
    conn = get_database()
    rows = conn.execute("SELECT group_id FROM morning_report_deliveries WHERE day = ?", (day,))
    return {group_id for (group_id,) in rows}


def _record_morning_report_delivery(day: str, group_id: int) -> None:
    conn = get_database()
    conn.execute("INSERT OR IGNORE INTO morning_report_deliveries (day, group_id) VALUES (?, ?)", (day, group_id))


def _recent_friend_stats(limit: int) -> list[tuple[str, int, int, int]]:
    conn = get_database()
    rows = conn.execute(
        "SELECT day, added, removed, total FROM friend_daily_stats WHERE added IS NOT NULL ORDER BY day DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return rows


def _recent_group_stats(group_id: int | str, limit: int) -> list[GroupDailyStats]:
    conn = get_database()
    rows = conn.execute(
        "SELECT day, total, change, added, removed FROM group_daily_stats WHERE group_id = ? ORDER BY day DESC LIMIT ?",
        (group_id, limit),
    ).fetchall()
    return [GroupDailyStats(*row) for row in rows]


def _latest_group_snapshot(group_id: int) -> tuple[GroupDailyStats, set[int] | None] | None:
    conn = get_database()
    row = conn.execute(
        "SELECT day, total, change, added, removed, member_ids FROM group_daily_stats "
        "WHERE group_id = ? ORDER BY day DESC LIMIT 1",
        (group_id,),
    ).fetchone()
    if row is None:
        return None
    *stats, members = row
    return GroupDailyStats(*stats), set(json.loads(members)) if members is not None else None


def _compare_group_snapshot(group_id: int | str, members: Set[int | str]) -> GroupDailyStats:
    previous = get_database().execute(
        "SELECT total, member_ids FROM group_daily_stats WHERE group_id = ? ORDER BY day DESC LIMIT 1",
        (group_id,),
    ).fetchone()
    baseline = set(json.loads(previous[1])) if previous and previous[1] is not None else None
    total = len(members)
    return GroupDailyStats(
        "", total, total - previous[0] if previous else None,
        len(members - baseline) if baseline is not None else None,
        len(baseline - members) if baseline is not None else None,
    )


def _preview_group_snapshot(group_id: int | str, members: Set[int | str]) -> GroupDailyStats:
    return _compare_group_snapshot(group_id, members)


def _record_group_snapshot(group_id: int | str, day: str, members: Set[int | str]) -> GroupDailyStats:
    # 基准读取和差集计数在 INSERT 中完成，不跨远程请求模拟 BEGIN IMMEDIATE。
    results = get_database().batch([
        (
            "WITH incoming AS (SELECT ? AS gid, ? AS day, ? AS ids), "
            "previous AS (SELECT total, member_ids FROM group_daily_stats, incoming "
            "WHERE group_id = incoming.gid AND group_daily_stats.day < incoming.day "
            "ORDER BY group_daily_stats.day DESC LIMIT 1) "
            "INSERT INTO group_daily_stats (group_id, day, total, change, added, removed, member_ids) "
            "SELECT i.gid, i.day, json_array_length(i.ids), "
            "json_array_length(i.ids) - p.total, "
            "CASE WHEN p.member_ids IS NOT NULL THEN (SELECT count(*) FROM json_each(i.ids) "
            "WHERE value NOT IN (SELECT value FROM json_each(p.member_ids))) END, "
            "CASE WHEN p.member_ids IS NOT NULL THEN (SELECT count(*) FROM json_each(p.member_ids) "
            "WHERE value NOT IN (SELECT value FROM json_each(i.ids))) END, i.ids "
            "FROM incoming i LEFT JOIN previous p ON 1 WHERE 1 "
            "ON CONFLICT(group_id, day) DO NOTHING",
            (group_id, day, json.dumps(sorted(members))),
        ),
        ("SELECT day, total, change, added, removed FROM group_daily_stats WHERE group_id = ? AND day = ?",
         (group_id, day)),
    ])
    return GroupDailyStats(*results[-1].fetchone())


# ======================= 异步封装 =======================

async def init_db() -> None:
    await asyncio.to_thread(init_db_sync)


async def latest_friend_snapshot() -> tuple[FriendDailyStats, set[int], bool] | None:
    return await asyncio.to_thread(_latest_friend_snapshot)


async def record_friend_snapshot(stats: FriendDailyStats, friend_ids: set[int], pending: bool) -> bool:
    return await asyncio.to_thread(_record_friend_snapshot, stats, friend_ids, pending)


async def mark_friend_summary_sent(day: str) -> None:
    await asyncio.to_thread(_mark_friend_summary_sent, day)


async def delivered_morning_report_groups(day: str) -> set[int]:
    return await asyncio.to_thread(_delivered_morning_report_groups, day)


async def record_morning_report_delivery(day: str, group_id: int) -> None:
    await asyncio.to_thread(_record_morning_report_delivery, day, group_id)


async def recent_friend_stats(limit: int) -> list[tuple[str, int, int, int]]:
    return await asyncio.to_thread(_recent_friend_stats, limit)


async def recent_group_stats(group_id: int | str, limit: int) -> list[GroupDailyStats]:
    return await asyncio.to_thread(_recent_group_stats, group_id, limit)


async def latest_group_snapshot(group_id: int) -> tuple[GroupDailyStats, set[int] | None] | None:
    return await asyncio.to_thread(_latest_group_snapshot, group_id)


async def record_group_snapshot(group_id: int | str, day: str, members: Set[int | str]) -> GroupDailyStats:
    return await asyncio.to_thread(_record_group_snapshot, group_id, day, members)


async def preview_group_snapshot(group_id: int | str, members: Set[int | str]) -> GroupDailyStats:
    return await asyncio.to_thread(_preview_group_snapshot, group_id, members)


async def open_session(customer_uid: int, started_at: float) -> int:
    return await asyncio.to_thread(open_session_sync, customer_uid, started_at)


async def get_open_session(customer_uid: int) -> int | None:
    return await asyncio.to_thread(get_open_session_sync, customer_uid)


async def close_session_record(session_id: int, started_at: float, ended_at: float, close_reason: str) -> None:
    await asyncio.to_thread(close_session_by_window_sync, session_id, started_at, ended_at, close_reason)


async def record_event(
    session_id: int,
    event_type: str,
    *,
    time: float,
    actor_uid: int | None = None,
    message_id: int | None = None,
    payload: dict | None = None,
) -> bool:
    return await asyncio.to_thread(
        record_event_sync, session_id, event_type,
        time=time, actor_uid=actor_uid, message_id=message_id, payload=payload,
    )


async def record_events(session_id: int, events: Iterable[SessionEvent]) -> int:
    return await asyncio.to_thread(record_events_sync, session_id, events)


async def has_message(message_id: int) -> bool:
    return await asyncio.to_thread(has_message_sync, message_id)


async def get_session_message_ids(session_id: int) -> set[int]:
    return await asyncio.to_thread(get_session_message_ids_sync, session_id)


async def close_stale_open_sessions(exclude_ids: set[int], ended_at: float, reason: str) -> int:
    return await asyncio.to_thread(close_stale_open_sessions_sync, exclude_ids, ended_at, reason)


async def load_recent_durations(limit: int) -> list[float]:
    return await asyncio.to_thread(load_recent_durations_sync, limit)


async def cleanup_expired(retention_days: int, now: float) -> int:
    return await asyncio.to_thread(cleanup_expired_sync, retention_days, now)
