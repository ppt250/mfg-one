"""User accounts, role-based write permissions, and session management."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

import audit
import db

ROLES: tuple[str, ...] = (
    "admin",
    "manager",
    "sales",
    "production",
    "purchase",
    "warehouse",
    "quality",
)

WRITE_PERMISSIONS: dict[str, set[str]] = {
    "items": {"admin", "manager"},
    "partners": {"admin", "purchase"},
    "warehouses": {"admin", "warehouse"},
    "sales": {"admin", "sales"},
    "plans": {"admin", "production"},
    "purchase": {"admin", "purchase", "warehouse"},
    "stock": {"admin", "warehouse"},
    "mes": {"admin", "production"},
    # 点检、报修、开始/关闭维修都是车间自己的活；以前只有 admin 能做，
    # 生产点进去只能看，最后变成「打个电话让管理员点一下」。
    "equipment": {"admin", "production", "manager"},
    "quality": {"admin", "quality"},
    "approvals": {"admin", "manager"},
    "oa": set(ROLES),
    "docs": {"admin", "manager", "production"},
    "finance": {"admin", "manager"},
    "todos": set(ROLES),
    "inbox": set(ROLES),
    "imports": {"admin"},
}

AUDIT_READ_ROLES = frozenset({"admin", "manager"})
# 报表可见范围：谁的数据谁看，金额类只给管理层。
REPORT_READERS: dict[str, frozenset[str]] = {
    "overview": frozenset({"admin", "manager"}),
    "sales": frozenset({"admin", "manager", "sales"}),
    "cost": frozenset({"admin", "manager"}),
    "inventory": frozenset(ROLES),
    "production": frozenset({"admin", "manager", "production"}),
    "quality": frozenset({"admin", "manager", "quality", "production"}),
}
# 金额可见范围：写权限管「能不能动」，这里管「能不能看到钱」。
# 页面能进不等于金额能看——销售不该看采购进价，质检不该看售价，报销金额只给管理层。
AMOUNT_READERS: dict[str, frozenset[str]] = {
    "sales": frozenset({"admin", "manager", "sales"}),
    "purchase": frozenset({"admin", "manager", "purchase"}),
    "cost": frozenset({"admin", "manager"}),
    "approval": frozenset({"admin", "manager"}),
}


def can_see_amount(role: str, area: str) -> bool:
    """该角色能否看到某个域里的金额。未登记的域按「不能看」处理，避免新页面漏配。"""
    return str(role) in AMOUNT_READERS.get(area, frozenset())


# 导航可见范围：管「这个入口该不该出现在他的侧栏里」。
# 它不是权限——能不能写由 WRITE_PERMISSIONS 管、能不能进由页面自己管；
# 它解决的是另一件事：28 个入口对所有人全摊开，仓管点进 /sales、/quality
# 只能看不能动，只剩误点和疑问。所以按角色收，只留他日常要走的那条链，
# 外加必须看得见的上下游（销售要查可发量、仓库要看工单完工、生产要看质量）。
# 未登记的路径按「只有管理层可见」处理：新页面忘了登记不会对全员放开。
NAV_READERS: dict[str, frozenset[str]] = {
    "/": frozenset(ROLES),
    "/todos": frozenset(ROLES),
    "/inbox": frozenset(ROLES),
    "/items": frozenset(ROLES),
    "/lean": frozenset(ROLES),
    "/approvals": frozenset(ROLES),
    "/oa": frozenset(ROLES),
    "/docs": frozenset(ROLES),
    "/bi": frozenset(ROLES),
    "/partners": frozenset({"admin", "manager", "sales", "purchase", "warehouse"}),
    "/warehouses": frozenset({"admin", "manager", "warehouse", "purchase"}),
    "/sales": frozenset({"admin", "manager", "sales"}),
    "/quotations": frozenset({"admin", "manager", "sales"}),
    "/deliveries": frozenset({"admin", "manager", "sales", "warehouse"}),
    "/plans": frozenset({"admin", "manager", "production", "sales"}),
    "/purchase": frozenset({"admin", "manager", "purchase", "warehouse"}),
    "/stock": frozenset({"admin", "manager", "sales", "production", "warehouse", "purchase"}),
    "/mes": frozenset({"admin", "manager", "production", "warehouse", "quality"}),
    "/equipment": frozenset({"admin", "manager", "production"}),
    "/lots": frozenset({"admin", "manager", "production", "warehouse", "quality"}),
    "/stocktakes": frozenset({"admin", "manager", "warehouse"}),
    "/quality": frozenset({"admin", "manager", "quality", "production"}),
    # 案件是跨部门的：八环里环 4 归仓库返工、环 5 归生产现场处理。
    # 待办点进来必须能开，否则「待你处理」是一句空话。
    "/cases": frozenset({"admin", "manager", "quality", "production", "sales", "warehouse"}),
    "/finance": frozenset({"admin", "manager"}),
    "/party": frozenset({"admin", "manager"}),
    "/receivables": frozenset({"admin", "manager"}),
    "/payables": frozenset({"admin", "manager"}),
    "/payments": frozenset({"admin", "manager"}),
    "/costs": frozenset({"admin", "manager"}),
    "/vouchers": frozenset({"admin", "manager"}),
    "/audit": frozenset({"admin", "manager"}),
    "/import": frozenset({"admin"}),
    "/admin": frozenset({"admin"}),
}


def can_see_module(role: str, path: str) -> bool:
    """导航里是否给这个角色显示该模块。未登记的路径只给管理层。"""
    allowed = NAV_READERS.get(path, frozenset({"admin", "manager"}))
    return str(role) in allowed


MIN_PASSWORD_LEN = 8
PBKDF2_ITERATIONS = 200_000
SALT_BYTES = 16
SESSION_TTL_DAYS = 7

_CREATE_USERS_SQL = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    salt TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('admin', 'manager', 'sales', 'production', 'purchase', 'warehouse', 'quality')),
    display_name TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 1 CHECK(is_active IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
)
"""

_CREATE_SESSIONS_SQL = """
CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    token_hash TEXT NOT NULL UNIQUE,
    user_id INTEGER NOT NULL REFERENCES users(id),
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
)
"""

_CREATE_INDEXES_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_sessions_expires ON sessions(expires_at)",
)

_SAFE_USER_COLS = (
    "id, username, role, display_name, is_active, created_at, updated_at, deleted_at"
)


def _ensure_tables(conn: sqlite3.Connection) -> None:
    """Create users and sessions tables if missing without breaking caller transactions."""
    existing = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN ('users', 'sessions')"
        ).fetchall()
    }
    if len(existing) == 2:
        return
    with db.atomic(conn):
        conn.execute(_CREATE_USERS_SQL)
        conn.execute(_CREATE_SESSIONS_SQL)
        for idx_sql in _CREATE_INDEXES_SQL:
            conn.execute(idx_sql)


def init_tables(conn: sqlite3.Connection) -> None:
    """Public helper to ensure accounts tables exist."""
    _ensure_tables(conn)


def _validate_password(password: str) -> str:
    if not isinstance(password, str) or len(password) < MIN_PASSWORD_LEN:
        raise ValueError(f"Password must be at least {MIN_PASSWORD_LEN} characters")
    return password


def _hash_password(password: str, salt_bytes: bytes | None = None) -> tuple[str, str]:
    raw_salt = salt_bytes if salt_bytes is not None else secrets.token_bytes(SALT_BYTES)
    dk = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        raw_salt,
        PBKDF2_ITERATIONS,
    )
    return dk.hex(), raw_salt.hex()


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _safe_user(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    d = dict(row)
    d.pop("password_hash", None)
    d.pop("salt", None)
    return d


def _audit_user_snapshot(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    """Return non-sensitive user fields allowed in audit_logs before/after snapshots."""
    return {
        "username": row["username"],
        "role": row["role"],
        "display_name": row["display_name"],
        "is_active": row["is_active"],
    }


def can_write(role: str | None, module_key: str) -> bool:
    """Return True if the given role is permitted to write to module_key."""
    if not role or role not in ROLES:
        return False
    allowed = WRITE_PERMISSIONS.get(module_key)
    return bool(allowed and role in allowed)


def can_read_audit(role: str | None) -> bool:
    """Return True if the given role is permitted to view audit logs."""
    return bool(role and role in AUDIT_READ_ROLES)


def can_read_report(role: str | None, view: str) -> bool:
    """Return True if the given role may open the given analysis report."""
    if not role or role not in ROLES:
        return False
    return role in REPORT_READERS.get(view, frozenset())


def count_users(conn: sqlite3.Connection) -> int:
    """Return number of non-deleted users."""
    _ensure_tables(conn)
    row = conn.execute(
        "SELECT COUNT(*) AS cnt FROM users WHERE deleted_at IS NULL"
    ).fetchone()
    return int(row["cnt"])


def get_user(conn: sqlite3.Connection, user_id: int) -> dict[str, Any] | None:
    """Fetch an active (non-deleted) user by ID without credential fields."""
    _ensure_tables(conn)
    row = conn.execute(
        f"SELECT {_SAFE_USER_COLS} FROM users WHERE id = ? AND deleted_at IS NULL",
        (user_id,),
    ).fetchone()
    return _safe_user(row)


def list_users(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """List all non-deleted users without password_hash or salt."""
    _ensure_tables(conn)
    rows = conn.execute(
        f"SELECT {_SAFE_USER_COLS} FROM users WHERE deleted_at IS NULL ORDER BY id ASC"
    ).fetchall()
    return db.rows_to_dicts(rows)


def create_user(
    conn: sqlite3.Connection,
    username: str,
    password: str,
    role: str,
    display_name: str,
    actor: str = "system",
) -> dict[str, Any]:
    """Create a new user with PBKDF2-HMAC-SHA256 salted password hash."""
    uname = str(username or "").strip()
    if not uname:
        raise ValueError("Username is required")
    _validate_password(password)
    if role not in ROLES:
        raise ValueError(f"Invalid role: {role}")
    dname = str(display_name or "").strip()
    if not dname:
        raise ValueError("Display name is required")

    pw_hash, salt_hex = _hash_password(password)
    _ensure_tables(conn)
    ts = db.now_iso()
    try:
        with db.atomic(conn):
            cur = conn.execute(
                """
                INSERT INTO users (
                    username, password_hash, salt, role, display_name,
                    is_active, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (uname, pw_hash, salt_hex, role, dname, ts, ts),
            )
            user_id = int(cur.lastrowid)
            row = conn.execute(
                f"SELECT {_SAFE_USER_COLS} FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
            audit.log(conn, actor, "create", "user", user_id, None, _audit_user_snapshot(row))
    except sqlite3.IntegrityError as exc:
        raise ValueError(f"Duplicate username: {uname}") from exc
    return dict(row)


def verify_user(
    conn: sqlite3.Connection,
    username: str,
    password: str,
) -> dict[str, Any] | None:
    """Verify credentials and return safe user dict, or None if invalid/inactive/deleted."""
    _ensure_tables(conn)
    uname = str(username or "").strip()
    if not uname or not isinstance(password, str):
        return None
    row = conn.execute(
        """
        SELECT * FROM users
        WHERE username = ? AND deleted_at IS NULL AND is_active = 1
        """,
        (uname,),
    ).fetchone()
    if row is None:
        return None
    try:
        salt_bytes = bytes.fromhex(row["salt"])
    except (TypeError, ValueError):
        return None
    computed_hash, _ = _hash_password(password, salt_bytes)
    if not hmac.compare_digest(computed_hash, row["password_hash"]):
        return None
    return _safe_user(row)


def set_user_active(
    conn: sqlite3.Connection,
    user_id: int,
    active: bool | int,
    actor: str = "system",
) -> dict[str, Any]:
    """Enable or disable a user account. Refuses to deactivate the last active admin."""
    if isinstance(active, bool):
        active_val = 1 if active else 0
    elif isinstance(active, int) and active in (0, 1):
        active_val = active
    else:
        raise ValueError("active must be a boolean or 0/1")

    _ensure_tables(conn)
    with db.atomic(conn):
        before = conn.execute(
            f"SELECT {_SAFE_USER_COLS} FROM users WHERE id = ? AND deleted_at IS NULL",
            (user_id,),
        ).fetchone()
        if before is None:
            raise ValueError(f"User {user_id} not found")
        if active_val == 0 and before["role"] == "admin" and before["is_active"] == 1:
            other_active_admins = int(
                conn.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM users
                    WHERE role = 'admin' AND is_active = 1 AND deleted_at IS NULL AND id != ?
                    """,
                    (user_id,),
                ).fetchone()["cnt"]
            )
            if other_active_admins == 0:
                raise ValueError("Cannot deactivate the last active admin")
        ts = db.now_iso()
        conn.execute(
            "UPDATE users SET is_active = ?, updated_at = ? WHERE id = ?",
            (active_val, ts, user_id),
        )
        if active_val == 0:
            destroy_user_sessions(conn, user_id, actor=actor)
        after = conn.execute(
            f"SELECT {_SAFE_USER_COLS} FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()
        audit.log(
            conn,
            actor,
            "update",
            "user",
            user_id,
            _audit_user_snapshot(before),
            _audit_user_snapshot(after),
        )
    return dict(after)


def reset_password(
    conn: sqlite3.Connection,
    user_id: int,
    new_password: str,
    actor: str = "system",
) -> dict[str, Any]:
    """Reset a user's password with a fresh salt and revoke existing sessions."""
    _validate_password(new_password)
    pw_hash, salt_hex = _hash_password(new_password)
    _ensure_tables(conn)
    with db.atomic(conn):
        before = conn.execute(
            f"SELECT {_SAFE_USER_COLS} FROM users WHERE id = ? AND deleted_at IS NULL",
            (user_id,),
        ).fetchone()
        if before is None:
            raise ValueError(f"User {user_id} not found")
        ts = db.now_iso()
        conn.execute(
            """
            UPDATE users
            SET password_hash = ?, salt = ?, updated_at = ?
            WHERE id = ?
            """,
            (pw_hash, salt_hex, ts, user_id),
        )
        destroy_user_sessions(conn, user_id, actor=actor)
        after = conn.execute(
            f"SELECT {_SAFE_USER_COLS} FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()
        audit.log(
            conn,
            actor,
            "reset_password",
            "user",
            user_id,
            _audit_user_snapshot(before),
            _audit_user_snapshot(after),
        )
    return dict(after)


def delete_user(
    conn: sqlite3.Connection,
    user_id: int,
    actor: str = "system",
) -> dict[str, Any]:
    """Soft-delete a user account. Refuses to delete the last admin or last active admin."""
    _ensure_tables(conn)
    with db.atomic(conn):
        before = conn.execute(
            f"SELECT {_SAFE_USER_COLS} FROM users WHERE id = ? AND deleted_at IS NULL",
            (user_id,),
        ).fetchone()
        if before is None:
            raise ValueError(f"User {user_id} not found")
        if before["role"] == "admin":
            other_admins = int(
                conn.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM users
                    WHERE role = 'admin' AND deleted_at IS NULL AND id != ?
                    """,
                    (user_id,),
                ).fetchone()["cnt"]
            )
            if other_admins == 0:
                raise ValueError("Cannot delete the last admin")
            if before["is_active"] == 1:
                other_active_admins = int(
                    conn.execute(
                        """
                        SELECT COUNT(*) AS cnt FROM users
                        WHERE role = 'admin' AND is_active = 1 AND deleted_at IS NULL AND id != ?
                        """,
                        (user_id,),
                    ).fetchone()["cnt"]
                )
                if other_active_admins == 0:
                    raise ValueError("Cannot delete the last active admin")

        ts = db.now_iso()
        conn.execute(
            "UPDATE users SET deleted_at = ?, updated_at = ? WHERE id = ?",
            (ts, ts, user_id),
        )
        destroy_user_sessions(conn, user_id, actor=actor)
        after = conn.execute(
            f"SELECT {_SAFE_USER_COLS} FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()
        audit.log(
            conn,
            actor,
            "delete",
            "user",
            user_id,
            _audit_user_snapshot(before),
            None,
        )
    return dict(after)


def create_session(
    conn: sqlite3.Connection,
    user_id: int,
    actor: str | None = None,
) -> str:
    """Issue a 7-day session token; store only its SHA-256 hash in DB."""
    _ensure_tables(conn)
    token = secrets.token_urlsafe(32)
    token_hash = _hash_token(token)
    now = datetime.now(timezone.utc)
    ts = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    expires_at = (now + timedelta(days=SESSION_TTL_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")

    with db.atomic(conn):
        user = conn.execute(
            f"SELECT {_SAFE_USER_COLS} FROM users WHERE id = ? AND deleted_at IS NULL AND is_active = 1",
            (user_id,),
        ).fetchone()
        if user is None:
            raise ValueError(f"Active user {user_id} not found")
        cur = conn.execute(
            """
            INSERT INTO sessions (token_hash, user_id, expires_at, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (token_hash, user_id, expires_at, ts, ts),
        )
        session_id = int(cur.lastrowid)
        audit.log(
            conn,
            actor or user["username"],
            "create",
            "session",
            session_id,
            None,
            {"user_id": user_id, "expires_at": expires_at},
        )
    return token


def session_user(conn: sqlite3.Connection, token: str | None) -> dict[str, Any] | None:
    """Resolve a plaintext session token to its active user, or None if invalid/expired."""
    _ensure_tables(conn)
    if not token or not isinstance(token, str):
        return None
    token_hash = _hash_token(token)
    now = db.now_iso()
    row = conn.execute(
        f"""
        SELECT u.id, u.username, u.role, u.display_name, u.is_active,
               u.created_at, u.updated_at, u.deleted_at
        FROM sessions s
        JOIN users u ON u.id = s.user_id
        WHERE s.token_hash = ?
          AND s.deleted_at IS NULL
          AND s.expires_at > ?
          AND u.deleted_at IS NULL
          AND u.is_active = 1
        """,
        (token_hash, now),
    ).fetchone()
    return _safe_user(row)


def destroy_session(
    conn: sqlite3.Connection,
    token: str | None,
    actor: str = "system",
) -> bool:
    """Soft-delete a single session by plaintext token."""
    _ensure_tables(conn)
    if not token or not isinstance(token, str):
        return False
    token_hash = _hash_token(token)
    with db.atomic(conn):
        row = conn.execute(
            """
            SELECT id, user_id, expires_at FROM sessions
            WHERE token_hash = ? AND deleted_at IS NULL
            """,
            (token_hash,),
        ).fetchone()
        if row is None:
            return False
        ts = db.now_iso()
        conn.execute(
            "UPDATE sessions SET deleted_at = ?, updated_at = ? WHERE id = ?",
            (ts, ts, int(row["id"])),
        )
        audit.log(
            conn,
            actor,
            "delete",
            "session",
            int(row["id"]),
            {"user_id": row["user_id"], "expires_at": row["expires_at"]},
            None,
        )
    return True


def destroy_user_sessions(
    conn: sqlite3.Connection,
    user_id: int,
    actor: str = "system",
) -> int:
    """Soft-delete all active sessions belonging to user_id."""
    _ensure_tables(conn)
    with db.atomic(conn):
        count = int(
            conn.execute(
                "SELECT COUNT(*) AS cnt FROM sessions WHERE user_id = ? AND deleted_at IS NULL",
                (user_id,),
            ).fetchone()["cnt"]
        )
        if count == 0:
            return 0
        ts = db.now_iso()
        conn.execute(
            """
            UPDATE sessions
            SET deleted_at = ?, updated_at = ?
            WHERE user_id = ? AND deleted_at IS NULL
            """,
            (ts, ts, user_id),
        )
        audit.log(
            conn,
            actor,
            "delete",
            "session",
            user_id,
            {"user_id": user_id, "revoked_count": count},
            None,
        )
    return count


def destroy_all_sessions(
    conn: sqlite3.Connection,
    actor: str = "system",
) -> int:
    """Soft-delete all active sessions across all users (e.g. after database restore)."""
    _ensure_tables(conn)
    with db.atomic(conn):
        count = int(
            conn.execute(
                "SELECT COUNT(*) AS cnt FROM sessions WHERE deleted_at IS NULL"
            ).fetchone()["cnt"]
        )
        if count == 0:
            return 0
        ts = db.now_iso()
        conn.execute(
            "UPDATE sessions SET deleted_at = ?, updated_at = ? WHERE deleted_at IS NULL",
            (ts, ts),
        )
        audit.log(
            conn,
            actor,
            "delete",
            "session",
            None,
            {"revoked_count": count},
            None,
        )
    return count
