"""Store repair view snapshots and confirmed complaint associations."""

import json
from typing import NamedTuple

from ..persistence import storage
from ..persistence.database import SQLiteDatabase
from ..persistence.mirror import BothDatabase
from .settings import Technician, normalize_alias, normalize_qq
from .smartsheet import PullError

# Match by stable Tencent Docs field IDs so a title edit does not break the import.
CUSTOMER_QQ = "ffSIMPLE1776591055532mo5kfzqk"
SUBMITTED_AT = "ff<time>"
TECHNICIAN_NAME = "ffSIMPLE1776591031864mo5kfhh5"


class SyncResult(NamedTuple):
    total: int
    changed: int
    removed: int
    revision: int


def scheduled_through(source_url: str) -> str | None:
    row = storage.get_database().execute(
        "SELECT scheduled_for FROM repair_sources WHERE source_url=?", (source_url,),
    ).fetchone()
    return row[0] if row else None


def save_view(source_url: str, snapshot: dict, scheduled_for: str | None) -> SyncResult:
    scope = snapshot["document_id"], snapshot["sheet_id"], snapshot["view_id"]
    revision = snapshot["revision"]
    fields = {field["id"]: field["type"] for field in snapshot["fields"]}
    submitted_at = SUBMITTED_AT
    if fields.get(submitted_at) != "datetime":
        candidates = [field["id"] for field in snapshot["fields"]
                      if field["type"] == "datetime" and field["name"] == "提交时间（自动）"]
        if len(candidates) != 1:
            raise PullError("当前视图缺少唯一的自动提交时间字段")
        submitted_at = candidates[0]
    if fields.get(CUSTOMER_QQ) != "text" or fields.get(TECHNICIAN_NAME) != "text":
        raise PullError("当前视图缺少维修记录所需的 QQ 号、提交时间或维修师姓名字段")

    rows = []
    for record in snapshot["records"]:
        cells = record["values"]
        qq = normalize_qq(cells[CUSTOMER_QQ] or "")
        rows.append((record["id"], qq, cells[submitted_at], cells[TECHNICIAN_NAME],
                     json.dumps(cells, ensure_ascii=False, sort_keys=True)))

    db = storage.get_database()
    previous = db.execute(
        """SELECT max(revision) FROM repair_sources
           WHERE document_id=? AND sheet_id=? AND view_id=?""", scope,
    ).fetchone()[0]
    if previous is not None and revision < previous:
        raise PullError("腾讯文档返回的版本早于上次成功同步，请稍后重试")

    # Publish the whole validated view in one transaction. The change predicates also
    # keep unchanged rows out of the D1 outbox in both mode.
    changed, removed, _ = db.batch([
        ("""INSERT INTO repair_records
            (document_id,sheet_id,view_id,record_id,customer_qq,submitted_at_ms,technician_name,values_json,visible)
            SELECT ?,?,?,value->>0,value->>1,value->>2,value->>3,value->>4,1 FROM json_each(?) WHERE true
            ON CONFLICT(document_id,sheet_id,view_id,record_id) DO UPDATE SET
                customer_qq=excluded.customer_qq, submitted_at_ms=excluded.submitted_at_ms,
                technician_name=excluded.technician_name, values_json=excluded.values_json, visible=1
            WHERE repair_records.values_json IS NOT excluded.values_json
               OR repair_records.customer_qq IS NOT excluded.customer_qq
               OR repair_records.submitted_at_ms IS NOT excluded.submitted_at_ms OR repair_records.visible=0""",
         (*scope, json.dumps(rows, ensure_ascii=False))),
        ("""UPDATE repair_records SET visible=0
            WHERE document_id=? AND sheet_id=? AND view_id=? AND visible=1
              AND record_id NOT IN (SELECT value FROM json_each(?))""",
         (*scope, json.dumps([row[0] for row in rows]))),
        ("""INSERT INTO repair_sources
            (source_url,document_id,sheet_id,view_id,revision,fields_json,scheduled_for) VALUES (?,?,?,?,?,?,?)
            ON CONFLICT(source_url) DO UPDATE SET
                document_id=excluded.document_id, sheet_id=excluded.sheet_id, view_id=excluded.view_id,
                revision=excluded.revision, fields_json=excluded.fields_json,
                scheduled_for=coalesce(excluded.scheduled_for,repair_sources.scheduled_for)
            WHERE repair_sources.document_id IS NOT excluded.document_id
               OR repair_sources.sheet_id IS NOT excluded.sheet_id OR repair_sources.view_id IS NOT excluded.view_id
               OR repair_sources.revision IS NOT excluded.revision OR repair_sources.fields_json IS NOT excluded.fields_json
               OR (excluded.scheduled_for IS NOT NULL AND repair_sources.scheduled_for IS NOT excluded.scheduled_for)""",
         (source_url, *scope, revision, json.dumps(snapshot["fields"], ensure_ascii=False), scheduled_for)),
    ])
    return SyncResult(len(rows), changed.rowcount, removed.rowcount, revision)


def delivery_status() -> str:
    db = storage.get_database()
    if isinstance(db, BothDatabase):
        result = db.execute(
            "SELECT 1 FROM _d1_outbox WHERE table_name IN ('repair_records','repair_sources') LIMIT 1",
        )
        return "本地已更新，D1 后台同步中" if result.fetchone() else "本地和 D1 均已同步"
    return "本地已更新" if isinstance(db, SQLiteDatabase) else "D1 已更新"


def associate_complaint(
    source_url: str, aliases: dict[str, Technician], customer_qq: str, message_id: str, complaint_at_ms: int,
) -> Technician | None:
    db = storage.get_database()
    lookup = "SELECT technician_name,technician_qq FROM repair_complaints WHERE message_id=? AND customer_qq=?"
    key = message_id, customer_qq
    saved = db.execute(lookup, key).fetchone()
    if saved:
        return Technician(*saved)

    candidates = db.execute(
        """SELECT r.document_id,r.sheet_id,r.view_id,r.record_id,r.technician_name,r.submitted_at_ms
           FROM repair_sources s JOIN repair_records r USING (document_id,sheet_id,view_id)
           WHERE s.source_url=? AND r.customer_qq=? AND r.visible=1 AND r.submitted_at_ms <= ?
           ORDER BY r.submitted_at_ms DESC LIMIT 2""",
        (source_url, customer_qq, complaint_at_ms),
    ).fetchall()
    if not candidates or (len(candidates) == 2 and candidates[0][-1] == candidates[1][-1]):
        return None
    *record_key, name, _ = candidates[0]
    alias = normalize_alias(name or "")
    if not alias:
        return None
    technician = aliases.get(alias)
    if technician is None:
        return None
    db.execute(
        """INSERT INTO repair_complaints
           (message_id,customer_qq,complaint_at_ms,document_id,sheet_id,view_id,record_id,technician_name,technician_qq)
           VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(message_id) DO NOTHING""",
        (message_id, customer_qq, complaint_at_ms, *record_key, *technician),
    )
    saved = db.execute(lookup, key).fetchone()
    return Technician(*saved) if saved else None
