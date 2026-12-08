"""P0 修复：完工不入库 + 计划不下推销售单。

这两条是走查时真点出来的断链（reports/WALKTHROUGH-多角色走查-20261127.md）：
1. 工单报满完工，库存不动，也没有任何界面入口能补 —— 生产与库存之间是断的。
2. 计划下达不会推动销售单，发货页只认 planned，于是「计划都下达了，发货页看不到这张单」。

测试都对着库存余额和单据状态逐条核对，不看页面能不能打开。
"""

from __future__ import annotations

import os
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

import app  # noqa: E402
import db  # noqa: E402
import mes  # noqa: E402
import plan  # noqa: E402
import sales  # noqa: E402
import stock  # noqa: E402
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


class ProdBase(ReportBase):
    """ReportBase 里已经有一张 qty=10、报满完工、未入库的工单，正好拿来测。"""

    def make_plan(self, order_status=None, *, item_id=None, qty=10):
        """建一张（可选关联销售单的）计划，返回 (order, plan_row)。"""
        with closing(db.connect()) as conn, conn:
            order = None
            if order_status is not None:
                order = sales.create_order(
                    conn, self.customer["id"],
                    order_date=self.today, due_date=self.today, actor="tester",
                )
                sales.add_line(conn, order["id"], self.finished["id"],
                               qty=qty, price_cents=15000, actor="tester")
                if order_status in ("confirmed", "planned"):
                    sales.transition(conn, order["id"], "confirmed", actor="tester")
                if order_status == "planned":
                    sales.transition(conn, order["id"], "planned", actor="tester")
            plan_row = plan.create_plan(
                conn, item_id or self.finished["id"], qty,
                sales_order_id=order["id"] if order else None,
                start_date=self.today, due_date=self.today, actor="tester",
            )
        return order, plan_row


# ----------------------------------------------------------------- 完工入库


class TestPendingReceipts(ProdBase):
    def test_initial_inbound_does_not_count_as_receipt(self):
        """期初入库（in_prod 但没有 work_order 关联）不能被当成完工入库。"""
        with closing(db.connect()) as conn:
            rows = stock.pending_production_receipts(conn)
            self.assertEqual([r["id"] for r in rows], [self.work_order["id"]])
            self.assertEqual(rows[0]["received_qty"], 0.0)
            self.assertEqual(rows[0]["pending_qty"], 10.0)

    def test_receive_posts_move_and_increases_balance(self):
        wo_id = self.work_order["id"]
        with closing(db.connect()) as conn, conn:
            before = balance_of(conn, self.finished["id"], self.warehouse["id"])
            move = stock.receive_from_workorder(
                conn, wo_id, self.warehouse["id"], 10, actor="wh1",
            )
            self.assertEqual(move["kind"], "in_prod")
            self.assertEqual(move["ref_type"], "work_order")
            self.assertEqual(move["ref_id"], wo_id)
            self.assertEqual(move["qty"], 10.0)
            after = balance_of(conn, self.finished["id"], self.warehouse["id"])
            self.assertEqual(after, db.round_qty(before + 10))
            self.assertEqual(stock.pending_production_receipts(conn), [])

    def test_partial_receipt_keeps_remainder(self):
        """分批入库：入 6 剩 4，剩下的还挂在待入库。"""
        wo_id = self.work_order["id"]
        with closing(db.connect()) as conn, conn:
            stock.receive_from_workorder(conn, wo_id, self.warehouse["id"], 6, actor="wh1")
            rows = stock.pending_production_receipts(conn)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["received_qty"], 6.0)
            self.assertEqual(rows[0]["pending_qty"], 4.0)

            stock.receive_from_workorder(conn, wo_id, self.warehouse["id"], 4, actor="wh1")
            self.assertEqual(stock.pending_production_receipts(conn), [])

    def test_over_receive_rejected(self):
        wo_id = self.work_order["id"]
        with closing(db.connect()) as conn, conn:
            before = balance_of(conn, self.finished["id"], self.warehouse["id"])
            with self.assertRaises(ValueError) as ctx:
                stock.receive_from_workorder(conn, wo_id, self.warehouse["id"], 11, actor="wh1")
            self.assertIn("exceeds pending quantity", str(ctx.exception))
            self.assertEqual(balance_of(conn, self.finished["id"], self.warehouse["id"]), before)

    def test_receiving_twice_over_total_rejected(self):
        """先入 10 再入 1：第二次必须被拦，不能把库存凭空造出来。"""
        wo_id = self.work_order["id"]
        with closing(db.connect()) as conn, conn:
            stock.receive_from_workorder(conn, wo_id, self.warehouse["id"], 10, actor="wh1")
            with self.assertRaises(ValueError):
                stock.receive_from_workorder(conn, wo_id, self.warehouse["id"], 1, actor="wh1")

    def test_unfinished_workorder_rejected(self):
        with closing(db.connect()) as conn, conn:
            wo = mes.create_work_order(conn, self.finished["id"], qty=5, actor="tester")
            mes.release_work_order(conn, wo["id"], actor="tester")
            with self.assertRaises(ValueError) as ctx:
                stock.receive_from_workorder(
                    conn, wo["id"], self.warehouse["id"], 5, actor="wh1",
                )
            self.assertIn("must be completed first", str(ctx.exception))

    def test_completion_creates_warehouse_todo(self):
        """工单完工要给仓库留一条待办，否则没人知道有货等着入。"""
        with closing(db.connect()) as conn:
            titles = [r[0] for r in conn.execute(
                "SELECT title FROM todos WHERE user_role = 'warehouse' AND status = 'open'"
            )]
            self.assertTrue(any(self.work_order["no"] in t for t in titles), titles)


# ------------------------------------------------------- 计划下达推销售单


class TestPlanPromotesSalesOrder(ProdBase):
    def test_released_plan_moves_confirmed_order_to_planned(self):
        order, plan_row = self.make_plan("confirmed")
        with closing(db.connect()) as conn, conn:
            plan.release_plan(conn, plan_row["id"], actor="prod1")
            status = conn.execute(
                "SELECT status FROM sales_orders WHERE id = ?", (order["id"],)
            ).fetchone()[0]
            self.assertEqual(status, "planned")

    def test_draft_order_is_not_promoted(self):
        """销售单还没确认就被计划带飞，等于绕过确认。"""
        order, plan_row = self.make_plan("draft")
        with closing(db.connect()) as conn, conn:
            plan.release_plan(conn, plan_row["id"], actor="prod1")
            status = conn.execute(
                "SELECT status FROM sales_orders WHERE id = ?", (order["id"],)
            ).fetchone()[0]
            self.assertEqual(status, "draft")

    def test_already_planned_order_untouched(self):
        order, plan_row = self.make_plan("planned")
        with closing(db.connect()) as conn, conn:
            plan.release_plan(conn, plan_row["id"], actor="prod1")
            status = conn.execute(
                "SELECT status FROM sales_orders WHERE id = ?", (order["id"],)
            ).fetchone()[0]
            self.assertEqual(status, "planned")

    def test_plan_without_sales_order_still_releases(self):
        _, plan_row = self.make_plan(None)
        with closing(db.connect()) as conn, conn:
            after = plan.release_plan(conn, plan_row["id"], actor="prod1")
            self.assertEqual(after["status"], "released")


# ------------------------------------------------------------------- HTTP


class TestReceiptHttp(ProdBase):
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

    def test_stock_page_shows_pending_block(self):
        cookie = self.session("wh1")
        code, _, html = self.request("/stock", cookie=cookie)
        self.assertEqual(code, 200)
        self.assertIn("完工待入库", html)
        self.assertIn("确认入库", html)
        self.assertIn(self.work_order["no"], html)

    def test_warehouse_can_receive(self):
        cookie = self.session("wh1")
        code, _, _ = self.request("/stock", fields={
            "action": "receive_production",
            "wo_id": str(self.work_order["id"]),
            "warehouse_id": str(self.warehouse["id"]),
            "qty": "10",
            "lot_no": "",
        }, cookie=cookie)
        self.assertEqual(code, 303)
        with closing(db.connect()) as conn:
            self.assertEqual(stock.pending_production_receipts(conn), [])
            moves = conn.execute(
                "SELECT qty FROM stock_moves WHERE kind='in_prod' AND ref_type='work_order' "
                "AND ref_id = ?", (self.work_order["id"],)
            ).fetchall()
            self.assertEqual([m[0] for m in moves], [10.0])

    def test_sales_cannot_receive(self):
        """入库是仓库的动作；销售在 /stock 连表单都看不到，直接提交也要 403。"""
        cookie = self.session("sales1")
        _, _, html = self.request("/stock", cookie=cookie)
        self.assertNotIn("确认入库", html)
        code, _, _ = self.request("/stock", fields={
            "action": "receive_production",
            "wo_id": str(self.work_order["id"]),
            "warehouse_id": str(self.warehouse["id"]),
            "qty": "10",
        }, cookie=cookie)
        self.assertEqual(code, 403)

    def test_deliveries_hint_explains_missing_orders(self):
        """'/deliveries' 空着时要说明为什么空，而不是静默不显示。"""
        with closing(db.connect()) as conn, conn:
            fresh = sales.create_order(conn, self.customer["id"], order_date=self.today,
                                       due_date=self.today, actor="tester")
            sales.add_line(conn, fresh["id"], self.finished["id"], qty=1,
                           price_cents=100, actor="tester")
            sales.transition(conn, fresh["id"], "confirmed", actor="tester")
        cookie = self.session("sales1")
        code, _, html = self.request("/deliveries", cookie=cookie)
        self.assertEqual(code, 200)
        self.assertIn("生产计划还没下达", html)
        self.assertIn("/plans", html)


if __name__ == "__main__":
    unittest.main()
