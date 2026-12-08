#!/usr/bin/env python3
"""演示数据 CLI（真正的实现在 demo_data.py，界面入口在「系统管理」页）。

只往本地演示库写数据，单据号带 -D 前缀，写完自检余额与流水一致。

用法：
    python3 scripts/seed-bi-demo.py                 # 写 MFG_DB_PATH 或 mfg.db
    python3 scripts/seed-bi-demo.py --check         # 只自检，不写
    python3 scripts/seed-bi-demo.py --purge         # 删掉所有 -D 演示单据
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import db  # noqa: E402
import demo_data  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="生成经营分析演示数据")
    parser.add_argument("--db", default=None, help="数据库路径（默认 MFG_DB_PATH 或 mfg.db）")
    parser.add_argument("--months", type=int, default=8)
    parser.add_argument("--purge", action="store_true", help="删除全部 -D 演示单据")
    parser.add_argument("--check", action="store_true", help="只做不变式自检")
    args = parser.parse_args()

    target = args.db or os.getenv("MFG_DB_PATH") or str(ROOT / "mfg.db")
    conn: sqlite3.Connection = db.connect(target)
    try:
        if args.purge:
            demo_data.purge(conn)
            print("已清除演示单据，余额已按流水重算")
            return 0
        if args.check:
            problems = demo_data.audit_invariants(conn)
            print("自检通过" if not problems else "发现问题：" + "；".join(problems))
            return 0 if not problems else 1
        if demo_data.present(conn)["items"]:
            print("演示数据已存在；先运行 --purge 再重新生成")
            return 0
        stats = demo_data.seed(conn, months=max(1, min(args.months, 24)))
        print("生成完成：" + "，".join(f"{key} {value}" for key, value in stats.items()))
        problems = demo_data.audit_invariants(conn)
        if problems:
            print("自检发现问题：" + "；".join(problems))
            return 1
        print("自检通过：余额与流水一致，无负库存、无超发、无超收")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
