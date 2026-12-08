"""Purchase order management, state machine, and goods receipt module."""

from __future__ import annotations

import sqlite3
from typing import Any

import audit
import db
import finance
import inbox
import mdm
import plan
import quality
import stock
import workflow

ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "draft": frozenset({"ordered", "cancelled"}),
    # 已下单还没到货，供应商那边黄了也得能撤；收过货的不许撤（要走退货，另行处理）。
    "ordered": frozenset({"cancelled"}),
    "partial": frozenset(),
    "received": frozenset(),
    "cancelled": frozenset(),
}

# 退货单上的案件号有两个来由，取有值的那个：
#   1. `purchase_returns.case_id`——质检判不合格、从案件页开的退货（v2.3）；
#   2. `cases.source_return_id`——退货时顺手开案，案件记着这张单（v2.0）。
# 两个方向各有各的语义，不合并成一张关系表，这里只是把两边的号都读出来给单据用。
#
# 别名必须跟 `pr.case_id` 错开：`SELECT pr.*` 已经把 case_id 带出来了，
# 同名列在 sqlite3.Row 里是「先出现的赢」，别名再叫 case_id 会被 NULL 的 pr.case_id 顶掉。
_CASE_OF_RETURN_SQL = """
               COALESCE(
                 (SELECT c.id FROM cases c
                   WHERE c.id = pr.case_id AND c.deleted_at IS NULL),
                 (SELECT c.id FROM cases c
                   WHERE c.source_return_id = pr.id AND c.deleted_at IS NULL
                   ORDER BY c.id DESC LIMIT 1)
               ) AS linked_case_id,
               COALESCE(
                 (SELECT c.no FROM cases c
                   WHERE c.id = pr.case_id AND c.deleted_at IS NULL),
                 (SELECT c.no FROM cases c
                   WHERE c.source_return_id = pr.id AND c.deleted_at IS NULL
                   ORDER BY c.id DESC LIMIT 1)
               ) AS linked_case_no
"""


def _qty_text(value: float) -> str:
    """数量进中文提示：整件写 10，带零头才写 10.5，别让仓库看「还有 10.0 件」。"""
    qty = db.round_qty(value)
    return str(int(qty)) if float(qty).is_integer() else f"{qty:g}"


def create_order(
    conn: sqlite3.Connection,
    supplier_id: int,
    order_date: str | None = None,
    actor: str = "system",
) -> dict[str, Any]:
    """Create a draft purchase order for an active supplier."""
    ord_date = str(order_date or db.today_iso()).strip()
    ts = db.now_iso()

    with db.atomic(conn):
        partner = mdm.get_partner(conn, supplier_id)
        if partner is None:
            raise ValueError(f"Supplier {supplier_id} not found")
        if partner["kind"] not in ("supplier", "both"):
            raise ValueError(f"Partner {supplier_id} is not a supplier")

        po_no = db.next_doc_no(conn, "purchase_orders", "PO")
        cur = conn.execute(
            """
            INSERT INTO purchase_orders (
                no, supplier_id, order_date, status, created_at, updated_at
            ) VALUES (?, ?, ?, 'draft', ?, ?)
            """,
            (po_no, supplier_id, ord_date, ts, ts),
        )
        po_id = int(cur.lastrowid)
        po = dict(conn.execute("SELECT * FROM purchase_orders WHERE id = ?", (po_id,)).fetchone())
        audit.log(conn, actor, "create", "purchase_order", po_id, None, po)
    return po


def add_line(
    conn: sqlite3.Connection,
    order_id: int,
    item_id: int,
    qty: float,
    price_cents: int = 0,
    actor: str = "system",
) -> dict[str, Any]:
    """Add an item line to a draft purchase order."""
    qty_val = db.round_qty(qty)
    if qty_val <= 0:
        raise ValueError("Purchase line quantity must be positive")
    price_val = db.validate_cents(price_cents)

    ts = db.now_iso()
    with db.atomic(conn):
        po_row = conn.execute(
            "SELECT * FROM purchase_orders WHERE id = ? AND deleted_at IS NULL",
            (order_id,),
        ).fetchone()
        if po_row is None:
            raise ValueError(f"Purchase order {order_id} not found")
        if po_row["status"] != "draft":
            raise ValueError(f"Cannot add lines to purchase order in status '{po_row['status']}'")
        if mdm.get_item(conn, item_id) is None:
            raise ValueError(f"Item {item_id} not found")

        cur = conn.execute(
            """
            INSERT INTO purchase_lines (
                order_id, item_id, qty, price_cents, received_qty,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, 0.0, ?, ?)
            """,
            (order_id, item_id, qty_val, price_val, ts, ts),
        )
        line_id = int(cur.lastrowid)
        line = dict(conn.execute("SELECT * FROM purchase_lines WHERE id = ?", (line_id,)).fetchone())
        audit.log(conn, actor, "create", "purchase_line", line_id, None, line)
    return line


def transition(
    conn: sqlite3.Connection,
    order_id: int,
    to_status: str,
    actor: str = "system",
) -> dict[str, Any]:
    """Transition purchase order status via public actions.

    Public transition only permits:
      - draft -> ordered   (creates todo for role 'warehouse')
      - draft -> cancelled (sends inbox notification to role 'purchase')
    Statuses 'partial' and 'received' are strictly derived by receive() based
    on cumulative received quantities.
    """
    with db.atomic(conn):
        row = conn.execute(
            "SELECT * FROM purchase_orders WHERE id = ? AND deleted_at IS NULL",
            (order_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"Purchase order {order_id} not found")
        before = dict(row)
        cur_status = before["status"]
        if to_status not in ALLOWED_TRANSITIONS.get(cur_status, frozenset()):
            raise ValueError(
                f"Invalid purchase order transition: {cur_status} -> {to_status}"
            )
        if to_status == "cancelled":
            # received_qty 是净收，退回去的已经扣走了：全退完就能撤销这张单。
            on_hand = conn.execute(
                "SELECT COALESCE(SUM(received_qty), 0) FROM purchase_lines "
                "WHERE order_id = ? AND deleted_at IS NULL",
                (order_id,),
            ).fetchone()[0]
            if db.round_qty(on_hand) > 0:
                raise ValueError(
                    f"采购单 {before['no']} 还有 {_qty_text(on_hand)} 收在手上，不能直接取消；"
                    "请先在明细里登记退货"
                )
        ts = db.now_iso()
        conn.execute(
            "UPDATE purchase_orders SET status = ?, updated_at = ? WHERE id = ?",
            (to_status, ts, order_id),
        )
        after = dict(
            conn.execute("SELECT * FROM purchase_orders WHERE id = ?", (order_id,)).fetchone()
        )
        audit.log(conn, actor, "transition", "purchase_order", order_id, before, after)

        # 状态一变，旧状态派的活儿就作废了：下单时派「到货收货」，取消后这条必须收掉。
        workflow.close_todos_for(conn, "purchase_order", order_id, actor=actor)

        if to_status == "ordered":
            workflow.create_todo(
                conn,
                user_role="warehouse",
                title=f"采购到货收货: {after['no']}",
                ref_type="purchase_order",
                ref_id=order_id,
                actor=actor,
            )
        elif to_status == "cancelled":
            inbox.send(
                conn,
                to_role="purchase",
                title=f"采购订单已取消: {after['no']}",
                body=f"采购订单 {after['no']} 已由 {actor} 取消",
                ref_type="purchase_order",
                ref_id=order_id,
                actor=actor,
            )
    return after


def receive(
    conn: sqlite3.Connection,
    po_line_id: int,
    qty: float,
    warehouse_id: int,
    actor: str = "system",
    lot_no: str | None = None,
) -> dict[str, Any]:
    """Receive goods against a purchase order line into a warehouse.

    Posts an inbound stock move (optionally tagged with lot_no), accumulates
    received_qty, and automatically advances the PO status to 'partial' or
    'received'.
    Raises ValueError on over-receipt (accumulated received_qty > ordered qty).
    """
    recv_qty = db.round_qty(qty)
    if recv_qty <= 0:
        raise ValueError("Receipt quantity must be positive")

    with db.atomic(conn):
        line_row = conn.execute(
            "SELECT * FROM purchase_lines WHERE id = ? AND deleted_at IS NULL",
            (po_line_id,),
        ).fetchone()
        if line_row is None:
            raise ValueError(f"Purchase line {po_line_id} not found")
        before_line = dict(line_row)

        po_row = conn.execute(
            "SELECT * FROM purchase_orders WHERE id = ? AND deleted_at IS NULL",
            (before_line["order_id"],),
        ).fetchone()
        if po_row is None:
            raise ValueError(f"Purchase order {before_line['order_id']} not found")
        before_po = dict(po_row)

        if before_po["status"] not in ("ordered", "partial"):
            raise ValueError(
                f"Cannot receive against purchase order in status '{before_po['status']}'"
            )

        ordered_qty = db.round_qty(before_line["qty"])
        # received_qty 记的是「现在手上还有多少」，退掉的已经扣回去了。
        # 累计进过多少仓看库存流水(in_purchase)，这里只保留有效收货量——
        # 否则打印单上会出现「订购 10 / 已收 13」这种让人以为多收了货的怪数字。
        current_recv = db.round_qty(before_line["received_qty"])
        new_recv = db.round_qty(current_recv + recv_qty)
        if new_recv > ordered_qty:
            raise ValueError(
                f"Over-receipt rejected for line {po_line_id}: "
                f"ordered={ordered_qty}, already_received={current_recv}, attempt={recv_qty}"
            )

        move = stock.post_move(
            conn,
            kind="in_purchase",
            item_id=before_line["item_id"],
            warehouse_id=warehouse_id,
            qty=recv_qty,
            ref_type="purchase_order",
            ref_id=before_po["id"],
            note=f"PO {before_po['no']} line #{po_line_id}",
            actor=actor,
            lot_no=lot_no,
        )

        ts = db.now_iso()
        conn.execute(
            "UPDATE purchase_lines SET received_qty = ?, updated_at = ? WHERE id = ?",
            (new_recv, ts, po_line_id),
        )
        after_line = dict(
            conn.execute("SELECT * FROM purchase_lines WHERE id = ?", (po_line_id,)).fetchone()
        )
        audit.log(conn, actor, "receive", "purchase_line", po_line_id, before_line, after_line)

        all_lines = conn.execute(
            "SELECT qty, received_qty FROM purchase_lines WHERE order_id = ? AND deleted_at IS NULL",
            (before_po["id"],),
        ).fetchall()
        all_done = bool(all_lines) and all(
            db.round_qty(ln["received_qty"]) >= db.round_qty(ln["qty"]) for ln in all_lines
        )
        any_recv = any(db.round_qty(ln["received_qty"]) > 0 for ln in all_lines)
        new_po_status = "received" if all_done else ("partial" if any_recv else before_po["status"])

        if new_po_status != before_po["status"]:
            conn.execute(
                "UPDATE purchase_orders SET status = ?, updated_at = ? WHERE id = ?",
                (new_po_status, ts, before_po["id"]),
            )
            after_po = dict(
                conn.execute(
                    "SELECT * FROM purchase_orders WHERE id = ?",
                    (before_po["id"],),
                ).fetchone()
            )
            audit.log(conn, actor, "transition", "purchase_order", before_po["id"], before_po, after_po)
            # 状态往前走了，上一状态派的待办先收掉，再按新状态派新的：
            # partial 之后不该还挂着「到货收货」，received 之后不该还挂着「跟进余量」。
            workflow.close_todos_for(conn, "purchase_order", before_po["id"], actor=actor)
            if new_po_status == "partial":
                workflow.create_todo(
                    conn,
                    user_role="purchase",
                    title=f"跟进采购余量到货: {after_po['no']}",
                    ref_type="purchase_order",
                    ref_id=before_po["id"],
                    actor=actor,
                )
            elif new_po_status == "received":
                inbox.send(
                    conn,
                    to_role="purchase",
                    title=f"采购订单已全部到货: {after_po['no']}",
                    body=f"采购订单 {after_po['no']} 已由 {actor} 全部收货入库",
                    ref_type="purchase_order",
                    ref_id=before_po["id"],
                    actor=actor,
                )

        # 收货即产生付款义务：按本次实收金额计提应付（同一采购单累加成一条，不产生碎单）。
        # 单价为 0（赠品/免费样品）或本次收货金额为 0 时跳过应付计提与凭证，入库与状态推进正常完成。
        recv_amount_cents = db.calc_line_total_cents(recv_qty, int(before_line["price_cents"] or 0))
        if recv_amount_cents > 0:
            finance.accrue_payable(
                conn,
                int(before_po["id"]),
                recv_amount_cents,
                str(before_po["no"]),
                int(before_po["supplier_id"]),
                actor=actor,
            )

        # 料到了：相关计划如果已经补齐，就把「采购缺料汇总」收掉。
        # 这条待办不归采购单管（它是计划派的），所以关它的活儿只能在这儿做。
        plan.settle_shortage_todos(conn, actor=actor)

        after_line["order_status"] = new_po_status
        after_line["stock_move_id"] = move["id"]
        after_line["stock_move_no"] = move["no"]
    return after_line


def _return_parts(
    conn: sqlite3.Connection,
    before_po: dict[str, Any],
    lines: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """逐行核对并算好金额，返回「打算怎么退」。

    只读不写：先把这一单的每一行都问清楚了再落库。一行不合格就整单不办，
    不能出现「前三行退了、第四行报错」的半张单——那种单对手上和对账都是灾难。
    """
    parts: list[dict[str, Any]] = []
    seen: set[int] = set()
    for raw in lines:
        po_line_id = int(raw["po_line_id"])
        if po_line_id in seen:
            raise ValueError(
                f"同一行不能填两次：采购明细 #{po_line_id} 在这张单上重复了"
            )
        seen.add(po_line_id)
        ret_qty = db.round_qty(raw.get("qty") or 0.0)
        if ret_qty <= 0:
            raise ValueError("退货数量必须大于零")
        row = conn.execute(
            "SELECT pl.*, i.code AS item_code, i.name AS item_name, i.unit AS unit "
            "FROM purchase_lines pl JOIN items i ON i.id = pl.item_id "
            "WHERE pl.id = ? AND pl.deleted_at IS NULL",
            (po_line_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"采购明细 {po_line_id} 不存在")
        before_line = dict(row)
        code = str(before_line["item_code"])
        if int(before_line["order_id"]) != int(before_po["id"]):
            # 一张退货单只对一个供应商：掺进别家的料，纸上和账上都说不过去。
            raise ValueError(
                f"采购明细 #{po_line_id}（{code}）不属于采购单 {before_po['no']}："
                "一张退货单只能对一个供应商"
            )
        received = db.round_qty(before_line["received_qty"])
        returned = db.round_qty(before_line["returned_qty"] or 0.0)
        if received <= 0:
            raise ValueError(f"{code} 这一行收的货已经全退完了，没有可退数量")
        if ret_qty > received:
            if returned > 0:
                raise ValueError(
                    f"{code} 退多了：这一行现在手上只有 {_qty_text(received)}"
                    f"（累计退过 {_qty_text(returned)}），最多退这么多"
                )
            raise ValueError(f"{code} 退多了：这一行最多只能退 {_qty_text(received)}")
        warehouse_id = int(raw.get("warehouse_id") or 0)
        if warehouse_id <= 0:
            raise ValueError("要指定从哪个仓库退")
        lot_no = raw.get("lot_no")
        lot_text = str(lot_no).strip() if lot_no is not None else ""
        price_cents = int(before_line["price_cents"] or 0)
        parts.append({
            "po_line_id": po_line_id,
            "item_id": int(before_line["item_id"]),
            "item_code": code,
            "item_name": str(before_line["item_name"]),
            "unit": str(before_line["unit"] or ""),
            "warehouse_id": warehouse_id,
            "lot_no": lot_text or None,
            "qty": ret_qty,
            "returned": returned,
            "received": received,
            "price_cents": price_cents,
            "amount_cents": db.calc_line_total_cents(ret_qty, price_cents),
            "before_line": before_line,
        })
    return parts


def create_return(
    conn: sqlite3.Connection,
    order_id: int,
    lines: list[dict[str, Any]],
    reason: str = "",
    actor: str = "system",
    open_case: bool = False,
    case_id: int | None = None,
) -> dict[str, Any]:
    """开一张退货单：一张纸可以对多行，只要这几行出自同一张采购单。

    v2.3 之前一次只能退一行。同一个案子判了三颗料不合格，就要点三次、出三张单、
    给供应商三张纸；对账时还得自己把三张加起来。现场的做法是一张单写三行，
    供应商签一次字。

    - 行必须属于同一张采购单（`order_id`）：一张退货单只对一个供应商；
    - 每行按自己的单价算金额，单头合计是各行之和，应付只冲一次；
    - 每行各自过账、各自写流水，但全部挂这张退货单（作废时整单找得回来）；
    - `received_qty` 是净收，逐行扣回去；`returned_qty` 只累计「这行退过多少」；
    - `open_case=True` 顺手开一张 NCR（环 1 登记，归质检），标题写第一颗料
      与总项数；`case_id` 给了就是「为这个案件开退货」，与 `open_case` 互斥。

    任何一行不过关，整笔回滚：单头、明细、流水、采购行数量一样都不留。
    """
    note_reason = str(reason or "").strip()
    if open_case and case_id is not None:
        raise ValueError("不能同时挂已有案件又顺手开新案：一张退货单只有一个来由")
    if not lines:
        raise ValueError("至少要退一行：没填数量的当不退处理")

    with db.atomic(conn):
        case_no = ""
        if case_id is not None:
            case_row = conn.execute(
                "SELECT * FROM cases WHERE id = ? AND deleted_at IS NULL", (case_id,)
            ).fetchone()
            if case_row is None:
                raise ValueError(f"案件 #{case_id} 不存在")
            if case_row["status"] == "closed":
                raise ValueError(f"案件 {case_row['no']} 已关闭，不能再开退货单")
            case_no = str(case_row["no"])

        po_row = conn.execute(
            "SELECT * FROM purchase_orders WHERE id = ? AND deleted_at IS NULL",
            (order_id,),
        ).fetchone()
        if po_row is None:
            raise ValueError(f"采购单 {order_id} 不存在")
        before_po = dict(po_row)
        if before_po["status"] not in ("partial", "received"):
            raise ValueError(
                f"采购单 {before_po['no']} 还没收过货（当前 {before_po['status']}），没有可退的"
            )

        parts = _return_parts(conn, before_po, lines)
        total_cents = sum(part["amount_cents"] for part in parts)

        ts = db.now_iso()
        note = f"{before_po['no']} 退货"
        if note_reason:
            note = f"{note}（{note_reason}）"

        # 先建单再过账：出库流水挂在退货单上（不是采购单），作废时才找得回
        # 「当初出的是哪几笔、哪些批次」——一张单可能退过好几次，只挂订单分不清。
        return_no = db.next_doc_no(conn, "purchase_returns", "PR")
        return_cur = conn.execute(
            """
            INSERT INTO purchase_returns (
                no, order_id, case_id, return_date, reason, total_cents, created_by,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                return_no,
                int(before_po["id"]),
                case_id,
                ts[:10],
                note_reason,
                total_cents,
                actor,
                ts,
                ts,
            ),
        )
        return_id = int(return_cur.lastrowid)

        move_nos: list[str] = []
        for part in parts:
            if part["lot_no"]:
                moves = [
                    stock.post_move(
                        conn,
                        kind="out_purchase",
                        item_id=part["item_id"],
                        warehouse_id=part["warehouse_id"],
                        qty=part["qty"],
                        ref_type="purchase_return",
                        ref_id=return_id,
                        note=note,
                        actor=actor,
                        lot_no=part["lot_no"],
                    )
                ]
            else:
                moves = stock.post_outbound_fifo(
                    conn,
                    kind="out_purchase",
                    item_id=part["item_id"],
                    warehouse_id=part["warehouse_id"],
                    qty=part["qty"],
                    ref_type="purchase_return",
                    ref_id=return_id,
                    note=note,
                    actor=actor,
                )
            move_nos += [m["no"] for m in moves]

            conn.execute(
                """
                INSERT INTO purchase_return_lines (
                    return_id, po_line_id, item_id, warehouse_id, lot_no, qty,
                    price_cents, amount_cents, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    return_id,
                    part["po_line_id"],
                    part["item_id"],
                    part["warehouse_id"],
                    part["lot_no"],
                    part["qty"],
                    part["price_cents"],
                    part["amount_cents"],
                    ts,
                    ts,
                ),
            )
            conn.execute(
                "UPDATE purchase_lines SET received_qty = ?, returned_qty = ?, updated_at = ? "
                "WHERE id = ?",
                (
                    db.round_qty(part["received"] - part["qty"]),
                    db.round_qty(part["returned"] + part["qty"]),
                    ts,
                    part["po_line_id"],
                ),
            )
            after_line = dict(
                conn.execute(
                    "SELECT * FROM purchase_lines WHERE id = ?", (part["po_line_id"],)
                ).fetchone()
            )
            audit.log(
                conn, actor, "return", "purchase_line", part["po_line_id"],
                part["before_line"], after_line,
            )

        new_status = _sync_order_status(conn, before_po, ts, actor)

        payable = None
        if total_cents > 0:
            payable = finance.reduce_payable_on_return(
                conn,
                int(before_po["id"]),
                total_cents,
                str(before_po["no"]),
                actor=actor,
            )

        case = None
        if open_case:
            head = parts[0]
            supplier_row = conn.execute(
                "SELECT name FROM partners WHERE id = ?", (int(before_po["supplier_id"]),)
            ).fetchone()
            supplier_name = str(supplier_row["name"]) if supplier_row is not None else ""
            title = (
                f"采购退货[{return_no}] {supplier_name} 退回 "
                f"{head['item_code']} {head['item_name']} "
                f"{_qty_text(head['qty'])}{head['unit']}"
            )
            if len(parts) > 1:
                # 一张单退了三颗料，标题只写第一颗会让人以为只退了它。
                title += f" 等 {len(parts)} 项"
            if note_reason:
                title = f"{title} · {note_reason}"
            case = quality.create_case(
                conn, title=title, source_return_id=return_id, actor=actor
            )

    return {
        "return_id": return_id,
        "return_no": return_no,
        "order_id": int(before_po["id"]),
        "order_no": str(before_po["no"]),
        "order_status": new_status,
        "line_count": len(parts),
        "qty_total": db.round_qty(sum(part["qty"] for part in parts)),
        "returned_amount_cents": total_cents,
        "stock_moves": move_nos,
        "payable": payable,
        "case_id": case["id"] if case is not None else case_id,
        "case_no": case["no"] if case is not None else case_no,
        "lines": [
            {
                "po_line_id": part["po_line_id"],
                "item_id": part["item_id"],
                "item_code": part["item_code"],
                "qty": part["qty"],
                "amount_cents": part["amount_cents"],
                "received_qty": db.round_qty(part["received"] - part["qty"]),
                "returned_qty": db.round_qty(part["returned"] + part["qty"]),
            }
            for part in parts
        ],
    }


def return_to_supplier(
    conn: sqlite3.Connection,
    po_line_id: int,
    qty: float,
    warehouse_id: int,
    reason: str = "",
    actor: str = "system",
    lot_no: str | None = None,
    open_case: bool = False,
    case_id: int | None = None,
) -> dict[str, Any]:
    """退一行：`create_return` 的单行薄壳，老调用方与旧单行为都不用改。

    返回的仍是「这一行退完长什么样」（已收 / 已退 / 金额 / 单号），
    采购页的「已退」格子和 v2.0–v2.5 的调用方都照这个取值。
    要一次退几行就调 `create_return`。
    """
    line_row = conn.execute(
        "SELECT order_id FROM purchase_lines WHERE id = ? AND deleted_at IS NULL",
        (po_line_id,),
    ).fetchone()
    if line_row is None:
        raise ValueError(f"采购明细 {po_line_id} 不存在")
    doc = create_return(
        conn,
        int(line_row["order_id"]),
        [{"po_line_id": po_line_id, "qty": qty, "warehouse_id": warehouse_id, "lot_no": lot_no}],
        reason=reason,
        actor=actor,
        open_case=open_case,
        case_id=case_id,
    )
    after = dict(
        conn.execute("SELECT * FROM purchase_lines WHERE id = ?", (po_line_id,)).fetchone()
    )
    after["order_status"] = doc["order_status"]
    after["returned_amount_cents"] = doc["returned_amount_cents"]
    after["stock_moves"] = doc["stock_moves"]
    after["payable"] = doc["payable"]
    after["return_id"] = doc["return_id"]
    after["return_no"] = doc["return_no"]
    after["case_id"] = doc["case_id"]
    after["case_no"] = doc["case_no"]
    return after


def _sync_order_status(
    conn: sqlite3.Connection,
    before: dict[str, Any],
    ts: str,
    actor: str,
) -> str:
    """按净收重算采购单状态，并把待办换成对的那条。

    退货和作废是同一件事的两个方向（少收了 / 那笔不算数），状态推法一模一样：
    一行都没收 → 已下单；全部收满 → 已到货；中间 → 部分到货。
    所以提出来共用，免得两处口径漂移。
    """
    order_id = int(before["id"])
    rows = conn.execute(
        "SELECT qty, received_qty FROM purchase_lines WHERE order_id = ? AND deleted_at IS NULL",
        (order_id,),
    ).fetchall()
    if all(db.round_qty(r["received_qty"]) <= 0 for r in rows):
        new_status = "ordered"
    elif all(db.round_qty(r["received_qty"]) >= db.round_qty(r["qty"]) for r in rows):
        new_status = "received"
    else:
        new_status = "partial"

    if new_status == before["status"]:
        return new_status

    conn.execute(
        "UPDATE purchase_orders SET status = ?, updated_at = ? WHERE id = ?",
        (new_status, ts, order_id),
    )
    after = dict(
        conn.execute("SELECT * FROM purchase_orders WHERE id = ?", (order_id,)).fetchone()
    )
    audit.log(conn, actor, "transition", "purchase_order", order_id, before, after)
    workflow.close_todos_for(conn, "purchase_order", order_id, actor=actor)
    if new_status == "ordered":
        workflow.create_todo(
            conn,
            user_role="warehouse",
            title=f"采购到货收货: {after['no']}",
            ref_type="purchase_order",
            ref_id=order_id,
            actor=actor,
        )
    elif new_status == "partial":
        workflow.create_todo(
            conn,
            user_role="purchase",
            title=f"跟进采购余量到货: {after['no']}",
            ref_type="purchase_order",
            ref_id=order_id,
            actor=actor,
        )
    return new_status


def void_return(
    conn: sqlite3.Connection,
    return_id: int,
    reason: str = "",
    actor: str = "system",
) -> dict[str, Any]:
    """把一张退货单作废：当作这批货没退过。

    退错了（数量多填一位、料拿错行、仓库选错）以前只能再收一次货对冲，
    账面越描越黑：库存、应付、采购行、案件四条线各走各的对不上。作废一次
    把这四条线一起退回去——

    - 库存：按当初的出库流水原路回库，批次跟着走（按批次退的回同一个批次）；
    - 采购行：已收加回来、已退减回去，可退数量跟着恢复；
    - 订单：按净收重算状态，待办换成对的那条；
    - 应付：把冲掉的金额加回来，全退时被作废的那笔应付重新立起来，凭证反向记。

    不做删除：单号留着给供应商对账，作废人、时间、原因写在单子上，打印件
    盖「已作废」。已经作废的再点一次什么都不做（幂等），绝不能让库存退两遍。
    """
    note_reason = str(reason or "").strip()
    if not note_reason:
        raise ValueError("作废要写原因：为什么这张退货单不算数，后面看账的人得知道")

    with db.atomic(conn):
        row = conn.execute(
            "SELECT * FROM purchase_returns WHERE id = ? AND deleted_at IS NULL", (return_id,)
        ).fetchone()
        if row is None:
            raise ValueError(f"退货单 #{return_id} 不存在")
        record = dict(row)
        po = conn.execute(
            "SELECT * FROM purchase_orders WHERE id = ? AND deleted_at IS NULL",
            (int(record["order_id"]),),
        ).fetchone()
        if po is None:
            raise ValueError(f"采购单 {record['order_id']} 不存在")
        before_po = dict(po)

        if record["status"] == "void":
            # 幂等：连点两次、刷新重提，都不能让这批货回两次库。
            record["order_status"] = before_po["status"]
            record["restored_cents"] = 0
            return record

        if before_po["status"] == "cancelled":
            raise ValueError(
                f"采购单 {before_po['no']} 已经取消，这张退货单不能再作废："
                "取消的单子收不了货，先把采购单恢复过来（重开一张）再说"
            )

        lines = conn.execute(
            "SELECT * FROM purchase_return_lines WHERE return_id = ? AND deleted_at IS NULL "
            "ORDER BY id ASC",
            (return_id,),
        ).fetchall()
        if not lines:
            raise ValueError(f"退货单 {record['no']} 没有明细，作废不了")

        ts = db.now_iso()
        # 料还在不在，是作废成不成立的前提。但「结存不足」本身分两种：
        #   1) 退货之后仓库又动过这批料（投产、发货、报废、盘点）——退回去的那几件
        #      可能已经被用掉了，账上加回来就是凭空造库存，拦住让人走盘点调整；
        #   2) 退完之后再没动过库存——说明这批货根本没出门（数量填错一位正是最
        #      常见的作废原因），整笔撤回是对的。整批退光、结存刚好 0 就是这种，
        #      拿结存直接卡会把最该作废的那张单挡在门外。
        # 所以判据是「退货单自己的出库之后，还有没有别的出库」，不是「结存够不够」。
        floor = int(conn.execute(
            "SELECT COALESCE(MAX(id), 0) FROM stock_moves WHERE kind = 'out_purchase' "
            "AND ref_type = 'purchase_return' AND ref_id = ? AND deleted_at IS NULL",
            (return_id,),
        ).fetchone()[0])
        for line in lines:
            item_id = int(line["item_id"])
            warehouse_id = int(line["warehouse_id"])
            have = db.round_qty(stock.balance(conn, item_id, warehouse_id))
            need = db.round_qty(line["qty"])
            if have >= need:
                continue
            moved_after = conn.execute(
                "SELECT COUNT(*) FROM stock_moves WHERE item_id = ? AND warehouse_id = ? "
                "AND deleted_at IS NULL AND qty < 0 AND kind <> 'out_purchase' AND id > ?",
                (item_id, warehouse_id, floor),
            ).fetchone()[0]
            if not moved_after:
                continue
            info = conn.execute(
                "SELECT i.code, i.name, w.name AS warehouse_name FROM items i, warehouses w "
                "WHERE i.id = ? AND w.id = ?",
                (item_id, warehouse_id),
            ).fetchone()
            label = f"{info['code']} {info['name']}" if info is not None else f"物料 {item_id}"
            place = str(info["warehouse_name"]) if info is not None else f"仓库 {warehouse_id}"
            raise ValueError(
                f"{label}在「{place}」现在只剩 {_qty_text(have)}，"
                f"这张单退回去的 {_qty_text(need)} 之后仓库又动过这批料，收不回来；"
                "确实要多出这批料，请走盘点调整并写明原因"
            )

        # 回库按原出库流水逐笔反向记：FIFO 出库拆成了几笔、各是哪个批次，
        # 就回几笔、回哪些批次。老库的退货流水挂在采购单上（v2.5 之前），
        # 找不回来时退化成按退货行回，批次取单子上记的那个。
        origin = conn.execute(
            "SELECT * FROM stock_moves WHERE kind = 'out_purchase' "
            "AND ref_type = 'purchase_return' AND ref_id = ? AND deleted_at IS NULL "
            "ORDER BY id ASC",
            (return_id,),
        ).fetchall()
        back_moves: list[dict[str, Any]] = []
        note = f"退货单 {record['no']} 作废回库（{note_reason}）"
        for move in origin:
            back_moves.append(stock.post_move(
                conn,
                kind="adjust",
                item_id=int(move["item_id"]),
                warehouse_id=int(move["warehouse_id"]),
                qty=abs(db.round_qty(move["qty"])),
                ref_type="purchase_return",
                ref_id=return_id,
                note=note,
                actor=actor,
                lot_no=move["lot_no"],
            ))
        if not origin:
            for line in lines:
                back_moves.append(stock.post_move(
                    conn,
                    kind="adjust",
                    item_id=int(line["item_id"]),
                    warehouse_id=int(line["warehouse_id"]),
                    qty=db.round_qty(line["qty"]),
                    ref_type="purchase_return",
                    ref_id=return_id,
                    note=note,
                    actor=actor,
                    lot_no=line["lot_no"],
                ))

        for line in lines:
            line_row = conn.execute(
                "SELECT * FROM purchase_lines WHERE id = ?", (int(line["po_line_id"]),)
            ).fetchone()
            if line_row is None:
                continue
            before_line = dict(line_row)
            qty = db.round_qty(line["qty"])
            after_line = {
                **before_line,
                "received_qty": db.round_qty(db.round_qty(before_line["received_qty"]) + qty),
                "returned_qty": max(0.0, db.round_qty(
                    db.round_qty(before_line["returned_qty"] or 0.0) - qty)),
                "updated_at": ts,
            }
            conn.execute(
                "UPDATE purchase_lines SET received_qty = ?, returned_qty = ?, updated_at = ? "
                "WHERE id = ?",
                (after_line["received_qty"], after_line["returned_qty"], ts, int(line["po_line_id"])),
            )
            audit.log(conn, actor, "void_return", "purchase_line",
                      int(line["po_line_id"]), before_line, after_line)

        amount_cents = int(record["total_cents"] or 0)
        payable = None
        if amount_cents > 0:
            payable = finance.restore_payable_on_return(
                conn,
                int(record["order_id"]),
                amount_cents,
                str(before_po["no"]),
                actor=actor,
                return_no=str(record["no"]),
            )

        # 案件不跟着作废：退货单是处置动作，案子记的是「这批料不合格」这个事实。
        # 但得在时间线上留一句，否则质检对着一个已经不存在的退货单做整改。
        case_ids = [
            int(r["id"]) for r in conn.execute(
                "SELECT id FROM cases WHERE source_return_id = ? AND deleted_at IS NULL",
                (return_id,),
            )
        ]
        if record["case_id"] is not None:
            case_ids.append(int(record["case_id"]))
        for case_id in dict.fromkeys(case_ids):
            quality.note_case(
                conn, case_id,
                f"关联退货单 {record['no']} 已作废（{note_reason}），库存与应付已回滚；"
                "本案件照常处理",
                actor=actor,
            )

        conn.execute(
            "UPDATE purchase_returns SET status = 'void', void_reason = ?, voided_by = ?, "
            "voided_at = ?, updated_at = ? WHERE id = ?",
            (note_reason, actor, ts, ts, return_id),
        )
        after_status = _sync_order_status(conn, before_po, ts, actor)
        after = dict(
            conn.execute("SELECT * FROM purchase_returns WHERE id = ?", (return_id,)).fetchone()
        )
        audit.log(conn, actor, "void", "purchase_return", return_id, record, after)

    after["order_status"] = after_status
    after["restored_cents"] = amount_cents
    after["payable"] = payable
    after["stock_moves"] = [m["no"] for m in back_moves]
    after["case_ids"] = list(dict.fromkeys(case_ids))
    return after


def get_order(conn: sqlite3.Connection, order_id: int) -> dict[str, Any] | None:
    """Fetch an active purchase order along with supplier info and lines."""
    row = conn.execute(
        """
        SELECT po.*, p.code AS supplier_code, p.name AS supplier_name
        FROM purchase_orders po
        JOIN partners p ON p.id = po.supplier_id
        WHERE po.id = ? AND po.deleted_at IS NULL
        """,
        (order_id,),
    ).fetchone()
    if row is None:
        return None
    po = dict(row)
    line_rows = conn.execute(
        """
        SELECT pl.*, i.code AS item_code, i.name AS item_name, i.unit AS unit
        FROM purchase_lines pl
        JOIN items i ON i.id = pl.item_id
        WHERE pl.order_id = ? AND pl.deleted_at IS NULL
        ORDER BY pl.id ASC
        """,
        (order_id,),
    ).fetchall()
    lines = []
    total_cents = 0
    for lr in line_rows:
        d = dict(lr)
        d["remaining_qty"] = db.round_qty(max(0.0, d["qty"] - d["received_qty"]))
        # received_qty 已是净收（退掉的扣走了），手上能退的就是它。
        d["returnable_qty"] = db.round_qty(d["received_qty"])
        line_total = db.calc_line_total_cents(d["qty"], d["price_cents"])
        d["line_total_cents"] = line_total
        total_cents += line_total
        lines.append(d)
    # 每行退过几次、单号各是什么：仓库要凭单号找那张纸，财务要对得上冲减。
    returns_by_line: dict[int, list[dict[str, Any]]] = {}
    for rr in conn.execute(
        """
        SELECT rl.po_line_id, pr.id, pr.no, rl.qty, pr.return_date, pr.status
        FROM purchase_return_lines rl
        JOIN purchase_returns pr ON pr.id = rl.return_id
        WHERE pr.order_id = ? AND pr.deleted_at IS NULL AND rl.deleted_at IS NULL
        ORDER BY pr.id ASC
        """,
        (order_id,),
    ).fetchall():
        returns_by_line.setdefault(int(rr["po_line_id"]), []).append(
            {
                "id": int(rr["id"]),
                "no": rr["no"],
                "qty": db.round_qty(rr["qty"]),
                "return_date": rr["return_date"],
                "status": rr["status"],
            }
        )
    for line in lines:
        line["returns"] = returns_by_line.get(int(line["id"]), [])
    po["lines"] = lines
    po["total_cents"] = total_cents
    return po


def _with_case_link(row) -> dict[str, Any]:
    """把 SQL 里的 linked_case_* 落回对外的 case_id / case_no。

    两个方向（退货开案 / 案件开退货）在库里各存一侧，读的时候合成一个
    「这张退货单关联的案件」，界面和打印件只认这一个名字。
    """
    record = dict(row)
    record["case_id"] = record.pop("linked_case_id", None)
    record["case_no"] = record.pop("linked_case_no", None) or ""
    return record


def get_return(conn: sqlite3.Connection, return_id: int) -> dict[str, Any] | None:
    """Fetch one purchase return with supplier info and lines (for printing)."""
    row = conn.execute(
        f"""
        SELECT pr.*, po.no AS order_no, po.status AS order_status,
               p.code AS supplier_code, p.name AS supplier_name,
               u.display_name AS created_by_name,
               {_CASE_OF_RETURN_SQL}
        FROM purchase_returns pr
        JOIN purchase_orders po ON po.id = pr.order_id
        JOIN partners p ON p.id = po.supplier_id
        LEFT JOIN users u ON u.username = pr.created_by
        WHERE pr.id = ? AND pr.deleted_at IS NULL
        """,
        (return_id,),
    ).fetchone()
    if row is None:
        return None
    record = _with_case_link(row)
    line_rows = conn.execute(
        """
        SELECT rl.*, i.code AS item_code, i.name AS item_name, i.unit AS unit,
               w.name AS warehouse_name
        FROM purchase_return_lines rl
        JOIN items i ON i.id = rl.item_id
        JOIN warehouses w ON w.id = rl.warehouse_id
        WHERE rl.return_id = ? AND rl.deleted_at IS NULL
        ORDER BY rl.id ASC
        """,
        (return_id,),
    ).fetchall()
    lines = [dict(lr) for lr in line_rows]
    record["lines"] = lines
    record["qty_total"] = db.round_qty(sum(line["qty"] for line in lines))
    return record


def list_returnable_lines(
    conn: sqlite3.Connection,
    item_id: int | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """手上还能退的采购行，最近的单排在前面。

    只认「净收 > 0」的行：`received_qty` 已经是退掉的扣完剩下的量，
    收满又全退回去的单子不该出现在退货下拉里，否则选了必然报「没有可退数量」。

    用途是「质检判不合格 → 当场开退货单」：让质量员从下拉里挑一行，
    不用先记住物料、再去采购页翻是哪张单、第几行。
    """
    clauses = [
        "pl.deleted_at IS NULL",
        "po.deleted_at IS NULL",
        "pl.received_qty > 0",
        "po.status IN ('partial', 'received')",
    ]
    params: list[Any] = []
    if item_id is not None:
        clauses.append("pl.item_id = ?")
        params.append(item_id)
    params.append(limit)
    rows = conn.execute(
        f"""
        SELECT pl.id AS po_line_id, pl.order_id, pl.item_id, pl.price_cents,
               pl.qty AS ordered_qty, pl.received_qty, pl.returned_qty,
               po.no AS order_no, po.order_date, po.status AS order_status,
               p.id AS supplier_id, p.code AS supplier_code, p.name AS supplier_name,
               i.code AS item_code, i.name AS item_name, i.unit AS unit
        FROM purchase_lines pl
        JOIN purchase_orders po ON po.id = pl.order_id
        JOIN partners p ON p.id = po.supplier_id
        JOIN items i ON i.id = pl.item_id
        WHERE {' AND '.join(clauses)}
        ORDER BY po.order_date DESC, pl.id DESC
        LIMIT ?
        """,
        params,
    ).fetchall()
    results = []
    for row in rows:
        record = dict(row)
        record["returnable_qty"] = db.round_qty(record["received_qty"])
        results.append(record)
    return results


def list_returns(
    conn: sqlite3.Connection,
    order_id: int | None = None,
    limit: int = 20,
    case_id: int | None = None,
) -> list[dict[str, Any]]:
    """List purchase returns, newest first.

    `order_id` 只看这张采购单的；`case_id` 只看这个质量案件开的
    （案件页要列「已经退了哪几张」）。
    """
    clauses = ["pr.deleted_at IS NULL"]
    params: list[Any] = []
    if order_id is not None:
        clauses.append("pr.order_id = ?")
        params.append(order_id)
    if case_id is not None:
        clauses.append("pr.case_id = ?")
        params.append(case_id)
    params.append(limit)
    rows = conn.execute(
        f"""
        SELECT pr.*, po.no AS order_no, p.name AS supplier_name,
               (SELECT COALESCE(SUM(rl.qty), 0) FROM purchase_return_lines rl
                WHERE rl.return_id = pr.id AND rl.deleted_at IS NULL) AS qty_total,
               (SELECT COUNT(*) FROM purchase_return_lines rl
                WHERE rl.return_id = pr.id AND rl.deleted_at IS NULL) AS line_count,
               {_CASE_OF_RETURN_SQL}
        FROM purchase_returns pr
        JOIN purchase_orders po ON po.id = pr.order_id
        JOIN partners p ON p.id = po.supplier_id
        WHERE {' AND '.join(clauses)}
        ORDER BY pr.id DESC
        LIMIT ?
        """,
        params,
    ).fetchall()
    return [_with_case_link(r) for r in rows]


def list_orders(
    conn: sqlite3.Connection,
    status: str | None = None,
) -> list[dict[str, Any]]:
    """List active purchase orders with supplier names and totals."""
    clauses = ["po.deleted_at IS NULL"]
    params: list[Any] = []
    if status:
        clauses.append("po.status = ?")
        params.append(status)

    sql = f"""
        SELECT
            po.*,
            p.code AS supplier_code,
            p.name AS supplier_name
        FROM purchase_orders po
        JOIN partners p ON p.id = po.supplier_id
        WHERE {' AND '.join(clauses)}
        ORDER BY po.id DESC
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
        FROM purchase_lines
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
    """Soft-delete a purchase order with audit snapshot."""
    return db.soft_delete(conn, "purchase_orders", order_id, actor=actor, entity="purchase_order")
