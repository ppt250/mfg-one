"""Quality inspections and 8-ring NCR case workflow module."""

from __future__ import annotations

import sqlite3
from typing import Any

import audit
import db
import inbox
import mdm
import stock
import workflow

INSPECTION_KINDS = frozenset({"iqc", "ipqc", "fqc"})
INSPECTION_RESULTS = frozenset({"pass", "fail"})

RING_NAMES: dict[int, str] = {
    1: "登记",
    2: "判问题",
    3: "处理方法",
    4: "返工/补发",
    5: "现场处理",
    6: "检查/复检",
    7: "成本确认",
    8: "关闭",
}

RING_OWNERS: dict[int, str] = {
    1: "quality",
    2: "quality",
    3: "quality",
    4: "warehouse",
    5: "production",
    6: "quality",
    # 环 7 是成本确认（返工工时、报废料、运费），财务在系统里就是管理层；
    # 原来写 "finance"，accounts.ROLES 里没有这个角色，这一环永远没人看到。
    7: "manager",
    8: "quality",
}


def can_advance(role: str, record: dict[str, Any]) -> bool:
    """这一环归谁推：当前环的负责人，管理员兜底。

    以前任何有质检写权限的人都能把八环从头点到尾，等于让质检替仓库返工、
    替生产处理现场、替财务确认成本——不是权限太松，是责任没落到人。
    """
    if str(role) == "admin":
        return True
    return str(role) == str(record.get("owner", ""))


def create_inspection(
    conn: sqlite3.Connection,
    kind: str,
    item_id: int,
    qty: float,
    result: str,
    inspector: str = "",
    ref_type: str = "",
    ref_id: int | None = None,
    actor: str = "system",
) -> dict[str, Any]:
    """Record a quality inspection (iqc/ipqc/fqc).

    If result == 'fail', automatically creates an NCR case at ring 1 (登记)
    and assigns a todo to the quality owner.
    """
    if kind not in INSPECTION_KINDS:
        raise ValueError(f"Invalid inspection kind: {kind}")
    if result not in INSPECTION_RESULTS:
        raise ValueError(f"Invalid inspection result: {result}")
    qty_val = db.round_qty(qty)
    if qty_val <= 0:
        raise ValueError("Inspection quantity must be positive")

    inspector_str = str(inspector or actor or "system").strip()
    ts = db.now_iso()

    with db.atomic(conn):
        item = mdm.get_item(conn, item_id)
        if item is None:
            raise ValueError(f"Item {item_id} not found")
        insp_no = db.next_doc_no(conn, "inspections", "QC")
        cur = conn.execute(
            """
            INSERT INTO inspections (
                no, kind, ref_type, ref_id, item_id, qty, result, inspector,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                insp_no,
                kind,
                str(ref_type or ""),
                ref_id,
                item_id,
                qty_val,
                result,
                inspector_str,
                ts,
                ts,
            ),
        )
        insp_id = int(cur.lastrowid)
        insp = dict(conn.execute("SELECT * FROM inspections WHERE id = ?", (insp_id,)).fetchone())
        audit.log(conn, actor, "create", "inspection", insp_id, None, insp)

        if result == "fail":
            case = create_case(
                conn,
                title=f"检验不合格[{kind.upper()}]: {item['code']} {item['name']} ({insp_no})",
                source_inspection_id=insp_id,
                actor=actor,
            )
            insp["case_id"] = case["id"]
            insp["case_no"] = case["no"]
    return insp


def create_case(
    conn: sqlite3.Connection,
    title: str,
    source_inspection_id: int | None = None,
    cost_cents: int = 0,
    actor: str = "system",
    source_return_id: int | None = None,
) -> dict[str, Any]:
    """Create an NCR case starting at ring 1 (登记) with initial event and todo."""
    title = str(title).strip()
    if not title:
        raise ValueError("Case title is required")
    cost_val = db.validate_cents(cost_cents)

    ts = db.now_iso()
    owner = RING_OWNERS[1]
    with db.atomic(conn):
        if source_inspection_id is not None:
            src = conn.execute(
                "SELECT id FROM inspections WHERE id = ? AND deleted_at IS NULL",
                (source_inspection_id,),
            ).fetchone()
            if src is None:
                raise ValueError(f"Inspection {source_inspection_id} not found")
        if source_return_id is not None:
            ret = conn.execute(
                "SELECT id FROM purchase_returns WHERE id = ? AND deleted_at IS NULL",
                (source_return_id,),
            ).fetchone()
            if ret is None:
                raise ValueError(f"Purchase return {source_return_id} not found")
        case_no = db.next_doc_no(conn, "cases", "NC")
        cur = conn.execute(
            """
            INSERT INTO cases (
                no, source_inspection_id, source_return_id, title, ring, status, owner,
                cost_cents, created_at, updated_at
            ) VALUES (?, ?, ?, ?, 1, 'open', ?, ?, ?, ?)
            """,
            (case_no, source_inspection_id, source_return_id, title, owner, cost_val, ts, ts),
        )
        case_id = int(cur.lastrowid)
        conn.execute(
            """
            INSERT INTO case_events (case_id, ring, note, actor, at, created_at, updated_at)
            VALUES (?, 1, ?, ?, ?, ?, ?)
            """,
            (case_id, "案件登记", actor, ts, ts, ts),
        )
        case = dict(conn.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone())
        case["ring_name"] = RING_NAMES[1]
        audit.log(conn, actor, "create", "case", case_id, None, case)

        workflow.create_todo(
            conn,
            user_role=owner,
            title=f"[环1:{RING_NAMES[1]}] {case_no} {title}",
            ref_type="case",
            ref_id=case_id,
            actor=actor,
        )
    return case


def advance_case(
    conn: sqlite3.Connection,
    case_id: int,
    note: str = "",
    actor: str = "system",
    cost_cents: int | None = None,
) -> dict[str, Any]:
    """Advance an NCR case by exactly one ring along the 8-ring workflow.

    Rings 1..7 advance to ring+1 and create a todo for the next ring's owner.
    Advancing at ring 8 closes the case (status='closed').
    Advancing a closed case raises ValueError.
    """
    with db.atomic(conn):
        row = conn.execute(
            "SELECT * FROM cases WHERE id = ? AND deleted_at IS NULL",
            (case_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"Case {case_id} not found")
        before = dict(row)
        if before["status"] == "closed":
            raise ValueError(f"Case {case_id} is already closed")

        cur_ring = int(before["ring"])
        new_cost = before["cost_cents"]
        if cost_cents is not None:
            new_cost = db.validate_cents(cost_cents)

        ts = db.now_iso()
        note_str = str(note or "").strip()

        if cur_ring >= 8:
            active_freeze = conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM stock_freezes
                WHERE ref_type = 'case' AND ref_id = ?
                  AND status = 'frozen' AND deleted_at IS NULL
                """,
                (case_id,),
            ).fetchone()
            if active_freeze is not None and int(active_freeze["cnt"]) > 0:
                raise ValueError(
                    f"案件 {before['no']} 仍有 {int(active_freeze['cnt'])} 条隔离冻结未处置，请先放行或报废后再关闭"
                )
            next_ring = 8
            next_status = "closed"
            next_owner = RING_OWNERS[8]
            event_note = note_str or "案件关闭"
        else:
            next_ring = cur_ring + 1
            next_status = "open"
            next_owner = RING_OWNERS[next_ring]
            event_note = note_str or f"推进至环{next_ring}:{RING_NAMES[next_ring]}"

        conn.execute(
            """
            UPDATE cases
            SET ring = ?, status = ?, owner = ?, cost_cents = ?, updated_at = ?
            WHERE id = ?
            """,
            (next_ring, next_status, next_owner, new_cost, ts, case_id),
        )
        conn.execute(
            """
            INSERT INTO case_events (case_id, ring, note, actor, at, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (case_id, next_ring, event_note, actor, ts, ts, ts),
        )

        after = dict(conn.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone())
        after["ring_name"] = RING_NAMES[next_ring]
        audit.log(conn, actor, "advance", "case", case_id, before, after)

        # 上一环的活儿已经做完（是它把案件推到这里的），那条待办必须自己收掉，
        # 否则一个案件走完八环就留下八条 open——待办列表成了流水账，没人信。
        workflow.close_todos_for(conn, "case", case_id, actor=actor)

        if next_status == "open":
            workflow.create_todo(
                conn,
                user_role=next_owner,
                title=f"[环{next_ring}:{RING_NAMES[next_ring]}] {after['no']} {after['title']}",
                ref_type="case",
                ref_id=case_id,
                actor=actor,
            )
        else:
            inbox.send(
                conn,
                to_role=next_owner,
                title=f"NCR案件已关闭: {after['no']}",
                body=f"{after['title']} — {event_note}（操作人: {actor}）",
                ref_type="case",
                ref_id=case_id,
                actor=actor,
            )
    return after


def get_inspection(conn: sqlite3.Connection, inspection_id: int) -> dict[str, Any] | None:
    """Fetch an active inspection by ID."""
    row = conn.execute(
        """
        SELECT ins.*, i.code AS item_code, i.name AS item_name, i.unit AS unit
        FROM inspections ins
        JOIN items i ON i.id = ins.item_id
        WHERE ins.id = ? AND ins.deleted_at IS NULL
        """,
        (inspection_id,),
    ).fetchone()
    return db.row_to_dict(row)


def list_inspections(
    conn: sqlite3.Connection,
    kind: str | None = None,
    result: str | None = None,
) -> list[dict[str, Any]]:
    """List active quality inspections newest first."""
    clauses = ["ins.deleted_at IS NULL"]
    params: list[Any] = []
    if kind:
        clauses.append("ins.kind = ?")
        params.append(kind)
    if result:
        clauses.append("ins.result = ?")
        params.append(result)

    sql = f"""
        SELECT ins.*, i.code AS item_code, i.name AS item_name, i.unit AS unit
        FROM inspections ins
        JOIN items i ON i.id = ins.item_id
        WHERE {' AND '.join(clauses)}
        ORDER BY ins.id DESC
    """
    rows = conn.execute(sql, params).fetchall()
    return db.rows_to_dicts(rows)


def list_case_events(conn: sqlite3.Connection, case_id: int) -> list[dict[str, Any]]:
    """List chronological ring events for a case."""
    rows = conn.execute(
        """
        SELECT * FROM case_events
        WHERE case_id = ? AND deleted_at IS NULL
        ORDER BY id ASC
        """,
        (case_id,),
    ).fetchall()
    events = []
    for r in rows:
        d = dict(r)
        d["ring_name"] = RING_NAMES.get(int(d["ring"]), "")
        events.append(d)
    return events


def note_case(
    conn: sqlite3.Connection,
    case_id: int,
    note: str,
    actor: str = "system",
) -> dict[str, Any]:
    """往案件时间线上记一句话：不推环、不改状态，只留痕。

    用途是「案子之外的事动了这条线」——比如关联的退货单被作废了。质检看时间线
    就知道那笔退货不算数了，不用等对账时才发现数字对不上。
    """
    text = str(note or "").strip()
    if not text:
        raise ValueError("备注不能为空")
    with db.atomic(conn):
        row = conn.execute(
            "SELECT * FROM cases WHERE id = ? AND deleted_at IS NULL", (case_id,)
        ).fetchone()
        if row is None:
            raise ValueError(f"案件 #{case_id} 不存在")
        ts = db.now_iso()
        conn.execute(
            """
            INSERT INTO case_events (case_id, ring, note, actor, at, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (case_id, int(row["ring"]), text, actor, ts, ts, ts),
        )
        conn.execute("UPDATE cases SET updated_at = ? WHERE id = ?", (ts, case_id))
    return get_case(conn, case_id)


def get_case(conn: sqlite3.Connection, case_id: int) -> dict[str, Any] | None:
    """Fetch an active NCR case along with its ring history events."""
    row = conn.execute(
        """
        SELECT c.*, pr.no AS source_return_no, pr.return_date AS source_return_date
        FROM cases c
        LEFT JOIN purchase_returns pr
               ON pr.id = c.source_return_id AND pr.deleted_at IS NULL
        WHERE c.id = ? AND c.deleted_at IS NULL
        """,
        (case_id,),
    ).fetchone()
    if row is None:
        return None
    case = dict(row)
    case["ring_name"] = RING_NAMES.get(int(case["ring"]), "")
    case["events"] = list_case_events(conn, case_id)
    return case


def list_cases(
    conn: sqlite3.Connection,
    status: str | None = None,
    owner: str | None = None,
) -> list[dict[str, Any]]:
    """List active NCR cases with optional status/owner filters."""
    clauses = ["deleted_at IS NULL"]
    params: list[Any] = []
    if status:
        clauses.append("status = ?")
        params.append(status)
    if owner:
        clauses.append("owner = ?")
        params.append(owner)

    sql = f"SELECT * FROM cases WHERE {' AND '.join(clauses)} ORDER BY id DESC"
    rows = conn.execute(sql, params).fetchall()
    result = []
    for r in rows:
        d = dict(r)
        d["ring_name"] = RING_NAMES.get(int(d["ring"]), "")
        result.append(d)
    return result


def freeze_for_case(
    conn: sqlite3.Connection,
    case_id: int,
    item_id: int,
    warehouse_id: int,
    qty: float,
    lot_no: str | None = None,
    actor: str = "system",
    note: str = "",
) -> dict[str, Any]:
    """Quarantine (freeze) stock associated with an open NCR case."""
    with db.atomic(conn):
        row = conn.execute(
            "SELECT * FROM cases WHERE id = ? AND deleted_at IS NULL",
            (case_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"Case {case_id} not found")
        if row["status"] == "closed":
            raise ValueError(f"Cannot freeze stock for closed case {row['no']}")
        return stock.freeze(
            conn,
            item_id=item_id,
            warehouse_id=warehouse_id,
            qty=qty,
            lot_no=lot_no,
            ref_type="case",
            ref_id=case_id,
            actor=actor,
            note=note,
        )


def list_case_freezes(conn: sqlite3.Connection, case_id: int) -> list[dict[str, Any]]:
    """List stock freeze records associated with a case newest first."""
    return stock.list_freezes(conn, ref_type="case", ref_id=case_id)


def release_case_freeze(
    conn: sqlite3.Connection,
    case_id: int,
    freeze_id: int,
    actor: str = "system",
) -> dict[str, Any]:
    """Release an active freeze belonging to the given NCR case."""
    with db.atomic(conn):
        row = conn.execute(
            "SELECT id FROM cases WHERE id = ? AND deleted_at IS NULL",
            (case_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"Case {case_id} not found")
        return stock.release_freeze(
            conn,
            freeze_id,
            actor=actor,
            ref_type="case",
            ref_id=case_id,
        )


def scrap_case_freeze(
    conn: sqlite3.Connection,
    case_id: int,
    freeze_id: int,
    actor: str = "system",
) -> dict[str, Any]:
    """Scrap an active freeze belonging to the given NCR case."""
    with db.atomic(conn):
        row = conn.execute(
            "SELECT id FROM cases WHERE id = ? AND deleted_at IS NULL",
            (case_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"Case {case_id} not found")
        return stock.scrap_freeze(
            conn,
            freeze_id,
            actor=actor,
            ref_type="case",
            ref_id=case_id,
        )


def delete_case(
    conn: sqlite3.Connection,
    case_id: int,
    actor: str = "system",
) -> dict[str, Any]:
    """Soft-delete an NCR case with audit snapshot (blocked if active freezes exist)."""
    with db.atomic(conn):
        active_freeze = conn.execute(
            """
            SELECT COUNT(*) AS cnt FROM stock_freezes
            WHERE ref_type = 'case' AND ref_id = ?
              AND status = 'frozen' AND deleted_at IS NULL
            """,
            (case_id,),
        ).fetchone()
        if active_freeze is not None and int(active_freeze["cnt"]) > 0:
            raise ValueError(
                f"Cannot delete case {case_id} with active stock freezes; release or scrap first"
            )
        return db.soft_delete(conn, "cases", case_id, actor=actor, entity="case")
