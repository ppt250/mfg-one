"""三条 P1：过账归仓库、金额按角色可见、盘点能过账。

走的都是「换个角色点一遍」发现的洞：
- P1-1 出库过账挂在销售权限上，仓库只能看，销售替仓库扣库存。
- P1-2 读权限只到页面级：销售能看采购进价、采购能看售价、全员能看报销金额。
- P1-3 盘点必须把每一行都填完才会进 counted，实际只盘差异项时永远卡在草稿，等于没有过账入口。
"""

from __future__ import annotations

import sys
import threading
import unittest
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import urlencode
from wsgiref.simple_server import WSGIRequestHandler, make_server

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import accounts  # noqa: E402
import app  # noqa: E402
import db  # noqa: E402
import purchase  # noqa: E402
import sales  # noqa: E402
import stock  # noqa: E402
import workflow  # noqa: E402
from test_bi import ReportBase  # noqa: E402


class QuietHandler(WSGIRequestHandler):
    def log_message(self, *_):
        pass


def balance_of(conn, item_id, warehouse_id):
    row = conn.execute(
        "SELECT qty FROM stock_balances WHERE item_id = ? AND warehouse_id = ? "
        "AND deleted_at IS NULL",
        (item_id, warehouse_id),
    ).fetchone()
    return db.round_qty(row[0]) if row is not None else 0.0


def stocktake_status(conn, stocktake_id):
    return conn.execute(
        "SELECT status FROM stocktakes WHERE id = ?", (stocktake_id,)
    ).fetchone()[0]


class GuardBase(ReportBase):
    def setUp(self):
        super().setUp()
        with closing(db.connect()) as conn, conn:
            # 一张带价格的采购单（进价 50.00）：验证采购价不对销售可见
            po = purchase.create_order(conn, self.supplier["id"],
                                       order_date=self.today, actor="tester")
            purchase.add_line(conn, po["id"], self.raw["id"], qty=1,
                              price_cents=5000, actor="tester")
            self.purchase_order = po

            # 一张待过账的发货单草稿：验证过账归仓库
            order2 = sales.create_order(conn, self.customer["id"],
                                        order_date=self.today, due_date=self.today,
                                        actor="tester")
            line2 = sales.add_line(conn, order2["id"], self.finished["id"], qty=1,
                                   price_cents=100, actor="tester")
            sales.transition(conn, order2["id"], "confirmed", actor="tester")
            sales.transition(conn, order2["id"], "planned", actor="tester")
            dn = sales.create_delivery(conn, order2["id"], actor="tester")
            sales.add_delivery_line(conn, dn["id"], self.finished["id"], qty=1,
                                    sales_line_id=line2["id"], actor="tester")
            self.draft_delivery = dn

            # 一条别人（qa1）发起的报销 3200 元
            workflow.create_approval(
                conn, "expense", "qa1", "质量部差旅报销", 320000, actor="qa1",
            )

    def new_stocktake(self):
        """建一张盘点单并只录第一行实盘，返回 (单, 首行)。"""
        with closing(db.connect()) as conn, conn:
            st = stock.create_stocktake(conn, self.warehouse["id"], actor="wh1")
            first = st["lines"][0]
            stock.set_count(conn, st["id"], first["item_id"],
                            db.round_qty(first["book_qty"]), actor="wh1")
            return st, first


class TestAmountReaders(unittest.TestCase):
    """口径本身：一条事实源，别在各页面各写一套。"""

    def test_sales_amount_only_sales_side(self):
        self.assertTrue(accounts.can_see_amount("sales", "sales"))
        self.assertTrue(accounts.can_see_amount("manager", "sales"))
        self.assertFalse(accounts.can_see_amount("purchase", "sales"))
        self.assertFalse(accounts.can_see_amount("warehouse", "sales"))

    def test_purchase_amount_not_for_sales(self):
        self.assertTrue(accounts.can_see_amount("purchase", "purchase"))
        self.assertFalse(accounts.can_see_amount("sales", "purchase"))
        self.assertFalse(accounts.can_see_amount("warehouse", "purchase"))

    def test_unknown_area_denies(self):
        self.assertFalse(accounts.can_see_amount("admin", "no-such-area"))


class TestPostDeliveryRoute(unittest.TestCase):
    def test_module_key_is_stock(self):
        """过账走 stock 模块权限，不是 sales。"""
        route = app.POST_ACTIONS[("/deliveries", "post_delivery")]
        self.assertEqual(route[0], "stock")


class TestStocktakeClosing(GuardBase):
    def test_partial_count_can_finish_and_adjust(self):
        """只盘一行也能过账，未盘的行不产生调整。"""
        with closing(db.connect()) as conn, conn:
            st = stock.create_stocktake(conn, self.warehouse["id"], actor="wh1")
            lines = st["lines"]
            self.assertGreater(len(lines), 1, "盘点单应该有快照行")
            first = lines[0]
            booked = db.round_qty(first["book_qty"])
            stock.set_count(conn, st["id"], first["item_id"], booked + 2, actor="wh1")
            # 只录了一行，状态仍是草稿——这正是原来卡死的地方
            self.assertEqual(stocktake_status(conn, st["id"]), "draft")

            stock.finish_counting(conn, st["id"], actor="wh1")
            self.assertEqual(stocktake_status(conn, st["id"]), "counted")

            before = balance_of(conn, first["item_id"], self.warehouse["id"])
            result = stock.adjust(conn, st["id"], actor="wh1")
            self.assertEqual(len(result["moves"]), 1, "只应对已盘的那一行产生流水")
            self.assertEqual(balance_of(conn, first["item_id"], self.warehouse["id"]),
                             db.round_qty(before + 2))
            for ln in [x for x in lines if x["id"] != first["id"]]:
                moves = conn.execute(
                    "SELECT COUNT(*) FROM stock_moves WHERE kind='adjust' "
                    "AND ref_type='stocktake' AND ref_id = ? AND item_id = ?",
                    (st["id"], ln["item_id"]),
                ).fetchone()[0]
                self.assertEqual(moves, 0, "未盘的行不该产生调整")

    def test_finish_requires_one_count(self):
        with closing(db.connect()) as conn, conn:
            st = stock.create_stocktake(conn, self.warehouse["id"], actor="wh1")
            with self.assertRaises(ValueError) as ctx:
                stock.finish_counting(conn, st["id"], actor="wh1")
            self.assertIn("no counted lines", str(ctx.exception))

    def test_finish_twice_rejected(self):
        st, first = self.new_stocktake()
        with closing(db.connect()) as conn, conn:
            stock.finish_counting(conn, st["id"], actor="wh1")
            with self.assertRaises(ValueError):
                stock.finish_counting(conn, st["id"], actor="wh1")

    def test_finish_creates_warehouse_todo(self):
        st, _ = self.new_stocktake()
        with closing(db.connect()) as conn, conn:
            stock.finish_counting(conn, st["id"], actor="wh1")
            titles = [r[0] for r in conn.execute(
                "SELECT title FROM todos WHERE user_role='warehouse' AND status='open'"
            )]
            self.assertTrue(any(st["no"] in t for t in titles), titles)


class TestHttp(GuardBase):
    def setUp(self):
        super().setUp()
        self.server = make_server("127.0.0.1", 0, app.application, handler_class=QuietHandler)
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever,
                                  kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def request(self, path, *, fields=None, cookie=""):
        headers = {"Cookie": cookie}
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            if fields is None:
                connection.request("GET", path, headers=headers)
            else:
                headers["Content-Type"] = "application/x-www-form-urlencoded"
                connection.request("POST", path, body=urlencode(fields), headers=headers)
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read().decode()
        finally:
            connection.close()

    def session(self, username):
        code, headers, _ = self.request("/login", fields={
            "username": username, "password": f"{username}-pass"}, cookie="")
        self.assertEqual(code, 303)
        return headers["Set-Cookie"].split(";", 1)[0]

    # ---------------------------------------------------------- P1-1 过账

    def test_sales_sees_no_post_button_and_gets_403(self):
        cookie = self.session("sales1")
        _, _, html = self.request("/deliveries", cookie=cookie)
        self.assertNotIn("出库仓库", html, "销售不该看到过账表单")
        code, _, _ = self.request("/deliveries", fields={
            "action": "post_delivery", "delivery_id": str(self.draft_delivery["id"]),
            "warehouse_id": str(self.warehouse["id"]),
        }, cookie=cookie)
        self.assertEqual(code, 403)

    def test_warehouse_can_post(self):
        cookie = self.session("wh1")
        _, _, html = self.request("/deliveries", cookie=cookie)
        self.assertIn("出库仓库", html)
        self.assertNotIn("新建发货单", html, "仓管不该有建发货单权限")

        with closing(db.connect()) as conn:
            before = balance_of(conn, self.finished["id"], self.warehouse["id"])
        code, _, _ = self.request("/deliveries", fields={
            "action": "post_delivery", "delivery_id": str(self.draft_delivery["id"]),
            "warehouse_id": str(self.warehouse["id"]),
        }, cookie=cookie)
        self.assertEqual(code, 303)
        with closing(db.connect()) as conn:
            after = balance_of(conn, self.finished["id"], self.warehouse["id"])
            self.assertEqual(after, db.round_qty(before - 1))
            state = conn.execute(
                "SELECT status FROM deliveries WHERE id = ?", (self.draft_delivery["id"],)
            ).fetchone()[0]
            self.assertEqual(state, "posted")

    # ---------------------------------------------------------- P1-2 金额

    def test_sales_cannot_see_purchase_price(self):
        """销售连采购模块都进不去；万一进去了也不能有进价（双保险）。"""
        cookie = self.session("sales1")
        code, _, html = self.request("/purchase", cookie=cookie)
        self.assertEqual(code, 403, "采购模块不归销售，整页该拦")
        self.assertNotIn("50.00", html, "销售不该看到采购进价")

    def test_buyer_can_see_purchase_price(self):
        cookie = self.session("buy1")
        _, _, html = self.request("/purchase", cookie=cookie)
        self.assertIn("50.00", html)

    def test_purchase_cannot_see_sales_price(self):
        cookie = self.session("buy1")
        code, _, html = self.request("/sales", cookie=cookie)
        self.assertEqual(code, 403, "销售模块不归采购，整页该拦")
        self.assertNotIn("150.00", html, "采购不该看到销售售价")

    def test_sales_can_see_sales_price(self):
        cookie = self.session("sales1")
        _, _, html = self.request("/sales", cookie=cookie)
        self.assertIn("150.00", html)

    def test_expense_amount_hidden_from_other_roles(self):
        cookie = self.session("buy1")
        _, _, html = self.request("/approvals", cookie=cookie)
        self.assertNotIn("3,200.00", html, "别人的报销金额不该给采购看")

    def test_applicant_sees_own_expense(self):
        cookie = self.session("qa1")
        _, _, html = self.request("/approvals", cookie=cookie)
        self.assertIn("3,200.00", html)

    def test_manager_sees_all_amounts(self):
        cookie = self.session("mgr1")
        _, _, purchase_html = self.request("/purchase", cookie=cookie)
        self.assertIn("50.00", purchase_html)
        _, _, approvals_html = self.request("/approvals", cookie=cookie)
        self.assertIn("3,200.00", approvals_html)

    # ---------------------------------------------------------- P1-3 盘点

    def test_stocktake_page_offers_finish(self):
        self.new_stocktake()
        cookie = self.session("wh1")
        _, _, html = self.request("/stocktakes", cookie=cookie)
        self.assertIn("结束录入", html)
        self.assertIn("未盘", html)

    def test_sales_cannot_finish_counting(self):
        st, _ = self.new_stocktake()
        cookie = self.session("sales1")
        code, _, _ = self.request("/stocktakes", fields={
            "action": "finish_counting", "stocktake_id": str(st["id"]),
        }, cookie=cookie)
        self.assertEqual(code, 403)


if __name__ == "__main__":
    unittest.main()
