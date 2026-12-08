"""Manufacturing routing management: per-item current routing and ordered steps."""

from __future__ import annotations

import math
import sqlite3
from typing import Any

import audit
import db
import mdm

STEP_TYPES = frozenset({"internal", "outsource"})


def _validate_std_minutes(value: float | int | None) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("std_minutes must be a non-negative number")
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("std_minutes must be a non-negative number") from exc
    if not math.isfinite(num) or num < 0:
        raise ValueError("std_minutes must be finite and >= 0")
    return db.round_qty(num)


def _fetch_steps_by_routing_id(
    conn: sqlite3.Connection,
    routing_id: int,
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT
            rs.*,
            p.code AS supplier_code,
            p.name AS supplier_name
        FROM routing_steps rs
        LEFT JOIN partners p
            ON p.id = rs.supplier_id AND p.deleted_at IS NULL
        WHERE rs.routing_id = ?
          AND rs.deleted_at IS NULL
        ORDER BY rs.seq ASC, rs.id ASC
        """,
        (routing_id,),
    ).fetchall()
    return db.rows_to_dicts(rows)


def get_routing(conn: sqlite3.Connection, item_id: int) -> dict[str, Any] | None:
    """Fetch the active routing for an item (including ordered steps), or None."""
    row = conn.execute(
        """
        SELECT * FROM routings
        WHERE item_id = ? AND deleted_at IS NULL
        ORDER BY id DESC
        LIMIT 1
        """,
        (item_id,),
    ).fetchone()
    if row is None:
        return None
    route = dict(row)
    route["steps"] = _fetch_steps_by_routing_id(conn, int(route["id"]))
    return route


def upsert_routing(
    conn: sqlite3.Connection,
    item_id: int,
    version: str,
    actor: str = "system",
) -> dict[str, Any]:
    """Create or update the active current routing version for an item.

    Updating a routing never mutates snapshots on already-created work orders.
    """
    ver = str(version or "").strip()
    if not ver:
        raise ValueError("Routing version is required")

    ts = db.now_iso()
    with db.atomic(conn):
        if mdm.get_item(conn, item_id) is None:
            raise ValueError(f"Item {item_id} not found")
        existing = conn.execute(
            """
            SELECT * FROM routings
            WHERE item_id = ? AND deleted_at IS NULL
            LIMIT 1
            """,
            (item_id,),
        ).fetchone()
        if existing is None:
            cur = conn.execute(
                """
                INSERT INTO routings (item_id, version, created_at, updated_at)
                VALUES (?, ?, ?, ?)
                """,
                (item_id, ver, ts, ts),
            )
            routing_id = int(cur.lastrowid)
            after = dict(
                conn.execute("SELECT * FROM routings WHERE id = ?", (routing_id,)).fetchone()
            )
            audit.log(conn, actor, "create", "routing", routing_id, None, after)
        else:
            routing_id = int(existing["id"])
            before = dict(existing)
            conn.execute(
                "UPDATE routings SET version = ?, updated_at = ? WHERE id = ?",
                (ver, ts, routing_id),
            )
            after = dict(
                conn.execute("SELECT * FROM routings WHERE id = ?", (routing_id,)).fetchone()
            )
            audit.log(conn, actor, "update", "routing", routing_id, before, after)

        after["steps"] = _fetch_steps_by_routing_id(conn, routing_id)
    return after


def add_step(
    conn: sqlite3.Connection,
    item_id: int,
    name: str,
    step_type: str = "internal",
    supplier_id: int | None = None,
    std_minutes: float | int | None = None,
    actor: str = "system",
) -> dict[str, Any]:
    """Append a step (seq = max + 1) to the item's active routing."""
    step_name = str(name or "").strip()
    if not step_name:
        raise ValueError("Step name is required")
    stype = str(step_type or "").strip()
    if stype not in STEP_TYPES:
        raise ValueError(f"Invalid step_type: {step_type}")
    std_val = _validate_std_minutes(std_minutes)

    if isinstance(supplier_id, bool):
        raise ValueError("Invalid supplier_id")
    sup_id: int | None = int(supplier_id) if supplier_id is not None else None

    if stype == "outsource" and sup_id is None:
        raise ValueError("Outsource step requires supplier_id")
    if stype == "internal" and sup_id is not None:
        raise ValueError("Internal step cannot specify supplier_id")

    ts = db.now_iso()
    with db.atomic(conn):
        if mdm.get_item(conn, item_id) is None:
            raise ValueError(f"Item {item_id} not found")
        if stype == "outsource":
            partner = mdm.get_partner(conn, sup_id)  # type: ignore[arg-type]
            if partner is None:
                raise ValueError(f"Supplier {sup_id} not found")
            if partner["kind"] != "supplier":
                raise ValueError(f"Partner {sup_id} is not a supplier (kind={partner['kind']})")

        route_row = conn.execute(
            """
            SELECT * FROM routings
            WHERE item_id = ? AND deleted_at IS NULL
            LIMIT 1
            """,
            (item_id,),
        ).fetchone()
        if route_row is None:
            cur = conn.execute(
                """
                INSERT INTO routings (item_id, version, created_at, updated_at)
                VALUES (?, 'v1', ?, ?)
                """,
                (item_id, ts, ts),
            )
            routing_id = int(cur.lastrowid)
            created_route = dict(
                conn.execute("SELECT * FROM routings WHERE id = ?", (routing_id,)).fetchone()
            )
            audit.log(conn, actor, "create", "routing", routing_id, None, created_route)
        else:
            routing_id = int(route_row["id"])

        max_row = conn.execute(
            """
            SELECT COALESCE(MAX(seq), 0) AS max_seq
            FROM routing_steps
            WHERE routing_id = ? AND deleted_at IS NULL
            """,
            (routing_id,),
        ).fetchone()
        next_seq = int(max_row["max_seq"]) + 1 if max_row is not None else 1

        cur = conn.execute(
            """
            INSERT INTO routing_steps (
                routing_id, seq, name, step_type, supplier_id, std_minutes,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (routing_id, next_seq, step_name, stype, sup_id, std_val, ts, ts),
        )
        step_id = int(cur.lastrowid)
        step = dict(
            conn.execute("SELECT * FROM routing_steps WHERE id = ?", (step_id,)).fetchone()
        )
        audit.log(conn, actor, "create", "routing_step", step_id, None, step)
    return step


def remove_step(
    conn: sqlite3.Connection,
    step_id: int,
    actor: str = "system",
) -> dict[str, Any]:
    """Soft-delete a routing step with pre-delete audit snapshot."""
    return db.soft_delete(conn, "routing_steps", step_id, actor=actor, entity="routing_step")


def list_steps(conn: sqlite3.Connection, item_id: int) -> list[dict[str, Any]]:
    """List active routing steps for an item ordered by seq ascending."""
    row = conn.execute(
        """
        SELECT id FROM routings
        WHERE item_id = ? AND deleted_at IS NULL
        ORDER BY id DESC
        LIMIT 1
        """,
        (item_id,),
    ).fetchone()
    if row is None:
        return []
    return _fetch_steps_by_routing_id(conn, int(row["id"]))
