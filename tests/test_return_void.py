"""采购退货作废（v2.5）：退错了不用再走一次入库对冲。

v2.0~v2.3 把「退得出去」打通了：退货顺手开案、案件反向开退货。但退错了——数量
多填一位、料拿错行、仓库选错——系统里没有回头路：库存扣了、应付冲了、案件按错
的数字往上走。现场只能再收一次货假装补回来，账面越描越黑。

这一轮补「作废」：库存回库、应付恢复、采购行回滚、订单状态重算，并留一条痕
（谁、什么时候、为什么）。作废不是删除：单据还在，号还在，打印件上盖「已作废」。
"""

from __future__ import annotations

import sys
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for candidate in (ROOT, Path(__file__).resolve().parent):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

from test_purchase_return import ReturnBase  # noqa: E402

import db  # noqa: E402
import mdm  # noqa: E402
import purchase  # noqa: E402
import stock  # noqa: E402


class VoidBase(ReturnBase):
    """一张收满 10 件的采购单 + 一张可作废的退货单。"""

    def make_return(self, qty=3, reason="表面划伤", **kw):
        order_id, line_id = self.ordered_po(**kw)
        with closing(db.connect()) as conn, conn:
            result = purchase.return_to_supplier(
                conn, line_id, qty, self.warehouse["id"], reason=reason, actor="wh1"
            )
        return order_id, line_id, result["return_id"]

    def void(self, return_id, reason="数量填错了", actor="wh1"):
        with closing(db.connect()) as conn, conn:
            return purchase.void_return(conn, return_id, reason=reason, actor=actor)

    def balance(self):
        with closing(db.connect()) as conn:
            return stock.balance(conn, self.raw["id"], self.warehouse["id"])

    def vouchers(self, source_type):
        with closing(db.connect()) as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM fin_vouchers WHERE source_type = ?", (source_type,))]


# ------------------------------------------------------- 库存、采购行一起回滚

class TestVoidBooks(VoidBase):
    def test_void_puts_the_stock_back_and_rolls_the_line(self):
        """作废 = 这批货没退过：库存回仓、已收回满、已退归零。"""
        order_id, line_id, return_id = self.make_return(qty=3)
        self.assertEqual(self.balance(), 107.0)
        self.assertEqual(self.po_line(order_id, line_id)["received_qty"], 7.0)

        self.void(return_id)

        self.assertEqual(self.balance(), 110.0)
        line = self.po_line(order_id, line_id)
        self.assertEqual(line["received_qty"], 10.0)
        self.assertEqual(line["returned_qty"], 0.0)
        self.assertEqual(line["returnable_qty"], 10.0)

    def test_the_reversal_move_is_linked_to_the_return_not_the_order(self):
        """回库流水要挂在退货单上：一张采购单可能退过好几次，只挂订单就分不清
        作废的是哪一批，作废也没法精确把那条出库找回来。"""
        order_id, _, return_id = self.make_return(qty=3)
        with closing(db.connect()) as conn:
            out = stock.list_moves(conn, kind="out_purchase", limit=-1)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["ref_type"], "purchase_return")
        self.assertEqual(out[0]["ref_id"], return_id)

        self.void(return_id)

        with closing(db.connect()) as conn:
            back = [m for m in stock.list_moves(conn, kind="adjust", limit=-1)
                    if m["ref_type"] == "purchase_return" and m["ref_id"] == return_id]
        self.assertEqual(len(back), 1)
        self.assertEqual(back[0]["qty"], 3.0)  # 入库为正
        self.assertIn("作废", back[0]["note"])

    def test_the_lot_comes_back_to_the_lot_it_left_from(self):
        """按批次退的，回库要回同一个批次，不能变成一堆没批次的散料。"""
        order_id, line_id = self.ordered_po(lot_no="L2401")
        with closing(db.connect()) as conn, conn:
            result = purchase.return_to_supplier(
                conn, line_id, 3, self.warehouse["id"], reason="锈斑",
                actor="wh1", lot_no="L2401")

        with closing(db.connect()) as conn:
            lots = {r["lot_no"]: r["qty"] for r in stock.lot_balances(
                conn, item_id=self.raw["id"], warehouse_id=self.warehouse["id"])}
        self.assertEqual(lots["L2401"], 7.0)

        self.void(result["return_id"])

        with closing(db.connect()) as conn:
            lots = {r["lot_no"]: r["qty"] for r in stock.lot_balances(
                conn, item_id=self.raw["id"], warehouse_id=self.warehouse["id"])}
        self.assertEqual(lots["L2401"], 10.0)


# ------------------------------------------------------------- 应付反向恢复

class TestVoidPayable(VoidBase):
    def test_void_puts_the_payable_back_and_mirrors_the_voucher(self):
        order_id, _, return_id = self.make_return(qty=3)
        payable = self.payable_of(order_id)
        self.assertEqual(payable["amount_cents"], 35000)

        self.void(return_id)

        payable = self.payable_of(order_id)
        self.assertEqual(payable["amount_cents"], 50000)
        self.assertEqual(payable["status"], "open")
        mirror = self.vouchers("payable_return_void")
        self.assertEqual(len(mirror), 1)
        self.assertEqual(mirror[0]["total_debit_cents"], 15000)
        # 冲减时是「借应付 / 贷原材料」，恢复就得反着记，账才对得上。
        with closing(db.connect()) as conn:
            lines = {r["account_code"]: (r["debit_cents"], r["credit_cents"])
                     for r in conn.execute(
                         "SELECT * FROM fin_voucher_lines WHERE voucher_id = ?",
                         (mirror[0]["id"],))}
        self.assertEqual(lines["1403"], (15000, 0))
        self.assertEqual(lines["2202"], (0, 15000))

    def test_a_fully_returned_order_gets_its_payable_back_to_life(self):
        """全退时应付被置成「已作废」，作废退货单得把它重新立起来，
        否则这张采购单在账上永远收不到钱，也开不了新单。"""
        order_id, _, return_id = self.make_return(qty=10)
        payable = self.payable_of(order_id)
        self.assertEqual(payable["status"], "cancelled")
        self.assertEqual(payable["amount_cents"], 0)

        self.void(return_id)

        payable = self.payable_of(order_id)
        self.assertEqual(payable["status"], "open")
        self.assertEqual(payable["amount_cents"], 50000)


# --------------------------------------------------------- 订单状态与待办

class TestVoidOrderStatus(VoidBase):
    def test_void_moves_the_order_back_to_received(self):
        order_id, _, return_id = self.make_return(qty=3)
        self.assertEqual(self.po_status(order_id), "partial")
        self.assertEqual([t["user_role"] for t in self.open_todos(order_id)], ["purchase"])

        result = self.void(return_id)

        self.assertEqual(self.po_status(order_id), "received")
        self.assertEqual(result["order_status"], "received")
        self.assertEqual(self.open_todos(order_id), [])

    def test_only_the_voided_return_is_rolled_back(self):
        order_id, line_id = self.ordered_po()
        with closing(db.connect()) as conn, conn:
            first = purchase.return_to_supplier(conn, line_id, 3, self.warehouse["id"],
                                                actor="wh1")
            purchase.return_to_supplier(conn, line_id, 4, self.warehouse["id"], actor="wh1")
        self.assertEqual(self.po_line(order_id, line_id)["received_qty"], 3.0)

        self.void(first["return_id"])

        line = self.po_line(order_id, line_id)
        self.assertEqual(line["received_qty"], 6.0)   # 只补回那 3 件
        self.assertEqual(line["returned_qty"], 4.0)   # 另一张还在
        self.assertEqual(self.balance(), 106.0)

    def test_voided_line_is_returnable_again(self):
        _, line_id, return_id = self.make_return(qty=10)
        with closing(db.connect()) as conn:
            self.assertEqual(purchase.list_returnable_lines(conn), [])
        self.void(return_id)
        with closing(db.connect()) as conn:
            lines = purchase.list_returnable_lines(conn)
        self.assertEqual([r["po_line_id"] for r in lines], [line_id])
        self.assertEqual(lines[0]["returnable_qty"], 10.0)


# --------------------------------------------------------------- 拒绝的条件

class TestVoidRefusals(VoidBase):
    def test_void_needs_a_reason(self):
        _, _, return_id = self.make_return()
        with closing(db.connect()) as conn:
            with self.assertRaises(ValueError) as caught:
                purchase.void_return(conn, return_id, reason="   ", actor="wh1")
        self.assertIn("原因", str(caught.exception))
        self.assertEqual(self.balance(), 107.0)

    def test_already_void_is_left_alone(self):
        """连点两次不能退两次库存：作废是幂等的。"""
        _, _, return_id = self.make_return(qty=3)
        self.void(return_id)
        self.void(return_id)
        self.assertEqual(self.balance(), 110.0)
        with closing(db.connect()) as conn:
            back = [m for m in stock.list_moves(conn, kind="adjust", limit=-1)
                    if m["ref_type"] == "purchase_return"]
        self.assertEqual(len(back), 1)

    def test_void_refused_when_the_goods_are_already_gone(self):
        """退回去的料在仓库里已经用掉了，就收不回来：账上不能凭空多出 8 件。"""
        _, _, return_id = self.make_return(qty=8)
        with closing(db.connect()) as conn, conn:
            stock.post_move(conn, kind="out_prod", item_id=self.raw["id"],
                            warehouse_id=self.warehouse["id"], qty=100, actor="prod1")
        self.assertEqual(self.balance(), 2.0)
        with closing(db.connect()) as conn, conn:
            with self.assertRaises(ValueError) as caught:
                purchase.void_return(conn, return_id, reason="退错了", actor="wh1")
        message = str(caught.exception)
        self.assertIn("只剩 2", message)
        self.assertIn("8", message)
        self.assertEqual(self.balance(), 2.0)

    def test_void_puts_back_a_batch_that_was_returned_in_full(self):
        """整批退光、结存刚好 0：这批货根本没出门，作废就该原样退回来。

        v2.5 拿「结存够不够」当判据，结果把「收 5 件、退 5 件」的最常见情形
        挡在门外——数量填错修不回来，只能去盘点调整。判据应该是「退货之后
        仓库有没有再动过这批料」。
        """
        with closing(db.connect()) as conn, conn:
            fresh = mdm.create_item(conn, "RM-NEW", "新料", kind="raw",
                                    cost_cents=100, actor="tester")
            po = purchase.create_order(conn, self.supplier["id"],
                                       order_date=self.today, actor="buy1")
            line = purchase.add_line(conn, po["id"], fresh["id"], qty=5,
                                     price_cents=800, actor="buy1")
            purchase.transition(conn, po["id"], "ordered", actor="buy1")
            purchase.receive(conn, line["id"], 5, self.warehouse["id"], actor="wh1")
            made = purchase.return_to_supplier(conn, line["id"], 5, self.warehouse["id"],
                                               reason="退错了", actor="wh1")
        with closing(db.connect()) as conn:
            self.assertEqual(stock.balance(conn, fresh["id"], self.warehouse["id"]), 0.0)

        with closing(db.connect()) as conn, conn:
            purchase.void_return(conn, made["return_id"], "数量填错", actor="wh1")
        with closing(db.connect()) as conn:
            self.assertEqual(stock.balance(conn, fresh["id"], self.warehouse["id"]), 5.0)
            self.assertEqual(
                conn.execute("SELECT received_qty FROM purchase_lines WHERE id = ?",
                             (line["id"],)).fetchone()[0], 5.0)

    def test_void_refused_after_the_purchase_order_is_cancelled(self):
        """全退完订单回「已下单」，采购顺手取消了；这时候再把退货作废，
        等于往一张取消了的单子上塞回 10 件货。"""
        order_id, _, return_id = self.make_return(qty=10)
        with closing(db.connect()) as conn, conn:
            purchase.transition(conn, order_id, "cancelled", actor="buy1")
        with closing(db.connect()) as conn, conn:
            with self.assertRaises(ValueError) as caught:
                purchase.void_return(conn, return_id, reason="退错了", actor="wh1")
        self.assertIn("取消", str(caught.exception))
        self.assertEqual(self.balance(), 100.0)

    def test_unknown_return_is_reported(self):
        with closing(db.connect()) as conn, conn:
            with self.assertRaises(ValueError):
                purchase.void_return(conn, 9999, reason="退错了", actor="wh1")


# ----------------------------------------------------- 单据、案件、页面上的痕

class TestVoidTrace(VoidBase):
    def test_the_return_is_marked_void_not_deleted(self):
        order_id, _, return_id = self.make_return(qty=3)
        result = self.void(return_id, reason="退错行了")
        self.assertEqual(result["status"], "void")
        self.assertEqual(result["void_reason"], "退错行了")
        self.assertEqual(result["voided_by"], "wh1")

        with closing(db.connect()) as conn:
            listed = purchase.list_returns(conn, order_id=order_id)
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["status"], "void")
        self.assertEqual(listed[0]["void_reason"], "退错行了")

    def test_void_does_not_close_the_quality_case(self):
        """案件记的是「这批料不合格」这个事实，退货单只是处置动作之一。
        退错了作废重开，事实不变，案子继续走——顺手把案子关了才是灾难。"""
        order_id, line_id = self.ordered_po()
        with closing(db.connect()) as conn, conn:
            result = purchase.return_to_supplier(
                conn, line_id, 3, self.warehouse["id"], reason="混料",
                actor="wh1", open_case=True)
        case_id = result["case_id"]

        self.void(result["return_id"])

        with closing(db.connect()) as conn:
            case = dict(conn.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone())
            notes = [r["note"] for r in conn.execute(
                "SELECT note FROM case_events WHERE case_id = ? ORDER BY id", (case_id,))]
        self.assertEqual(case["status"], "open")
        self.assertTrue(any("作废" in n for n in notes), notes)

    def test_print_sheet_says_void(self):
        _, _, return_id = self.make_return(qty=3)
        self.void(return_id)
        code, _, body = self.request(f"/print/purchase_return/{return_id}",
                                     cookie=self.session("wh1"))
        self.assertEqual(code, 200)
        self.assertIn("已作废", body)

    def test_purchase_page_offers_the_void_form_and_marks_voided_rows(self):
        _, _, return_id = self.make_return(qty=3)
        _, _, before = self.request("/purchase", cookie=self.session("wh1"))
        self.assertIn('value="void_purchase_return"', before)
        self.void(return_id)
        _, _, after = self.request("/purchase", cookie=self.session("wh1"))
        self.assertIn("已作废", after)
        self.assertIn("数量填错了", after)  # 作废原因留在单子上

    def test_warehouse_can_void_but_quality_cannot(self):
        """退货是仓库/采购办的活，作废是它的反向动作，同一批人；质检只判合不合格。"""
        _, _, return_id = self.make_return(qty=3)
        fields = {"action": "void_purchase_return", "return_id": str(return_id),
                  "reason": "退错了"}
        code, _, _ = self.request("/purchase", fields=fields, cookie=self.session("qa1"))
        self.assertEqual(code, 403)
        code, _, _ = self.request("/purchase", fields=fields, cookie=self.session("wh1"))
        self.assertEqual(code, 303)
        with closing(db.connect()) as conn:
            self.assertEqual(purchase.get_return(conn, return_id)["status"], "void")
