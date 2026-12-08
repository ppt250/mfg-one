"""经营分析报表：全部为只读聚合，不建任何汇总表或快照表。

设计原则（与库内既有三条硬约束一致）：
1. 报表里的每个数字都能回溯到源单据（发货单行、收付款、成本归集、检验记录）。
   不落汇总表，就不会出现"报表数和单据数对不上"的第二套真身。
2. 金额一律用整数分，数量用 REAL 并按库内口径 round_qty 处理。
3. 时间口径写进每个报表的 notes，页面和 CSV 导出共用同一份数据。

报表函数返回统一结构，页面渲染与 CSV 导出都消费它：
    {"key", "title", "range", "kpis", "tables", "trend", "notes"}
    kpi:    {"label", "value", "kind": money|qty|count|pct, "note"}
    table:  {"title", "headers", "rows", "numeric": [...], "money": [...], "bar": idx|None}
    钻取:   table 可选 "drill": {列号: [与 rows 等长的链接列表]}；空串表示该行不钻。
            链接必须落到「能复现同一口径」的页面，否则报表和明细就是两套数。
            CSV 导出不看 drill，导出来的仍是纯数据。
"""

from __future__ import annotations

import sqlite3
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Any
from urllib.parse import urlencode

import db
import finance
import stock


def _unit_cost_cents(total_cents: int, qty: Any) -> int:
    """按 Decimal + ROUND_HALF_UP 计算单位成本（分），与 finance.compute_cost 同口径。"""
    qty_dec = qty if isinstance(qty, Decimal) else Decimal(str(qty or 0))
    if qty_dec <= 0:
        return 0
    return int((Decimal(int(total_cents)) / qty_dec).quantize(Decimal("1"), rounding=ROUND_HALF_UP))

VIEWS: tuple[tuple[str, str], ...] = (
    ("overview", "经营总览"),
    ("sales", "销售"),
    ("cost", "成本"),
    ("inventory", "库存"),
    ("production", "生产"),
    ("quality", "质量"),
)

VIEW_KEYS = tuple(key for key, _ in VIEWS)
MAX_SPAN_DAYS = 366 * 5


# ---------------------------------------------------------------- 区间解析


def _parse_day(raw: str) -> str:
    try:
        return date.fromisoformat(str(raw).strip()).isoformat()
    except (TypeError, ValueError) as error:
        raise ValueError("日期格式应为 YYYY-MM-DD") from error


def preset_range(name: str, today: date) -> tuple[str, str]:
    """本日/本月/上月/本季/今年/近12月的自然区间。"""
    first = today.replace(day=1)
    if name == "month":
        return first.isoformat(), today.isoformat()
    if name == "last_month":
        end = first - timedelta(days=1)
        return end.replace(day=1).isoformat(), end.isoformat()
    if name == "quarter":
        start = first.replace(month=(first.month - 1) // 3 * 3 + 1)
        return start.isoformat(), today.isoformat()
    if name == "year":
        return today.replace(month=1, day=1).isoformat(), today.isoformat()
    if name == "12m":
        start = (first.replace(day=1) - timedelta(days=365)).replace(day=1)
        return start.isoformat(), today.isoformat()
    raise ValueError("未知区间")


def parse_range(query: dict[str, str], today: date | None = None) -> tuple[str, str]:
    """解析 from/to；缺省为本月 1 日到今天。非法区间直接拒绝，不猜。"""
    today = today or date.fromisoformat(db.today_iso())
    start_raw = (query.get("from") or "").strip()
    end_raw = (query.get("to") or "").strip()
    if not start_raw and not end_raw and (query.get("range") or "").strip():
        return preset_range(query["range"].strip(), today)
    start = _parse_day(start_raw) if start_raw else today.replace(day=1).isoformat()
    end = _parse_day(end_raw) if end_raw else today.isoformat()
    if start > end:
        raise ValueError("开始日期不能晚于结束日期")
    if (date.fromisoformat(end) - date.fromisoformat(start)).days > MAX_SPAN_DAYS:
        raise ValueError("统计区间不能超过 5 年")
    return start, end


# ---------------------------------------------------------------- 基础查询


def _scalar(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> int:
    row = conn.execute(sql, params).fetchone()
    return int(row[0] or 0)


def _value(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> float:
    row = conn.execute(sql, params).fetchone()
    return float(row[0] or 0)


def _rows(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
    return [dict(row) for row in conn.execute(sql, params).fetchall()]


def _months_back(count: int, today: date) -> list[str]:
    months: list[str] = []
    year, month = today.year, today.month
    for _ in range(count):
        months.append(f"{year:04d}-{month:02d}")
        month -= 1
        if month == 0:
            year, month = year - 1, 12
    return list(reversed(months))


def _label(month: str) -> str:
    """跨年时只写“1月”会歧义，统一写成 25/12 这种年月。"""
    return f"{month[2:4]}/{month[5:7]}"


# ---------------------------------------------------------------- 口径查询


def _ordered_cents(conn: sqlite3.Connection, start: str, end: str) -> int:
    return _scalar(conn, """
        SELECT COALESCE(SUM(CAST(ROUND(sl.qty * sl.price_cents) AS INTEGER)), 0)
        FROM sales_lines sl JOIN sales_orders so ON so.id = sl.order_id
        WHERE sl.deleted_at IS NULL AND so.deleted_at IS NULL
          AND so.status <> 'cancelled' AND so.order_date BETWEEN ? AND ?
    """, (start, end))


def _delivered_cents(conn: sqlite3.Connection, start: str, end: str) -> int:
    """发货额 = 已过账发货行 × 销售订单行单价（无来源订单行的发货行不计入，见 data_quality）。"""
    return _scalar(conn, """
        SELECT COALESCE(SUM(CAST(ROUND(dl.qty * sl.price_cents) AS INTEGER)), 0)
        FROM deliveries d
        JOIN sales_orders so ON so.id = d.order_id AND so.deleted_at IS NULL
        JOIN delivery_lines dl ON dl.delivery_id = d.id AND dl.deleted_at IS NULL
        JOIN sales_lines sl ON sl.id = dl.sales_line_id AND sl.deleted_at IS NULL
        WHERE d.deleted_at IS NULL AND d.status = 'posted'
          AND substr(d.created_at, 1, 10) BETWEEN ? AND ?
    """, (start, end))


def _payment_cents(conn: sqlite3.Connection, kind: str, start: str, end: str) -> int:
    return _scalar(conn, """
        SELECT COALESCE(SUM(amount_cents), 0) FROM fin_payments
        WHERE deleted_at IS NULL AND status = 'posted' AND kind = ?
          AND pay_date BETWEEN ? AND ?
    """, (kind, start, end))


def _purchase_cents(conn: sqlite3.Connection, start: str, end: str) -> int:
    return _scalar(conn, """
        SELECT COALESCE(SUM(CAST(ROUND(pl.qty * pl.price_cents) AS INTEGER)), 0)
        FROM purchase_lines pl JOIN purchase_orders po ON po.id = pl.order_id
        WHERE pl.deleted_at IS NULL AND po.deleted_at IS NULL
          AND po.status <> 'cancelled' AND po.order_date BETWEEN ? AND ?
    """, (start, end))


def _cost_cents(conn: sqlite3.Connection, start: str, end: str) -> int:
    return _scalar(conn, """
        SELECT COALESCE(SUM(c.total_cents), 0)
        FROM fin_costs c
        JOIN work_orders w ON w.id = c.work_order_id AND w.deleted_at IS NULL
        WHERE c.deleted_at IS NULL AND substr(c.computed_at, 1, 10) BETWEEN ? AND ?
    """, (start, end))


def _inventory_value(conn: sqlite3.Connection) -> int:
    return _scalar(conn, """
        SELECT COALESCE(SUM(CAST(ROUND(b.qty * i.cost_cents) AS INTEGER)), 0)
        FROM stock_balances b
        JOIN items i ON i.id = b.item_id AND i.deleted_at IS NULL
        JOIN warehouses w ON w.id = b.warehouse_id AND w.deleted_at IS NULL
        WHERE b.deleted_at IS NULL AND b.qty > 0
    """)


def _open_wo_count(conn: sqlite3.Connection) -> int:
    return _scalar(conn, """
        SELECT COUNT(*) FROM work_orders
        WHERE deleted_at IS NULL AND status IN ('released', 'in_progress')
    """)


def trend(conn: sqlite3.Connection, months: int = 12, today: date | None = None) -> list[dict[str, Any]]:
    """近 N 个月的下单/发货/回款/成本，缺月补 0，保证折线连续而不是断档。"""
    today = today or date.fromisoformat(db.today_iso())
    keys = _months_back(months, today)
    start = f"{keys[0]}-01"

    def bucket(sql: str) -> dict[str, int]:
        return {
            row["m"]: int(row["v"] or 0)
            for row in conn.execute(sql, (start,)).fetchall()
        }

    ordered = bucket("""
        SELECT substr(so.order_date, 1, 7) AS m,
               COALESCE(SUM(CAST(ROUND(sl.qty * sl.price_cents) AS INTEGER)), 0) AS v
        FROM sales_lines sl JOIN sales_orders so ON so.id = sl.order_id
        WHERE sl.deleted_at IS NULL AND so.deleted_at IS NULL AND so.status <> 'cancelled'
          AND so.order_date >= ? GROUP BY m
    """)
    delivered = bucket("""
        SELECT substr(d.created_at, 1, 7) AS m,
               COALESCE(SUM(CAST(ROUND(dl.qty * sl.price_cents) AS INTEGER)), 0) AS v
        FROM deliveries d
        JOIN sales_orders so ON so.id = d.order_id AND so.deleted_at IS NULL
        JOIN delivery_lines dl ON dl.delivery_id = d.id AND dl.deleted_at IS NULL
        JOIN sales_lines sl ON sl.id = dl.sales_line_id AND sl.deleted_at IS NULL
        WHERE d.deleted_at IS NULL AND d.status = 'posted' AND d.created_at >= ?
        GROUP BY m
    """)
    received = bucket("""
        SELECT substr(pay_date, 1, 7) AS m, COALESCE(SUM(amount_cents), 0) AS v
        FROM fin_payments
        WHERE deleted_at IS NULL AND status = 'posted' AND kind = 'receipt' AND pay_date >= ?
        GROUP BY m
    """)
    cost = bucket("""
        SELECT substr(c.computed_at, 1, 7) AS m, COALESCE(SUM(c.total_cents), 0) AS v
        FROM fin_costs c
        JOIN work_orders w ON w.id = c.work_order_id AND w.deleted_at IS NULL
        WHERE c.deleted_at IS NULL AND c.computed_at >= ? GROUP BY m
    """)
    return [
        {"month": key, "label": _label(key),
         "ordered": ordered.get(key, 0), "delivered": delivered.get(key, 0),
         "received": received.get(key, 0), "cost": cost.get(key, 0)}
        for key in keys
    ]


# ---------------------------------------------------------------- 数据完整度


def data_quality(conn: sqlite3.Connection) -> dict[str, Any]:
    """报表可信度自检：能算但算不准的地方，必须在页面上明说。"""
    uncosted = _scalar(conn, """
        SELECT COUNT(*) FROM work_orders w
        WHERE w.deleted_at IS NULL AND w.status = 'completed'
          AND NOT EXISTS (SELECT 1 FROM fin_costs c
                          WHERE c.work_order_id = w.id AND c.deleted_at IS NULL)
    """)
    zero_cost = _scalar(conn, """
        SELECT COUNT(*) FROM items i
        WHERE i.deleted_at IS NULL AND COALESCE(i.cost_cents, 0) = 0
          AND EXISTS (SELECT 1 FROM stock_balances b
                      WHERE b.item_id = i.id AND b.deleted_at IS NULL AND b.qty > 0)
    """)
    unlinked = _scalar(conn, """
        SELECT COUNT(*) FROM delivery_lines dl JOIN deliveries d ON d.id = dl.delivery_id
        WHERE dl.deleted_at IS NULL AND d.deleted_at IS NULL AND d.status = 'posted'
          AND dl.sales_line_id IS NULL
    """)
    drift = _scalar(conn, """
        SELECT COUNT(*) FROM (
            SELECT b.item_id, b.warehouse_id, b.qty,
                   COALESCE((SELECT SUM(m.qty) FROM stock_moves m
                             WHERE m.item_id = b.item_id AND m.warehouse_id = b.warehouse_id
                               AND m.deleted_at IS NULL), 0) AS moved
            FROM stock_balances b WHERE b.deleted_at IS NULL
        ) WHERE ABS(qty - moved) > 0.0001
    """)
    no_due = _scalar(conn, """
        SELECT COUNT(*) FROM fin_receivables
        WHERE deleted_at IS NULL AND status IN ('open', 'partial')
          AND (due_date IS NULL OR due_date = '')
    """)
    items = [
        {"label": "完工但未归集成本", "value": uncosted, "unit": "张工单",
         "note": "这些工单没有成本记录，成本报表里不会出现它们", "level": uncosted > 0},
        {"label": "缺标准成本且有库存", "value": zero_cost, "unit": "个物料",
         "note": "物料 cost_cents 为 0，库存金额会被低估", "level": zero_cost > 0},
        {"label": "发货行缺来源订单行", "value": unlinked, "unit": "行",
         "note": "无法取到单价，不计入发货额，收入会被低估", "level": unlinked > 0},
        {"label": "库存流水与余额不一致", "value": drift, "unit": "组",
         "note": "余额应由流水派生；不为 0 说明有数据被直接改过", "level": drift > 0},
        {"label": "未结应收缺到期日", "value": no_due, "unit": "张",
         "note": "缺到期日无法算逾期和账龄，会落进“未到期”", "level": no_due > 0},
    ]
    return {"items": items, "ok": not any(item["level"] for item in items)}


# ---------------------------------------------------------------- 各报表


def _kpi(label: str, value: Any, kind: str, note: str = "") -> dict[str, Any]:
    return {"label": label, "value": value, "kind": kind, "note": note}


def drill_url(path: str, **params: Any) -> str:
    """钻取链接：只带目标页本来就支持的查询参数，不新增路由。

    参数值一律转字符串，空值丢掉——宁可少带一个条件，也不要拼出 ?customer=None。
    """
    clean = {k: str(v) for k, v in params.items() if v is not None and str(v) != ""}
    query = urlencode(clean)
    return f"{path}?{query}" if query else path


def overview(conn: sqlite3.Connection, start: str, end: str) -> dict[str, Any]:
    today = date.fromisoformat(db.today_iso())
    s = finance.summary(conn)
    delivered = _delivered_cents(conn, start, end)
    received = _payment_cents(conn, "receipt", start, end)
    ordered = _ordered_cents(conn, start, end)
    purchased = _purchase_cents(conn, start, end)
    cost = _cost_cents(conn, start, end)
    quality = data_quality(conn)
    aged = finance.aging(conn, "receivable")

    kpis = [
        _kpi("本期发货额", delivered, "money", "已过账发货 × 订单行单价"),
        _kpi("本期回款", received, "money", "按收款日期，仅已过账簿"),
        _kpi("本期新签订单", ordered, "money", "按下单日期，不含已取消"),
        _kpi("应收余额", s["ar_cents"], "money", "时点值，截至今天"),
        _kpi("其中逾期", s["overdue_cents"], "money", f"时点值，到期日早于 {today.isoformat()}"),
        _kpi("库存资金占用", _inventory_value(conn), "money", "现存数量 × 物料标准成本"),
        _kpi("本期采购额", purchased, "money", "按下单日期"),
        _kpi("本期归集成本", cost, "money", "按成本归集日期"),
        _kpi("在制工单", _open_wo_count(conn), "count", "已释放 + 进行中"),
        _kpi("待归集成本的完工工单", quality["items"][0]["value"], "count", "成本报表的覆盖缺口"),
    ]
    tables = [
        {"title": "应收账龄（与财务页同口径）", "headers": ["账龄", "笔数", "金额"],
         "rows": [(b["label"], b["count"], b["cents"]) for b in aged],
         "numeric": (1, 2), "money": (2,), "bar": 2, "total": (1, 2),
         "drill": {0: [drill_url("/receivables", bucket=index) if b["count"] else ""
                       for index, b in enumerate(aged)]}},
        {"title": "近 12 个月分月对照",
         "headers": ["月份", "新签订单", "发货额", "回款", "归集成本"],
         "rows": [(p["label"], p["ordered"], p["delivered"], p["received"], p["cost"])
                  for p in trend(conn)
                  if p["ordered"] or p["delivered"] or p["received"] or p["cost"]],
         "numeric": (1, 2, 3, 4), "money": (1, 2, 3, 4), "bar": None},
    ]
    return {
        "key": "overview", "title": "经营总览", "range": (start, end), "kpis": kpis,
        "trend": {"points": trend(conn),
                  "series": [("发货额", "delivered"), ("回款", "received")],
                  "title": "近 12 个月发货与回款"},
        "tables": tables, "notes": [
            "金额类指标只有管理员与经理可见；本期指所选区间，时点指截至今天。",
            "发货额按发货单创建日期归月；回款按收款日期；新签订单按下单日期。",
            "不提供毛利率：成本只覆盖已归集工单，用它除全部发货额会算出虚高的毛利。",
        ],
        "quality": quality,
    }


def sales_report(conn: sqlite3.Connection, start: str, end: str) -> dict[str, Any]:
    ordered = _ordered_cents(conn, start, end)
    delivered = _delivered_cents(conn, start, end)
    received = _payment_cents(conn, "receipt", start, end)

    by_customer = _rows(conn, """
        SELECT p.id AS partner_id, p.name AS name, COUNT(DISTINCT so.id) AS orders,
               COALESCE(SUM(CAST(ROUND(sl.qty * sl.price_cents) AS INTEGER)), 0) AS cents
        FROM sales_orders so
        JOIN partners p ON p.id = so.customer_id
        JOIN sales_lines sl ON sl.order_id = so.id AND sl.deleted_at IS NULL
        WHERE so.deleted_at IS NULL AND so.status <> 'cancelled'
          AND so.order_date BETWEEN ? AND ?
        GROUP BY p.id ORDER BY cents DESC LIMIT 10
    """, (start, end))
    paid = {
        row["partner_id"]: int(row["cents"] or 0)
        for row in conn.execute("""
            SELECT partner_id, COALESCE(SUM(amount_cents), 0) AS cents
            FROM fin_payments
            WHERE deleted_at IS NULL AND status = 'posted' AND kind = 'receipt'
              AND pay_date BETWEEN ? AND ? GROUP BY partner_id
        """, (start, end)).fetchall()
    }
    by_item = _rows(conn, """
        SELECT i.code AS code, i.name AS name, SUM(sl.qty) AS qty,
               COALESCE(SUM(CAST(ROUND(sl.qty * sl.price_cents) AS INTEGER)), 0) AS cents
        FROM sales_lines sl
        JOIN sales_orders so ON so.id = sl.order_id
        JOIN items i ON i.id = sl.item_id
        WHERE sl.deleted_at IS NULL AND so.deleted_at IS NULL AND so.status <> 'cancelled'
          AND so.order_date BETWEEN ? AND ?
        GROUP BY i.id ORDER BY cents DESC LIMIT 10
    """, (start, end))
    delivery = conn.execute("""
        SELECT COUNT(*) AS total,
               SUM(CASE WHEN so.due_date <> '' THEN 1 ELSE 0 END) AS dated,
               SUM(CASE WHEN so.due_date <> '' AND substr(d.created_at, 1, 10) <= so.due_date
                        THEN 1 ELSE 0 END) AS on_time
        FROM deliveries d JOIN sales_orders so ON so.id = d.order_id AND so.deleted_at IS NULL
        WHERE d.deleted_at IS NULL AND d.status = 'posted'
          AND substr(d.created_at, 1, 10) BETWEEN ? AND ?
    """, (start, end)).fetchone()
    dated = int(delivery["dated"] or 0)
    on_time = int(delivery["on_time"] or 0)

    kpis = [
        _kpi("新签订单", ordered, "money", "按下单日期"),
        _kpi("发货额", delivered, "money", "按发货单日期"),
        _kpi("回款", received, "money", "按收款日期"),
        _kpi("发货单数", int(delivery["total"] or 0), "count"),
        _kpi("按期发货率", (on_time / dated * 100) if dated else 0.0, "pct",
             f"{on_time}/{dated} 单有到期日" if dated else "本期没有带到期日的发货"),
    ]
    span = {"from": start, "to": end}
    tables = [
        {"title": "客户排行（按订单额）", "headers": ["客户", "订单数", "订单额", "回款额"],
         "rows": [(r["name"], int(r["orders"]), int(r["cents"]), paid.get(r["partner_id"], 0))
                  for r in by_customer],
         "numeric": (1, 2, 3), "money": (2, 3), "bar": 2, "total": (1, 2, 3),
         # 点客户名进销售页，带的正是这张表的三个条件：客户 + 下单区间 + 不含已取消。
         "drill": {0: [drill_url("/sales", customer=r["partner_id"], **span) if r["cents"] else ""
                       for r in by_customer]}},
        {"title": "产品排行（按订单额）", "headers": ["编码", "名称", "数量", "订单额"],
         "rows": [(r["code"], r["name"], round(float(r["qty"] or 0), 2), int(r["cents"])) for r in by_item],
         "numeric": (2, 3), "money": (3,), "bar": 3, "total": (2, 3)},
    ]
    return {
        "key": "sales", "title": "销售分析", "range": (start, end), "kpis": kpis,
        "trend": {"points": trend(conn),
                  "series": [("新签订单", "ordered"), ("发货额", "delivered")],
                  "title": "近 12 个月订单与发货"},
        "tables": tables, "notes": [
            "客户回款按客户维度合并收付款记录，与订单额不是同一口径，不要求相等。",
            "按期发货 = 发货单日期不晚于销售订单到期日；无到期日的发货单不进分母。",
        ],
    }


def cost_report(conn: sqlite3.Connection, start: str, end: str) -> dict[str, Any]:
    total = _cost_cents(conn, start, end)
    material = _scalar(conn, """SELECT COALESCE(SUM(c.material_cents),0)
        FROM fin_costs c JOIN work_orders w ON w.id = c.work_order_id AND w.deleted_at IS NULL
        WHERE c.deleted_at IS NULL AND substr(c.computed_at,1,10) BETWEEN ? AND ?""", (start, end))
    labor = _scalar(conn, """SELECT COALESCE(SUM(c.labor_cents),0)
        FROM fin_costs c JOIN work_orders w ON w.id = c.work_order_id AND w.deleted_at IS NULL
        WHERE c.deleted_at IS NULL AND substr(c.computed_at,1,10) BETWEEN ? AND ?""", (start, end))
    overhead = _scalar(conn, """SELECT COALESCE(SUM(c.overhead_cents),0)
        FROM fin_costs c JOIN work_orders w ON w.id = c.work_order_id AND w.deleted_at IS NULL
        WHERE c.deleted_at IS NULL AND substr(c.computed_at,1,10) BETWEEN ? AND ?""", (start, end))
    cost_rows = _rows(conn, """
        SELECT i.id AS item_id, i.code AS code, i.name AS name,
               c.qty AS qty,
               c.material_cents AS material,
               c.labor_cents AS labor,
               c.overhead_cents AS overhead,
               c.total_cents AS total
        FROM fin_costs c
        JOIN work_orders w ON w.id = c.work_order_id AND w.deleted_at IS NULL
        JOIN items i ON i.id = w.item_id AND i.deleted_at IS NULL
        WHERE c.deleted_at IS NULL AND substr(c.computed_at, 1, 10) BETWEEN ? AND ?
    """, (start, end))
    by_item_map: dict[int, dict[str, Any]] = {}
    for row in cost_rows:
        item_id = int(row["item_id"])
        acc = by_item_map.setdefault(
            item_id,
            {
                "code": row["code"],
                "name": row["name"],
                "wos": 0,
                "qty_dec": Decimal("0"),
                "material": 0,
                "labor": 0,
                "overhead": 0,
                "total": 0,
            },
        )
        acc["wos"] += 1
        acc["qty_dec"] += Decimal(str(row["qty"] or 0))
        acc["material"] += int(row["material"] or 0)
        acc["labor"] += int(row["labor"] or 0)
        acc["overhead"] += int(row["overhead"] or 0)
        acc["total"] += int(row["total"] or 0)
    by_item = sorted(by_item_map.values(), key=lambda r: r["total"], reverse=True)
    detail = _rows(conn, """
        SELECT w.id AS wo_id, w.no AS wo_no, i.name AS item_name, c.qty AS qty,
               c.material_cents AS material, c.labor_cents AS labor,
               c.overhead_cents AS overhead, c.total_cents AS total,
               c.unit_cost_cents AS unit, substr(c.computed_at, 1, 10) AS at
        FROM fin_costs c
        JOIN work_orders w ON w.id = c.work_order_id AND w.deleted_at IS NULL
        JOIN items i ON i.id = w.item_id AND i.deleted_at IS NULL
        WHERE c.deleted_at IS NULL AND substr(c.computed_at, 1, 10) BETWEEN ? AND ?
        ORDER BY c.id DESC LIMIT 30
    """, (start, end))
    covered = _scalar(conn, """
        SELECT COUNT(*) FROM work_orders w
        WHERE w.deleted_at IS NULL AND w.status = 'completed'
          AND substr(w.updated_at, 1, 10) BETWEEN ? AND ?
          AND EXISTS (SELECT 1 FROM fin_costs c
                      WHERE c.work_order_id = w.id AND c.deleted_at IS NULL)
    """, (start, end))
    completed = _scalar(conn, """
        SELECT COUNT(*) FROM work_orders
        WHERE deleted_at IS NULL AND status = 'completed'
          AND substr(updated_at, 1, 10) BETWEEN ? AND ?
    """, (start, end))
    share = (lambda part: (part / total * 100) if total else 0.0)
    kpis = [
        _kpi("归集成本合计", total, "money", "区间内已归集工单"),
        _kpi("材料", material, "money", f"占比 {share(material):.1f}%"),
        _kpi("人工", labor, "money", f"占比 {share(labor):.1f}%"),
        _kpi("制造费用", overhead, "money", f"占比 {share(overhead):.1f}%"),
        _kpi("成本覆盖率", (covered / completed * 100) if completed else 0.0, "pct",
             f"{covered}/{completed} 张完工工单已归集"),
    ]
    tables = [
        {"title": "产品成本结构", "headers": ["编码", "名称", "工单数", "数量",
                                          "材料", "人工", "制造费", "合计", "单位成本"],
         "rows": [(r["code"], r["name"], int(r["wos"]), db.round_qty(r["qty_dec"]),
                   int(r["material"]), int(r["labor"]), int(r["overhead"]), int(r["total"]),
                   _unit_cost_cents(int(r["total"]), r["qty_dec"]))
                  for r in by_item],
         "numeric": (2, 3, 4, 5, 6, 7, 8), "money": (4, 5, 6, 7, 8), "bar": 7,
         "total": (2, 3, 4, 5, 6, 7)},
        {"title": "归集明细（最近 30 张）", "headers": ["工单", "产品", "数量", "材料",
                                                  "人工", "制造费", "合计", "单位成本", "归集日"],
         "rows": [(r["wo_no"], r["item_name"], round(float(r["qty"] or 0), 2),
                   int(r["material"]), int(r["labor"]), int(r["overhead"]), int(r["total"]),
                   int(r["unit"] or 0), r["at"]) for r in detail],
         "numeric": (2, 3, 4, 5, 6, 7), "money": (3, 4, 5, 6, 7), "bar": None,
         "drill": {0: [drill_url("/mes", wo=r["wo_id"]) for r in detail]}},
    ]
    return {
        "key": "cost", "title": "成本分析", "range": (start, end), "kpis": kpis,
        "trend": {"points": trend(conn), "series": [("归集成本", "cost")],
                  "title": "近 12 个月成本归集"},
        "tables": tables, "notes": [
            "标准成本法：材料 = 净领料量 × 物料 cost_cents；人工 = 工时 × 工费率；"
            "制造费 = 材料 × 比例。",
            "单位成本 = 该产品区间内归集总额 ÷ 归集数量，不是加权移动平均。",
            "成本覆盖率低于 100% 时，任何按成本推算的毛利都不可信，所以本系统不展示毛利率。",
        ],
    }


def inventory_report(conn: sqlite3.Connection, start: str, end: str) -> dict[str, Any]:
    value = _inventory_value(conn)
    skus = _scalar(conn, """
        SELECT COUNT(*) FROM stock_balances b
        JOIN items i ON i.id = b.item_id AND i.deleted_at IS NULL
        JOIN warehouses w ON w.id = b.warehouse_id AND w.deleted_at IS NULL
        WHERE b.deleted_at IS NULL AND b.qty > 0
    """)
    moves = _scalar(conn, """
        SELECT COUNT(*) FROM stock_moves
        WHERE deleted_at IS NULL AND substr(created_at, 1, 10) BETWEEN ? AND ?
    """, (start, end))
    alerts = stock.stock_alerts(conn)
    by_warehouse = _rows(conn, """
        SELECT w.name AS name, COUNT(*) AS skus, COALESCE(SUM(b.qty), 0) AS qty,
               COALESCE(SUM(CAST(ROUND(b.qty * i.cost_cents) AS INTEGER)), 0) AS cents
        FROM stock_balances b
        JOIN items i ON i.id = b.item_id AND i.deleted_at IS NULL
        JOIN warehouses w ON w.id = b.warehouse_id AND w.deleted_at IS NULL
        WHERE b.deleted_at IS NULL AND b.qty > 0
        GROUP BY w.id ORDER BY cents DESC
    """)
    by_item = _rows(conn, """
        SELECT i.code AS code, i.name AS name, COALESCE(SUM(b.qty), 0) AS qty,
               i.cost_cents AS cost, i.safety_stock AS safety,
               COALESCE(SUM(CAST(ROUND(b.qty * i.cost_cents) AS INTEGER)), 0) AS cents
        FROM stock_balances b
        JOIN items i ON i.id = b.item_id AND i.deleted_at IS NULL
        JOIN warehouses w ON w.id = b.warehouse_id AND w.deleted_at IS NULL
        WHERE b.deleted_at IS NULL AND b.qty > 0
        GROUP BY i.id ORDER BY cents DESC LIMIT 12
    """)
    idle_days = 90
    slow = _rows(conn, """
        SELECT i.code AS code, i.name AS name, COALESCE(SUM(b.qty), 0) AS qty,
               COALESCE(SUM(CAST(ROUND(b.qty * i.cost_cents) AS INTEGER)), 0) AS cents,
               (SELECT MAX(substr(m.created_at, 1, 10)) FROM stock_moves m
                WHERE m.item_id = i.id AND m.deleted_at IS NULL) AS last_move
        FROM stock_balances b
        JOIN items i ON i.id = b.item_id AND i.deleted_at IS NULL
        JOIN warehouses w ON w.id = b.warehouse_id AND w.deleted_at IS NULL
        WHERE b.deleted_at IS NULL AND b.qty > 0
        GROUP BY i.id
        HAVING last_move IS NULL OR last_move < date('now', ?)
        ORDER BY cents DESC LIMIT 10
    """, (f"-{idle_days} day",))
    slow_cents = _scalar(conn, """
        SELECT COALESCE(SUM(CAST(ROUND(b.qty * i.cost_cents) AS INTEGER)), 0)
        FROM stock_balances b
        JOIN items i ON i.id = b.item_id AND i.deleted_at IS NULL
        JOIN warehouses w ON w.id = b.warehouse_id AND w.deleted_at IS NULL
        WHERE b.deleted_at IS NULL AND b.qty > 0
          AND (SELECT MAX(m.created_at) FROM stock_moves m
               WHERE m.item_id = i.id AND m.deleted_at IS NULL) < date('now', ?)
    """, (f"-{idle_days} day",))

    kpis = [
        _kpi("库存金额", value, "money", "现存 × 标准成本"),
        _kpi("有库存物料", skus, "count", "现存大于 0 的物料仓组合"),
        _kpi("本期库存流水", moves, "count", "出入库笔数"),
        _kpi("缺货物料", len(alerts["out_of_stock"]), "count", "现存 ≤ 0"),
        _kpi("低库存物料", len(alerts["low_stock"]), "count", "低于安全库存"),
        _kpi(f"{idle_days} 天无动库存", slow_cents, "money", "金额口径，见下表"),
    ]
    tables = [
        {"title": "按仓库", "headers": ["仓库", "物料数", "数量", "金额"],
         "rows": [(r["name"], int(r["skus"]), round(float(r["qty"] or 0), 2), int(r["cents"]))
                  for r in by_warehouse],
         "numeric": (1, 2, 3), "money": (3,), "bar": 3, "total": (1, 2, 3)},
        {"title": "资金占用 Top 12", "headers": ["编码", "名称", "现存", "标准成本", "金额", "安全库存"],
         "rows": [(r["code"], r["name"], round(float(r["qty"] or 0), 2), int(r["cost"] or 0),
                   int(r["cents"] or 0), int(r["safety"] or 0)) for r in by_item],
         "numeric": (2, 3, 4, 5), "money": (3, 4), "bar": 4, "total": None},
        {"title": f"{idle_days} 天无出库流水", "headers": ["编码", "名称", "现存", "金额", "最近流水"],
         "rows": [(r["code"], r["name"], round(float(r["qty"] or 0), 2), int(r["cents"] or 0),
                   r["last_move"] or "从未流水") for r in slow],
         "numeric": (2, 3), "money": (3,), "bar": 3, "total": (2, 3)},
    ]
    return {
        "key": "inventory", "title": "库存分析", "range": (start, end), "kpis": kpis,
        "trend": None, "tables": tables, "notes": [
            "库存金额是时点值（截至现在），不受区间筛选影响；区间只影响流水笔数。",
            f"呆滞口径：{idle_days} 天内该物料没有任何出入库流水（含期初调整）。",
            "缺货与低库存直接调用 /stock 的预警口径，与库存页显示一致。",
        ],
    }


def production_report(conn: sqlite3.Connection, start: str, end: str) -> dict[str, Any]:
    today = db.today_iso()
    stats = conn.execute("""
        SELECT COUNT(*) AS wos, COALESCE(SUM(qty), 0) AS qty,
               COALESCE(SUM(done_qty), 0) AS done,
               SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS completed
        FROM work_orders
        WHERE deleted_at IS NULL AND substr(created_at, 1, 10) BETWEEN ? AND ?
    """, (start, end)).fetchone()
    on_time = conn.execute("""
        SELECT SUM(CASE WHEN p.due_date <> '' THEN 1 ELSE 0 END) AS dated,
               SUM(CASE WHEN p.due_date <> '' AND substr(w.updated_at, 1, 10) <= p.due_date
                        THEN 1 ELSE 0 END) AS ok
        FROM work_orders w LEFT JOIN prod_plans p ON p.id = w.plan_id AND p.deleted_at IS NULL
        WHERE w.deleted_at IS NULL AND w.status = 'completed'
          AND substr(w.updated_at, 1, 10) BETWEEN ? AND ?
    """, (start, end)).fetchone()
    dated = int(on_time["dated"] or 0)
    overdue = _scalar(conn, """
        SELECT COUNT(*) FROM work_orders w JOIN prod_plans p ON p.id = w.plan_id AND p.deleted_at IS NULL
        WHERE w.deleted_at IS NULL AND w.status IN ('released', 'in_progress')
          AND p.due_date <> '' AND p.due_date < ?
    """, (today,))
    hours = _scalar(conn, """
        SELECT COALESCE(SUM(r.hours), 0)
        FROM work_order_reports r
        JOIN work_orders w ON w.id = r.work_order_id AND w.deleted_at IS NULL
        WHERE r.deleted_at IS NULL AND r.reported_date BETWEEN ? AND ?
    """, (start, end))
    open_rows = _rows(conn, """
        SELECT w.id AS wo_id, w.no AS no, i.name AS item_name, w.qty AS qty, w.done_qty AS done,
               w.status AS status, COALESCE(p.due_date, '') AS due,
               CASE WHEN p.due_date <> '' AND p.due_date < ? THEN 1 ELSE 0 END AS late
        FROM work_orders w
        JOIN items i ON i.id = w.item_id AND i.deleted_at IS NULL
        LEFT JOIN prod_plans p ON p.id = w.plan_id AND p.deleted_at IS NULL
        WHERE w.deleted_at IS NULL AND w.status IN ('released', 'in_progress')
        ORDER BY late DESC, p.due_date, w.id LIMIT 20
    """, (today,))
    by_item = _rows(conn, """
        SELECT i.name AS name, COUNT(*) AS wos, COALESCE(SUM(w.qty), 0) AS qty,
               COALESCE(SUM(w.done_qty), 0) AS done
        FROM work_orders w JOIN items i ON i.id = w.item_id
        WHERE w.deleted_at IS NULL AND substr(w.created_at, 1, 10) BETWEEN ? AND ?
        GROUP BY i.id ORDER BY wos DESC LIMIT 10
    """, (start, end))
    planned = float(stats["qty"] or 0)
    done = float(stats["done"] or 0)
    kpis = [
        _kpi("开单工单", int(stats["wos"] or 0), "count", "按开单日期"),
        _kpi("完工工单", int(stats["completed"] or 0), "count", "按完工日期"),
        _kpi("计划产量", planned, "qty"),
        _kpi("完工产量", done, "qty", f"达成率 {(done / planned * 100) if planned else 0:.1f}%"),
        _kpi("按期完工率", (int(on_time["ok"] or 0) / dated * 100) if dated else 0.0, "pct",
             f'{int(on_time["ok"] or 0)}/{dated} 张有计划的工单'),
        _kpi("逾期未完工", overdue, "count", "计划交期早于今天"),
        _kpi("报工工时", hours, "qty", "区间内报工合计"),
    ]
    tables = [
        {"title": "在制工单（逾期优先）", "headers": ["工单", "产品", "数量", "已完工",
                                              "状态", "计划交期", "逾期"],
         "rows": [(r["no"], r["item_name"], round(float(r["qty"] or 0), 2),
                   round(float(r["done"] or 0), 2), STATUS_LABEL.get(r["status"], r["status"]),
                   r["due"] or "未排计划", "是" if r["late"] else "否") for r in open_rows],
         "numeric": (2, 3), "money": (), "bar": None,
         "drill": {0: [drill_url("/mes", wo=r["wo_id"]) for r in open_rows]}},
        {"title": "产品工单分布", "headers": ["产品", "工单数", "计划量", "完工量"],
         "rows": [(r["name"], int(r["wos"]), round(float(r["qty"] or 0), 2),
                   round(float(r["done"] or 0), 2)) for r in by_item],
         "numeric": (1, 2, 3), "money": (), "bar": 1, "total": (1, 2, 3)},
    ]
    return {
        "key": "production", "title": "生产分析", "range": (start, end), "kpis": kpis,
        "trend": {"points": trend(conn), "series": [("归集成本", "cost")],
                  "title": "近 12 个月成本归集（成本随产量走）"},
        "tables": tables, "notes": [
            "按期完工 = 工单完成日期（updated_at）不晚于计划交期；没有关联计划的工单不进分母。",
            "工单表本身没有交期字段，交期只能从生产计划带过来；计划没排就没有交期。",
        ],
    }


def quality_report(conn: sqlite3.Connection, start: str, end: str) -> dict[str, Any]:
    rows = _rows(conn, """
        SELECT kind, result, COUNT(*) AS n, COALESCE(SUM(qty), 0) AS qty
        FROM inspections
        WHERE deleted_at IS NULL AND substr(created_at, 1, 10) BETWEEN ? AND ?
        GROUP BY kind, result
    """, (start, end))
    tally: dict[str, dict[str, int]] = {}
    for row in rows:
        bucket = tally.setdefault(row["kind"], {"pass": 0, "fail": 0, "qty": 0})
        bucket[row["result"]] = int(row["n"])
        bucket["qty"] += int(round(float(row["qty"] or 0)))
    total_pass = sum(b["pass"] for b in tally.values())
    total_fail = sum(b["fail"] for b in tally.values())
    fail_items = _rows(conn, """
        SELECT i.name AS name, COUNT(*) AS n, COALESCE(SUM(x.qty), 0) AS qty
        FROM inspections x JOIN items i ON i.id = x.item_id
        WHERE x.deleted_at IS NULL AND x.result = 'fail'
          AND substr(x.created_at, 1, 10) BETWEEN ? AND ?
        GROUP BY i.id ORDER BY n DESC LIMIT 10
    """, (start, end))
    cases = conn.execute("""
        SELECT COUNT(*) AS created,
               SUM(CASE WHEN status = 'closed' THEN 1 ELSE 0 END) AS closed,
               COALESCE(SUM(cost_cents), 0) AS cents,
               AVG(CASE WHEN status = 'closed'
                        THEN julianday(substr(updated_at, 1, 10)) - julianday(substr(created_at, 1, 10))
                   END) AS days
        FROM cases
        WHERE deleted_at IS NULL AND substr(created_at, 1, 10) BETWEEN ? AND ?
    """, (start, end)).fetchone()
    rings = _rows(conn, """
        SELECT ring, COUNT(*) AS n FROM cases
        WHERE deleted_at IS NULL AND status = 'open' GROUP BY ring ORDER BY ring
    """)
    kpis = [
        _kpi("检验批数", total_pass + total_fail, "count"),
        _kpi("合格率", (total_pass / (total_pass + total_fail) * 100)
             if (total_pass + total_fail) else 0.0, "pct", f"合格 {total_pass} / 不合格 {total_fail}"),
        _kpi("新开案件", int(cases["created"] or 0), "count", "按立案日期"),
        _kpi("已闭环案件", int(cases["closed"] or 0), "count"),
        _kpi("质量成本", int(cases["cents"] or 0), "money", "案件累计成本"),
        _kpi("平均闭环天数", round(float(cases["days"] or 0), 1), "qty", "仅已闭环案件"),
    ]
    tables = [
        {"title": "检验合格率", "headers": ["类型", "合格", "不合格", "合格率"],
         "rows": [(KIND_LABEL.get(kind, kind), b["pass"], b["fail"],
                   (b["pass"] / (b["pass"] + b["fail"]) * 100)
                   if (b["pass"] + b["fail"]) else 0.0)
                  for kind, b in sorted(tally.items())],
         "numeric": (1, 2, 3), "money": (), "bar": None, "pct": (3,)},
        {"title": "不合格清单 Top 10", "headers": ["物料", "批数", "数量"],
         "rows": [(r["name"], int(r["n"]), round(float(r["qty"] or 0), 2)) for r in fail_items],
         "numeric": (1, 2), "money": (), "bar": 1},
        {"title": "未闭环案件的环位分布", "headers": ["环位", "案件数"],
         "rows": [(f'{int(r["ring"])} · {RING_LABEL.get(int(r["ring"]), "")}', int(r["n"]))
                  for r in rings],
         "numeric": (1,), "money": (), "bar": 1},
    ]
    return {
        "key": "quality", "title": "质量分析", "range": (start, end), "kpis": kpis,
        "trend": None, "tables": tables, "notes": [
            "合格率按检验批数计，不按数量计；来料/过程/成品分开看，合并不代表能力。",
            "案件闭环天数 = 结案时间 − 立案时间，只统计区间内立案且已闭环的案件。",
        ],
    }


STATUS_LABEL = {
    "draft": "草稿", "released": "已释放", "in_progress": "进行中",
    "completed": "已完工", "cancelled": "已取消",
}
KIND_LABEL = {"iqc": "来料 IQC", "ipqc": "过程 IPQC", "fqc": "成品 FQC"}
RING_LABEL = {1: "登记", 2: "判问题", 3: "处理方法", 4: "返工/补发",
              5: "现场处理", 6: "检查/复检", 7: "成本确认", 8: "关闭"}


BUILDERS = {
    "overview": overview,
    "sales": sales_report,
    "cost": cost_report,
    "inventory": inventory_report,
    "production": production_report,
    "quality": quality_report,
}


def report(conn: sqlite3.Connection, view: str, start: str, end: str) -> dict[str, Any]:
    """单一入口：页面和 CSV 导出都走这里，避免两套口径。"""
    if view not in BUILDERS:
        raise ValueError("未知报表")
    data = BUILDERS[view](conn, start, end)
    if view != "overview":
        data.setdefault("quality", data_quality(conn))
    return data
