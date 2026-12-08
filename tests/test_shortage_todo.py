"""缺料待办要能收尾（v2.7）：派出去就永远收不回来。

现象：计划下达时给采购派一条「采购缺料汇总: PP…（缺料 N 项）」。料买回来了、
到货收货了、甚至这批货都做完发走收钱了，这条待办还挂在采购的待办箱里。

后果不是显示难看：
- 采购员照着做一次，发现压根不缺，白跑；
- 做两次之后他就不看缺料待办了——待办一旦被判定「不准」，
  「统一待办中心」这个卖点就没了；
- 真正缺料的新单混在旧单里，反而更容易漏。

三条收尾规则：
- 料够了（实时库存覆盖需求）：收货那一刻关掉；
- 计划做完了（done）：关掉，这件事已经结束；
- 还缺着：留着，别为了好看提前关（误关比不收更坏——采购会真的不买了）。
"""

from __future__ import annotations

import sys
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for candidate in (ROOT, Path(__file__).resolve().parent):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

from test_bi import ReportBase  # noqa: E402

import db  # noqa: E402
import mdm  # noqa: E402
import plan  # noqa: E402
import purchase  # noqa: E402
import workflow  # noqa: E402


class ShortageBase(ReportBase):
    """基座里原料 RM-1 有 100（ReportBase 入库的），enough 的判据就拿它算。"""

    def make_plan(self, plan_qty, qty_per=2.0, version="v1"):
        """建 BOM + 计划 + 跑 MRP + 下达（下达才会派生缺料待办）。"""
        with closing(db.connect()) as conn, conn:
            bom = mdm.create_bom(conn, self.finished["id"], version=version, actor="tester")
            mdm.add_bom_line(conn, bom["id"], self.raw["id"], qty_per, actor="tester")
            pl = plan.create_plan(conn, self.finished["id"], plan_qty, actor="planner")
            plan.run_mrp(conn, pl["id"], actor="planner")
            plan.transition(conn, pl["id"], "released", actor="planner")
            return pl["id"]

    def receive(self, qty):
        """走真实采购单收货，不直接 post_move。"""
        with closing(db.connect()) as conn, conn:
            po = purchase.create_order(conn, self.supplier["id"], actor="buyer")
            purchase.add_line(conn, po["id"], self.raw["id"], qty=qty,
                              price_cents=200, actor="buyer")
            purchase.transition(conn, po["id"], "ordered", actor="buyer")
            line = purchase.get_order(conn, po["id"])["lines"][0]
            return purchase.receive(conn, line["id"], qty, self.warehouse["id"],
                                    actor="wh1")

    def shortage_todos(self, plan_id):
        """采购名下挂在这张计划上的未结待办。"""
        with closing(db.connect()) as conn:
            return [t for t in workflow.list_todos(conn, role="purchase")
                    if t["ref_type"] == "prod_plan" and t["ref_id"] == plan_id]


class TestRaise(ShortageBase):
    def test_release_tells_purchase_what_is_missing(self):
        """基线：下达要有这条待办，标题说清哪张计划、缺几项。"""
        plan_id = self.make_plan(plan_qty=100)  # 需 200，有 100，缺 100
        todos = self.shortage_todos(plan_id)
        self.assertEqual(len(todos), 1)
        self.assertIn("缺料", todos[0]["title"])
        self.assertIn("1 项", todos[0]["title"])

    def test_a_plan_that_is_covered_gets_no_shortage_todo(self):
        """库存够的不该派缺料待办，否则待办箱天天在喊狼来了。"""
        plan_id = self.make_plan(plan_qty=40, version="v2")  # 需 80，有 100
        self.assertEqual(self.shortage_todos(plan_id), [])


class TestSettle(ShortageBase):
    def test_receiving_enough_closes_the_todo(self):
        """收够了就关：料已经躺进仓库，这条差事结束了。"""
        plan_id = self.make_plan(plan_qty=100)  # 缺 100
        self.receive(100)                        # 库存 200 = 需求 200
        self.assertEqual(self.shortage_todos(plan_id), [],
                         "料已补齐，缺料待办还挂着，采购会当成新任务再做一遍")

    def test_receiving_part_of_it_keeps_the_todo_open(self):
        """只收一半，仍然缺，待办必须留着——提前关掉等于告诉采购别买了。"""
        plan_id = self.make_plan(plan_qty=100)  # 缺 100
        self.receive(50)                         # 库存 150 < 需求 200
        todos = self.shortage_todos(plan_id)
        self.assertEqual(len(todos), 1, "还缺着就把待办关了，采购会漏买")

    def test_finishing_the_plan_closes_the_todo(self):
        """计划做完了，缺料这件事也结束了，别让它烂在待办箱里。"""
        plan_id = self.make_plan(plan_qty=100)
        with closing(db.connect()) as conn, conn:
            plan.transition(conn, plan_id, "done", actor="planner")
        self.assertEqual(self.shortage_todos(plan_id), [])

    def test_settling_one_plan_leaves_the_other_alone(self):
        """只关补齐的那张：另一张缺得多，还得留着催。"""
        small = self.make_plan(plan_qty=100, version="v3")   # 需 200，缺 100
        big = self.make_plan(plan_qty=300, version="v4")     # 需 600，缺 500
        self.assertEqual(len(self.shortage_todos(small)), 1)
        self.assertEqual(len(self.shortage_todos(big)), 1)

        self.receive(100)  # 库存 200：小的够了，大的还缺 400
        self.assertEqual(self.shortage_todos(small), [],
                         "小的补够了，它的待办该收")
        self.assertEqual(len(self.shortage_todos(big)), 1,
                         "大的还缺 400，不能跟着一起关")
