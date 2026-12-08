"""改工单数量（v2.4）：计划多填一个零，不用取消重开。

v1.8 起应领量 = 单件用量 × 工单数量。数量填错等于整批料备错，而以前的唯一
出口是取消重开——已领的料要一张张退、已报的工要一条条补，现场干脆不改，
账面数量与车间实际长期对不上。

这一版给在制工单一个改数量的出口，规则只有三条：
- 只改这张工单，不动生产计划（计划是对客户的承诺，工单是这批量做多少）；
- 降数量会连带降领料上限：任何一项料已经领超的直接拒绝，并说清差多少；
  已报完工的、发外在外的，数量不能砍到它们以下（东西已经做出来了）；
- 每次改动写一条履历，并给仓库派一条「新上限」待办，同一张单只留最新一条。
"""

from __future__ import annotations

import sys
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for candidate in (ROOT, Path(__file__).resolve().parent):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

from test_wo_bom_lock import BomLockBase  # noqa: E402

import db  # noqa: E402
import mes  # noqa: E402
import plan  # noqa: E402
import routing  # noqa: E402
import stock  # noqa: E402
import workflow  # noqa: E402


class QtyBase(BomLockBase):
    def adjust(self, wo_id, qty, reason="计划填错了一个零", actor="prod1"):
        with closing(db.connect()) as conn, conn:
            return mes.adjust_wo_qty(conn, wo_id, qty, reason=reason, actor=actor)

    def issue(self, wo_id, qty, item_id=None):
        with closing(db.connect()) as conn, conn:
            return stock.issue_to_workorder(
                conn, wo_id, item_id or self.raw["id"], self.warehouse["id"], qty,
                actor="wh1",
            )

    def qty_of(self, wo_id):
        with closing(db.connect()) as conn:
            return db.round_qty(
                conn.execute("SELECT qty FROM work_orders WHERE id = ?", (wo_id,))
                .fetchone()[0]
            )

    def status_of(self, wo_id):
        with closing(db.connect()) as conn:
            return conn.execute(
                "SELECT status FROM work_orders WHERE id = ?", (wo_id,)
            ).fetchone()[0]

    def qty_changes(self, wo_id):
        with closing(db.connect()) as conn:
            return conn.execute(
                "SELECT * FROM work_order_qty_changes WHERE wo_id = ? ORDER BY id",
                (wo_id,),
            ).fetchall()

    def qty_todos(self, wo_id):
        """仓库名下这条「数量变更」待办（基座里还有完工待入库之类的同类待办）。"""
        with closing(db.connect()) as conn:
            return [todo for todo in workflow.list_todos(conn, role="warehouse")
                    if todo["ref_type"] == "work_order"
                    and todo["ref_id"] == wo_id
                    and todo["ref_key"] == "qty"]


# ------------------------------------------------------------ 数量改了，上限跟着改

class TestAllowanceFollowsQty(QtyBase):
    def test_decrease_moves_the_allowance_down(self):
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])  # 10 件 → 应领 20
        wo_id = self.make_wo(10)
        self.assertEqual(self.allowance(wo_id, self.raw["id"]), 20.0)
        self.adjust(wo_id, 5)
        self.assertEqual(self.qty_of(wo_id), 5.0)
        self.assertEqual(self.allowance(wo_id, self.raw["id"]), 10.0)

    def test_increase_moves_the_allowance_up(self):
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.1)])
        wo_id = self.make_wo(10)  # 2 × 1.1 × 10 = 22
        self.adjust(wo_id, 12)
        self.assertEqual(self.allowance(wo_id, self.raw["id"]), 26.4)  # 2 × 1.1 × 12

    def test_draft_order_can_be_fixed_before_it_is_released(self):
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])
        with closing(db.connect()) as conn, conn:
            wo = mes.create_work_order(conn, self.finished["id"], qty=100, actor="prod1")
        self.adjust(wo["id"], 10, reason="建单时多打了一个零")
        self.assertEqual(self.qty_of(wo["id"]), 10.0)
        self.assertEqual(self.allowance(wo["id"], self.raw["id"]), 20.0)

    def test_plan_is_not_touched(self):
        """计划是给客户的承诺，改工单不该把上游单据一起改掉。"""
        with closing(db.connect()) as conn, conn:
            made = plan.create_plan(conn, self.finished["id"], qty=100, actor="prod1")
            wo = mes.create_from_plan(conn, made["id"], actor="prod1")
            mes.release_work_order(conn, wo["id"], actor="prod1")
        self.adjust(wo["id"], 80)
        with closing(db.connect()) as conn:
            self.assertEqual(
                conn.execute("SELECT qty FROM prod_plans WHERE id = ?",
                             (made["id"],)).fetchone()[0], 100.0)
        self.assertEqual(self.qty_of(wo["id"]), 80.0)


# ------------------------------------------------------------ 改不了的情况

class TestGuards(QtyBase):
    def test_completed_order_is_refused_in_plain_chinese(self):
        wo_id = self.make_wo(10)
        with closing(db.connect()) as conn, conn:
            mes.report(conn, wo_id, qty=10, hours=8, actor="prod1")
        self.assertEqual(self.status_of(wo_id), "completed")
        with self.assertRaises(ValueError) as caught:
            self.adjust(wo_id, 8)
        self.assertIn("completed", str(caught.exception))
        self.assertIn("重开一张", str(caught.exception))

    def test_cancelled_order_is_refused(self):
        wo_id = self.make_wo(10)
        with closing(db.connect()) as conn, conn:
            mes.transition(conn, wo_id, "cancelled", actor="prod1")
        with self.assertRaises(ValueError):
            self.adjust(wo_id, 8)

    def test_zero_and_negative_are_refused(self):
        wo_id = self.make_wo(10)
        for bad in (0, -5):
            with self.assertRaises(ValueError):
                self.adjust(wo_id, bad)

    def test_same_quantity_is_refused(self):
        wo_id = self.make_wo(10)
        with self.assertRaises(ValueError) as caught:
            self.adjust(wo_id, 10)
        self.assertIn("没有改动", str(caught.exception))

    def test_cannot_go_below_reported_quantity(self):
        wo_id = self.make_wo(10)
        with closing(db.connect()) as conn, conn:
            mes.report(conn, wo_id, qty=6, hours=4, actor="prod1")
        with self.assertRaises(ValueError) as caught:
            self.adjust(wo_id, 5)
        self.assertIn("已经报完工 6", str(caught.exception))
        self.assertEqual(self.qty_of(wo_id), 10.0)

    def test_issued_material_above_new_allowance_is_refused(self):
        """料在车间：降需求只能先退料，账上不能出现「领超」。"""
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])  # 10 件 → 应领 20
        wo_id = self.make_wo(10)
        self.issue(wo_id, 15)
        with self.assertRaises(ValueError) as caught:
            self.adjust(wo_id, 5)  # 5 件 → 应领 10 < 已领 15
        text = str(caught.exception)
        self.assertIn("RM-1 已领 15", text)
        self.assertIn("应领只有 10", text)
        self.assertIn("先把多领的 5 退回来再降", text)
        self.assertEqual(self.qty_of(wo_id), 10.0)

    def test_reduction_within_issued_quantity_is_allowed(self):
        """没超就不用退：已领 15，降到 8 件应领 16 仍够。"""
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])
        wo_id = self.make_wo(10)
        self.issue(wo_id, 15)
        self.adjust(wo_id, 8)
        self.assertEqual(self.qty_of(wo_id), 8.0)

    def test_several_short_lines_name_the_first_and_count_the_rest(self):
        bolt = self.new_item("RM-9")
        with closing(db.connect()) as conn, conn:
            stock.post_move(conn, kind="in_purchase", item_id=bolt["id"],
                            warehouse_id=self.warehouse["id"], qty=50, actor="wh1")
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0), (bolt["id"], 1.0, 0.0)])
        wo_id = self.make_wo(10)  # 应领 RM-1 20 / RM-9 10
        self.issue(wo_id, 15, self.raw["id"])
        self.issue(wo_id, 8, bolt["id"])
        with self.assertRaises(ValueError) as caught:
            self.adjust(wo_id, 5)  # 应领 10 / 5，两项都不够
        text = str(caught.exception)
        self.assertIn("RM-1", text)
        self.assertIn("另有 1 项同样超领", text)

    def test_outsource_pieces_in_the_suppliers_hands_block_the_cut(self):
        """发外在外的件已经做出来了，数量不能砍到这批以下。"""
        with closing(db.connect()) as conn, conn:
            routing.upsert_routing(conn, self.finished["id"], "v1", actor="tester")
            routing.add_step(conn, self.finished["id"], "电镀", "outsource",
                             supplier_id=self.supplier["id"], actor="tester")
        wo_id = self.make_wo(10)
        with closing(db.connect()) as conn:
            op = conn.execute(
                "SELECT id FROM wo_operations WHERE wo_id = ?", (wo_id,)
            ).fetchone()
        with closing(db.connect()) as conn, conn:
            mes.send_outsource(conn, wo_id, op["id"], 10, actor="prod1")
        with self.assertRaises(ValueError) as caught:
            self.adjust(wo_id, 8)
        self.assertIn("电镀", str(caught.exception))
        self.assertIn("供应商手上", str(caught.exception))
        self.assertEqual(self.qty_of(wo_id), 10.0)

    def test_failed_change_leaves_nothing_behind(self):
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])
        wo_id = self.make_wo(10)
        self.issue(wo_id, 15)
        with self.assertRaises(ValueError):
            self.adjust(wo_id, 5)
        self.assertEqual(len(self.qty_changes(wo_id)), 0)
        self.assertEqual(len(self.qty_todos(wo_id)), 0)
        self.assertEqual(self.qty_of(wo_id), 10.0)


# ------------------------------------------------------------ 留痕与通知

class TestTrace(QtyBase):
    def test_change_is_logged_with_reason_and_actor(self):
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])
        wo_id = self.make_wo(10)
        self.adjust(wo_id, 12, reason="客户加单", actor="prod1")
        rows = self.qty_changes(wo_id)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["old_qty"], 10.0)
        self.assertEqual(rows[0]["new_qty"], 12.0)
        self.assertEqual(rows[0]["reason"], "客户加单")
        self.assertEqual(rows[0]["actor"], "prod1")

    def test_audit_records_before_and_after(self):
        wo_id = self.make_wo(10)
        self.adjust(wo_id, 12)
        with closing(db.connect()) as conn:
            row = conn.execute(
                "SELECT before_json, after_json FROM audit_logs "
                "WHERE entity = 'work_order' AND entity_id = ? AND action = 'adjust_qty'",
                (wo_id,),
            ).fetchone()
        self.assertIsNotNone(row)
        self.assertIn("10", row["before_json"])
        self.assertIn("12", row["after_json"])

    def test_warehouse_is_told_the_new_ceiling(self):
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])
        wo_id = self.make_wo(10)
        self.adjust(wo_id, 12)
        todos = self.qty_todos(wo_id)
        self.assertEqual(len(todos), 1)
        title = todos[0]["title"]
        self.assertIn("数量 10→12", title)
        self.assertIn("用料应领合计 20→24", title)
        # 还没领过料：不用谈补领，直接按新数量备料
        self.assertIn("按新数量备料", title)

    def test_decrease_notice_says_how_much_is_left(self):
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])
        wo_id = self.make_wo(10)
        self.issue(wo_id, 8)
        self.adjust(wo_id, 8)  # 应领 16，已领 8
        title = self.qty_todos(wo_id)[0]["title"]
        self.assertIn("数量 10→8", title)
        self.assertIn("已领 8", title)
        self.assertIn("还可领 8", title)

    def test_full_issue_is_reported_as_such(self):
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])
        wo_id = self.make_wo(10)
        self.issue(wo_id, 20)
        self.adjust(wo_id, 15)  # 应领 30 > 已领 20 → 加量要补领 10
        self.assertIn("还需补领 10", self.qty_todos(wo_id)[0]["title"])
        self.adjust(wo_id, 10)  # 应领 20 = 已领 20 → 已领满
        self.assertIn("已领满", self.qty_todos(wo_id)[0]["title"])

    def test_repeated_changes_keep_a_single_open_todo(self):
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])
        wo_id = self.make_wo(10)
        self.adjust(wo_id, 12)
        self.adjust(wo_id, 11)
        todos = self.qty_todos(wo_id)
        self.assertEqual(len(todos), 1)
        self.assertIn("数量 12→11", todos[0]["title"])

    def test_warehouse_actor_is_not_told_about_their_own_change(self):
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])
        wo_id = self.make_wo(10)
        change = self.adjust(wo_id, 12, actor="wh1")
        self.assertEqual(change["notified_role"], "")
        self.assertEqual(len(self.qty_todos(wo_id)), 0)

    def test_no_bom_means_nothing_to_tell_the_warehouse(self):
        wo_id = self.make_wo(10)
        change = self.adjust(wo_id, 12)
        self.assertEqual(change["notified_role"], "")
        self.assertEqual(len(self.qty_todos(wo_id)), 0)
        self.assertEqual(self.qty_of(wo_id), 12.0)


# ------------------------------------------------------------ 页面

class TestPage(QtyBase):
    def test_form_is_shown_for_a_running_order(self):
        wo_id = self.make_wo(10)
        code, _, body = self.request("/mes", cookie=self.session("prod1"))
        self.assertEqual(code, 200)
        self.assertIn("工单数量", body)
        self.assertIn("改数量（不动生产计划）", body)
        self.assertIn(f'value="{wo_id}"', body)

    def test_form_is_hidden_once_the_order_is_completed(self):
        wo_id = self.make_wo(10)
        with closing(db.connect()) as conn, conn:
            mes.report(conn, wo_id, qty=10, hours=8, actor="prod1")
        code, _, body = self.request("/mes", cookie=self.session("prod1"))
        self.assertEqual(code, 200)
        self.assertNotIn("改数量（不动生产计划）", body)

    def test_post_changes_the_quantity(self):
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])
        wo_id = self.make_wo(10)
        code, _, _ = self.request("/mes", fields={
            "action": "adjust_wo_qty", "wo_id": str(wo_id),
            "qty": "6", "reason": "客户减半",
        }, cookie=self.session("prod1"))
        self.assertEqual(code, 303)
        self.assertEqual(self.qty_of(wo_id), 6.0)

    def test_sales_cannot_change_the_quantity(self):
        wo_id = self.make_wo(10)
        code, _, _ = self.request("/mes", fields={
            "action": "adjust_wo_qty", "wo_id": str(wo_id), "qty": "6",
        }, cookie=self.session("sales1"))
        self.assertEqual(code, 403)
        self.assertEqual(self.qty_of(wo_id), 10.0)

    def test_rejected_change_keeps_the_page_and_says_why(self):
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])
        wo_id = self.make_wo(10)
        self.issue(wo_id, 15)
        code, _, body = self.request("/mes", fields={
            "action": "adjust_wo_qty", "wo_id": str(wo_id), "qty": "5",
        }, cookie=self.session("prod1"))
        self.assertEqual(code, 400)
        self.assertIn("先把多领的 5 退回来再降", body)
        self.assertIn("<main>", body)

    def test_history_row_appears_after_a_change(self):
        wo_id = self.make_wo(10)
        self.adjust(wo_id, 8, reason="客户减单")
        code, _, body = self.request("/mes", cookie=self.session("prod1"))
        self.assertEqual(code, 200)
        self.assertIn("数量变更（最近 5 条）", body)
        self.assertIn("客户减单", body)
