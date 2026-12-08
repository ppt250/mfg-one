"""演示数据：8 个月的经营历史，用于体验报表口径（不参与生产链路）。

存在的理由：新库只有一张示范订单，报表全是空态，看不出系统能回答什么问题。
这个模块能在任意库上一键生成一套自洽的历史单据，也能一键清除。

安全边界（写进代码，不靠口头约定）：
- 所有单据号带 `-D` 前缀、主数据编码以 `DEMO-` 开头，清除时只删这些，绝不碰真实单据；
- 余额永远由流水重算，不手写 stock_balances；
- 写完自检「余额 = 流水汇总」「无负库存」「无超发」「无超收」，任何一条不过就报错。

CLI 见 scripts/seed-bi-demo.py；界面入口在「系统管理」页（仅 admin）。
"""

from __future__ import annotations

import random
import sqlite3
from datetime import date, datetime, timedelta
from typing import Any

import db
import finance

PREFIX = "D"
FINISHED = [
    ("DEMO-FG-01", "减速机壳体", "ADC12", "台", 12800, 26000),
    ("DEMO-FG-02", "液压阀体", "QT450", "台", 18600, 38000),
    ("DEMO-FG-03", "齿轮箱端盖", "HT250", "台", 7400, 16800),
]
RAW = [
    ("DEMO-RM-01", "铝合金锭", "ADC12", "kg", 2400),
    ("DEMO-RM-02", "高强螺栓", "M8x30", "pcs", 45),
    ("DEMO-RM-03", "球墨铸铁", "QT450", "kg", 1150),
    ("DEMO-RM-04", "灰口铸铁", "HT250", "kg", 980),
]
CUSTOMERS = [
    # 演示客户不能和种子客户重名：客户排行会按 id 分成两行，同名的两行看着像 bug。
    ("DEMO-C-01", "华东装备（苏州）有限公司", "张明"),
    ("DEMO-C-02", "南方精工传动股份", "李强"),
    ("DEMO-C-03", "中原重工机械厂", "王磊"),
    ("DEMO-C-04", "滨海自动化设备", "陈静"),
    ("DEMO-C-05", "西北能源装备", "刘洋"),
]
SUPPLIERS = [("DEMO-S-01", "江苏金属材料"), ("DEMO-S-02", "宁波标准件"), ("DEMO-S-03", "河北铸造原料")]

CHUNK = 400  # 每月单量基数

_now = datetime.now
_counter: dict[str, int] = {}


def stamp(day: date, hour: int = 9, minute: int = 0) -> str:
    return f"{day.isoformat()}T{hour:02d}:{minute:02d}:00Z"


def doc_no(kind: str, day: date, seq: int) -> str:
    return f"{kind}-{PREFIX}{day:%y%m%d}-{seq:03d}"


def insert(conn: sqlite3.Connection, table: str, values: dict) -> int:
    columns = ", ".join(values)
    marks = ", ".join("?" for _ in values)
    cur = conn.execute(f"INSERT INTO {table} ({columns}) VALUES ({marks})", tuple(values.values()))
    return int(cur.lastrowid)


def add_money(base: int, ratio: float) -> int:
    """按分计价：保留到分，避免低值物料（几分钱一颗螺栓）被取整成 0。"""
    return max(1, int(round(base * ratio)))


def purge(conn: sqlite3.Connection) -> None:
    """只删 -D 前缀的演示单据，按外键顺序倒序。"""
    patterns = {
        "stock_balances": "1 = 1",  # 纯派生表，先清空，最后按流水重算
        "fin_payment_links": "payment_id IN (SELECT id FROM fin_payments WHERE no LIKE 'PM-D%')",
        "fin_payments": "no LIKE 'PM-D%'",
        "fin_costs": "work_order_id IN (SELECT id FROM work_orders WHERE no LIKE 'WO-D%')",
        "fin_receivables": "no LIKE 'RC-D%'",
        "fin_payables": "no LIKE 'PY-D%'",
        "delivery_lines": "delivery_id IN (SELECT id FROM deliveries WHERE no LIKE 'DN-D%')",
        "deliveries": "no LIKE 'DN-D%'",
        "stock_moves": "no LIKE 'SM-D%'",
        "work_order_reports": "work_order_id IN (SELECT id FROM work_orders WHERE no LIKE 'WO-D%')",
        "work_orders": "no LIKE 'WO-D%'",
        "prod_plans": "no LIKE 'PL-D%'",
        "sales_lines": "order_id IN (SELECT id FROM sales_orders WHERE no LIKE 'SO-D%')",
        "sales_orders": "no LIKE 'SO-D%'",
        "purchase_lines": "order_id IN (SELECT id FROM purchase_orders WHERE no LIKE 'PO-D%')",
        "purchase_orders": "no LIKE 'PO-D%'",
        "cases": "no LIKE 'NC-D%'",
        "inspections": "no LIKE 'QC-D%'",
        "items": "code LIKE 'DEMO-%'",
        "partners": "code LIKE 'DEMO-%'",
    }
    with db.atomic(conn):
        for table, where in patterns.items():
            conn.execute(f"DELETE FROM {table} WHERE {where}")
    rebuild_balances(conn)


def rebuild_balances(conn: sqlite3.Connection) -> None:
    """余额永远由流水重算，不手写余额。"""
    with db.atomic(conn):
        rows = conn.execute("""
            SELECT item_id, warehouse_id, SUM(qty) AS qty, MIN(created_at) AS first_at
            FROM stock_moves WHERE deleted_at IS NULL GROUP BY item_id, warehouse_id
        """).fetchall()
        conn.execute("DELETE FROM stock_balances")
        for row in rows:
            conn.execute("""
                INSERT INTO stock_balances (item_id, warehouse_id, qty, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
            """, (row["item_id"], row["warehouse_id"], db.round_qty(row["qty"] or 0),
                  row["first_at"] or db.now_iso(), db.now_iso()))


def audit_invariants(conn: sqlite3.Connection) -> list[str]:
    problems = []
    drift = conn.execute("""
        SELECT COUNT(*) FROM (
            SELECT b.item_id, b.qty,
                   COALESCE((SELECT SUM(m.qty) FROM stock_moves m
                             WHERE m.item_id = b.item_id AND m.warehouse_id = b.warehouse_id
                               AND m.deleted_at IS NULL), 0) AS moved
            FROM stock_balances b WHERE b.deleted_at IS NULL
        ) WHERE ABS(qty - moved) > 0.0001
    """).fetchone()[0]
    if drift:
        problems.append(f"{drift} 组库存余额与流水不一致")
    negative = conn.execute(
        "SELECT COUNT(*) FROM stock_balances WHERE deleted_at IS NULL AND qty < 0"
    ).fetchone()[0]
    if negative:
        problems.append(f"{negative} 组库存余额为负")
    shipped = conn.execute("""
        SELECT COUNT(*) FROM sales_lines sl
        WHERE sl.deleted_at IS NULL AND sl.shipped_qty > sl.qty + 0.0001
    """).fetchone()[0]
    if shipped:
        problems.append(f"{shipped} 行销售订单超发")
    paid = conn.execute("""
        SELECT COUNT(*) FROM fin_receivables
        WHERE deleted_at IS NULL AND paid_cents > amount_cents
    """).fetchone()[0]
    if paid:
        problems.append(f"{paid} 张应收的已收金额超过单据金额")
    ap_paid = conn.execute("""
        SELECT COUNT(*) FROM fin_payables
        WHERE deleted_at IS NULL AND paid_cents > amount_cents
    """).fetchone()[0]
    if ap_paid:
        problems.append(f"{ap_paid} 张应付的已付金额超过单据金额")
    for table, target_type, label in (
        ("fin_receivables", "receivable", "应收"),
        ("fin_payables", "payable", "应付"),
    ):
        link_drift = conn.execute(f"""
            SELECT COUNT(*) FROM {table} t
            WHERE t.deleted_at IS NULL AND t.status <> 'cancelled'
              AND t.paid_cents <> COALESCE((
                  SELECT SUM(l.amount_cents)
                  FROM fin_payment_links l
                  JOIN fin_payments p ON p.id = l.payment_id
                  WHERE l.target_type = ? AND l.target_id = t.id
                    AND l.deleted_at IS NULL
                    AND p.status = 'posted' AND p.deleted_at IS NULL
              ), 0)
        """, (target_type,)).fetchone()[0]
        if link_drift:
            problems.append(f"{link_drift} 张{label}的已核销金额与核销明细不一致")
    return problems


def seed(conn: sqlite3.Connection, months: int = 8, seed_value: int = 20261127) -> dict:
    random.seed(seed_value)
    today = date.today()
    first_month = today.replace(day=1)
    for _ in range(months - 1):
        first_month = (first_month - timedelta(days=1)).replace(day=1)

    wh = conn.execute("SELECT id FROM warehouses WHERE deleted_at IS NULL ORDER BY id LIMIT 1").fetchone()
    if wh is None:
        raise SystemExit("库里还没有仓库，先打开一次应用生成基础数据")
    warehouse_id = int(wh["id"])

    stats = {"months": 0, "orders": 0, "deliveries": 0, "purchase": 0,
             "work_orders": 0, "inspections": 0, "cases": 0, "payments": 0}

    item_ids: dict[str, int] = {}
    finished: list[tuple[int, str, int, int]] = []  # (id, code, cost, price)
    raw: list[tuple[int, int]] = []  # (id, cost)

    with db.atomic(conn):
        for code, name, spec, unit, cost, price in FINISHED:
            ident = insert(conn, "items", {
                "code": code, "name": name, "spec": spec, "material": spec, "unit": unit,
                "kind": "finished", "status": "active", "safety_stock": 5,
                "cost_cents": cost, "created_at": stamp(first_month), "updated_at": stamp(first_month),
            })
            item_ids[code] = ident
            finished.append((ident, code, cost, price))
        for code, name, spec, unit, cost in RAW:
            ident = insert(conn, "items", {
                "code": code, "name": name, "spec": spec, "material": spec, "unit": unit,
                "kind": "raw", "status": "active", "safety_stock": 50,
                "cost_cents": cost, "created_at": stamp(first_month), "updated_at": stamp(first_month),
            })
            item_ids[code] = ident
            raw.append((ident, cost))
        customers = []
        for code, name, contact in CUSTOMERS:
            customers.append(insert(conn, "partners", {
                "kind": "customer", "code": code, "name": name, "contact": contact,
                "phone": "", "created_at": stamp(first_month), "updated_at": stamp(first_month),
            }))
        suppliers = []
        for code, name in SUPPLIERS:
            suppliers.append(insert(conn, "partners", {
                "kind": "supplier", "code": code, "name": name, "contact": "",
                "phone": "", "created_at": stamp(first_month), "updated_at": stamp(first_month),
            }))

        # 呆滞料：只进不出，最后一条流水在 5 个月前
        slow_item = insert(conn, "items", {
            "code": "DEMO-RM-99", "name": "老旧型号铸件（呆滞）", "spec": "旧图号",
            "material": "HT200", "unit": "kg", "kind": "raw", "status": "inactive",
            "safety_stock": 0, "cost_cents": 1500,
            "created_at": stamp(first_month), "updated_at": stamp(first_month),
        })
        slow_day = first_month + timedelta(days=10)

        seq = {"SO": 0, "DN": 0, "PO": 0, "WO": 0, "PL": 0, "RC": 0, "PY": 0,
               "PM": 0, "SM": 0, "QC": 0, "NC": 0}

        def next_no(kind: str, day: date) -> str:
            seq[kind] += 1
            return doc_no(kind, day, seq[kind])

        def move(day: date, kind: str, item_id: int, qty: float, ref_type: str,
                 ref_id: int | None, note: str = "") -> None:
            insert(conn, "stock_moves", {
                "no": next_no("SM", day), "kind": kind, "item_id": item_id,
                "warehouse_id": warehouse_id, "qty": db.round_qty(qty), "lot_no": None,
                "ref_type": ref_type, "ref_id": ref_id, "note": note,
                "created_at": stamp(day, 10), "updated_at": stamp(day, 10),
            })

        # 期初库存：让后续领料与发货永远有货可出，余额不会变负
        opening_day = first_month
        for item_id, _code, _cost, _price in finished:
            move(opening_day, "adjust", item_id, 120, "opening", None, "期初成品库存")
        for raw_item, _cost in raw:
            move(opening_day, "adjust", raw_item, 400, "opening", None, "期初原料库存")
        move(slow_day, "in_purchase", slow_item, 2000, "opening", None, "期初呆滞库存")

        month_start = first_month
        for month_index in range(months):
            stats["months"] += 1
            year, month = month_start.year, month_start.month
            if month == 12:
                next_month = date(year + 1, 1, 1)
            else:
                next_month = date(year, month + 1, 1)
            month_end = min(next_month - timedelta(days=1), today)
            if month_start > today:
                break
            is_current = month_index == months - 1

            # ---- 采购：每月为每种原料补货，数量按当月领料 1.25 倍
            month_orders = 3 if is_current else random.randint(3, 5)
            planned_wo = []
            for _ in range(month_orders):
                item = random.choice(finished)
                qty = float(random.choice((8, 12, 16, 20, 24, 30)))
                planned_wo.append((item, qty))

            need = {item_id: 0.0 for item_id, _ in raw}
            for (item_id, code, cost, price), qty in planned_wo:
                need[raw[0][0]] += qty * 2.5
                need[raw[1][0]] += qty * 8
                need[raw[2][0]] += qty * 1.2
            for raw_item, cost in raw:
                qty = round(need[raw_item] * 1.25 + random.uniform(10, 40), 1)
                order_day = month_start + timedelta(days=random.randint(1, 6))
                if order_day > today:
                    order_day = today
                supplier = random.choice(suppliers)
                po = insert(conn, "purchase_orders", {
                    "no": next_no("PO", order_day), "supplier_id": supplier,
                    "order_date": order_day.isoformat(), "status": "received",
                    "created_at": stamp(order_day), "updated_at": stamp(order_day),
                })
                price = add_money(cost, 1.0)
                insert(conn, "purchase_lines", {
                    "order_id": po, "item_id": raw_item, "qty": qty, "price_cents": price,
                    "received_qty": qty, "created_at": stamp(order_day), "updated_at": stamp(order_day),
                })
                receive_day = order_day + timedelta(days=random.randint(2, 8))
                if receive_day > today:
                    receive_day = today
                move(receive_day, "in_purchase", raw_item, qty, "purchase_order", po, "采购入库")
                payable = int(round(qty * price))
                due = receive_day + timedelta(days=30)
                pay_ratio = 1.0 if not is_current else random.choice((0.0, 0.6, 1.0))
                payable_id = insert(conn, "fin_payables", {
                    "no": next_no("PY", receive_day), "partner_id": supplier,
                    "source_type": "purchase_order", "source_id": po,
                    "source_no": f"PO{po}", "amount_cents": payable,
                    "paid_cents": 0,
                    "due_date": due.isoformat(),
                    "status": "open",
                    "memo": "采购入库应付", "created_at": stamp(receive_day),
                    "updated_at": stamp(receive_day),
                })
                paid_amount = payable if pay_ratio >= 1 else int(payable * pay_ratio)
                if paid_amount > 0:
                    pay_day = min(receive_day + timedelta(days=random.randint(10, 40)), today)
                    payment_id = insert(conn, "fin_payments", {
                        "no": next_no("PM", pay_day), "kind": "payment", "partner_id": supplier,
                        "amount_cents": paid_amount, "method": "bank",
                        "pay_date": pay_day.isoformat(), "memo": "付供应商货款",
                        "status": "posted", "created_at": stamp(pay_day), "updated_at": stamp(pay_day),
                    })
                    insert(conn, "fin_payment_links", {
                        "payment_id": payment_id, "target_type": "payable",
                        "target_id": payable_id, "amount_cents": paid_amount,
                        "created_at": stamp(pay_day), "updated_at": stamp(pay_day),
                    })
                    finance.refresh_status(conn, "payable", payable_id)
                    stats["payments"] += 1
                stats["purchase"] += 1

            # ---- 生产：工单 + 计划 + 报工 + 成本
            for (item_id, code, cost, price), qty in planned_wo:
                start_day = month_start + timedelta(days=random.randint(3, 8))
                due_day = start_day + timedelta(days=random.randint(10, 18))
                if start_day > today:
                    start_day = today
                on_time = random.random() > 0.18
                finish_day = due_day - timedelta(days=random.randint(0, 4)) if on_time \
                    else due_day + timedelta(days=random.randint(1, 6))
                if is_current:
                    status = random.choice(("in_progress", "in_progress", "completed"))
                else:
                    status = "completed" if random.random() > 0.06 else "in_progress"
                done_qty = qty if status == "completed" else round(qty * random.uniform(0.2, 0.8), 1)
                finish_day = min(finish_day, today)

                plan = insert(conn, "prod_plans", {
                    "no": next_no("PL", start_day), "sales_order_id": None,
                    "item_id": item_id, "qty": qty, "start_date": start_day.isoformat(),
                    "due_date": due_day.isoformat(),
                    "status": "done" if status == "completed" else "released",
                    "created_at": stamp(start_day), "updated_at": stamp(finish_day if status == "completed" else start_day),
                })
                wo = insert(conn, "work_orders", {
                    "no": next_no("WO", start_day), "plan_id": plan, "item_id": item_id,
                    "qty": qty, "done_qty": done_qty, "assignee": random.choice(("张工", "李工", "王工")),
                    "status": status, "created_at": stamp(start_day),
                    "updated_at": stamp(finish_day if status == "completed" else start_day),
                    "drawing_no_snapshot": "", "drawing_version_snapshot": "", "routing_version": "",
                })
                stats["work_orders"] += 1
                for raw_item, per_unit in ((raw[0][0], 2.5), (raw[1][0], 8.0), (raw[2][0], 1.2)):
                    move(start_day + timedelta(days=1), "out_prod", raw_item,
                         -round(done_qty * per_unit, 1), "work_order", wo, "生产领料")
                hours = round(done_qty * random.uniform(0.6, 1.1), 2)
                insert(conn, "work_order_reports", {
                    "work_order_id": wo, "qty": done_qty, "hours": hours,
                    "reported_date": (start_day + timedelta(days=2)).isoformat(),
                    "actor": "seed", "note": "", "created_at": stamp(start_day, 15),
                    "updated_at": stamp(start_day, 15),
                })
                if status == "completed":
                    move(finish_day, "in_prod", item_id, done_qty, "work_order", wo, "完工入库")
                    material = int(round(done_qty * 2.5 * raw[0][1] + done_qty * 8 * raw[1][1]
                                        + done_qty * 1.2 * raw[2][1]))
                    labor = int(round(hours * 8000))
                    overhead = int(round(material * 0.15))
                    total = material + labor + overhead
                    insert(conn, "fin_costs", {
                        "work_order_id": wo, "material_cents": material, "labor_cents": labor,
                        "overhead_cents": overhead, "total_cents": total,
                        "unit_cost_cents": int(round(total / done_qty)) if done_qty else 0,
                        "qty": done_qty, "computed_at": stamp(finish_day, 17),
                        "created_at": stamp(finish_day, 17), "updated_at": stamp(finish_day, 17),
                    })

            # ---- 销售：订单 -> 发货 -> 应收 -> 回款
            for order_index in range(month_orders):
                order_day = month_start + timedelta(days=random.randint(1, 20))
                if order_day > today:
                    order_day = today
                due_day = order_day + timedelta(days=random.randint(15, 30))
                customer = random.choice(customers)
                so = insert(conn, "sales_orders", {
                    "no": next_no("SO", order_day), "customer_id": customer,
                    "order_date": order_day.isoformat(), "due_date": due_day.isoformat(),
                    "status": "shipped", "created_at": stamp(order_day),
                    "updated_at": stamp(order_day),
                })
                stats["orders"] += 1
                lines = []
                for _ in range(random.choice((1, 1, 2))):
                    item_id, code, cost, price = random.choice(finished)
                    qty = float(random.choice((6, 8, 10, 12, 15, 20)))
                    price_cents = add_money(price, random.uniform(0.92, 1.12))
                    line = insert(conn, "sales_lines", {
                        "order_id": so, "item_id": item_id, "qty": qty,
                        "price_cents": price_cents, "shipped_qty": 0.0,
                        "created_at": stamp(order_day), "updated_at": stamp(order_day),
                    })
                    lines.append((line, item_id, qty, price_cents))

                # 当前月留一部分订单尚未发货，让"在制/未发货"有真实存在
                if is_current and random.random() < 0.45:
                    conn.execute("UPDATE sales_orders SET status = 'planned' WHERE id = ?", (so,))
                    continue

                late = random.random() < 0.2
                ship_day = due_day + timedelta(days=random.randint(1, 7)) if late \
                    else order_day + timedelta(days=random.randint(3, max(4, (due_day - order_day).days)))
                ship_day = min(ship_day, today)
                delivery = insert(conn, "deliveries", {
                    "no": next_no("DN", ship_day), "order_id": so, "warehouse_id": warehouse_id,
                    "status": "posted", "created_at": stamp(ship_day, 14),
                    "updated_at": stamp(ship_day, 14),
                })
                stats["deliveries"] += 1
                amount = 0
                for line, item_id, qty, price_cents in lines:
                    insert(conn, "delivery_lines", {
                        "delivery_id": delivery, "sales_line_id": line, "item_id": item_id,
                        "qty": qty, "created_at": stamp(ship_day, 14), "updated_at": stamp(ship_day, 14),
                    })
                    conn.execute("UPDATE sales_lines SET shipped_qty = ? WHERE id = ?", (qty, line))
                    move(ship_day, "out_ship", item_id, -qty, "delivery", delivery, "发货出库")
                    amount += int(round(qty * price_cents))

                ar_due = ship_day + timedelta(days=random.choice((30, 45, 60, 75)))
                ratio = 1.0 if not is_current else random.choice((0.0, 0.3, 1.0))
                if not is_current and random.random() < 0.08:
                    ratio = 0.0  # 故意留几笔未收，让账龄和逾期有数
                receivable = insert(conn, "fin_receivables", {
                    "no": next_no("RC", ship_day), "partner_id": customer,
                    "source_type": "delivery", "source_id": delivery,
                    "source_no": f"DN{delivery}", "amount_cents": amount,
                    "paid_cents": 0, "due_date": ar_due.isoformat(),
                    "status": "open",
                    "memo": "发货应收", "created_at": stamp(ship_day),
                    "updated_at": stamp(ship_day),
                })
                recv_amount = amount if ratio >= 1 else int(amount * ratio)
                if recv_amount > 0:
                    pay_day = min(ship_day + timedelta(days=random.randint(20, 70)), today)
                    payment = insert(conn, "fin_payments", {
                        "no": next_no("PM", pay_day), "kind": "receipt", "partner_id": customer,
                        "amount_cents": recv_amount, "method": random.choice(("bank", "bank", "cash")),
                        "pay_date": pay_day.isoformat(), "memo": "客户回款",
                        "status": "posted", "created_at": stamp(pay_day), "updated_at": stamp(pay_day),
                    })
                    insert(conn, "fin_payment_links", {
                        "payment_id": payment, "target_type": "receivable",
                        "target_id": receivable, "amount_cents": recv_amount,
                        "created_at": stamp(pay_day), "updated_at": stamp(pay_day),
                    })
                    finance.refresh_status(conn, "receivable", receivable)
                    stats["payments"] += 1

            # ---- 质量：检验 + 不合格案件
            for _ in range(3 if is_current else random.randint(3, 5)):
                day = month_start + timedelta(days=random.randint(1, 25))
                if day > today:
                    day = today
                item_id, code, cost, price = random.choice(finished)
                fail = random.random() < 0.12
                qc = insert(conn, "inspections", {
                    "no": next_no("QC", day), "kind": random.choice(("iqc", "fqc", "fqc")),
                    "ref_type": "work_order", "ref_id": None, "item_id": item_id,
                    "qty": float(random.choice((8, 12, 20))),
                    "result": "fail" if fail else "pass",
                    "inspector": random.choice(("检验员甲", "检验员乙")),
                    "created_at": stamp(day, 16), "updated_at": stamp(day, 16),
                })
                stats["inspections"] += 1
                if fail:
                    closed = random.random() < 0.35
                    ring = 8 if closed else random.randint(1, 5)
                    close_day = min(day + timedelta(days=random.randint(3, 25)), today)
                    insert(conn, "cases", {
                        "no": next_no("NC", day), "source_inspection_id": qc,
                        "title": f"{code} 检验不合格", "ring": ring,
                        "status": "closed" if closed else "open",
                        "owner": random.choice(("质量部", "生产部")),
                        "cost_cents": random.choice((0, 32000, 86000, 150000)),
                        "created_at": stamp(day, 17),
                        "updated_at": stamp(close_day if closed else day, 17),
                    })
                    stats["cases"] += 1

            month_start = next_month

    rebuild_balances(conn)
    return stats


def present(conn: sqlite3.Connection) -> dict[str, int]:
    """当前库里还有多少演示数据（界面据此决定显示「生成」还是「清除」）。"""
    items = conn.execute(
        "SELECT COUNT(*) FROM items WHERE code LIKE 'DEMO-%' AND deleted_at IS NULL"
    ).fetchone()[0]
    orders = conn.execute(
        "SELECT COUNT(*) FROM sales_orders WHERE no LIKE 'SO-D%' AND deleted_at IS NULL"
    ).fetchone()[0]
    return {"items": int(items), "orders": int(orders)}


def summary(conn: sqlite3.Connection) -> dict[str, int]:
    """演示数据的规模，写在系统管理页上让人心里有数。"""
    def count(sql: str) -> int:
        return int(conn.execute(sql).fetchone()[0] or 0)

    return {
        "orders": count("SELECT COUNT(*) FROM sales_orders WHERE no LIKE 'SO-D%'"),
        "deliveries": count("SELECT COUNT(*) FROM deliveries WHERE no LIKE 'DN-D%'"),
        "purchases": count("SELECT COUNT(*) FROM purchase_orders WHERE no LIKE 'PO-D%'"),
        "work_orders": count("SELECT COUNT(*) FROM work_orders WHERE no LIKE 'WO-D%'"),
        "payments": count("SELECT COUNT(*) FROM fin_payments WHERE no LIKE 'PM-D%'"),
        "cases": count("SELECT COUNT(*) FROM cases WHERE no LIKE 'NC-D%'"),
    }
