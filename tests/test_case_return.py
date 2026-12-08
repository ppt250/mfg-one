"""从质量案件反向开退货单（v2.3）：判不合格的料，质检当场就能退。

v2.0 把两条线接上了一半：采购退货时勾一下能开案件。但反向走不通——
质检判了来料不合格，要退供应商，得先记住物料、翻到采购页、找到那张单、
再退一次；退完两边还是不相干，案件里看不出「已经退过」。

这一版补另一半：案件页直接开退货单。
- 退货单记 `case_id`（这张单是处理哪个案子的），案件页列出名下所有退货单；
- `cases.source_return_id` 保持原义（案件由退货触发），两个方向各记各的，
  不合并成一个字段——一张退货单可能既由案件发起、又要能反查，语义不同；
- 已关闭的案件不能再开新退货单；
- 一次只能挂一个来源：`case_id` 和 `open_case` 不能同时给。
"""

from __future__ import annotations

import sys
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for candidate in (ROOT, Path(__file__).resolve().parent):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

from test_return_case import ReturnCaseBase  # noqa: E402

import db  # noqa: E402
import mdm  # noqa: E402
import purchase  # noqa: E402
import quality  # noqa: E402


class CaseReturnBase(ReturnCaseBase):
    def make_case(self, title="来料硬度不足，折弯开裂"):
        with closing(db.connect()) as conn, conn:
            return quality.create_case(conn, title, actor="qa1")

    def return_for_case(self, case_id, qty=3, line_id=None, actor="wh1", **kwargs):
        if line_id is None:
            order_id, line_id = self.ordered_po()
        with closing(db.connect()) as conn, conn:
            return purchase.return_to_supplier(
                conn, line_id, qty, self.warehouse["id"],
                reason="判不合格，退供应商", actor=actor, case_id=case_id, **kwargs)

    def close_case(self, case_id):
        with closing(db.connect()) as conn, conn:
            for _ in range(8):
                record = quality.get_case(conn, case_id)
                if record["status"] == "closed":
                    return
                quality.advance_case(conn, case_id, "走完八环", actor="admin1")

    def case_returns(self, case_id):
        with closing(db.connect()) as conn:
            return purchase.list_returns(conn, case_id=case_id)


class TestService(CaseReturnBase):
    def test_the_return_carries_the_case_number_on_the_paper(self):
        case = self.make_case()
        result = self.return_for_case(case["id"])

        with closing(db.connect()) as conn:
            record = purchase.get_return(conn, result["return_id"])
        self.assertEqual(record["case_id"], case["id"])
        self.assertEqual(record["case_no"], case["no"])

    def test_the_case_lists_its_returns(self):
        case = self.make_case()
        result = self.return_for_case(case["id"])
        returns = self.case_returns(case["id"])
        self.assertEqual([row["no"] for row in returns], [result["return_no"]])

    def test_one_case_can_return_twice(self):
        """先退 3 件看供应商态度，剩下 2 件确认全废了再退——都是同一个案子。"""
        case = self.make_case()
        order_id, line_id = self.ordered_po()
        first = self.return_for_case(case["id"], qty=3, line_id=line_id)
        second = self.return_for_case(case["id"], qty=2, line_id=line_id)
        self.assertNotEqual(first["return_no"], second["return_no"])
        self.assertEqual(len(self.case_returns(case["id"])), 2)

    def test_a_closed_case_takes_no_new_returns(self):
        case = self.make_case()
        self.close_case(case["id"])
        order_id, line_id = self.ordered_po()
        with self.assertRaisesRegex(ValueError, "已关闭"):
            self.return_for_case(case["id"], line_id=line_id)

    def test_an_unknown_case_is_refused(self):
        order_id, line_id = self.ordered_po()
        with self.assertRaisesRegex(ValueError, "案件"):
            self.return_for_case(9999, line_id=line_id)

    def test_a_return_cannot_both_join_a_case_and_open_one(self):
        """一边说「挂到 5 号案」，一边说「顺手开个新案」——到底算哪个的，说不清。"""
        case = self.make_case()
        order_id, line_id = self.ordered_po()
        with self.assertRaisesRegex(ValueError, "不能同时"):
            self.return_for_case(case["id"], line_id=line_id, open_case=True)

    def test_the_return_still_moves_stock_and_payable(self):
        """挂案件不能把退货本身的事忘了：库存要出、应付要冲。"""
        case = self.make_case()
        order_id, line_id = self.ordered_po()
        with closing(db.connect()) as conn:
            before = conn.execute(
                "SELECT qty FROM stock_balances WHERE item_id = ? AND warehouse_id = ? "
                "AND deleted_at IS NULL", (self.raw["id"], self.warehouse["id"])).fetchone()[0]
        self.return_for_case(case["id"], qty=3, line_id=line_id)
        with closing(db.connect()) as conn:
            balance = conn.execute(
                "SELECT qty FROM stock_balances WHERE item_id = ? AND warehouse_id = ? "
                "AND deleted_at IS NULL", (self.raw["id"], self.warehouse["id"])).fetchone()[0]
            line = conn.execute("SELECT received_qty, returned_qty FROM purchase_lines "
                                "WHERE id = ?", (line_id,)).fetchone()
        self.assertEqual(db.round_qty(balance), db.round_qty(before) - 3.0)
        self.assertEqual(db.round_qty(line["received_qty"]), 7.0)
        self.assertEqual(db.round_qty(line["returned_qty"]), 3.0)


class TestReturnableLines(CaseReturnBase):
    def test_only_lines_with_stock_left_are_offered(self):
        order_id, line_id = self.ordered_po()
        with closing(db.connect()) as conn:
            before = purchase.list_returnable_lines(conn)
        self.assertEqual([row["po_line_id"] for row in before], [line_id])
        row = before[0]
        self.assertEqual(row["item_code"], self.raw["code"])
        self.assertEqual(row["supplier_name"], self.supplier["name"])
        self.assertEqual(db.round_qty(row["returnable_qty"]), 10.0)

        self.return_for_case(self.make_case()["id"], qty=4, line_id=line_id)
        with closing(db.connect()) as conn:
            after = purchase.list_returnable_lines(conn)
        self.assertEqual(db.round_qty(after[0]["returnable_qty"]), 6.0)

    def test_an_unreceived_order_is_not_offered(self):
        with closing(db.connect()) as conn, conn:
            po = purchase.create_order(conn, self.supplier["id"],
                                       order_date=self.today, actor="buy1")
            purchase.add_line(conn, po["id"], self.raw["id"], qty=5,
                              price_cents=5000, actor="buy1")
            purchase.transition(conn, po["id"], "ordered", actor="buy1")
        with closing(db.connect()) as conn:
            self.assertEqual(purchase.list_returnable_lines(conn), [])

    def test_filtering_by_item_narrows_the_list(self):
        order_id, line_id = self.ordered_po()
        with closing(db.connect()) as conn, conn:
            other = mdm.create_item(conn, "RM-77", "原料RM-77", kind="raw",
                                    cost_cents=100, actor="tester")
        with closing(db.connect()) as conn, conn:
            po = purchase.create_order(conn, self.supplier["id"],
                                       order_date=self.today, actor="buy1")
            line = purchase.add_line(conn, po["id"], other["id"], qty=4,
                                     price_cents=100, actor="buy1")
            purchase.transition(conn, po["id"], "ordered", actor="buy1")
            purchase.receive(conn, line["id"], 4, self.warehouse["id"], actor="wh1")
        with closing(db.connect()) as conn:
            only_other = purchase.list_returnable_lines(conn, item_id=other["id"])
        self.assertEqual([row["item_code"] for row in only_other], ["RM-77"])


class TestCasePage(CaseReturnBase):
    """案件页要能直接开退货单：质检判完不合格，不用再跑一趟采购页。"""

    def setUp(self):
        super().setUp()
        self.case = self.make_case()
        self.order_id, self.line_id = self.ordered_po()

    def page(self, username, case_id=None):
        return self.request(f'/cases/{case_id or self.case["id"]}',
                            cookie=self.session(username))

    def test_the_case_page_offers_the_return_form(self):
        code, _, body = self.page("wh1")
        self.assertEqual(code, 200)
        # v2.6 起一颗料一行：表单带着采购单和每一行的数量输入框
        self.assertIn('name="order_id"', body)
        self.assertIn(f'name="qty_{self.line_id}"', body)
        self.assertIn("开退货单", body)

    def test_the_form_names_the_order_supplier_and_material(self):
        """只写「#12」没人敢点：退错单是要赔钱的。"""
        _, _, body = self.page("wh1")
        with closing(db.connect()) as conn:
            order_no = conn.execute("SELECT no FROM purchase_orders WHERE id = ?",
                                    (self.order_id,)).fetchone()[0]
        self.assertIn(order_no, body)
        self.assertIn(self.raw["code"], body)
        self.assertIn(self.supplier["name"], body)

    def test_posting_the_form_creates_the_return(self):
        cookie = self.session("wh1")
        code, _, _ = self.request(f'/cases/{self.case["id"]}', cookie=cookie, fields={
            "action": "return_for_case",
            "po_line_id": str(self.line_id),
            "qty": "3",
            "warehouse_id": str(self.warehouse["id"]),
            "reason": "硬度不达标，全批退回",
        })
        self.assertEqual(code, 303)
        returns = self.case_returns(self.case["id"])
        self.assertEqual(len(returns), 1)
        self.assertEqual(db.round_qty(returns[0]["qty_total"]), 3.0)

        _, _, body = self.page("wh1")
        self.assertIn(returns[0]["no"], body)

    def test_quality_cannot_move_stock_by_opening_a_return(self):
        """退货动库存和应付，门槛按采购域算：质检判不合格可以，扣账不行。"""
        code, _, _ = self.request(f'/cases/{self.case["id"]}', cookie=self.session("qa1"),
                                  fields={
                                      "action": "return_for_case",
                                      "po_line_id": str(self.line_id),
                                      "qty": "3",
                                      "warehouse_id": str(self.warehouse["id"]),
                                      "reason": "判不合格",
                                  })
        self.assertEqual(code, 403)
        self.assertEqual(self.case_returns(self.case["id"]), [])

    def test_a_closed_case_shows_no_form(self):
        self.close_case(self.case["id"])
        _, _, body = self.page("wh1")
        self.assertNotIn('value="return_for_case_batch"', body)

    def test_over_returning_from_the_page_is_refused_with_a_number(self):
        code, _, body = self.request(f'/cases/{self.case["id"]}', cookie=self.session("wh1"),
                                     fields={
                                         "action": "return_for_case",
                                         "po_line_id": str(self.line_id),
                                         "qty": "99",
                                         "warehouse_id": str(self.warehouse["id"]),
                                         "reason": "手滑",
                                     })
        self.assertEqual(code, 400)
        self.assertIn("退多了", body)
        self.assertEqual(self.case_returns(self.case["id"]), [])


class TestPrintAndLegacy(CaseReturnBase):
    def test_the_return_sheet_shows_the_case_number(self):
        """退货单是给供应商签字的纸：上面得写着「这是 NC… 的处置」，否则对不上账。"""
        case = self.make_case()
        result = self.return_for_case(case["id"])
        code, _, body = self.request(f'/print/purchase_return/{result["return_id"]}',
                                     cookie=self.session("wh1"))
        self.assertEqual(code, 200)
        self.assertIn(case["no"], body)

    def test_a_case_opened_by_a_return_still_lists_it(self):
        """v2.0 的正向关联不能因为加了 case_id 就丢：退货开案那张单也要能查回来。"""
        with closing(db.connect()) as conn, conn:
            order = purchase.create_order(conn, self.supplier["id"],
                                          order_date=self.today, actor="buy1")
            line = purchase.add_line(conn, order["id"], self.raw["id"], qty=4,
                                     price_cents=3000, actor="buy1")
            purchase.transition(conn, order["id"], "ordered", actor="buy1")
            purchase.receive(conn, line["id"], 4, self.warehouse["id"], actor="wh1")
            result = purchase.return_to_supplier(
                conn, line["id"], 2, self.warehouse["id"],
                reason="批次混料", actor="wh1", open_case=True)

        with closing(db.connect()) as conn:
            record = purchase.get_return(conn, result["return_id"])
            listed = purchase.list_returns(conn, order_id=order["id"])
        self.assertEqual(record["case_no"], result["case_no"])
        self.assertEqual(listed[0]["case_no"], result["case_no"])

    def test_old_returns_table_gets_the_case_column(self):
        """老库没有 purchase_returns.case_id：升级后要能自己补上。"""
        with closing(db.connect()) as conn, conn:
            conn.execute("DROP INDEX IF EXISTS idx_purchase_returns_case")
            conn.execute("ALTER TABLE purchase_returns DROP COLUMN case_id")
        with closing(db.connect()) as conn:
            db.init_db(conn)
            columns = {row[1] for row in conn.execute("PRAGMA table_info(purchase_returns)")}
        self.assertIn("case_id", columns)

        case = self.make_case()
        result = self.return_for_case(case["id"])
        with closing(db.connect()) as conn:
            self.assertEqual(purchase.get_return(conn, result["return_id"])["case_no"], case["no"])



class TestPreselect(CaseReturnBase):
    """判的是哪颗料，下拉就默认退哪颗。"""

    def setUp(self):
        super().setUp()
        self.order_id, self.line_id = self.ordered_po()

    def test_a_case_from_a_failed_inspection_preselects_that_material(self):
        """三十多条可退行里挑，挑错就是退错供应商的货。"""
        with closing(db.connect()) as conn, conn:
            other = mdm.create_item(conn, "RM-88", "别的料", kind="raw",
                                    cost_cents=50, actor="tester")
            po = purchase.create_order(conn, self.supplier["id"],
                                       order_date=self.today, actor="buy1")
            line = purchase.add_line(conn, po["id"], other["id"], qty=5,
                                     price_cents=100, actor="buy1")
            purchase.transition(conn, po["id"], "ordered", actor="buy1")
            purchase.receive(conn, line["id"], 5, self.warehouse["id"], actor="wh1")
            inspection = quality.create_inspection(conn, "iqc", self.raw["id"], 5, "fail",
                                                   actor="qa1")
            case_id = conn.execute(
                "SELECT id FROM cases WHERE source_inspection_id = ?",
                (inspection["id"],)).fetchone()[0]
        code, _, body = self.request(f"/cases/{case_id}", cookie=self.session("wh1"))
        self.assertEqual(code, 200)
        # 主表单只列这颗料，并且预填数量；别的料收进折叠，别让一页摊三十行
        primary, _, folded = body.partition("<details")
        self.assertIn(f'name="qty_{self.line_id}"', primary)
        self.assertIn('value="10"', primary)          # 判的就是这颗，数量先填好
        self.assertIn("另外 1 条可退行", body)
        self.assertNotIn(f'name="qty_{line["id"]}"', primary)
        self.assertIn(f'name="qty_{line["id"]}"', folded)
