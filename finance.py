"""财务成本域：应收应付、收付款核销、凭证、工单成本归集。

为什么这样设计（口径，不得自行更改）：
1. 金额一律整数分（走 db.validate_cents），任何地方都不出现浮点金额。
2. 应收应付**只能由业务单据计提**（发货单 / 采购收货），不允许手工建单去改余额——
   否则业务和财务两张皮，对账永远对不上。
3. paid_cents 只能由 fin_payment_links 汇总派生（refresh_status 是唯一写入口），
   收付款作废时按明细反向冲回，不直接改数字。
4. 凭证借贷必须平衡才落库；不平衡一律抛 ValueError，绝不允许半张凭证进库。
5. 成本用**标准成本法**：材料 = 领料量 × items.cost_cents，人工 = 报工工时 × 工费率，
   制造费用 = 材料 × 比例。移动加权平均需要入库单价，而 stock_moves 当前没有价税字段，
   强行做会造出假成本——等采购价税落地后再升级，不在这一版假装精确。
"""
import os
import sqlite3
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

import db

# 成本参数：工费率与制造费用比例。可由环境变量覆盖，不写死在小数点上。
LABOR_RATE_CENTS = int(os.environ.get("MFG_LABOR_RATE_CENTS", "8000"))   # 80 元/小时
OVERHEAD_RATE = Decimal(os.environ.get("MFG_OVERHEAD_RATE", "0.15"))     # 材料成本的 15%
DEFAULT_CREDIT_DAYS = int(os.environ.get("MFG_CREDIT_DAYS", "30"))


def _round_cents(value: Decimal) -> int:
    """金额分统一按 Decimal + ROUND_HALF_UP 四舍五入（与 db.calc_line_total_cents 同口径）。"""
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _cash_account(method: str) -> tuple[str, str]:
    """按结算方式返回现金/银行科目编码与名称。"""
    return ("1001", "库存现金") if method == "cash" else ("1002", "银行存款")

RECEIVABLE_STATUSES = ("open", "partial", "settled", "cancelled")
PAYMENT_KINDS = ("receipt", "payment")

# 小企业常用科目，只保留这套系统真正会用到的
ACCOUNTS = (
    ("1001", "库存现金", "asset"),
    ("1002", "银行存款", "asset"),
    ("1122", "应收账款", "asset"),
    ("1403", "原材料", "asset"),
    ("1405", "库存商品", "asset"),
    ("2202", "应付账款", "liability"),
    ("4103", "本年利润", "equity"),
    ("5001", "生产成本", "expense"),
    ("6001", "主营业务收入", "revenue"),
    ("6401", "主营业务成本", "expense"),
)


def ensure_accounts(conn: sqlite3.Connection) -> None:
    """幂等写入科目表。科目是系统常量，不开放增删，避免凭证指向不存在的科目。"""
    ts = db.now_iso()
    with db.atomic(conn):
        for code, name, kind in ACCOUNTS:
            conn.execute(
                """
                INSERT INTO fin_accounts (code, name, kind, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(code) DO UPDATE SET name = excluded.name, kind = excluded.kind
                """,
                (code, name, kind, ts, ts),
            )


def list_accounts(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM fin_accounts ORDER BY code ASC").fetchall()
    return db.rows_to_dicts(rows)


# ---------------------------------------------------------------- 凭证


def post_voucher(
    conn: sqlite3.Connection,
    voucher_date: str,
    memo: str,
    lines: list[tuple[str, int, int, str]],
    source_type: str = "",
    source_id: int | None = None,
    actor: str = "system",
) -> dict[str, Any]:
    """写一张借贷平衡的凭证。

    lines 为 (account_code, debit_cents, credit_cents, memo)。同一行不能既有借又有贷，
    借方合计必须等于贷方合计，否则拒绝落库。
    """
    if not lines:
        raise ValueError("凭证至少需要一条分录")
    # 科目是系统常量：调用方忘了先建表也能自愈，避免「凭证指向不存在的科目」。
    ensure_accounts(conn)
    debit_total = credit_total = 0
    normalized: list[tuple[str, int, int, str]] = []
    for code, debit, credit, note in lines:
        debit = db.validate_cents(debit)
        credit = db.validate_cents(credit)
        if debit < 0 or credit < 0:
            raise ValueError("借贷金额不能为负，红冲请用反向分录")
        if not debit and not credit:
            raise ValueError("分录金额不能为零")
        if debit and credit:
            raise ValueError("同一分录不能同时有借方和贷方")
        normalized.append((str(code), debit, credit, str(note or "")))
        debit_total += debit
        credit_total += credit
    if debit_total != credit_total:
        raise ValueError(
            f"借贷不平：借方 {_yuan_text(debit_total)}，贷方 {_yuan_text(credit_total)}"
        )

    with db.atomic(conn):
        codes = {code for code, *_ in normalized}
        known = {
            row["code"]
            for row in conn.execute(
                f"SELECT code FROM fin_accounts WHERE code IN ({','.join('?' * len(codes))})",
                tuple(codes),
            ).fetchall()
        }
        if missing := codes - known:
            raise ValueError("未知科目：" + ", ".join(sorted(missing)))

        ts = db.now_iso()
        no = db.next_doc_no(conn, "fin_vouchers", "PV")
        cur = conn.execute(
            """
            INSERT INTO fin_vouchers (no, voucher_date, memo, source_type, source_id,
                                      status, total_debit_cents, total_credit_cents,
                                      created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 'posted', ?, ?, ?, ?)
            """,
            (no, voucher_date, memo, source_type, source_id,
             debit_total, credit_total, ts, ts),
        )
        vid = int(cur.lastrowid)
        for code, debit, credit, note in normalized:
            conn.execute(
                """
                INSERT INTO fin_voucher_lines (voucher_id, account_code, debit_cents,
                                               credit_cents, memo, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (vid, code, debit, credit, note, ts, ts),
            )
        import audit
        audit.log(conn, actor, "post", "fin_voucher", vid, None, {
            "no": no, "memo": memo, "debit": debit_total, "credit": credit_total,
        })
    return get_voucher(conn, vid)


def get_voucher(conn: sqlite3.Connection, voucher_id: int) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM fin_vouchers WHERE id = ? AND deleted_at IS NULL", (voucher_id,)
    ).fetchone()
    if row is None:
        raise ValueError(f"凭证 {voucher_id} 不存在")
    data = dict(row)
    data["lines"] = db.rows_to_dicts(conn.execute(
        """
        SELECT l.*, a.name AS account_name
        FROM fin_voucher_lines l LEFT JOIN fin_accounts a ON a.code = l.account_code
        WHERE l.voucher_id = ? AND l.deleted_at IS NULL ORDER BY l.id ASC
        """,
        (voucher_id,),
    ).fetchall())
    return data


def list_vouchers(conn: sqlite3.Connection, limit: int = 100) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT * FROM fin_vouchers WHERE deleted_at IS NULL
        ORDER BY voucher_date DESC, id DESC LIMIT ?
        """,
        (int(limit),),
    ).fetchall()
    return db.rows_to_dicts(rows)


# ---------------------------------------------------------------- 应收应付


def _due_date(from_date: str) -> str:
    try:
        base = date.fromisoformat((from_date or "")[:10])
    except ValueError:
        base = date.today()
    return (base + timedelta(days=DEFAULT_CREDIT_DAYS)).isoformat()


def accrue_receivable(
    conn: sqlite3.Connection, delivery_id: int, actor: str = "system"
) -> dict[str, Any] | None:
    """发货单过账后按实际发货金额计提应收。同一发货单只计提一次（幂等）。

    金额取发货行数量 × 销售行单价，按行四舍五入后汇总，与销售模块的金额算法一致。
    """
    with db.atomic(conn):
        dn = conn.execute(
            """
            SELECT d.*, so.customer_id AS customer_id
            FROM deliveries d JOIN sales_orders so ON so.id = d.order_id
            WHERE d.id = ? AND d.deleted_at IS NULL AND so.deleted_at IS NULL
            """,
            (delivery_id,),
        ).fetchone()
        if dn is None:
            raise ValueError(f"发货单 {delivery_id} 不存在")
        if dn["status"] != "posted":
            raise ValueError(
                f"发货单 {dn['no']} 状态为 '{dn['status']}'，仅已过账发货单允许计提应收"
            )

        exists = conn.execute(
            """
            SELECT 1 FROM fin_receivables
            WHERE source_type = 'delivery' AND source_id = ? AND deleted_at IS NULL
            """,
            (delivery_id,),
        ).fetchone()
        if exists is not None:
            return None

        rows = conn.execute(
            """
            SELECT dl.id AS dl_id,
                   dl.item_id AS dl_item_id,
                   dl.sales_line_id AS sales_line_id,
                   dl.qty AS qty,
                   sl.id AS sl_id,
                   sl.order_id AS sl_order_id,
                   sl.item_id AS sl_item_id,
                   sl.price_cents AS price_cents
            FROM delivery_lines dl
            LEFT JOIN sales_lines sl ON sl.id = dl.sales_line_id AND sl.deleted_at IS NULL
            WHERE dl.delivery_id = ? AND dl.deleted_at IS NULL
            ORDER BY dl.id ASC
            """,
            (delivery_id,),
        ).fetchall()
        if not rows:
            raise ValueError(f"发货单 {dn['no']} 没有有效的发货明细行，无法计提应收")
        unlinked = [int(r["dl_id"]) for r in rows if r["sales_line_id"] is None or r["sl_id"] is None]
        if unlinked:
            raise ValueError(
                f"发货单 {dn['no']} 存在未归属有效销售行的发货明细（行 ID: {unlinked}），拒绝漏计应收"
            )
        mismatched = [
            int(r["dl_id"])
            for r in rows
            if int(r["sl_order_id"]) != int(dn["order_id"])
            or int(r["sl_item_id"]) != int(r["dl_item_id"])
        ]
        if mismatched:
            raise ValueError(
                f"发货单 {dn['no']} 存在销售行归属不符（订单或物料不一致）的发货明细（行 ID: {mismatched}）"
            )
        amount = sum(db.calc_line_total_cents(r["qty"], r["price_cents"]) for r in rows)
        if amount <= 0:
            return None

        ts = db.now_iso()
        no = db.next_doc_no(conn, "fin_receivables", "AR")
        due = _due_date(dn["created_at"] or ts)
        cur = conn.execute(
            """
            INSERT INTO fin_receivables (no, partner_id, source_type, source_id, source_no,
                                         amount_cents, paid_cents, due_date, status, memo,
                                         created_at, updated_at)
            VALUES (?, ?, 'delivery', ?, ?, ?, 0, ?, 'open', ?, ?, ?)
            """,
            (no, dn["customer_id"], delivery_id, dn["no"], amount, due,
             f"发货 {dn['no']}", ts, ts),
        )
        rid = int(cur.lastrowid)
        post_voucher(
            conn, (dn["created_at"] or ts)[:10],
            f"计提应收 · 发货 {dn['no']}",
            [("1122", amount, 0, "应收账款"), ("6001", 0, amount, "主营业务收入")],
            source_type="receivable", source_id=rid, actor=actor,
        )
    return get_receivable(conn, rid)


def accrue_payable(
    conn: sqlite3.Connection,
    purchase_order_id: int,
    amount_cents: int,
    order_no: str,
    supplier_id: int,
    actor: str = "system",
) -> dict[str, Any]:
    """采购收货后按实收金额计提应付。

    同一采购单只留一条应付：多次部分到货按金额累加，避免账上出现一串碎单。
    """
    amount_cents = db.validate_cents(amount_cents)
    if amount_cents <= 0:
        raise ValueError("应付金额必须大于零")
    with db.atomic(conn):
        ts = db.now_iso()
        row = conn.execute(
            """
            SELECT * FROM fin_payables
            WHERE source_type = 'purchase_order' AND source_id = ? AND deleted_at IS NULL
            """,
            (purchase_order_id,),
        ).fetchone()
        if row is not None:
            pid = int(row["id"])
            new_amount = int(row["amount_cents"]) + amount_cents
            conn.execute(
                "UPDATE fin_payables SET amount_cents = ?, updated_at = ? WHERE id = ?",
                (new_amount, ts, pid),
            )
        else:
            no = db.next_doc_no(conn, "fin_payables", "AP")
            cur = conn.execute(
                """
                INSERT INTO fin_payables (no, partner_id, source_type, source_id, source_no,
                                          amount_cents, paid_cents, due_date, status, memo,
                                          created_at, updated_at)
                VALUES (?, ?, 'purchase_order', ?, ?, ?, 0, ?, 'open', ?, ?, ?)
                """,
                (no, supplier_id, purchase_order_id, order_no, amount_cents,
                 _due_date(ts), f"采购 {order_no}", ts, ts),
            )
            pid = int(cur.lastrowid)
        post_voucher(
            conn, ts[:10], f"计提应付 · 采购 {order_no}",
            [("1403", amount_cents, 0, "原材料"), ("2202", 0, amount_cents, "应付账款")],
            source_type="payable", source_id=pid, actor=actor,
        )
        refresh_status(conn, "payable", pid)
    return get_payable(conn, pid)


def reduce_payable_on_return(
    conn: sqlite3.Connection,
    purchase_order_id: int,
    amount_cents: int,
    order_no: str,
    actor: str = "system",
) -> dict[str, Any] | None:
    """采购退货时冲减这张采购单的应付。

    只冲未付部分：退货金额超过「应付金额 − 已付金额」时直接拒绝，并说清差多少、
    该先作废哪笔付款。宁可让用户走「作废付款 → 退货 → 重新付款」这条明路，
    也不在账上留一条负数应付——那东西没人解释得清，月结时也没法对。

    金额为 0 的退货（赠品、免费样品退回）不产生应付变动，返回 None。
    """
    amount_cents = db.validate_cents(amount_cents)
    if amount_cents <= 0:
        return None
    with db.atomic(conn):
        row = conn.execute(
            """
            SELECT * FROM fin_payables
            WHERE source_type = 'purchase_order' AND source_id = ? AND deleted_at IS NULL
            """,
            (purchase_order_id,),
        ).fetchone()
        if row is None:
            return None
        pid = int(row["id"])
        total = int(row["amount_cents"])
        paid = int(row["paid_cents"] or 0)
        unpaid = total - paid
        if amount_cents > unpaid:
            raise ValueError(
                f"采购单 {order_no} 的应付已付 {_yuan_text(paid)}，未付只剩 {_yuan_text(unpaid)}，"
                f"本次退货要冲 {_yuan_text(amount_cents)}，超出未付部分；"
                "请先到「收付款」作废对应付款，再登记退货"
            )
        ts = db.now_iso()
        new_total = total - amount_cents
        conn.execute(
            "UPDATE fin_payables SET amount_cents = ?, updated_at = ? WHERE id = ?",
            (new_total, ts, pid),
        )
        # 全额退回、一分钱没付：这笔应付不再成立，直接作废而不是留个 0 元挂着。
        if new_total == 0 and paid == 0:
            conn.execute(
                "UPDATE fin_payables SET status = 'cancelled', updated_at = ? WHERE id = ?",
                (ts, pid),
            )
        else:
            refresh_status(conn, "payable", pid)
        # 红冲计提：计提时是「借 原材料 / 贷 应付」，退回来就反向记一次。
        post_voucher(
            conn,
            ts[:10],
            f"采购退货冲减应付 · 采购 {order_no}",
            [("2202", amount_cents, 0, "应付账款"), ("1403", 0, amount_cents, "原材料")],
            source_type="payable_return",
            source_id=pid,
            actor=actor,
        )
    return get_payable(conn, pid)


def restore_payable_on_return(
    conn: sqlite3.Connection,
    purchase_order_id: int,
    amount_cents: int,
    order_no: str,
    actor: str = "system",
    return_no: str = "",
) -> dict[str, Any] | None:
    """退货单作废：把当时冲减的应付加回来。

    当初全额退回、一分钱没付的，应付被置成「已作废」（不留 0 元挂账），这里得
    先把它重新立起来再算状态——不然这张采购单在账上永远追不回钱。

    凭证反向记：冲减时「借应付 / 贷原材料」，恢复就「借原材料 / 贷应付」。
    金额为 0 的退货（赠品退回）不产生应付，返回 None。
    """
    amount_cents = db.validate_cents(amount_cents)
    if amount_cents <= 0:
        return None
    with db.atomic(conn):
        row = conn.execute(
            """
            SELECT * FROM fin_payables
            WHERE source_type = 'purchase_order' AND source_id = ? AND deleted_at IS NULL
            """,
            (purchase_order_id,),
        ).fetchone()
        if row is None:
            return None
        pid = int(row["id"])
        ts = db.now_iso()
        new_total = int(row["amount_cents"]) + amount_cents
        # 先无条件回到 open，再让 refresh_status 按核销明细重算（已付清会自己变 settled）。
        # cancelled 是 refresh_status 的短路状态，不先立起来就永远算不回去。
        conn.execute(
            "UPDATE fin_payables SET amount_cents = ?, status = 'open', updated_at = ? "
            "WHERE id = ?",
            (new_total, ts, pid),
        )
        refresh_status(conn, "payable", pid)
        label = f"退货单 {return_no} 作废" if return_no else "采购退货作废"
        post_voucher(
            conn,
            ts[:10],
            f"{label}恢复应付 · 采购 {order_no}",
            [("1403", amount_cents, 0, "原材料"), ("2202", 0, amount_cents, "应付账款")],
            source_type="payable_return_void",
            source_id=pid,
            actor=actor,
        )
    return get_payable(conn, pid)


def refresh_status(conn: sqlite3.Connection, target_type: str, target_id: int) -> str:
    """由核销明细重算已收/已付金额与状态，是 paid_cents 的唯一写入口。"""
    table = "fin_receivables" if target_type == "receivable" else "fin_payables"
    with db.atomic(conn):
        row = conn.execute(
            f"SELECT * FROM {table} WHERE id = ? AND deleted_at IS NULL", (target_id,)
        ).fetchone()
        if row is None:
            raise ValueError(f"{target_type} {target_id} 不存在")
        if row["status"] == "cancelled":
            return "cancelled"
        paid = conn.execute(
            """
            SELECT COALESCE(SUM(l.amount_cents), 0) AS paid
            FROM fin_payment_links l JOIN fin_payments p ON p.id = l.payment_id
            WHERE l.target_type = ? AND l.target_id = ?
              AND l.deleted_at IS NULL AND p.status = 'posted' AND p.deleted_at IS NULL
            """,
            (target_type, target_id),
        ).fetchone()["paid"]
        paid = int(paid)
        amount = int(row["amount_cents"])
        state = "settled" if paid >= amount else ("partial" if paid > 0 else "open")
        conn.execute(
            f"UPDATE {table} SET paid_cents = ?, status = ?, updated_at = ? WHERE id = ?",
            (paid, state, db.now_iso(), target_id),
        )
    return state


def get_receivable(conn: sqlite3.Connection, rid: int) -> dict[str, Any]:
    row = conn.execute(
        """
        SELECT r.*, p.name AS partner_name
        FROM fin_receivables r LEFT JOIN partners p ON p.id = r.partner_id
        WHERE r.id = ? AND r.deleted_at IS NULL
        """,
        (rid,),
    ).fetchone()
    if row is None:
        raise ValueError(f"应收单 {rid} 不存在")
    return dict(row)


def get_payable(conn: sqlite3.Connection, pid: int) -> dict[str, Any]:
    row = conn.execute(
        """
        SELECT r.*, p.name AS partner_name
        FROM fin_payables r LEFT JOIN partners p ON p.id = r.partner_id
        WHERE r.id = ? AND r.deleted_at IS NULL
        """,
        (pid,),
    ).fetchone()
    if row is None:
        raise ValueError(f"应付单 {pid} 不存在")
    return dict(row)


def list_receivables(conn: sqlite3.Connection, status: str = "") -> list[dict[str, Any]]:
    sql = """
        SELECT r.*, p.name AS partner_name
        FROM fin_receivables r LEFT JOIN partners p ON p.id = r.partner_id
        WHERE r.deleted_at IS NULL
    """
    params: tuple = ()
    if status:
        sql += " AND r.status = ?"
        params = (status,)
    sql += " ORDER BY r.due_date ASC, r.id ASC"
    return db.rows_to_dicts(conn.execute(sql, params).fetchall())


def list_payables(conn: sqlite3.Connection, status: str = "") -> list[dict[str, Any]]:
    sql = """
        SELECT r.*, p.name AS partner_name
        FROM fin_payables r LEFT JOIN partners p ON p.id = r.partner_id
        WHERE r.deleted_at IS NULL
    """
    params: tuple = ()
    if status:
        sql += " AND r.status = ?"
        params = (status,)
    sql += " ORDER BY r.due_date ASC, r.id ASC"
    return db.rows_to_dicts(conn.execute(sql, params).fetchall())


# ---------------------------------------------------------------- 收付款


def register_payment(
    conn: sqlite3.Connection,
    kind: str,
    partner_id: int,
    amount_cents: int,
    links: list[tuple[str, int, int]],
    method: str = "bank",
    pay_date: str = "",
    memo: str = "",
    actor: str = "system",
) -> dict[str, Any]:
    """登记一笔收/付款并按明细核销。

    links 为 (target_type, target_id, amount_cents)。核销合计必须等于收款总额——
    差额留在账上会变成永远查不清的挂账，宁可让用户拆成两笔。
    """
    if kind not in PAYMENT_KINDS:
        raise ValueError(f"无效的收付款类型：{kind}")
    amount_cents = db.validate_cents(amount_cents)
    if amount_cents <= 0:
        raise ValueError("金额必须大于零")
    method = "cash" if method == "cash" else "bank"
    pay_date = (pay_date or db.today_iso())[:10]
    allocated = sum(db.validate_cents(a) for _, _, a in links)
    if allocated != amount_cents:
        raise ValueError(
            f"核销合计 {_yuan_text(allocated)} 与收款金额 {_yuan_text(amount_cents)} 不一致"
        )

    with db.atomic(conn):
        ts = db.now_iso()
        no = db.next_doc_no(conn, "fin_payments", "RC" if kind == "receipt" else "PY")
        cur = conn.execute(
            """
            INSERT INTO fin_payments (no, kind, partner_id, amount_cents, method, pay_date,
                                      memo, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'posted', ?, ?)
            """,
            (no, kind, partner_id, amount_cents, method, pay_date, memo, ts, ts),
        )
        pay_id = int(cur.lastrowid)

        expected_target_type = "receivable" if kind == "receipt" else "payable"
        for target_type, target_id, part in links:
            if target_type not in ("receivable", "payable"):
                raise ValueError("核销对象类型无效")
            if target_type != expected_target_type:
                kind_label = "收款单" if kind == "receipt" else "付款单"
                expect_label = "应收单" if expected_target_type == "receivable" else "应付单"
                raise ValueError(f"核销类型不符：{kind_label}只能核销{expect_label}，不能核销 {target_type}")
            part_cents = db.validate_cents(part)
            if part_cents <= 0:
                raise ValueError("核销明细金额必须大于零")
            table = "fin_receivables" if target_type == "receivable" else "fin_payables"
            row = conn.execute(
                f"SELECT * FROM {table} WHERE id = ? AND deleted_at IS NULL", (target_id,)
            ).fetchone()
            if row is None:
                raise ValueError(f"核销对象 {target_type} {target_id} 不存在")
            if row["status"] == "cancelled":
                raise ValueError("已作废的单据不能核销")
            if int(row["partner_id"] or 0) != int(partner_id or 0):
                raise ValueError(
                    f"串户核销被拒绝：{row['no']} 归属往来单位 {row['partner_id']}，"
                    f"与收付款单往来单位 {partner_id} 不一致"
                )
            remain = int(row["amount_cents"]) - int(row["paid_cents"])
            if part_cents > remain:
                raise ValueError(
                    f"{row['no']} 剩余 {_yuan_text(remain)}，核销 {_yuan_text(part_cents)} 超出"
                )
            conn.execute(
                """
                INSERT INTO fin_payment_links (payment_id, target_type, target_id,
                                               amount_cents, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (pay_id, target_type, target_id, part_cents, ts, ts),
            )
            refresh_status(conn, target_type, target_id)

        acct_code, acct_name = _cash_account(method)
        if kind == "receipt":
            lines = [(acct_code, amount_cents, 0, acct_name), ("1122", 0, amount_cents, "应收账款")]
            text = f"收款 {no}"
        else:
            lines = [("2202", amount_cents, 0, "应付账款"), (acct_code, 0, amount_cents, acct_name)]
            text = f"付款 {no}"
        post_voucher(conn, pay_date, text, lines,
                     source_type="payment", source_id=pay_id, actor=actor)
        import audit
        import inbox
        audit.log(conn, actor, "create", "fin_payment", pay_id, None, {
            "no": no, "kind": kind, "amount": amount_cents,
        })
        # 状态推进必须同事务落消息（AGENT-MEMORY 已定口径），
        # 否则「账上已收」这件事只有登记的人知道，销售和老板都不知道。
        label = "收款" if kind == "receipt" else "付款"
        inbox.send(
            conn,
            to_role="manager",
            title=f"{label}已登记: {no}",
            body=f"{actor} 登记{label} {amount_cents / 100:.2f} 元，核销 {len(links)} 张单据",
            ref_type="fin_payment",
            ref_id=pay_id,
            actor=actor,
        )
    return get_payment(conn, pay_id)


def cancel_payment(
    conn: sqlite3.Connection, payment_id: int, actor: str = "system"
) -> dict[str, Any]:
    """作废收付款：按核销明细反向释放，再重算相关应收应付的状态。"""
    with db.atomic(conn):
        row = conn.execute(
            "SELECT * FROM fin_payments WHERE id = ? AND deleted_at IS NULL", (payment_id,)
        ).fetchone()
        if row is None:
            raise ValueError(f"收付款单 {payment_id} 不存在")
        if row["status"] == "cancelled":
            return get_payment(conn, payment_id)
        affected = conn.execute(
            """
            SELECT DISTINCT target_type, target_id FROM fin_payment_links
            WHERE payment_id = ? AND deleted_at IS NULL
            """,
            (payment_id,),
        ).fetchall()
        ts = db.now_iso()
        conn.execute(
            "UPDATE fin_payments SET status = 'cancelled', updated_at = ? WHERE id = ?",
            (ts, payment_id),
        )
        conn.execute(
            "UPDATE fin_payment_links SET deleted_at = ?, updated_at = ? WHERE payment_id = ?",
            (ts, ts, payment_id),
        )
        for item in affected:
            refresh_status(conn, item["target_type"], int(item["target_id"]))
        # 凭证冲红：镜像原记账凭证的实际分录（反向借贷），不按 method 重新推导科目
        orig_vouchers = conn.execute(
            """
            SELECT id FROM fin_vouchers
            WHERE source_type = 'payment' AND source_id = ?
              AND status = 'posted' AND deleted_at IS NULL
            ORDER BY id ASC
            """,
            (payment_id,),
        ).fetchall()
        for ov in orig_vouchers:
            orig_lines = conn.execute(
                """
                SELECT account_code, debit_cents, credit_cents, memo
                FROM fin_voucher_lines
                WHERE voucher_id = ? AND deleted_at IS NULL
                ORDER BY id ASC
                """,
                (int(ov["id"]),),
            ).fetchall()
            if not orig_lines:
                raise ValueError(f"原凭证 {ov['id']} 缺少有效分录，无法冲红")
            mirrored_debits: list[tuple[str, int, int, str]] = []
            mirrored_credits: list[tuple[str, int, int, str]] = []
            for ol in orig_lines:
                code = str(ol["account_code"])
                old_debit = int(ol["debit_cents"])
                old_credit = int(ol["credit_cents"])
                orig_memo = str(ol["memo"] or "")
                note = f"冲红{orig_memo}" if orig_memo else f"冲红{code}"
                if old_credit > 0:
                    mirrored_debits.append((code, old_credit, 0, note))
                if old_debit > 0:
                    mirrored_credits.append((code, 0, old_debit, note))
            post_voucher(
                conn,
                db.today_iso(),
                f"作废收付款 {row['no']}",
                mirrored_debits + mirrored_credits,
                source_type="payment_void",
                source_id=payment_id,
                actor=actor,
            )
        import audit
        audit.log(conn, actor, "cancel", "fin_payment", payment_id, dict(row), None)
    return get_payment(conn, payment_id)


def get_payment(conn: sqlite3.Connection, payment_id: int) -> dict[str, Any]:
    row = conn.execute(
        """
        SELECT f.*, p.name AS partner_name
        FROM fin_payments f LEFT JOIN partners p ON p.id = f.partner_id
        WHERE f.id = ? AND f.deleted_at IS NULL
        """,
        (payment_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"收付款单 {payment_id} 不存在")
    data = dict(row)
    data["links"] = db.rows_to_dicts(conn.execute(
        """
        SELECT l.*, COALESCE(r.no, y.no) AS target_no
        FROM fin_payment_links l
        LEFT JOIN fin_receivables r ON l.target_type = 'receivable' AND r.id = l.target_id
        LEFT JOIN fin_payables y ON l.target_type = 'payable' AND y.id = l.target_id
        WHERE l.payment_id = ? AND l.deleted_at IS NULL ORDER BY l.id ASC
        """,
        (payment_id,),
    ).fetchall())
    return data


def list_payments(conn: sqlite3.Connection, kind: str = "") -> list[dict[str, Any]]:
    sql = """
        SELECT f.*, p.name AS partner_name
        FROM fin_payments f LEFT JOIN partners p ON p.id = f.partner_id
        WHERE f.deleted_at IS NULL
    """
    params: tuple = ()
    if kind in PAYMENT_KINDS:
        sql += " AND f.kind = ?"
        params = (kind,)
    sql += " ORDER BY f.pay_date DESC, f.id DESC"
    return db.rows_to_dicts(conn.execute(sql, params).fetchall())


def _yuan_text(cents: int) -> str:
    """账上用分，嘴里说元。报错文案不能让人自己除 100。"""
    return f"{Decimal(int(cents)) / Decimal(100):,.2f} 元"


# ---------------------------------------------------------------- 成本归集


def compute_cost(
    conn: sqlite3.Connection, work_order_id: int, actor: str = "system"
) -> dict[str, Any]:
    """按标准成本法归集一张工单的成本，重复计算覆盖旧结果（保留最新一次口径）。"""
    with db.atomic(conn):
        wo = conn.execute(
            """
            SELECT w.*, i.code AS item_code, i.name AS item_name
            FROM work_orders w JOIN items i ON i.id = w.item_id
            WHERE w.id = ? AND w.deleted_at IS NULL
            """,
            (work_order_id,),
        ).fetchone()
        if wo is None:
            raise ValueError(f"工单 {work_order_id} 不存在")

        # 材料成本 = Σ 净领料量 × 标准单位成本。
        # 净领料口径沿用 v0.4b 已定口径：领料 out_prod 减 退料（adjust 且 note 恰为「退料」），
        # 逐条流水先转 Decimal 再按物料聚合净量，禁止先 SQL SUM(REAL) 造成浮点偏差。
        move_rows = conn.execute(
            """
            SELECT m.item_id AS item_id,
                   m.kind AS kind,
                   m.qty AS qty,
                   m.note AS note,
                   COALESCE(i.cost_cents, 0) AS cost_cents
            FROM stock_moves m JOIN items i ON i.id = m.item_id
            WHERE m.ref_type = 'work_order' AND m.ref_id = ? AND m.deleted_at IS NULL
            ORDER BY m.item_id ASC, m.id ASC
            """,
            (work_order_id,),
        ).fetchall()
        by_material: dict[int, dict[str, Any]] = {}
        for row in move_rows:
            item_id = int(row["item_id"])
            entry = by_material.setdefault(
                item_id,
                {
                    "issued": Decimal("0"),
                    "returned": Decimal("0"),
                    "cost_cents": int(row["cost_cents"]),
                },
            )
            qty_dec = Decimal(str(row["qty"] or 0))
            if row["kind"] == "out_prod":
                entry["issued"] += -qty_dec
            elif row["kind"] == "adjust" and qty_dec > 0 and row["note"] == "退料":
                entry["returned"] += qty_dec

        material_cents = 0
        material_detail = []
        for item_id, entry in by_material.items():
            net_qty_dec = entry["issued"] - entry["returned"]
            if net_qty_dec <= 0:
                continue
            cost_cents = db.validate_cents(entry["cost_cents"])
            line_cents = _round_cents(net_qty_dec * Decimal(cost_cents))
            material_cents += line_cents
            material_detail.append({
                "item_id": item_id,
                "net_qty": db.round_qty(net_qty_dec),
                "cost_cents": cost_cents,
                "amount_cents": line_cents,
            })

        report_rows = conn.execute(
            """
            SELECT hours FROM work_order_reports
            WHERE work_order_id = ? AND deleted_at IS NULL
            ORDER BY id ASC
            """,
            (work_order_id,),
        ).fetchall()
        hours_dec = sum(
            (Decimal(str(r["hours"] or 0)) for r in report_rows),
            Decimal("0"),
        )
        labor_cents = _round_cents(hours_dec * Decimal(str(LABOR_RATE_CENTS)))
        overhead_cents = _round_cents(Decimal(material_cents) * Decimal(str(OVERHEAD_RATE)))
        total = material_cents + labor_cents + overhead_cents
        qty_dec = Decimal(str(wo["qty"] or 0))
        qty = db.round_qty(qty_dec)
        unit = _round_cents(Decimal(total) / qty_dec) if qty_dec > 0 else 0

        ts = db.now_iso()
        row = conn.execute(
            "SELECT id FROM fin_costs WHERE work_order_id = ? AND deleted_at IS NULL",
            (work_order_id,),
        ).fetchone()
        if row is not None:
            conn.execute(
                """
                UPDATE fin_costs SET material_cents = ?, labor_cents = ?, overhead_cents = ?,
                       total_cents = ?, unit_cost_cents = ?, qty = ?, computed_at = ?,
                       updated_at = ? WHERE id = ?
                """,
                (material_cents, labor_cents, overhead_cents, total, unit, qty, ts, ts,
                 int(row["id"])),
            )
        else:
            conn.execute(
                """
                INSERT INTO fin_costs (work_order_id, material_cents, labor_cents,
                                       overhead_cents, total_cents, unit_cost_cents, qty,
                                       computed_at, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (work_order_id, material_cents, labor_cents, overhead_cents, total, unit,
                 qty, ts, ts, ts),
            )
        import audit
        audit.log(conn, actor, "compute", "fin_cost", work_order_id, None, {
            "material": material_cents, "labor": labor_cents,
            "overhead": overhead_cents, "total": total, "unit": unit,
            "hours": db.round_qty(hours_dec), "material_lines": material_detail,
        })
    return get_cost(conn, work_order_id)


def get_cost(conn: sqlite3.Connection, work_order_id: int) -> dict[str, Any]:
    row = conn.execute(
        """
        SELECT c.*, w.no AS wo_no, w.status AS wo_status, i.name AS item_name
        FROM fin_costs c JOIN work_orders w ON w.id = c.work_order_id
        JOIN items i ON i.id = w.item_id
        WHERE c.work_order_id = ? AND c.deleted_at IS NULL AND w.deleted_at IS NULL
        """,
        (work_order_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"工单 {work_order_id} 尚未归集成本")
    return dict(row)


def list_costs(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT c.*, w.no AS wo_no, w.done_qty AS done_qty, i.name AS item_name
        FROM fin_costs c JOIN work_orders w ON w.id = c.work_order_id
        JOIN items i ON i.id = w.item_id
        WHERE c.deleted_at IS NULL AND w.deleted_at IS NULL
        ORDER BY c.computed_at DESC, c.id DESC
        """
    ).fetchall()
    return db.rows_to_dicts(rows)


# ---------------------------------------------------------------- 账龄与汇总


BUCKET_LABELS = (
    "未到期", "逾期 1–30 天", "逾期 31–60 天", "逾期 61–90 天", "逾期 90 天以上",
)


def aging_index(record: dict[str, Any], today: date | None = None) -> int | None:
    """单张单据落在哪个账龄桶；已结清/无余额返回 None。

    报表、账龄表、应收页的桶筛选都调这一个函数，否则点进去的数字和报表对不上。
    """
    if record["status"] in ("settled", "cancelled"):
        return None
    remain = int(record["amount_cents"]) - int(record["paid_cents"])
    if remain <= 0:
        return None
    today = today or date.today()
    try:
        due = date.fromisoformat(str(record["due_date"])[:10])
    except ValueError:
        due = today
    overdue = (today - due).days
    if overdue <= 0:
        return 0
    if overdue <= 30:
        return 1
    if overdue <= 60:
        return 2
    if overdue <= 90:
        return 3
    return 4


def aging(conn: sqlite3.Connection, target_type: str = "receivable") -> list[dict[str, Any]]:
    """按到期日把未结清单据分到账龄桶里，逾期天数越大越靠前。"""
    rows = list_receivables(conn) if target_type == "receivable" else list_payables(conn)
    today = date.today()
    buckets = [{"label": label, "count": 0, "cents": 0} for label in BUCKET_LABELS]
    for row in rows:
        index = aging_index(row, today)
        if index is None:
            continue
        buckets[index]["count"] += 1
        buckets[index]["cents"] += int(row["amount_cents"]) - int(row["paid_cents"])
    return buckets


def overdue_documents(conn: sqlite3.Connection, target_type: str = "receivable",
                      limit: int = 5, today: date | None = None) -> list[dict[str, Any]]:
    """逾期未结的单据，按拖得最久排。

    驾驶舱要回答的不是「一共逾期多少」而是「哪几张单卡住了、卡了多久」——
    账龄表按区间汇总，永远指不到具体那一张，催款时还是得回列表里翻。
    """
    rows = list_receivables(conn) if target_type == "receivable" else list_payables(conn)
    today = today or date.today()
    result = []
    for row in rows:
        if row["status"] in ("settled", "cancelled"):
            continue
        remain = int(row["amount_cents"]) - int(row["paid_cents"])
        if remain <= 0:
            continue
        try:
            due = date.fromisoformat(str(row["due_date"])[:10])
        except (TypeError, ValueError):
            continue
        days = (today - due).days
        if days <= 0:
            continue
        result.append({
            "no": row["no"], "partner_name": row.get("partner_name") or "",
            "remain_cents": remain, "due_date": str(row["due_date"])[:10], "days": days,
        })
    result.sort(key=lambda item: (-item["days"], -item["remain_cents"]))
    return result[:limit]


def summary(conn: sqlite3.Connection) -> dict[str, Any]:
    """财务驾驶舱用的五个数：应收余额、应付余额、逾期金额、本月回款、本月成本。"""
    today = db.today_iso()
    month = today[:7]

    def scalar(sql: str, params: tuple = ()) -> int:
        row = conn.execute(sql, params).fetchone()
        return int(row[0] or 0)

    ar = scalar(
        """
        SELECT COALESCE(SUM(amount_cents - paid_cents), 0) FROM fin_receivables
        WHERE deleted_at IS NULL AND status IN ('open', 'partial')
        """
    )
    ap = scalar(
        """
        SELECT COALESCE(SUM(amount_cents - paid_cents), 0) FROM fin_payables
        WHERE deleted_at IS NULL AND status IN ('open', 'partial')
        """
    )
    overdue = scalar(
        """
        SELECT COALESCE(SUM(amount_cents - paid_cents), 0) FROM fin_receivables
        WHERE deleted_at IS NULL AND status IN ('open', 'partial') AND due_date < ?
        """,
        (today,),
    )
    receipts = scalar(
        """
        SELECT COALESCE(SUM(amount_cents), 0) FROM fin_payments
        WHERE deleted_at IS NULL AND status = 'posted' AND kind = 'receipt'
          AND SUBSTR(pay_date, 1, 7) = ?
        """,
        (month,),
    )
    cost = scalar(
        """
        SELECT COALESCE(SUM(c.total_cents), 0)
        FROM fin_costs c JOIN work_orders w ON w.id = c.work_order_id
        WHERE c.deleted_at IS NULL AND w.deleted_at IS NULL
          AND SUBSTR(c.computed_at, 1, 7) = ?
        """,
        (month,),
    )
    return {
        "ar_cents": ar, "ap_cents": ap, "overdue_cents": overdue,
        "month_receipts_cents": receipts, "month_cost_cents": cost,
    }


def settle_receivable(
    conn: sqlite3.Connection,
    receivable_id: int,
    amount_cents: int,
    method: str = "bank",
    pay_date: str = "",
    memo: str = "",
    actor: str = "system",
) -> dict[str, Any]:
    """页面上的「收款」按钮：按未收余额全额核销这一张应收单。"""
    ar = get_receivable(conn, receivable_id)
    if ar["status"] in ("settled", "cancelled"):
        raise ValueError(f"{ar['no']} 已结清或已作废，无需再收")
    remain = int(ar["amount_cents"]) - int(ar["paid_cents"])
    if amount_cents != remain:
        raise ValueError(
            f"应收剩余 {_yuan_text(remain)}，本次收款 {_yuan_text(amount_cents)}，" 
            "请一次收清或走分次核销"
        )
    return register_payment(
        conn, "receipt", int(ar["partner_id"] or 0), amount_cents,
        [("receivable", receivable_id, amount_cents)],
        method=method, pay_date=pay_date, memo=memo or f"收回 {ar['no']}", actor=actor,
    )


def settle_payable(
    conn: sqlite3.Connection,
    payable_id: int,
    amount_cents: int,
    method: str = "bank",
    pay_date: str = "",
    memo: str = "",
    actor: str = "system",
) -> dict[str, Any]:
    """页面上的「付款」按钮：按未付余额全额核销这一张应付单。"""
    ap = get_payable(conn, payable_id)
    if ap["status"] in ("settled", "cancelled"):
        raise ValueError(f"{ap['no']} 已结清或已作废，无需再付")
    remain = int(ap["amount_cents"]) - int(ap["paid_cents"])
    if amount_cents != remain:
        raise ValueError(
            f"应付剩余 {_yuan_text(remain)}，本次付款 {_yuan_text(amount_cents)}，" 
            "请一次付清或走分次核销"
        )
    return register_payment(
        conn, "payment", int(ap["partner_id"] or 0), amount_cents,
        [("payable", payable_id, amount_cents)],
        method=method, pay_date=pay_date, memo=memo or f"支付 {ap['no']}", actor=actor,
    )
