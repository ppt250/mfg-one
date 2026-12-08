"""SQLite online backup, auto-backup with retention/offsite verification, restore drill, and CSV ZIP export."""

from __future__ import annotations

import csv
import hashlib
import io
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import audit
import db

# Auth/session tables contain password hashes, salts, and session token hashes;
# exclude them from business CSV data exports.
_EXCLUDED_EXPORT_TABLES = frozenset({"users", "sessions"})
_BACKUP_NAME_RE = re.compile(
    r"^(?P<prefix>[\w-]+)-(?P<stamp>\d{8}-\d{6})(?:-(?P<seq>\d+))?\.db$"
)
_AUTO_BACKUP_NAME_RE = re.compile(
    r"^auto-(?P<stamp>\d{8}-\d{6})(?:-(?P<seq>\d+))?\.db$"
)
# Matches /admin backup whitelist (mfg-*, pre-restore-*, auto-*).
_VALID_BACKUP_NAME_RE = re.compile(
    r"^(?P<prefix>mfg|pre-restore|auto)-(?P<stamp>[0-9]{8}-[0-9]{6})(?:-(?P<seq>[0-9]+))?\.db$"
)
_AUTO_SEQ_LOCK = threading.Lock()
_LAST_AUTO_STAMP_SEQ: tuple[str, int] = ("", 0)

_CREATE_BACKUP_LOG_SQL = """
CREATE TABLE IF NOT EXISTS backup_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK(kind IN ('backup', 'manual', 'drill')),
    filename TEXT NOT NULL DEFAULT '',
    size INTEGER NOT NULL DEFAULT 0,
    sha256 TEXT NOT NULL DEFAULT '',
    ok INTEGER NOT NULL CHECK(ok IN (0, 1)),
    detail TEXT NOT NULL DEFAULT '',
    at TEXT NOT NULL
)
"""

_CREATE_BACKUP_LOG_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_backup_log_kind_at ON backup_log(kind, at DESC, id DESC)"
)

# Single source of truth for core business tables required before restore or drill migration
# (initial v0.1 business schema plus work_orders; accounts.count_users handles auth checks on restore).
CORE_TABLES: tuple[str, ...] = (
    "audit_logs",
    "items",
    "boms",
    "bom_lines",
    "partners",
    "warehouses",
    "sales_orders",
    "sales_lines",
    "prod_plans",
    "mrp_runs",
    "mrp_lines",
    "purchase_orders",
    "purchase_lines",
    "stock_moves",
    "stock_balances",
    "inspections",
    "cases",
    "case_events",
    "todos",
    "approvals",
    "messages",
    "work_orders",
)

# Core business tables reported in the restore drill summary after migration.
_DRILL_COUNT_TABLES: tuple[str, ...] = (
    "items",
    "partners",
    "warehouses",
    "sales_orders",
    "purchase_orders",
    "stock_moves",
    "stock_balances",
    "work_orders",
    "inspections",
    "cases",
)


def missing_core_tables(conn: sqlite3.Connection) -> list[str]:
    """Return core business table names missing from conn in deterministic order."""
    existing_tables = {
        str(row[0])
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    }
    return [table for table in CORE_TABLES if table not in existing_tables]


def _validate_prefix(prefix: str) -> str:
    cleaned = str(prefix or "").strip()
    if not cleaned or not all(ch.isalnum() or ch in ("-", "_") for ch in cleaned):
        raise ValueError(f"Invalid backup prefix: {prefix}")
    return cleaned


def _publish_no_clobber(
    tmp_path: Path,
    target_dir: Path,
    safe_prefix: str,
    *,
    unique_suffix: bool = False,
    avoid_dirs: tuple[Path, ...] = (),
) -> Path:
    """Publish verified temp backup to a unique final filename without overwriting."""
    global _LAST_AUTO_STAMP_SEQ
    now = datetime.now()
    stamp = now.strftime("%Y%m%d-%H%M%S")
    if not unique_suffix:
        seq = 1
        while True:
            name = f"{safe_prefix}-{stamp}.db" if seq == 1 else f"{safe_prefix}-{stamp}-{seq}.db"
            if any((d / name).exists() for d in avoid_dirs):
                seq += 1
                continue
            candidate = target_dir / name
            try:
                os.link(tmp_path, candidate)
                return candidate
            except FileExistsError:
                seq += 1

    with _AUTO_SEQ_LOCK:
        seq = now.microsecond + 1
        if stamp == _LAST_AUTO_STAMP_SEQ[0] and seq <= _LAST_AUTO_STAMP_SEQ[1]:
            seq = _LAST_AUTO_STAMP_SEQ[1] + 1
        while True:
            suffix = f"{seq:06d}" if seq < 1_000_000 else str(seq)
            name = f"{safe_prefix}-{stamp}-{suffix}.db"
            if any((d / name).exists() for d in avoid_dirs):
                seq += 1
                continue
            candidate = target_dir / name
            try:
                os.link(tmp_path, candidate)
                _LAST_AUTO_STAMP_SEQ = (stamp, seq)
                return candidate
            except FileExistsError:
                seq += 1


def _create_backup_file(
    conn: sqlite3.Connection,
    backup_dir: str | Path,
    prefix: str = "mfg",
    *,
    unique_suffix: bool = False,
    avoid_dirs: tuple[Path, ...] = (),
) -> Path:
    safe_prefix = _validate_prefix(prefix)
    if conn.in_transaction:
        raise ValueError(
            "Cannot create backup while source connection has an active transaction; "
            "commit or rollback first"
        )
    target_dir = Path(backup_dir)
    target_dir.mkdir(parents=True, exist_ok=True)

    fd, tmp_str = tempfile.mkstemp(prefix=".tmp-", suffix=".db", dir=str(target_dir))
    os.close(fd)
    tmp_path = Path(tmp_str)

    dst_conn: sqlite3.Connection | None = None
    verify_conn: sqlite3.Connection | None = None
    try:
        dst_conn = sqlite3.connect(str(tmp_path))
        conn.backup(dst_conn)
        dst_conn.commit()
        dst_conn.close()
        dst_conn = None

        verify_conn = sqlite3.connect(str(tmp_path))
        check = verify_conn.execute("PRAGMA quick_check").fetchone()
        if not check or check[0] != "ok":
            raise RuntimeError(f"Backup integrity check failed: {check}")
        row = verify_conn.execute(
            """
            SELECT COUNT(*) FROM sqlite_master
            WHERE type = 'table' AND name NOT LIKE 'sqlite_%'
            """
        ).fetchone()
        table_count = int(row[0]) if row else 0
        if table_count <= 0:
            raise ValueError("Backup verification failed: database has 0 tables")
        verify_conn.close()
        verify_conn = None

        dest = _publish_no_clobber(
            tmp_path,
            target_dir,
            safe_prefix,
            unique_suffix=unique_suffix,
            avoid_dirs=avoid_dirs,
        )
    finally:
        if dst_conn is not None:
            try:
                dst_conn.close()
            except sqlite3.Error:
                pass
        if verify_conn is not None:
            try:
                verify_conn.close()
            except sqlite3.Error:
                pass
        for sidecar in (
            tmp_path,
            Path(f"{tmp_path}-journal"),
            Path(f"{tmp_path}-wal"),
            Path(f"{tmp_path}-shm"),
        ):
            if sidecar.exists():
                try:
                    sidecar.unlink()
                except OSError:
                    pass

    return dest


def create_backup(
    conn: sqlite3.Connection,
    backup_dir: str | Path,
    prefix: str = "mfg",
) -> Path:
    """Create a verified SQLite backup file named {prefix}-YYYYMMDD-HHMMSS.db.

    Refuses to run while the source connection has an active transaction.
    Writes to an exclusively created temporary file in backup_dir via sqlite3's
    online backup API, verifies quick_check and non-internal table count, then
    atomically publishes to a non-clobbering final name (adding -2, -3, ... on
    collision). Any failure deletes only the temporary file, never published files.
    """
    return _create_backup_file(conn, backup_dir, prefix=prefix)


def list_backups(backup_dir: str | Path) -> list[dict[str, Any]]:
    """List formally named .db backup files in backup_dir sorted newest first."""
    target_dir = Path(backup_dir)
    if not target_dir.exists() or not target_dir.is_dir():
        return []

    entries: list[tuple[int, str, int, str, dict[str, Any]]] = []
    for path in target_dir.iterdir():
        if path.name.startswith(".") or path.is_symlink() or not path.is_file():
            continue
        match = _BACKUP_NAME_RE.match(path.name)
        if not match:
            continue
        try:
            stat = path.stat()
        except FileNotFoundError:
            continue
        created_at = datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
        seq = int(match.group("seq")) if match.group("seq") is not None else 0
        entries.append((
            stat.st_mtime_ns,
            match.group("stamp"),
            seq,
            match.group("prefix"),
            {
                "name": path.name,
                "size": int(stat.st_size),
                "created_at": created_at,
            },
        ))

    entries.sort(key=lambda item: (item[0], item[1], item[2], item[3]), reverse=True)
    return [item[4] for item in entries]


def _list_export_tables(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        """
        SELECT name FROM sqlite_master
        WHERE type = 'table' AND name NOT LIKE 'sqlite_%'
        ORDER BY name ASC
        """
    ).fetchall()
    tables: list[str] = []
    for row in rows:
        name = str(row[0])
        if name in _EXCLUDED_EXPORT_TABLES:
            continue
        if not name or not all(ch.isalnum() or ch == "_" for ch in name):
            continue
        tables.append(name)
    return tables


def export_zip(conn: sqlite3.Connection) -> bytes:
    """Export all business tables as UTF-8-SIG CSV files inside a ZIP byte stream.

    Includes a README.txt describing export timestamp and table manifest.
    Reads all tables within a single read-transaction snapshot; if the caller is
    already in a transaction, reuses it without committing or rolling back.
    """
    owns_tx = not conn.in_transaction
    if owns_tx:
        conn.execute("BEGIN DEFERRED")
    try:
        tables = _list_export_tables(conn)
        snapshots: list[tuple[str, list[str], list[Any]]] = []
        for table_name in tables:
            cur = conn.execute(f'SELECT * FROM "{table_name}"')
            columns = [desc[0] for desc in (cur.description or [])]
            rows = cur.fetchall()
            snapshots.append((table_name, columns, rows))
    finally:
        if owns_tx and conn.in_transaction:
            conn.rollback()
            if conn.in_transaction:
                conn.execute("ROLLBACK")

    exported_local = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    exported_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    buf = io.BytesIO()
    manifest_lines: list[str] = [
        "MFG-ONE 数据全量导出",
        f"导出时间（本地）：{exported_local}",
        f"导出时间（UTC）：{exported_utc}",
        f"导出表数量：{len(snapshots)}",
        "",
        "表清单：",
    ]

    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for table_name, columns, rows in snapshots:
            csv_buf = io.StringIO()
            writer = csv.writer(csv_buf)
            writer.writerow(columns)
            for row in rows:
                writer.writerow(["" if val is None else val for val in row])

            csv_name = f"{table_name}.csv"
            zf.writestr(csv_name, csv_buf.getvalue().encode("utf-8-sig"))
            manifest_lines.append(f"- {table_name} ({csv_name}): {len(rows)} 行")

        zf.writestr("README.txt", ("\n".join(manifest_lines) + "\n").encode("utf-8"))

    return buf.getvalue()


def _ensure_backup_log_table(conn: sqlite3.Connection) -> None:
    """Create backup_log table and index if missing without breaking caller transactions.

    早期版本把 kind 的 CHECK 写死成 ('backup', 'drill')，手动备份（kind='manual'）
    一插就被约束拒绝，表现就是「点了立即备份，状态区还是暂无记录」。SQLite 改不了
    CHECK，只能重建表再搬数据——备份日志不参与业务计算，搬迁是安全的。
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'backup_log'"
    ).fetchone()
    if row is None:
        with db.atomic(conn):
            conn.execute(_CREATE_BACKUP_LOG_SQL)
            conn.execute(_CREATE_BACKUP_LOG_INDEX_SQL)
        return
    if "'manual'" in (row[0] or ""):
        return
    with db.atomic(conn):
        conn.execute("ALTER TABLE backup_log RENAME TO backup_log_old")
        conn.execute(_CREATE_BACKUP_LOG_SQL)
        conn.execute(
            """
            INSERT INTO backup_log (id, kind, filename, size, sha256, ok, detail, at)
            SELECT id, kind, filename, size, sha256, ok, detail, at FROM backup_log_old
            """
        )
        conn.execute("DROP TABLE backup_log_old")
        conn.execute(_CREATE_BACKUP_LOG_INDEX_SQL)


def _sha256_file(path: Path) -> str:
    """Compute lowercase hexadecimal SHA-256 digest of a file."""
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def _copy_to_offsite(src: Path, offsite_dir: Path, expected_sha256: str) -> Path:
    """Copy a backup file to offsite_dir via temp file and verify SHA-256 matches."""
    src_parent = src.parent.resolve()
    offsite_dir.mkdir(parents=True, exist_ok=True)
    if offsite_dir.resolve() == src_parent:
        raise ValueError("异地备份目录不能与本地备份目录相同")

    fd, tmp_str = tempfile.mkstemp(prefix=".tmp-", suffix=".db", dir=str(offsite_dir))
    tmp_path = Path(tmp_str)
    try:
        with os.fdopen(fd, "wb") as dst_fh, src.open("rb") as src_fh:
            shutil.copyfileobj(src_fh, dst_fh, length=65536)
            dst_fh.flush()
            try:
                os.fsync(dst_fh.fileno())
            except OSError:
                pass
        copied_sha256 = _sha256_file(tmp_path)
        if copied_sha256 != expected_sha256:
            raise RuntimeError(
                f"异地备份 SHA-256 校验不一致: local={expected_sha256}, offsite={copied_sha256}"
            )
        offsite_dest = offsite_dir / src.name
        try:
            os.link(tmp_path, offsite_dest)
        except FileExistsError as exc:
            raise FileExistsError(f"异地备份目标已存在，拒绝同名覆盖: {offsite_dest.name}") from exc
        try:
            offsite_dest.chmod(0o600)
        except OSError:
            pass
        return offsite_dest
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _live_db_protected_paths(db_path: Path | None) -> set[Path]:
    """Return resolved paths for the live database and its -wal/-shm sidecars."""
    if db_path is None:
        return set()
    protected: set[Path] = set()
    try:
        resolved_live = db_path.resolve()
        protected.add(resolved_live)
        for suffix in ("-wal", "-shm"):
            protected.add(Path(f"{resolved_live}{suffix}"))
    except OSError:
        pass
    for suffix in ("-wal", "-shm"):
        try:
            protected.add(Path(f"{db_path}{suffix}").resolve())
        except OSError:
            pass
    return protected


def _prune_auto_backups(
    backup_dir: Path,
    keep: int,
    exclude_db_path: Path | None = None,
) -> int:
    """Keep the newest `keep` auto-* backup files by mtime; never touch manual backups or live DB."""
    protected = _live_db_protected_paths(exclude_db_path)
    entries: list[tuple[int, str, int, Path]] = []
    for path in backup_dir.iterdir():
        if path.name.startswith(".") or path.is_symlink() or not path.is_file():
            continue
        try:
            resolved_candidate = path.resolve()
        except OSError:
            continue
        if resolved_candidate in protected or _is_same_file(path, exclude_db_path):
            continue
        match = _AUTO_BACKUP_NAME_RE.match(path.name)
        if not match:
            continue
        try:
            stat = path.stat()
        except FileNotFoundError:
            continue
        seq = int(match.group("seq")) if match.group("seq") is not None else 0
        entries.append((stat.st_mtime_ns, match.group("stamp"), seq, path))

    entries.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    pruned = 0
    for _, _, _, old_path in entries[keep:]:
        try:
            if old_path.resolve() in protected or _is_same_file(old_path, exclude_db_path):
                continue
        except OSError:
            continue
        old_path.unlink()
        pruned += 1
    return pruned


def _parse_keep(keep: Any) -> int:
    """Validate and parse retention count `keep` as a positive integer."""
    if isinstance(keep, bool):
        raise ValueError(f"无效的保留份数 keep={keep!r}，必须为正整数")
    if isinstance(keep, int):
        parsed = keep
    elif isinstance(keep, str) and keep.strip():
        try:
            parsed = int(keep.strip())
        except ValueError as exc:
            raise ValueError(f"无效的保留份数 keep={keep!r}，必须为正整数") from exc
    else:
        raise ValueError(f"无效的保留份数 keep={keep!r}，必须为正整数")
    if parsed < 1:
        raise ValueError(f"无效的保留份数 keep={parsed}，必须为正整数")
    return parsed


def _record_backup_log(
    db_path: Path | None,
    kind: str,
    filename: str,
    size: int,
    sha256: str,
    ok: int,
    detail: str,
    at: str,
    actor: str | None = None,
) -> dict[str, Any]:
    """Append a row to backup_log in db_path (if it exists) and return the record dict."""
    record: dict[str, Any] = {
        "id": None,
        "kind": kind,
        "filename": filename,
        "size": int(size),
        "sha256": sha256,
        "ok": 1 if ok else 0,
        "detail": detail,
        "at": at,
    }
    if db_path is None or not db_path.is_file():
        return record

    conn: sqlite3.Connection | None = None
    try:
        conn = db.connect(db_path)
        _ensure_backup_log_table(conn)
        with db.atomic(conn):
            cur = conn.execute(
                """
                INSERT INTO backup_log (kind, filename, size, sha256, ok, detail, at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record["kind"],
                    record["filename"],
                    record["size"],
                    record["sha256"],
                    record["ok"],
                    record["detail"],
                    record["at"],
                ),
            )
            row_id = int(cur.lastrowid)
            record["id"] = row_id
            if actor is not None:
                has_audit = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'audit_logs'"
                ).fetchone()
                if has_audit is not None:
                    audit.log(conn, actor, f"auto_{kind}", "backup_log", row_id, None, record)
    except Exception as log_exc:
        record["ok"] = 0
        suffix = f"写 backup_log 失败: {log_exc}"
        record["detail"] = f"{record['detail']}; {suffix}" if record["detail"] else suffix
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
    return record


def run_auto_backup(
    db_path: str | Path,
    backup_dir: str | Path,
    offsite_dir: str | Path | None = None,
    keep: int | str = 14,
    actor: str = "auto",
) -> dict[str, Any]:
    """Run an automatic backup with SHA-256, optional offsite copy verification, and retention pruning.

    Uses create_backup(..., prefix='auto') so automatic backups are distinguished by
    the 'auto-' filename prefix; retention pruning only deletes 'auto-' files and
    never touches manual backups (e.g. 'mfg-*' or 'pre-restore-*') or the live DB.
    Offsite directory receives verified copies only (no deletion on offsite_dir).
    Never raises on operational errors: records ok=0 with reason into backup_log
    and returns the log record dict.
    """
    at = db.now_iso()
    src_path: Path | None = None
    if db_path is not None and str(db_path).strip():
        src_path = db_path if isinstance(db_path, Path) else Path(str(db_path).strip())
    filename = ""
    size = 0
    digest = ""
    ok = 0
    detail = ""
    src_conn: sqlite3.Connection | None = None

    try:
        if src_path is None:
            raise ValueError("数据库路径 db_path 不能为空")
        if not src_path.is_file():
            raise FileNotFoundError(f"数据库文件不存在: {src_path}")
        keep_val = _parse_keep(keep)
        if backup_dir is None or not str(backup_dir).strip():
            raise ValueError("备份目录 backup_dir 不能为空")

        target_dir = Path(backup_dir)
        target_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        offsite_path: Path | None = None
        if offsite_dir is not None and str(offsite_dir).strip():
            offsite_path = Path(str(offsite_dir).strip())

        src_conn = db.connect(src_path)
        dest = _create_backup_file(
            src_conn,
            target_dir,
            prefix="auto",
            unique_suffix=True,
            avoid_dirs=(offsite_path,) if offsite_path is not None else (),
        )
        src_conn.close()
        src_conn = None

        try:
            dest.chmod(0o600)
        except OSError:
            pass

        filename = dest.name
        size = int(dest.stat().st_size)
        digest = _sha256_file(dest)

        offsite_note = ""
        if offsite_path is not None:
            offsite_dest = _copy_to_offsite(dest, offsite_path, digest)
            offsite_note = f"; 异地校验通过: {offsite_dest.name}"

        pruned = _prune_auto_backups(target_dir, keep_val, exclude_db_path=src_path)
        ok = 1
        detail = f"自动备份成功 (keep={keep_val}, 清理={pruned}){offsite_note}"
    except Exception as exc:
        ok = 0
        detail = f"自动备份失败: {exc}"
    finally:
        if src_conn is not None:
            try:
                src_conn.close()
            except sqlite3.Error:
                pass

    return _record_backup_log(
        db_path=src_path,
        kind="backup",
        filename=filename,
        size=size,
        sha256=digest,
        ok=ok,
        detail=detail,
        at=at,
        actor=actor,
    )


def _is_same_file(a: Path, b: Path | None) -> bool:
    if b is None:
        return False
    try:
        return b.exists() and a.samefile(b)
    except OSError:
        return False


def _pick_latest_backup_for_drill(backup_dir: Path, live_db_path: Path | None) -> Path | None:
    """Pick the newest valid backup file (mfg-*/pre-restore-*/auto-*) by mtime, skipping live_db_path."""
    if not backup_dir.exists() or not backup_dir.is_dir():
        return None

    protected = _live_db_protected_paths(live_db_path)
    candidates: list[tuple[int, str, int, str, Path]] = []
    for path in backup_dir.iterdir():
        if path.name.startswith(".") or path.is_symlink() or not path.is_file():
            continue
        match = _VALID_BACKUP_NAME_RE.match(path.name)
        if not match:
            continue
        try:
            resolved_candidate = path.resolve()
        except OSError:
            continue
        if resolved_candidate in protected or _is_same_file(path, live_db_path):
            continue
        try:
            stat = path.stat()
        except FileNotFoundError:
            continue
        seq = int(match.group("seq")) if match.group("seq") is not None else 0
        candidates.append((stat.st_mtime_ns, match.group("stamp"), seq, path.name, path))

    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1], item[2], item[3]), reverse=True)
    return candidates[0][4]


def run_restore_drill(
    db_path: str | Path,
    backup_dir: str | Path,
) -> dict[str, Any]:
    """Run an isolated restore drill on the latest backup inside a temporary directory.

    Never modifies the live database's business data/schema or the backup file itself:
    copies the latest backup into a TemporaryDirectory, runs PRAGMA integrity_check,
    verifies core tables via missing_core_tables, runs db.init_db migration on the
    temporary copy only, and counts core table rows.
    Appends the drill outcome row to backup_log (kind='drill') and returns the dict.
    Never raises on drill failures; records ok=0 with error detail instead.
    """
    at = db.now_iso()
    live_path: Path | None = Path(db_path) if (db_path is not None and str(db_path).strip()) else None
    filename = ""
    size = 0
    digest = ""
    ok = 0
    detail = ""

    try:
        if backup_dir is None or not str(backup_dir).strip():
            raise ValueError("备份目录 backup_dir 不能为空")

        chosen = _pick_latest_backup_for_drill(Path(backup_dir), live_path)
        if chosen is None:
            raise FileNotFoundError("未找到可演练的备份文件")

        filename = chosen.name
        size = int(chosen.stat().st_size)
        digest = _sha256_file(chosen)

        with tempfile.TemporaryDirectory(prefix="mfg-drill-") as tmp_dir:
            drill_db = Path(tmp_dir) / "drill.db"
            shutil.copy2(chosen, drill_db)

            drill_conn: sqlite3.Connection | None = None
            try:
                drill_conn = sqlite3.connect(str(drill_db))
                drill_conn.row_factory = sqlite3.Row

                check_rows = drill_conn.execute("PRAGMA integrity_check").fetchall()
                results = [str(row[0]) for row in check_rows]
                if results != ["ok"]:
                    raise RuntimeError(f"PRAGMA integrity_check 失败: {'; '.join(results[:5])}")

                missing = missing_core_tables(drill_conn)
                if missing:
                    raise ValueError(f"备份缺少核心数据表: {', '.join(missing)}")

                db.init_db(drill_conn)

                counts: list[str] = []
                for table in _DRILL_COUNT_TABLES:
                    row = drill_conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()
                    counts.append(f"{table}={int(row[0]) if row else 0}")

                ok = 1
                detail = f"integrity_check=ok; init_db=ok; 核心表行数: {', '.join(counts)}"
            finally:
                if drill_conn is not None:
                    try:
                        drill_conn.close()
                    except sqlite3.Error:
                        pass
    except Exception as exc:
        ok = 0
        detail = f"恢复演练失败: {exc}"

    return _record_backup_log(
        db_path=live_path,
        kind="drill",
        filename=filename,
        size=size,
        sha256=digest,
        ok=ok,
        detail=detail,
        at=at,
        actor=None,
    )


def _fetch_latest_log(conn: sqlite3.Connection, kind: str) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT id, kind, filename, size, sha256, ok, detail, at
        FROM backup_log
        WHERE kind = ?
        ORDER BY at DESC, id DESC
        LIMIT 1
        """,
        (kind,),
    ).fetchone()
    if row is None:
        return None
    return {
        "id": int(row[0]),
        "kind": str(row[1]),
        "filename": str(row[2]),
        "size": int(row[3]),
        "sha256": str(row[4]),
        "ok": int(row[5]),
        "detail": str(row[6]),
        "at": str(row[7]),
    }


def latest_status(conn: sqlite3.Connection) -> dict[str, dict[str, Any] | None]:
    """Read-only summary of latest auto-backup and restore drill for the admin UI."""
    has_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'backup_log'"
    ).fetchone()
    if has_table is None:
        return {"last_backup": None, "last_drill": None}
    return {
        "last_backup": _fetch_latest_log(conn, "backup"),
        "last_drill": _fetch_latest_log(conn, "drill"),
    }


def latest_manual(conn: sqlite3.Connection) -> dict[str, Any] | None:
    """最近一次手动备份（页面上的「立即备份」），没有就 None。"""
    has_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'backup_log'"
    ).fetchone()
    if has_table is None:
        return None
    return _fetch_latest_log(conn, "manual")


def log_manual_backup(
    conn: sqlite3.Connection,
    path: str | Path,
    actor: str | None = None,
) -> dict[str, Any]:
    """把手动备份补记成一条 kind='manual' 的日志。

    为什么不用 _record_backup_log：那个函数另开一个连接写库，而手动备份发生在
    页面请求的事务里，同库再开写连接会撞 SQLite 的写锁。这里走调用方的连接。

    记事失败也不能让备份本身看起来"没备份"：文件已经在盘上了，所以失败只写进
    detail，不抛异常。
    """
    path = Path(path)
    size = 0
    digest = ""
    try:
        if path.is_file():
            size = int(path.stat().st_size)
            digest = _sha256_file(path)
    except OSError as exc:
        digest = f"sha256 计算失败: {exc}"

    record: dict[str, Any] = {
        "id": None, "kind": "manual", "filename": path.name, "size": size,
        "sha256": digest, "ok": 1, "detail": "手动备份成功",
        "at": db.now_iso(),
    }
    try:
        _ensure_backup_log_table(conn)
        cur = conn.execute(
            """
            INSERT INTO backup_log (kind, filename, size, sha256, ok, detail, at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (record["kind"], record["filename"], record["size"], record["sha256"],
             record["ok"], record["detail"], record["at"]),
        )
        record["id"] = int(cur.lastrowid)
        if actor:
            audit.log(conn, actor, "backup", "backup_log", record["id"], None, record)
    except Exception as log_exc:  # noqa: BLE001 - 记事失败不该让备份看起来失败
        record["ok"] = 0
        record["detail"] = f"手动备份已落盘，但写 backup_log 失败: {log_exc}"
    return record
