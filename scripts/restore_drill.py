#!/usr/bin/env python3
"""CLI for scheduled restore drills (cron / systemd timer).

Environment variables:
- MFG_DB_PATH: SQLite database file path (default: mfg.db)
- MFG_BACKUP_DIR: local backup directory (default: <db_dir>/backups)

Runs PRAGMA integrity_check + db.init_db migration + core table row counts on a
temporary copy of the latest backup without modifying the live database or backup file.
Exits 0 on success (ok=1), 1 on failure (ok=0).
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


def main() -> int:
    db_raw = os.environ.get("MFG_DB_PATH", "").strip()
    db_path = Path(db_raw) if db_raw else Path(db.DEFAULT_DB_PATH)

    backup_raw = os.environ.get("MFG_BACKUP_DIR", "").strip()
    backup_dir = Path(backup_raw) if backup_raw else db_path.parent / "backups"

    result = backup.run_restore_drill(db_path=db_path, backup_dir=backup_dir)
    ok = int(result.get("ok", 0)) == 1
    stream = sys.stdout if ok else sys.stderr
    print(json.dumps(result, ensure_ascii=False), file=stream)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
