"""一案多料合并一张退货单（v2.6）：一批坏料，一张纸退回去。

v2.3 的案件页一次只能退一行。同一个案子判了三颗料不合格，就得点三次、
出三张单、给供应商三张纸；到了对账，还得自己把三张加起来才知道这批退了多少。
现场的做法是：一张退货单写三行，供应商签一次字。

这一版把「一张单多行」做出来：
- 服务层 `purchase.create_return(order_id, lines)` 一次落一张单、多行明细、
  多笔出库流水（全部挂同一张单，作废时整单回滚）；
- `return_to_supplier` 收成单行的薄壳，老调用方与旧单行为不变；
- 案件页按采购单分组：一张单一个表单、一颗料一行，只填要退的那几行；
- 一张单只对一个供应商，跨采购单的行不许混在一张纸上。
"""

from __future__ import annotations

import sys
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for candidate in (ROOT, Path(__file__).resolve().parent):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

from test_case_return import CaseReturnBase  # noqa: E402

import db  # noqa: E402
import finance  # noqa: E402
import mdm  # noqa: E402
import purchase  # noqa: E402
import quality  # noqa: E402


class BatchBase(CaseReturnBase):
    """一张采购单两行：RM-1 十件单价 50，RM-2 五件单价 20，都收满。"""

    def two_line_po(self):
        with closing(db.connect()) as conn, conn:
            bolt = mdm.create_item(conn, "RM-2", "螺栓", kind="raw",
                                   cost_cents=2000, actor="tester")
            po = purchase.create_order(conn, self.supplier["id"],
                                       order_date=self.today, actor="buy1")
            first = purchase.add_line(conn, po["id"], self.raw["id"], qty=10,
                                      price_cents=5000, actor="buy1")
            second = purchase.add_line(conn, po["id"], bolt["id"], qty=5,
                                       price_cents=2000, actor="buy1")
            purchase.transition(conn, po["id"], "ordered", actor="buy1")
            purchase.receive(conn, first["id"], 10, self.warehouse["id"], actor="wh1")
            purchase.receive(conn, second["id"], 5, self.warehouse["id"], actor="wh1")
            return po["id"], first["id"], second["id"], bolt["id"]

    def batch(self, order_id, pairs, **kwargs):
        lines = [{"po_line_id": line_id, "qty": qty, "warehouse_id": self.warehouse["id"]}
                 for line_id, qty in pairs]
        with closing(db.connect()) as conn, conn:
            return purchase.create_return(conn, order_id, lines, actor="wh1", **kwargs)

    def po_line(self, line_id):
        with closing(db.connect()) as conn:
            return dict(conn.execute("SELECT * FROM purchase_lines WHERE id = ?",
                                     (line_id,)).fetchone())

    def payable(self, order_id):
        with closing(db.connect()) as conn:
            return conn.execute(
                "SELECT * FROM fin_payables WHERE source_type = 'purchase_order' "
                "AND source_id = ? AND deleted_at IS NULL", (order_id,)).fetchone()


class TestBatchService(BatchBase):
    def test_one_paper_holds_several_lines(self):
        order_id, first, second, _ = self.two_line_po()
        doc = self.batch(order_id, [(first, 4), (second, 2)])

        with closing(db.connect()) as conn:
            record = purchase.get_return(conn, doc["return_id"])
            total = conn.execute(
                "SELECT COUNT(*) FROM purchase_returns WHERE deleted_at IS NULL").fetchone()[0]
        self.assertEqual(total, 1)
        self.assertEqual([line["po_line_id"] for line in record["lines"]], [first, second])
        self.assertEqual(record["qty_total"], 6.0)
        self.assertEqual(doc["line_count"], 2)

    def test_every_line_posts_its_own_move_on_the_same_document(self):
        order_id, first, second, bolt = self.two_line_po()
        doc = self.batch(order_id, [(first, 4), (second, 2)])

        with closing(db.connect()) as conn:
            moves = conn.execute(
                "SELECT * FROM stock_moves WHERE ref_type = 'purchase_return' AND ref_id = ? "
                "ORDER BY id", (doc["return_id"],)).fetchall()
        self.assertEqual(len(moves), 2)
        self.assertEqual([m["item_id"] for m in moves], [self.raw["id"], bolt])
        self.assertEqual([m["qty"] for m in moves], [-4.0, -2.0])
        self.assertEqual([m["kind"] for m in moves], ["out_purchase", "out_purchase"])

    def test_purchase_lines_shrink_one_by_one(self):
        order_id, first, second, _ = self.two_line_po()
        self.batch(order_id, [(first, 4), (second, 2)])

        self.assertEqual(self.po_line(first)["received_qty"], 6.0)
        self.assertEqual(self.po_line(first)["returned_qty"], 4.0)
        self.assertEqual(self.po_line(second)["received_qty"], 3.0)
        self.assertEqual(self.po_line(second)["returned_qty"], 2.0)

    def test_amount_is_summed_per_line_and_once_in_total(self):
        order_id, first, second, _ = self.two_line_po()
        doc = self.batch(order_id, [(first, 4), (second, 2)])

        with closing(db.connect()) as conn:
            record = purchase.get_return(conn, doc["return_id"])
        self.assertEqual([line["amount_cents"] for line in record["lines"]], [20000, 4000])
        self.assertEqual(record["total_cents"], 24000)

    def test_payable_shrinks_by_the_whole_amount_at_once(self):
        order_id, first, second, _ = self.two_line_po()
        before = self.payable(order_id)
        self.batch(order_id, [(first, 4), (second, 2)])
        after = self.payable(order_id)
        self.assertEqual(before["amount_cents"] - after["amount_cents"], 24000)

    def test_order_status_settles_once_after_all_lines(self):
        order_id, first, second, _ = self.two_line_po()
        doc = self.batch(order_id, [(first, 10), (second, 5)])
        self.assertEqual(doc["order_status"], "ordered")

        with closing(db.connect()) as conn:
            todos = conn.execute(
                "SELECT title FROM todos WHERE ref_type = 'purchase_order' AND ref_id = ? "
                "AND status = 'open' AND user_role = 'warehouse' AND deleted_at IS NULL",
                (order_id,)).fetchall()
        self.assertEqual(len(todos), 1)
        self.assertIn("采购到货收货", todos[0]["title"])

    def test_a_line_from_another_order_is_refused(self):
        order_id, first, _, _ = self.two_line_po()
        other_order, other_line = self.ordered_po()
        with self.assertRaises(ValueError) as caught:
            self.batch(order_id, [(first, 2), (other_line, 1)])
        self.assertIn("不属于", str(caught.exception))

    def test_the_same_line_twice_is_refused(self):
        """同一行填两遍，等于绕过「手上还剩多少」的检查，必须拦住。"""
        order_id, first, _, _ = self.two_line_po()
        with self.assertRaises(ValueError) as caught:
            self.batch(order_id, [(first, 4), (first, 4)])
        self.assertIn("两次", str(caught.exception))

    def test_no_lines_is_refused(self):
        order_id, _, _, _ = self.two_line_po()
        with self.assertRaises(ValueError) as caught:
            self.batch(order_id, [])
        self.assertIn("至少要退一行", str(caught.exception))

    def test_zero_qty_line_is_refused(self):
        order_id, first, _, _ = self.two_line_po()
        with self.assertRaises(ValueError) as caught:
            self.batch(order_id, [(first, 0)])
        self.assertIn("大于零", str(caught.exception))

    def test_over_return_names_the_offending_item_and_writes_nothing(self):
        order_id, first, second, _ = self.two_line_po()
        with closing(db.connect()) as conn:
            before = conn.execute(
                "SELECT COUNT(*) FROM purchase_returns").fetchone()[0]
        with self.assertRaises(ValueError) as caught:
            self.batch(order_id, [(first, 4), (second, 99)])
        message = str(caught.exception)
        self.assertIn("RM-2", message)
        self.assertIn("最多只能退 5", message)

        with closing(db.connect()) as conn:
            after = conn.execute("SELECT COUNT(*) FROM purchase_returns").fetchone()[0]
        self.assertEqual(before, after)                       # 一张单都没落
        self.assertEqual(self.po_line(first)["received_qty"], 10.0)  # 前一行也没动

    def test_case_links_once_for_the_whole_batch(self):
        order_id, first, second, _ = self.two_line_po()
        with closing(db.connect()) as conn, conn:
            case = quality.create_case(conn, "这批来料全不合格", actor="qa1")
        doc = self.batch(order_id, [(first, 4), (second, 2)], case_id=case["id"])
        self.assertEqual(doc["case_id"], case["id"])

        with closing(db.connect()) as conn:
            doc_row = purchase.get_return(conn, doc["return_id"])
            listed = purchase.list_returns(conn, case_id=case["id"])
        self.assertEqual(doc_row["case_no"], case["no"])
        self.assertEqual([row["id"] for row in listed], [doc["return_id"]])
        self.assertEqual(listed[0]["qty_total"], 6.0)

    def test_open_case_title_counts_the_rest(self):
        order_id, first, second, _ = self.two_line_po()
        doc = self.batch(order_id, [(first, 4), (second, 2)], open_case=True)
        with closing(db.connect()) as conn:
            case = quality.get_case(conn, doc["case_id"])
        self.assertIn("RM-1", case["title"])
        self.assertIn("等 2 项", case["title"])

    def test_voiding_the_batch_puts_every_line_back(self):
        order_id, first, second, _ = self.two_line_po()
        before = self.payable(order_id)
        doc = self.batch(order_id, [(first, 4), (second, 2)])
        with closing(db.connect()) as conn, conn:
            purchase.void_return(conn, doc["return_id"], "整批退错了", actor="wh1")

        self.assertEqual(self.po_line(first)["received_qty"], 10.0)
        self.assertEqual(self.po_line(second)["received_qty"], 5.0)
        self.assertEqual(self.payable(order_id)["amount_cents"], before["amount_cents"])

    def test_single_line_wrapper_keeps_the_old_shape(self):
        """老调用方还在用单行接口：返回的仍是「这一行」的样子。"""
        order_id, line_id = self.ordered_po()
        with closing(db.connect()) as conn, conn:
            result = purchase.return_to_supplier(
                conn, line_id, 3, self.warehouse["id"], reason="划伤", actor="wh1")
        self.assertEqual(result["returned_qty"], 3.0)
        self.assertEqual(result["received_qty"], 7.0)
        self.assertEqual(result["returned_amount_cents"], 15000)
        self.assertEqual(result["order_status"], "partial")
        self.assertTrue(result["return_no"].startswith("PR"))


class TestBatchPage(BatchBase):
    def submit(self, case_id, fields, username="wh1"):
        return self.request(f"/cases/{case_id}", fields=fields,
                            cookie=self.session(username))

    def test_case_page_lists_one_form_per_order_with_a_row_per_line(self):
        order_id, first, second, _ = self.two_line_po()
        with closing(db.connect()) as conn, conn:
            case = quality.create_case(conn, "来料全不合格", actor="qa1")

        code, _, body = self.request(f"/cases/{case['id']}", cookie=self.session("wh1"))
        self.assertEqual(code, 200)
        self.assertIn(f'name="qty_{first}"', body)
        self.assertIn(f'name="qty_{second}"', body)
        self.assertIn('name="order_id"', body)
        self.assertIn("RM-1", body)
        self.assertIn("RM-2", body)
        # 一张采购单只有一个表单：提交一次就是一张单
        self.assertEqual(body.count('value="return_for_case_batch"'), 1)

    def test_posting_the_form_returns_the_filled_lines_only(self):
        order_id, first, second, _ = self.two_line_po()
        with closing(db.connect()) as conn, conn:
            case = quality.create_case(conn, "来料全不合格", actor="qa1")

        code, headers, _ = self.submit(case["id"], {
            "action": "return_for_case_batch", "order_id": str(order_id),
            "warehouse_id": str(self.warehouse["id"]), "reason": "判不合格，一起退",
            f"qty_{first}": "4", f"qty_{second}": "",
        })
        self.assertEqual(code, 303)
        self.assertEqual(headers["Location"], f'/cases/{case["id"]}')

        with closing(db.connect()) as conn:
            listed = purchase.list_returns(conn, case_id=case["id"])
            doc = purchase.get_return(conn, listed[0]["id"])
        self.assertEqual(len(listed), 1)
        self.assertEqual([line["po_line_id"] for line in doc["lines"]], [first])
        self.assertEqual(doc["reason"], "判不合格，一起退")

    def test_blank_form_is_refused_on_the_same_page(self):
        order_id, first, second, _ = self.two_line_po()
        with closing(db.connect()) as conn, conn:
            case = quality.create_case(conn, "来料全不合格", actor="qa1")

        code, _, body = self.submit(case["id"], {
            "action": "return_for_case_batch", "order_id": str(order_id),
            "warehouse_id": str(self.warehouse["id"]),
            f"qty_{first}": "", f"qty_{second}": "",
        })
        self.assertEqual(code, 400)
        self.assertIn("至少要退一行", body)
        with closing(db.connect()) as conn:
            self.assertEqual(purchase.list_returns(conn, case_id=case["id"]), [])

    def test_quality_cannot_post_the_batch(self):
        """判不合格归质检，动库存和应付归采购/仓库——和 v2.3 同一条线。"""
        order_id, first, second, _ = self.two_line_po()
        with closing(db.connect()) as conn, conn:
            case = quality.create_case(conn, "来料全不合格", actor="qa1")
        code, _, _ = self.submit(case["id"], {
            "action": "return_for_case_batch", "order_id": str(order_id),
            "warehouse_id": str(self.warehouse["id"]),
            f"qty_{first}": "4",
        }, username="qa1")
        self.assertEqual(code, 403)
        with closing(db.connect()) as conn:
            self.assertEqual(purchase.list_returns(conn, case_id=case["id"]), [])

    def test_after_a_return_the_same_order_stays_on_top(self):
        """判定的那颗料退光了，主表单仍应是本案那张采购单，不是别家也有的同款料。"""
        order_id, first, second, _ = self.two_line_po()
        with closing(db.connect()) as conn, conn:
            # 另一家供应商也送过 RM-1：按「哪颗料」排序的话会抢到主位
            other = purchase.create_order(conn, self.supplier["id"],
                                          order_date=self.today, actor="buy1")
            other_line = purchase.add_line(conn, other["id"], self.raw["id"], qty=6,
                                           price_cents=5200, actor="buy1")
            purchase.transition(conn, other["id"], "ordered", actor="buy1")
            purchase.receive(conn, other_line["id"], 6, self.warehouse["id"], actor="wh1")
            inspection = quality.create_inspection(conn, "iqc", self.raw["id"], 10, "fail",
                                                   actor="qa1")
            case_id = conn.execute(
                "SELECT id FROM cases WHERE source_inspection_id = ?",
                (inspection["id"],)).fetchone()[0]
            order_no = conn.execute("SELECT no FROM purchase_orders WHERE id = ?",
                                    (order_id,)).fetchone()[0]
            other_no = conn.execute("SELECT no FROM purchase_orders WHERE id = ?",
                                    (other["id"],)).fetchone()[0]

        # 先退掉本案那张单上的 RM-1（全退），它就没有可退的 RM-1 了
        self.submit(case_id, {
            "action": "return_for_case_batch", "order_id": str(order_id),
            "warehouse_id": str(self.warehouse["id"]),
            f"qty_{first}": "10",
        })
        _, _, body = self.request(f"/cases/{case_id}", cookie=self.session("wh1"))
        primary = body.split("<details")[0]
        self.assertIn(order_no, primary)          # 还是这张单
        self.assertIn("RM-2", primary)            # 剩下的那颗料就在这儿退
        self.assertNotIn(other_no, primary)       # 别家的同款料不许抢位

    def test_closed_case_has_no_form(self):
        order_id, first, _, _ = self.two_line_po()
        with closing(db.connect()) as conn, conn:
            case = quality.create_case(conn, "来料全不合格", actor="qa1")
        self.close_case(case["id"])

        code, _, body = self.request(f"/cases/{case['id']}", cookie=self.session("wh1"))
        self.assertEqual(code, 200)
        self.assertIn("案件已关闭", body)
        self.assertNotIn('value="return_for_case_batch"', body)

    def test_recent_returns_say_how_many_lines(self):
        order_id, first, second, _ = self.two_line_po()
        doc = self.batch(order_id, [(first, 4), (second, 2)])
        code, _, body = self.request("/purchase", cookie=self.session("buy1"))
        self.assertEqual(code, 200)
        self.assertIn(doc["return_no"], body)
        self.assertIn("2 项", body)
