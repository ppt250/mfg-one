"""OA：公告、请假、报销。

这里不另造一套审批状态。请假与报销都调 workflow.create_approval，审批结果只有一个
真身——approvals 表；OA 列表只是 LEFT JOIN 读它。这样"待办中心"才是唯一的入口，
不会出现 OA 里显示待批、审批中心里已经批过的情况。
"""

from __future__ import annotations

import sqlite3
from datetime import date
from typing import Any

import audit
import db
import inbox
import workflow

LEAVE_TYPES: dict[str, str] = {
    "annual": "年假",
    "sick": "病假",
    "personal": "事假",
    "compensatory": "调休",
    "other": "其他",
}

EXPENSE_CATEGORIES: dict[str, str] = {
    "travel": "差旅",
    "meal": "餐费",
    "supply": "办公用品",
    "freight": "运费",
    "other": "其他",
}

APPROVAL_STATUS: dict[str, str] = {
    "pending": "待审批",
    "approved": "已通过",
    "rejected": "已驳回",
}


def _text(value: str, label: str, limit: int) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError(f"{label}不能为空")
    if len(text) > limit:
        raise ValueError(f"{label}不能超过 {limit} 字")
    return text


def _date(value: str, label: str) -> date:
    text = str(value or "").strip()
    if not text:
        raise ValueError(f"{label}不能为空")
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"{label}格式应为 YYYY-MM-DD") from exc


# ---------------------------------------------------------------- 公告


def list_announcements(conn: sqlite3.Connection, include_archived: bool = False) -> list[dict[str, Any]]:
    sql = "SELECT * FROM announcements WHERE deleted_at IS NULL"
    if not include_archived:
        sql += " AND status = 'published'"
    sql += " ORDER BY pinned DESC, id DESC"
    return [dict(row) for row in conn.execute(sql).fetchall()]


def create_announcement(
    conn: sqlite3.Connection,
    title: str,
    body: str,
    author: str = "",
    pinned: bool = False,
    actor: str = "system",
) -> dict[str, Any]:
    title = _text(title, "公告标题", 120)
    body = str(body or "").strip()
    if len(body) > 4000:
        raise ValueError("公告正文不能超过 4000 字")
    ts = db.now_iso()
    with db.atomic(conn):
        cur = conn.execute(
            """
            INSERT INTO announcements (title, body, author, pinned, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, 'published', ?, ?)
            """,
            (title, body, str(author or actor), 1 if pinned else 0, ts, ts),
        )
        ann_id = int(cur.lastrowid)
        audit.log(conn, actor, "create", "announcement", ann_id, None,
                  {"title": title, "pinned": bool(pinned)})
    return {"id": ann_id, "title": title, "body": body}


ARCHIVE_ROLES = frozenset({"admin", "manager"})


def _actor_role(conn: sqlite3.Connection, username: str) -> str:
    """查当前操作人角色（仅有效且未删账号），供公告归档等敏感动作兜底校验。"""
    has_users = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'users'"
    ).fetchone()
    if has_users is None:
        return ""
    row = conn.execute(
        "SELECT role FROM users WHERE username = ? AND deleted_at IS NULL AND is_active = 1",
        (str(username or "").strip(),),
    ).fetchone()
    return str(row["role"]) if row else ""


def archive_announcement(conn: sqlite3.Connection, announcement_id: int, actor: str) -> dict[str, Any]:
    if _actor_role(conn, actor) not in ARCHIVE_ROLES:
        raise PermissionError("只有管理员或经理可以归档公告")
    ann_id = announcement_id
    ts = db.now_iso()
    with db.atomic(conn):
        row = conn.execute(
            "SELECT * FROM announcements WHERE id = ? AND deleted_at IS NULL", (int(ann_id),)
        ).fetchone()
        if row is None:
            raise ValueError("公告不存在")
        if row["status"] == "archived":
            return {"id": int(ann_id), "already": True}
        conn.execute(
            "UPDATE announcements SET status = 'archived', updated_at = ? WHERE id = ?",
            (ts, int(ann_id)),
        )
        audit.log(conn, actor, "archive", "announcement", int(ann_id),
                  {"status": row["status"]}, {"status": "archived"})
    return {"id": int(ann_id)}


# ---------------------------------------------------------------- 请假

_LEAVE_SELECT = """
SELECT l.*, COALESCE(a.status, 'pending') AS approval_status,
       a.approver AS approver, a.id AS approval_ref
FROM leave_requests l LEFT JOIN approvals a ON a.id = l.approval_id
WHERE l.deleted_at IS NULL
"""


def list_leave(conn: sqlite3.Connection, employee: str = "", limit: int = 200) -> list[dict[str, Any]]:
    sql = _LEAVE_SELECT
    params: list[Any] = []
    if employee:
        sql += " AND l.employee = ?"
        params.append(employee)
    sql += " ORDER BY l.id DESC LIMIT ?"
    params.append(int(limit))
    return [dict(row) for row in conn.execute(sql, params).fetchall()]


def create_leave(
    conn: sqlite3.Connection,
    employee: str,
    leave_type: str,
    start_date: str,
    end_date: str,
    reason: str,
    approver: str = "",
    actor: str = "system",
) -> dict[str, Any]:
    employee = _text(employee, "申请人", 40)
    if leave_type not in LEAVE_TYPES:
        raise ValueError("未知请假类型")
    start = _date(start_date, "开始日期")
    end = _date(end_date, "结束日期")
    if end < start:
        raise ValueError("结束日期不能早于开始日期")
    days = (end - start).days + 1
    if days > 365:
        raise ValueError("单次请假不能超过 365 天")
    reason = str(reason or "").strip()
    if len(reason) > 500:
        raise ValueError("请假事由不能超过 500 字")

    # 同一个人日期重叠直接拒，避免出现"两条都在批"的假账。
    clash = conn.execute(
        """
        SELECT l.no FROM leave_requests l LEFT JOIN approvals a ON a.id = l.approval_id
        WHERE l.deleted_at IS NULL AND l.employee = ?
          AND COALESCE(a.status, 'pending') != 'rejected'
          AND l.start_date <= ? AND l.end_date >= ?
        LIMIT 1
        """,
        (employee, end.isoformat(), start.isoformat()),
    ).fetchone()
    if clash is not None:
        raise ValueError(f"与已有请假单 {clash['no']} 日期重叠")

    ts = db.now_iso()
    with db.atomic(conn):
        no = db.next_doc_no(conn, "leave_requests", "LV")
        cur = conn.execute(
            """
            INSERT INTO leave_requests (no, employee, leave_type, start_date, end_date, days,
                                        reason, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (no, employee, leave_type, start.isoformat(), end.isoformat(), float(days),
             reason, ts, ts),
        )
        leave_id = int(cur.lastrowid)
        approval = workflow.create_approval(
            conn,
            kind="leave",
            applicant=employee,
            title=f"请假 {LEAVE_TYPES[leave_type]} {start.isoformat()}~{end.isoformat()}（{days} 天）",
            approver=approver,
            actor=actor,
        )
        conn.execute(
            "UPDATE leave_requests SET approval_id = ? WHERE id = ?",
            (int(approval["id"]), leave_id),
        )
        audit.log(conn, actor, "create", "leave_request", leave_id, None, {
            "no": no, "employee": employee, "days": days, "approval_id": approval["id"],
        })
    return {"id": leave_id, "no": no, "approval_id": int(approval["id"])}


# ---------------------------------------------------------------- 报销

_EXPENSE_SELECT = """
SELECT e.*, COALESCE(a.status, 'pending') AS approval_status,
       a.approver AS approver, d.doc_no AS doc_no, d.title AS doc_title
FROM expense_claims e
LEFT JOIN approvals a ON a.id = e.approval_id
LEFT JOIN documents d ON d.id = e.doc_id AND d.deleted_at IS NULL
WHERE e.deleted_at IS NULL
"""


def list_expenses(conn: sqlite3.Connection, employee: str = "", limit: int = 200) -> list[dict[str, Any]]:
    sql = _EXPENSE_SELECT
    params: list[Any] = []
    if employee:
        sql += " AND e.employee = ?"
        params.append(employee)
    sql += " ORDER BY e.id DESC LIMIT ?"
    params.append(int(limit))
    return [dict(row) for row in conn.execute(sql, params).fetchall()]


def create_expense(
    conn: sqlite3.Connection,
    employee: str,
    category: str,
    amount_cents: int,
    occur_date: str,
    memo: str,
    doc_id: int | None = None,
    approver: str = "",
    actor: str = "system",
) -> dict[str, Any]:
    employee = _text(employee, "报销人", 40)
    if category not in EXPENSE_CATEGORIES:
        raise ValueError("未知费用类别")
    amount_cents = db.validate_cents(int(amount_cents))
    if amount_cents <= 0:
        raise ValueError("报销金额必须大于 0")
    occur = _date(occur_date, "发生日期")
    if occur > date.today():
        raise ValueError("发生日期不能晚于今天")
    memo = str(memo or "").strip()
    if len(memo) > 500:
        raise ValueError("报销说明不能超过 500 字")
    if doc_id:
        exists = conn.execute(
            "SELECT 1 FROM documents WHERE id = ? AND deleted_at IS NULL", (int(doc_id),)
        ).fetchone()
        if exists is None:
            raise ValueError("关联的发票/凭证文档不存在")

    ts = db.now_iso()
    with db.atomic(conn):
        no = db.next_doc_no(conn, "expense_claims", "EX")
        cur = conn.execute(
            """
            INSERT INTO expense_claims (no, employee, category, amount_cents, occur_date,
                                        memo, doc_id, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (no, employee, category, amount_cents, occur.isoformat(), memo,
             int(doc_id) if doc_id else None, ts, ts),
        )
        claim_id = int(cur.lastrowid)
        approval = workflow.create_approval(
            conn,
            kind="expense",
            applicant=employee,
            title=f"报销 {EXPENSE_CATEGORIES[category]} {amount_cents / 100:.2f} 元（{no}）",
            amount_cents=amount_cents,
            approver=approver,
            actor=actor,
        )
        conn.execute(
            "UPDATE expense_claims SET approval_id = ? WHERE id = ?",
            (int(approval["id"]), claim_id),
        )
        audit.log(conn, actor, "create", "expense_claim", claim_id, None, {
            "no": no, "employee": employee, "amount": amount_cents, "approval_id": approval["id"],
        })
        inbox.send(
            conn,
            to_role=approver or "manager",
            title=f"待审报销: {no}",
            body=f"{employee} 提交 {EXPENSE_CATEGORIES[category]} {amount_cents / 100:.2f} 元",
            ref_type="approval",
            ref_id=int(approval["id"]),
            actor=actor,
        )
    return {"id": claim_id, "no": no, "approval_id": int(approval["id"])}
