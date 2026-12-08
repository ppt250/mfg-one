"""采购退货（v1.6）：收货之后退给供应商，库存、应付、订单状态一起走。

对应走查报告里挂着的那条缺口——「已收部分要退货或另行处理」当时只写了文案，
没有落点：退不了货，取消又被拦，车间只能线下打电话让供应商拉走。
"""

from __future__ import annotations

import sys
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for candidate in (ROOT, Path(__file__).resolve().parent):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

from test_ux_p2 import HttpBase  # noqa: E402

import app  # noqa: E402
import db  # noqa: E402
import finance  # noqa: E402
import purchase  # noqa: E402
import stock  # noqa: E402


class ReturnBase(HttpBase):
    """统一种一张带价格的采购单，收满 10 件（单价 50 元 = 5000 分）。"""

    def ordered_po(self, qty=10, price_cents=5000, receive=True, lot_no=None):
        with closing(db.connect()) as conn, conn:
            po = purchase.create_order(conn, self.supplier["id"],
                                       order_date=self.today, actor="buy1")
            line = purchase.add_line(conn, po["id"], self.raw["id"], qty=qty,
                                     price_cents=price_cents, actor="buy1")
            purchase.transition(conn, po["id"], "ordered", actor="buy1")
            if receive:
                purchase.receive(conn, line["id"], qty, self.warehouse["id"],
                                 actor="wh1", lot_no=lot_no)
            return po["id"], line["id"]

    def po_status(self, order_id):
        with closing(db.connect()) as conn:
            return purchase.get_order(conn, order_id)["status"]

    def po_line(self, order_id, line_id):
        with closing(db.connect()) as conn:
            order = purchase.get_order(conn, order_id)
            return next(line for line in order["lines"] if line["id"] == line_id)

    def payable_of(self, order_id):
        with closing(db.connect()) as conn:
            row = conn.execute(
                "SELECT * FROM fin_payables WHERE source_type = 'purchase_order' "
                "AND source_id = ? AND deleted_at IS NULL",
                (order_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    def open_todos(self, order_id):
        with closing(db.connect()) as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM todos WHERE ref_type = 'purchase_order' AND ref_id = ? "
                "AND status = 'open' AND deleted_at IS NULL", (order_id,))]


# ------------------------------------------------------------ 库存与应付一起动

class TestReturnBooks(ReturnBase):
    def test_return_moves_stock_back_and_trims_payable(self):
        order_id, line_id = self.ordered_po()
        with closing(db.connect()) as conn:
            before = stock.balance(conn, self.raw["id"], self.warehouse["id"])
            self.assertEqual(before, 110.0)  # 种子里 100 + 本次收 10
            payable_before = self.payable_of(order_id)
            self.assertEqual(payable_before["amount_cents"], 50000)

        with closing(db.connect()) as conn, conn:
            result = purchase.return_to_supplier(
                conn, line_id, 3, self.warehouse["id"], reason="表面划伤", actor="wh1")

        with closing(db.connect()) as conn:
            self.assertEqual(stock.balance(conn, self.raw["id"], self.warehouse["id"]), 107.0)
            line = self.po_line(order_id, line_id)
            self.assertEqual(line["returned_qty"], 3.0)
            # received_qty 是净收：退掉的不再算「已收」，否则打印单会写成
            # 「订购 10 / 已收 13」，看单的人以为多收了货。
            self.assertEqual(line["received_qty"], 7.0)
            self.assertEqual(line["returnable_qty"], 7.0)
            payable = self.payable_of(order_id)
            self.assertEqual(payable["amount_cents"], 35000)
            vouchers = conn.execute(
                "SELECT * FROM fin_vouchers WHERE source_type = 'payable_return' "
                "AND source_id = ?", (payable["id"],)).fetchall()
            self.assertEqual(len(vouchers), 1)
            self.assertEqual(vouchers[0]["total_debit_cents"], 15000)
            moves = conn.execute(
                "SELECT kind, qty, ref_type, ref_id, note FROM stock_moves "
                "WHERE kind = 'out_purchase'").fetchall()
            self.assertEqual(len(moves), 1)
            self.assertEqual(moves[0]["qty"], -3.0)
            # 流水挂在退货单上（v2.5 改的）：一张采购单可能退过好几次，
            # 只挂订单的话，作废时分不清该把哪一批货收回来。
            self.assertEqual(moves[0]["ref_type"], "purchase_return")
            self.assertEqual(moves[0]["ref_id"], result["return_id"])
            self.assertIn("表面划伤", moves[0]["note"])
        self.assertEqual(result["order_status"], "partial")

    def test_return_keeps_order_partial_then_back_to_received(self):
        """退了一点变部分到货；供应商补回来，收满再转已到货。"""
        order_id, line_id = self.ordered_po()
        with closing(db.connect()) as conn, conn:
            purchase.return_to_supplier(conn, line_id, 4, self.warehouse["id"], actor="wh1")
        self.assertEqual(self.po_status(order_id), "partial")
        self.assertEqual([t["user_role"] for t in self.open_todos(order_id)], ["purchase"])

        with closing(db.connect()) as conn, conn:
            purchase.receive(conn, line_id, 4, self.warehouse["id"], actor="wh1")
        self.assertEqual(self.po_status(order_id), "received")
        self.assertEqual(self.open_todos(order_id), [])
        line = self.po_line(order_id, line_id)
        self.assertEqual(line["received_qty"], 10.0)
        self.assertEqual(line["returned_qty"], 4.0)  # 累计退过多少仍留着，便于对账

    def test_full_return_goes_back_to_ordered_and_cancels_payable(self):
        order_id, line_id = self.ordered_po()
        with closing(db.connect()) as conn, conn:
            purchase.return_to_supplier(conn, line_id, 10, self.warehouse["id"], actor="wh1")
        self.assertEqual(self.po_status(order_id), "ordered")
        payable = self.payable_of(order_id)
        self.assertEqual(payable["status"], "cancelled")
        self.assertEqual(payable["amount_cents"], 0)
        roles = {t["user_role"] for t in self.open_todos(order_id)}
        self.assertEqual(roles, {"warehouse"})

    def test_fully_returned_order_can_be_cancelled(self):
        order_id, line_id = self.ordered_po()
        with closing(db.connect()) as conn, conn:
            purchase.return_to_supplier(conn, line_id, 10, self.warehouse["id"], actor="wh1")
            purchase.transition(conn, order_id, "cancelled", actor="buy1")
        self.assertEqual(self.po_status(order_id), "cancelled")

    def test_zero_price_return_skips_payable(self):
        """赠品、免费样品退回：库存照退，账上本来就没有应付，不该报错。"""
        order_id, line_id = self.ordered_po(price_cents=0)
        self.assertIsNone(self.payable_of(order_id))
        with closing(db.connect()) as conn, conn:
            result = purchase.return_to_supplier(conn, line_id, 2,
                                                 self.warehouse["id"], actor="wh1")
        self.assertEqual(result["returned_qty"], 2.0)
        self.assertIsNone(result["payable"])


# ---------------------------------------------------------------- 拦在门口的

class TestReturnGuards(ReturnBase):
    def test_over_return_names_the_remainder(self):
        _, line_id = self.ordered_po()
        with closing(db.connect()) as conn, conn:
            purchase.return_to_supplier(conn, line_id, 4, self.warehouse["id"], actor="wh1")
        with closing(db.connect()) as conn, conn:
            with self.assertRaises(ValueError) as caught:
                purchase.return_to_supplier(conn, line_id, 7, self.warehouse["id"], actor="wh1")
        self.assertIn("手上只有 6", str(caught.exception))
        self.assertIn("累计退过 4", str(caught.exception))

    def test_cannot_return_before_receipt(self):
        order_id, line_id = self.ordered_po(receive=False)
        with closing(db.connect()) as conn, conn:
            with self.assertRaises(ValueError) as caught:
                purchase.return_to_supplier(conn, line_id, 1, self.warehouse["id"], actor="wh1")
        self.assertIn("还没收过货", str(caught.exception))
        self.assertEqual(self.po_status(order_id), "ordered")

    def test_return_rejects_when_stock_already_consumed(self):
        """货已经领走用掉了，库存里没有实物可退——不能靠退货把账面做平。"""
        _, line_id = self.ordered_po(qty=10)
        with closing(db.connect()) as conn, conn:
            stock.post_move(conn, kind="out_prod", item_id=self.raw["id"],
                            warehouse_id=self.warehouse["id"], qty=108,
                            ref_type="work_order", ref_id=1, actor="prod1")
            with self.assertRaises(ValueError) as caught:
                purchase.return_to_supplier(conn, line_id, 5, self.warehouse["id"], actor="wh1")
        self.assertIn("Insufficient stock", str(caught.exception))
        with closing(db.connect()) as conn:
            returned = conn.execute(
                "SELECT returned_qty FROM purchase_lines WHERE id = ?", (line_id,)
            ).fetchone()[0]
            self.assertEqual(returned, 0.0)

    def test_return_blocked_when_already_paid(self):
        """付过款了不能直接退：账上会留负数应付，指路「先作废付款」。"""
        order_id, line_id = self.ordered_po()
        with closing(db.connect()) as conn, conn:
            payable = self.payable_of(order_id)
            finance.settle_payable(conn, payable["id"], 50000, actor="mgr1")
        with closing(db.connect()) as conn, conn:
            with self.assertRaises(ValueError) as caught:
                purchase.return_to_supplier(conn, line_id, 2, self.warehouse["id"], actor="wh1")
        message = str(caught.exception)
        self.assertIn("作废", message)
        with closing(db.connect()) as conn:
            self.assertEqual(stock.balance(conn, self.raw["id"], self.warehouse["id"]), 110.0)
            self.assertEqual(self.po_line(order_id, line_id)["returned_qty"], 0.0)

    def test_partial_payment_allows_return_within_unpaid(self):
        order_id, line_id = self.ordered_po()
        with closing(db.connect()) as conn, conn:
            payable = self.payable_of(order_id)
            finance.register_payment(
                conn, "payment", self.supplier["id"], 20000,
                [("payable", payable["id"], 20000)], actor="mgr1")
        with closing(db.connect()) as conn, conn:
            purchase.return_to_supplier(conn, line_id, 3, self.warehouse["id"], actor="wh1")
        with closing(db.connect()) as conn:
            payable = self.payable_of(order_id)
            self.assertEqual(payable["amount_cents"], 35000)
            self.assertEqual(payable["paid_cents"], 20000)
            self.assertEqual(payable["status"], "partial")

    def test_return_with_explicit_lot_consumes_that_lot(self):
        order_id, line_id = self.ordered_po(qty=10, lot_no="L-A")
        with closing(db.connect()) as conn, conn:
            purchase.return_to_supplier(conn, line_id, 5, self.warehouse["id"],
                                        lot_no="L-A", actor="wh1")
        with closing(db.connect()) as conn:
            row = conn.execute(
                "SELECT SUM(qty) FROM stock_moves WHERE kind = 'out_purchase' "
                "AND lot_no = 'L-A' AND deleted_at IS NULL").fetchone()
            self.assertEqual(row[0], -5.0)


# ---------------------------------------------------------------- 界面与权限

class TestReturnUi(ReturnBase):
    def test_page_shows_return_form_after_receipt(self):
        order_id, _ = self.ordered_po()
        code, _, body = self.request("/purchase", cookie=self.session("buy1"))
        self.assertEqual(code, 200)
        self.assertIn("return_to_supplier", body)
        self.assertIn("已退", body)

    def test_warehouse_returns_via_http(self):
        order_id, line_id = self.ordered_po()
        cookie = self.session("wh1")
        code, headers, _ = self.request("/purchase", cookie=cookie, fields={
            "action": "return_to_supplier", "po_line_id": str(line_id),
            "qty": "2", "warehouse_id": str(self.warehouse["id"]),
            "reason": "尺寸超差", "lot_no": "",
        })
        self.assertEqual(code, 303)
        with closing(db.connect()) as conn:
            self.assertEqual(self.po_line(order_id, line_id)["returned_qty"], 2.0)

    def test_warehouse_still_cannot_order_or_cancel(self):
        order_id, _ = self.ordered_po(receive=False)
        cookie = self.session("wh1")
        code, _, body = self.request("/purchase", cookie=cookie, fields={
            "action": "cancel_purchase", "order_id": str(order_id),
        })
        self.assertEqual(code, 403)
        self.assertIn("只能收货和退货", body)

    def test_sales_cannot_return(self):
        _, line_id = self.ordered_po()
        code, _, _ = self.request("/purchase", cookie=self.session("sales1"), fields={
            "action": "return_to_supplier", "po_line_id": str(line_id),
            "qty": "1", "warehouse_id": str(self.warehouse["id"]),
        })
        self.assertEqual(code, 403)

    def test_over_return_reports_on_page(self):
        _, line_id = self.ordered_po()
        code, _, body = self.request("/purchase", cookie=self.session("buy1"), fields={
            "action": "return_to_supplier", "po_line_id": str(line_id),
            "qty": "99", "warehouse_id": str(self.warehouse["id"]),
        })
        self.assertEqual(code, 400)
        self.assertIn("最多只能退 10", body)

    def test_print_sheet_has_returned_column(self):
        order_id, line_id = self.ordered_po()
        with closing(db.connect()) as conn, conn:
            purchase.return_to_supplier(conn, line_id, 2, self.warehouse["id"], actor="wh1")
        code, _, body = self.request(f"/print/purchase/{order_id}",
                                     cookie=self.session("buy1"))
        self.assertEqual(code, 200)
        self.assertIn("已退", body)
        # 数量列统一去掉多余的 .0：打印件上写「2」不写「2.0」
        self.assertNotIn("2.0", body)
        self.assertIn('<td class="num">2</td>', body)


# ------------------------------------------------------------------ 退货单

class TestReturnDocument(ReturnBase):
    """退货不能只留痕迹：仓库得有一张能打印、能给供应商签字的单。"""

    def test_return_writes_a_printable_document(self):
        order_id, line_id = self.ordered_po(lot_no="L-2601")
        with closing(db.connect()) as conn, conn:
            result = purchase.return_to_supplier(
                conn, line_id, 3, self.warehouse["id"],
                reason="表面划伤", actor="wh1", lot_no="L-2601")
        self.assertTrue(result["return_no"].startswith("PR"), result["return_no"])

        with closing(db.connect()) as conn:
            doc = purchase.get_return(conn, result["return_id"])
        self.assertIsNotNone(doc)
        self.assertEqual(doc["no"], result["return_no"])
        self.assertEqual(doc["order_id"], order_id)
        self.assertEqual(doc["supplier_name"], self.supplier["name"])
        self.assertEqual(doc["reason"], "表面划伤")
        self.assertEqual(doc["created_by"], "wh1")
        self.assertEqual(doc["total_cents"], 15000)
        self.assertEqual(doc["qty_total"], 3.0)
        self.assertEqual(len(doc["lines"]), 1)
        line = doc["lines"][0]
        self.assertEqual(line["po_line_id"], line_id)
        self.assertEqual(line["item_code"], "RM-1")
        self.assertEqual(line["qty"], 3.0)
        self.assertEqual(line["lot_no"], "L-2601")
        self.assertEqual(line["price_cents"], 5000)
        self.assertEqual(line["amount_cents"], 15000)
        self.assertTrue(line["warehouse_name"])

    def test_fifo_return_leaves_batch_blank(self):
        """没点批次就是先进先出，单上批次留空（打印时写「先进先出」）。"""
        _, line_id = self.ordered_po(lot_no="L-2601")
        with closing(db.connect()) as conn, conn:
            result = purchase.return_to_supplier(
                conn, line_id, 2, self.warehouse["id"], actor="wh1")
        with closing(db.connect()) as conn:
            doc = purchase.get_return(conn, result["return_id"])
        self.assertIsNone(doc["lines"][0]["lot_no"])
        code, _, body = self.request(f'/print/purchase_return/{result["return_id"]}',
                                     cookie=self.session("buy1"))
        self.assertEqual(code, 200)
        self.assertIn("先进先出", body)

    def test_each_return_gets_its_own_number_per_line(self):
        """一行退两次是两张单：对账要能指着单号说「这两笔各退了多少」。"""
        order_id, line_id = self.ordered_po()
        with closing(db.connect()) as conn, conn:
            first = purchase.return_to_supplier(conn, line_id, 2, self.warehouse["id"], actor="wh1")
        with closing(db.connect()) as conn, conn:
            second = purchase.return_to_supplier(conn, line_id, 3, self.warehouse["id"], actor="wh1")
        self.assertNotEqual(first["return_no"], second["return_no"])
        with closing(db.connect()) as conn:
            line = self.po_line(order_id, line_id)
            self.assertEqual([doc["no"] for doc in line["returns"]],
                             [first["return_no"], second["return_no"]])
            self.assertEqual([doc["qty"] for doc in line["returns"]], [2.0, 3.0])
            listed = purchase.list_returns(conn, order_id=order_id)
            self.assertEqual([r["no"] for r in listed],
                             [second["return_no"], first["return_no"]])

    def test_sheet_hides_prices_from_warehouse(self):
        """仓库能退货、能打单，但不该在纸上看到采购价。"""
        _, line_id = self.ordered_po()
        with closing(db.connect()) as conn, conn:
            result = purchase.return_to_supplier(
                conn, line_id, 2, self.warehouse["id"], reason="生锈", actor="wh1")
        with closing(db.connect()) as conn:
            doc = purchase.get_return(conn, result["return_id"])
        visible = app.purchase_return_document(conn, doc, True)
        hidden = app.purchase_return_document(conn, doc, False)
        self.assertIn("单价（元）", visible)
        self.assertIn("合计数量 2，金额 100.00 元", visible)
        self.assertNotIn("单价", hidden)
        self.assertNotIn("合计金额", hidden)
        self.assertIn("合计数量 2", hidden)
        self.assertIn("供应商签收", hidden)

    def test_page_links_to_the_sheet_and_sheet_opens(self):
        order_id, line_id = self.ordered_po()
        cookie = self.session("wh1")
        code, _, _ = self.request("/purchase", cookie=cookie, fields={
            "action": "return_to_supplier", "po_line_id": str(line_id),
            "qty": "2", "warehouse_id": str(self.warehouse["id"]),
            "reason": "尺寸超差", "lot_no": "",
        })
        self.assertEqual(code, 303)
        code, _, body = self.request("/purchase", cookie=cookie)
        self.assertEqual(code, 200)
        with closing(db.connect()) as conn:
            doc = purchase.list_returns(conn, order_id=order_id)[0]
        self.assertIn(f'/print/purchase_return/{doc["id"]}', body)
        self.assertIn(doc["no"], body)

        # 仓库自己打开：200，有单号和签收位，没有金额。
        code, _, sheet = self.request(f'/print/purchase_return/{doc["id"]}', cookie=cookie)
        self.assertEqual(code, 200)
        self.assertIn(doc["no"], sheet)
        self.assertIn("供应商签收", sheet)
        self.assertNotIn("合计金额", sheet)
        # 采购打开：金额在。
        code, _, sheet = self.request(f'/print/purchase_return/{doc["id"]}',
                                      cookie=self.session("buy1"))
        self.assertEqual(code, 200)
        self.assertIn("合计数量 2，金额 100.00 元", sheet)

    def test_purchase_page_lists_recent_returns(self):
        """单子一多、订单转已到货，退货单不能只在明细格里翻得出来。"""
        order_id, line_id = self.ordered_po()
        with closing(db.connect()) as conn, conn:
            result = purchase.return_to_supplier(
                conn, line_id, 2, self.warehouse["id"], reason="生锈", actor="wh1")
        code, _, body = self.request("/purchase", cookie=self.session("buy1"))
        self.assertEqual(code, 200)
        self.assertIn("最近退货", body)
        self.assertIn(result["return_no"], body)
        self.assertIn(f'/print/purchase_return/{result["return_id"]}', body)
        self.assertIn("生锈", body)
        self.assertIn("100.00", body)  # 采购能看金额

    def test_sheet_404s_when_return_is_missing(self):
        code, _, _ = self.request("/print/purchase_return/999999",
                                  cookie=self.session("buy1"))
        self.assertEqual(code, 404)


# ------------------------------------------------------------------ 老库迁移

class TestMigration(HttpBase):
    def test_old_database_learns_out_purchase(self):
        """老库的 CHECK 里没有 out_purchase，init_db 要能就地重建并保住已有流水。"""
        with closing(db.connect()) as conn:
            conn.execute("DROP TABLE stock_moves")
            conn.execute(
                """
                CREATE TABLE stock_moves (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    no TEXT NOT NULL UNIQUE,
                    kind TEXT NOT NULL CHECK(kind IN ('in_purchase', 'in_prod',
                                                      'out_ship', 'out_prod', 'adjust')),
                    item_id INTEGER NOT NULL REFERENCES items(id),
                    warehouse_id INTEGER NOT NULL REFERENCES warehouses(id),
                    qty REAL NOT NULL,
                    lot_no TEXT,
                    ref_type TEXT NOT NULL DEFAULT '',
                    ref_id INTEGER,
                    note TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    deleted_at TEXT
                )
                """
            )
            ts = db.now_iso()
            conn.execute(
                "INSERT INTO stock_moves (no, kind, item_id, warehouse_id, qty, ref_type,"
                " ref_id, note, created_at, updated_at) VALUES"
                " ('SM-OLD-1', 'in_purchase', ?, ?, 5.0, '', NULL, '老流水', ?, ?)",
                (self.raw["id"], self.warehouse["id"], ts, ts),
            )
            conn.commit()

        db.init_db()

        with closing(db.connect()) as conn:
            sql = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'stock_moves'"
            ).fetchone()[0]
            self.assertIn("out_purchase", sql)
            kept = conn.execute("SELECT COUNT(*) FROM stock_moves WHERE no = 'SM-OLD-1'").fetchone()[0]
            self.assertEqual(kept, 1)
            # 重建后必须真的能写新类型，不然迁移只是换了个字样
            stock.post_move(conn, kind="out_purchase", item_id=self.raw["id"],
                            warehouse_id=self.warehouse["id"], qty=1,
                            ref_type="purchase_order", ref_id=1, actor="wh1")

    def test_migration_is_idempotent(self):
        db.init_db()
        db.init_db()
        with closing(db.connect()) as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' "
                "AND name LIKE 'stock_moves%'").fetchone()[0]
            self.assertEqual(count, 1)


if __name__ == "__main__":
    import unittest

    unittest.main()
