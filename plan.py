"""Production planning and single-level MRP shortage calculation module."""

from __future__ import annotations

import math
import sqlite3
from decimal import Decimal
from typing import Any

import audit
import db
import inbox
import mdm
import sales
import stock
import workflow

ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "draft": frozenset({"released"}),
    "released": frozenset({"done"}),
    "done": frozenset(),
}


def create_plan(
    conn: sqlite3.Connection,
    item_id: int,
    qty: float,
    sales_order_id: int | None = None,
    start_date: str = "",
    due_date: str = "",
    actor: str = "system",
) -> dict[str, Any]:
    """Create a draft production plan for an item."""
    qty_val = db.round_qty(qty)
    if qty_val <= 0:
        raise ValueError("Plan quantity must be positive")

    ts = db.now_iso()
    with db.atomic(conn):
        if mdm.get_item(conn, item_id) is None:
            raise ValueError(f"Item {item_id} not found")
        if sales_order_id is not None:
            so = conn.execute(
                "SELECT id FROM sales_orders WHERE id = ? AND deleted_at IS NULL",
                (sales_order_id,),
            ).fetchone()
            if so is None:
                raise ValueError(f"Sales order {sales_order_id} not found")

        plan_no = db.next_doc_no(conn, "prod_plans", "PP")
        cur = conn.execute(
            """
            INSERT INTO prod_plans (
                no, sales_order_id, item_id, qty, start_date, due_date, status,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'draft', ?, ?)
            """,
            (
                plan_no,
                sales_order_id,
                item_id,
                qty_val,
                str(start_date or db.today_iso()),
                str(due_date or ""),
                ts,
                ts,
            ),
        )
        plan_id = int(cur.lastrowid)
        plan = dict(conn.execute("SELECT * FROM prod_plans WHERE id = ?", (plan_id,)).fetchone())
        audit.log(conn, actor, "create", "prod_plan", plan_id, None, plan)
    return plan


def _promote_linked_sales_order(
    conn: sqlite3.Connection,
    sales_order_id: Any,
    actor: str,
) -> None:
    """计划下达时把关联销售单从「已确认」推到「已计划」。

    发货页只给 planned 的单开「新建发货单」入口，此前计划下达不会推动销售单，
    只能回销售页手工点一下，于是出现「计划都下达了，发货页却看不到这张单」。
    只在 confirmed 时推进：draft 未确认不该被计划带飞，已 planned / shipped / closed 不再动。
    """
    if not sales_order_id:
        return
    row = conn.execute(
        "SELECT status FROM sales_orders WHERE id = ? AND deleted_at IS NULL",
        (int(sales_order_id),),
    ).fetchone()
    if row is None or row["status"] != "confirmed":
        return
    sales.transition(conn, int(sales_order_id), "planned", actor=actor)


def transition(
    conn: sqlite3.Connection,
    plan_id: int,
    to_status: str,
    actor: str = "system",
) -> dict[str, Any]:
    """Transition production plan status (draft -> released -> done).

    On released, generates a single summary todo per plan for role 'purchase'.
    On done, sends an inbox notification to role 'production'.
    """
    with db.atomic(conn):
        row = conn.execute(
            "SELECT * FROM prod_plans WHERE id = ? AND deleted_at IS NULL",
            (plan_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"Production plan {plan_id} not found")
        before = dict(row)
        cur_status = before["status"]
        if to_status not in ALLOWED_TRANSITIONS.get(cur_status, frozenset()):
            raise ValueError(
                f"Invalid production plan transition: {cur_status} -> {to_status}"
            )

        ts = db.now_iso()
        conn.execute(
            "UPDATE prod_plans SET status = ?, updated_at = ? WHERE id = ?",
            (to_status, ts, plan_id),
        )
        after = dict(conn.execute("SELECT * FROM prod_plans WHERE id = ?", (plan_id,)).fetchone())
        audit.log(conn, actor, "transition", "prod_plan", plan_id, before, after)

        if to_status == "released":
            _promote_linked_sales_order(conn, before.get("sales_order_id"), actor)
            latest_mrp = get_latest_mrp(conn, plan_id)
            shortage_count = 0
            if latest_mrp:
                shortage_count = sum(
                    1 for ln in latest_mrp["lines"] if ln["shortage"] > 0
                )
            # 一条没有差事的待办只会稀释真待办的可信度，采购看两次就不看了：
            #   · 料够了 → 不派；
            #   · 缺料   → 派，标题带项数，一眼知道有几件事要办；
            #   · 没算   → 也派，但说清「还没算缺料」，别让人以为不缺。
            if latest_mrp is None:
                title = f"采购缺料汇总: {after['no']}（还没算缺料）"
            elif shortage_count > 0:
                title = f"采购缺料汇总: {after['no']}（缺料 {shortage_count} 项）"
            else:
                title = ""
            if title:
                workflow.create_todo(
                    conn,
                    user_role="purchase",
                    title=title,
                    ref_type="prod_plan",
                    ref_id=plan_id,
                    actor=actor,
                )
        elif to_status == "done":
            # 计划做完了，挂在计划上的「采购缺料汇总」也就结束了。
            # 不收的话它会一直留在采购待办箱里冒充新任务。
            workflow.close_todos_for(conn, "prod_plan", plan_id, actor=actor)
            inbox.send(
                conn,
                to_role="production",
                title=f"生产计划已完成: {after['no']}",
                body=f"生产计划 {after['no']} 已由 {actor} 标记完成",
                ref_type="prod_plan",
                ref_id=plan_id,
                actor=actor,
            )
    return after


def release_plan(
    conn: sqlite3.Connection,
    plan_id: int,
    actor: str = "system",
) -> dict[str, Any]:
    """Convenience helper to release a draft production plan."""
    return transition(conn, plan_id, "released", actor=actor)


def run_mrp(
    conn: sqlite3.Connection,
    plan_id: int,
    actor: str = "system",
) -> dict[str, Any]:
    """Run single-level BOM MRP calculation for a production plan.

    Reads plan, selects latest BOM, expands component lines, and persists
    mrp_runs (with bom_id & bom_version traceability) and mrp_lines in one
    atomic transaction. Component gross demand is summed in exact Decimal
    before rounding once to 2 decimal places (half-up).

    Formula:
      gross = round_half_up(sum(qty_per * (1 + loss_rate) * plan_qty), 2)
      on_hand = stock.balance(conn, component_item_id)
      shortage = max(0, round_half_up(gross - on_hand, 2))
      suggested_purchase = shortage if shortage > 0 else 0.0

    MRP only calculates shortages and stores suggestions; it never auto-orders.
    """
    with db.atomic(conn):
        plan_row = conn.execute(
            "SELECT * FROM prod_plans WHERE id = ? AND deleted_at IS NULL",
            (plan_id,),
        ).fetchone()
        if plan_row is None:
            raise ValueError(f"Production plan {plan_id} not found")
        plan_qty_dec = Decimal(str(db.round_qty(plan_row["qty"])))

        bom = mdm.get_latest_bom(conn, int(plan_row["item_id"]))
        if bom is not None:
            bom_id: int | None = int(bom["id"])
            bom_version = str(bom["version"])
            bom_lines = mdm.get_bom_lines(conn, bom_id)
        else:
            bom_id = None
            bom_version = ""
            bom_lines = []

        # Aggregate exact unrounded Decimal gross demand per component in BOM order
        gross_raw_by_item: dict[int, Decimal] = {}
        for bl in bom_lines:
            comp_id = int(bl["component_item_id"])
            qty_per_f = float(bl["qty_per"])
            loss_f = float(bl["loss_rate"])
            if not math.isfinite(qty_per_f) or not math.isfinite(loss_f) or loss_f < 0:
                raise ValueError(f"Invalid BOM line numeric values in bom_line {bl['id']}")
            line_gross = Decimal(str(qty_per_f)) * (Decimal("1") + Decimal(str(loss_f))) * plan_qty_dec
            gross_raw_by_item[comp_id] = gross_raw_by_item.get(comp_id, Decimal("0")) + line_gross

        ts = db.now_iso()
        cur = conn.execute(
            """
            INSERT INTO mrp_runs (plan_id, bom_id, bom_version, run_at, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (plan_id, bom_id, bom_version, ts, ts, ts),
        )
        run_id = int(cur.lastrowid)

        for comp_id, gross_raw in gross_raw_by_item.items():
            gross = db.round_qty(gross_raw)
            on_hand = stock.balance(conn, comp_id)
            diff = Decimal(str(gross)) - Decimal(str(on_hand))
            shortage = db.round_qty(diff) if diff > 0 else 0.0
            suggested = shortage if shortage > 0 else 0.0
            conn.execute(
                """
                INSERT INTO mrp_lines (
                    run_id, item_id, gross, on_hand, shortage, suggested_purchase,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (run_id, comp_id, gross, on_hand, shortage, suggested, ts, ts),
            )

        result = get_mrp_run(conn, run_id)
        audit.log(conn, actor, "run_mrp", "mrp_run", run_id, None, result)
    return result


def get_mrp_run(conn: sqlite3.Connection, run_id: int) -> dict[str, Any] | None:
    """Fetch an MRP run with its shortage lines."""
    run_row = conn.execute(
        "SELECT * FROM mrp_runs WHERE id = ? AND deleted_at IS NULL",
        (run_id,),
    ).fetchone()
    if run_row is None:
        return None
    run = dict(run_row)
    run["run_id"] = run["id"]
    line_rows = conn.execute(
        """
        SELECT ml.*, i.code AS item_code, i.name AS item_name, i.unit AS unit
        FROM mrp_lines ml
        JOIN items i ON i.id = ml.item_id
        WHERE ml.run_id = ? AND ml.deleted_at IS NULL
        ORDER BY ml.id ASC
        """,
        (run_id,),
    ).fetchall()
    run["lines"] = db.rows_to_dicts(line_rows)
    return run


def get_latest_mrp(conn: sqlite3.Connection, plan_id: int) -> dict[str, Any] | None:
    """Fetch the most recent MRP run for a production plan."""
    row = conn.execute(
        "SELECT id FROM mrp_runs WHERE plan_id = ? AND deleted_at IS NULL ORDER BY id DESC LIMIT 1",
        (plan_id,),
    ).fetchone()
    if row is None:
        return None
    return get_mrp_run(conn, int(row["id"]))


def _plan_missing_count(conn: sqlite3.Connection, plan_id: int) -> int:
    """这张计划现在还缺几项料：拿最新 MRP 的需求量对**当前**库存重算。

    为什么不直接看 mrp_lines.shortage：那是下达那一刻的快照，料到了它不会变，
    照它判断等于永远缺。没有 MRP 依据就当不缺——宁可留一条待办，
    也不要凭空调库存账去猜，猜错就是采购白买或漏买。
    """
    mrp = get_latest_mrp(conn, plan_id)
    if not mrp:
        return 0
    missing = 0
    for line in mrp["lines"]:
        gross = Decimal(str(line["gross"]))
        on_hand = Decimal(str(stock.balance(conn, int(line["item_id"]))))
        if gross - on_hand > 0:
            missing += 1
    return missing


def settle_shortage_todos(conn: sqlite3.Connection, actor: str = "system") -> int:
    """料进仓库了，把已经补齐的「采购缺料汇总」待办收掉，返回关掉几条。

    缺料待办是「去把这些料买回来」的一句话。料到了、库存盖得住需求，这句话
    就过期了；留着它，采购员会当成新任务再做一遍，两次之后他就不看缺料待办了
    ——待办一旦被判定「不准」，「统一待办中心」这个卖点就没了。

    只关补齐的那张计划：另一张缺得多的必须留着催，一锅端等于让采购漏买。
    只在「料变多了」的动作（收货）之后调用，别拿它当定时清理。
    """
    rows = conn.execute(
        """
        SELECT id, ref_id FROM todos
        WHERE deleted_at IS NULL AND status = 'open'
          AND user_role = 'purchase' AND ref_type = 'prod_plan'
          AND title LIKE '采购缺料汇总%'
        """,
    ).fetchall()
    closed = 0
    for row in rows:
        plan_id = int(row["ref_id"])
        if _plan_missing_count(conn, plan_id) == 0:
            workflow.close_todos_for(conn, "prod_plan", plan_id, actor=actor)
            closed += 1
    return closed


def get_plan(conn: sqlite3.Connection, plan_id: int) -> dict[str, Any] | None:
    """Fetch an active production plan with item info and latest MRP result."""
    row = conn.execute(
        """
        SELECT
            pp.*,
            i.code AS item_code,
            i.name AS item_name,
            i.unit AS unit,
            so.no AS sales_order_no
        FROM prod_plans pp
        JOIN items i ON i.id = pp.item_id
        LEFT JOIN sales_orders so ON so.id = pp.sales_order_id
        WHERE pp.id = ? AND pp.deleted_at IS NULL
        """,
        (plan_id,),
    ).fetchone()
    if row is None:
        return None
    plan = dict(row)
    plan["latest_mrp"] = get_latest_mrp(conn, plan_id)
    return plan


def list_plans(
    conn: sqlite3.Connection,
    status: str | None = None,
) -> list[dict[str, Any]]:
    """List active production plans."""
    clauses = ["pp.deleted_at IS NULL"]
    params: list[Any] = []
    if status:
        clauses.append("pp.status = ?")
        params.append(status)

    sql = f"""
        SELECT
            pp.*,
            i.code AS item_code,
            i.name AS item_name,
            i.unit AS unit,
            so.no AS sales_order_no
        FROM prod_plans pp
        JOIN items i ON i.id = pp.item_id
        LEFT JOIN sales_orders so ON so.id = pp.sales_order_id
        WHERE {' AND '.join(clauses)}
        ORDER BY pp.id DESC
    """
    rows = conn.execute(sql, params).fetchall()
    return db.rows_to_dicts(rows)


def delete_plan(
    conn: sqlite3.Connection,
    plan_id: int,
    actor: str = "system",
) -> dict[str, Any]:
    """Soft-delete a production plan with audit snapshot."""
    return db.soft_delete(conn, "prod_plans", plan_id, actor=actor, entity="prod_plan")
