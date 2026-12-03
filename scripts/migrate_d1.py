#!/usr/bin/env python3
"""停机后将 SQLite 一致性快照导入 D1，保留主键，校验全部字段，支持中断后重跑。"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.database import D1Database, normalize_storage_config, initialize_schema


TABLES = {
    "sessions": ("id", "customer_uid", "status", "started_at", "ended_at", "duration", "close_reason"),
    "session_events": ("id", "session_id", "time", "event_type", "actor_uid", "message_id", "payload"),
    "friend_daily_stats": ("day", "added", "removed", "total", "friend_ids", "pending"),
    "group_daily_stats": ("group_id", "day", "total", "change", "added", "removed", "member_ids"),
    "morning_report_deliveries": ("day", "group_id"),
}
KEYS = {"sessions": 1, "session_events": 1, "friend_daily_stats": 1,
        "group_daily_stats": 2, "morning_report_deliveries": 2}


def storage_schema() -> str:
    # 不导入 src.storage，避免触发 config.yaml 加载、OneBot 初始化。
    import ast
    tree = ast.parse((ROOT / "src/storage.py").read_text(encoding="utf-8"))
    return next(ast.literal_eval(node.value) for node in tree.body
                if isinstance(node, ast.Assign) and any(
                    isinstance(target, ast.Name) and target.id == "_SCHEMA" for target in node.targets))


def source_rows(source: Path) -> dict[str, list[tuple]]:
    if not source.is_file():
        raise ValueError("源数据库不存在")
    # 在线备份包含 WAL；调用者仍须停机器人，避免快照之后的新写入遗漏。
    with tempfile.TemporaryDirectory(prefix="notifybot-d1-import-") as tmp:
        src = sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)
        conn = sqlite3.connect(str(Path(tmp) / "snapshot.db"))
        try:
            src.backup(conn)
            if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError("源数据库完整性检查失败")
            if conn.execute("PRAGMA foreign_key_check").fetchall():
                raise ValueError("源数据库包含无效外键")
            found = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            data = {}
            for table, columns in TABLES.items():
                if table not in found:
                    if table == "morning_report_deliveries":
                        data[table] = []
                        continue
                    raise ValueError(f"源数据库缺少表 {table}")
                existing = {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}
                expressions = []
                for col in columns:
                    if col in existing:
                        expressions.append(f'"{col}"')
                    elif table == "group_daily_stats" and col in {"added", "removed", "member_ids"}:
                        expressions.append("NULL")
                    else:
                        raise ValueError(f"源表 {table} 缺少必要列 {col}")
                data[table] = conn.execute(f'SELECT {", ".join(expressions)} FROM "{table}"').fetchall()
            return data
        finally:
            src.close()
            conn.close()


def remote_rows(db, table: str, columns: tuple) -> list[tuple]:
    rows = []
    # 固定列名来自 TABLES，排序包含全部主键；停机期间分页，避免单次超出 D1 返回限制。
    order = ",".join(columns[:KEYS[table]])
    selected = ",".join(f'"{col}"' for col in columns)
    while True:
        page = db.execute(f'SELECT {selected} FROM "{table}" ORDER BY {order} LIMIT 200 OFFSET ?',
                          (len(rows),)).fetchall()
        rows.extend(page)
        if len(page) < 200:
            return rows


def index_rows(rows, key_count):
    return {tuple(row[:key_count]): tuple(row) for row in rows}


def migrate(db, data: dict[str, list[tuple]], *, dry_run: bool) -> dict:
    # 拒绝 D1/JSON 数字转换可能丢失精度的 64 位整数。
    for rows in data.values():
        for row in rows:
            if any(type(value) is int and abs(value) > 2**53 - 1 for value in row):
                raise ValueError("源数据包含超过 JSON 安全范围的整数，停止迁移以免精度丢失")
    if not dry_run:
        initialize_schema(db, storage_schema())
    remote_tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    existing = {}
    # 所有表先预检，任何目标冲突都在业务数据写入前拒绝。
    for table, columns in TABLES.items():
        rows = remote_rows(db, table, columns) if table in remote_tables else []
        local = index_rows(data[table], KEYS[table])
        for key, row in index_rows(rows, KEYS[table]).items():
            if local.get(key) != row:
                raise ValueError(f"目标表 {table} 含额外数据或同主键内容不同；请使用专用空数据库")
        existing[table] = set(index_rows(rows, KEYS[table]))
    counts = {table: len(rows) for table, rows in data.items()}
    if dry_run:
        return {"dry_run": True, "rows": counts}
    for table, columns in TABLES.items():
        pending = [row for row in data[table] if row[:KEYS[table]] not in existing[table]]
        sql = f'INSERT INTO "{table}" ({",".join(columns)}) VALUES ({",".join("?" for _ in columns)})'
        for start in range(0, len(pending), 50):
            # 不使用 OR IGNORE，任何约束冲突都导致整个批次回滚。
            db.batch([(sql, row) for row in pending[start:start + 50]])
        actual = remote_rows(db, table, columns)
        if index_rows(actual, KEYS[table]) != index_rows(data[table], KEYS[table]):
            raise ValueError(f"目标表 {table} 全字段校验失败")
        print(f"{table}: {len(actual)} 行，校验通过")
    hashes = {table: hashlib.sha256(json.dumps(
        sorted(rows, key=lambda row: json.dumps(row, ensure_ascii=False)),
        ensure_ascii=False, separators=(",", ":"), allow_nan=False,
    ).encode()).hexdigest() for table, rows in data.items()}
    return {"dry_run": False, "rows": counts, "sha256": hashes, "verified": True}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--config", type=Path, default=ROOT / "config.yaml")
    parser.add_argument("--dry-run", action="store_true", help="只读取源和 D1 目标并预检，不建表不写入")
    parser.add_argument("--report", type=Path, help="迁移校验报告，须为尚不存在的文件")
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        if args.report and args.report.exists():
            raise ValueError("报告文件已存在，请使用新路径")
        raw = yaml.safe_load(args.config.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("迁移配置须为 YAML 映射")
        settings = normalize_storage_config(raw.get("storage"))
        if settings["backend"] != "d1":
            raise ValueError("迁移配置必须使用 storage.backend: d1")
        report = migrate(D1Database(settings["d1"]), source_rows(args.source), dry_run=args.dry_run)
        if args.report:
            with args.report.open("x", encoding="utf-8") as stream:
                json.dump(report, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
        print(json.dumps(report, ensure_ascii=False))
        return 0
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"迁移失败：{exc}", file=sys.stderr)
        return 1
    except yaml.YAMLError:
        # YAML 错误可能包含原文片段，避免把 API token 输出到日志。
        print("迁移失败：配置 YAML 格式错误", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
