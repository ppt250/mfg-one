"""Internal message inbox module (replaces WeChat/DingTalk work notices)."""

from __future__ import annotations

import sqlite3
from typing import Any

import audit
import db


def send(
    conn: sqlite3.Connection,
    to_role: str,
    title: str,
    body: str = "",
    ref_type: str = "",
    ref_id: int | None = None,
    actor: str = "system",
) -> dict[str, Any]:
    """Send an internal message to a role/user."""
    to_role = str(to_role).strip()
    title = str(title).strip()
    if not to_role:
        raise ValueError("to_role is required")
    if not title:
        raise ValueError("title is required")

    ts = db.now_iso()
    with db.atomic(conn):
        cur = conn.execute(
            """
            INSERT INTO messages (
                to_role, title, body, ref_type, ref_id, is_read,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 0, ?, ?)
            """,
            (to_role, title, str(body or ""), str(ref_type or ""), ref_id, ts, ts),
        )
        msg_id = int(cur.lastrowid)
        row = conn.execute("SELECT * FROM messages WHERE id = ?", (msg_id,)).fetchone()
        msg = dict(row)
        audit.log(conn, actor, "create", "message", msg_id, None, msg)
    return msg


def get_message(conn: sqlite3.Connection, message_id: int) -> dict[str, Any] | None:
    """Fetch an active message by ID."""
    row = conn.execute(
        "SELECT * FROM messages WHERE id = ? AND deleted_at IS NULL",
        (message_id,),
    ).fetchone()
    return db.row_to_dict(row)


def list_messages(
    conn: sqlite3.Connection,
    role: str | None = None,
    unread_only: bool = False,
    roles: tuple[str, ...] | None = None,
) -> list[dict[str, Any]]:
    """List internal messages, optionally filtered by recipient role(s) or unread state.

    `roles` 用来兜历史数据：以前有发给 planner/finance 的消息，这两个角色现在并进了
    production/manager，收件人得一起查到，不然那些消息永远没人看见。
    """
    clauses = ["deleted_at IS NULL"]
    params: list[Any] = []
    if roles:
        placeholders = ",".join("?" * len(roles))
        clauses.append(f"to_role IN ({placeholders})")
        params.extend(roles)
    elif role:
        clauses.append("to_role = ?")
        params.append(role)
    if unread_only:
        clauses.append("is_read = 0")

    sql = f"SELECT * FROM messages WHERE {' AND '.join(clauses)} ORDER BY id DESC"
    rows = conn.execute(sql, params).fetchall()
    return db.rows_to_dicts(rows)


def mark_read(
    conn: sqlite3.Connection,
    message_id: int,
    actor: str = "system",
) -> dict[str, Any]:
    """Mark an internal message as read."""
    with db.atomic(conn):
        row = conn.execute(
            "SELECT * FROM messages WHERE id = ? AND deleted_at IS NULL",
            (message_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"Message {message_id} not found")
        before = dict(row)
        ts = db.now_iso()
        conn.execute(
            "UPDATE messages SET is_read = 1, updated_at = ? WHERE id = ?",
            (ts, message_id),
        )
        after = dict(
            conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
        )
        audit.log(conn, actor, "update", "message", message_id, before, after)
    return after


def delete_message(
    conn: sqlite3.Connection,
    message_id: int,
    actor: str = "system",
) -> dict[str, Any]:
    """Soft-delete a message with audit snapshot."""
    return db.soft_delete(conn, "messages", message_id, actor=actor, entity="message")


def notify_external(
    channel: str,
    recipient: str,
    title: str,
    body: str = "",
) -> dict[str, Any]:
    """Placeholder stub for v0.3 external webhook push (DingTalk/WeChat/Email).

    v0.1 does not implement or trigger any outbound network calls.
    """
    return {
        "sent": False,
        "reason": "v0.1 stub: external notification not implemented",
        "channel": channel,
        "recipient": recipient,
        "title": title,
        "body": body,
    }
