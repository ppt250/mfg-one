"""Equipment ledger, daily inspection checks, and repair ticket workflow module."""

from __future__ import annotations

import sqlite3
from typing import Any

import audit
import db
import inbox
import workflow

EQUIPMENT_STATUSES = frozenset({"in_use", "idle", "maintenance", "down"})
CHECK_RESULTS = frozenset({"ok", "ng"})
REPAIR_TRANSITIONS: dict[str, frozenset[str]] = {
    "open": frozenset({"in_progress"}),
    "in_progress": frozenset({"closed"}),
    "closed": frozenset(),
}
_UPDATABLE_EQUIPMENT_FIELDS = frozenset({"name", "workshop", "status"})


# --- Equipment Ledger ---

def create_equipment(
    conn: sqlite3.Connection,
    code: str,
    name: str,
    workshop: str = "",
    status: str = "in_use",
    actor: str = "system",
) -> dict[str, Any]:
    """Create a new equipment ledger entry."""
    code = str(code).strip()
    name = str(name).strip()
    if not code:
        raise ValueError("Equipment code is required")
    if not name:
        raise ValueError("Equipment name is required")
    if status not in EQUIPMENT_STATUSES:
        raise ValueError(f"Invalid equipment status: {status}")

    ts = db.now_iso()
    try:
        with db.atomic(conn):
            cur = conn.execute(
                """
                INSERT INTO equipments (
                    code, name, workshop, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (code, name, str(workshop or "").strip(), status, ts, ts),
            )
            eq_id = int(cur.lastrowid)
            eq = dict(conn.execute("SELECT * FROM equipments WHERE id = ?", (eq_id,)).fetchone())
            audit.log(conn, actor, "create", "equipment", eq_id, None, eq)
    except sqlite3.IntegrityError as exc:
        raise ValueError(f"Duplicate equipment code: {code}") from exc
    return eq


def get_equipment(conn: sqlite3.Connection, equipment_id: int) -> dict[str, Any] | None:
    """Fetch an active equipment record by ID."""
    row = conn.execute(
        "SELECT * FROM equipments WHERE id = ? AND deleted_at IS NULL",
        (equipment_id,),
    ).fetchone()
    return db.row_to_dict(row)


def get_equipment_by_code(conn: sqlite3.Connection, code: str) -> dict[str, Any] | None:
    """Fetch an active equipment record by unique code."""
    row = conn.execute(
        "SELECT * FROM equipments WHERE code = ? AND deleted_at IS NULL",
        (str(code).strip(),),
    ).fetchone()
    return db.row_to_dict(row)


def list_equipments(
    conn: sqlite3.Connection,
    status: str | None = None,
    workshop: str | None = None,
) -> list[dict[str, Any]]:
    """List active equipment records with optional status/workshop filters."""
    clauses = ["deleted_at IS NULL"]
    params: list[Any] = []
    if status:
        clauses.append("status = ?")
        params.append(status)
    if workshop:
        clauses.append("workshop = ?")
        params.append(str(workshop).strip())

    sql = f"SELECT * FROM equipments WHERE {' AND '.join(clauses)} ORDER BY id ASC"
    rows = conn.execute(sql, params).fetchall()
    return db.rows_to_dicts(rows)


def update_equipment(
    conn: sqlite3.Connection,
    equipment_id: int,
    actor: str = "system",
    **fields: Any,
) -> dict[str, Any]:
    """Update allowed fields on an equipment record and log audit diff."""
    updates = {k: v for k, v in fields.items() if k in _UPDATABLE_EQUIPMENT_FIELDS}
    if not updates:
        raise ValueError("No valid fields provided for update")
    if "name" in updates:
        name_val = str(updates["name"]).strip()
        if not name_val:
            raise ValueError("Equipment name cannot be empty")
        updates["name"] = name_val
    if "workshop" in updates:
        updates["workshop"] = str(updates["workshop"] or "").strip()
    if "status" in updates and updates["status"] not in EQUIPMENT_STATUSES:
        raise ValueError(f"Invalid equipment status: {updates['status']}")

    with db.atomic(conn):
        row = conn.execute(
            "SELECT * FROM equipments WHERE id = ? AND deleted_at IS NULL",
            (equipment_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"Equipment {equipment_id} not found")
        before = dict(row)
        ts = db.now_iso()
        set_clauses = [f"{k} = ?" for k in updates]
        set_clauses.append("updated_at = ?")
        values = list(updates.values()) + [ts, equipment_id]
        conn.execute(f"UPDATE equipments SET {', '.join(set_clauses)} WHERE id = ?", values)
        after = dict(
            conn.execute("SELECT * FROM equipments WHERE id = ?", (equipment_id,)).fetchone()
        )
        audit.log(conn, actor, "update", "equipment", equipment_id, before, after)
        if "status" in updates and after["status"] != before["status"]:
            inbox.send(
                conn,
                to_role="production",
                title=f"设备状态变更: {after['code']} -> {after['status']}",
                body=f"设备 {after['code']} {after['name']} 状态由 {before['status']} 变更为 {after['status']}",
                ref_type="equipment",
                ref_id=equipment_id,
                actor=actor,
            )
    return after


def delete_equipment(
    conn: sqlite3.Connection,
    equipment_id: int,
    actor: str = "system",
) -> dict[str, Any]:
    """Soft-delete an equipment record with audit snapshot."""
    return db.soft_delete(conn, "equipments", equipment_id, actor=actor, entity="equipment")


# --- Equipment Checks ---

def create_check(
    conn: sqlite3.Connection,
    equipment_id: int,
    result: str,
    check_date: str | None = None,
    note: str = "",
    actor: str = "system",
) -> dict[str, Any]:
    """Record a daily equipment check (ok/ng).

    When result == 'ng', creates a todo for role 'production' in the same transaction.
    """
    if result not in CHECK_RESULTS:
        raise ValueError(f"Invalid check result: {result}")
    date_str = str(check_date or db.today_iso()).strip()
    note_str = str(note or "").strip()
    ts = db.now_iso()

    with db.atomic(conn):
        eq = get_equipment(conn, equipment_id)
        if eq is None:
            raise ValueError(f"Equipment {equipment_id} not found")

        cur = conn.execute(
            """
            INSERT INTO equipment_checks (
                equipment_id, check_date, result, note, actor, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (equipment_id, date_str, result, note_str, str(actor or "system"), ts, ts),
        )
        check_id = int(cur.lastrowid)
        chk = dict(
            conn.execute("SELECT * FROM equipment_checks WHERE id = ?", (check_id,)).fetchone()
        )
        audit.log(conn, actor, "create", "equipment_check", check_id, None, chk)

        if result == "ng":
            # 点检不合格就是故障：直接开维修单（设备转保养中、维修待办一起建）。
            # 原来只留一条「点检异常」待办，人到了现场还得再建一次维修单，
            # 而设备状态一直挂在「在用」，旁边的人照样开机。
            suffix = f"（{note_str}）" if note_str else ""
            create_repair(conn, equipment_id, f"点检异常{suffix}，需检修", actor=actor)
    return chk


def list_checks(
    conn: sqlite3.Connection,
    equipment_id: int | None = None,
    result: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """List equipment checks newest first."""
    clauses = ["ec.deleted_at IS NULL", "e.deleted_at IS NULL"]
    params: list[Any] = []
    if equipment_id is not None:
        clauses.append("ec.equipment_id = ?")
        params.append(equipment_id)
    if result:
        clauses.append("ec.result = ?")
        params.append(result)

    sql = f"""
        SELECT
            ec.*,
            e.code AS equipment_code,
            e.name AS equipment_name,
            e.workshop AS workshop
        FROM equipment_checks ec
        JOIN equipments e ON e.id = ec.equipment_id
        WHERE {' AND '.join(clauses)}
        ORDER BY ec.id DESC
        LIMIT ?
    """
    params.append(int(limit))
    rows = conn.execute(sql, params).fetchall()
    return db.rows_to_dicts(rows)


# --- Repairs ---

def create_repair(
    conn: sqlite3.Connection,
    equipment_id: int,
    description: str,
    actor: str = "system",
) -> dict[str, Any]:
    """Create a repair ticket (status='open'), set equipment to 'maintenance', and create production todo."""
    desc = str(description or "").strip()
    if not desc:
        raise ValueError("Repair description is required")

    ts = db.now_iso()
    with db.atomic(conn):
        eq = get_equipment(conn, equipment_id)
        if eq is None:
            raise ValueError(f"Equipment {equipment_id} not found")

        rp_no = db.next_doc_no(conn, "repairs", "RP")
        cur = conn.execute(
            """
            INSERT INTO repairs (
                no, equipment_id, description, status, created_at, updated_at
            ) VALUES (?, ?, ?, 'open', ?, ?)
            """,
            (rp_no, equipment_id, desc, ts, ts),
        )
        repair_id = int(cur.lastrowid)
        repair = dict(conn.execute("SELECT * FROM repairs WHERE id = ?", (repair_id,)).fetchone())
        audit.log(conn, actor, "create", "repair", repair_id, None, repair)

        if eq["status"] != "maintenance":
            conn.execute(
                "UPDATE equipments SET status = 'maintenance', updated_at = ? WHERE id = ?",
                (ts, equipment_id),
            )
            after_eq = dict(
                conn.execute("SELECT * FROM equipments WHERE id = ?", (equipment_id,)).fetchone()
            )
            audit.log(conn, actor, "update", "equipment", equipment_id, eq, after_eq)

        workflow.create_todo(
            conn,
            user_role="production",
            title=f"设备维修处理: {rp_no} {eq['code']} {eq['name']}",
            ref_type="repair",
            ref_id=repair_id,
            actor=actor,
        )
        repair["equipment_status"] = "maintenance"
    return repair


def transition_repair(
    conn: sqlite3.Connection,
    repair_id: int,
    to_status: str,
    actor: str = "system",
) -> dict[str, Any]:
    """Transition repair status (open -> in_progress -> closed).

    - On 'in_progress': creates a todo for role 'production'.
    - On 'closed': sets equipment back to 'in_use' (when no other active repairs remain)
      and sends an inbox message to role 'production'.
    """
    with db.atomic(conn):
        row = conn.execute(
            "SELECT * FROM repairs WHERE id = ? AND deleted_at IS NULL",
            (repair_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"Repair {repair_id} not found")
        before = dict(row)
        cur_status = before["status"]
        if to_status not in REPAIR_TRANSITIONS.get(cur_status, frozenset()):
            raise ValueError(
                f"Invalid repair transition: {cur_status} -> {to_status}"
            )

        ts = db.now_iso()
        conn.execute(
            "UPDATE repairs SET status = ?, updated_at = ? WHERE id = ?",
            (to_status, ts, repair_id),
        )
        after = dict(conn.execute("SELECT * FROM repairs WHERE id = ?", (repair_id,)).fetchone())
        audit.log(conn, actor, "transition", "repair", repair_id, before, after)

        eq_id = int(after["equipment_id"])
        eq = get_equipment(conn, eq_id)
        eq_status = eq["status"] if eq is not None else ""

        if to_status == "in_progress":
            workflow.create_todo(
                conn,
                user_role="production",
                title=f"设备维修中跟进: {after['no']}",
                ref_type="repair",
                ref_id=repair_id,
                actor=actor,
            )
        elif to_status == "closed":
            other_active = conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM repairs
                WHERE equipment_id = ?
                  AND id != ?
                  AND status IN ('open', 'in_progress')
                  AND deleted_at IS NULL
                """,
                (eq_id, repair_id),
            ).fetchone()["cnt"]
            if eq is not None and other_active == 0 and eq["status"] != "in_use":
                conn.execute(
                    "UPDATE equipments SET status = 'in_use', updated_at = ? WHERE id = ?",
                    (ts, eq_id),
                )
                after_eq = dict(
                    conn.execute("SELECT * FROM equipments WHERE id = ?", (eq_id,)).fetchone()
                )
                audit.log(conn, actor, "update", "equipment", eq_id, eq, after_eq)
                eq_status = "in_use"

            inbox.send(
                conn,
                to_role="production",
                title=f"设备维修已完成: {after['no']}",
                body=f"维修单 {after['no']} 已由 {actor} 关闭，设备状态: {eq_status}",
                ref_type="repair",
                ref_id=repair_id,
                actor=actor,
            )
            # 修完了，「维修处理」「维修中跟进」这两条都该收掉。
            workflow.close_todos_for(conn, "repair", repair_id, actor=actor)

        after["equipment_status"] = eq_status
    return after


def start_repair(
    conn: sqlite3.Connection,
    repair_id: int,
    actor: str = "system",
) -> dict[str, Any]:
    """Convenience helper to start an open repair ticket."""
    return transition_repair(conn, repair_id, "in_progress", actor=actor)


def close_repair(
    conn: sqlite3.Connection,
    repair_id: int,
    actor: str = "system",
) -> dict[str, Any]:
    """Convenience helper to close an in_progress repair ticket."""
    return transition_repair(conn, repair_id, "closed", actor=actor)


def get_repair(conn: sqlite3.Connection, repair_id: int) -> dict[str, Any] | None:
    """Fetch an active repair ticket with equipment info."""
    row = conn.execute(
        """
        SELECT
            r.*,
            e.code AS equipment_code,
            e.name AS equipment_name,
            e.workshop AS workshop,
            e.status AS equipment_status
        FROM repairs r
        JOIN equipments e ON e.id = r.equipment_id
        WHERE r.id = ? AND r.deleted_at IS NULL
        """,
        (repair_id,),
    ).fetchone()
    return db.row_to_dict(row)


def list_repairs(
    conn: sqlite3.Connection,
    equipment_id: int | None = None,
    status: str | None = None,
) -> list[dict[str, Any]]:
    """List active repair tickets newest first."""
    clauses = ["r.deleted_at IS NULL", "e.deleted_at IS NULL"]
    params: list[Any] = []
    if equipment_id is not None:
        clauses.append("r.equipment_id = ?")
        params.append(equipment_id)
    if status:
        clauses.append("r.status = ?")
        params.append(status)

    sql = f"""
        SELECT
            r.*,
            e.code AS equipment_code,
            e.name AS equipment_name,
            e.workshop AS workshop,
            e.status AS equipment_status
        FROM repairs r
        JOIN equipments e ON e.id = r.equipment_id
        WHERE {' AND '.join(clauses)}
        ORDER BY r.id DESC
    """
    rows = conn.execute(sql, params).fetchall()
    return db.rows_to_dicts(rows)


def delete_repair(
    conn: sqlite3.Connection,
    repair_id: int,
    actor: str = "system",
) -> dict[str, Any]:
    """Soft-delete a repair ticket with audit snapshot."""
    return db.soft_delete(conn, "repairs", repair_id, actor=actor, entity="repair")
