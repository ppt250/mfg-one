"""P1-1：单价表单的单位必须跟表头一致（元），不能还叫「分」。

走查发现的真实伤害：表单写「单价（分）」，同页表头写「单价（元）」，
用户按表头填 1200，实际落成 12.00 元——差 100 倍。
`amount_cents` 在 v1.3 已改成 `amount_yuan`，这三处 `price_cents` 是漏掉的同类字段。
"""

from __future__ import annotations

import sys
import unittest
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for candidate in (ROOT, Path(__file__).resolve().parent):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

import db  # noqa: E402
import purchase  # noqa: E402
import sales  # noqa: E402
from test_ux_p2 import HttpBase  # noqa: E402


class TestPriceUnit(HttpBase):
    def test_forms_say_yuan_not_cents(self):
        """加行表单的输入框：有 price_yuan，没有 price_cents。"""
        cookie = self.session("admin1")
        with closing(db.connect()) as conn, conn:
            # 加行表单只在草稿单上渲染，先各造一张
            sales.create_quotation(conn, self.customer["id"],
                                   valid_until=self.today, actor="tester")
            sales.create_order(conn, self.customer["id"], order_date=self.today,
                               due_date=self.today, actor="tester")
        for path in ("/sales", "/purchase", "/quotations"):
            with self.subTest(path=path):
                _, _, html = self.request(path, cookie=cookie)
                self.assertNotIn('name="price_cents"', html,
                                 f"{path} 还在按「分」收单价")
                self.assertIn('name="price_yuan"', html,
                              f"{path} 的加行表单没有按「元」收单价")

    def test_sales_line_price_is_read_as_yuan(self):
        with closing(db.connect()) as conn, conn:
            order = sales.create_order(conn, self.customer["id"],
                                       order_date=self.today, due_date=self.today,
                                       actor="tester")
        code, _, _ = self.request("/sales", fields={
            "action": "add_sales_line", "order_id": str(order["id"]),
            "item_id": str(self.finished["id"]), "qty": "2", "price_yuan": "1200",
        }, cookie=self.session("sales1"))
        self.assertEqual(code, 303)
        with closing(db.connect()) as conn:
            row = conn.execute(
                "SELECT price_cents FROM sales_lines WHERE order_id = ? AND deleted_at IS NULL",
                (order["id"],),
            ).fetchone()
        self.assertEqual(row[0], 120000, "1200 元必须落成 120000 分，不能是 1200 分")

    def test_purchase_line_price_is_read_as_yuan(self):
        with closing(db.connect()) as conn, conn:
            order = purchase.create_order(conn, self.supplier["id"],
                                          order_date=self.today, actor="tester")
        code, _, _ = self.request("/purchase", fields={
            "action": "add_purchase_line", "order_id": str(order["id"]),
            "item_id": str(self.raw["id"]), "qty": "3", "price_yuan": "9.8",
        }, cookie=self.session("buy1"))
        self.assertEqual(code, 303)
        with closing(db.connect()) as conn:
            row = conn.execute(
                "SELECT price_cents FROM purchase_lines WHERE order_id = ? AND deleted_at IS NULL",
                (order["id"],),
            ).fetchone()
        self.assertEqual(row[0], 980, "9.8 元必须落成 980 分")

    def test_bad_price_is_chinese(self):
        """填错时的文案说「单价」，不能说「金额」。"""
        with closing(db.connect()) as conn, conn:
            order = sales.create_order(conn, self.customer["id"],
                                       order_date=self.today, due_date=self.today,
                                       actor="tester")
        code, _, html = self.request("/sales", fields={
            "action": "add_sales_line", "order_id": str(order["id"]),
            "item_id": str(self.finished["id"]), "qty": "1", "price_yuan": "abc",
        }, cookie=self.session("sales1"))
        self.assertEqual(code, 400)
        self.assertIn("单价", html)
        self.assertNotIn("金额格式不对", html)


if __name__ == "__main__":
    unittest.main()
