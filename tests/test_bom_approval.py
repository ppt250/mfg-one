"""BOM 变更审批（v1.9）：改一行 BOM，全厂的领料上限就跟着变，所以要有人点头。

以前 BOM 只有脚本能改，界面只能看；一旦给了编辑入口而不过审批，谁有
items/mes 写权限谁就能把用量改小、把料偷偷换掉，第二天车间按新 BOM 领料，
账上多领少领都查不出是谁改的。

现在：任何改动都先落成一版 pending，经理批了才顶替现行版本；批之前
get_latest_bom() 拿到的还是旧版，新工单照旧按旧版发料。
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


class BomApprovalBase(HttpBase):
    """成品 FG-1 有一版生效中的 BOM（原料 2/件），外加一个螺栓物料备用。"""

    def setUp(self):
        super().setUp()
        with closing(db.connect()) as conn, conn:
            self.bolt = mdm.create_item(conn, "RM-9", "内六角螺栓", kind="raw",
                                        cost_cents=35, actor="tester")
            bom = mdm.create_bom(conn, self.finished["id"], version="v1", actor="tester")
            mdm.add_bom_line(conn, bom["id"], self.raw["id"], 2.0, actor="tester")
            self.bom_id = bom["id"]

    # --- 小工具 ---
    def propose(self, version="v2", lines=None, note="用量翻倍", actor="prod1"):
        lines = lines if lines is not None else [
            {"component_item_id": self.raw["id"], "qty_per": 3.0, "loss_rate": 0.0},
        ]
        with closing(db.connect()) as conn, conn:
            return mdm.propose_bom(conn, self.finished["id"], version, lines, note, actor=actor)

    def decide(self, bom_id, approve=True, approver="mgr1", role="manager", note=""):
        with closing(db.connect()) as conn, conn:
            return mdm.decide_bom(conn, bom_id, approve, approver, note=note,
                                  approver_role=role)

    def latest(self):
        with closing(db.connect()) as conn:
            return mdm.get_latest_bom(conn, self.finished["id"])

    def pending(self):
        with closing(db.connect()) as conn:
            return mdm.get_pending_bom(conn, self.finished["id"])

    def allowance(self, wo_id, item_id):
        with closing(db.connect()) as conn:
            return stock.workorder_bom_allowance(conn, wo_id, item_id)

    def make_wo(self, qty=10):
        with closing(db.connect()) as conn, conn:
            wo = mes.create_work_order(conn, self.finished["id"], qty=qty, actor="prod1")
            mes.release_work_order(conn, wo["id"], actor="prod1")
            mes.transition(conn, wo["id"], "in_progress", actor="prod1")
            return wo["id"]

    def todo_titles(self):
        with closing(db.connect()) as conn:
            return [r["title"] for r in conn.execute(
                "SELECT title FROM todos WHERE user_role = 'manager' AND status = 'open'"
                " AND deleted_at IS NULL")]


# ------------------------------------------------------- 提案：落了但不生效

class TestProposal(BomApprovalBase):
    def test_proposal_lands_as_pending_and_keeps_old_version_running(self):
        bom = self.propose()
        self.assertEqual(bom["status"], "pending")
        self.assertEqual(bom["submitted_by"], "prod1")
        active = self.latest()
        self.assertEqual(active["version"], "v1")
        self.assertEqual(self.pending()["version"], "v2")

    def test_running_order_still_issues_by_the_old_bom(self):
        """审批没批之前，新工单不能按待审的那版发料。"""
        wo_id = self.make_wo(10)
        self.propose()
        self.assertEqual(self.allowance(wo_id, self.raw["id"]), 20.0)

    def test_second_pending_is_refused(self):
        self.propose()
        with self.assertRaises(ValueError) as caught:
            self.propose(version="v3")
        self.assertIn("等审批", str(caught.exception))

    def test_duplicate_version_is_refused(self):
        with self.assertRaises(ValueError) as caught:
            self.propose(version="v1")
        self.assertIn("已经用过", str(caught.exception))

    def test_empty_version_is_refused(self):
        with self.assertRaises(ValueError) as caught:
            self.propose(version="  ")
        self.assertIn("版本号", str(caught.exception))

    def test_note_is_required(self):
        """审的人要知道为什么改，一句话都不写就是给审批添堵。"""
        with self.assertRaises(ValueError) as caught:
            self.propose(note="")
        self.assertIn("变更说明", str(caught.exception))

    def test_empty_bom_is_refused(self):
        with self.assertRaises(ValueError) as caught:
            self.propose(lines=[])
        self.assertIn("至少要有一行", str(caught.exception))

    def test_same_component_twice_is_refused(self):
        """同一物料两行，领料上限只认第一行，算出来的应领量会偏小。"""
        with self.assertRaises(ValueError) as caught:
            self.propose(lines=[
                {"component_item_id": self.raw["id"], "qty_per": 1.0},
                {"component_item_id": self.raw["id"], "qty_per": 2.0},
            ])
        self.assertIn("只能有一行", str(caught.exception))

    def test_parent_cannot_be_its_own_component(self):
        with self.assertRaises(ValueError) as caught:
            self.propose(lines=[
                {"component_item_id": self.finished["id"], "qty_per": 1.0},
            ])
        self.assertIn("自己", str(caught.exception))

    def test_proposal_raises_a_todo_for_the_manager(self):
        self.propose()
        titles = self.todo_titles()
        self.assertTrue(any("待审批 BOM" in t and "FG-1" in t for t in titles), titles)

    def test_line_edit_is_blocked_on_a_pending_version(self):
        """直接往待审版本里塞行，等于审的和落库的不是同一份东西。"""
        bom = self.propose()
        with closing(db.connect()) as conn, conn:
            with self.assertRaises(ValueError) as caught:
                mdm.add_bom_line(conn, bom["id"], self.bolt["id"], 4.0, actor="prod1")
        self.assertIn("不是生效版本", str(caught.exception))


# ------------------------------------------------------- 审批：批了才生效

class TestDecision(BomApprovalBase):
    def test_approve_makes_the_new_version_active(self):
        bom = self.propose()
        self.decide(bom["id"], approve=True)
        self.assertEqual(self.latest()["version"], "v2")
        with closing(db.connect()) as conn:
            old = mdm.get_bom(conn, self.bom_id)
        self.assertEqual(old["status"], "superseded")

    def test_new_work_order_picks_up_the_approved_version(self):
        old_wo = self.make_wo(10)
        bom = self.propose()
        self.decide(bom["id"], approve=True)
        new_wo = self.make_wo(10)
        self.assertEqual(self.allowance(old_wo, self.raw["id"]), 20.0)  # 老单照旧
        self.assertEqual(self.allowance(new_wo, self.raw["id"]), 30.0)  # 新单按 v2

    def test_reject_keeps_the_old_version_active(self):
        bom = self.propose()
        self.decide(bom["id"], approve=False, note="用量没依据")
        self.assertEqual(self.latest()["version"], "v1")
        with closing(db.connect()) as conn:
            rejected = mdm.get_bom(conn, bom["id"])
        self.assertEqual(rejected["status"], "rejected")
        self.assertEqual(rejected["decision_note"], "用量没依据")

    def test_rejected_item_can_propose_again(self):
        bom = self.propose()
        self.decide(bom["id"], approve=False, note="依据不足")
        # 驳回的版本号留着（v2 进过库、审过、有痕迹），重提要换个号
        again = self.propose(version="v3", note="补了工艺文件依据")
        self.assertEqual(again["status"], "pending")

    def test_reject_requires_a_reason(self):
        """驳回不写原因，提的人只知道被否了，不知道改哪儿。"""
        bom = self.propose()
        with self.assertRaises(ValueError) as caught:
            self.decide(bom["id"], approve=False, note="  ")
        self.assertIn("驳回要写原因", str(caught.exception))

    def test_cannot_approve_your_own_submission(self):
        bom = self.propose(actor="mgr1")
        with self.assertRaises(PermissionError) as caught:
            self.decide(bom["id"], approve=True, approver="mgr1", role="manager")
        self.assertIn("自己提交的", str(caught.exception))

    def test_admin_can_break_the_deadlock(self):
        """小厂只有一个经理时，他自己提的单总得有人批。"""
        bom = self.propose(actor="mgr1")
        decided = self.decide(bom["id"], approve=True, approver="mgr1", role="admin")
        self.assertEqual(decided["status"], "active")

    def test_deciding_twice_is_refused(self):
        bom = self.propose()
        self.decide(bom["id"], approve=True)
        with self.assertRaises(ValueError) as caught:
            self.decide(bom["id"], approve=False)
        self.assertIn("不用再批", str(caught.exception))

    def test_decision_closes_the_todo(self):
        bom = self.propose()
        self.assertTrue(any("待审批 BOM" in t for t in self.todo_titles()))
        self.decide(bom["id"], approve=True)
        self.assertFalse(any("待审批 BOM" in t for t in self.todo_titles()))

    def test_submitter_gets_a_message(self):
        bom = self.propose(actor="prod1")
        self.decide(bom["id"], approve=False, note="再核一遍")
        with closing(db.connect()) as conn:
            rows = conn.execute(
                "SELECT title, body FROM messages WHERE to_role = 'prod1'").fetchall()
        self.assertTrue(any("驳回" in r["title"] for r in rows), [dict(r) for r in rows])


# ------------------------------------------------------- 界面

class TestLegacyMigration(BomApprovalBase):
    def test_old_versions_collapse_to_the_one_that_was_really_used(self):
        """v1.9 之前没有状态列，同一物料可能建过好几版、全算「生效」；
        get_latest_bom 一直只取最新那份，其余从没被用过。补状态时别让它们
        在版本历史里继续挂着「生效中」。"""
        with closing(db.connect()) as conn, conn:
            for version in ("v2", "v3"):
                conn.execute(
                    "INSERT INTO boms (item_id, version, status, created_at, updated_at)"
                    " VALUES (?, ?, 'active', '2026-01-01', '2026-01-01')",
                    (self.finished["id"], version))
        db.init_db()
        with closing(db.connect()) as conn:
            rows = {r["version"]: r["status"] for r in mdm.list_bom_versions(
                conn, self.finished["id"])}
        self.assertEqual(rows, {"v3": "active", "v2": "superseded", "v1": "superseded"})
        self.assertEqual(self.latest()["version"], "v3")


# ------------------------------------------------------- 界面

class TestBomUi(BomApprovalBase):
    def item_path(self):
        return f"/items/{self.finished['id']}"

    def test_editor_is_offered_to_production(self):
        code, _, body = self.request(self.item_path(), cookie=self.session("prod1"))
        self.assertEqual(code, 200)
        self.assertIn('name="action" value="propose_bom"', body)
        self.assertIn('name="qty_', body)

    def test_editor_is_hidden_from_roles_without_the_right(self):
        code, _, body = self.request(self.item_path(), cookie=self.session("sales1"))
        self.assertEqual(code, 200)
        self.assertNotIn('value="propose_bom"', body)
        self.assertIn("现行版本", body)

    def test_pending_version_is_visible_with_approve_buttons_for_manager(self):
        bom = self.propose()
        code, _, body = self.request(self.item_path(), cookie=self.session("mgr1"))
        self.assertEqual(code, 200)
        self.assertIn("v2 待审批", body)
        self.assertIn('value="decide_bom"', body)
        self.assertIn(f'name="bom_id" value="{bom["id"]}"', body)
        # 有待审的就不给再提一版
        self.assertNotIn('value="propose_bom"', body)

    def test_pending_version_is_read_only_for_production(self):
        self.propose()
        code, _, body = self.request(self.item_path(), cookie=self.session("prod1"))
        self.assertEqual(code, 200)
        self.assertIn("等管理层审批", body)
        self.assertNotIn('value="decide_bom"', body)

    def test_post_creates_a_pending_version_with_the_form_values(self):
        with closing(db.connect()) as conn:
            line_id = mdm.get_bom_lines(conn, self.bom_id)[0]["id"]
        code, headers, _ = self.request(self.item_path(), cookie=self.session("prod1"), fields={
            "action": "propose_bom", "version": "v2", "note": "客户改图纸，用量 2→4",
            f"qty_{line_id}": "4", f"loss_{line_id}": "0.1",
            "new_item": str(self.bolt["id"]), "new_qty": "6", "new_loss": "0",
        })
        self.assertEqual(code, 303)
        self.assertEqual(headers["Location"], self.item_path())
        with closing(db.connect()) as conn:
            pending = mdm.get_pending_bom(conn, self.finished["id"])
            lines = mdm.get_bom_lines(conn, pending["id"])
        self.assertEqual(pending["version"], "v2")
        self.assertEqual({r["component_code"]: (r["qty_per"], r["loss_rate"]) for r in lines},
                         {"RM-1": (4.0, 0.1), "RM-9": (6.0, 0.0)})

    def test_dropping_a_row_removes_it_from_the_new_version(self):
        with closing(db.connect()) as conn:
            line_id = mdm.get_bom_lines(conn, self.bom_id)[0]["id"]
        code, _, _ = self.request(self.item_path(), cookie=self.session("prod1"), fields={
            "action": "propose_bom", "version": "v2", "note": "这料不用了",
            f"drop_{line_id}": "1",
            "new_item": str(self.bolt["id"]), "new_qty": "1", "new_loss": "0",
        })
        self.assertEqual(code, 303)
        with closing(db.connect()) as conn:
            pending = mdm.get_pending_bom(conn, self.finished["id"])
            lines = mdm.get_bom_lines(conn, pending["id"])
        self.assertEqual([r["component_code"] for r in lines], ["RM-9"])

    def test_blank_quantity_on_a_row_keeps_the_old_value(self):
        """表单没填就是没改：不能因为空字符串把用量落成 0。"""
        with closing(db.connect()) as conn:
            line_id = mdm.get_bom_lines(conn, self.bom_id)[0]["id"]
        self.request(self.item_path(), cookie=self.session("prod1"), fields={
            "action": "propose_bom", "version": "v2", "note": "只改说明不动量",
            f"qty_{line_id}": "", f"loss_{line_id}": "",
        })
        with closing(db.connect()) as conn:
            pending = mdm.get_pending_bom(conn, self.finished["id"])
            line = mdm.get_bom_lines(conn, pending["id"])[0]
        self.assertEqual(line["qty_per"], 2.0)
        self.assertEqual(line["loss_rate"], 0.0)

    def test_sales_cannot_post_a_change(self):
        code, _, _ = self.request(self.item_path(), cookie=self.session("sales1"),
                                  fields={"action": "propose_bom", "version": "v9",
                                          "note": "越权"})
        self.assertEqual(code, 403)

    def test_production_cannot_decide(self):
        bom = self.propose()
        code, _, _ = self.request(self.item_path(), cookie=self.session("prod1"), fields={
            "action": "decide_bom", "bom_id": str(bom["id"]), "approve": "1", "note": "",
        })
        self.assertEqual(code, 403)

    def test_manager_decides_from_the_page(self):
        bom = self.propose()
        code, _, _ = self.request(self.item_path(), cookie=self.session("mgr1"), fields={
            "action": "decide_bom", "bom_id": str(bom["id"]), "approve": "1",
            "note": "同意",
        })
        self.assertEqual(code, 303)
        self.assertEqual(self.latest()["version"], "v2")

    def test_version_history_shows_superseded_and_rejected(self):
        bom = self.propose()
        self.decide(bom["id"], approve=True)
        bad = self.propose(version="v3", note="再改一次")
        self.decide(bad["id"], approve=False, note="不同意")
        code, _, body = self.request(self.item_path(), cookie=self.session("mgr1"))
        self.assertEqual(code, 200)
        for text in ("已被顶替", "已驳回", "同意", "不同意"):
            self.assertIn(text, body)
