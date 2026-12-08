"""受控文档中枢：图纸、工艺、检验标准、合同的版本与发放。

为什么需要它：这些文件原来靠共享盘和微信传，谁也说不清"哪一版是有效版、
谁能看、关联哪张单"。这里把它们变成有编号、有版本、有发放范围、有发布动作的
受控记录——重型编辑仍然调起本地 WPS，但"有效版是哪一份"由系统回答。

三条约束与全系统一致：
- 文件只增不改：新内容是新版本，旧版本保留并标为"已被替代"。
- 发布是显式动作且受权限约束：工程师可以上传，只有管理层能把版本置为有效。
- 一切变更落审计，删除一律软删。
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
from pathlib import Path
from typing import Any

import audit
import db

CATEGORIES: dict[str, str] = {
    "drawing": "图纸",
    "process": "工艺文件",
    "standard": "检验标准",
    "contract": "合同",
    "other": "其他",
}

SCOPES: dict[str, str] = {
    "all": "全员",
    "manager": "管理层",
    "production": "生产",
    "quality": "质量",
    "purchase": "采购",
    "warehouse": "仓储",
    "sales": "销售",
}

DOC_STATUS: dict[str, str] = {"draft": "草稿", "released": "已发布", "obsolete": "已作废"}
VERSION_STATUS: dict[str, str] = {"draft": "草稿", "released": "有效版", "superseded": "已被替代"}

MAX_BYTES = 20 * 1024 * 1024
RELEASE_ROLES = frozenset({"admin", "manager"})
_BAD_NAME_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def doc_dir() -> Path:
    """文件落盘目录。跟着库走，避免发布时库和文件分家。"""
    configured = os.environ.get("MFG_DOC_DIR")
    if configured:
        return Path(configured)
    base = os.environ.get("MFG_DB_PATH", db.DEFAULT_DB_PATH)
    return Path(base).resolve().parent / "doc-files"


def can_release(role: str | None) -> bool:
    """能否把某个版本置为有效版。上传与发布分离，是为了不让上传者自己放行。"""
    return bool(role and role in RELEASE_ROLES)


def can_read(role: str | None, scope: str) -> bool:
    if not role:
        return False
    return role in ("admin", "manager") or scope == "all" or scope == role


def safe_file_name(name: str) -> str:
    """只留文件名本身：去路径、去控制字符、限长，不信任浏览器传上来的任何结构。"""
    raw = str(name or "").replace("\\", "/").split("/")[-1]
    raw = _BAD_NAME_CHARS.sub("", raw).strip().strip(".")
    if not raw:
        raise ValueError("文件名不能为空")
    if len(raw) > 120:
        stem, dot, suffix = raw.rpartition(".")
        raw = (stem[: 120 - len(suffix) - 1] + "." + suffix) if dot else raw[:120]
    return raw


def _validate_text(value: str, label: str, limit: int = 200) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError(f"{label}不能为空")
    if len(text) > limit:
        raise ValueError(f"{label}不能超过 {limit} 字")
    return text


def list_documents(
    conn: sqlite3.Connection,
    role: str,
    keyword: str = "",
    category: str = "",
) -> list[dict[str, Any]]:
    """按可见范围列文档。管理层看全部，其他人只看 scope=all 或本角色。"""
    sql = [
        """
        SELECT d.*, v.version_no AS current_version_no, v.file_name AS current_file_name
        FROM documents d LEFT JOIN doc_versions v ON v.id = d.current_version_id
        WHERE d.deleted_at IS NULL
        """
    ]
    params: list[Any] = []
    if role not in ("admin", "manager"):
        sql.append("AND (d.scope = 'all' OR d.scope = ?)")
        params.append(role or "")
    keyword = str(keyword or "").strip()
    if keyword:
        sql.append("AND (d.title LIKE ? OR d.doc_no LIKE ?)")
        params.extend([f"%{keyword}%", f"%{keyword}%"])
    category = str(category or "").strip()
    if category:
        if category not in CATEGORIES:
            raise ValueError("未知文档类别")
        sql.append("AND d.category = ?")
        params.append(category)
    sql.append("ORDER BY CASE d.status WHEN 'released' THEN 0 WHEN 'draft' THEN 1 ELSE 2 END, d.id DESC")
    return [dict(row) for row in conn.execute(" ".join(sql), params).fetchall()]


def get_document(conn: sqlite3.Connection, doc_id: int, role: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM documents WHERE id = ? AND deleted_at IS NULL", (int(doc_id),)
    ).fetchone()
    if row is None:
        raise ValueError(f"文档 {doc_id} 不存在")
    doc = dict(row)
    if not can_read(role, doc["scope"]):
        raise PermissionError("该文档不在你的发放范围内")
    doc["versions"] = list_versions(conn, int(doc_id))
    return doc


def list_versions(conn: sqlite3.Connection, doc_id: int) -> list[dict[str, Any]]:
    return [dict(row) for row in conn.execute(
        """
        SELECT * FROM doc_versions
        WHERE doc_id = ? AND deleted_at IS NULL
        ORDER BY version_no DESC
        """,
        (int(doc_id),),
    ).fetchall()]


def get_version(conn: sqlite3.Connection, version_id: int) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM doc_versions WHERE id = ? AND deleted_at IS NULL", (int(version_id),)
    ).fetchone()
    if row is None:
        raise ValueError("版本不存在")
    return dict(row)


def create_document(
    conn: sqlite3.Connection,
    title: str,
    category: str,
    scope: str,
    owner: str,
    note: str = "",
    actor: str = "system",
) -> dict[str, Any]:
    title = _validate_text(title, "文档标题", 120)
    if category not in CATEGORIES:
        raise ValueError("未知文档类别")
    if scope not in SCOPES:
        raise ValueError("未知发放范围")
    owner = str(owner or "").strip() or actor
    note = str(note or "").strip()[:400]
    ts = db.now_iso()
    with db.atomic(conn):
        no = db.next_doc_no(conn, "documents", "DOC", "doc_no")
        cur = conn.execute(
            """
            INSERT INTO documents (doc_no, title, category, scope, owner, status, note,
                                   created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 'draft', ?, ?, ?)
            """,
            (no, title, category, scope, owner, note, ts, ts),
        )
        doc_id = int(cur.lastrowid)
        audit.log(conn, actor, "create", "document", doc_id, None, {
            "doc_no": no, "title": title, "category": category, "scope": scope,
        })
    return {"id": doc_id, "doc_no": no, "title": title, "category": category,
            "scope": scope, "owner": owner, "status": "draft", "versions": []}


def add_version(
    conn: sqlite3.Connection,
    doc_id: int,
    file_name: str,
    payload: bytes,
    note: str = "",
    actor: str = "system",
) -> dict[str, Any]:
    """追加一个版本。旧版本不动，新版本状态为草稿，需显式发布才成为有效版。"""
    if not isinstance(payload, (bytes, bytearray)):
        raise ValueError("文件内容无效")
    data = bytes(payload)
    if not data:
        raise ValueError("文件是空的")
    if len(data) > MAX_BYTES:
        raise ValueError(f"单个文件不能超过 {MAX_BYTES // (1024 * 1024)} MB")
    doc = conn.execute(
        "SELECT * FROM documents WHERE id = ? AND deleted_at IS NULL", (int(doc_id),)
    ).fetchone()
    if doc is None:
        raise ValueError(f"文档 {doc_id} 不存在")
    if doc["status"] == "obsolete":
        raise ValueError("已作废的文档不能再上传新版本，请新建文档")
    name = safe_file_name(file_name)
    digest = hashlib.sha256(data).hexdigest()

    last = conn.execute(
        "SELECT COALESCE(MAX(version_no), 0) AS v FROM doc_versions WHERE doc_id = ?",
        (int(doc_id),),
    ).fetchone()["v"]
    version_no = int(last) + 1
    suffix = Path(name).suffix.lower()[:16]
    stored = f"{digest[:16]}{suffix}"
    target_dir = doc_dir() / str(int(doc_id))
    target = target_dir / stored
    ts = db.now_iso()

    with db.atomic(conn):
        if not target.exists():
            target_dir.mkdir(parents=True, exist_ok=True)
            temp = target.with_suffix(target.suffix + ".part")
            temp.write_bytes(data)
            os.replace(temp, target)
        cur = conn.execute(
            """
            INSERT INTO doc_versions (doc_id, version_no, file_name, stored_name, size_bytes,
                                      sha256, note, status, uploaded_by, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'draft', ?, ?, ?)
            """,
            (int(doc_id), version_no, name, stored, len(data), digest,
             str(note or "").strip()[:400], actor, ts, ts),
        )
        version_id = int(cur.lastrowid)
        conn.execute("UPDATE documents SET updated_at = ? WHERE id = ?", (ts, int(doc_id)))
        audit.log(conn, actor, "create", "doc_version", version_id, None, {
            "doc_id": int(doc_id), "version_no": version_no, "file": name,
            "size": len(data), "sha256": digest,
        })
    return {**get_version(conn, version_id), "doc_no": doc["doc_no"]}


def release_version(
    conn: sqlite3.Connection,
    doc_id: int,
    version_id: int,
    actor: str,
) -> dict[str, Any]:
    """把某版本置为有效版：同文档之前的有效版自动降为"已被替代"。"""
    if not can_release(actor_role(conn, actor)):
        raise PermissionError("只有管理层可以发布文档版本")
    ts = db.now_iso()
    with db.atomic(conn):
        doc = conn.execute(
            "SELECT * FROM documents WHERE id = ? AND deleted_at IS NULL", (int(doc_id),)
        ).fetchone()
        if doc is None:
            raise ValueError(f"文档 {doc_id} 不存在")
        if doc["status"] == "obsolete":
            raise ValueError("已作废的文档不能重新发布")
        version = conn.execute(
            "SELECT * FROM doc_versions WHERE id = ? AND doc_id = ? AND deleted_at IS NULL",
            (int(version_id), int(doc_id)),
        ).fetchone()
        if version is None:
            raise ValueError("版本不存在或不属于该文档")
        if version["status"] == "released" and doc["current_version_id"] == int(version_id):
            return {"doc_id": int(doc_id), "version_id": int(version_id), "already": True}

        previous = conn.execute(
            "SELECT id, version_no FROM doc_versions WHERE doc_id = ? AND status = 'released'",
            (int(doc_id),),
        ).fetchall()
        conn.execute(
            "UPDATE doc_versions SET status = 'superseded', updated_at = ? "
            "WHERE doc_id = ? AND status = 'released'",
            (ts, int(doc_id)),
        )
        conn.execute(
            "UPDATE doc_versions SET status = 'released', updated_at = ? WHERE id = ?",
            (ts, int(version_id)),
        )
        conn.execute(
            "UPDATE documents SET status = 'released', current_version_id = ?, updated_at = ? "
            "WHERE id = ?",
            (int(version_id), ts, int(doc_id)),
        )
        audit.log(conn, actor, "release", "document", int(doc_id), {
            "current_version_id": doc["current_version_id"],
            "superseded": [int(r["id"]) for r in previous],
        }, {
            "current_version_id": int(version_id),
            "version_no": int(version["version_no"]),
        })
    return {"doc_id": int(doc_id), "version_id": int(version_id), "version_no": version["version_no"]}


def obsolete_document(conn: sqlite3.Connection, doc_id: int, actor: str) -> dict[str, Any]:
    if not can_release(actor_role(conn, actor)):
        raise PermissionError("只有管理层可以作废文档")
    ts = db.now_iso()
    with db.atomic(conn):
        doc = conn.execute(
            "SELECT * FROM documents WHERE id = ? AND deleted_at IS NULL", (int(doc_id),)
        ).fetchone()
        if doc is None:
            raise ValueError(f"文档 {doc_id} 不存在")
        if doc["status"] == "obsolete":
            return {"doc_id": int(doc_id), "already": True}
        conn.execute(
            "UPDATE documents SET status = 'obsolete', current_version_id = NULL, updated_at = ? "
            "WHERE id = ?",
            (ts, int(doc_id)),
        )
        conn.execute(
            "UPDATE doc_versions SET status = 'superseded', updated_at = ? "
            "WHERE doc_id = ? AND status = 'released'",
            (ts, int(doc_id)),
        )
        audit.log(conn, actor, "obsolete", "document", int(doc_id),
                  {"status": doc["status"]}, {"status": "obsolete"})
    return {"doc_id": int(doc_id)}


def actor_role(conn: sqlite3.Connection, username: str) -> str:
    """取当前用户角色：发布这类动作按角色把关，不能只看能否写 docs 模块。"""
    row = conn.execute(
        "SELECT role FROM users WHERE username = ? AND deleted_at IS NULL", (username,)
    ).fetchone()
    return str(row["role"]) if row else ""


def read_file(conn: sqlite3.Connection, doc_id: int, version_id: int, role: str) -> tuple[str, bytes]:
    doc = get_document(conn, int(doc_id), role)
    version = get_version(conn, int(version_id))
    if int(version["doc_id"]) != int(doc["id"]):
        raise ValueError("版本不属于该文档")
    target = doc_dir() / str(int(doc["id"])) / version["stored_name"]
    if not target.exists():
        raise ValueError("文件已不在磁盘上，请重新上传该版本")
    return version["file_name"], target.read_bytes()
