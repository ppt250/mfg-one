#!/usr/bin/env python3
"""CLI for scheduled automatic backups (cron / systemd timer).

Environment variables:
- MFG_DB_PATH: SQLite database file path (default: mfg.db)
- MFG_BACKUP_DIR: local backup directory (default: <db_dir>/backups)
- MFG_OFFSITE_DIR: optional offsite directory for SHA-256 verified copy
- MFG_BACKUP_KEEP: retention count for auto-* backups (default: 14)

Exits 0 on success (ok=1), 1 on failure (ok=0 or invalid configuration).
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import backup
import db


def _resolve_env() -> tuple[Path, Path, Path | None, int | str]:
    db_raw = os.environ.get("MFG_DB_PATH", "").strip()
    db_path = Path(db_raw) if db_raw else Path(db.DEFAULT_DB_PATH)

    backup_raw = os.environ.get("MFG_BACKUP_DIR", "").strip()
    backup_dir = Path(backup_raw) if backup_raw else db_path.parent / "backups"

    offsite_raw = os.environ.get("MFG_OFFSITE_DIR", "").strip()
    offsite_dir = Path(offsite_raw) if offsite_raw else None

    keep_raw = os.environ.get("MFG_BACKUP_KEEP", "").strip()
    keep: int | str = 14 if not keep_raw else keep_raw

    return db_path, backup_dir, offsite_dir, keep


def main() -> int:
    db_path, backup_dir, offsite_dir, keep = _resolve_env()

    result = backup.run_auto_backup(
        db_path=db_path,
        backup_dir=backup_dir,
        offsite_dir=offsite_dir,
        keep=keep,
        actor="auto",
    )
    ok = int(result.get("ok", 0)) == 1
    stream = sys.stdout if ok else sys.stderr
    print(json.dumps(result, ensure_ascii=False), file=stream)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
