"""BOM 按工单锁版本（v1.8）：开工之后再改 BOM，在制这单的领料上限不该跟着变。

以前 `stock.workorder_bom_allowance()` 每次现查「最新 BOM」：
- BOM 从 v1 改到 v2，昨天已开工的工单今天按新用量放料，账上多领的料找不到原因；
- 往旧版 BOM 里补一行，已锁定的单子也跟着多一项可领物料。

现在建工单时把 BOM 明细整份抄进 `work_order_bom_lines`，此后只认这份快照。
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
import mdm  # noqa: E402
import mes  # noqa: E402
import stock  # noqa: E402


class BomLockBase(HttpBase):
    """成品 FG-1 的 BOM + 一张已开工的 10 件工单。"""

    def make_bom(self, version, lines):
        with closing(db.connect()) as conn, conn:
            bom = mdm.create_bom(conn, self.finished["id"], version=version, actor="tester")
            for comp_id, qty_per, loss in lines:
                mdm.add_bom_line(conn, bom["id"], comp_id, qty_per, loss_rate=loss, actor="tester")
            return bom

    def new_item(self, code):
        with closing(db.connect()) as conn, conn:
            return mdm.create_item(conn, code, f"原料{code}", kind="raw",
                                   cost_cents=100, actor="tester")

    def make_wo(self, qty=10):
        with closing(db.connect()) as conn, conn:
            wo = mes.create_work_order(conn, self.finished["id"], qty=qty, actor="prod1")
            mes.release_work_order(conn, wo["id"], actor="prod1")
            mes.transition(conn, wo["id"], "in_progress", actor="prod1")
            return wo["id"]

    def allowance(self, wo_id, item_id):
        with closing(db.connect()) as conn:
            return stock.workorder_bom_allowance(conn, wo_id, item_id)


# ------------------------------------------------------------ 建单即锁定

class TestSnapshot(BomLockBase):
    def test_work_order_snapshots_bom_at_creation(self):
        bom = self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])
        wo_id = self.make_wo(10)
        with closing(db.connect()) as conn:
            wo = mes.get_work_order(conn, wo_id)
            self.assertEqual(wo["bom_id"], bom["id"])
            self.assertEqual(wo["bom_version"], "v1")
            snap = conn.execute(
                "SELECT component_item_id, qty_per, loss_rate FROM work_order_bom_lines "
                "WHERE wo_id = ? AND deleted_at IS NULL", (wo_id,)).fetchall()
            self.assertEqual(len(snap), 1)
            self.assertEqual(snap[0]["component_item_id"], self.raw["id"])
            self.assertEqual(snap[0]["qty_per"], 2.0)
        self.assertEqual(self.allowance(wo_id, self.raw["id"]), 20.0)

    def test_loss_rate_is_carried_into_the_snapshot(self):
        """损耗率也要锁：改 BOM 的损耗率同样会移动已开工单的应领量。"""
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.1)])
        wo_id = self.make_wo(10)
        self.assertEqual(self.allowance(wo_id, self.raw["id"]), 22.0)  # 2 × 1.1 × 10

    def test_new_version_does_not_move_running_order(self):
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])
        old_wo = self.make_wo(10)
        self.make_bom("v2", [(self.raw["id"], 3.0, 0.0)])
        new_wo = self.make_wo(10)
        self.assertEqual(self.allowance(old_wo, self.raw["id"]), 20.0)
        self.assertEqual(self.allowance(new_wo, self.raw["id"]), 30.0)

    def test_adding_a_line_to_the_old_bom_does_not_widen_a_locked_order(self):
        bom = self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])
        wo_id = self.make_wo(10)
        bolt = self.new_item("RM-9")
        with closing(db.connect()) as conn, conn:
            mdm.add_bom_line(conn, bom["id"], bolt["id"], 4.0, actor="tester")
            # 最新 BOM 现在有两行
            self.assertEqual(len(mdm.get_bom_lines(conn, bom["id"])), 2)
        # 但已开工单只认建单时那一行：螺栓不在锁定的清单里 → 不该按这单领
        self.assertEqual(self.allowance(wo_id, bolt["id"]), 0.0)
        self.assertEqual(self.allowance(wo_id, self.raw["id"]), 20.0)


# ------------------------------------------------------------ 领料按锁定版本守门

class TestIssueGuard(BomLockBase):
    def test_issue_is_capped_by_the_locked_bom(self):
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])  # 10 件 → 应领 20
        wo_id = self.make_wo(10)
        with closing(db.connect()) as conn, conn:
            with self.assertRaises(ValueError) as caught:
                stock.issue_to_workorder(conn, wo_id, self.raw["id"],
                                         self.warehouse["id"], 21, actor="wh1")
        self.assertIn("最多还能领 20", str(caught.exception))
        with closing(db.connect()) as conn, conn:
            stock.issue_to_workorder(conn, wo_id, self.raw["id"],
                                     self.warehouse["id"], 20, actor="wh1")
        with closing(db.connect()) as conn, conn:
            with self.assertRaises(ValueError) as caught:
                stock.issue_to_workorder(conn, wo_id, self.raw["id"],
                                         self.warehouse["id"], 1, actor="wh1")
        self.assertIn("最多还能领 0", str(caught.exception))

    def test_capping_follows_the_locked_version_not_the_latest(self):
        """BOM 改大到 3/件后，老工单仍只能领 20（不是 30）。"""
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])
        wo_id = self.make_wo(10)
        self.make_bom("v2", [(self.raw["id"], 3.0, 0.0)])
        with closing(db.connect()) as conn, conn:
            with self.assertRaises(ValueError) as caught:
                stock.issue_to_workorder(conn, wo_id, self.raw["id"],
                                         self.warehouse["id"], 21, actor="wh1")
        self.assertIn("BOM 应领 20", str(caught.exception))

    def test_material_plan_reports_remaining(self):
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])
        wo_id = self.make_wo(10)
        with closing(db.connect()) as conn, conn:
            stock.issue_to_workorder(conn, wo_id, self.raw["id"],
                                     self.warehouse["id"], 8, actor="wh1")
        with closing(db.connect()) as conn:
            plan = stock.workorder_material_plan(conn, wo_id)
        self.assertEqual(len(plan), 1)
        self.assertEqual(plan[0]["item_code"], "RM-1")
        self.assertEqual(plan[0]["allowance_qty"], 20.0)
        self.assertEqual(plan[0]["issued_qty"], 8.0)
        self.assertEqual(plan[0]["remaining_qty"], 12.0)

    def test_no_bom_stays_unlimited(self):
        """先跑单据后补 BOM 的厂不能被卡死：没有 BOM 时不设上限。"""
        wo_id = self.make_wo(10)
        with closing(db.connect()) as conn:
            self.assertIsNone(stock.workorder_bom_allowance(conn, wo_id, self.raw["id"]))
        with closing(db.connect()) as conn, conn:
            stock.issue_to_workorder(conn, wo_id, self.raw["id"],
                                     self.warehouse["id"], 25, actor="wh1")

    def test_empty_locked_bom_blocks_issue(self):
        """锁到的是一版空 BOM：这单不该领料，不能当成「没 BOM 不设限」。"""
        self.make_bom("v1", [])
        wo_id = self.make_wo(10)
        with closing(db.connect()) as conn, conn:
            with self.assertRaises(ValueError) as caught:
                stock.issue_to_workorder(conn, wo_id, self.raw["id"],
                                         self.warehouse["id"], 1, actor="wh1")
        self.assertIn("不在工单", str(caught.exception))


# ------------------------------------------------------------ 页面与打印

class TestSurfaces(BomLockBase):
    def test_print_sheet_carries_locked_version_and_usage(self):
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])
        wo_id = self.make_wo(10)
        code, _, body = self.request(f"/print/workorder/{wo_id}", cookie=self.session("prod1"))
        self.assertEqual(code, 200)
        self.assertIn("BOM 版本", body)
        self.assertIn("v1", body)
        self.assertIn("用料清单", body)
        self.assertIn("RM-1", body)
        self.assertIn("20", body)  # 应领

    def test_print_sheet_says_no_bom(self):
        wo_id = self.make_wo(5)
        code, _, body = self.request(f"/print/workorder/{wo_id}", cookie=self.session("prod1"))
        self.assertEqual(code, 200)
        self.assertIn("未锁定", body)
        self.assertNotIn("用料清单", body)

    def test_print_sheet_without_routing_does_not_print_an_empty_table(self):
        """没有工艺路线时别印一张只有表头的工序表，车间会以为漏页。"""
        wo_id = self.make_wo(5)
        code, _, body = self.request(f"/print/workorder/{wo_id}", cookie=self.session("prod1"))
        self.assertEqual(code, 200)
        self.assertIn("未维护工艺路线", body)
        self.assertNotIn("实作数量", body)

    def test_mes_page_shows_locked_bom_in_the_hint(self):
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])
        self.make_wo(10)
        code, _, body = self.request("/mes", cookie=self.session("prod1"))
        self.assertEqual(code, 200)
        self.assertIn("BOM 快照 v1", body)

    def test_stock_page_lists_locked_materials_for_running_orders(self):
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])
        wo_id = self.make_wo(10)
        code, _, body = self.request("/stock", cookie=self.session("wh1"))
        self.assertEqual(code, 200)
        self.assertIn("在制工单用料", body)
        self.assertIn("按工单锁定的 BOM 版本", body)
        with closing(db.connect()) as conn:
            wo_no = conn.execute("SELECT no FROM work_orders WHERE id = ?", (wo_id,)).fetchone()[0]
        self.assertIn(wo_no, body)

    def test_stock_page_hides_the_block_when_nothing_is_running(self):
        """没有在制工单时不留一块空表头。"""
        code, _, body = self.request("/stock", cookie=self.session("wh1"))
        self.assertEqual(code, 200)
        self.assertNotIn("在制工单用料", body)


# ------------------------------------------------------------ 老工单兼容

class TestLegacy(BomLockBase):
    def test_old_order_without_snapshot_falls_back_to_latest_bom(self):
        """v1.8 之前建的工单没有快照，只能按最新 BOM 算——行为与之前一致。"""
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])
        wo_id = self.make_wo(10)
        with closing(db.connect()) as conn, conn:
            conn.execute("DELETE FROM work_order_bom_lines WHERE wo_id = ?", (wo_id,))
            conn.execute("UPDATE work_orders SET bom_id = NULL, bom_version = '' WHERE id = ?",
                         (wo_id,))
        self.assertEqual(self.allowance(wo_id, self.raw["id"]), 20.0)
        with closing(db.connect()) as conn:
            plan = stock.workorder_material_plan(conn, wo_id)
        self.assertEqual(plan[0]["allowance_qty"], 20.0)
