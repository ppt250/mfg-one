"""MES work order management, dispatching, operation routing, and production reporting module."""

from __future__ import annotations

import sqlite3
from decimal import Decimal
from typing import Any

import audit
import db
import inbox
import mdm
import routing
import stock
import workflow

# 用料只在这些状态下能改：还没投产的单改了影响不到任何已发生的事；
# 完工/取消的单，料已经进过车间，改快照只会让账和现场对不上。
MATERIAL_CHANGE_STATUSES = frozenset({"draft", "released", "in_progress"})

ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "draft": frozenset({"released", "cancelled"}),
    "released": frozenset({"in_progress", "cancelled"}),
    "in_progress": frozenset({"completed", "cancelled"}),
    "completed": frozenset(),
    "cancelled": frozenset(),
}


def _clean_assignee(assignee: str | None) -> str | None:
    if assignee is None:
        return None
    val = str(assignee).strip()
    return val if val else None


def _get_ordered_ops(conn: sqlite3.Connection, wo_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT * FROM wo_operations
        WHERE wo_id = ? AND deleted_at IS NULL
        ORDER BY seq ASC, id ASC
        """,
        (wo_id,),
    ).fetchall()
    return db.rows_to_dicts(rows)


def list_operations(conn: sqlite3.Connection, wo_id: int) -> list[dict[str, Any]]:
    """List active operations for a work order ordered by seq ascending."""
    rows = conn.execute(
        """
        SELECT
            op.*,
            wo.qty AS plan_qty,
            p.code AS supplier_code,
            p.name AS supplier_name
        FROM wo_operations op
        JOIN work_orders wo ON wo.id = op.wo_id
        LEFT JOIN partners p ON p.id = op.supplier_id AND p.deleted_at IS NULL
        WHERE op.wo_id = ?
          AND op.deleted_at IS NULL
          AND wo.deleted_at IS NULL
        ORDER BY op.seq ASC, op.id ASC
        """,
        (wo_id,),
    ).fetchall()
    result: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        out_pending = Decimal(str(db.round_qty(d["out_qty"]))) - Decimal(
            str(db.round_qty(d["returned_qty"]))
        )
        d["out_pending_qty"] = db.round_qty(max(Decimal("0"), out_pending))
        result.append(d)
    return result


def create_work_order(
    conn: sqlite3.Connection,
    item_id: int,
    qty: float,
    plan_id: int | None = None,
    assignee: str | None = None,
    actor: str = "system",
) -> dict[str, Any]:
    """Create a draft MES work order (WO+YYYYMMDD+seq) with drawing & routing snapshots."""
    qty_val = db.round_qty(qty)
    if qty_val <= 0:
        raise ValueError("Work order quantity must be positive")
    assignee_val = _clean_assignee(assignee)

    ts = db.now_iso()
    with db.atomic(conn):
        item = mdm.get_item(conn, item_id)
        if item is None:
            raise ValueError(f"Item {item_id} not found")
        if plan_id is not None:
            plan_row = conn.execute(
                "SELECT id FROM prod_plans WHERE id = ? AND deleted_at IS NULL",
                (plan_id,),
            ).fetchone()
            if plan_row is None:
                raise ValueError(f"Production plan {plan_id} not found")

        route = routing.get_routing(conn, item_id)
        drawing_no_snap = str(item.get("drawing_no") or "")
        drawing_ver_snap = str(item.get("drawing_version") or "")
        routing_ver_snap = str(route["version"]) if route is not None else ""
        # BOM 也要锁：工单开工后再改 BOM，在制这批发料上限不该跟着变。
        bom = mdm.get_latest_bom(conn, item_id)
        bom_id_snap = int(bom["id"]) if bom is not None else None
        bom_ver_snap = str(bom["version"]) if bom is not None else ""

        wo_no = db.next_doc_no(conn, "work_orders", "WO")
        cur = conn.execute(
            """
            INSERT INTO work_orders (
                no, plan_id, item_id, qty, done_qty, assignee, status,
                drawing_no_snapshot, drawing_version_snapshot, routing_version,
                bom_id, bom_version, created_at, updated_at
            ) VALUES (?, ?, ?, ?, 0.0, ?, 'draft', ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                wo_no,
                plan_id,
                item_id,
                qty_val,
                assignee_val,
                drawing_no_snap,
                drawing_ver_snap,
                routing_ver_snap,
                bom_id_snap,
                bom_ver_snap,
                ts,
                ts,
            ),
        )
        wo_id = int(cur.lastrowid)

        # 只存 bom_id 不够：有人往旧版 BOM 里继续加行，锁的那版就悄悄变了。
        # 明细整份抄进工单，此后领料上限只认这份快照。
        if bom is not None:
            _copy_bom_lines(conn, wo_id, bom, ts)

        if route is not None:
            for step in route["steps"]:
                conn.execute(
                    """
                    INSERT INTO wo_operations (
                        wo_id, seq, name, step_type, supplier_id, status,
                        done_qty, assignee, started_at, finished_at,
                        out_qty, out_at, returned_qty, returned_at,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 'pending', 0.0, ?, NULL, NULL, 0.0, NULL, 0.0, NULL, ?, ?)
                    """,
                    (
                        wo_id,
                        int(step["seq"]),
                        step["name"],
                        step["step_type"],
                        step["supplier_id"],
                        assignee_val,
                        ts,
                        ts,
                    ),
                )

        wo = dict(conn.execute("SELECT * FROM work_orders WHERE id = ?", (wo_id,)).fetchone())
        audit.log(conn, actor, "create", "work_order", wo_id, None, wo)
    return wo


def create_from_plan(
    conn: sqlite3.Connection,
    plan_id: int,
    assignee: str | None = None,
    actor: str = "system",
) -> dict[str, Any]:
    """Generate a draft MES work order from a production plan row."""
    with db.atomic(conn):
        plan_row = conn.execute(
            "SELECT * FROM prod_plans WHERE id = ? AND deleted_at IS NULL",
            (plan_id,),
        ).fetchone()
        if plan_row is None:
            raise ValueError(f"Production plan {plan_id} not found")
        return create_work_order(
            conn,
            item_id=int(plan_row["item_id"]),
            qty=plan_row["qty"],
            plan_id=plan_id,
            assignee=assignee,
            actor=actor,
        )


def _wo_for_change(conn: sqlite3.Connection, wo_id: int, what: str) -> dict[str, Any]:
    """能改的工单：只认在建的三种状态；完工/取消的单，料和工都已经发生过。"""
    row = conn.execute(
        "SELECT * FROM work_orders WHERE id = ? AND deleted_at IS NULL", (wo_id,)
    ).fetchone()
    if row is None:
        raise ValueError(f"Work order {wo_id} not found")
    wo = dict(row)
    if wo["status"] not in MATERIAL_CHANGE_STATUSES:
        raise ValueError(
            f"工单 {wo['no']} 已经是「{wo['status']}」，{what}不能再改；要改请重开一张"
        )
    return wo


def _wo_for_material_change(conn: sqlite3.Connection, wo_id: int) -> dict[str, Any]:
    return _wo_for_change(conn, wo_id, "用料")


def _copy_bom_lines(
    conn: sqlite3.Connection, wo_id: int, bom: dict[str, Any], ts: str
) -> None:
    """把一版 BOM 的明细整份抄进工单快照。建单和「老单首次改用料」共用。"""
    for line in mdm.get_bom_lines(conn, int(bom["id"])):
        conn.execute(
            """
            INSERT INTO work_order_bom_lines (
                wo_id, component_item_id, qty_per, loss_rate, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                wo_id,
                int(line["component_item_id"]),
                float(line["qty_per"]),
                float(line["loss_rate"]),
                ts,
                ts,
            ),
        )


def _ensure_wo_snapshot(conn: sqlite3.Connection, wo: dict[str, Any], ts: str) -> None:
    """没有自己快照的老单，第一次改用料时先按现行 BOM 整份固化，再改。

    v1.8 之前的工单只存了成品，应领量一直回退查「最新 BOM」。要是这时候直接
    往快照表里插一行改用量，快照就变成「只有这一行」，同一版 BOM 里别的料
    当场从应领清单消失——车间第二天少领一颗螺栓，谁也说不清是谁弄丢的。
    所以先把整份抄下来（并记下锁的是哪一版），改的才是「一整份用料里的那一行」。
    """
    if wo["bom_id"] is not None:
        return  # 锁过 BOM（哪怕是空 BOM），口径已经定了
    has_rows = conn.execute(
        "SELECT 1 FROM work_order_bom_lines WHERE wo_id = ? AND deleted_at IS NULL LIMIT 1",
        (int(wo["id"]),),
    ).fetchone()
    if has_rows is not None:
        return
    bom = mdm.get_latest_bom(conn, int(wo["item_id"]))
    if bom is None:
        return  # 本来就没有 BOM：不设上限，改动照样能落（等于只给这单加料）
    _copy_bom_lines(conn, int(wo["id"]), bom, ts)
    conn.execute(
        "UPDATE work_orders SET bom_id = ?, bom_version = ?, updated_at = ? WHERE id = ?",
        (int(bom["id"]), str(bom["version"]), ts, int(wo["id"])),
    )
    wo["bom_id"] = int(bom["id"])
    wo["bom_version"] = str(bom["version"])


def _active_wo_bom_line(
    conn: sqlite3.Connection, wo_id: int, item_id: int
) -> sqlite3.Row | None:
    return conn.execute(
        """
        SELECT * FROM work_order_bom_lines
        WHERE wo_id = ? AND component_item_id = ? AND deleted_at IS NULL
        ORDER BY id DESC LIMIT 1
        """,
        (wo_id, item_id),
    ).fetchone()


def _wo_allowance_for(wo: dict[str, Any], qty_per: float, loss_rate: float) -> float:
    """按一条用料算这张工单的应领量，口径与 stock.workorder_bom_allowance 一致。"""
    gross = (
        Decimal(str(qty_per))
        * (Decimal("1") + Decimal(str(loss_rate)))
        * Decimal(str(db.round_qty(wo["qty"])))
    )
    return db.round_qty(gross)


def _num(value: float) -> str:
    """数量文案：33.0 印成 33，3.5 保持 3.5（待办标题要能一眼读出来）。"""
    return f"{db.round_qty(value):g}"


def _actor_role(conn: sqlite3.Connection, actor: str) -> str:
    """操作人的角色；查不到（系统/测试账号）就当没有角色，照常通知。"""
    row = conn.execute(
        "SELECT role FROM users WHERE username = ? AND deleted_at IS NULL", (actor,)
    ).fetchone()
    return str(row["role"]) if row is not None else ""


def _material_notice_title(
    wo_no: str,
    item: dict[str, Any],
    action: str,
    old_qty: float,
    new_qty: float,
    old_loss: float,
    new_loss: float,
    allowance: float,
    issued: float,
) -> str:
    """把「这单现在要多少、仓库还该发多少」写成一句能直接照做的话。

    只写「用料已变更」等于没说：仓库还是不知道该发多少。所以标题必须落到
    结论上——还需补领 / 还可领 / 已领满 / 不再领。
    """
    head = f"工单 {wo_no} · {item['code']}"
    if action == "remove":
        return f"{head} 已从用料移除，这单不再领"
    if db.round_qty(new_qty) != db.round_qty(old_qty):
        what = f"用量 {_num(old_qty)}→{_num(new_qty)}/件"
    elif db.round_qty(new_loss) != db.round_qty(old_loss):
        what = f"损耗 {_num(old_loss)}→{_num(new_loss)}"
    else:
        what = f"用量 {_num(new_qty)}/件"
    remaining = db.round_qty(Decimal(str(allowance)) - Decimal(str(issued)))
    if remaining <= 0:
        tail = f"应领 {_num(allowance)}（已领 {_num(issued)}），已领满"
    elif action == "add" or Decimal(str(new_qty)) > Decimal(str(old_qty)):
        tail = f"应领 {_num(allowance)}（已领 {_num(issued)}），还需补领 {_num(remaining)}"
    else:
        tail = f"应领 {_num(allowance)}（已领 {_num(issued)}），还可领 {_num(remaining)}"
    return f"{head} {what}，{tail}"


def _notify_warehouse_material(
    conn: sqlite3.Connection,
    wo: dict[str, Any],
    item: dict[str, Any],
    action: str,
    old_qty: float,
    new_qty: float,
    old_loss: float,
    new_loss: float,
    allowance: float,
    issued: float,
    actor: str,
) -> str:
    """用料一变就告诉仓库「现在该发多少」——不通知，改完等于没改。

    仓库自己改的不派给自己（他刚动过手，不需要人提醒）；同一工单同一物料
    只留一条未结待办，反复调参不该刷出十条互相打架的通知。
    """
    if _actor_role(conn, actor) == "warehouse":
        return ""
    title = _material_notice_title(wo["no"], item, action, old_qty, new_qty,
                                   old_loss, new_loss, allowance, issued)
    workflow.replace_todo(
        conn,
        user_role="warehouse",
        title=title,
        ref_type="work_order",
        ref_id=int(wo["id"]),
        ref_key=f"material:{int(item['id'])}",
        actor=actor,
    )
    return "warehouse"


def _log_material_change(
    conn: sqlite3.Connection,
    wo_id: int,
    item_id: int,
    action: str,
    old_qty: float,
    new_qty: float,
    old_loss: float,
    new_loss: float,
    reason: str,
    actor: str,
    ts: str,
) -> dict[str, Any]:
    cur = conn.execute(
        """
        INSERT INTO work_order_bom_changes (
            wo_id, item_id, action, old_qty_per, new_qty_per, old_loss_rate,
            new_loss_rate, reason, actor, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (wo_id, item_id, action, old_qty, new_qty, old_loss, new_loss,
         reason, actor, ts, ts),
    )
    return dict(
        conn.execute(
            "SELECT * FROM work_order_bom_changes WHERE id = ?", (int(cur.lastrowid),)
        ).fetchone()
    )


def adjust_wo_material(
    conn: sqlite3.Connection,
    wo_id: int,
    item_id: int,
    qty_per: float,
    loss_rate: float | None = None,
    reason: str = "",
    actor: str = "system",
) -> dict[str, Any]:
    """改这张工单某个物料的单件用量（BOM 里没有的物料就追加进来）。

    - 快照是锁定的，所以改的是**这一张工单**，不动 BOM，也不影响别的单；
    - 不能把应领量降到已经领走的量以下：料已经在车间了，降需求只会让账上出现
      「领超」，正确顺序是先退料再降（这里直接拒绝并说清楚）；
    - 每次改动写一条 `work_order_bom_changes`，谁改的、为什么、从多少到多少。
    """
    qty_val = db.round_qty(qty_per)
    if qty_val <= 0:
        raise ValueError("单件用量必须大于零")
    reason_str = str(reason or "").strip()

    with db.atomic(conn):
        wo = _wo_for_material_change(conn, wo_id)
        item = mdm.get_item(conn, item_id)
        if item is None:
            raise ValueError(f"Item {item_id} not found")
        ts = db.now_iso()
        _ensure_wo_snapshot(conn, wo, ts)
        line = _active_wo_bom_line(conn, wo_id, item_id)
        old_qty = db.round_qty(line["qty_per"]) if line is not None else 0.0
        old_loss = db.round_qty(line["loss_rate"]) if line is not None else 0.0
        new_loss = old_loss if loss_rate is None else db.round_qty(loss_rate)
        if new_loss < 0:
            raise ValueError("损耗率不能为负")
        if new_loss >= 1:
            raise ValueError("损耗率要填小于 1 的数（10% 填 0.1）")

        issued = stock.workorder_material_balance(conn, wo_id, item_id)
        allowance = _wo_allowance_for(wo, qty_val, new_loss)
        if Decimal(str(allowance)) < Decimal(str(issued)):
            raise ValueError(
                f"{item['code']} 已领 {issued:g}，改成 {qty_val:g}/件后应领只有 {allowance:g}，"
                f"先把多领的料退回来再降"
            )

        ts = db.now_iso()
        if line is None:
            conn.execute(
                """
                INSERT INTO work_order_bom_lines (
                    wo_id, component_item_id, qty_per, loss_rate, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (wo_id, item_id, qty_val, new_loss, ts, ts),
            )
            action = "add"
        else:
            conn.execute(
                "UPDATE work_order_bom_lines SET qty_per = ?, loss_rate = ?, updated_at = ? "
                "WHERE id = ?",
                (qty_val, new_loss, ts, int(line["id"])),
            )
            action = "update"

        change = _log_material_change(
            conn, wo_id, item_id, action, old_qty, qty_val, old_loss, new_loss,
            reason_str, actor, ts,
        )
        audit.log(
            conn, actor, action, "work_order_material", wo_id,
            {"item_id": item_id, "qty_per": old_qty, "loss_rate": old_loss},
            {"item_id": item_id, "qty_per": qty_val, "loss_rate": new_loss,
             "reason": reason_str},
        )
        change["notified_role"] = _notify_warehouse_material(
            conn, wo, item, action, old_qty, qty_val, old_loss, new_loss,
            allowance, issued, actor,
        )

    change["item_code"] = item["code"]
    change["item_name"] = item["name"]
    change["unit"] = item["unit"]
    return change


def remove_wo_material(
    conn: sqlite3.Connection,
    wo_id: int,
    item_id: int,
    reason: str = "",
    actor: str = "system",
) -> dict[str, Any]:
    """把某个物料从这张工单的用料里拿掉（BOM 有、这单不用了）。

    已经领过料的不能直接拿掉——料在车间，得先退。未领过的才允许移除，
    移除后这张工单再也领不到该物料（应领 0，领料会被 BOM 校验拦住）。
    """
    with db.atomic(conn):
        wo = _wo_for_material_change(conn, wo_id)
        item = mdm.get_item(conn, item_id)
        if item is None:
            raise ValueError(f"Item {item_id} not found")
        ts = db.now_iso()
        _ensure_wo_snapshot(conn, wo, ts)
        line = _active_wo_bom_line(conn, wo_id, item_id)
        if line is None:
            raise ValueError(f"{item['code']} 本来就不在工单 {wo['no']} 的用料里")
        issued = stock.workorder_material_balance(conn, wo_id, item_id)
        if Decimal(str(issued)) > 0:
            raise ValueError(
                f"{item['code']} 已经领了 {issued:g}，不能直接从用料里拿掉；先退料再移除"
            )
        conn.execute(
            "UPDATE work_order_bom_lines SET deleted_at = ?, updated_at = ? WHERE id = ?",
            (ts, ts, int(line["id"])),
        )
        change = _log_material_change(
            conn, wo_id, item_id, "remove",
            db.round_qty(line["qty_per"]), 0.0,
            db.round_qty(line["loss_rate"]), 0.0,
            str(reason or "").strip(), actor, ts,
        )
        audit.log(
            conn, actor, "remove", "work_order_material", wo_id,
            {"item_id": item_id, "qty_per": db.round_qty(line["qty_per"])},
            {"item_id": item_id, "removed": True, "reason": str(reason or "").strip()},
        )
        change["notified_role"] = _notify_warehouse_material(
            conn, wo, item, "remove",
            db.round_qty(line["qty_per"]), 0.0,
            db.round_qty(line["loss_rate"]), 0.0,
            0.0, 0.0, actor,
        )

    change["item_code"] = item["code"]
    change["item_name"] = item["name"]
    change["unit"] = item["unit"]
    return change


def list_wo_material_changes(
    conn: sqlite3.Connection, wo_id: int, limit: int = 20
) -> list[dict[str, Any]]:
    """这张工单的用料变更记录，新的在前。"""
    rows = conn.execute(
        """
        SELECT c.*, i.code AS item_code, i.name AS item_name, i.unit AS unit,
               u.display_name AS actor_name
        FROM work_order_bom_changes c
        JOIN items i ON i.id = c.item_id
        LEFT JOIN users u ON u.username = c.actor
        WHERE c.wo_id = ? AND c.deleted_at IS NULL
        ORDER BY c.id DESC
        LIMIT ?
        """,
        (wo_id, limit),
    ).fetchall()
    return [dict(r) for r in rows]


def list_wo_qty_changes(
    conn: sqlite3.Connection, wo_id: int, limit: int = 20
) -> list[dict[str, Any]]:
    """这张工单的数量变更记录，新的在前。"""
    rows = conn.execute(
        """
        SELECT c.*, u.display_name AS actor_name
        FROM work_order_qty_changes c
        LEFT JOIN users u ON u.username = c.actor
        WHERE c.wo_id = ? AND c.deleted_at IS NULL
        ORDER BY c.id DESC
        LIMIT ?
        """,
        (wo_id, limit),
    ).fetchall()
    return [dict(r) for r in rows]


def _outsource_in_hand(conn: sqlite3.Connection, wo_id: int) -> list[dict[str, Any]]:
    """发出去还没收回来的委外工序：料在供应商手上，数量不能砍到这批以下。"""
    rows = conn.execute(
        """
        SELECT name, out_qty, returned_qty
        FROM wo_operations
        WHERE wo_id = ? AND deleted_at IS NULL AND step_type = 'outsource'
        ORDER BY seq ASC, id ASC
        """,
        (wo_id,),
    ).fetchall()
    pending: list[dict[str, Any]] = []
    for r in rows:
        gap = Decimal(str(db.round_qty(r["out_qty"]))) - Decimal(
            str(db.round_qty(r["returned_qty"]))
        )
        if gap > 0:
            pending.append({"name": r["name"], "pending": db.round_qty(gap)})
    return pending


def _qty_line_check(
    conn: sqlite3.Connection,
    wo_id: int,
    lines: list[dict[str, Any]],
    old_qty: float,
    new_qty: float,
) -> tuple[list[dict[str, Any]], float, float, float]:
    """按新旧数量各算一遍用料应领，找出「降完就不够已领」的料。

    返回（超领明细, 应领合计旧, 应领合计新, 已领合计）。
    """
    ids = sorted({int(line["component_item_id"]) for line in lines})
    codes: dict[int, str] = {}
    if ids:
        rows = conn.execute(
            f"SELECT id, code FROM items WHERE id IN ({','.join('?' * len(ids))})", ids
        ).fetchall()
        codes = {int(r["id"]): str(r["code"]) for r in rows}
    violations: list[dict[str, Any]] = []
    allowance_before = Decimal("0")
    allowance_after = Decimal("0")
    issued_total = Decimal("0")
    for line in lines:
        item_id = int(line["component_item_id"])
        per = Decimal(str(line["qty_per"])) * (
            Decimal("1") + Decimal(str(line["loss_rate"]))
        )
        before = db.round_qty(per * Decimal(str(old_qty)))
        after = db.round_qty(per * Decimal(str(new_qty)))
        issued = Decimal(
            str(stock.workorder_material_balance(conn, wo_id, item_id))
        )
        allowance_before += Decimal(str(before))
        allowance_after += Decimal(str(after))
        issued_total += issued
        if issued > Decimal(str(after)):
            violations.append({
                "item_code": codes.get(item_id, str(item_id)),
                "issued": db.round_qty(issued),
                "allowance": after,
                "gap": db.round_qty(issued - Decimal(str(after))),
            })
    return (
        violations,
        db.round_qty(allowance_before),
        db.round_qty(allowance_after),
        db.round_qty(issued_total),
    )


def _qty_notice_title(
    wo_no: str,
    old_qty: float,
    new_qty: float,
    allowance_before: float,
    allowance_after: float,
    issued_total: float,
) -> str:
    """一句话说清「这单现在做多少件、仓库该发多少料」。"""
    head = f"工单 {wo_no} · 数量 {_num(old_qty)}→{_num(new_qty)}"
    tail = (f"用料应领合计 {_num(allowance_before)}→{_num(allowance_after)}"
            f"（已领 {_num(issued_total)}）")
    remaining = Decimal(str(allowance_after)) - Decimal(str(issued_total))
    if Decimal(str(issued_total)) <= 0:
        tail += "，按新数量备料"
    elif remaining <= 0:
        tail += "，已领满"
    elif Decimal(str(new_qty)) > Decimal(str(old_qty)):
        tail += f"，还需补领 {_num(remaining)}"
    else:
        tail += f"，还可领 {_num(remaining)}"
    return f"{head}，{tail}"


def _notify_warehouse_qty(
    conn: sqlite3.Connection,
    wo: dict[str, Any],
    old_qty: float,
    new_qty: float,
    allowance_before: float,
    allowance_after: float,
    issued_total: float,
    actor: str,
) -> str:
    """数量一变，仓库备料的上限整排跟着动——不通知，改完照样按老数发。

    一条工单只留一条「数量变更」待办：同一张单 100→120→110 反复改，
    仓库该看到的是最后一次的结果，不是三条互相矛盾的数。
    """
    if _actor_role(conn, actor) == "warehouse":
        return ""
    workflow.replace_todo(
        conn,
        user_role="warehouse",
        title=_qty_notice_title(wo["no"], old_qty, new_qty,
                                allowance_before, allowance_after, issued_total),
        ref_type="work_order",
        ref_id=int(wo["id"]),
        ref_key="qty",
        actor=actor,
    )
    return "warehouse"


def _log_qty_change(
    conn: sqlite3.Connection,
    wo_id: int,
    old_qty: float,
    new_qty: float,
    reason: str,
    actor: str,
    ts: str,
) -> dict[str, Any]:
    cur = conn.execute(
        """
        INSERT INTO work_order_qty_changes (
            wo_id, old_qty, new_qty, reason, actor, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (wo_id, old_qty, new_qty, reason, actor, ts, ts),
    )
    return dict(
        conn.execute(
            "SELECT * FROM work_order_qty_changes WHERE id = ?", (int(cur.lastrowid),)
        ).fetchone()
    )


def adjust_wo_qty(
    conn: sqlite3.Connection,
    wo_id: int,
    qty: float,
    reason: str = "",
    actor: str = "system",
) -> dict[str, Any]:
    """改这张工单的数量（计划填错了，不用取消重开）。

    - 只改工单，不动生产计划：计划是「客户要多少」，工单是「这批量做多少」，
      现场调整批量不该把上游单据一起改掉；
    - 应领量是按数量算的，所以降数量会连带降上限：任何一项料已经领超了的，
      直接拒绝并说清差多少——料在车间，账上不能出现「领超」；
    - 已经报完工的、已经发外在外的，数量不能砍到它们以下（东西已经做出来了）；
    - 每次改动写一条 `work_order_qty_changes`，并给仓库派一条新上限的通知。
    """
    new_qty = db.round_qty(qty)
    if new_qty <= 0:
        raise ValueError("工单数量必须大于零")
    reason_str = str(reason or "").strip()

    with db.atomic(conn):
        wo = _wo_for_change(conn, wo_id, "数量")
        old_qty = db.round_qty(wo["qty"])
        if new_qty == old_qty:
            raise ValueError(f"数量还是 {_num(old_qty)}，没有改动")
        done = db.round_qty(wo["done_qty"])
        if Decimal(str(new_qty)) < Decimal(str(done)):
            raise ValueError(
                f"这张单已经报完工 {_num(done)}，数量不能改到 {_num(new_qty)} 以下；"
                f"多做的先冲减报工或按报废处理"
            )
        pending_out = [
            op for op in _outsource_in_hand(conn, wo_id)
            if Decimal(str(op["pending"])) > Decimal(str(new_qty))
        ]
        if pending_out:
            op = pending_out[0]
            raise ValueError(
                f"工序「{op['name']}」还有 {_num(op['pending'])} 件在供应商手上，"
                f"数量不能降到 {_num(new_qty)} 以下；等这批收回再改"
            )

        lines = stock.workorder_bom_snapshot(conn, wo_id) or []
        violations, allowance_before, allowance_after, issued_total = _qty_line_check(
            conn, wo_id, lines, old_qty, new_qty
        )
        if violations:
            first = violations[0]
            extra = (f"（另有 {len(violations) - 1} 项同样超领）"
                     if len(violations) > 1 else "")
            raise ValueError(
                f"{first['item_code']} 已领 {_num(first['issued'])}，改成 "
                f"{_num(new_qty)} 件后应领只有 {_num(first['allowance'])}，"
                f"先把多领的 {_num(first['gap'])} 退回来再降{extra}"
            )

        ts = db.now_iso()
        conn.execute(
            "UPDATE work_orders SET qty = ?, updated_at = ? WHERE id = ?",
            (new_qty, ts, wo_id),
        )
        change = _log_qty_change(conn, wo_id, old_qty, new_qty, reason_str, actor, ts)
        audit.log(
            conn, actor, "adjust_qty", "work_order", wo_id,
            {"qty": old_qty}, {"qty": new_qty, "reason": reason_str},
        )
        after = dict(
            conn.execute("SELECT * FROM work_orders WHERE id = ?", (wo_id,)).fetchone()
        )
        change["notified_role"] = (
            _notify_warehouse_qty(conn, after, old_qty, new_qty, allowance_before,
                                  allowance_after, issued_total, actor)
            if lines else ""
        )

    change["wo_no"] = wo["no"]
    change["old_qty"] = old_qty
    change["new_qty"] = new_qty
    change["allowance_before"] = allowance_before
    change["allowance_after"] = allowance_after
    change["issued_total"] = issued_total
    return change


def _emit_completion_notices(
    conn: sqlite3.Connection,
    wo: dict[str, Any],
    actor: str,
) -> None:
    """Emit production todo / inbox message and warehouse receipt todo on work order completion."""
    wo_id = int(wo["id"])
    workflow.create_todo(
        conn,
        user_role="production",
        title=f"工单完工确认: {wo['no']}",
        ref_type="work_order",
        ref_id=wo_id,
        actor=actor,
    )
    workflow.create_todo(
        conn,
        user_role="warehouse",
        title=f"完工待入库: {wo['no']}（成品 {wo['done_qty']}）",
        ref_type="work_order",
        ref_id=wo_id,
        actor=actor,
    )
    inbox.send(
        conn,
        to_role="production",
        title=f"工单已完工: {wo['no']}",
        body=f"工单 {wo['no']} 已报满完工（完工数 {wo['done_qty']}/{wo['qty']}，操作人: {actor}）",
        ref_type="work_order",
        ref_id=wo_id,
        actor=actor,
    )


def transition(
    conn: sqlite3.Connection,
    wo_id: int,
    to_status: str,
    assignee: str | None = None,
    actor: str = "system",
) -> dict[str, Any]:
    """Transition work order status along draft -> released -> in_progress -> completed/cancelled.

    'completed' is only permitted when done_qty == qty (raises ValueError otherwise),
    and all snapshotted operations (if any) are in 'done' status.
    Every status change emits a todo or inbox notification in the same transaction:
      - released    -> todo for 'production' (optionally sets assignee)
      - in_progress -> todo for 'production'
      - completed   -> todo + inbox message for 'production'
      - cancelled   -> inbox message for 'production' (and 'production' if linked to a plan)
    """
    with db.atomic(conn):
        row = conn.execute(
            "SELECT * FROM work_orders WHERE id = ? AND deleted_at IS NULL",
            (wo_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"Work order {wo_id} not found")
        before = dict(row)
        cur_status = before["status"]
        if to_status not in ALLOWED_TRANSITIONS.get(cur_status, frozenset()):
            raise ValueError(
                f"Invalid work order transition: {cur_status} -> {to_status}"
            )
        if to_status == "completed":
            target_qty = Decimal(str(db.round_qty(before["qty"])))
            cur_done = Decimal(str(db.round_qty(before["done_qty"])))
            if cur_done != target_qty:
                raise ValueError(
                    f"Cannot complete work order {before['no']} before done_qty equals qty "
                    f"(done={cur_done}, qty={target_qty})"
                )
            unfinished_op = conn.execute(
                """
                SELECT id FROM wo_operations
                WHERE wo_id = ? AND deleted_at IS NULL AND status != 'done'
                LIMIT 1
                """,
                (wo_id,),
            ).fetchone()
            if unfinished_op is not None:
                raise ValueError(
                    f"Cannot complete work order {before['no']} while operations are unfinished"
                )

        new_assignee = before["assignee"]
        if assignee is not None:
            new_assignee = _clean_assignee(assignee)

        ts = db.now_iso()
        conn.execute(
            """
            UPDATE work_orders
            SET status = ?, assignee = ?, updated_at = ?
            WHERE id = ?
            """,
            (to_status, new_assignee, ts, wo_id),
        )
        after = dict(conn.execute("SELECT * FROM work_orders WHERE id = ?", (wo_id,)).fetchone())
        audit.log(conn, actor, "transition", "work_order", wo_id, before, after)

        if to_status == "released":
            who = f"（负责人: {after['assignee']}）" if after["assignee"] else ""
            workflow.create_todo(
                conn,
                user_role="production",
                title=f"工单待开工: {after['no']}{who}",
                ref_type="work_order",
                ref_id=wo_id,
                actor=actor,
            )
        elif to_status == "in_progress":
            workflow.create_todo(
                conn,
                user_role="production",
                title=f"工单生产报工: {after['no']}",
                ref_type="work_order",
                ref_id=wo_id,
                actor=actor,
            )
        elif to_status == "completed":
            _emit_completion_notices(conn, after, actor)
        elif to_status == "cancelled":
            inbox.send(
                conn,
                to_role="production",
                title=f"工单已取消: {after['no']}",
                body=f"工单 {after['no']} 已由 {actor} 从 {cur_status} 状态取消",
                ref_type="work_order",
                ref_id=wo_id,
                actor=actor,
            )
            if after["plan_id"] is not None:
                inbox.send(
                    conn,
                    to_role="production",
                    title=f"计划关联工单已取消: {after['no']}",
                    body=f"工单 {after['no']} 已由 {actor} 取消",
                    ref_type="work_order",
                    ref_id=wo_id,
                    actor=actor,
                )
    return after


def release_work_order(
    conn: sqlite3.Connection,
    wo_id: int,
    assignee: str | None = None,
    actor: str = "system",
) -> dict[str, Any]:
    """Dispatch (assign and release) a draft work order."""
    return transition(conn, wo_id, "released", assignee=assignee, actor=actor)


def _sync_last_op_progress(
    conn: sqlite3.Connection,
    wo: dict[str, Any],
    delta_qty: float,
    new_done_dec: Decimal,
    wo_qty_dec: Decimal,
    note: str,
    actor: str,
    ts: str,
) -> None:
    """Sync work order done_qty from its final operation and auto-complete when full."""
    wo_id = int(wo["id"])
    new_done = db.round_qty(new_done_dec)
    rep_date = db.today_iso()

    conn.execute(
        """
        INSERT INTO work_order_reports (
            work_order_id, qty, hours, reported_date, actor, note,
            created_at, updated_at
        ) VALUES (?, ?, 0.0, ?, ?, ?, ?, ?)
        """,
        (wo_id, delta_qty, rep_date, str(actor or "system"), note, ts, ts),
    )
    conn.execute(
        "UPDATE work_orders SET done_qty = ?, updated_at = ? WHERE id = ?",
        (new_done, ts, wo_id),
    )
    if new_done_dec == wo_qty_dec:
        transition(conn, wo_id, "completed", actor=actor)


def _load_in_progress_wo_and_op(
    conn: sqlite3.Connection,
    wo_id: int,
    op_id: int,
) -> tuple[dict[str, Any], list[dict[str, Any]], int, dict[str, Any]]:
    wo_row = conn.execute(
        "SELECT * FROM work_orders WHERE id = ? AND deleted_at IS NULL",
        (wo_id,),
    ).fetchone()
    if wo_row is None:
        raise ValueError(f"Work order {wo_id} not found")
    wo = dict(wo_row)
    if wo["status"] != "in_progress":
        raise ValueError(
            f"Only in_progress work orders can accept operation updates (got '{wo['status']}')"
        )
    ops = _get_ordered_ops(conn, wo_id)
    for idx, op in enumerate(ops):
        if int(op["id"]) == op_id:
            return wo, ops, idx, op
    raise ValueError(f"Operation {op_id} not found for work order {wo_id}")


def report_operation(
    conn: sqlite3.Connection,
    wo_id: int,
    op_id: int,
    qty: float,
    actor: str = "system",
) -> dict[str, Any]:
    """Report completed quantity against an internal operation on an in_progress work order.

    - Only 'internal' operations are allowed ('outsource' raises ValueError).
    - Sequential cap: reportable <= prev_op.done_qty (or wo.qty for first op) - op.done_qty.
    - First report moves op to in_progress + started_at; full qty moves op to done + finished_at.
    - Work order done_qty mirrors the last operation's done_qty; full last op completes the WO
      via transition(..., 'completed').
    """
    rep_qty = db.round_qty(qty)
    if rep_qty <= 0:
        raise ValueError("Report quantity must be positive")

    ts = db.now_iso()
    with db.atomic(conn):
        wo, ops, idx, before_op = _load_in_progress_wo_and_op(conn, wo_id, op_id)
        if before_op["step_type"] != "internal":
            raise ValueError(
                f"Operation {op_id} ({before_op['name']}) is outsource; "
                "use send_outsource / receive_outsource instead"
            )

        wo_qty_dec = Decimal(str(db.round_qty(wo["qty"])))
        prev_done_dec = (
            wo_qty_dec
            if idx == 0
            else Decimal(str(db.round_qty(ops[idx - 1]["done_qty"])))
        )
        cur_done_dec = Decimal(str(db.round_qty(before_op["done_qty"])))
        max_reportable = prev_done_dec - cur_done_dec
        rep_dec = Decimal(str(rep_qty))
        if rep_dec > max_reportable:
            raise ValueError(
                f"Over-report rejected for operation '{before_op['name']}': "
                f"upstream_done={prev_done_dec}, op_done={cur_done_dec}, "
                f"max_reportable={max_reportable}, attempt={rep_dec}"
            )

        new_done_dec = cur_done_dec + rep_dec
        new_done = db.round_qty(new_done_dec)
        started_at = before_op["started_at"] or ts
        if new_done_dec >= wo_qty_dec:
            new_status = "done"
            finished_at = before_op["finished_at"] or ts
        else:
            new_status = "in_progress"
            finished_at = before_op["finished_at"]
        op_assignee = before_op["assignee"] or str(actor or "system")

        conn.execute(
            """
            UPDATE wo_operations
            SET done_qty = ?, status = ?, assignee = ?, started_at = ?, finished_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (new_done, new_status, op_assignee, started_at, finished_at, ts, op_id),
        )
        after_op = dict(
            conn.execute("SELECT * FROM wo_operations WHERE id = ?", (op_id,)).fetchone()
        )
        audit.log(conn, actor, "report_operation", "wo_operation", op_id, before_op, after_op)

        if idx == len(ops) - 1:
            _sync_last_op_progress(
                conn,
                wo,
                delta_qty=rep_qty,
                new_done_dec=new_done_dec,
                wo_qty_dec=wo_qty_dec,
                note=f"工序报工: {before_op['name']}",
                actor=actor,
                ts=ts,
            )
    return after_op


def send_outsource(
    conn: sqlite3.Connection,
    wo_id: int,
    op_id: int,
    qty: float,
    actor: str = "system",
) -> dict[str, Any]:
    """Record quantity sent out to the snapshotted supplier for an outsource operation."""
    send_qty = db.round_qty(qty)
    if send_qty <= 0:
        raise ValueError("Outsource send quantity must be positive")

    ts = db.now_iso()
    with db.atomic(conn):
        wo, ops, idx, before_op = _load_in_progress_wo_and_op(conn, wo_id, op_id)
        if before_op["step_type"] != "outsource":
            raise ValueError(
                f"Operation {op_id} ({before_op['name']}) is internal; use report_operation instead"
            )
        if before_op["supplier_id"] is None:
            raise ValueError(f"Outsource operation {op_id} has no snapshotted supplier")

        wo_qty_dec = Decimal(str(db.round_qty(wo["qty"])))
        prev_done_dec = (
            wo_qty_dec
            if idx == 0
            else Decimal(str(db.round_qty(ops[idx - 1]["done_qty"])))
        )
        cur_out_dec = Decimal(str(db.round_qty(before_op["out_qty"])))
        max_sendable = prev_done_dec - cur_out_dec
        send_dec = Decimal(str(send_qty))
        if send_dec > max_sendable:
            raise ValueError(
                f"Over-send rejected for outsource operation '{before_op['name']}': "
                f"upstream_done={prev_done_dec}, out_qty={cur_out_dec}, "
                f"max_sendable={max_sendable}, attempt={send_dec}"
            )

        new_out = db.round_qty(cur_out_dec + send_dec)
        started_at = before_op["started_at"] or ts
        op_assignee = before_op["assignee"] or str(actor or "system")

        conn.execute(
            """
            UPDATE wo_operations
            SET out_qty = ?, out_at = ?, status = 'in_progress', assignee = ?,
                started_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (new_out, ts, op_assignee, started_at, ts, op_id),
        )
        after_op = dict(
            conn.execute("SELECT * FROM wo_operations WHERE id = ?", (op_id,)).fetchone()
        )
        audit.log(conn, actor, "send_outsource", "wo_operation", op_id, before_op, after_op)
    return after_op


def receive_outsource(
    conn: sqlite3.Connection,
    wo_id: int,
    op_id: int,
    qty: float,
    actor: str = "system",
) -> dict[str, Any]:
    """Record quantity returned from the snapshotted supplier for an outsource operation."""
    recv_qty = db.round_qty(qty)
    if recv_qty <= 0:
        raise ValueError("Outsource receive quantity must be positive")

    ts = db.now_iso()
    with db.atomic(conn):
        wo, ops, idx, before_op = _load_in_progress_wo_and_op(conn, wo_id, op_id)
        if before_op["step_type"] != "outsource":
            raise ValueError(
                f"Operation {op_id} ({before_op['name']}) is internal; use report_operation instead"
            )
        if before_op["supplier_id"] is None:
            raise ValueError(f"Outsource operation {op_id} has no snapshotted supplier")

        wo_qty_dec = Decimal(str(db.round_qty(wo["qty"])))
        cur_out_dec = Decimal(str(db.round_qty(before_op["out_qty"])))
        cur_ret_dec = Decimal(str(db.round_qty(before_op["returned_qty"])))
        max_receivable = cur_out_dec - cur_ret_dec
        recv_dec = Decimal(str(recv_qty))
        if recv_dec > max_receivable:
            raise ValueError(
                f"Over-receive rejected for outsource operation '{before_op['name']}': "
                f"out_qty={cur_out_dec}, returned_qty={cur_ret_dec}, "
                f"max_receivable={max_receivable}, attempt={recv_dec}"
            )

        new_ret_dec = cur_ret_dec + recv_dec
        new_ret = db.round_qty(new_ret_dec)
        started_at = before_op["started_at"] or ts
        if new_ret_dec >= wo_qty_dec:
            new_status = "done"
            finished_at = before_op["finished_at"] or ts
        else:
            new_status = "in_progress"
            finished_at = before_op["finished_at"]
        op_assignee = before_op["assignee"] or str(actor or "system")

        conn.execute(
            """
            UPDATE wo_operations
            SET returned_qty = ?, returned_at = ?, done_qty = ?, status = ?,
                assignee = ?, started_at = ?, finished_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (new_ret, ts, new_ret, new_status, op_assignee, started_at, finished_at, ts, op_id),
        )
        after_op = dict(
            conn.execute("SELECT * FROM wo_operations WHERE id = ?", (op_id,)).fetchone()
        )
        audit.log(conn, actor, "receive_outsource", "wo_operation", op_id, before_op, after_op)

        if idx == len(ops) - 1:
            _sync_last_op_progress(
                conn,
                wo,
                delta_qty=recv_qty,
                new_done_dec=new_ret_dec,
                wo_qty_dec=wo_qty_dec,
                note=f"委外收回: {before_op['name']}",
                actor=actor,
                ts=ts,
            )
    return after_op


def report(
    conn: sqlite3.Connection,
    wo_id: int,
    qty: float,
    hours: float = 0.0,
    note: str = "",
    actor: str = "system",
) -> dict[str, Any]:
    """Report completed quantity and labor hours against an in_progress work order.

    - Work orders with snapshotted operations reject work-order-level report() and require
      operation-level reporting (report_operation / outsource actions).
    - Only 'in_progress' work orders accept reports.
    - Cumulative done_qty cannot exceed planned qty (raises ValueError on over-report).
    - Automatically transitions to 'completed' and notifies 'production' when done_qty reaches qty.
    """
    rep_qty = db.round_qty(qty)
    if rep_qty <= 0:
        raise ValueError("Report quantity must be positive")
    rep_hours = db.round_qty(hours)
    if rep_hours < 0:
        raise ValueError("Report hours cannot be negative")

    with db.atomic(conn):
        row = conn.execute(
            "SELECT * FROM work_orders WHERE id = ? AND deleted_at IS NULL",
            (wo_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"Work order {wo_id} not found")
        before = dict(row)
        has_ops = conn.execute(
            "SELECT 1 FROM wo_operations WHERE wo_id = ? AND deleted_at IS NULL LIMIT 1",
            (wo_id,),
        ).fetchone()
        if has_ops is not None:
            raise ValueError(
                f"Work order {before['no']} has routing operations; "
                "please report progress per operation"
            )
        if before["status"] != "in_progress":
            raise ValueError(
                f"Only in_progress work orders can accept reports (got '{before['status']}')"
            )

        target_qty = Decimal(str(db.round_qty(before["qty"])))
        cur_done = Decimal(str(db.round_qty(before["done_qty"])))
        new_done_dec = cur_done + Decimal(str(rep_qty))
        if new_done_dec > target_qty:
            raise ValueError(
                f"Over-report rejected for work order {before['no']}: "
                f"qty={target_qty}, done={cur_done}, attempt={rep_qty}"
            )

        new_done = db.round_qty(new_done_dec)
        new_status = "completed" if new_done_dec >= target_qty else "in_progress"
        ts = db.now_iso()
        rep_date = db.today_iso()

        cur = conn.execute(
            """
            INSERT INTO work_order_reports (
                work_order_id, qty, hours, reported_date, actor, note,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (wo_id, rep_qty, rep_hours, rep_date, str(actor or "system"), str(note or ""), ts, ts),
        )
        report_id = int(cur.lastrowid)

        conn.execute(
            """
            UPDATE work_orders
            SET done_qty = ?, status = ?, updated_at = ?
            WHERE id = ?
            """,
            (new_done, new_status, ts, wo_id),
        )
        after = dict(conn.execute("SELECT * FROM work_orders WHERE id = ?", (wo_id,)).fetchone())
        audit.log(conn, actor, "report", "work_order", wo_id, before, after)

        if new_status == "completed":
            _emit_completion_notices(conn, after, actor)

        after["report_id"] = report_id
        after["reported_qty"] = rep_qty
        after["reported_hours"] = rep_hours
    return after


def get_work_order(conn: sqlite3.Connection, wo_id: int) -> dict[str, Any] | None:
    """Fetch an active work order with item/plan info, drawing snapshots, operations, and reports."""
    row = conn.execute(
        """
        SELECT
            wo.*,
            i.code AS item_code,
            i.name AS item_name,
            i.unit AS unit,
            pp.no AS plan_no
        FROM work_orders wo
        JOIN items i ON i.id = wo.item_id
        LEFT JOIN prod_plans pp ON pp.id = wo.plan_id
        WHERE wo.id = ? AND wo.deleted_at IS NULL
        """,
        (wo_id,),
    ).fetchone()
    if row is None:
        return None
    wo = dict(row)
    wo["remaining_qty"] = db.round_qty(max(0.0, wo["qty"] - wo["done_qty"]))
    ops = list_operations(conn, wo_id)
    wo["operations"] = ops
    wo["ops_total"] = len(ops)
    wo["ops_done"] = sum(1 for op in ops if op["status"] == "done")
    wo["reports"] = list_reports(conn, work_order_id=wo_id)
    return wo


def list_work_orders(
    conn: sqlite3.Connection,
    status: str | None = None,
    plan_id: int | None = None,
) -> list[dict[str, Any]]:
    """List active work orders newest first with operation progress counts and snapshots."""
    clauses = ["wo.deleted_at IS NULL"]
    params: list[Any] = []
    if status:
        clauses.append("wo.status = ?")
        params.append(status)
    if plan_id is not None:
        clauses.append("wo.plan_id = ?")
        params.append(plan_id)

    sql = f"""
        SELECT
            wo.*,
            i.code AS item_code,
            i.name AS item_name,
            i.unit AS unit,
            pp.no AS plan_no,
            COALESCE(op_agg.ops_total, 0) AS ops_total,
            COALESCE(op_agg.ops_done, 0) AS ops_done
        FROM work_orders wo
        JOIN items i ON i.id = wo.item_id
        LEFT JOIN prod_plans pp ON pp.id = wo.plan_id
        LEFT JOIN (
            SELECT
                wo_id,
                COUNT(*) AS ops_total,
                SUM(CASE WHEN status = 'done' THEN 1 ELSE 0 END) AS ops_done
            FROM wo_operations
            WHERE deleted_at IS NULL
            GROUP BY wo_id
        ) op_agg ON op_agg.wo_id = wo.id
        WHERE {' AND '.join(clauses)}
        ORDER BY wo.id DESC
    """
    rows = conn.execute(sql, params).fetchall()
    result = []
    for r in rows:
        d = dict(r)
        d["remaining_qty"] = db.round_qty(max(0.0, d["qty"] - d["done_qty"]))
        d["ops_total"] = int(d["ops_total"])
        d["ops_done"] = int(d["ops_done"])
        result.append(d)
    return result


def list_reports(
    conn: sqlite3.Connection,
    work_order_id: int | None = None,
    reported_date: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """List work order production report records newest first."""
    clauses = ["r.deleted_at IS NULL"]
    params: list[Any] = []
    if work_order_id is not None:
        clauses.append("r.work_order_id = ?")
        params.append(work_order_id)
    if reported_date:
        clauses.append("r.reported_date = ?")
        params.append(str(reported_date).strip())

    sql = f"""
        SELECT
            r.*,
            wo.no AS work_order_no,
            i.code AS item_code,
            i.name AS item_name
        FROM work_order_reports r
        JOIN work_orders wo ON wo.id = r.work_order_id
        JOIN items i ON i.id = wo.item_id
        WHERE {' AND '.join(clauses)}
        ORDER BY r.id DESC
        LIMIT ?
    """
    params.append(int(limit))
    rows = conn.execute(sql, params).fetchall()
    return db.rows_to_dicts(rows)


def today_reported_qty(conn: sqlite3.Connection, date: str | None = None) -> float:
    """Return total reported production quantity for the given local date (defaults to today)."""
    target_date = str(date or db.today_iso()).strip()
    row = conn.execute(
        """
        SELECT COALESCE(SUM(r.qty), 0.0) AS total
        FROM work_order_reports r
        JOIN work_orders wo ON wo.id = r.work_order_id
        WHERE r.reported_date = ?
          AND r.deleted_at IS NULL
          AND wo.deleted_at IS NULL
        """,
        (target_date,),
    ).fetchone()
    return db.round_qty(row["total"]) if row is not None else 0.0


def delete_work_order(
    conn: sqlite3.Connection,
    wo_id: int,
    actor: str = "system",
) -> dict[str, Any]:
    """Soft-delete a work order with audit snapshot."""
    return db.soft_delete(conn, "work_orders", wo_id, actor=actor, entity="work_order")
