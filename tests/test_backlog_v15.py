"""三段链走查的 3 条 P1 + 6 条 P2：待办自净、责任人闭环、金额说元、成本有入口、采购能取消、领料看 BOM、设备归生产。

对应 `reports/WALKTHROUGH-三段链走查-20261128.md`：
- P1 待办不自净：案件走完 8 环留下 8 条 open，采购收满不关「跟进余量」。
- P1 待办指向 403：环 4 是仓库的活，仓库打不开 /cases/<id>。
- P1 待办发给不存在的角色：环 7 owner=finance、planner，accounts.ROLES 里没有。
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

import accounts  # noqa: E402
import app  # noqa: E402
import db  # noqa: E402
import equipment  # noqa: E402
import finance  # noqa: E402
import mdm  # noqa: E402
import mes  # noqa: E402
import purchase  # noqa: E402
import quality  # noqa: E402
import sales  # noqa: E402
import stock  # noqa: E402
import workflow  # noqa: E402


class TodoBase(HttpBase):
    def open_todos(self, ref_type, ref_id=None):
        with closing(db.connect()) as conn:
            sql = ("SELECT * FROM todos WHERE deleted_at IS NULL AND status = 'open' "
                   "AND ref_type = ?")
            params = [ref_type]
            if ref_id is not None:
                sql += " AND ref_id = ?"
                params.append(ref_id)
            return [dict(row) for row in conn.execute(sql, params)]

    def all_open_roles(self):
        with closing(db.connect()) as conn:
            return {row[0] for row in conn.execute(
                "SELECT DISTINCT user_role FROM todos WHERE deleted_at IS NULL AND status = 'open'")}


# ------------------------------------------------- P1-1 待办会自己收尾

class TestTodoSelfClean(TodoBase):
    def test_each_ring_leaves_exactly_one_open_todo(self):
        """推进到第 N 环，案件下只该有第 N 环这一条待办。"""
        with closing(db.connect()) as conn, conn:
            case = quality.create_case(conn, "环环推进")
            for _ in range(3):
                quality.advance_case(conn, case["id"], note="做完", actor="qa1")
        open_now = self.open_todos("case", case["id"])
        self.assertEqual(len(open_now), 1, [t["title"] for t in open_now])
        self.assertIn("[环4:", open_now[0]["title"])

    def test_closed_case_has_no_open_todo(self):
        with closing(db.connect()) as conn, conn:
            case = quality.create_case(conn, "走到关闭")
            for _ in range(8):
                quality.advance_case(conn, case["id"], note="推进", actor="qa1")
            self.assertEqual(
                conn.execute("SELECT status FROM cases WHERE id = ?", (case["id"],)).fetchone()[0],
                "closed")
        self.assertEqual(self.open_todos("case", case["id"]), [])

    def test_purchase_receipt_closes_follow_up_todo(self):
        """收满转 received 时，「跟进采购余量」这条必须自己关掉。"""
        with closing(db.connect()) as conn, conn:
            po = self.purchase_order
            purchase.transition(conn, po["id"], "ordered", actor="t")
            line = purchase.get_order(conn, po["id"])["lines"][0]
            purchase.receive(conn, line["id"], 0.4, self.warehouse["id"], actor="wh1")
            self.assertEqual(len(self.open_todos("purchase_order", po["id"])), 1,
                             "部分到货要留一条跟进待办")
            purchase.receive(conn, line["id"], 0.6, self.warehouse["id"], actor="wh1")
        self.assertEqual(self.open_todos("purchase_order", po["id"]), [],
                         "全到货后不该还挂着跟进")

    def test_cancelled_purchase_closes_receipt_todo(self):
        with closing(db.connect()) as conn, conn:
            po = self.purchase_order
            purchase.transition(conn, po["id"], "ordered", actor="buy1")
            self.assertEqual(len(self.open_todos("purchase_order", po["id"])), 1)
            purchase.transition(conn, po["id"], "cancelled", actor="buy1")
        self.assertEqual(self.open_todos("purchase_order", po["id"]), [])

    def test_production_receipt_closes_work_order_todos(self):
        """完工入库后，「完工待入库」「完工确认」都该收掉。"""
        with closing(db.connect()) as conn, conn:
            order = mes.create_work_order(conn, self.finished["id"], qty=3, actor="t")
            mes.release_work_order(conn, order["id"], actor="t")
            mes.transition(conn, order["id"], "in_progress", actor="t")
            mes.report(conn, order["id"], qty=3, hours=1, actor="t")
            self.assertTrue(self.open_todos("work_order", order["id"]), "完工该派活")
            stock.receive_from_workorder(conn, order["id"], self.warehouse["id"], 3,
                                         actor="wh1")
        self.assertEqual(self.open_todos("work_order", order["id"]), [])

    def test_shipped_order_closes_stock_todo(self):
        """发货过账后，「备货发货」这条要收掉。"""
        with closing(db.connect()) as conn, conn:
            order = sales.create_order(conn, self.customer["id"],
                                       order_date=self.today, due_date=self.today, actor="t")
            sales.add_line(conn, order["id"], self.finished["id"], qty=1,
                           price_cents=100, actor="t")
            sales.transition(conn, order["id"], "confirmed", actor="t")
            sales.transition(conn, order["id"], "planned", actor="t")
            dn = sales.create_delivery(conn, order["id"], actor="t")
            sales.add_delivery_line(conn, dn["id"], self.finished["id"], qty=1, actor="t")
            sales.post_delivery(conn, dn["id"], warehouse_id=self.warehouse["id"], actor="wh1")
        self.assertEqual(self.open_todos("sales_order", order["id"]), [])

    def test_closed_repair_closes_its_todo(self):
        with closing(db.connect()) as conn, conn:
            eq = equipment.create_equipment(conn, "EQ-9", "测试机", actor="t")
            repair = equipment.create_repair(conn, eq["id"], "异响", actor="t")
            equipment.start_repair(conn, repair["id"], actor="t")
            equipment.close_repair(conn, repair["id"], actor="t")
        self.assertEqual(self.open_todos("repair", repair["id"]), [])


# ------------------------------------------------- P1-2 责任人能进、能被拦

class TestRingOwnership(TodoBase):
    def test_every_ring_owner_is_a_real_role(self):
        for ring, owner in quality.RING_OWNERS.items():
            with self.subTest(ring=ring):
                self.assertIn(owner, accounts.ROLES)

    def test_no_todo_is_addressed_to_a_ghost_role(self):
        """跑一遍最常出待办的三条链，库里不许出现 ROLES 之外的 user_role。"""
        with closing(db.connect()) as conn, conn:
            order = mes.create_work_order(conn, self.finished["id"], qty=1, actor="t")
            mes.release_work_order(conn, order["id"], actor="t")
            mes.transition(conn, order["id"], "in_progress", actor="t")
            mes.report(conn, order["id"], qty=1, hours=1, actor="t")
            quality.create_inspection(conn, "fqc", self.finished["id"], 1, "fail", actor="t")
            po = purchase.create_order(conn, self.supplier["id"], actor="t")
            purchase.add_line(conn, po["id"], self.raw["id"], qty=1, price_cents=100, actor="t")
            purchase.transition(conn, po["id"], "ordered", actor="t")
        ghost = self.all_open_roles() - set(accounts.ROLES)
        self.assertEqual(ghost, set())

    def test_unknown_role_is_rejected_at_write_time(self):
        with closing(db.connect()) as conn, conn:
            with self.assertRaises(ValueError):
                workflow.create_todo(conn, "finance", "不该建出来")

    def test_ring_four_owner_can_open_the_case(self):
        """环 4 是仓库的活：仓库既要点得开，也要推得动。"""
        with closing(db.connect()) as conn, conn:
            case = quality.create_case(conn, "仓库要返工")
            for _ in range(3):
                quality.advance_case(conn, case["id"], note="推进", actor="qa1")
            self.assertEqual(
                conn.execute("SELECT owner FROM cases WHERE id = ?", (case["id"],)).fetchone()[0],
                "warehouse")
        cookie = self.session("wh1")
        code, _, html = self.request(f'/cases/{case["id"]}', cookie=cookie)
        self.assertEqual(code, 200, "责任人的待办点进来必须能开")
        self.assertIn('value="advance_case"', html)
        code, _, _ = self.request(f'/cases/{case["id"]}',
                                  fields={"action": "advance_case", "note": "返工完成"},
                                  cookie=cookie)
        self.assertEqual(code, 303)
        with closing(db.connect()) as conn:
            self.assertEqual(
                conn.execute("SELECT ring FROM cases WHERE id = ?", (case["id"],)).fetchone()[0],
                5)

    def test_non_owner_cannot_advance(self):
        """销售能看案件（要跟客户交代），但这一环不归他推。"""
        with closing(db.connect()) as conn, conn:
            case = quality.create_case(conn, "不该销售推")
        code, _, _ = self.request(f'/cases/{case["id"]}',
                                  fields={"action": "advance_case"},
                                  cookie=self.session("sales1"))
        self.assertEqual(code, 403)
        with closing(db.connect()) as conn:
            self.assertEqual(
                conn.execute("SELECT ring FROM cases WHERE id = ?", (case["id"],)).fetchone()[0], 1)


# ------------------------------------------------- P2 金额说元、成本有入口

class TestMoneyAndCost(TodoBase):
    def test_overpay_message_speaks_yuan(self):
        with closing(db.connect()) as conn, conn:
            line = finance.accrue_payable(
                conn, 1, 98000, "PO-1", self.supplier["id"], actor="t")
            payable = conn.execute(
                "SELECT id FROM fin_payables WHERE source_type = 'purchase_order'"
            ).fetchone()[0]
        code, _, html = self.request("/payables", fields={
            "action": "settle_payable", "payable_id": str(payable),
            "amount_yuan": "1000", "method": "bank",
        }, cookie=self.session("mgr1"))
        self.assertEqual(code, 400)
        self.assertIn("元", html)
        self.assertNotIn("98000 分", html)

    def test_ring_seven_asks_for_cost(self):
        with closing(db.connect()) as conn, conn:
            case = quality.create_case(conn, "要算成本")
            for _ in range(6):
                quality.advance_case(conn, case["id"], note="推进", actor="qa1")
        # 环 7 归财务（系统里就是管理层），质检打开只能看进度，表单该在管理层那一侧
        _, _, html = self.request(f'/cases/{case["id"]}', cookie=self.session("mgr1"))
        self.assertIn('name="cost_yuan"', html)

    def test_cost_filled_at_ring_seven_is_stored(self):
        with closing(db.connect()) as conn, conn:
            case = quality.create_case(conn, "要算成本")
            for _ in range(6):
                quality.advance_case(conn, case["id"], note="推进", actor="qa1")
        code, _, _ = self.request(f'/cases/{case["id"]}', fields={
            "action": "advance_case", "note": "返工 3 件 + 废料",
            "cost_yuan": "1200.50",
        }, cookie=self.session("mgr1"))
        self.assertEqual(code, 303)
        with closing(db.connect()) as conn:
            cost = conn.execute("SELECT cost_cents FROM cases WHERE id = ?",
                                (case["id"],)).fetchone()[0]
        self.assertEqual(cost, 120050)


# ------------------------------------------------- P2 采购能取消

class TestPurchaseCancel(TodoBase):
    def test_draft_has_cancel_and_it_works(self):
        with closing(db.connect()) as conn, conn:
            po = purchase.create_order(conn, self.supplier["id"], actor="buy1")
        cookie = self.session("buy1")
        _, _, html = self.request("/purchase", cookie=cookie)
        self.assertIn('value="cancel_purchase"', html)
        code, _, _ = self.request("/purchase", fields={
            "action": "cancel_purchase", "order_id": str(po["id"]),
        }, cookie=cookie)
        self.assertEqual(code, 303)
        with closing(db.connect()) as conn:
            self.assertEqual(conn.execute(
                "SELECT status FROM purchase_orders WHERE id = ?", (po["id"],)).fetchone()[0],
                "cancelled")

    def test_ordered_can_be_cancelled_before_any_receipt(self):
        with closing(db.connect()) as conn, conn:
            po = self.purchase_order
            purchase.transition(conn, po["id"], "ordered", actor="buy1")
        code, _, _ = self.request("/purchase", fields={
            "action": "cancel_purchase", "order_id": str(po["id"]),
        }, cookie=self.session("buy1"))
        self.assertEqual(code, 303)

    def test_partially_received_cannot_be_cancelled(self):
        """收了一半要退货，不是撤销——先把已收的处理掉。"""
        with closing(db.connect()) as conn, conn:
            po = self.purchase_order
            purchase.transition(conn, po["id"], "ordered", actor="buy1")
            line = purchase.get_order(conn, po["id"])["lines"][0]
            purchase.receive(conn, line["id"], 0.5, self.warehouse["id"], actor="wh1")
        code, _, html = self.request("/purchase", fields={
            "action": "cancel_purchase", "order_id": str(po["id"]),
        }, cookie=self.session("buy1"))
        self.assertEqual(code, 400)
        self.assertIn("已收", html)


# ------------------------------------------------- P2 领料看 BOM 应领量

class TestIssueAgainstBom(TodoBase):
    def make_bom(self, qty_per=2.0):
        with closing(db.connect()) as conn, conn:
            bom = mdm.create_bom(conn, self.finished["id"], version="v1", actor="t")
            mdm.add_bom_line(conn, bom["id"], self.raw["id"], qty_per=qty_per, actor="t")
            order = mes.create_work_order(conn, self.finished["id"], qty=10, actor="t")
            mes.release_work_order(conn, order["id"], actor="t")
        return order

    def test_over_issue_is_rejected_with_numbers(self):
        order = self.make_bom()  # 应领 20，库存 100
        code, _, html = self.request("/stock", fields={
            "action": "issue_to_workorder", "wo_id": str(order["id"]),
            "item_id": str(self.raw["id"]), "warehouse_id": str(self.warehouse["id"]),
            "qty": "21",
        }, cookie=self.session("wh1"))
        self.assertEqual(code, 400)
        self.assertIn("20", html)
        self.assertIn("BOM", html)
        with closing(db.connect()) as conn:
            issued = conn.execute(
                "SELECT COUNT(*) FROM stock_moves WHERE ref_type = 'work_order' AND ref_id = ?",
                (order["id"],)).fetchone()[0]
        self.assertEqual(issued, 0, "拦下就不能落流水")

    def test_within_bom_passes(self):
        order = self.make_bom()
        code, _, _ = self.request("/stock", fields={
            "action": "issue_to_workorder", "wo_id": str(order["id"]),
            "item_id": str(self.raw["id"]), "warehouse_id": str(self.warehouse["id"]),
            "qty": "20",
        }, cookie=self.session("wh1"))
        self.assertEqual(code, 303)

    def test_second_issue_counts_what_is_already_out(self):
        order = self.make_bom()
        cookie = self.session("wh1")
        payload = {"action": "issue_to_workorder", "wo_id": str(order["id"]),
                   "item_id": str(self.raw["id"]), "warehouse_id": str(self.warehouse["id"])}
        self.assertEqual(self.request("/stock", fields=dict(payload, qty="12"),
                                      cookie=cookie)[0], 303)
        code, _, html = self.request("/stock", fields=dict(payload, qty="9"), cookie=cookie)
        self.assertEqual(code, 400, "12 + 9 = 21，超过应领 20")
        self.assertIn("8", html, "文案要告诉他还剩多少能领")

    def test_item_not_in_bom_is_rejected(self):
        order = self.make_bom()
        with closing(db.connect()) as conn, conn:
            other = mdm.create_item(conn, "RM-X", "别的料", kind="raw", actor="t")
        code, _, html = self.request("/stock", fields={
            "action": "issue_to_workorder", "wo_id": str(order["id"]),
            "item_id": str(other["id"]), "warehouse_id": str(self.warehouse["id"]),
            "qty": "1",
        }, cookie=self.session("wh1"))
        self.assertEqual(code, 400)
        self.assertIn("BOM", html)

    def test_no_bom_means_no_limit(self):
        """没建 BOM 的工厂不能被这条校验卡死。"""
        with closing(db.connect()) as conn, conn:
            order = mes.create_work_order(conn, self.finished["id"], qty=1, actor="t")
            mes.release_work_order(conn, order["id"], actor="t")
        code, _, _ = self.request("/stock", fields={
            "action": "issue_to_workorder", "wo_id": str(order["id"]),
            "item_id": str(self.raw["id"]), "warehouse_id": str(self.warehouse["id"]),
            "qty": "50",
        }, cookie=self.session("wh1"))
        self.assertEqual(code, 303)


# ------------------------------------------------- P2 设备归生产、点检异常自动报修

class TestEquipmentHandover(TodoBase):
    def test_production_can_record_check(self):
        with closing(db.connect()) as conn, conn:
            eq = equipment.create_equipment(conn, "EQ-A", "车床", actor="admin1")
        cookie = self.session("prod1")
        _, _, html = self.request("/equipment", cookie=cookie)
        self.assertIn('value="create_check"', html)
        code, _, _ = self.request("/equipment", fields={
            "action": "create_check", "equipment_id": str(eq["id"]),
            "check_date": self.today, "result": "ok", "note": "",
        }, cookie=cookie)
        self.assertEqual(code, 303)

    def test_ng_check_opens_repair_and_parks_equipment(self):
        with closing(db.connect()) as conn, conn:
            eq = equipment.create_equipment(conn, "EQ-B", "磨床", actor="admin1")
        code, _, _ = self.request("/equipment", fields={
            "action": "create_check", "equipment_id": str(eq["id"]),
            "check_date": self.today, "result": "ng", "note": "主轴异响",
        }, cookie=self.session("prod1"))
        self.assertEqual(code, 303)
        with closing(db.connect()) as conn:
            repairs = [dict(row) for row in conn.execute(
                "SELECT * FROM repairs WHERE equipment_id = ? AND deleted_at IS NULL",
                (eq["id"],))]
            status = conn.execute("SELECT status FROM equipments WHERE id = ?",
                                  (eq["id"],)).fetchone()[0]
        self.assertEqual(len(repairs), 1, "点检不合格该直接开维修单，不该只留一条待办")
        self.assertEqual(repairs[0]["status"], "open")
        self.assertEqual(status, "maintenance")
        self.assertEqual(len(self.open_todos("repair", repairs[0]["id"])), 1,
                         "只留一条维修待办，别和点检待办叠成两条")

    def test_closing_repair_puts_equipment_back(self):
        with closing(db.connect()) as conn, conn:
            eq = equipment.create_equipment(conn, "EQ-C", "钻床", actor="admin1")
            repair = equipment.create_repair(conn, eq["id"], "漏油", actor="prod1")
        cookie = self.session("prod1")
        self.assertEqual(self.request("/equipment", fields={
            "action": "start_repair", "repair_id": str(repair["id"])}, cookie=cookie)[0], 303)
        self.assertEqual(self.request("/equipment", fields={
            "action": "close_repair", "repair_id": str(repair["id"])}, cookie=cookie)[0], 303)
        with closing(db.connect()) as conn:
            self.assertEqual(conn.execute("SELECT status FROM equipments WHERE id = ?",
                                          (eq["id"],)).fetchone()[0], "in_use")
