#!/usr/bin/env python3
"""停机后在 SQLite / D1 间迁移或恢复，支持 d1 / both，保留主键与自增上界。"""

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

from src.persistence.database import D1Database, SQLiteDatabase, normalize_storage_config, initialize_schema
from src.persistence.mirror import BothDatabase, TABLES, KEYS


class SourceData(dict):
    """业务行及同一 SQLite 快照中的自增上界；不搬运内部同步状态。"""

    def __init__(self):
        super().__init__()
        self.sequences = {}


def storage_schema() -> str:
    # 不导入 src.persistence.storage，避免触发 config.yaml 加载、OneBot 初始化。
    import ast
    tree = ast.parse((ROOT / "src/persistence/storage.py").read_text(encoding="utf-8"))
    return next(ast.literal_eval(node.value) for node in tree.body
                if isinstance(node, ast.Assign) and any(
                    isinstance(target, ast.Name) and target.id == "_SCHEMA" for target in node.targets))


def source_rows(source: Path) -> SourceData:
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
            data = SourceData()
            for table, columns in TABLES.items():
                if table not in found:
                    if table in {"morning_report_deliveries", "repair_records", "repair_sources", "repair_complaints"}:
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
            if "sqlite_sequence" in found:
                data.sequences = dict(conn.execute(
                    "SELECT name,seq FROM sqlite_sequence WHERE name IN ('sessions','session_events')"))
            return data
        finally:
            src.close()
            conn.close()


def remote_rows(db, table: str, columns: tuple) -> list[tuple]:
    rows = []
    # 固定列名来自 TABLES，排序包含全部主键；停机期间分页，避免单次超出 D1 返回限制。
    order = ",".join(columns[:KEYS[table]])
    existing = {row[1] for row in db.execute(f'PRAGMA table_info("{table}")')}
    selected = []
    for col in columns:
        if col in existing:
            selected.append(f'"{col}"')
        elif table == "group_daily_stats" and col in {"added", "removed", "member_ids"}:
            selected.append("NULL")
        else:
            raise ValueError(f"目标表 {table} 缺少必要列 {col}")
    selected = ",".join(selected)
    while True:
        page = db.execute(f'SELECT {selected} FROM "{table}" ORDER BY {order} LIMIT 200 OFFSET ?',
                          (len(rows),)).fetchall()
        rows.extend(page)
        if len(page) < 200:
            return rows


def index_rows(rows, key_count):
    return {tuple(row[:key_count]): tuple(row) for row in rows}


def validate_source(data):
    # 拒绝 D1/JSON 数字转换可能丢失精度的 64 位整数。
    for rows in data.values():
        for row in rows:
            if any(type(value) is int and abs(value) > 2**53 - 1 for value in row):
                raise ValueError("源数据包含超过 JSON 安全范围的整数，停止迁移以免精度丢失")
    for table, rows in data.items():
        if any(any(value is None for value in row[:KEYS[table]]) for row in rows):
            raise ValueError(f"源表 {table} 包含空主键，无法可靠迁移")
    for seq in getattr(data, "sequences", {}).values():
        if type(seq) is not int or not 0 <= seq <= 2**53 - 1:
            raise ValueError("源数据库自增上界超出 JSON 安全整数范围")


def report_data(data, *, dry_run):
    report = {"dry_run": dry_run, "rows": {table: len(rows) for table, rows in data.items()},
              "sequences": getattr(data, "sequences", {})}
    if not dry_run:
        report.update(verified=True, sha256={table: hashlib.sha256(json.dumps(
            sorted(rows, key=lambda row: json.dumps(row, ensure_ascii=False)),
            ensure_ascii=False, separators=(",", ":"), allow_nan=False,
        ).encode()).hexdigest() for table, rows in data.items()})
    return report


def mirror_owner(db, tables):
    if "_notify_bridge_mirror" not in tables:
        return None
    return db.execute("SELECT owner FROM _notify_bridge_mirror WHERE id=1").fetchone()


def sync_sequences(db, data):
    for table, seq in getattr(data, "sequences", {}).items():
        # 已删除记录留下的上界也必须保留；不降低目标已有的更高上界。
        db.batch([
            ("UPDATE sqlite_sequence SET seq=max(seq,?) WHERE name=?", (seq, table)),
            ("INSERT INTO sqlite_sequence(name,seq) SELECT ?,? "
             "WHERE NOT EXISTS(SELECT 1 FROM sqlite_sequence WHERE name=?)", (table, seq, table)),
        ])
        if db.execute("SELECT seq FROM sqlite_sequence WHERE name=?", (table,)).fetchone()[0] < seq:
            raise ValueError(f"目标表 {table} 自增上界校验失败")


def migrate(db, data: dict[str, list[tuple]], *, dry_run: bool) -> dict:
    validate_source(data)
    remote_tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if mirror_owner(db, remote_tables):
        raise ValueError("目标 D1 已被 both 接管；请使用 backend: both 同步，不能绕过同步游标直接导入")
    existing = {}
    # 所有表先预检，任何目标冲突都在业务数据写入前拒绝。
    for table, columns in TABLES.items():
        rows = remote_rows(db, table, columns) if table in remote_tables else []
        local = index_rows(data[table], KEYS[table])
        for key, row in index_rows(rows, KEYS[table]).items():
            if local.get(key) != row:
                raise ValueError(f"目标表 {table} 含额外数据或同主键内容不同；请使用专用空数据库")
        existing[table] = set(index_rows(rows, KEYS[table]))
    if dry_run:
        return report_data(data, dry_run=True)
    initialize_schema(db, storage_schema())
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
    sync_sequences(db, data)
    return report_data(data, dry_run=False)


def sync_both(source: Path, settings: dict, *, dry_run: bool) -> dict:
    """使用原本地库和正式同步协议，保留绑定、队列与云端变更，禁止拼接两份独立数据。"""
    data = source_rows(source)
    validate_source(data)
    db = BothDatabase(str(source.resolve()), settings)
    tables = {row[0] for row in db.remote.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    owner = mirror_owner(db.remote, tables)
    conn = sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        local_tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        state = conn.execute("SELECT owner,target FROM _d1_mirror_state WHERE id=1").fetchone() \
            if "_d1_mirror_state" in local_tables else None
        if state and state[1] != db.target:
            raise ValueError("源 SQLite 绑定其他 D1，拒绝迁移")
        if owner and (not state or state[0] != owner[0]):
            raise ValueError("D1 已属于其他实例；灾备请使用 --direction from-d1 恢复到新的本地库")
        if owner and state:
            remote_columns = {row[1] for row in db.remote.execute("PRAGMA table_info(_notify_bridge_mirror)")}
            local_columns = {row[1] for row in conn.execute("PRAGMA table_info(_d1_mirror_state)")}
            writer = conn.execute("SELECT writer FROM _d1_mirror_state WHERE id=1").fetchone()[0] \
                if "writer" in local_columns else ""
            remote_writer = db.remote.execute("SELECT writer FROM _notify_bridge_mirror WHERE id=1").fetchone()[0] \
                if "writer" in remote_columns else ""
            if remote_writer and writer != remote_writer:
                raise ValueError("源 SQLite 的写入权已失效；灾备请恢复到新的本地库")
        if not owner and any(db.remote.execute(f'SELECT 1 FROM "{table}" LIMIT 1').fetchone()
                             for table in TABLES if table in tables):
            raise ValueError("未绑定的 D1 已有数据；请使用空 D1，或用 --direction from-d1 恢复")
    finally:
        conn.close()
    if dry_run:
        return report_data(data, dry_run=True)
    initialize_schema(db, storage_schema())
    db.initialize_mirror(storage_schema())
    while db.sync_once(storage_schema()):
        pass
    final = source_rows(source)
    for table, columns in TABLES.items():
        if index_rows(remote_rows(db.remote, table, columns), KEYS[table]) != index_rows(final[table], KEYS[table]):
            raise ValueError(f"双向同步后 {table} 全字段校验失败；保持停机并重跑")
    # 云端与本地都要保留历史高水位；既有库正常上传不会同步 sqlite_sequence 自身。
    sync_sequences(db.remote, final)
    return report_data(final, dry_run=False)


def restore(db, target: Path, *, settings: dict, dry_run: bool) -> dict:
    """恢复到新文件；both 通过正式启动恢复协议取得写入权，d1 导出普通 SQLite。"""
    if target.exists():
        raise ValueError("恢复目标文件已存在；请指定新的 --target，避免覆盖数据库")
    if any(Path(str(target) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise ValueError("恢复目标存在遗留 WAL/SHM/journal 文件；请指定全新的 --target 路径")
    if not target.parent.is_dir():
        raise ValueError("恢复目标父目录不存在")
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    data = SourceData()
    for table, columns in TABLES.items():
        data[table] = remote_rows(db, table, columns) if table in tables else []
    if "sqlite_sequence" in tables:
        data.sequences = dict(db.execute(
            "SELECT name,seq FROM sqlite_sequence WHERE name IN ('sessions','session_events')"))
    validate_source(data)
    if dry_run:
        return report_data(data, dry_run=True)
    # 同目录临时文件，发布前完整校验；硬链接原子发布，目标存在时不会覆盖。
    with tempfile.TemporaryDirectory(prefix=".notifybot-restore-", dir=target.parent) as directory:
        path = Path(directory) / "archive.db"
        if settings["backend"] == "both":
            local = BothDatabase(str(path), settings["d1"])
            initialize_schema(local, storage_schema())
            local.initialize_mirror(storage_schema())
        else:
            local = SQLiteDatabase(str(path))
            migrate(local, data, dry_run=False)
        final = source_rows(path)
        validate_source(final)
        conn = sqlite3.connect(path)
        try:
            # 输出必须是独立文件，不依赖临时目录中的 WAL。
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.execute("PRAGMA journal_mode=DELETE")
        finally:
            conn.close()
        os.link(path, target)
    return report_data(final, dry_run=False)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--direction", choices=("to-d1", "from-d1"), default="to-d1",
                        help="to-d1：导入/双向补齐（默认）；from-d1：恢复到新的本地库")
    parser.add_argument("--source", type=Path, help="to-d1 的源 SQLite 文件（必须停机）")
    parser.add_argument("--target", type=Path, help="from-d1 的新 SQLite 文件（不能已存在）")
    parser.add_argument("--config", type=Path, default=ROOT / "config.yaml")
    parser.add_argument("--dry-run", action="store_true", help="只读取源和 D1 目标并预检，不建表不写入")
    parser.add_argument("--report", type=Path, help="迁移校验报告，须为尚不存在的文件")
    args = parser.parse_args(argv)
    if args.direction == "to-d1" and (args.source is None or args.target is not None):
        parser.error("to-d1 需要 --source，不能指定 --target")
    if args.direction == "from-d1" and (args.target is None or args.source is not None):
        parser.error("from-d1 需要 --target，不能指定 --source")
    os.umask(0o077)
    try:
        if args.report and args.report.exists():
            raise ValueError("报告文件已存在，请使用新路径")
        if args.report and args.target and args.report.resolve() == args.target.resolve():
            raise ValueError("报告路径不能与恢复目标数据库相同")
        raw = yaml.safe_load(args.config.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("迁移配置须为 YAML 映射")
        settings = normalize_storage_config(raw.get("storage"))
        if settings["backend"] not in ("d1", "both"):
            raise ValueError("迁移配置必须使用 storage.backend: d1 或 both")
        if args.direction == "from-d1":
            report = restore(D1Database(settings["d1"]), args.target, settings=settings, dry_run=args.dry_run)
        elif settings["backend"] == "both":
            report = sync_both(args.source, settings["d1"], dry_run=args.dry_run)
        else:
            report = migrate(D1Database(settings["d1"]), source_rows(args.source), dry_run=args.dry_run)
        report.update(direction=args.direction, backend=settings["backend"])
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
