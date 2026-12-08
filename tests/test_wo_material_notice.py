"""用料变更通知仓库（v2.2）：改完不吭声，仓库第二天照旧按老上限发料。

v2.1 让在制工单的用料能改，但改完是哑的：
- 车间把 RM-001 从 2/件 改成 3/件，仓库不知道，领料时才发现上限变了；
- 装配少算一颗螺栓，车间补进用料，仓库根本不知道这单还有一颗要发；
- 反过来调小用量，仓库照着老数字多备了料，压在车间。

这一版在用料变更的同一个事务里，给仓库派一条能直接照做的待办：
标题就说清「哪张单、哪个料、从多少到多少、还需补领还是不再领」。

三条规则：
- 同一工单同一物料只留一条未结待办（反复调参不该刷出十条）；
- 仓库自己改的不派给自己（自己改的自己知道）；
- 变更失败整笔回滚，不留半条通知。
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
import stock  # noqa: E402
import workflow  # noqa: E402


class NoticeBase(BomLockBase):
    def issue(self, wo_id, qty, item_id=None):
        with closing(db.connect()) as conn, conn:
            return stock.issue_to_workorder(
                conn, wo_id, item_id or self.raw["id"], self.warehouse["id"], qty, actor="wh1")

    def adjust(self, wo_id, qty_per, item_id=None, loss_rate=None,
               reason="毛坯实测一件做不出两个", actor="prod1"):
        with closing(db.connect()) as conn, conn:
            return mes.adjust_wo_material(
                conn, wo_id, item_id or self.raw["id"], qty_per,
                loss_rate=loss_rate, reason=reason, actor=actor)

    def remove(self, wo_id, item_id=None, reason="这单不用这颗螺栓", actor="prod1"):
        with closing(db.connect()) as conn, conn:
            return mes.remove_wo_material(
                conn, wo_id, item_id or self.raw["id"], reason=reason, actor=actor)

    def warehouse_todos(self, wo_id):
        """仓库名下挂在这张工单上的待办（基座里还有一张工单的「完工待入库」挂着）。"""
        with closing(db.connect()) as conn:
            return [todo for todo in workflow.list_todos(conn, role="warehouse")
                    if todo["ref_type"] == "work_order" and todo["ref_id"] == wo_id]

    def wo_no(self, wo_id):
        with closing(db.connect()) as conn:
            return mes.get_work_order(conn, wo_id)["no"]


class TestRaise(NoticeBase):
    def test_raising_the_usage_asks_the_warehouse_to_issue_more(self):
        """改大用量最要紧：仓库不知道就得少发料，车间停线等料。"""
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])
        wo_id = self.make_wo(10)  # 应领 20
        self.issue(wo_id, 20)     # 已经领满

        self.adjust(wo_id, 3.0)   # 应领 30，还差 10

        todos = self.warehouse_todos(wo_id)
        self.assertEqual(len(todos), 1)
        todo = todos[0]
        self.assertEqual(todo["ref_type"], "work_order")
        self.assertEqual(todo["ref_id"], wo_id)
        title = todo["title"]
        self.assertIn(self.wo_no(wo_id), title)
        self.assertIn(self.raw["code"], title)
        self.assertIn("2→3", title)
        self.assertIn("还需补领 10", title)

    def test_raising_from_an_untouched_order_says_how_much_to_issue(self):
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])
        wo_id = self.make_wo(10)
        self.adjust(wo_id, 4.0)  # 从没领过，应领 40
        title = self.warehouse_todos(wo_id)[0]["title"]
        self.assertIn("4", title)
        self.assertIn("还需补领 40", title)


class TestLower(NoticeBase):
    def test_lowering_the_usage_tells_the_warehouse_not_to_over_issue(self):
        self.make_bom("v1", [(self.raw["id"], 3.0, 0.0)])
        wo_id = self.make_wo(10)  # 应领 30
        self.issue(wo_id, 20)

        self.adjust(wo_id, 2.0)   # 应领 20，正好等于已领

        title = self.warehouse_todos(wo_id)[0]["title"]
        self.assertIn("3→2", title)
        self.assertIn("已领满", title)

    def test_lowering_but_still_short_says_how_much_is_still_available(self):
        self.make_bom("v1", [(self.raw["id"], 3.0, 0.0)])
        wo_id = self.make_wo(10)
        self.issue(wo_id, 10)

        self.adjust(wo_id, 2.5)   # 应领 25，已领 10，还剩 15

        title = self.warehouse_todos(wo_id)[0]["title"]
        self.assertIn("已领 10", title)
        self.assertIn("还可领 15", title)


class TestRemoveAndAdd(NoticeBase):
    def test_removing_a_material_tells_the_warehouse_to_stop_issuing_it(self):
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])
        wo_id = self.make_wo(10)
        self.remove(wo_id)
        title = self.warehouse_todos(wo_id)[0]["title"]
        self.assertIn(self.raw["code"], title)
        self.assertIn("不再领", title)

    def test_adding_a_line_the_bom_missed_notifies_the_warehouse(self):
        """装配时发现少算一颗螺栓：仓库得知道这单还要多领一颗，不然装不上。"""
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])
        bolt = self.new_item("RM-9")
        wo_id = self.make_wo(10)
        self.adjust(wo_id, 4.0, item_id=bolt["id"], reason="装配少算一颗")
        todos = self.warehouse_todos(wo_id)
        self.assertEqual(len(todos), 1)
        self.assertIn("RM-9", todos[0]["title"])
        self.assertIn("补", todos[0]["title"])


class TestDedup(NoticeBase):
    """反复调参不该把仓库的待办列表刷成十条互相打架的通知。"""

    def test_changing_the_same_material_twice_keeps_one_open_todo(self):
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])
        wo_id = self.make_wo(10)
        self.adjust(wo_id, 3.0)
        self.adjust(wo_id, 4.0)

        todos = self.warehouse_todos(wo_id)
        self.assertEqual(len(todos), 1)
        self.assertIn("3→4", todos[0]["title"])

        with closing(db.connect()) as conn:
            closed = conn.execute(
                "SELECT title FROM todos WHERE ref_type = 'work_order' AND ref_id = ? "
                "AND status = 'done' AND title LIKE '%2→3%'", (wo_id,)).fetchall()
        self.assertEqual(len(closed), 1, "旧那条要收掉，别留成两条待办")

    def test_two_materials_get_two_todos(self):
        """两个料各要补各的，合成一条会让仓库漏发其中一个。"""
        bolt = self.new_item("RM-9")
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0), (bolt["id"], 1.0, 0.0)])
        wo_id = self.make_wo(10)
        self.adjust(wo_id, 3.0)
        self.adjust(wo_id, 2.0, item_id=bolt["id"])

        todos = self.warehouse_todos(wo_id)
        self.assertEqual(len(todos), 2)
        codes = " ".join(todo["title"] for todo in todos)
        self.assertIn(self.raw["code"], codes)
        self.assertIn("RM-9", codes)

    def test_re_adding_a_removed_material_reuses_the_same_slot(self):
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])
        wo_id = self.make_wo(10)
        self.remove(wo_id)
        self.adjust(wo_id, 2.0)
        todos = self.warehouse_todos(wo_id)
        self.assertEqual(len(todos), 1)
        self.assertNotIn("不再领", todos[0]["title"])


class TestQuietCases(NoticeBase):
    def test_the_warehouse_changing_it_itself_is_not_told(self):
        """他自己刚动的数字，再给自己派条待办只是噪音。"""
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])
        wo_id = self.make_wo(10)
        result = self.adjust(wo_id, 3.0, actor="wh1")
        self.assertEqual(self.warehouse_todos(wo_id), [])
        self.assertEqual(result["notified_role"], "")

    def test_a_refused_change_leaves_no_todo_and_no_half_notice(self):
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])
        wo_id = self.make_wo(10)
        self.issue(wo_id, 15)
        with self.assertRaisesRegex(ValueError, "先把多领的料退回来再降"):
            self.adjust(wo_id, 1.0)
        self.assertEqual(self.warehouse_todos(wo_id), [])

    def test_a_refused_change_does_not_close_the_previous_notice(self):
        """上一次改大是真的要补料，后面一次改失败不该把那条待办顺手关掉。"""
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])
        wo_id = self.make_wo(10)
        self.issue(wo_id, 20)
        self.adjust(wo_id, 3.0)  # 应领 30，需补 10
        with self.assertRaises(ValueError):
            self.adjust(wo_id, 1.0)  # 应领 10 < 已领 20，拒绝
        todos = self.warehouse_todos(wo_id)
        self.assertEqual(len(todos), 1)
        self.assertIn("还需补领 10", todos[0]["title"])


class TestSurface(NoticeBase):
    """通知不能只躺在库里：仓库得在自己那一页看见、能点回工单、能结掉。"""

    def setUp(self):
        super().setUp()
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])
        self.wo_id = self.make_wo(10)
        self.adjust(self.wo_id, 3.0)

    def test_the_todo_links_back_to_the_work_order(self):
        code, _, body = self.request("/todos", cookie=self.session("wh1"))
        self.assertEqual(code, 200)
        self.assertIn(f'/mes#work-order-{self.wo_id}', body)
        self.assertIn(self.raw["code"], body)

    def test_production_does_not_get_the_warehouse_work(self):
        """派给仓库的活儿不该出现在车间的待办里——看得到又干不了，只会让人去问。"""
        code, _, body = self.request("/todos", cookie=self.session("prod1"))
        self.assertEqual(code, 200)
        self.assertNotIn("还需补领", body)

    def test_the_warehouse_can_close_it_from_the_page(self):
        with closing(db.connect()) as conn:
            todo_id = self.warehouse_todos(self.wo_id)[0]["id"]
        code, _, _ = self.request("/todos", cookie=self.session("wh1"), fields={
            "action": "done_todo", "todo_id": str(todo_id), "scope": "mine"})
        self.assertIn(code, (200, 303))
        self.assertEqual(self.warehouse_todos(self.wo_id), [])

    def test_finishing_the_order_closes_the_notice(self):
        """单子做完了这条通知就过期了；留着只会让仓库去追一张已经完工的单。"""
        with closing(db.connect()) as conn, conn:
            closed = workflow.close_todos_for(conn, "work_order", self.wo_id, actor="wh1")
        self.assertGreaterEqual(closed, 1)
        self.assertEqual(self.warehouse_todos(self.wo_id), [])


class TestLegacy(NoticeBase):
    def test_old_todos_table_gets_the_ref_key_column(self):
        """老库没有 ref_key：升级后要能自己补上，不能等到改用料时才炸。"""
        with closing(db.connect()) as conn, conn:
            conn.execute("DROP INDEX IF EXISTS idx_todos_ref_key")
            conn.execute("ALTER TABLE todos DROP COLUMN ref_key")
        with closing(db.connect()) as conn:
            db.init_db(conn)
            columns = {row[1] for row in conn.execute("PRAGMA table_info(todos)")}
        self.assertIn("ref_key", columns)

        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])
        wo_id = self.make_wo(10)
        self.adjust(wo_id, 3.0)
        self.assertEqual(len(self.warehouse_todos(wo_id)), 1)
