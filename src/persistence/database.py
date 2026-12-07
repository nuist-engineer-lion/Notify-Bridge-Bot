"""SQLite / Cloudflare D1 执行器。多条语句显式组成原子批次，不模拟远程交互式事务。"""

from dataclasses import dataclass, field
import json
import math
import os
import re
import sqlite3
from typing import Any
from urllib import error, request


Statement = tuple[str, tuple | list]


class D1Error(sqlite3.DatabaseError):
    """沿用现有存储异常处理；错误中不包含 token、SQL、绑定参数或响应正文。"""


@dataclass
class Result:
    rows: list[tuple] = field(default_factory=list)
    rowcount: int = 0
    lastrowid: int | None = None

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows

    def __iter__(self):
        return iter(self.rows)


def normalize_storage_config(value: Any) -> dict:
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise ValueError("storage 必须为配置映射")
    backend = value.get("backend", "sqlite")
    if backend not in ("sqlite", "d1", "both"):
        raise ValueError("storage.backend 必须为 sqlite、d1 或 both")
    if backend == "sqlite":
        return {"backend": backend}
    d1 = value.get("d1", {})
    if not isinstance(d1, dict):
        raise ValueError("storage.d1 必须为配置映射")
    settings = {
        "account_id": d1.get("account_id") or os.environ.get("CLOUDFLARE_ACCOUNT_ID", ""),
        "database_id": d1.get("database_id") or os.environ.get("CLOUDFLARE_D1_DATABASE_ID", ""),
        "api_token": d1.get("api_token") or os.environ.get("CLOUDFLARE_API_TOKEN", ""),
        "timeout_seconds": d1.get("timeout_seconds", 35),
    }
    if not isinstance(settings["account_id"], str) or not re.fullmatch(r"[0-9a-fA-F]{32}", settings["account_id"]):
        raise ValueError("storage.d1.account_id 须为 32 位十六进制 Cloudflare Account ID")
    if not isinstance(settings["database_id"], str) or not re.fullmatch(
        r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", settings["database_id"]
    ):
        raise ValueError("storage.d1.database_id 须为 D1 数据库 UUID")
    token = settings["api_token"]
    if not isinstance(token, str) or not token.strip() or any(char.isspace() for char in token):
        raise ValueError("配置 storage.d1.api_token 或环境变量 CLOUDFLARE_API_TOKEN")
    timeout = settings["timeout_seconds"]
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 120:
        raise ValueError("storage.d1.timeout_seconds 须为不超过 120 的正有限秒数")
    return {"backend": backend, "d1": settings}


class SQLiteDatabase:
    def __init__(self, path: str):
        self.path = path

    def execute(self, sql: str, params=()) -> Result:
        return self.batch([(sql, params)])[0]

    def batch(self, statements: list[Statement]) -> list[Result]:
        if not statements:
            return []
        conn = sqlite3.connect(self.path, timeout=30)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            with conn:
                conn.execute("BEGIN IMMEDIATE" if len(statements) > 1 else "BEGIN")
                results = []
                for sql, params in statements:
                    before = conn.total_changes
                    cursor = conn.execute(sql, params)
                    rows = cursor.fetchall() if cursor.description else []
                    # changes() 仅统计业务语句本身，排除 both 模式的 outbox 触发器。
                    changed = conn.execute("SELECT changes()").fetchone()[0] if conn.total_changes > before else 0
                    results.append(Result(rows, changed, cursor.lastrowid))
                return results
        finally:
            conn.close()


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class D1Database:
    def __init__(self, settings: dict):
        self.settings = normalize_storage_config({"backend": "d1", "d1": settings})["d1"]
        self.url = (
            "https://api.cloudflare.com/client/v4/accounts/"
            f"{self.settings['account_id']}/d1/database/{self.settings['database_id']}/raw"
        )

    def execute(self, sql: str, params=()) -> Result:
        return self.batch([(sql, params)])[0]

    def batch(self, statements: list[Statement]) -> list[Result]:
        if not statements:
            return []
        # D1 bind 支持 null/string/number，不支持 boolean；本地 SQLite 会自动转 0/1。
        statements = [(sql, tuple(int(value) if isinstance(value, bool) else value for value in params))
                      for sql, params in statements]
        if any(value is not None and type(value) not in (str, int, float)
               for _, params in statements for value in params):
            raise D1Error("D1 参数仅支持 null、字符串和数字；结构化数据须先序列化为 JSON 字符串")
        if any(len(params) > 100 or len(sql.encode("utf-8")) > 100_000 for sql, params in statements):
            raise D1Error("D1 单条语句超过 100 个参数或 100 KB SQL 限制")
        if any(type(value) is int and abs(value) > 2**53 - 1 for _, params in statements for value in params):
            raise D1Error("D1 数值参数超过 JSON 安全整数范围，拒绝可能丢失精度的写入")
        try:
            body = json.dumps({"batch": [
                {"sql": sql, "params": list(params)} for sql, params in statements
            ]}, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (TypeError, ValueError):
            raise D1Error("D1 绑定参数必须是可序列化的有限 JSON 值") from None
        req = request.Request(self.url, data=body, method="POST", headers={
            "Authorization": f"Bearer {self.settings['api_token']}",
            "Content-Type": "application/json",
        })
        # 使用固定官方 HTTPS 地址且不跟随重定向，避免 Authorization 被转发。
        # 写入超时可能已提交，因此不自动重放请求。
        try:
            with request.build_opener(_NoRedirect()).open(
                req, timeout=self.settings["timeout_seconds"]
            ) as response:
                payload = json.load(response)
        except error.HTTPError as exc:
            code = exc.code
            exc.close()
            raise D1Error(f"D1 HTTP {code}；请检查权限、用量或服务状态") from None
        except (error.URLError, OSError):
            raise D1Error("D1 网络请求失败；写入状态可能未知，请核对后重试") from None
        except (ValueError, UnicodeError):
            raise D1Error("D1 返回无效 JSON") from None
        try:
            results = payload["result"]
            if payload.get("success") is not True or not isinstance(results, list) or len(results) != len(statements):
                raise ValueError
            parsed = []
            for item in results:
                if item.get("success") is not True:
                    raise ValueError
                rows = item.get("results", {}).get("rows", [])
                if not isinstance(rows, list) or any(not isinstance(row, list) for row in rows):
                    raise ValueError
                meta = item.get("meta", {})
                parsed.append(Result([tuple(row) for row in rows], int(meta.get("changes") or 0),
                                     int(meta["last_row_id"]) if meta.get("last_row_id") is not None else None))
            return parsed
        except (KeyError, TypeError, ValueError, AttributeError):
            raise D1Error("D1 查询失败或返回结果不完整；请在 Cloudflare 控制台检查") from None


def initialize_schema(db, schema: str) -> None:
    # 本项目 schema 中不含触发器或字符串内分号；每条语句作为独立 prepared statement。
    statements = [(sql, ()) for part in schema.split(";") if (sql := part.strip())]
    db.batch(statements)
    columns = {row[1] for row in db.execute("PRAGMA table_info(group_daily_stats)")}
    missing = [(f"ALTER TABLE group_daily_stats ADD COLUMN {column} {kind}", ())
               for column, kind in (("added", "INTEGER"), ("removed", "INTEGER"), ("member_ids", "TEXT"))
               if column not in columns]
    db.batch(missing)
