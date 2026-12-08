"""Master Data Management (MDM): items, BOMs, partners, warehouses."""

from __future__ import annotations

import math
import sqlite3
from typing import Any

import audit
import db
import inbox
import workflow

ITEM_KINDS = frozenset({"raw", "semi", "finished"})
PARTNER_KINDS = frozenset({"customer", "supplier", "both"})
# BOM 生命周期：草稿不进库（界面直接建 pending），active 是唯一可发料的版本。
# superseded = 被新版顶替的历史版本，留着给人查「当时按什么做的」。
BOM_STATUSES = frozenset({"active", "pending", "rejected", "superseded"})
_UPDATABLE_ITEM_FIELDS = frozenset({
    "name", "spec", "material", "unit", "kind", "drawing_no", "drawing_version", "status",
    "safety_stock", "cost_cents",
})


def _validate_safety_stock(value: int) -> int:
    """Validate non-negative integer safety stock threshold."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("safety_stock must be a non-negative integer")
    if value < 0:
        raise ValueError("safety_stock cannot be negative")
    return value


def _validate_cost_cents(value: int) -> int:
    """Validate non-negative integer standard unit cost (in cents)."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("cost_cents must be a non-negative integer")
    if value < 0:
        raise ValueError("cost_cents cannot be negative")
    return value


# --- Items ---

def create_item(
    conn: sqlite3.Connection,
    code: str,
    name: str,
    spec: str = "",
    material: str = "",
    unit: str = "pcs",
    kind: str = "raw",
    drawing_no: str = "",
    status: str = "active",
    safety_stock: int = 0,
    actor: str = "system",
    drawing_version: str = "",
    cost_cents: int = 0,
) -> dict[str, Any]:
    """Create a master item record."""
    code = str(code).strip()
    name = str(name).strip()
    if not code:
        raise ValueError("Item code is required")
    if not name:
        raise ValueError("Item name is required")
    if kind not in ITEM_KINDS:
        raise ValueError(f"Invalid item kind: {kind}")
    safety_val = _validate_safety_stock(safety_stock)
    cost_val = _validate_cost_cents(cost_cents)
    drawing_ver = str(drawing_version or "").strip()

    ts = db.now_iso()
    try:
        with db.atomic(conn):
            cur = conn.execute(
                """
                INSERT INTO items (
                    code, name, spec, material, unit, kind, drawing_no, drawing_version,
                    status, safety_stock, cost_cents, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    code,
                    name,
                    str(spec or ""),
                    str(material or ""),
                    str(unit or "pcs"),
                    kind,
                    str(drawing_no or ""),
                    drawing_ver,
                    str(status or "active"),
                    safety_val,
                    cost_val,
                    ts,
                    ts,
                ),
            )
            item_id = int(cur.lastrowid)
            item = dict(conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone())
            audit.log(conn, actor, "create", "item", item_id, None, item)
    except sqlite3.IntegrityError as exc:
        raise ValueError(f"Duplicate item code: {code}") from exc
    return item


def get_item(conn: sqlite3.Connection, item_id: int) -> dict[str, Any] | None:
    """Fetch an active item by ID."""
    row = conn.execute(
        "SELECT * FROM items WHERE id = ? AND deleted_at IS NULL",
        (item_id,),
    ).fetchone()
    return db.row_to_dict(row)


def get_item_by_code(conn: sqlite3.Connection, code: str) -> dict[str, Any] | None:
    """Fetch an active item by unique code."""
    row = conn.execute(
        "SELECT * FROM items WHERE code = ? AND deleted_at IS NULL",
        (str(code).strip(),),
    ).fetchone()
    return db.row_to_dict(row)


def list_items(
    conn: sqlite3.Connection,
    kind: str | None = None,
    keyword: str | None = None,
    status: str | None = None,
) -> list[dict[str, Any]]:
    """List active items with optional kind, status, or keyword filters."""
    clauses = ["deleted_at IS NULL"]
    params: list[Any] = []
    if kind:
        clauses.append("kind = ?")
        params.append(kind)
    if status:
        clauses.append("status = ?")
        params.append(status)
    if keyword:
        kw = f"%{keyword.strip()}%"
        clauses.append("(code LIKE ? OR name LIKE ? OR spec LIKE ? OR drawing_no LIKE ?)")
        params.extend([kw, kw, kw, kw])

    sql = f"SELECT * FROM items WHERE {' AND '.join(clauses)} ORDER BY id ASC"
    rows = conn.execute(sql, params).fetchall()
    return db.rows_to_dicts(rows)


def update_item(
    conn: sqlite3.Connection,
    item_id: int,
    actor: str = "system",
    **fields: Any,
) -> dict[str, Any]:
    """Update allowed fields on an active item and record audit diff."""
    updates = {k: v for k, v in fields.items() if k in _UPDATABLE_ITEM_FIELDS}
    if not updates:
        raise ValueError("No valid fields provided for update")
    if "kind" in updates and updates["kind"] not in ITEM_KINDS:
        raise ValueError(f"Invalid item kind: {updates['kind']}")
    if "name" in updates and not str(updates["name"]).strip():
        raise ValueError("Item name cannot be empty")
    if "safety_stock" in updates:
        updates["safety_stock"] = _validate_safety_stock(updates["safety_stock"])
    if "drawing_version" in updates:
        updates["drawing_version"] = str(updates["drawing_version"] or "").strip()
    if "cost_cents" in updates:
        updates["cost_cents"] = _validate_cost_cents(updates["cost_cents"])

    with db.atomic(conn):
        row = conn.execute(
            "SELECT * FROM items WHERE id = ? AND deleted_at IS NULL",
            (item_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"Item {item_id} not found")
        before = dict(row)
        ts = db.now_iso()
        set_clauses = [f"{k} = ?" for k in updates]
        set_clauses.append("updated_at = ?")
        values = list(updates.values()) + [ts, item_id]
        conn.execute(f"UPDATE items SET {', '.join(set_clauses)} WHERE id = ?", values)
        after = dict(conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone())
        audit.log(conn, actor, "update", "item", item_id, before, after)
    return after


def delete_item(
    conn: sqlite3.Connection,
    item_id: int,
    actor: str = "system",
) -> dict[str, Any]:
    """Soft-delete an item with pre-delete audit snapshot."""
    return db.soft_delete(conn, "items", item_id, actor=actor, entity="item")


# --- BOMs ---

def create_bom(
    conn: sqlite3.Connection,
    item_id: int,
    version: str = "v1",
    actor: str = "system",
    *,
    status: str = "active",
    note: str = "",
    lines: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Create a BOM header for a parent item.

    ``status`` 默认 active：导入、种子、测试都该直接生效。界面上走
    ``propose_bom()``，建出来的是 pending，要审批才生效。
    """
    version = str(version or "v1").strip() or "v1"
    if status not in BOM_STATUSES:
        raise ValueError(f"Invalid BOM status: {status}")

    ts = db.now_iso()
    with db.atomic(conn):
        if get_item(conn, item_id) is None:
            raise ValueError(f"Parent item {item_id} not found")
        cur = conn.execute(
            """
            INSERT INTO boms (
                item_id, version, status, note, submitted_by, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (item_id, version, status, str(note or ""), actor if status != "active" else "", ts, ts),
        )
        bom_id = int(cur.lastrowid)
        for line in lines or ():
            _insert_bom_line(conn, bom_id, line, actor)
        bom = dict(conn.execute("SELECT * FROM boms WHERE id = ?", (bom_id,)).fetchone())
        audit.log(conn, actor, "create", "bom", bom_id, None, bom)
    return bom


def get_bom(conn: sqlite3.Connection, bom_id: int) -> dict[str, Any] | None:
    """Fetch an active BOM header by ID."""
    row = conn.execute(
        "SELECT * FROM boms WHERE id = ? AND deleted_at IS NULL",
        (bom_id,),
    ).fetchone()
    return db.row_to_dict(row)


def get_latest_bom(conn: sqlite3.Connection, item_id: int) -> dict[str, Any] | None:
    """Fetch the latest *active* BOM for a parent item.

    只认 active：待审版本进了这张表也不能发料，否则审批就成了一道摆设。
    """
    row = conn.execute(
        "SELECT * FROM boms WHERE item_id = ? AND status = 'active' AND deleted_at IS NULL"
        " ORDER BY id DESC LIMIT 1",
        (item_id,),
    ).fetchone()
    return db.row_to_dict(row)


def list_bom_versions(conn: sqlite3.Connection, item_id: int) -> list[dict[str, Any]]:
    """All live BOM versions of an item, newest first, with their line counts."""
    rows = conn.execute(
        """
        SELECT b.*,
               (SELECT COUNT(*) FROM bom_lines bl
                 WHERE bl.bom_id = b.id AND bl.deleted_at IS NULL) AS line_count
        FROM boms b
        WHERE b.item_id = ? AND b.deleted_at IS NULL
        ORDER BY b.id DESC
        """,
        (item_id,),
    ).fetchall()
    return db.rows_to_dicts(rows)


def get_pending_bom(conn: sqlite3.Connection, item_id: int) -> dict[str, Any] | None:
    """The version waiting for approval, if any."""
    row = conn.execute(
        "SELECT * FROM boms WHERE item_id = ? AND status = 'pending' AND deleted_at IS NULL"
        " ORDER BY id DESC LIMIT 1",
        (item_id,),
    ).fetchone()
    return db.row_to_dict(row)


def _insert_bom_line(
    conn: sqlite3.Connection,
    bom_id: int,
    line: dict[str, Any],
    actor: str,
) -> dict[str, Any]:
    component_item_id = int(line["component_item_id"])
    qty_val = db.round_qty(line["qty_per"])
    if qty_val <= 0:
        raise ValueError("用量必须大于 0")
    loss_raw = line.get("loss_rate", 0.0) or 0.0
    loss_val = float(loss_raw)
    if not math.isfinite(loss_val) or loss_val < 0:
        raise ValueError("损耗率必须是不小于 0 的数字")
    if get_item(conn, component_item_id) is None:
        raise ValueError(f"Component item {component_item_id} not found")

    ts = db.now_iso()
    cur = conn.execute(
        """
        INSERT INTO bom_lines (
            bom_id, component_item_id, qty_per, loss_rate, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (bom_id, component_item_id, qty_val, loss_val, ts, ts),
    )
    line_id = int(cur.lastrowid)
    row = dict(conn.execute("SELECT * FROM bom_lines WHERE id = ?", (line_id,)).fetchone())
    audit.log(conn, actor, "create", "bom_line", line_id, None, row)
    return row


def propose_bom(
    conn: sqlite3.Connection,
    item_id: int,
    version: str,
    lines: list[dict[str, Any]],
    note: str,
    actor: str = "system",
) -> dict[str, Any]:
    """提交一版待审 BOM，并给经理派一条待办。

    一次提交 = 一整版，不是逐行改：BOM 是成套的东西，改一个件常常连带几行，
    逐行审批会把待办刷屏，也审不出「这一版到底改成什么样」。
    """
    version = str(version or "").strip()
    note = str(note or "").strip()
    if not version:
        raise ValueError("请填写版本号")
    if not note:
        raise ValueError("请填写变更说明（审的人要知道为什么改）")
    if not lines:
        raise ValueError("BOM 至少要有一行物料")

    seen: set[int] = set()
    for line in lines:
        component_item_id = int(line["component_item_id"])
        if component_item_id == int(item_id):
            raise ValueError("BOM 不能把自己当组件")
        if component_item_id in seen:
            raise ValueError("同一个物料在一版 BOM 里只能有一行，请合并用量")
        seen.add(component_item_id)

    ts = db.now_iso()
    with db.atomic(conn):
        item = get_item(conn, item_id)
        if item is None:
            raise ValueError(f"物料 {item_id} 不存在")
        if get_pending_bom(conn, item_id) is not None:
            raise ValueError("这个物料已有一版在等审批，先等结论再提新的")
        duplicate = conn.execute(
            "SELECT 1 FROM boms WHERE item_id = ? AND version = ? AND deleted_at IS NULL",
            (item_id, version),
        ).fetchone()
        if duplicate:
            raise ValueError(f"版本号 {version} 已经用过了，换一个（比如 v{nxt_version_number(conn, item_id)}）")

        cur = conn.execute(
            """
            INSERT INTO boms (
                item_id, version, status, note, submitted_by, created_at, updated_at
            ) VALUES (?, ?, 'pending', ?, ?, ?, ?)
            """,
            (item_id, version, note, actor, ts, ts),
        )
        bom_id = int(cur.lastrowid)
        for line in lines:
            _insert_bom_line(conn, bom_id, line, actor)
        bom = dict(conn.execute("SELECT * FROM boms WHERE id = ?", (bom_id,)).fetchone())
        audit.log(conn, actor, "submit", "bom", bom_id, None, bom)
        workflow.create_todo(
            conn,
            user_role="manager",
            title=f"待审批 BOM 变更：{item['code']} · {item['name']} {version}",
            ref_type="item",
            ref_id=item_id,
            actor=actor,
        )
    return bom


def nxt_version_number(conn: sqlite3.Connection, item_id: int) -> int:
    """下一个建议版本号：v1、v2…（只用来在界面上预填，不强制）。"""
    rows = conn.execute(
        "SELECT version FROM boms WHERE item_id = ? AND deleted_at IS NULL", (item_id,)
    ).fetchall()
    biggest = 0
    for row in rows:
        digits = str(row["version"] or "").strip().lstrip("vV")
        if digits.isdigit():
            biggest = max(biggest, int(digits))
    return biggest + 1


def decide_bom(
    conn: sqlite3.Connection,
    bom_id: int,
    approve: bool,
    approver: str,
    note: str = "",
    approver_role: str = "",
    actor: str | None = None,
) -> dict[str, Any]:
    """批准或驳回一版 BOM。

    批准 = 这一版转 active、同物料原来的 active 转 superseded。在制工单有
    v1.8 的 BOM 快照，不会被这次切换影响；新工单从下一张起按新版发料。
    """
    approver = str(approver or "").strip()
    note = str(note or "").strip()
    if not approver:
        raise ValueError("缺少审批人")

    with db.atomic(conn):
        row = conn.execute(
            "SELECT * FROM boms WHERE id = ? AND deleted_at IS NULL", (bom_id,)
        ).fetchone()
        if row is None:
            raise ValueError("BOM 版本不存在")
        before = dict(row)
        if before["status"] != "pending":
            raise ValueError(f"这一版已经是 {before['status']}，不用再批")
        if approver == before["submitted_by"] and approver_role != "admin":
            raise PermissionError("不能审批自己提交的 BOM 变更，请找另一位管理层")
        # 驳回不写原因，提的人只知道被否了，不知道改哪儿
        if not approve and not note:
            raise ValueError("驳回要写原因，提交的人才好改")

        ts = db.now_iso()
        if approve:
            conn.execute(
                "UPDATE boms SET status = 'superseded', updated_at = ?"
                " WHERE item_id = ? AND status = 'active' AND deleted_at IS NULL",
                (ts, before["item_id"]),
            )
            new_status = "active"
        else:
            new_status = "rejected"
        conn.execute(
            "UPDATE boms SET status = ?, decided_by = ?, decided_at = ?, decision_note = ?,"
            " updated_at = ? WHERE id = ?",
            (new_status, approver, ts, note, ts, bom_id),
        )
        after = dict(conn.execute("SELECT * FROM boms WHERE id = ?", (bom_id,)).fetchone())
        audit.log(conn, approver, "approve" if approve else "reject", "bom", bom_id, before, after)
        workflow.close_todos_for(conn, "item", int(before["item_id"]))
        if before["submitted_by"] and before["submitted_by"] != approver:
            verdict = "通过" if approve else "驳回"
            inbox.send(
                conn,
                to_role=before["submitted_by"],
                title=f"BOM 变更{verdict}：{before['version']}",
                body=f"审批人 {approver}。{note}" if note else f"审批人 {approver}。",
                ref_type="item",
                ref_id=int(before["item_id"]),
                actor=approver,
            )
    return after


def add_bom_line(
    conn: sqlite3.Connection,
    bom_id: int,
    component_item_id: int,
    qty_per: float,
    loss_rate: float = 0.0,
    actor: str = "system",
) -> dict[str, Any]:
    """Add a component line to a BOM."""
    qty_val = db.round_qty(qty_per)
    if qty_val <= 0:
        raise ValueError("qty_per must be positive")
    if loss_rate is None or isinstance(loss_rate, bool):
        raise ValueError("loss_rate must be a finite non-negative number")
    loss_val = float(loss_rate)
    if not math.isfinite(loss_val) or loss_val < 0:
        raise ValueError("loss_rate must be finite and >= 0")

    ts = db.now_iso()
    with db.atomic(conn):
        bom = get_bom(conn, bom_id)
        if bom is None:
            raise ValueError(f"BOM {bom_id} not found")
        # 待审/历史版本不能绕过审批直接改：否则「先建 pending 再往里塞行」就能
        # 让审的那一版和落库的那一版不是同一份东西。
        if bom.get("status", "active") != "active":
            raise ValueError("这一版不是生效版本，不能直接改；请提交一版变更审批")
        if get_item(conn, component_item_id) is None:
            raise ValueError(f"Component item {component_item_id} not found")
        if bom["item_id"] == component_item_id:
            raise ValueError("BOM cannot reference its own parent item as a component")

        cur = conn.execute(
            """
            INSERT INTO bom_lines (
                bom_id, component_item_id, qty_per, loss_rate,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (bom_id, component_item_id, qty_val, loss_val, ts, ts),
        )
        line_id = int(cur.lastrowid)
        line = dict(conn.execute("SELECT * FROM bom_lines WHERE id = ?", (line_id,)).fetchone())
        audit.log(conn, actor, "create", "bom_line", line_id, None, line)
    return line


def get_bom_lines(conn: sqlite3.Connection, bom_id: int) -> list[dict[str, Any]]:
    """Fetch active component lines for a specific BOM header."""
    rows = conn.execute(
        """
        SELECT
            bl.id,
            bl.bom_id,
            bl.component_item_id,
            i.code AS code,
            i.name AS name,
            i.code AS component_code,
            i.name AS component_name,
            i.spec,
            i.unit,
            i.kind,
            bl.qty_per,
            bl.loss_rate
        FROM bom_lines bl
        JOIN items i ON i.id = bl.component_item_id
        WHERE bl.bom_id = ?
          AND bl.deleted_at IS NULL
          AND i.deleted_at IS NULL
        ORDER BY bl.id ASC
        """,
        (bom_id,),
    ).fetchall()
    return db.rows_to_dicts(rows)


def get_bom_tree(conn: sqlite3.Connection, item_id: int) -> list[dict[str, Any]]:
    """Expand the latest active BOM for an item by one level.

    Returns component rows containing code, name, qty_per, loss_rate (plus IDs/unit).
    """
    bom = get_latest_bom(conn, item_id)
    if bom is None:
        return []
    return get_bom_lines(conn, int(bom["id"]))


def delete_bom(
    conn: sqlite3.Connection,
    bom_id: int,
    actor: str = "system",
) -> dict[str, Any]:
    """Soft-delete a BOM header with audit snapshot."""
    return db.soft_delete(conn, "boms", bom_id, actor=actor, entity="bom")


# --- Partners ---

def create_partner(
    conn: sqlite3.Connection,
    kind: str,
    code: str,
    name: str,
    contact: str = "",
    phone: str = "",
    actor: str = "system",
) -> dict[str, Any]:
    """Create a customer/supplier partner record."""
    if kind not in PARTNER_KINDS:
        raise ValueError(f"Invalid partner kind: {kind}")
    code = str(code).strip()
    name = str(name).strip()
    if not code:
        raise ValueError("Partner code is required")
    if not name:
        raise ValueError("Partner name is required")

    ts = db.now_iso()
    try:
        with db.atomic(conn):
            cur = conn.execute(
                """
                INSERT INTO partners (
                    kind, code, name, contact, phone, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (kind, code, name, str(contact or ""), str(phone or ""), ts, ts),
            )
            partner_id = int(cur.lastrowid)
            partner = dict(
                conn.execute("SELECT * FROM partners WHERE id = ?", (partner_id,)).fetchone()
            )
            audit.log(conn, actor, "create", "partner", partner_id, None, partner)
    except sqlite3.IntegrityError as exc:
        raise ValueError(f"Duplicate partner code: {code}") from exc
    return partner


def get_partner(conn: sqlite3.Connection, partner_id: int) -> dict[str, Any] | None:
    """Fetch an active partner by ID."""
    row = conn.execute(
        "SELECT * FROM partners WHERE id = ? AND deleted_at IS NULL",
        (partner_id,),
    ).fetchone()
    return db.row_to_dict(row)


def list_partners(
    conn: sqlite3.Connection,
    kind: str | None = None,
) -> list[dict[str, Any]]:
    """List active partners. Filtering by customer/supplier also includes 'both'."""
    clauses = ["deleted_at IS NULL"]
    params: list[Any] = []
    if kind:
        if kind in ("customer", "supplier"):
            clauses.append("(kind = ? OR kind = 'both')")
            params.append(kind)
        else:
            clauses.append("kind = ?")
            params.append(kind)

    sql = f"SELECT * FROM partners WHERE {' AND '.join(clauses)} ORDER BY id ASC"
    rows = conn.execute(sql, params).fetchall()
    return db.rows_to_dicts(rows)


def delete_partner(
    conn: sqlite3.Connection,
    partner_id: int,
    actor: str = "system",
) -> dict[str, Any]:
    """Soft-delete a partner with audit snapshot."""
    return db.soft_delete(conn, "partners", partner_id, actor=actor, entity="partner")


# --- Warehouses ---

def create_warehouse(
    conn: sqlite3.Connection,
    code: str,
    name: str,
    actor: str = "system",
) -> dict[str, Any]:
    """Create a warehouse record."""
    code = str(code).strip()
    name = str(name).strip()
    if not code:
        raise ValueError("Warehouse code is required")
    if not name:
        raise ValueError("Warehouse name is required")

    ts = db.now_iso()
    try:
        with db.atomic(conn):
            cur = conn.execute(
                """
                INSERT INTO warehouses (code, name, created_at, updated_at)
                VALUES (?, ?, ?, ?)
                """,
                (code, name, ts, ts),
            )
            wh_id = int(cur.lastrowid)
            wh = dict(conn.execute("SELECT * FROM warehouses WHERE id = ?", (wh_id,)).fetchone())
            audit.log(conn, actor, "create", "warehouse", wh_id, None, wh)
    except sqlite3.IntegrityError as exc:
        raise ValueError(f"Duplicate warehouse code: {code}") from exc
    return wh


def get_warehouse(conn: sqlite3.Connection, warehouse_id: int) -> dict[str, Any] | None:
    """Fetch an active warehouse by ID."""
    row = conn.execute(
        "SELECT * FROM warehouses WHERE id = ? AND deleted_at IS NULL",
        (warehouse_id,),
    ).fetchone()
    return db.row_to_dict(row)


def list_warehouses(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """List all active warehouses."""
    rows = conn.execute(
        "SELECT * FROM warehouses WHERE deleted_at IS NULL ORDER BY id ASC"
    ).fetchall()
    return db.rows_to_dicts(rows)


def delete_warehouse(
    conn: sqlite3.Connection,
    warehouse_id: int,
    actor: str = "system",
) -> dict[str, Any]:
    """Soft-delete a warehouse with audit snapshot."""
    return db.soft_delete(conn, "warehouses", warehouse_id, actor=actor, entity="warehouse")
