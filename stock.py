"""Warehouse stock ledger and balances module.

Design iron rule: stock balances are ONLY ever mutated by posting a stock_move
within a single transaction. Negative balances are strictly forbidden.
"""

from __future__ import annotations

import sqlite3
from decimal import Decimal
from typing import Any

import audit
import db
import inbox
import mdm
import workflow

MOVE_KINDS = frozenset(
    {"in_purchase", "in_prod", "out_ship", "out_prod", "out_purchase", "adjust"}
)
INBOUND_KINDS = frozenset({"in_purchase", "in_prod"})
# out_purchase：收货之后退给供应商。和 out_ship 分开记，销售出库统计和成本口径
# 才不会被退货串味；库存流水上也能一眼看出「这批货是退回去的」。
OUTBOUND_KINDS = frozenset({"out_ship", "out_prod", "out_purchase"})
FREEZE_STATUSES = frozenset({"frozen", "released", "scrapped"})
STOCKTAKE_TRANSITIONS: dict[str, frozenset[str]] = {
    "draft": frozenset({"counted", "cancelled"}),
    "counted": frozenset({"adjusted", "cancelled"}),
    "adjusted": frozenset(),
    "cancelled": frozenset(),
}


def _normalize_lot_no(lot_no: str | None) -> str | None:
    if lot_no is None:
        return None
    cleaned = str(lot_no).strip()
    return cleaned if cleaned else None


def _lot_balance_dec(
    conn: sqlite3.Connection,
    item_id: int,
    warehouse_id: int,
    lot_no: str,
) -> Decimal:
    row = conn.execute(
        """
        SELECT COALESCE(SUM(qty), 0.0) AS lot_qty
        FROM stock_moves
        WHERE item_id = ?
          AND warehouse_id = ?
          AND lot_no = ?
          AND deleted_at IS NULL
        """,
        (item_id, warehouse_id, lot_no),
    ).fetchone()
    return Decimal(str(db.round_qty(row["lot_qty"]))) if row is not None else Decimal("0")


def _active_frozen_totals(
    conn: sqlite3.Connection,
    item_id: int,
    warehouse_id: int,
    lot_no: str | None = None,
) -> tuple[Decimal, Decimal, Decimal]:
    """Return (total_frozen, wh_level_frozen, lot_specific_frozen) for active freezes."""
    row = conn.execute(
        """
        SELECT
            COALESCE(SUM(qty), 0.0) AS total_frozen,
            COALESCE(
                SUM(CASE WHEN lot_no IS NULL OR TRIM(lot_no) = '' THEN qty ELSE 0.0 END),
                0.0
            ) AS wh_frozen,
            COALESCE(
                SUM(CASE WHEN ? IS NOT NULL AND lot_no = ? THEN qty ELSE 0.0 END),
                0.0
            ) AS lot_frozen
        FROM stock_freezes
        WHERE item_id = ?
          AND warehouse_id = ?
          AND status = 'frozen'
          AND deleted_at IS NULL
        """,
        (lot_no, lot_no, item_id, warehouse_id),
    ).fetchone()
    if row is None:
        return Decimal("0"), Decimal("0"), Decimal("0")
    return (
        Decimal(str(db.round_qty(row["total_frozen"]))),
        Decimal(str(db.round_qty(row["wh_frozen"]))),
        Decimal(str(db.round_qty(row["lot_frozen"]))),
    )


def frozen_qty(
    conn: sqlite3.Connection,
    item_id: int,
    warehouse_id: int,
    lot_no: str | None = None,
) -> float:
    """Return active frozen quantity for an item in a warehouse or specific lot.

    - lot_no is None/blank: total active frozen qty in (item_id, warehouse_id),
      summing both whole-warehouse freezes and lot-specific freezes.
    - lot_no is non-empty: active frozen qty explicitly bound to that lot_no.
      (Use available_qty() for outbound/freeze eligibility which also applies
      whole-warehouse freezes against the warehouse total pool.)
    """
    lot_val = _normalize_lot_no(lot_no)
    total_frozen, _wh_frozen, lot_frozen = _active_frozen_totals(
        conn, item_id, warehouse_id, lot_val
    )
    return db.round_qty(total_frozen if lot_val is None else lot_frozen)


def available_qty(
    conn: sqlite3.Connection,
    item_id: int,
    warehouse_id: int,
    lot_no: str | None = None,
) -> float:
    """Return available (unfrozen) stock quantity for an item in a warehouse or lot.

    Semantics (整仓冻结先占总量口径):
    - Warehouse scope (lot_no is None or blank):
        available = max(0, warehouse_balance - total_active_frozen)
      where total_active_frozen sums all active freezes (status='frozen') in this
      warehouse for the item, including both whole-warehouse freezes (lot_no IS NULL)
      and lot-specific freezes.
    - Lot scope (lot_no is non-empty):
        lot_unfrozen = lot_balance - lot_specific_frozen
        wh_available = warehouse_balance - total_active_frozen
        available = max(0, min(lot_unfrozen, wh_available))
      Whole-warehouse freezes (lot_no IS NULL) occupy the warehouse total pool first,
      capping any lot's available quantity so neither lot-level freezes nor
      whole-warehouse freezes can be breached by outbound moves or additional freezes.
    """
    lot_val = _normalize_lot_no(lot_no)
    wh_bal = Decimal(str(balance(conn, item_id, warehouse_id)))
    total_frozen, _wh_frozen, lot_frozen = _active_frozen_totals(
        conn, item_id, warehouse_id, lot_val
    )
    wh_avail = wh_bal - total_frozen
    if lot_val is None:
        return db.round_qty(max(Decimal("0"), wh_avail))

    lot_bal = _lot_balance_dec(conn, item_id, warehouse_id, lot_val)
    lot_unfrozen = lot_bal - lot_frozen
    return db.round_qty(max(Decimal("0"), min(lot_unfrozen, wh_avail)))


def post_move(
    conn: sqlite3.Connection,
    kind: str,
    item_id: int,
    warehouse_id: int,
    qty: float,
    ref_type: str = "",
    ref_id: int | None = None,
    note: str = "",
    actor: str = "system",
    lot_no: str | None = None,
) -> dict[str, Any]:
    """Post a stock move and atomically update stock_balances.

    - Inbound kinds (in_purchase, in_prod): qty must be > 0.
    - Outbound kinds (out_ship, out_prod, out_purchase): deducts abs(qty) (accepts negative or positive qty != 0).
    - Adjust kind: qty is signed directly (!= 0).
    - Optional lot_no tags batch/lot movements (commonly on inbound moves).
    - Negative resulting balance ALWAYS raises ValueError (including adjust and lot balance).
    """
    if kind not in MOVE_KINDS:
        raise ValueError(f"Invalid stock move kind: {kind}")

    note_str = str(note or "").strip()
    if kind == "adjust" and not note_str:
        raise ValueError("Stock adjustment (kind='adjust') requires a non-empty note")

    lot_val: str | None = None
    if lot_no is not None:
        cleaned = str(lot_no).strip()
        lot_val = cleaned if cleaned else None

    raw_qty = db.round_qty(qty)
    if raw_qty == 0:
        raise ValueError("Stock move quantity cannot be zero")

    if kind in INBOUND_KINDS:
        if raw_qty < 0:
            raise ValueError(f"Inbound move '{kind}' requires positive qty")
        signed_qty = raw_qty
    elif kind in OUTBOUND_KINDS:
        signed_qty = -abs(raw_qty)
    else:
        signed_qty = raw_qty

    with db.atomic(conn):
        if mdm.get_item(conn, item_id) is None:
            raise ValueError(f"Item {item_id} not found")
        if mdm.get_warehouse(conn, warehouse_id) is None:
            raise ValueError(f"Warehouse {warehouse_id} not found")

        bal_row = conn.execute(
            """
            SELECT id, qty FROM stock_balances
            WHERE item_id = ? AND warehouse_id = ? AND deleted_at IS NULL
            """,
            (item_id, warehouse_id),
        ).fetchone()
        current_qty = db.round_qty(bal_row["qty"]) if bal_row is not None else 0.0
        new_qty = db.round_qty(current_qty + signed_qty)
        if new_qty < 0:
            raise ValueError(
                f"Insufficient stock for item {item_id} in warehouse {warehouse_id}: "
                f"current={current_qty}, delta={signed_qty}"
            )

        if lot_val is not None and signed_qty < 0:
            lot_cur = db.round_qty(_lot_balance_dec(conn, item_id, warehouse_id, lot_val))
            if db.round_qty(lot_cur + signed_qty) < 0:
                raise ValueError(
                    f"Insufficient lot stock for item {item_id} lot '{lot_val}' in warehouse {warehouse_id}: "
                    f"current={lot_cur}, delta={signed_qty}"
                )

        if kind in OUTBOUND_KINDS:
            avail_val = Decimal(str(available_qty(conn, item_id, warehouse_id, lot_no=lot_val)))
            need_out = Decimal(str(abs(signed_qty)))
            if need_out > avail_val:
                scope = f"lot '{lot_val}'" if lot_val is not None else "warehouse"
                raise ValueError(
                    f"Insufficient stock (available/unfrozen) for item {item_id} ({scope}) "
                    f"in warehouse {warehouse_id}: available={db.round_qty(avail_val)}, "
                    f"requested={db.round_qty(need_out)}"
                )

        ts = db.now_iso()
        move_no = db.next_doc_no(conn, "stock_moves", "SM")
        cur = conn.execute(
            """
            INSERT INTO stock_moves (
                no, kind, item_id, warehouse_id, qty, lot_no, ref_type, ref_id, note,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                move_no,
                kind,
                item_id,
                warehouse_id,
                signed_qty,
                lot_val,
                str(ref_type or ""),
                ref_id,
                note_str if kind == "adjust" else str(note or ""),
                ts,
                ts,
            ),
        )
        move_id = int(cur.lastrowid)

        conn.execute(
            """
            INSERT INTO stock_balances (item_id, warehouse_id, qty, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(item_id, warehouse_id) DO UPDATE SET
                qty = excluded.qty,
                updated_at = excluded.updated_at,
                deleted_at = NULL
            """,
            (item_id, warehouse_id, new_qty, ts, ts),
        )

        move = dict(conn.execute("SELECT * FROM stock_moves WHERE id = ?", (move_id,)).fetchone())
        move["balance_after"] = new_qty
        audit.log(
            conn,
            actor,
            "post_move",
            "stock_move",
            move_id,
            {"item_id": item_id, "warehouse_id": warehouse_id, "balance": current_qty},
            move,
        )
    return move


def post_outbound_fifo(
    conn: sqlite3.Connection,
    kind: str,
    item_id: int,
    warehouse_id: int,
    qty: float,
    ref_type: str = "",
    ref_id: int | None = None,
    note: str = "",
    actor: str = "system",
) -> list[dict[str, Any]]:
    """Post outbound move(s) consuming non-lot stock first, then lots in FIFO inbound order.

    Every move goes through post_move() within a single atomic transaction so
    warehouse balances and lot_balances() stay in sync and negative-stock guards apply.
    """
    if kind not in OUTBOUND_KINDS:
        raise ValueError(f"FIFO outbound requires an outbound kind (got '{kind}')")
    qty_val = db.round_qty(qty)
    if qty_val <= 0:
        raise ValueError("Outbound stock quantity must be positive")

    need = Decimal(str(qty_val))
    with db.atomic(conn):
        if mdm.get_item(conn, item_id) is None:
            raise ValueError(f"Item {item_id} not found")
        if mdm.get_warehouse(conn, warehouse_id) is None:
            raise ValueError(f"Warehouse {warehouse_id} not found")

        cur_avail = Decimal(str(available_qty(conn, item_id, warehouse_id, lot_no=None)))
        if need > cur_avail:
            cur_total = balance(conn, item_id, warehouse_id)
            raise ValueError(
                f"Insufficient stock for item {item_id} in warehouse {warehouse_id}: "
                f"current={cur_total}, available={db.round_qty(cur_avail)}, delta={-qty_val}"
            )

        unassigned_row = conn.execute(
            """
            SELECT COALESCE(SUM(qty), 0.0) AS qty
            FROM stock_moves
            WHERE item_id = ?
              AND warehouse_id = ?
              AND deleted_at IS NULL
              AND (lot_no IS NULL OR TRIM(lot_no) = '')
            """,
            (item_id, warehouse_id),
        ).fetchone()
        unassigned = Decimal(str(db.round_qty(unassigned_row["qty"])))

        moves: list[dict[str, Any]] = []
        remaining = need

        if unassigned > 0:
            take = min(remaining, unassigned)
            if take > 0:
                moves.append(
                    post_move(
                        conn,
                        kind=kind,
                        item_id=item_id,
                        warehouse_id=warehouse_id,
                        qty=db.round_qty(take),
                        ref_type=ref_type,
                        ref_id=ref_id,
                        note=note,
                        actor=actor,
                        lot_no=None,
                    )
                )
                remaining -= take

        if remaining > 0:
            lot_rows = conn.execute(
                """
                SELECT
                    lot_no,
                    SUM(qty) AS qty
                FROM stock_moves
                WHERE item_id = ?
                  AND warehouse_id = ?
                  AND deleted_at IS NULL
                  AND lot_no IS NOT NULL
                  AND TRIM(lot_no) != ''
                GROUP BY lot_no
                HAVING SUM(qty) > 1e-9
                ORDER BY
                    MIN(CASE WHEN qty > 0 THEN created_at END) ASC,
                    MIN(CASE WHEN qty > 0 THEN id END) ASC,
                    lot_no ASC
                """,
                (item_id, warehouse_id),
            ).fetchall()
            for lr in lot_rows:
                lot_avail = Decimal(
                    str(available_qty(conn, item_id, warehouse_id, lot_no=lr["lot_no"]))
                )
                if lot_avail <= 0:
                    continue
                take = min(remaining, lot_avail)
                if take > 0:
                    moves.append(
                        post_move(
                            conn,
                            kind=kind,
                            item_id=item_id,
                            warehouse_id=warehouse_id,
                            qty=db.round_qty(take),
                            ref_type=ref_type,
                            ref_id=ref_id,
                            note=note,
                            actor=actor,
                            lot_no=lr["lot_no"],
                        )
                    )
                    remaining -= take
                if remaining <= 0:
                    break

        if remaining > 0:
            raise ValueError(
                f"Insufficient stock (available across lots) for item {item_id} in warehouse {warehouse_id}: "
                f"shortfall={db.round_qty(remaining)}"
            )
    return moves


def balance(
    conn: sqlite3.Connection,
    item_id: int,
    warehouse_id: int | None = None,
) -> float:
    """Return current stock balance for an item (optionally scoped to one warehouse)."""
    if warehouse_id is not None:
        row = conn.execute(
            """
            SELECT qty FROM stock_balances
            WHERE item_id = ? AND warehouse_id = ? AND deleted_at IS NULL
            """,
            (item_id, warehouse_id),
        ).fetchone()
        return db.round_qty(row["qty"]) if row is not None else 0.0

    row = conn.execute(
        """
        SELECT COALESCE(SUM(qty), 0.0) AS total
        FROM stock_balances
        WHERE item_id = ? AND deleted_at IS NULL
        """,
        (item_id,),
    ).fetchone()
    return db.round_qty(row["total"]) if row is not None else 0.0


def list_moves(
    conn: sqlite3.Connection,
    item_id: int | None = None,
    warehouse_id: int | None = None,
    kind: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """List stock move ledger entries newest first."""
    clauses = ["sm.deleted_at IS NULL"]
    params: list[Any] = []
    if item_id is not None:
        clauses.append("sm.item_id = ?")
        params.append(item_id)
    if warehouse_id is not None:
        clauses.append("sm.warehouse_id = ?")
        params.append(warehouse_id)
    if kind:
        clauses.append("sm.kind = ?")
        params.append(kind)

    sql = f"""
        SELECT
            sm.*,
            i.code AS item_code,
            i.name AS item_name,
            i.unit AS unit,
            w.code AS warehouse_code,
            w.name AS warehouse_name
        FROM stock_moves sm
        JOIN items i ON i.id = sm.item_id
        JOIN warehouses w ON w.id = sm.warehouse_id
        WHERE {' AND '.join(clauses)}
        ORDER BY sm.id DESC
        LIMIT ?
    """
    params.append(int(limit))
    rows = conn.execute(sql, params).fetchall()
    return db.rows_to_dicts(rows)


def list_balances(
    conn: sqlite3.Connection,
    item_id: int | None = None,
    warehouse_id: int | None = None,
    low_threshold: float | None = None,
) -> list[dict[str, Any]]:
    """List current stock balances joined with item and warehouse info."""
    clauses = ["sb.deleted_at IS NULL", "i.deleted_at IS NULL", "w.deleted_at IS NULL"]
    params: list[Any] = []
    if item_id is not None:
        clauses.append("sb.item_id = ?")
        params.append(item_id)
    if warehouse_id is not None:
        clauses.append("sb.warehouse_id = ?")
        params.append(warehouse_id)
    if low_threshold is not None:
        clauses.append("sb.qty <= ?")
        params.append(db.round_qty(low_threshold))

    sql = f"""
        SELECT
            sb.*,
            i.code AS item_code,
            i.name AS item_name,
            i.unit AS unit,
            i.kind AS item_kind,
            i.safety_stock AS safety_stock,
            w.code AS warehouse_code,
            w.name AS warehouse_name,
            COALESCE(sf.frozen_qty, 0.0) AS frozen_qty
        FROM stock_balances sb
        JOIN items i ON i.id = sb.item_id
        JOIN warehouses w ON w.id = sb.warehouse_id
        LEFT JOIN (
            SELECT item_id, warehouse_id, SUM(qty) AS frozen_qty
            FROM stock_freezes
            WHERE status = 'frozen' AND deleted_at IS NULL
            GROUP BY item_id, warehouse_id
        ) sf ON sf.item_id = sb.item_id AND sf.warehouse_id = sb.warehouse_id
        WHERE {' AND '.join(clauses)}
        ORDER BY i.code ASC, w.code ASC
    """
    rows = conn.execute(sql, params).fetchall()
    result: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        bal = Decimal(str(db.round_qty(d["qty"])))
        frz = Decimal(str(db.round_qty(d["frozen_qty"] or 0.0)))
        d["qty"] = db.round_qty(bal)
        d["frozen_qty"] = db.round_qty(frz)
        d["available_qty"] = db.round_qty(max(Decimal("0"), bal - frz))
        result.append(d)
    return result


def stock_alerts(
    conn: sqlite3.Connection,
    warehouse_id: int | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Return stock alert lists split by safety_stock rules.

    - out_of_stock: balance <= 0
    - low_stock: 0 < balance <= safety_stock
    """
    if warehouse_id is not None:
        rows = conn.execute(
            """
            SELECT
                i.id AS item_id,
                i.code AS item_code,
                i.name AS item_name,
                i.unit AS unit,
                i.kind AS item_kind,
                i.safety_stock AS safety_stock,
                COALESCE(sb.qty, 0.0) AS qty
            FROM items i
            LEFT JOIN stock_balances sb
              ON sb.item_id = i.id AND sb.warehouse_id = ? AND sb.deleted_at IS NULL
            WHERE i.deleted_at IS NULL
            ORDER BY i.code ASC
            """,
            (warehouse_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT
                i.id AS item_id,
                i.code AS item_code,
                i.name AS item_name,
                i.unit AS unit,
                i.kind AS item_kind,
                i.safety_stock AS safety_stock,
                COALESCE(SUM(CASE WHEN w.id IS NOT NULL THEN sb.qty ELSE 0.0 END), 0.0) AS qty
            FROM items i
            LEFT JOIN stock_balances sb
              ON sb.item_id = i.id AND sb.deleted_at IS NULL
            LEFT JOIN warehouses w
              ON w.id = sb.warehouse_id AND w.deleted_at IS NULL
            WHERE i.deleted_at IS NULL
            GROUP BY i.id
            ORDER BY i.code ASC
            """
        ).fetchall()

    out_of_stock: list[dict[str, Any]] = []
    low_stock: list[dict[str, Any]] = []
    for r in rows:
        qty = db.round_qty(r["qty"])
        safety = int(r["safety_stock"] or 0)
        entry = {
            "item_id": int(r["item_id"]),
            "item_code": r["item_code"],
            "item_name": r["item_name"],
            "unit": r["unit"],
            "item_kind": r["item_kind"],
            "qty": qty,
            "safety_stock": safety,
            "shortfall": db.round_qty(max(0.0, safety - qty)),
        }
        if qty <= 0:
            entry["alert_type"] = "out_of_stock"
            out_of_stock.append(entry)
        elif qty <= safety:
            entry["alert_type"] = "low_stock"
            low_stock.append(entry)

    return {
        "out_of_stock": out_of_stock,
        "low_stock": low_stock,
    }


def lot_balances(
    conn: sqlite3.Connection,
    item_id: int | None = None,
    warehouse_id: int | None = None,
    lot_no: str | None = None,
) -> list[dict[str, Any]]:
    """Aggregate stock balances grouped by (item, warehouse, lot_no) for non-empty lots."""
    clauses = [
        "sm.deleted_at IS NULL",
        "i.deleted_at IS NULL",
        "w.deleted_at IS NULL",
        "sm.lot_no IS NOT NULL",
        "TRIM(sm.lot_no) != ''",
    ]
    params: list[Any] = []
    if item_id is not None:
        clauses.append("sm.item_id = ?")
        params.append(item_id)
    if warehouse_id is not None:
        clauses.append("sm.warehouse_id = ?")
        params.append(warehouse_id)
    if lot_no:
        clauses.append("sm.lot_no = ?")
        params.append(str(lot_no).strip())

    sql = f"""
        SELECT
            sm.item_id,
            i.code AS item_code,
            i.name AS item_name,
            i.unit AS unit,
            sm.warehouse_id,
            w.code AS warehouse_code,
            w.name AS warehouse_name,
            sm.lot_no,
            SUM(sm.qty) AS qty
        FROM stock_moves sm
        JOIN items i ON i.id = sm.item_id
        JOIN warehouses w ON w.id = sm.warehouse_id
        WHERE {' AND '.join(clauses)}
        GROUP BY sm.item_id, sm.warehouse_id, sm.lot_no
        HAVING ABS(SUM(sm.qty)) > 1e-9
        ORDER BY i.code ASC, w.code ASC, sm.lot_no ASC
    """
    rows = conn.execute(sql, params).fetchall()
    result = []
    for r in rows:
        d = dict(r)
        d["qty"] = db.round_qty(d["qty"])
        d["frozen_qty"] = frozen_qty(
            conn, int(d["item_id"]), int(d["warehouse_id"]), lot_no=d["lot_no"]
        )
        d["available_qty"] = available_qty(
            conn, int(d["item_id"]), int(d["warehouse_id"]), lot_no=d["lot_no"]
        )
        result.append(d)
    return result


# --- Stocktakes ---

def create_stocktake(
    conn: sqlite3.Connection,
    warehouse_id: int,
    actor: str = "system",
) -> dict[str, Any]:
    """Create a draft stocktake snapshotting current book balances in a warehouse."""
    ts = db.now_iso()
    with db.atomic(conn):
        wh = mdm.get_warehouse(conn, warehouse_id)
        if wh is None:
            raise ValueError(f"Warehouse {warehouse_id} not found")

        st_no = db.next_doc_no(conn, "stocktakes", "ST")
        cur = conn.execute(
            """
            INSERT INTO stocktakes (no, warehouse_id, status, created_at, updated_at)
            VALUES (?, ?, 'draft', ?, ?)
            """,
            (st_no, warehouse_id, ts, ts),
        )
        st_id = int(cur.lastrowid)

        bal_rows = conn.execute(
            """
            SELECT sb.item_id, sb.qty
            FROM stock_balances sb
            JOIN items i ON i.id = sb.item_id
            WHERE sb.warehouse_id = ?
              AND sb.deleted_at IS NULL
              AND i.deleted_at IS NULL
            ORDER BY i.code ASC
            """,
            (warehouse_id,),
        ).fetchall()
        for br in bal_rows:
            conn.execute(
                """
                INSERT INTO stocktake_lines (
                    stocktake_id, item_id, book_qty, counted_qty, created_at, updated_at
                ) VALUES (?, ?, ?, NULL, ?, ?)
                """,
                (st_id, int(br["item_id"]), db.round_qty(br["qty"]), ts, ts),
            )

        st = get_stocktake(conn, st_id)
        audit.log(conn, actor, "create", "stocktake", st_id, None, st)
    return st


def set_count(
    conn: sqlite3.Connection,
    stocktake_id: int,
    item_id: int,
    counted_qty: float,
    actor: str = "system",
) -> dict[str, Any]:
    """Record counted quantity for an item in a draft/counted stocktake.

    Automatically transitions stocktake from draft -> counted once all lines
    have a counted_qty recorded (emitting a warehouse todo in the same transaction).
    """
    qty_val = db.round_qty(counted_qty)
    if qty_val < 0:
        raise ValueError("Counted quantity cannot be negative")

    ts = db.now_iso()
    with db.atomic(conn):
        st_row = conn.execute(
            "SELECT * FROM stocktakes WHERE id = ? AND deleted_at IS NULL",
            (stocktake_id,),
        ).fetchone()
        if st_row is None:
            raise ValueError(f"Stocktake {stocktake_id} not found")
        before_st = dict(st_row)
        if before_st["status"] not in ("draft", "counted"):
            raise ValueError(
                f"Cannot record counts for stocktake in status '{before_st['status']}'"
            )
        if mdm.get_item(conn, item_id) is None:
            raise ValueError(f"Item {item_id} not found")

        line_row = conn.execute(
            """
            SELECT * FROM stocktake_lines
            WHERE stocktake_id = ? AND item_id = ? AND deleted_at IS NULL
            """,
            (stocktake_id, item_id),
        ).fetchone()

        if line_row is None:
            cur = conn.execute(
                """
                INSERT INTO stocktake_lines (
                    stocktake_id, item_id, book_qty, counted_qty, created_at, updated_at
                ) VALUES (?, ?, 0.0, ?, ?, ?)
                """,
                (stocktake_id, item_id, qty_val, ts, ts),
            )
            line_id = int(cur.lastrowid)
            before_line = None
        else:
            line_id = int(line_row["id"])
            before_line = dict(line_row)
            conn.execute(
                """
                UPDATE stocktake_lines
                SET counted_qty = ?, updated_at = ?
                WHERE id = ?
                """,
                (qty_val, ts, line_id),
            )

        after_line = dict(
            conn.execute("SELECT * FROM stocktake_lines WHERE id = ?", (line_id,)).fetchone()
        )
        after_line["diff_qty"] = db.round_qty(
            Decimal(str(after_line["counted_qty"])) - Decimal(str(after_line["book_qty"]))
        )
        audit.log(conn, actor, "set_count", "stocktake_line", line_id, before_line, after_line)

        uncounted = conn.execute(
            """
            SELECT COUNT(*) AS cnt FROM stocktake_lines
            WHERE stocktake_id = ? AND deleted_at IS NULL AND counted_qty IS NULL
            """,
            (stocktake_id,),
        ).fetchone()["cnt"]
        total_lines = conn.execute(
            """
            SELECT COUNT(*) AS cnt FROM stocktake_lines
            WHERE stocktake_id = ? AND deleted_at IS NULL
            """,
            (stocktake_id,),
        ).fetchone()["cnt"]

        new_status = before_st["status"]
        if before_st["status"] == "draft" and total_lines > 0 and uncounted == 0:
            new_status = "counted"
            conn.execute(
                "UPDATE stocktakes SET status = 'counted', updated_at = ? WHERE id = ?",
                (ts, stocktake_id),
            )
            after_st = dict(
                conn.execute("SELECT * FROM stocktakes WHERE id = ?", (stocktake_id,)).fetchone()
            )
            audit.log(conn, actor, "transition", "stocktake", stocktake_id, before_st, after_st)
            workflow.create_todo(
                conn,
                user_role="warehouse",
                title=f"审核执行盘点调整: {after_st['no']}",
                ref_type="stocktake",
                ref_id=stocktake_id,
                actor=actor,
            )

        after_line["stocktake_status"] = new_status
    return after_line


def set_counts(
    conn: sqlite3.Connection,
    stocktake_id: int,
    counts: dict[int, float],
    actor: str = "system",
) -> int:
    """批量录实盘：整张盘点单一次提交。

    仓库是照着盘点表抄数的，11 行点 11 次「保存实盘」不现实。
    只处理填了数字的行——空白表示这行没盘，保持原样，过账时也不调整。
    整批在一个事务里，中间某行不合法就整批回滚，不会留下半张盘点半张数的状态。
    """
    written = 0
    with db.atomic(conn):
        for item_id, counted_qty in counts.items():
            set_count(conn, stocktake_id, int(item_id), counted_qty, actor=actor)
            written += 1
    return written


def finish_counting(
    conn: sqlite3.Connection,
    stocktake_id: int,
    actor: str = "system",
) -> dict[str, Any]:
    """结束实盘录入：draft -> counted，允许部分盘点。

    原来只有「把每一行都填一遍」才会自动进 counted，而实际盘点常常只盘差异项/重点物料，
    于是单子永远停在草稿，页面也不给过账按钮——等于没有过账入口。
    这里显式给一个「结束录入」：没填实盘的行保持 counted_qty=NULL，过账时按「未盘」跳过。
    """
    with db.atomic(conn):
        st_row = conn.execute(
            "SELECT * FROM stocktakes WHERE id = ? AND deleted_at IS NULL",
            (stocktake_id,),
        ).fetchone()
        if st_row is None:
            raise ValueError(f"Stocktake {stocktake_id} not found")
        before = dict(st_row)
        if before["status"] != "draft":
            raise ValueError(
                f"Stocktake {before['no']} must be in 'draft' status to finish counting "
                f"(got '{before['status']}')"
            )
        counted = conn.execute(
            """
            SELECT COUNT(*) AS cnt FROM stocktake_lines
            WHERE stocktake_id = ? AND deleted_at IS NULL AND counted_qty IS NOT NULL
            """,
            (stocktake_id,),
        ).fetchone()["cnt"]
        if not counted:
            raise ValueError(
                f"Stocktake {before['no']} has no counted lines; record at least one before finishing"
            )

        ts = db.now_iso()
        conn.execute(
            "UPDATE stocktakes SET status = 'counted', updated_at = ? WHERE id = ?",
            (ts, stocktake_id),
        )
        after = dict(
            conn.execute("SELECT * FROM stocktakes WHERE id = ?", (stocktake_id,)).fetchone()
        )
        audit.log(conn, actor, "transition", "stocktake", stocktake_id, before, after)
        workflow.create_todo(
            conn,
            user_role="warehouse",
            title=f"审核执行盘点调整: {after['no']}",
            ref_type="stocktake",
            ref_id=stocktake_id,
            actor=actor,
        )
        return get_stocktake(conn, stocktake_id)


def adjust(
    conn: sqlite3.Connection,
    stocktake_id: int,
    actor: str = "system",
) -> dict[str, Any]:
    """Post adjustment stock moves for every variance line in a counted stocktake.

    - 未录实盘的行（counted_qty IS NULL）视为「未盘」，跳过不调整：部分盘点是常态。
    - 差异为 0 的行也不产生流水。
    Runs atomically: if any loss (盘亏) exceeds current stock balance, raises
    ValueError and rolls back the entire stocktake with zero partial moves.
    Sends an inbox notification to role 'warehouse' upon completion.
    """
    with db.atomic(conn):
        st_row = conn.execute(
            "SELECT * FROM stocktakes WHERE id = ? AND deleted_at IS NULL",
            (stocktake_id,),
        ).fetchone()
        if st_row is None:
            raise ValueError(f"Stocktake {stocktake_id} not found")
        before = dict(st_row)
        if before["status"] != "counted":
            raise ValueError(
                f"Stocktake {stocktake_id} must be in 'counted' status to adjust (got '{before['status']}')"
            )

        lines = conn.execute(
            """
            SELECT * FROM stocktake_lines
            WHERE stocktake_id = ? AND deleted_at IS NULL
            ORDER BY id ASC
            """,
            (stocktake_id,),
        ).fetchall()
        if not lines:
            raise ValueError(f"Stocktake {stocktake_id} has no lines to adjust")

        posted_moves: list[dict[str, Any]] = []
        for ln in lines:
            if ln["counted_qty"] is None:
                continue  # 未盘的行不调整
            diff = db.round_qty(
                Decimal(str(db.round_qty(ln["counted_qty"])))
                - Decimal(str(db.round_qty(ln["book_qty"])))
            )
            if diff == 0:
                continue
            direction = "盘盈" if diff > 0 else "盘亏"
            mv = post_move(
                conn,
                kind="adjust",
                item_id=int(ln["item_id"]),
                warehouse_id=int(before["warehouse_id"]),
                qty=diff,
                ref_type="stocktake",
                ref_id=stocktake_id,
                note=f"stocktake {before['no']} {direction}",
                actor=actor,
            )
            posted_moves.append(mv)

        ts = db.now_iso()
        conn.execute(
            "UPDATE stocktakes SET status = 'adjusted', updated_at = ? WHERE id = ?",
            (ts, stocktake_id),
        )
        after_row = dict(
            conn.execute("SELECT * FROM stocktakes WHERE id = ?", (stocktake_id,)).fetchone()
        )
        audit.log(conn, actor, "adjust", "stocktake", stocktake_id, before, after_row)

        inbox.send(
            conn,
            to_role="warehouse",
            title=f"盘点调整已完成: {after_row['no']}",
            body=f"盘点单 {after_row['no']} 已由 {actor} 调整过账，共生成 {len(posted_moves)} 条库存流水",
            ref_type="stocktake",
            ref_id=stocktake_id,
            actor=actor,
        )
        result = get_stocktake(conn, stocktake_id)
        result["moves"] = posted_moves
        workflow.close_todos_for(conn, "stocktake", stocktake_id, actor=actor)
    return result


adjust_stocktake = adjust


def cancel_stocktake(
    conn: sqlite3.Connection,
    stocktake_id: int,
    actor: str = "system",
) -> dict[str, Any]:
    """Cancel a draft or counted stocktake and notify warehouse."""
    with db.atomic(conn):
        row = conn.execute(
            "SELECT * FROM stocktakes WHERE id = ? AND deleted_at IS NULL",
            (stocktake_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"Stocktake {stocktake_id} not found")
        before = dict(row)
        if "cancelled" not in STOCKTAKE_TRANSITIONS.get(before["status"], frozenset()):
            raise ValueError(
                f"Cannot cancel stocktake in status '{before['status']}'"
            )
        ts = db.now_iso()
        conn.execute(
            "UPDATE stocktakes SET status = 'cancelled', updated_at = ? WHERE id = ?",
            (ts, stocktake_id),
        )
        after = dict(
            conn.execute("SELECT * FROM stocktakes WHERE id = ?", (stocktake_id,)).fetchone()
        )
        audit.log(conn, actor, "transition", "stocktake", stocktake_id, before, after)
        inbox.send(
            conn,
            to_role="warehouse",
            title=f"盘点单已取消: {after['no']}",
            body=f"盘点单 {after['no']} 已由 {actor} 取消",
            ref_type="stocktake",
            ref_id=stocktake_id,
            actor=actor,
        )
    return after


def get_stocktake(conn: sqlite3.Connection, stocktake_id: int) -> dict[str, Any] | None:
    """Fetch an active stocktake with warehouse info and lines."""
    row = conn.execute(
        """
        SELECT st.*, w.code AS warehouse_code, w.name AS warehouse_name
        FROM stocktakes st
        JOIN warehouses w ON w.id = st.warehouse_id
        WHERE st.id = ? AND st.deleted_at IS NULL
        """,
        (stocktake_id,),
    ).fetchone()
    if row is None:
        return None
    st = dict(row)
    line_rows = conn.execute(
        """
        SELECT sl.*, i.code AS item_code, i.name AS item_name, i.unit AS unit
        FROM stocktake_lines sl
        JOIN items i ON i.id = sl.item_id
        WHERE sl.stocktake_id = ? AND sl.deleted_at IS NULL
        ORDER BY sl.id ASC
        """,
        (stocktake_id,),
    ).fetchall()
    lines = []
    for lr in line_rows:
        d = dict(lr)
        if d["counted_qty"] is not None:
            d["diff_qty"] = db.round_qty(
                Decimal(str(db.round_qty(d["counted_qty"])))
                - Decimal(str(db.round_qty(d["book_qty"])))
            )
        else:
            d["diff_qty"] = None
        lines.append(d)
    st["lines"] = lines
    return st


def list_stocktakes(
    conn: sqlite3.Connection,
    warehouse_id: int | None = None,
    status: str | None = None,
) -> list[dict[str, Any]]:
    """List active stocktakes newest first."""
    clauses = ["st.deleted_at IS NULL"]
    params: list[Any] = []
    if warehouse_id is not None:
        clauses.append("st.warehouse_id = ?")
        params.append(warehouse_id)
    if status:
        clauses.append("st.status = ?")
        params.append(status)

    sql = f"""
        SELECT
            st.*,
            w.code AS warehouse_code,
            w.name AS warehouse_name
        FROM stocktakes st
        JOIN warehouses w ON w.id = st.warehouse_id
        WHERE {' AND '.join(clauses)}
        ORDER BY st.id DESC
    """
    rows = conn.execute(sql, params).fetchall()
    return db.rows_to_dicts(rows)


def delete_stocktake(
    conn: sqlite3.Connection,
    stocktake_id: int,
    actor: str = "system",
) -> dict[str, Any]:
    """Soft-delete a stocktake with audit snapshot."""
    return db.soft_delete(conn, "stocktakes", stocktake_id, actor=actor, entity="stocktake")


# --- Stock Freezes (Quarantine) ---

def get_freeze(conn: sqlite3.Connection, freeze_id: int) -> dict[str, Any] | None:
    """Fetch a stock freeze record with item, warehouse, and optional case_no."""
    row = conn.execute(
        """
        SELECT
            sf.*,
            i.code AS item_code,
            i.name AS item_name,
            i.unit AS unit,
            w.code AS warehouse_code,
            w.name AS warehouse_name,
            c.no AS case_no
        FROM stock_freezes sf
        JOIN items i ON i.id = sf.item_id
        JOIN warehouses w ON w.id = sf.warehouse_id
        LEFT JOIN cases c ON sf.ref_type = 'case' AND c.id = sf.ref_id
        WHERE sf.id = ? AND sf.deleted_at IS NULL
        """,
        (freeze_id,),
    ).fetchone()
    if row is None:
        return None
    d = dict(row)
    d["qty"] = db.round_qty(d["qty"])
    return d


def list_freezes(
    conn: sqlite3.Connection,
    item_id: int | None = None,
    warehouse_id: int | None = None,
    status: str | None = None,
    ref_type: str | None = None,
    ref_id: int | None = None,
) -> list[dict[str, Any]]:
    """List stock freeze records newest first."""
    clauses = ["sf.deleted_at IS NULL"]
    params: list[Any] = []
    if item_id is not None:
        clauses.append("sf.item_id = ?")
        params.append(item_id)
    if warehouse_id is not None:
        clauses.append("sf.warehouse_id = ?")
        params.append(warehouse_id)
    if status:
        if status not in FREEZE_STATUSES:
            raise ValueError(f"Invalid freeze status: {status}")
        clauses.append("sf.status = ?")
        params.append(status)
    if ref_type is not None:
        clauses.append("sf.ref_type = ?")
        params.append(str(ref_type).strip())
    if ref_id is not None:
        clauses.append("sf.ref_id = ?")
        params.append(ref_id)

    sql = f"""
        SELECT
            sf.*,
            i.code AS item_code,
            i.name AS item_name,
            i.unit AS unit,
            w.code AS warehouse_code,
            w.name AS warehouse_name,
            c.no AS case_no
        FROM stock_freezes sf
        JOIN items i ON i.id = sf.item_id
        JOIN warehouses w ON w.id = sf.warehouse_id
        LEFT JOIN cases c ON sf.ref_type = 'case' AND c.id = sf.ref_id
        WHERE {' AND '.join(clauses)}
        ORDER BY sf.id DESC
    """
    rows = conn.execute(sql, params).fetchall()
    result: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        d["qty"] = db.round_qty(d["qty"])
        result.append(d)
    return result


def freeze(
    conn: sqlite3.Connection,
    item_id: int,
    warehouse_id: int,
    qty: float,
    lot_no: str | None = None,
    ref_type: str | None = None,
    ref_id: int | None = None,
    actor: str = "system",
    note: str = "",
) -> dict[str, Any]:
    """Freeze stock quantity without mutating balance; bounded by available_qty().

    - qty must be > 0 and <= available_qty(conn, item_id, warehouse_id, lot_no).
    - lot_no=None/blank creates a whole-warehouse freeze for the item.
    - Never alters stock_balances directly.
    """
    qty_val = db.round_qty(qty)
    if qty_val <= 0:
        raise ValueError("Freeze quantity must be positive")

    lot_val = _normalize_lot_no(lot_no)
    ref_type_val = str(ref_type or "").strip()
    if ref_id is not None and not ref_type_val:
        raise ValueError("ref_type is required when ref_id is specified")
    note_str = str(note or "").strip()
    ts = db.now_iso()

    with db.atomic(conn):
        if mdm.get_item(conn, item_id) is None:
            raise ValueError(f"Item {item_id} not found")
        if mdm.get_warehouse(conn, warehouse_id) is None:
            raise ValueError(f"Warehouse {warehouse_id} not found")
        if ref_type_val == "case":
            if ref_id is None:
                raise ValueError("ref_id is required when ref_type='case'")
            case_row = conn.execute(
                "SELECT id, no, status FROM cases WHERE id = ? AND deleted_at IS NULL",
                (ref_id,),
            ).fetchone()
            if case_row is None:
                raise ValueError(f"Case {ref_id} not found")
            if case_row["status"] == "closed":
                raise ValueError(f"Cannot freeze stock for closed case {case_row['no']}")

        avail = Decimal(str(available_qty(conn, item_id, warehouse_id, lot_no=lot_val)))
        if Decimal(str(qty_val)) > avail:
            scope = f"lot '{lot_val}'" if lot_val is not None else "warehouse"
            raise ValueError(
                f"Freeze quantity {qty_val} exceeds available stock {db.round_qty(avail)} "
                f"for item {item_id} ({scope}) in warehouse {warehouse_id}"
            )

        cur = conn.execute(
            """
            INSERT INTO stock_freezes (
                item_id, warehouse_id, lot_no, qty, status, ref_type, ref_id,
                frozen_by, frozen_at, released_by, released_at, note,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, 'frozen', ?, ?, ?, ?, NULL, NULL, ?, ?, ?)
            """,
            (
                item_id,
                warehouse_id,
                lot_val,
                qty_val,
                ref_type_val,
                ref_id,
                actor,
                ts,
                note_str,
                ts,
                ts,
            ),
        )
        freeze_id = int(cur.lastrowid)
        record = get_freeze(conn, freeze_id)
        audit.log(conn, actor, "freeze", "stock_freeze", freeze_id, None, record)
    return record


def _check_freeze_ref_ownership(
    record: dict[str, Any],
    ref_type: str | None,
    ref_id: int | None,
) -> None:
    if ref_type is not None:
        expected_type = str(ref_type).strip()
        if str(record.get("ref_type") or "") != expected_type:
            raise ValueError(
                f"Freeze {record['id']} does not belong to ref_type '{expected_type}'"
            )
    if ref_id is not None:
        if record.get("ref_id") != ref_id:
            raise ValueError(
                f"Freeze {record['id']} does not belong to {ref_type or 'ref'} {ref_id}"
            )


def release_freeze(
    conn: sqlite3.Connection,
    freeze_id: int,
    actor: str = "system",
    ref_type: str | None = None,
    ref_id: int | None = None,
) -> dict[str, Any]:
    """Release an active stock freeze (frozen -> released), restoring available qty.

    Optional ref_type/ref_id enforce ownership (e.g. case-scoped release from /cases/:id).
    Raises ValueError on missing record, ownership mismatch, or non-frozen status.
    """
    ts = db.now_iso()
    with db.atomic(conn):
        row = conn.execute(
            "SELECT * FROM stock_freezes WHERE id = ? AND deleted_at IS NULL",
            (freeze_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"Stock freeze {freeze_id} not found")
        before = dict(row)
        _check_freeze_ref_ownership(before, ref_type, ref_id)
        if before["status"] != "frozen":
            raise ValueError(
                f"Stock freeze {freeze_id} is already '{before['status']}' and cannot be released"
            )

        conn.execute(
            """
            UPDATE stock_freezes
            SET status = 'released', released_by = ?, released_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (actor, ts, ts, freeze_id),
        )
        after = get_freeze(conn, freeze_id)
        audit.log(conn, actor, "release", "stock_freeze", freeze_id, before, after)
        inbox.send(
            conn,
            to_role="warehouse",
            title=f"库存冻结已放行: {after['item_code']} ({after['qty']})",
            body=f"物料 {after['item_code']} {after['item_name']} 冻结#{freeze_id} 已由 {actor} 放行",
            ref_type=before["ref_type"] or "stock_freeze",
            ref_id=before["ref_id"] if before["ref_type"] else freeze_id,
            actor=actor,
        )
    return after


def scrap_freeze(
    conn: sqlite3.Connection,
    freeze_id: int,
    actor: str = "system",
    ref_type: str | None = None,
    ref_id: int | None = None,
) -> dict[str, Any]:
    """Scrap an active stock freeze atomically: post negative adjust move(s) then mark scrapped.

    - Posts stock_moves(kind='adjust', qty=-...) with note containing '报废'
      and the linked case number (if ref_type='case'), reducing physical balance.
    - For lot-specific freezes (lot_no non-empty), posts a single adjust move on that lot.
    - For whole-warehouse freezes (lot_no empty/None), allocates scrap quantity in FIFO order
      (non-lot stock first, then lots by earliest inbound order, preserving other active
      lot-specific freezes where possible) so lot balances stay consistent with warehouse
      balance; writes a single non-lot move only when no lot balances exist.
    - Marks stock_freezes.status = 'scrapped' in the same transaction.
    - Optional ref_type/ref_id enforce ownership (e.g. case-scoped scrap from /cases/:id).
    """
    ts = db.now_iso()
    with db.atomic(conn):
        row = conn.execute(
            "SELECT * FROM stock_freezes WHERE id = ? AND deleted_at IS NULL",
            (freeze_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"Stock freeze {freeze_id} not found")
        before = dict(row)
        _check_freeze_ref_ownership(before, ref_type, ref_id)
        if before["status"] != "frozen":
            raise ValueError(
                f"Stock freeze {freeze_id} is already '{before['status']}' and cannot be scrapped"
            )
        qty_val = db.round_qty(before["qty"])
        if qty_val <= 0:
            raise ValueError(f"Invalid freeze quantity on freeze {freeze_id}")

        case_no = ""
        if before["ref_type"] == "case" and before["ref_id"] is not None:
            case_row = conn.execute(
                "SELECT no FROM cases WHERE id = ?",
                (before["ref_id"],),
            ).fetchone()
            if case_row is not None:
                case_no = str(case_row["no"] or "")

        note_parts = ["报废"]
        if case_no:
            note_parts.append(case_no)
        elif before["ref_type"] and before["ref_id"] is not None:
            note_parts.append(f"{before['ref_type']}#{before['ref_id']}")
        else:
            note_parts.append(f"冻结#{freeze_id}")
        if before["note"]:
            note_parts.append(str(before["note"]).strip())
        scrap_note = " ".join(note_parts)

        item_id = int(before["item_id"])
        warehouse_id = int(before["warehouse_id"])
        lot_val = _normalize_lot_no(before["lot_no"])
        move_ref_type = before["ref_type"] or "stock_freeze"
        move_ref_id = before["ref_id"] if before["ref_type"] else freeze_id

        if lot_val is not None:
            moves = [
                post_move(
                    conn,
                    kind="adjust",
                    item_id=item_id,
                    warehouse_id=warehouse_id,
                    qty=-qty_val,
                    ref_type=move_ref_type,
                    ref_id=move_ref_id,
                    note=scrap_note,
                    actor=actor,
                    lot_no=lot_val,
                )
            ]
        else:
            need = Decimal(str(qty_val))
            wh_bal = Decimal(str(balance(conn, item_id, warehouse_id)))
            if need > wh_bal:
                raise ValueError(
                    f"Insufficient stock for item {item_id} in warehouse {warehouse_id}: "
                    f"current={db.round_qty(wh_bal)}, delta={-qty_val}"
                )

            lot_rows = conn.execute(
                """
                SELECT
                    lot_no,
                    SUM(qty) AS qty
                FROM stock_moves
                WHERE item_id = ?
                  AND warehouse_id = ?
                  AND deleted_at IS NULL
                  AND lot_no IS NOT NULL
                  AND TRIM(lot_no) != ''
                GROUP BY lot_no
                HAVING SUM(qty) > 1e-9
                ORDER BY
                    MIN(CASE WHEN qty > 0 THEN created_at END) ASC,
                    MIN(CASE WHEN qty > 0 THEN id END) ASC,
                    lot_no ASC
                """,
                (item_id, warehouse_id),
            ).fetchall()

            if not lot_rows:
                allocations: list[tuple[str | None, Decimal]] = [(None, need)]
            else:
                unassigned_row = conn.execute(
                    """
                    SELECT COALESCE(SUM(qty), 0.0) AS qty
                    FROM stock_moves
                    WHERE item_id = ?
                      AND warehouse_id = ?
                      AND deleted_at IS NULL
                      AND (lot_no IS NULL OR TRIM(lot_no) = '')
                    """,
                    (item_id, warehouse_id),
                ).fetchone()
                unassigned = Decimal(str(db.round_qty(unassigned_row["qty"])))

                remaining = need
                allocations = []
                if unassigned > 0:
                    take = min(remaining, unassigned)
                    if take > 0:
                        allocations.append((None, take))
                        remaining -= take

                lot_caps: list[tuple[str, Decimal, Decimal]] = []
                lot_takes: dict[str, Decimal] = {}
                for lr in lot_rows:
                    lno = str(lr["lot_no"])
                    lbal = Decimal(str(db.round_qty(lr["qty"])))
                    lfrz = Decimal(
                        str(frozen_qty(conn, item_id, warehouse_id, lot_no=lno))
                    )
                    lot_caps.append((lno, lbal, max(Decimal("0"), lbal - lfrz)))
                    lot_takes[lno] = Decimal("0")

                if remaining > 0:
                    for lno, _lbal, unfrozen_cap in lot_caps:
                        if remaining <= 0:
                            break
                        take = min(remaining, unfrozen_cap)
                        if take > 0:
                            lot_takes[lno] += take
                            remaining -= take

                if remaining > 0:
                    for lno, lbal, _unfrozen_cap in lot_caps:
                        if remaining <= 0:
                            break
                        left = lbal - lot_takes[lno]
                        take = min(remaining, max(Decimal("0"), left))
                        if take > 0:
                            lot_takes[lno] += take
                            remaining -= take

                for lno, _lbal, _unfrozen_cap in lot_caps:
                    if lot_takes[lno] > 0:
                        allocations.append((lno, lot_takes[lno]))

                if remaining > 0:
                    raise ValueError(
                        f"Insufficient stock (across lots) for item {item_id} in warehouse {warehouse_id}: "
                        f"shortfall={db.round_qty(remaining)}"
                    )

            moves = [
                post_move(
                    conn,
                    kind="adjust",
                    item_id=item_id,
                    warehouse_id=warehouse_id,
                    qty=-db.round_qty(alloc_qty),
                    ref_type=move_ref_type,
                    ref_id=move_ref_id,
                    note=scrap_note,
                    actor=actor,
                    lot_no=alloc_lot,
                )
                for alloc_lot, alloc_qty in allocations
            ]

        conn.execute(
            """
            UPDATE stock_freezes
            SET status = 'scrapped', released_by = ?, released_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (actor, ts, ts, freeze_id),
        )
        after = get_freeze(conn, freeze_id)
        after["move"] = moves[0]
        after["moves"] = moves
        after["move_id"] = moves[0]["id"]
        after["move_no"] = moves[0]["no"]
        audit.log(conn, actor, "scrap", "stock_freeze", freeze_id, before, after)
        move_nos = ", ".join(m["no"] for m in moves)
        inbox.send(
            conn,
            to_role="warehouse",
            title=f"隔离库存已报废: {after['item_code']} ({qty_val})",
            body=f"{scrap_note}，流水 {move_nos}（操作人: {actor}）",
            ref_type=move_ref_type,
            ref_id=move_ref_id,
            actor=actor,
        )
    return after


# --- Work Order Material Issue & Return ---

def workorder_material_balance(
    conn: sqlite3.Connection,
    wo_id: int,
    item_id: int,
) -> float:
    """Return net material quantity issued to a work order for an item (issued - returned)."""
    row = conn.execute(
        """
        SELECT
            COALESCE(SUM(CASE WHEN kind = 'out_prod' THEN -qty ELSE 0.0 END), 0.0) AS issued_qty,
            COALESCE(
                SUM(CASE WHEN kind = 'adjust' AND qty > 0 AND note = '退料' THEN qty ELSE 0.0 END),
                0.0
            ) AS returned_qty
        FROM stock_moves
        WHERE ref_type = 'work_order'
          AND ref_id = ?
          AND item_id = ?
          AND deleted_at IS NULL
        """,
        (wo_id, item_id),
    ).fetchone()
    if row is None:
        return 0.0
    issued = Decimal(str(db.round_qty(row["issued_qty"])))
    returned = Decimal(str(db.round_qty(row["returned_qty"])))
    return db.round_qty(issued - returned)


def list_workorder_materials(
    conn: sqlite3.Connection,
    wo_id: int,
) -> list[dict[str, Any]]:
    """Return per-item issued/returned/net material summary for a work order."""
    rows = conn.execute(
        """
        SELECT
            sm.item_id,
            i.code AS item_code,
            i.name AS item_name,
            i.unit AS unit,
            COALESCE(SUM(CASE WHEN sm.kind = 'out_prod' THEN -sm.qty ELSE 0.0 END), 0.0) AS issued_qty,
            COALESCE(
                SUM(CASE WHEN sm.kind = 'adjust' AND sm.qty > 0 AND sm.note = '退料' THEN sm.qty ELSE 0.0 END),
                0.0
            ) AS returned_qty
        FROM stock_moves sm
        JOIN items i ON i.id = sm.item_id
        WHERE sm.ref_type = 'work_order'
          AND sm.ref_id = ?
          AND sm.deleted_at IS NULL
        GROUP BY sm.item_id
        ORDER BY i.code ASC
        """,
        (wo_id,),
    ).fetchall()
    result: list[dict[str, Any]] = []
    for r in rows:
        issued = Decimal(str(db.round_qty(r["issued_qty"])))
        returned = Decimal(str(db.round_qty(r["returned_qty"])))
        net = issued - returned
        if issued <= 0 and returned <= 0:
            continue
        result.append({
            "item_id": int(r["item_id"]),
            "item_code": r["item_code"],
            "item_name": r["item_name"],
            "unit": r["unit"],
            "issued_qty": db.round_qty(issued),
            "returned_qty": db.round_qty(returned),
            "net_qty": db.round_qty(net),
        })
    return result


def workorder_bom_snapshot(conn: sqlite3.Connection, wo_id: int) -> list[dict[str, Any]] | None:
    """这张工单锁定的用料清单。

    Returns None when no BOM was locked and none exists (不设上限).
    v1.8 起建工单时把 BOM 明细整份抄进 work_order_bom_lines，工单此后只认这份；
    更早的工单没有快照，回退最新 BOM，保持原行为。
    """
    rows = conn.execute(
        """
        SELECT component_item_id, qty_per, loss_rate
        FROM work_order_bom_lines
        WHERE wo_id = ? AND deleted_at IS NULL
        ORDER BY id ASC
        """,
        (wo_id,),
    ).fetchall()
    if rows:
        return [dict(r) for r in rows]
    wo = conn.execute(
        "SELECT item_id, bom_id FROM work_orders WHERE id = ? AND deleted_at IS NULL",
        (wo_id,),
    ).fetchone()
    if wo is None:
        return None
    if wo["bom_id"] is not None:
        # 锁的就是一版空 BOM：这单不该领任何料，不是「没 BOM 不设限」。
        return []
    bom = mdm.get_latest_bom(conn, int(wo["item_id"]))
    if bom is None:
        return None
    return mdm.get_bom_lines(conn, int(bom["id"]))


def workorder_bom_allowance(
    conn: sqlite3.Connection,
    wo_id: int,
    item_id: int,
) -> float | None:
    """这张工单对这个物料的应领量（锁定 BOM 用量 × 工单数量，含损耗）。

    没有 BOM 时返回 None——不设上限。很多厂先跑单据再补 BOM，不能让校验把他们卡死；
    BOM 锁定了但物料不在里面，返回 0 表示「不该从这张工单领」。
    """
    wo = conn.execute(
        "SELECT item_id, qty FROM work_orders WHERE id = ? AND deleted_at IS NULL",
        (wo_id,),
    ).fetchone()
    if wo is None:
        return None
    lines = workorder_bom_snapshot(conn, wo_id)
    if lines is None:
        return None
    qty_per = None
    loss_rate = 0.0
    for line in lines:
        if int(line["component_item_id"]) == int(item_id):
            qty_per = Decimal(str(line["qty_per"]))
            loss_rate = Decimal(str(line["loss_rate"]))
            break
    if qty_per is None:
        return 0.0
    gross = qty_per * (Decimal("1") + loss_rate) * Decimal(str(db.round_qty(wo["qty"])))
    return db.round_qty(gross)


def workorder_material_plan(conn: sqlite3.Connection, wo_id: int) -> list[dict[str, Any]]:
    """按锁定 BOM 算这张工单每个物料的应领 / 已领净额 / 还能领多少。

    仓库领料前要能看见「这单按哪版 BOM 备料」——BOM 改版后最常问的就是这个。
    """
    wo = conn.execute(
        "SELECT id, qty FROM work_orders WHERE id = ? AND deleted_at IS NULL", (wo_id,)
    ).fetchone()
    if wo is None:
        return []
    lines = workorder_bom_snapshot(conn, wo_id)
    if not lines:
        return []
    rows = conn.execute(
        """
        SELECT item_id,
               COALESCE(SUM(CASE WHEN kind = 'out_prod' THEN -qty ELSE 0.0 END), 0.0) AS issued_qty,
               COALESCE(SUM(CASE WHEN kind = 'adjust' AND qty > 0 AND note = '退料'
                                 THEN qty ELSE 0.0 END), 0.0) AS returned_qty
        FROM stock_moves
        WHERE ref_type = 'work_order' AND ref_id = ? AND deleted_at IS NULL
        GROUP BY item_id
        """,
        (wo_id,),
    ).fetchall()
    net_by_item = {
        int(r["item_id"]): db.round_qty(
            Decimal(str(r["issued_qty"])) - Decimal(str(r["returned_qty"]))
        )
        for r in rows
    }
    items = {int(i["id"]): i for i in mdm.list_items(conn)}
    plan: list[dict[str, Any]] = []
    wo_qty = Decimal(str(db.round_qty(wo["qty"])))
    for line in lines:
        item_id = int(line["component_item_id"])
        item = items.get(item_id) or {}
        allowance = db.round_qty(
            Decimal(str(line["qty_per"]))
            * (Decimal("1") + Decimal(str(line["loss_rate"])))
            * wo_qty
        )
        net = net_by_item.get(item_id, 0.0)
        plan.append({
            "item_id": item_id,
            "item_code": item.get("code", ""),
            "item_name": item.get("name", ""),
            "unit": item.get("unit", ""),
            "qty_per": db.round_qty(line["qty_per"]),
            "loss_rate": db.round_qty(line["loss_rate"]),
            "allowance_qty": allowance,
            "issued_qty": net,
            "remaining_qty": db.round_qty(max(0.0, Decimal(str(allowance)) - Decimal(str(net)))),
        })
    return plan


def _check_bom_allowance(conn: sqlite3.Connection, wo_row: Any, item_id: int, qty: float) -> None:
    """领料不得超过 BOM 应领量。原来一张 10 件的工单能领出 120 kg 原料，账上看不出错。"""
    allowance = workorder_bom_allowance(conn, int(wo_row["id"]), item_id)
    if allowance is None:
        return
    item = mdm.get_item(conn, item_id)
    label = f'{item["code"]} {item["name"]}' if item else f"物料 {item_id}"
    if allowance <= 0:
        raise ValueError(
            f"{label} 不在工单 {wo_row['no']} 的用料里，不能按这张工单领料"
        )
    net = Decimal(str(workorder_material_balance(conn, int(wo_row["id"]), item_id)))
    remain = Decimal(str(allowance)) - net
    if Decimal(str(qty)) > remain:
        raise ValueError(
            f"{label} 的 BOM 应领 {allowance:g}，已领 {db.round_qty(net):g}，"
            f"本次最多还能领 {max(db.round_qty(remain), 0):g}"
        )


def issue_to_workorder(
    conn: sqlite3.Connection,
    wo_id: int,
    item_id: int,
    warehouse_id: int,
    qty: float,
    lot_no: str | None = None,
    actor: str = "system",
) -> dict[str, Any]:
    """Issue material to a released or in_progress work order via out_prod stock move(s).

    - When lot_no is specified, deducts directly from that lot (subject to lot-level freeze).
    - When lot_no is omitted/blank, allocates via post_outbound_fifo() (non-lot stock first,
      then lots in FIFO inbound order, skipping frozen quantities) so lot balances and
      non-lot balance stay strictly reconciled with warehouse total balance.
    """
    qty_val = db.round_qty(qty)
    if qty_val <= 0:
        raise ValueError("Issue quantity must be positive")
    lot_val = _normalize_lot_no(lot_no)

    with db.atomic(conn):
        wo_row = conn.execute(
            "SELECT * FROM work_orders WHERE id = ? AND deleted_at IS NULL",
            (wo_id,),
        ).fetchone()
        if wo_row is None:
            raise ValueError(f"Work order {wo_id} not found")
        if wo_row["status"] not in ("released", "in_progress"):
            raise ValueError(
                f"Cannot issue material to work order {wo_row['no']} in status '{wo_row['status']}'"
            )
        _check_bom_allowance(conn, wo_row, item_id, qty_val)
        if lot_val is not None:
            return post_move(
                conn,
                kind="out_prod",
                item_id=item_id,
                warehouse_id=warehouse_id,
                qty=qty_val,
                ref_type="work_order",
                ref_id=wo_id,
                note=f"领料 {wo_row['no']}",
                actor=actor,
                lot_no=lot_val,
            )

        moves = post_outbound_fifo(
            conn,
            kind="out_prod",
            item_id=item_id,
            warehouse_id=warehouse_id,
            qty=qty_val,
            ref_type="work_order",
            ref_id=wo_id,
            note=f"领料 {wo_row['no']}",
            actor=actor,
        )
        result = dict(moves[0])
        if len(moves) > 1:
            result["qty"] = -qty_val
            result["lot_no"] = None
            result["balance_after"] = moves[-1]["balance_after"]
        result["moves"] = moves
        return result


def return_from_workorder(
    conn: sqlite3.Connection,
    wo_id: int,
    item_id: int,
    warehouse_id: int,
    qty: float,
    lot_no: str | None = None,
    actor: str = "system",
) -> dict[str, Any]:
    """Return material from a work order via positive adjust move (note='退料').

    Cumulative returns cannot exceed net issued quantity (issued - already returned).
    """
    qty_val = db.round_qty(qty)
    if qty_val <= 0:
        raise ValueError("Return quantity must be positive")

    with db.atomic(conn):
        wo_row = conn.execute(
            "SELECT * FROM work_orders WHERE id = ? AND deleted_at IS NULL",
            (wo_id,),
        ).fetchone()
        if wo_row is None:
            raise ValueError(f"Work order {wo_id} not found")
        if mdm.get_item(conn, item_id) is None:
            raise ValueError(f"Item {item_id} not found")
        if mdm.get_warehouse(conn, warehouse_id) is None:
            raise ValueError(f"Warehouse {warehouse_id} not found")

        net_issued = Decimal(str(workorder_material_balance(conn, wo_id, item_id)))
        if Decimal(str(qty_val)) > net_issued:
            raise ValueError(
                f"Return quantity {qty_val} exceeds net issued quantity {db.round_qty(net_issued)} "
                f"for work order {wo_row['no']} item {item_id}"
            )
        return post_move(
            conn,
            kind="adjust",
            item_id=item_id,
            warehouse_id=warehouse_id,
            qty=qty_val,
            ref_type="work_order",
            ref_id=wo_id,
            note="退料",
            actor=actor,
            lot_no=lot_no,
        )


def received_from_workorder(conn: sqlite3.Connection, wo_id: int) -> float:
    """总完工入库量（该工单全部 in_prod 流水之和）。"""
    row = conn.execute(
        """
        SELECT COALESCE(SUM(qty), 0) AS qty FROM stock_moves
        WHERE kind = 'in_prod' AND ref_type = 'work_order' AND ref_id = ?
        """,
        (wo_id,),
    ).fetchone()
    return db.round_qty(row["qty"] if row is not None else 0.0)


def pending_receipt(conn: sqlite3.Connection, wo_id: int) -> float:
    """单张工单的待入库量（已报工完工数 - 已入库合计）。

    仓库点「入库」时数量留空就走这里，把剩下的成品一次收完，
    免得每批都去翻完工数自己减。
    """
    row = conn.execute(
        "SELECT done_qty FROM work_orders WHERE id = ? AND deleted_at IS NULL",
        (wo_id,),
    ).fetchone()
    if row is None:
        raise ValueError("工单不存在")
    pending = db.round_qty(
        Decimal(str(db.round_qty(row["done_qty"])))
        - Decimal(str(received_from_workorder(conn, wo_id)))
    )
    if pending <= 0:
        raise ValueError("这张工单没有待入库的成品了")
    return pending


def pending_production_receipts(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """已完工但成品尚未全部入库的工单。

    待入库量 = done_qty(已报工完工数) - 该工单 in_prod 流水合计。
    用「流水合计」而不是状态位判断，所以分批入库天然支持：入一部分，剩下的还挂在待入库。
    依赖 in_prod + ref_type='work_order' + ref_id=wo.id 这条约定，与领料(out_prod)对称。
    """
    rows = conn.execute(
        """
        SELECT
            wo.id, wo.no, wo.qty, wo.done_qty, wo.status,
            i.code AS item_code, i.name AS item_name, i.unit AS unit,
            COALESCE((
                SELECT SUM(sm.qty) FROM stock_moves sm
                WHERE sm.kind = 'in_prod' AND sm.ref_type = 'work_order' AND sm.ref_id = wo.id
            ), 0) AS received_qty
        FROM work_orders wo
        JOIN items i ON i.id = wo.item_id
        WHERE wo.deleted_at IS NULL AND wo.status = 'completed'
        ORDER BY wo.id DESC
        """
    ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        pending_qty = db.round_qty(
            Decimal(str(db.round_qty(item["done_qty"]))) - Decimal(str(item["received_qty"]))
        )
        item["received_qty"] = db.round_qty(item["received_qty"])
        item["pending_qty"] = pending_qty
        if pending_qty > 0:
            out.append(item)
    return out


def receive_from_workorder(
    conn: sqlite3.Connection,
    wo_id: int,
    warehouse_id: int,
    qty: float,
    lot_no: str | None = None,
    actor: str = "system",
) -> dict[str, Any]:
    """完工入库：把已完工工单的成品入库，记 in_prod 流水。

    - 只接受 status='completed' 的工单（未完工不允许入库，防止提前把在制品算成成品）。
    - 入库量不得超过「已完工数 - 已入库量」，支持分批入库。
    - 车间报工不直接写库存，缺的就是这一步：由仓库确认后落账。
    """
    qty_val = db.round_qty(qty)
    if qty_val <= 0:
        raise ValueError("Receive quantity must be positive")

    with db.atomic(conn):
        wo_row = conn.execute(
            "SELECT * FROM work_orders WHERE id = ? AND deleted_at IS NULL",
            (wo_id,),
        ).fetchone()
        if wo_row is None:
            raise ValueError(f"Work order {wo_id} not found")
        if wo_row["status"] != "completed":
            raise ValueError(
                f"Cannot receive finished goods for work order {wo_row['no']} "
                f"in status '{wo_row['status']}'; it must be completed first"
            )
        if mdm.get_warehouse(conn, warehouse_id) is None:
            raise ValueError(f"Warehouse {warehouse_id} not found")

        pending = db.round_qty(
            Decimal(str(db.round_qty(wo_row["done_qty"])))
            - Decimal(str(received_from_workorder(conn, wo_id)))
        )
        if Decimal(str(qty_val)) > Decimal(str(pending)):
            raise ValueError(
                f"Receive quantity {qty_val} exceeds pending quantity {pending} "
                f"for work order {wo_row['no']}"
            )
        move = post_move(
            conn,
            kind="in_prod",
            item_id=int(wo_row["item_id"]),
            warehouse_id=warehouse_id,
            qty=qty_val,
            ref_type="work_order",
            ref_id=wo_id,
            note=f"完工入库 {wo_row['no']}",
            actor=actor,
            lot_no=lot_no,
        )
        # 这批成品全收完了，「完工待入库」「完工确认」就该跟着收尾。
        # 分批入库时还剩料在车间，待办继续留着提醒。
        if db.round_qty(Decimal(str(pending)) - Decimal(str(qty_val))) <= 0:
            workflow.close_todos_for(conn, "work_order", wo_id, actor=actor)
        return move
