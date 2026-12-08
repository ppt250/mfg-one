"""Audit logging module: records create/update/delete/transition snapshots."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

import db


def _serialize(payload: Any) -> str | None:
    if payload is None:
        return None
    if isinstance(payload, str):
        return payload
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def _deserialize(raw: str | None) -> Any:
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return raw


def log(
    conn: sqlite3.Connection,
    actor: str,
    action: str,
    entity: str,
    entity_id: int | None,
    before: Any = None,
    after: Any = None,
) -> int:
    """Append an audit log record with JSON before/after snapshots."""
    if not actor or not str(actor).strip():
        actor = "system"
    if not action or not entity:
        raise ValueError("Audit log requires non-empty action and entity")

    ts = db.now_iso()
    before_json = _serialize(before)
    after_json = _serialize(after)
    with db.atomic(conn):
        cur = conn.execute(
            """
            INSERT INTO audit_logs (
                actor, action, entity, entity_id,
                before_json, after_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (str(actor), str(action), str(entity), entity_id, before_json, after_json, ts, ts),
        )
        return int(cur.lastrowid)


def _enrich(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["before"] = _deserialize(d.get("before_json"))
    d["after"] = _deserialize(d.get("after_json"))
    return d


def get_log(conn: sqlite3.Connection, log_id: int) -> dict[str, Any] | None:
    """Fetch a single audit log entry by ID."""
    row = conn.execute(
        "SELECT * FROM audit_logs WHERE id = ? AND deleted_at IS NULL",
        (log_id,),
    ).fetchone()
    return _enrich(row) if row is not None else None


def list_logs(
    conn: sqlite3.Connection,
    entity: str | None = None,
    entity_id: int | None = None,
    action: str | None = None,
    actor: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """List audit logs ordered newest first with optional filters."""
    clauses = ["deleted_at IS NULL"]
    params: list[Any] = []
    if entity:
        clauses.append("entity = ?")
        params.append(entity)
    if entity_id is not None:
        clauses.append("entity_id = ?")
        params.append(entity_id)
    if action:
        clauses.append("action = ?")
        params.append(action)
    if actor:
        clauses.append("actor = ?")
        params.append(actor)

    sql = f"SELECT * FROM audit_logs WHERE {' AND '.join(clauses)} ORDER BY id DESC LIMIT ?"
    params.append(int(limit))
    rows = conn.execute(sql, params).fetchall()
    return [_enrich(r) for r in rows]
