"""Sales order, quotation, and delivery management module."""

from __future__ import annotations

import sqlite3
from decimal import Decimal
from typing import Any

import audit
import db
import finance
import inbox
import mdm
import stock
import workflow

ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "draft": frozenset({"confirmed", "cancelled"}),
    "confirmed": frozenset({"planned", "cancelled"}),
    "planned": frozenset(),
    "shipped": frozenset({"closed"}),
    "closed": frozenset(),
    "cancelled": frozenset(),
}

QUOTATION_TRANSITIONS: dict[str, frozenset[str]] = {
    "draft": frozenset({"sent"}),
    "sent": frozenset({"accepted", "rejected", "expired"}),
    "accepted": frozenset(),
    "rejected": frozenset(),
    "expired": frozenset(),
}

DELIVERY_TRANSITIONS: dict[str, frozenset[str]] = {
    "draft": frozenset({"posted", "cancelled"}),
    "posted": frozenset(),
    "cancelled": frozenset(),
}


def create_order(
    conn: sqlite3.Connection,
    customer_id: int,
    order_date: str | None = None,
    due_date: str = "",
    actor: str = "system",
) -> dict[str, Any]:
    """Create a draft sales order for an active customer."""
    ord_date = str(order_date or db.today_iso()).strip()
    due = str(due_date or "").strip()
    ts = db.now_iso()

    with db.atomic(conn):
        partner = mdm.get_partner(conn, customer_id)
        if partner is None:
            raise ValueError(f"Customer {customer_id} not found")
        if partner["kind"] not in ("customer", "both"):
            raise ValueError(f"Partner {customer_id} is not a customer")

        order_no = db.next_doc_no(conn, "sales_orders", "SO")
        cur = conn.execute(
            """
            INSERT INTO sales_orders (
                no, customer_id, order_date, due_date, status,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, 'draft', ?, ?)
            """,
            (order_no, customer_id, ord_date, due, ts, ts),
        )
        order_id = int(cur.lastrowid)
        order = dict(conn.execute("SELECT * FROM sales_orders WHERE id = ?", (order_id,)).fetchone())
        audit.log(conn, actor, "create", "sales_order", order_id, None, order)
    return order


def add_line(
    conn: sqlite3.Connection,
    order_id: int,
    item_id: int,
    qty: float,
    price_cents: int = 0,
    actor: str = "system",
) -> dict[str, Any]:
    """Add an item line to a draft sales order."""
    qty_val = db.round_qty(qty)
    if qty_val <= 0:
        raise ValueError("Sales line quantity must be positive")
    price_val = db.validate_cents(price_cents)

    ts = db.now_iso()
    with db.atomic(conn):
        order_row = conn.execute(
            "SELECT * FROM sales_orders WHERE id = ? AND deleted_at IS NULL",
            (order_id,),
        ).fetchone()
        if order_row is None:
            raise ValueError(f"Sales order {order_id} not found")
        if order_row["status"] != "draft":
            raise ValueError(f"Cannot add lines to sales order in status '{order_row['status']}'")
        if mdm.get_item(conn, item_id) is None:
            raise ValueError(f"Item {item_id} not found")

        cur = conn.execute(
            """
            INSERT INTO sales_lines (
                order_id, item_id, qty, price_cents, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (order_id, item_id, qty_val, price_val, ts, ts),
        )
        line_id = int(cur.lastrowid)
        line = dict(conn.execute("SELECT * FROM sales_lines WHERE id = ?", (line_id,)).fetchone())
        audit.log(conn, actor, "create", "sales_line", line_id, None, line)
    return line


def _mark_order_shipped(
    conn: sqlite3.Connection,
    before_order: dict[str, Any],
    ts: str,
    actor: str,
) -> dict[str, Any]:
    """Internal helper called only by post_delivery() when all order lines are fully shipped."""
    order_id = int(before_order["id"])
    conn.execute(
        "UPDATE sales_orders SET status = 'shipped', updated_at = ? WHERE id = ?",
        (ts, order_id),
    )
    after = dict(
        conn.execute("SELECT * FROM sales_orders WHERE id = ?", (order_id,)).fetchone()
    )
    audit.log(conn, actor, "transition", "sales_order", order_id, before_order, after)
    workflow.create_todo(
        conn,
        user_role="sales",
        title=f"跟进签收关单: {after['no']}",
        ref_type="sales_order",
        ref_id=order_id,
        actor=actor,
    )
    return after


def transition(
    conn: sqlite3.Connection,
    order_id: int,
    to_status: str,
    actor: str = "system",
) -> dict[str, Any]:
    """Transition sales order status via public actions.

    State machine: draft -> confirmed -> planned -> (shipped via post_delivery) -> closed;
    cancelled is only reachable from draft or confirmed.
    Direct transition to 'shipped' is rejected; only post_delivery() sets 'shipped'.
    Every transition records a todo or inbox notification in the same transaction:
      - confirmed -> todo for 'production'
      - planned   -> todo for 'warehouse'
      - closed    -> inbox message for 'sales'
      - cancelled -> inbox message for 'sales' (and 'production' if cancelled from confirmed)
    """
    with db.atomic(conn):
        row = conn.execute(
            "SELECT * FROM sales_orders WHERE id = ? AND deleted_at IS NULL",
            (order_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"Sales order {order_id} not found")
        before = dict(row)
        cur_status = before["status"]
        if to_status == "shipped":
            raise ValueError(
                "Direct transition to 'shipped' is not allowed; use post_delivery()"
            )
        allowed = ALLOWED_TRANSITIONS.get(cur_status, frozenset())
        if to_status not in allowed:
            raise ValueError(
                f"Invalid sales order transition: {cur_status} -> {to_status}"
            )

        ts = db.now_iso()
        conn.execute(
            "UPDATE sales_orders SET status = ?, updated_at = ? WHERE id = ?",
            (to_status, ts, order_id),
        )
        after = dict(conn.execute("SELECT * FROM sales_orders WHERE id = ?", (order_id,)).fetchone())
        audit.log(conn, actor, "transition", "sales_order", order_id, before, after)

        # 状态一变，上一状态派的活儿就算做完了：确认时派「安排生产计划」，
        # 排完计划（planned）这条必须收掉，不然它跟着订单挂到世界末日。
        workflow.close_todos_for(conn, "sales_order", order_id, actor=actor)

        if to_status == "confirmed":
            workflow.create_todo(
                conn,
                user_role="production",
                title=f"安排生产计划: {after['no']}",
                ref_type="sales_order",
                ref_id=order_id,
                actor=actor,
            )
        elif to_status == "planned":
            workflow.create_todo(
                conn,
                user_role="warehouse",
                title=f"备货发货: {after['no']}",
                ref_type="sales_order",
                ref_id=order_id,
                actor=actor,
            )
        elif to_status == "closed":
            inbox.send(
                conn,
                to_role="sales",
                title=f"销售订单已关闭: {after['no']}",
                body=f"销售订单 {after['no']} 已由 {actor} 关闭",
                ref_type="sales_order",
                ref_id=order_id,
                actor=actor,
            )
        elif to_status == "cancelled":
            inbox.send(
                conn,
                to_role="sales",
                title=f"销售订单已取消: {after['no']}",
                body=f"销售订单 {after['no']} 已由 {actor} 从 {cur_status} 状态取消",
                ref_type="sales_order",
                ref_id=order_id,
                actor=actor,
            )
            if cur_status == "confirmed":
                inbox.send(
                    conn,
                    to_role="production",
                    title=f"已确认销售订单已取消: {after['no']}",
                    body=f"销售订单 {after['no']} 已由 {actor} 取消，无需安排生产计划",
                    ref_type="sales_order",
                    ref_id=order_id,
                    actor=actor,
                )
    return after


def get_order(conn: sqlite3.Connection, order_id: int) -> dict[str, Any] | None:
    """Fetch an active sales order along with customer info and lines."""
    row = conn.execute(
        """
        SELECT so.*, p.code AS customer_code, p.name AS customer_name
        FROM sales_orders so
        JOIN partners p ON p.id = so.customer_id
        WHERE so.id = ? AND so.deleted_at IS NULL
        """,
        (order_id,),
    ).fetchone()
    if row is None:
        return None
    order = dict(row)
    line_rows = conn.execute(
        """
        SELECT sl.*, i.code AS item_code, i.name AS item_name, i.unit AS unit
        FROM sales_lines sl
        JOIN items i ON i.id = sl.item_id
        WHERE sl.order_id = ? AND sl.deleted_at IS NULL
        ORDER BY sl.id ASC
        """,
        (order_id,),
    ).fetchall()
    lines = []
    total_cents = 0
    for lr in line_rows:
        d = dict(lr)
        shipped = db.round_qty(d.get("shipped_qty") or 0.0)
        d["shipped_qty"] = shipped
        d["remaining_qty"] = db.round_qty(max(0.0, d["qty"] - shipped))
        line_total = db.calc_line_total_cents(d["qty"], d["price_cents"])
        d["line_total_cents"] = line_total
        total_cents += line_total
        lines.append(d)
    order["lines"] = lines
    order["total_cents"] = total_cents
    return order


def list_orders(
    conn: sqlite3.Connection,
    status: str | None = None,
) -> list[dict[str, Any]]:
    """List active sales orders with customer names and totals."""
    clauses = ["so.deleted_at IS NULL"]
    params: list[Any] = []
    if status:
        clauses.append("so.status = ?")
        params.append(status)

    sql = f"""
        SELECT
            so.*,
            p.code AS customer_code,
            p.name AS customer_name
        FROM sales_orders so
        JOIN partners p ON p.id = so.customer_id
        WHERE {' AND '.join(clauses)}
        ORDER BY so.id DESC
    """
    rows = conn.execute(sql, params).fetchall()
    result = [dict(r) for r in rows]
    if not result:
        return result

    order_ids = [int(d["id"]) for d in result]
    placeholders = ",".join("?" for _ in order_ids)
    line_rows = conn.execute(
        f"""
        SELECT order_id, qty, price_cents
        FROM sales_lines
        WHERE deleted_at IS NULL AND order_id IN ({placeholders})
        """,
        order_ids,
    ).fetchall()

    totals: dict[int, int] = {}
    counts: dict[int, int] = {}
    for lr in line_rows:
        oid = int(lr["order_id"])
        totals[oid] = totals.get(oid, 0) + db.calc_line_total_cents(lr["qty"], lr["price_cents"])
        counts[oid] = counts.get(oid, 0) + 1

    for d in result:
        oid = int(d["id"])
        d["total_cents"] = totals.get(oid, 0)
        d["line_count"] = counts.get(oid, 0)
    return result


def delete_order(
    conn: sqlite3.Connection,
    order_id: int,
    actor: str = "system",
) -> dict[str, Any]:
    """Soft-delete a sales order with audit snapshot."""
    return db.soft_delete(conn, "sales_orders", order_id, actor=actor, entity="sales_order")


# --- Quotations ---

def create_quotation(
    conn: sqlite3.Connection,
    customer_id: int,
    quote_date: str | None = None,
    valid_until: str = "",
    actor: str = "system",
) -> dict[str, Any]:
    """Create a draft sales quotation for an active customer."""
    q_date = str(quote_date or db.today_iso()).strip()
    valid_str = str(valid_until or "").strip()
    ts = db.now_iso()

    with db.atomic(conn):
        partner = mdm.get_partner(conn, customer_id)
        if partner is None:
            raise ValueError(f"Customer {customer_id} not found")
        if partner["kind"] not in ("customer", "both"):
            raise ValueError(f"Partner {customer_id} is not a customer")

        qt_no = db.next_doc_no(conn, "quotations", "QT")
        cur = conn.execute(
            """
            INSERT INTO quotations (
                no, customer_id, quote_date, valid_until, status,
                converted_order_id, created_at, updated_at
            ) VALUES (?, ?, ?, ?, 'draft', NULL, ?, ?)
            """,
            (qt_no, customer_id, q_date, valid_str, ts, ts),
        )
        qt_id = int(cur.lastrowid)
        qt = dict(conn.execute("SELECT * FROM quotations WHERE id = ?", (qt_id,)).fetchone())
        audit.log(conn, actor, "create", "quotation", qt_id, None, qt)
    return qt


def add_quotation_line(
    conn: sqlite3.Connection,
    quotation_id: int,
    item_id: int,
    qty: float,
    price_cents: int = 0,
    actor: str = "system",
) -> dict[str, Any]:
    """Add an item line to a draft quotation."""
    qty_val = db.round_qty(qty)
    if qty_val <= 0:
        raise ValueError("Quotation line quantity must be positive")
    price_val = db.validate_cents(price_cents)

    ts = db.now_iso()
    with db.atomic(conn):
        qt_row = conn.execute(
            "SELECT * FROM quotations WHERE id = ? AND deleted_at IS NULL",
            (quotation_id,),
        ).fetchone()
        if qt_row is None:
            raise ValueError(f"Quotation {quotation_id} not found")
        if qt_row["status"] != "draft":
            raise ValueError(
                f"Cannot add lines to quotation in status '{qt_row['status']}'"
            )
        if mdm.get_item(conn, item_id) is None:
            raise ValueError(f"Item {item_id} not found")

        cur = conn.execute(
            """
            INSERT INTO quotation_lines (
                quotation_id, item_id, qty, price_cents, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (quotation_id, item_id, qty_val, price_val, ts, ts),
        )
        line_id = int(cur.lastrowid)
        line = dict(
            conn.execute("SELECT * FROM quotation_lines WHERE id = ?", (line_id,)).fetchone()
        )
        audit.log(conn, actor, "create", "quotation_line", line_id, None, line)
    return line


def transition_quotation(
    conn: sqlite3.Connection,
    quotation_id: int,
    to_status: str,
    actor: str = "system",
) -> dict[str, Any]:
    """Transition quotation status (draft -> sent -> accepted/rejected/expired).

    Records a todo or inbox notification for role 'sales' in the same transaction.
    """
    with db.atomic(conn):
        row = conn.execute(
            "SELECT * FROM quotations WHERE id = ? AND deleted_at IS NULL",
            (quotation_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"Quotation {quotation_id} not found")
        before = dict(row)
        cur_status = before["status"]
        if to_status not in QUOTATION_TRANSITIONS.get(cur_status, frozenset()):
            raise ValueError(
                f"Invalid quotation transition: {cur_status} -> {to_status}"
            )

        ts = db.now_iso()
        conn.execute(
            "UPDATE quotations SET status = ?, updated_at = ? WHERE id = ?",
            (to_status, ts, quotation_id),
        )
        after = dict(
            conn.execute("SELECT * FROM quotations WHERE id = ?", (quotation_id,)).fetchone()
        )
        audit.log(conn, actor, "transition", "quotation", quotation_id, before, after)

        if to_status == "sent":
            workflow.create_todo(
                conn,
                user_role="sales",
                title=f"跟进报价客户确认: {after['no']}",
                ref_type="quotation",
                ref_id=quotation_id,
                actor=actor,
            )
        elif to_status == "accepted":
            workflow.create_todo(
                conn,
                user_role="sales",
                title=f"报价已接受待转订单: {after['no']}",
                ref_type="quotation",
                ref_id=quotation_id,
                actor=actor,
            )
        elif to_status == "rejected":
            inbox.send(
                conn,
                to_role="sales",
                title=f"销售报价已拒绝: {after['no']}",
                body=f"销售报价 {after['no']} 已被标记为拒绝（操作人: {actor}）",
                ref_type="quotation",
                ref_id=quotation_id,
                actor=actor,
            )
        elif to_status == "expired":
            inbox.send(
                conn,
                to_role="sales",
                title=f"销售报价已过期: {after['no']}",
                body=f"销售报价 {after['no']} 已过期（操作人: {actor}）",
                ref_type="quotation",
                ref_id=quotation_id,
                actor=actor,
            )
    return after


def convert(
    conn: sqlite3.Connection,
    quotation_id: int,
    order_date: str | None = None,
    due_date: str = "",
    actor: str = "system",
) -> dict[str, Any]:
    """Convert an accepted quotation into a draft sales order (preserving line prices).

    Backfills quotations.converted_order_id; raises ValueError if not accepted
    or if already converted.
    """
    with db.atomic(conn):
        row = conn.execute(
            "SELECT * FROM quotations WHERE id = ? AND deleted_at IS NULL",
            (quotation_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"Quotation {quotation_id} not found")
        before = dict(row)
        if before["status"] != "accepted":
            raise ValueError(
                f"Only accepted quotations can be converted (got '{before['status']}')"
            )
        if before["converted_order_id"] is not None:
            raise ValueError(
                f"Quotation {quotation_id} already converted to order {before['converted_order_id']}"
            )

        qt_lines = conn.execute(
            """
            SELECT * FROM quotation_lines
            WHERE quotation_id = ? AND deleted_at IS NULL
            ORDER BY id ASC
            """,
            (quotation_id,),
        ).fetchall()

        order = create_order(
            conn,
            customer_id=int(before["customer_id"]),
            order_date=order_date,
            due_date=due_date or before["valid_until"],
            actor=actor,
        )
        for ql in qt_lines:
            add_line(
                conn,
                order_id=int(order["id"]),
                item_id=int(ql["item_id"]),
                qty=ql["qty"],
                price_cents=int(ql["price_cents"]),
                actor=actor,
            )

        ts = db.now_iso()
        conn.execute(
            "UPDATE quotations SET converted_order_id = ?, updated_at = ? WHERE id = ?",
            (order["id"], ts, quotation_id),
        )
        after = dict(
            conn.execute("SELECT * FROM quotations WHERE id = ?", (quotation_id,)).fetchone()
        )
        audit.log(conn, actor, "convert", "quotation", quotation_id, before, after)

        inbox.send(
            conn,
            to_role="sales",
            title=f"报价已转销售订单: {after['no']} -> {order['no']}",
            body=f"报价单 {after['no']} 已由 {actor} 转为销售订单 {order['no']}",
            ref_type="sales_order",
            ref_id=order["id"],
            actor=actor,
        )
        full_order = get_order(conn, int(order["id"]))
        full_order["quotation_id"] = quotation_id
    return full_order


convert_quotation = convert


def get_quotation(conn: sqlite3.Connection, quotation_id: int) -> dict[str, Any] | None:
    """Fetch an active quotation with customer info, lines, and totals."""
    row = conn.execute(
        """
        SELECT
            q.*,
            p.code AS customer_code,
            p.name AS customer_name,
            so.no AS converted_order_no
        FROM quotations q
        JOIN partners p ON p.id = q.customer_id
        LEFT JOIN sales_orders so ON so.id = q.converted_order_id
        WHERE q.id = ? AND q.deleted_at IS NULL
        """,
        (quotation_id,),
    ).fetchone()
    if row is None:
        return None
    qt = dict(row)
    line_rows = conn.execute(
        """
        SELECT ql.*, i.code AS item_code, i.name AS item_name, i.unit AS unit
        FROM quotation_lines ql
        JOIN items i ON i.id = ql.item_id
        WHERE ql.quotation_id = ? AND ql.deleted_at IS NULL
        ORDER BY ql.id ASC
        """,
        (quotation_id,),
    ).fetchall()
    lines = []
    total_cents = 0
    for lr in line_rows:
        d = dict(lr)
        line_total = db.calc_line_total_cents(d["qty"], d["price_cents"])
        d["line_total_cents"] = line_total
        total_cents += line_total
        lines.append(d)
    qt["lines"] = lines
    qt["total_cents"] = total_cents
    return qt


def list_quotations(
    conn: sqlite3.Connection,
    status: str | None = None,
) -> list[dict[str, Any]]:
    """List active quotations with customer names and totals."""
    clauses = ["q.deleted_at IS NULL"]
    params: list[Any] = []
    if status:
        clauses.append("q.status = ?")
        params.append(status)

    sql = f"""
        SELECT
            q.*,
            p.code AS customer_code,
            p.name AS customer_name,
            so.no AS converted_order_no
        FROM quotations q
        JOIN partners p ON p.id = q.customer_id
        LEFT JOIN sales_orders so ON so.id = q.converted_order_id
        WHERE {' AND '.join(clauses)}
        ORDER BY q.id DESC
    """
    rows = conn.execute(sql, params).fetchall()
    result = [dict(r) for r in rows]
    if not result:
        return result

    qt_ids = [int(d["id"]) for d in result]
    placeholders = ",".join("?" for _ in qt_ids)
    line_rows = conn.execute(
        f"""
        SELECT quotation_id, qty, price_cents
        FROM quotation_lines
        WHERE deleted_at IS NULL AND quotation_id IN ({placeholders})
        """,
        qt_ids,
    ).fetchall()

    totals: dict[int, int] = {}
    counts: dict[int, int] = {}
    for lr in line_rows:
        qid = int(lr["quotation_id"])
        totals[qid] = totals.get(qid, 0) + db.calc_line_total_cents(lr["qty"], lr["price_cents"])
        counts[qid] = counts.get(qid, 0) + 1

    for d in result:
        qid = int(d["id"])
        d["total_cents"] = totals.get(qid, 0)
        d["line_count"] = counts.get(qid, 0)
    return result


def delete_quotation(
    conn: sqlite3.Connection,
    quotation_id: int,
    actor: str = "system",
) -> dict[str, Any]:
    """Soft-delete a quotation with audit snapshot."""
    return db.soft_delete(conn, "quotations", quotation_id, actor=actor, entity="quotation")


# --- Deliveries ---

def create_delivery(
    conn: sqlite3.Connection,
    order_id: int,
    warehouse_id: int | None = None,
    actor: str = "system",
) -> dict[str, Any]:
    """Create a draft delivery note (DN) linked to a sales order."""
    ts = db.now_iso()
    with db.atomic(conn):
        order_row = conn.execute(
            "SELECT * FROM sales_orders WHERE id = ? AND deleted_at IS NULL",
            (order_id,),
        ).fetchone()
        if order_row is None:
            raise ValueError(f"Sales order {order_id} not found")
        if warehouse_id is not None and mdm.get_warehouse(conn, warehouse_id) is None:
            raise ValueError(f"Warehouse {warehouse_id} not found")

        dn_no = db.next_doc_no(conn, "deliveries", "DN")
        cur = conn.execute(
            """
            INSERT INTO deliveries (
                no, order_id, warehouse_id, status, created_at, updated_at
            ) VALUES (?, ?, ?, 'draft', ?, ?)
            """,
            (dn_no, order_id, warehouse_id, ts, ts),
        )
        dn_id = int(cur.lastrowid)
        dn = dict(conn.execute("SELECT * FROM deliveries WHERE id = ?", (dn_id,)).fetchone())
        audit.log(conn, actor, "create", "delivery", dn_id, None, dn)
    return dn


def add_delivery_line(
    conn: sqlite3.Connection,
    delivery_id: int,
    item_id: int,
    qty: float,
    sales_line_id: int | None = None,
    actor: str = "system",
) -> dict[str, Any]:
    """Add an item line to a draft delivery note."""
    qty_val = db.round_qty(qty)
    if qty_val <= 0:
        raise ValueError("Delivery line quantity must be positive")

    ts = db.now_iso()
    with db.atomic(conn):
        dn_row = conn.execute(
            "SELECT * FROM deliveries WHERE id = ? AND deleted_at IS NULL",
            (delivery_id,),
        ).fetchone()
        if dn_row is None:
            raise ValueError(f"Delivery {delivery_id} not found")
        if dn_row["status"] != "draft":
            raise ValueError(
                f"Cannot add lines to delivery in status '{dn_row['status']}'"
            )
        if mdm.get_item(conn, item_id) is None:
            raise ValueError(f"Item {item_id} not found")

        if sales_line_id is not None:
            sl_row = conn.execute(
                """
                SELECT * FROM sales_lines
                WHERE id = ? AND order_id = ? AND deleted_at IS NULL
                """,
                (sales_line_id, dn_row["order_id"]),
            ).fetchone()
            if sl_row is None:
                raise ValueError(
                    f"Sales line {sales_line_id} does not belong to order {dn_row['order_id']}"
                )
            if int(sl_row["item_id"]) != item_id:
                raise ValueError(
                    f"Sales line {sales_line_id} item mismatch: expected {sl_row['item_id']}, got {item_id}"
                )

        cur = conn.execute(
            """
            INSERT INTO delivery_lines (
                delivery_id, sales_line_id, item_id, qty, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (delivery_id, sales_line_id, item_id, qty_val, ts, ts),
        )
        line_id = int(cur.lastrowid)
        line = dict(
            conn.execute("SELECT * FROM delivery_lines WHERE id = ?", (line_id,)).fetchone()
        )
        audit.log(conn, actor, "create", "delivery_line", line_id, None, line)
    return line


def post_delivery(
    conn: sqlite3.Connection,
    delivery_id: int,
    warehouse_id: int | None = None,
    actor: str = "system",
) -> dict[str, Any]:
    """Post a draft delivery note atomically.

    - Sales order MUST be in 'planned' status.
    - Cumulative shipped quantity per order line cannot exceed ordered qty (raises ValueError).
    - Posts outbound stock moves ('out_ship') consuming non-lot stock first and then
      lots in FIFO inbound order, inheriting negative stock protection.
    - If all order lines are fully shipped, transitions sales order to 'shipped'
      (the sole allowed path to 'shipped'); otherwise keeps order in 'planned' and updates shipped_qty.
    """
    with db.atomic(conn):
        dn_row = conn.execute(
            "SELECT * FROM deliveries WHERE id = ? AND deleted_at IS NULL",
            (delivery_id,),
        ).fetchone()
        if dn_row is None:
            raise ValueError(f"Delivery {delivery_id} not found")
        before_dn = dict(dn_row)
        if before_dn["status"] != "draft":
            raise ValueError(
                f"Cannot post delivery in status '{before_dn['status']}'"
            )

        wh_id = warehouse_id if warehouse_id is not None else before_dn["warehouse_id"]
        if wh_id is None:
            raise ValueError("warehouse_id is required to post delivery")
        if mdm.get_warehouse(conn, int(wh_id)) is None:
            raise ValueError(f"Warehouse {wh_id} not found")

        dn_lines = conn.execute(
            """
            SELECT * FROM delivery_lines
            WHERE delivery_id = ? AND deleted_at IS NULL
            ORDER BY id ASC
            """,
            (delivery_id,),
        ).fetchall()
        if not dn_lines:
            raise ValueError(f"Delivery {delivery_id} has no lines to post")

        order_row = conn.execute(
            "SELECT * FROM sales_orders WHERE id = ? AND deleted_at IS NULL",
            (before_dn["order_id"],),
        ).fetchone()
        if order_row is None:
            raise ValueError(f"Sales order {before_dn['order_id']} not found")
        order = dict(order_row)
        if order["status"] != "planned":
            raise ValueError(
                f"Sales order {order['no']} must be in 'planned' status to deliver (got '{order['status']}')"
            )

        sales_line_rows = conn.execute(
            """
            SELECT * FROM sales_lines
            WHERE order_id = ? AND deleted_at IS NULL
            ORDER BY id ASC
            """,
            (order["id"],),
        ).fetchall()
        if not sales_line_rows:
            raise ValueError(f"Sales order {order['no']} has no lines")

        sl_state: dict[int, dict[str, Any]] = {}
        sl_by_item: dict[int, list[int]] = {}
        for sl in sales_line_rows:
            sl_id = int(sl["id"])
            item_id = int(sl["item_id"])
            sl_state[sl_id] = {
                "before": dict(sl),
                "item_id": item_id,
                "qty": Decimal(str(db.round_qty(sl["qty"]))),
                "shipped": Decimal(str(db.round_qty(sl["shipped_qty"] or 0.0))),
                "dirty": False,
            }
            sl_by_item.setdefault(item_id, []).append(sl_id)

        # Allocate each delivery line against sales lines, reject over-delivery,
        # and ensure every delivery line can be attributed to a concrete sales_line_id.
        dl_backfill: dict[int, int] = {}
        for dl in dn_lines:
            dl_id = int(dl["id"])
            dl_item_id = int(dl["item_id"])
            need = Decimal(str(db.round_qty(dl["qty"])))
            if dl["sales_line_id"] is not None:
                sl_id = int(dl["sales_line_id"])
                if sl_id not in sl_state or sl_state[sl_id]["item_id"] != dl_item_id:
                    raise ValueError(f"Invalid sales_line_id {sl_id} on delivery line {dl_id}")
                entry = sl_state[sl_id]
                if entry["shipped"] + need > entry["qty"]:
                    raise ValueError(
                        f"Over-delivery rejected for sales line {sl_id}: "
                        f"ordered={entry['qty']}, shipped={entry['shipped']}, attempt={need}"
                    )
                entry["shipped"] += need
                entry["dirty"] = True
            else:
                candidate_ids = sl_by_item.get(dl_item_id, [])
                if not candidate_ids:
                    raise ValueError(
                        f"Item {dl_item_id} is not on sales order {order['no']}"
                    )
                remaining_to_allocate = need
                matched_sl_ids: list[int] = []
                for sl_id in candidate_ids:
                    entry = sl_state[sl_id]
                    avail = entry["qty"] - entry["shipped"]
                    if avail <= 0:
                        continue
                    take = min(avail, remaining_to_allocate)
                    entry["shipped"] += take
                    entry["dirty"] = True
                    matched_sl_ids.append(sl_id)
                    remaining_to_allocate -= take
                    if remaining_to_allocate <= 0:
                        break
                if remaining_to_allocate > 0:
                    raise ValueError(
                        f"Over-delivery rejected for item {dl_item_id} on order {order['no']}: "
                        f"excess={remaining_to_allocate}"
                    )
                if len(matched_sl_ids) != 1:
                    raise ValueError(
                        f"Delivery line {dl_id} spans multiple sales lines for item {dl_item_id} "
                        f"on order {order['no']}; specify sales_line_id explicitly before posting"
                    )
                dl_backfill[dl_id] = matched_sl_ids[0]

        # Post outbound stock moves in FIFO lot order (non-lot stock first, then oldest lot inbound)
        posted_moves: list[dict[str, Any]] = []
        for dl in dn_lines:
            mvs = stock.post_outbound_fifo(
                conn,
                kind="out_ship",
                item_id=int(dl["item_id"]),
                warehouse_id=int(wh_id),
                qty=db.round_qty(dl["qty"]),
                ref_type="delivery",
                ref_id=delivery_id,
                note=f"DN {before_dn['no']} SO {order['no']}",
                actor=actor,
            )
            posted_moves.extend(mvs)

        ts = db.now_iso()
        for dl_id, sl_id in dl_backfill.items():
            conn.execute(
                "UPDATE delivery_lines SET sales_line_id = ?, updated_at = ? WHERE id = ?",
                (sl_id, ts, dl_id),
            )
        for sl_id, entry in sl_state.items():
            if entry["dirty"]:
                new_shipped = db.round_qty(entry["shipped"])
                conn.execute(
                    "UPDATE sales_lines SET shipped_qty = ?, updated_at = ? WHERE id = ?",
                    (new_shipped, ts, sl_id),
                )
                after_sl = dict(
                    conn.execute("SELECT * FROM sales_lines WHERE id = ?", (sl_id,)).fetchone()
                )
                audit.log(conn, actor, "ship", "sales_line", sl_id, entry["before"], after_sl)

        conn.execute(
            """
            UPDATE deliveries
            SET status = 'posted', warehouse_id = ?, updated_at = ?
            WHERE id = ?
            """,
            (int(wh_id), ts, delivery_id),
        )
        after_dn = dict(
            conn.execute("SELECT * FROM deliveries WHERE id = ?", (delivery_id,)).fetchone()
        )
        audit.log(conn, actor, "post", "delivery", delivery_id, before_dn, after_dn)

        all_shipped = all(entry["shipped"] >= entry["qty"] for entry in sl_state.values())
        if all_shipped:
            updated_order = _mark_order_shipped(conn, order, ts, actor=actor)
            new_order_status = updated_order["status"]
        else:
            new_order_status = order["status"]
            inbox.send(
                conn,
                to_role="sales",
                title=f"销售订单部分发货: {order['no']} ({after_dn['no']})",
                body=f"发货单 {after_dn['no']} 已过账，销售订单 {order['no']} 仍有未发余量",
                ref_type="delivery",
                ref_id=delivery_id,
                actor=actor,
            )

        # 发货过账 = 履约完成，同一事务内计提应收。
        # 放在这里而不是页面层：任何入口（页面、验收脚本、以后的外部接口）过账都会带上应收，
        # 不留「发了货但账上没有」的缝。
        finance.accrue_receivable(conn, delivery_id, actor=actor)

        # 货出去了，「备货发货」这条待办就该收掉；部分发货也收——剩下的余量
        # 看订单页的 shipped_qty 更准，别让一条待办永远挂着当背景噪音。
        workflow.close_todos_for(conn, "sales_order", order["id"], actor=actor)

        result = get_delivery(conn, delivery_id)
        result["order_status"] = new_order_status
        result["moves"] = posted_moves
    return result


def cancel_delivery(
    conn: sqlite3.Connection,
    delivery_id: int,
    actor: str = "system",
) -> dict[str, Any]:
    """Cancel a draft delivery note and notify warehouse."""
    with db.atomic(conn):
        row = conn.execute(
            "SELECT * FROM deliveries WHERE id = ? AND deleted_at IS NULL",
            (delivery_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"Delivery {delivery_id} not found")
        before = dict(row)
        if "cancelled" not in DELIVERY_TRANSITIONS.get(before["status"], frozenset()):
            raise ValueError(
                f"Cannot cancel delivery in status '{before['status']}'"
            )
        ts = db.now_iso()
        conn.execute(
            "UPDATE deliveries SET status = 'cancelled', updated_at = ? WHERE id = ?",
            (ts, delivery_id),
        )
        after = dict(
            conn.execute("SELECT * FROM deliveries WHERE id = ?", (delivery_id,)).fetchone()
        )
        audit.log(conn, actor, "transition", "delivery", delivery_id, before, after)
        inbox.send(
            conn,
            to_role="warehouse",
            title=f"发货单已取消: {after['no']}",
            body=f"发货单 {after['no']} 已由 {actor} 取消",
            ref_type="delivery",
            ref_id=delivery_id,
            actor=actor,
        )
    return after


def get_delivery(conn: sqlite3.Connection, delivery_id: int) -> dict[str, Any] | None:
    """Fetch an active delivery note along with order/warehouse info and lines."""
    row = conn.execute(
        """
        SELECT
            d.*,
            so.no AS order_no,
            so.status AS order_status,
            p.code AS customer_code,
            p.name AS customer_name,
            w.code AS warehouse_code,
            w.name AS warehouse_name
        FROM deliveries d
        JOIN sales_orders so ON so.id = d.order_id
        JOIN partners p ON p.id = so.customer_id
        LEFT JOIN warehouses w ON w.id = d.warehouse_id
        WHERE d.id = ? AND d.deleted_at IS NULL
        """,
        (delivery_id,),
    ).fetchone()
    if row is None:
        return None
    dn = dict(row)
    line_rows = conn.execute(
        """
        SELECT dl.*, i.code AS item_code, i.name AS item_name, i.unit AS unit
        FROM delivery_lines dl
        JOIN items i ON i.id = dl.item_id
        WHERE dl.delivery_id = ? AND dl.deleted_at IS NULL
        ORDER BY dl.id ASC
        """,
        (delivery_id,),
    ).fetchall()
    dn["lines"] = db.rows_to_dicts(line_rows)
    return dn


def list_deliveries(
    conn: sqlite3.Connection,
    order_id: int | None = None,
    status: str | None = None,
) -> list[dict[str, Any]]:
    """List active delivery notes newest first."""
    clauses = ["d.deleted_at IS NULL"]
    params: list[Any] = []
    if order_id is not None:
        clauses.append("d.order_id = ?")
        params.append(order_id)
    if status:
        clauses.append("d.status = ?")
        params.append(status)

    sql = f"""
        SELECT
            d.*,
            so.no AS order_no,
            so.status AS order_status,
            p.code AS customer_code,
            p.name AS customer_name,
            w.code AS warehouse_code,
            w.name AS warehouse_name
        FROM deliveries d
        JOIN sales_orders so ON so.id = d.order_id
        JOIN partners p ON p.id = so.customer_id
        LEFT JOIN warehouses w ON w.id = d.warehouse_id
        WHERE {' AND '.join(clauses)}
        ORDER BY d.id DESC
    """
    rows = conn.execute(sql, params).fetchall()
    return db.rows_to_dicts(rows)


def delete_delivery(
    conn: sqlite3.Connection,
    delivery_id: int,
    actor: str = "system",
) -> dict[str, Any]:
    """Soft-delete a delivery note with audit snapshot."""
    return db.soft_delete(conn, "deliveries", delivery_id, actor=actor, entity="delivery")
