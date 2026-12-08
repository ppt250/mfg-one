"""采购退货挂质量案件（v2.0）：坏料退回去，八环闭环里得留一条记录。

走查里挂着的那条：退货原因是自由文本，「批次硬度不达标」写完就没了，
质检既不知道这件事，也没法追供应商的整改。退货的货是「不合格来料」，
它本来就该进 NCR；这里把两条线接上——退货时勾一下，案件自己长出来，
退货单上写着案件号，案件上写着退货单号。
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

import db  # noqa: E402
import purchase  # noqa: E402
import quality  # noqa: E402


class ReturnCaseBase(HttpBase):
    """和退货测试同一套种子：一张含税采购单，收满 10 件（单价 50 元）。"""

    def ordered_po(self, qty=10, price_cents=5000):
        with closing(db.connect()) as conn, conn:
            po = purchase.create_order(conn, self.supplier["id"],
                                       order_date=self.today, actor="buy1")
            line = purchase.add_line(conn, po["id"], self.raw["id"], qty=qty,
                                     price_cents=price_cents, actor="buy1")
            purchase.transition(conn, po["id"], "ordered", actor="buy1")
            purchase.receive(conn, line["id"], qty, self.warehouse["id"], actor="wh1")
            return po["id"], line["id"]

    def return_with_case(self, reason="批次硬度不达标", qty=3):
        order_id, line_id = self.ordered_po()
        with closing(db.connect()) as conn, conn:
            result = purchase.return_to_supplier(
                conn, line_id, qty, self.warehouse["id"],
                reason=reason, actor="wh1", open_case=True,
            )
        return result


class TestCaseFromReturn(ReturnCaseBase):
    def test_return_opens_a_case_and_both_sides_point_at_each_other(self):
        result = self.return_with_case()
        self.assertTrue(result["case_no"].startswith("NC"), result.get("case_no"))

        with closing(db.connect()) as conn:
            case = quality.get_case(conn, result["case_id"])
        self.assertEqual(case["source_return_id"], result["return_id"])
        self.assertEqual(case["ring"], 1)
        self.assertEqual(case["owner"], "quality")
        self.assertIn(result["return_no"], case["title"])
        # 案件标题里得有物料和数量，质检点开就知道退的是什么
        self.assertIn(self.raw["code"], case["title"])
        self.assertIn("3", case["title"])

        with closing(db.connect()) as conn:
            record = purchase.get_return(conn, result["return_id"])
        self.assertEqual(record["case_no"], result["case_no"])
        self.assertEqual(record["case_id"], result["case_id"])

    def test_plain_return_does_not_raise_a_case(self):
        """买错了、订多了这类退货不是质量问题，不勾就不该给质检派活。"""
        order_id, line_id = self.ordered_po()
        with closing(db.connect()) as conn:
            cases_before = len(quality.list_cases(conn))
            todos_before = conn.execute(
                "SELECT COUNT(*) FROM todos WHERE ref_type = 'case' "
                "AND status = 'open' AND deleted_at IS NULL").fetchone()[0]
        with closing(db.connect()) as conn, conn:
            result = purchase.return_to_supplier(
                conn, line_id, 2, self.warehouse["id"], reason="订多了", actor="wh1")
        self.assertIsNone(result["case_id"])
        self.assertEqual(result["case_no"], "")
        with closing(db.connect()) as conn:
            self.assertEqual(len(quality.list_cases(conn)), cases_before)
            record = purchase.get_return(conn, result["return_id"])
            self.assertIsNone(record["case_id"])
            self.assertEqual(record["case_no"] or "", "")
            todos_now = conn.execute(
                "SELECT COUNT(*) FROM todos WHERE ref_type = 'case' "
                "AND status = 'open' AND deleted_at IS NULL").fetchone()[0]
        self.assertEqual(todos_now, todos_before)


class TestReturnCaseUi(ReturnCaseBase):
    def test_return_form_offers_the_case_checkbox(self):
        self.ordered_po()
        code, _, body = self.request("/purchase", cookie=self.session("wh1"))
        self.assertEqual(code, 200)
        self.assertIn('name="open_case"', body)
        self.assertIn("开质量案件", body)

    def test_checked_box_opens_case_and_page_shows_the_number(self):
        order_id, line_id = self.ordered_po()
        cookie = self.session("wh1")
        code, _, _ = self.request("/purchase", cookie=cookie, fields={
            "action": "return_to_supplier", "po_line_id": str(line_id),
            "qty": "3", "warehouse_id": str(self.warehouse["id"]),
            "reason": "批次硬度不达标", "lot_no": "", "open_case": "1",
        })
        self.assertEqual(code, 303)
        with closing(db.connect()) as conn:
            ret = purchase.list_returns(conn, order_id=order_id)[0]
            case = quality.get_case(conn, ret["case_id"])
        self.assertEqual(case["ring"], 1)
        self.assertEqual(case["owner"], "quality")
        code, _, body = self.request("/purchase", cookie=cookie)
        self.assertEqual(code, 200)
        self.assertIn(f'/cases/{case["id"]}', body)
        self.assertIn(case["no"], body)

    def test_unchecked_box_returns_without_a_case(self):
        order_id, line_id = self.ordered_po()
        code, _, _ = self.request("/purchase", cookie=self.session("wh1"), fields={
            "action": "return_to_supplier", "po_line_id": str(line_id),
            "qty": "2", "warehouse_id": str(self.warehouse["id"]),
            "reason": "订多了", "lot_no": "",
        })
        self.assertEqual(code, 303)
        with closing(db.connect()) as conn:
            ret = purchase.list_returns(conn, order_id=order_id)[0]
        self.assertIsNone(ret["case_id"])


class TestBothDocumentsMentionTheOther(ReturnCaseBase):
    def test_return_sheet_prints_the_case_number(self):
        result = self.return_with_case()
        code, _, body = self.request(
            f'/print/purchase_return/{result["return_id"]}', cookie=self.session("wh1"))
        self.assertEqual(code, 200)
        self.assertIn("质量案件", body)
        self.assertIn(result["case_no"], body)

    def test_case_page_links_back_to_the_return_sheet(self):
        result = self.return_with_case(reason="批次硬度不达标")
        code, _, body = self.request(f'/cases/{result["case_id"]}', cookie=self.session("qa1"))
        self.assertEqual(code, 200)
        self.assertIn("来源：采购退货", body)
        self.assertIn(result["return_no"], body)
        self.assertIn(f'/print/purchase_return/{result["return_id"]}', body)


class TestGuards(ReturnCaseBase):
    def test_failed_return_leaves_no_orphan_case(self):
        """退多了被拦在半路：不许留下一张没人认领的案件，也不许多出退货单。"""
        order_id, line_id = self.ordered_po()
        with closing(db.connect()) as conn:
            cases_before = len(quality.list_cases(conn))
            returns_before = len(purchase.list_returns(conn))
        with closing(db.connect()) as conn:
            with self.assertRaises(ValueError):
                with conn:
                    purchase.return_to_supplier(
                        conn, line_id, 99, self.warehouse["id"],
                        reason="退多了", actor="wh1", open_case=True)
            self.assertEqual(len(quality.list_cases(conn)), cases_before)
            self.assertEqual(len(purchase.list_returns(conn)), returns_before)

    def test_old_database_gains_the_source_return_column(self):
        with closing(db.connect()) as conn, conn:
            conn.execute("DROP INDEX IF EXISTS idx_cases_source_return")
            conn.execute("ALTER TABLE cases DROP COLUMN source_return_id")
        db.init_db()
        with closing(db.connect()) as conn:
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(cases)")}
        self.assertIn("source_return_id", columns)
        # 迁移后照样能建带来源的案子，不是只加了个空列
        result = self.return_with_case(qty=1)
        self.assertTrue(result["case_no"].startswith("NC"))
