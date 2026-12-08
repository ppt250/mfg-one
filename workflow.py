"""Unified todo and approval workflow module."""

from __future__ import annotations

import sqlite3
from typing import Any

import accounts
import audit
import db
import inbox

APPROVAL_KINDS = frozenset({"leave", "expense", "purchase", "general"})


def create_todo(
    conn: sqlite3.Connection,
    user_role: str,
    title: str,
    ref_type: str = "",
    ref_id: int | None = None,
    actor: str = "system",
    ref_key: str = "",
) -> dict[str, Any]:
    """Create a pending todo assigned to a role.

    `ref_key` 是单据内部的细粒度业务键（如「这个工单的这个物料」），
    配合 `replace_todo()` 做去重：同一件事只该有一条未结待办。
    """
    user_role = str(user_role).strip()
    title = str(title).strip()
    if not user_role:
        raise ValueError("user_role is required")
    if user_role not in accounts.ROLES:
        # 走查发现过 finance / planner 这种「业务上存在、系统里没有」的角色：
        # 待办写进去了，但没有一个人登录后看得到，等于派了个不存在的部门。
        raise ValueError(f"未知角色 {user_role}，待办没法派给不存在的人")
    if not title:
        raise ValueError("title is required")

    ts = db.now_iso()
    with db.atomic(conn):
        cur = conn.execute(
            """
            INSERT INTO todos (
                user_role, title, ref_type, ref_id, ref_key, status,
                created_at, done_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'open', ?, NULL, ?)
            """,
            (user_role, title, str(ref_type or ""), ref_id, str(ref_key or ""), ts, ts),
        )
        todo_id = int(cur.lastrowid)
        todo = dict(conn.execute("SELECT * FROM todos WHERE id = ?", (todo_id,)).fetchone())
        audit.log(conn, actor, "create", "todo", todo_id, None, todo)
    return todo


def get_todo(conn: sqlite3.Connection, todo_id: int) -> dict[str, Any] | None:
    """Fetch an active todo by ID."""
    row = conn.execute(
        "SELECT * FROM todos WHERE id = ? AND deleted_at IS NULL",
        (todo_id,),
    ).fetchone()
    return db.row_to_dict(row)


def list_todos(
    conn: sqlite3.Connection,
    role: str | None = None,
    status: str | None = "open",
    roles: tuple[str, ...] | None = None,
) -> list[dict[str, Any]]:
    """List todos filtered by optional role(s) and status (default 'open').

    `roles` 用于「一个人兼两个角色」的情况（生产的活儿有一部分挂在 planner 名下）。
    """
    clauses = ["deleted_at IS NULL"]
    params: list[Any] = []
    if roles:
        placeholders = ",".join("?" * len(roles))
        clauses.append(f"user_role IN ({placeholders})")
        params.extend(roles)
    elif role:
        clauses.append("user_role = ?")
        params.append(role)
    if status:
        clauses.append("status = ?")
        params.append(status)

    sql = f"SELECT * FROM todos WHERE {' AND '.join(clauses)} ORDER BY id DESC"
    rows = conn.execute(sql, params).fetchall()
    return db.rows_to_dicts(rows)


def done_todo(
    conn: sqlite3.Connection,
    todo_id: int,
    actor: str = "system",
) -> dict[str, Any]:
    """Mark an open todo as done."""
    with db.atomic(conn):
        row = conn.execute(
            "SELECT * FROM todos WHERE id = ? AND deleted_at IS NULL",
            (todo_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"Todo {todo_id} not found")
        before = dict(row)
        if before["status"] == "done":
            raise ValueError(f"Todo {todo_id} is already done")
        ts = db.now_iso()
        conn.execute(
            "UPDATE todos SET status = 'done', done_at = ?, updated_at = ? WHERE id = ?",
            (ts, ts, todo_id),
        )
        after = dict(conn.execute("SELECT * FROM todos WHERE id = ?", (todo_id,)).fetchone())
        audit.log(conn, actor, "done", "todo", todo_id, before, after)
    return after


def close_todos_for(
    conn: sqlite3.Connection,
    ref_type: str,
    ref_id: int | None,
    actor: str = "system",
    ref_key: str | None = None,
) -> int:
    """把一张单据名下的未结待办一次性收尾。

    单据走完（案件关闭、采购收满、发货过账、维修关闭）时，它派出去的活儿
    应该跟着一起结束。以前只有「按单条 id 关」，各模块推进状态时不知道该关哪条，
    结果一个八环案件留下八条 open 待办——待办列表越用越不可信。

    `ref_key` 传了值就只关这一条业务线（如某个物料的用料变更通知），
    不传则关整张单据名下的全部，老调用行为不变。

    返回关掉的条数；没有待办时返回 0，不报错（幂等）。
    """
    if not ref_type:
        return 0
    with db.atomic(conn):
        params: list[Any] = [str(ref_type)]
        sql = ("SELECT id FROM todos WHERE deleted_at IS NULL AND status = 'open' "
               "AND ref_type = ?")
        if ref_id is not None:
            sql += " AND ref_id = ?"
            params.append(ref_id)
        if ref_key is not None:
            sql += " AND ref_key = ?"
            params.append(str(ref_key))
        ids = [int(row[0]) for row in conn.execute(sql, params).fetchall()]
        if not ids:
            return 0
        ts = db.now_iso()
        placeholders = ",".join("?" * len(ids))
        conn.execute(
            f"UPDATE todos SET status = 'done', done_at = ?, updated_at = ? "
            f"WHERE id IN ({placeholders})",
            [ts, ts, *ids],
        )
        audit.log(conn, actor, "close", "todo", ref_id,
                  {"ref_type": ref_type, "ref_id": ref_id, "ref_key": ref_key,
                   "open": len(ids)}, None)
    return len(ids)


def replace_todo(
    conn: sqlite3.Connection,
    user_role: str,
    title: str,
    ref_type: str = "",
    ref_id: int | None = None,
    ref_key: str = "",
    actor: str = "system",
) -> dict[str, Any]:
    """同一业务键只留一条未结待办：先关掉旧的，再建新的。

    用料从 2 改到 3 再改到 4，仓库该看到的是「现在要 4」，
    而不是三条互相矛盾的待办摞在一起、还得自己判断哪条作数。
    """
    if not str(ref_key or "").strip():
        raise ValueError("replace_todo 必须给 ref_key，否则没法判断该收哪条旧待办")
    with db.atomic(conn):
        replaced = close_todos_for(conn, ref_type, ref_id, actor=actor, ref_key=ref_key)
        todo = create_todo(
            conn, user_role, title, ref_type=ref_type, ref_id=ref_id,
            ref_key=ref_key, actor=actor,
        )
    todo["replaced"] = replaced
    return todo


def delete_todo(
    conn: sqlite3.Connection,
    todo_id: int,
    actor: str = "system",
) -> dict[str, Any]:
    """Soft-delete a todo with audit snapshot."""
    return db.soft_delete(conn, "todos", todo_id, actor=actor, entity="todo")


def create_approval(
    conn: sqlite3.Connection,
    kind: str,
    applicant: str,
    title: str,
    amount_cents: int = 0,
    approver: str = "",
    actor: str = "system",
) -> dict[str, Any]:
    """Create a pending approval request and assign a todo to the approver role."""
    if kind not in APPROVAL_KINDS:
        raise ValueError(f"Invalid approval kind: {kind}")
    applicant = str(applicant).strip()
    title = str(title).strip()
    if not applicant:
        raise ValueError("applicant is required")
    if not title:
        raise ValueError("title is required")
    amount_cents = db.validate_cents(amount_cents)
    approver_str = str(approver or "").strip()

    ts = db.now_iso()
    with db.atomic(conn):
        cur = conn.execute(
            """
            INSERT INTO approvals (
                kind, applicant, title, amount_cents, status, approver,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, 'pending', ?, ?, ?)
            """,
            (kind, applicant, title, amount_cents, approver_str, ts, ts),
        )
        approval_id = int(cur.lastrowid)
        approval = dict(
            conn.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
        )
        audit.log(conn, actor, "create", "approval", approval_id, None, approval)
        create_todo(
            conn,
            user_role=approver_str or "manager",
            title=f"待审批[{kind}]: {title}",
            ref_type="approval",
            ref_id=approval_id,
            actor=actor,
        )
    return approval


def get_approval(conn: sqlite3.Connection, approval_id: int) -> dict[str, Any] | None:
    """Fetch an active approval by ID."""
    row = conn.execute(
        "SELECT * FROM approvals WHERE id = ? AND deleted_at IS NULL",
        (approval_id,),
    ).fetchone()
    return db.row_to_dict(row)


def list_approvals(
    conn: sqlite3.Connection,
    status: str | None = None,
    kind: str | None = None,
) -> list[dict[str, Any]]:
    """List approval requests with optional status/kind filters."""
    clauses = ["deleted_at IS NULL"]
    params: list[Any] = []
    if status:
        clauses.append("status = ?")
        params.append(status)
    if kind:
        clauses.append("kind = ?")
        params.append(kind)

    sql = f"SELECT * FROM approvals WHERE {' AND '.join(clauses)} ORDER BY id DESC"
    rows = conn.execute(sql, params).fetchall()
    return db.rows_to_dicts(rows)


def decide_approval(
    conn: sqlite3.Connection,
    approval_id: int,
    approve: bool,
    approver: str,
    actor: str | None = None,
) -> dict[str, Any]:
    """Approve or reject a pending approval and notify the applicant via inbox."""
    approver = str(approver).strip()
    if not approver:
        raise ValueError("approver is required")
    effective_actor = actor or approver

    with db.atomic(conn):
        row = conn.execute(
            "SELECT * FROM approvals WHERE id = ? AND deleted_at IS NULL",
            (approval_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"Approval {approval_id} not found")
        before = dict(row)
        if before["status"] != "pending":
            raise ValueError(f"Approval {approval_id} already decided: {before['status']}")

        new_status = "approved" if approve else "rejected"
        ts = db.now_iso()
        conn.execute(
            "UPDATE approvals SET status = ?, approver = ?, updated_at = ? WHERE id = ?",
            (new_status, approver, ts, approval_id),
        )
        after = dict(
            conn.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
        )
        audit.log(conn, effective_actor, "decide", "approval", approval_id, before, after)

        verdict = "通过" if approve else "驳回"
        inbox.send(
            conn,
            to_role=before["applicant"],
            title=f"审批{verdict}: {before['title']}",
            body=f"审批人: {approver}，结论: {verdict}",
            ref_type="approval",
            ref_id=approval_id,
            actor=effective_actor,
        )
    return after


def delete_approval(
    conn: sqlite3.Connection,
    approval_id: int,
    actor: str = "system",
) -> dict[str, Any]:
    """Soft-delete an approval with audit snapshot."""
    return db.soft_delete(conn, "approvals", approval_id, actor=actor, entity="approval")
