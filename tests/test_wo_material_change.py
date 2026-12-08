"""在制工单用料变更（v2.1）：BOM 算错了，别让车间只能取消重开。

v1.8 把 BOM 锁到了工单上，这是对的——改版不该动在制单。但锁死之后没有出口：
毛坯实际一件做不出两个、装配时发现少算一颗螺栓，车间只能把工单取消重开，
已经领的料、已经报的工、已经做完的工序全部作废，账上再手工找补。

这一版给在制工单留一个**有痕迹的出口**：用料可以改，但
- 只能改 draft / released / in_progress 的单；
- 新应领量不得低于已领净额（已经把料用到超了，就得先退料再降）；
- 每次改动落一条 `work_order_bom_changes`，谁、为什么、从多少到多少。

不走 BOM 审批：现场处置要快，等经理批完这单已经停了；把关的是「不能低于已领」
和「留痕」，不是审批。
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
import mdm  # noqa: E402
import mes  # noqa: E402
import stock  # noqa: E402


class WoChangeBase(BomLockBase):
    def issue(self, wo_id, qty, item_id=None):
        with closing(db.connect()) as conn, conn:
            return stock.issue_to_workorder(
                conn, wo_id, item_id or self.raw["id"], self.warehouse["id"], qty, actor="wh1")

    def adjust(self, wo_id, qty_per, item_id=None, loss_rate=None, reason="毛坯实测一件做不出两个"):
        with closing(db.connect()) as conn, conn:
            return mes.adjust_wo_material(
                conn, wo_id, item_id or self.raw["id"], qty_per,
                loss_rate=loss_rate, reason=reason, actor="prod1")

    def remove(self, wo_id, item_id=None, reason="这单不用这颗螺栓"):
        with closing(db.connect()) as conn, conn:
            return mes.remove_wo_material(
                conn, wo_id, item_id or self.raw["id"], reason=reason, actor="prod1")

    def changes(self, wo_id):
        with closing(db.connect()) as conn:
            return mes.list_wo_material_changes(conn, wo_id)


class TestRaise(WoChangeBase):
    def test_raising_qty_per_raises_the_allowance_and_can_be_issued(self):
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])
        wo_id = self.make_wo(10)  # 应领 20
        self.assertEqual(self.allowance(wo_id, self.raw["id"]), 20.0)

        result = self.adjust(wo_id, 3.0)
        self.assertEqual(result["action"], "update")
        self.assertEqual(result["old_qty_per"], 2.0)
        self.assertEqual(result["new_qty_per"], 3.0)
        self.assertEqual(self.allowance(wo_id, self.raw["id"]), 30.0)

        # 以前多领会被拦，现在按新用量放行
        self.issue(wo_id, 30)
        with closing(db.connect()) as conn:
            self.assertEqual(stock.workorder_material_balance(conn, wo_id, self.raw["id"]), 30.0)

        rows = self.changes(wo_id)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["action"], "update")
        self.assertEqual(rows[0]["reason"], "毛坯实测一件做不出两个")
        self.assertEqual(rows[0]["actor"], "prod1")
        self.assertEqual(rows[0]["item_code"], self.raw["code"])


class TestLower(WoChangeBase):
    def test_lowering_below_the_issued_quantity_is_refused(self):
        """料已经在车间了，把应领降到已领以下只会让账上出现「领超」。"""
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])
        wo_id = self.make_wo(10)  # 应领 20
        self.issue(wo_id, 15)

        with self.assertRaisesRegex(ValueError, "先把多领的料退回来再降"):
            self.adjust(wo_id, 1.0)  # 应领 10 < 已领 15
        self.assertEqual(self.allowance(wo_id, self.raw["id"]), 20.0)
        self.assertEqual(self.changes(wo_id), [])

        # 降到刚好等于已领是允许的——料不多不少，正好
        self.adjust(wo_id, 1.5)
        self.assertEqual(self.allowance(wo_id, self.raw["id"]), 15.0)


class TestRemove(WoChangeBase):
    def test_removing_an_unissued_material_takes_it_off_the_order(self):
        """BOM 里挂着、这单其实不用——原样留着只会让车间领一堆用不上的料。"""
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])
        wo_id = self.make_wo(10)
        result = self.remove(wo_id)
        self.assertEqual(result["action"], "remove")
        self.assertEqual(result["new_qty_per"], 0.0)
        self.assertEqual(self.allowance(wo_id, self.raw["id"]), 0.0)
        # 移除之后这单领不到该物料
        with closing(db.connect()) as conn, conn:
            with self.assertRaises(ValueError) as caught:
                stock.issue_to_workorder(conn, wo_id, self.raw["id"],
                                         self.warehouse["id"], 1, actor="wh1")
        self.assertIn("不在工单", str(caught.exception))

    def test_removing_a_material_already_issued_is_refused(self):
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])
        wo_id = self.make_wo(10)
        self.issue(wo_id, 4)
        with self.assertRaisesRegex(ValueError, "先退料再移除"):
            self.remove(wo_id)
        self.assertEqual(self.allowance(wo_id, self.raw["id"]), 20.0)
        self.assertEqual(self.changes(wo_id), [])

    def test_adding_a_material_that_is_not_in_the_bom(self):
        """装配时发现少算一颗螺栓：老工单要能直接补进用料，不用重开。"""
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])
        bolt = self.new_item("RM-9")
        wo_id = self.make_wo(10)
        result = self.adjust(wo_id, 4.0, item_id=bolt["id"], reason="装配少算一颗")
        self.assertEqual(result["action"], "add")
        self.assertEqual(result["old_qty_per"], 0.0)
        self.assertEqual(self.allowance(wo_id, bolt["id"]), 40.0)
        # 原有那行不受影响
        self.assertEqual(self.allowance(wo_id, self.raw["id"]), 20.0)


class TestGuards(WoChangeBase):
    def test_completed_orders_refuse_material_changes(self):
        """完工的单料已经进过车间，改快照只会让账和现场对不上。"""
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])
        wo_id = self.make_wo(10)
        with closing(db.connect()) as conn, conn:
            mes.report(conn, wo_id, 10, actor="prod1")  # 报满自动完工
        with self.assertRaisesRegex(ValueError, "用料不能再改"):
            self.adjust(wo_id, 3.0)
        self.assertEqual(self.changes(wo_id), [])

    def test_cancelled_orders_refuse_material_changes(self):
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])
        wo_id = self.make_wo(10)
        with closing(db.connect()) as conn, conn:
            mes.transition(conn, wo_id, "cancelled", actor="prod1")
        with self.assertRaisesRegex(ValueError, "用料不能再改"):
            self.adjust(wo_id, 3.0)
        self.assertEqual(self.changes(wo_id), [])

    def test_draft_orders_can_be_adjusted(self):
        """还没投产的单更该能改：BOM 算错就是在这时候发现的。"""
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])
        with closing(db.connect()) as conn, conn:
            wo_id = mes.create_work_order(
                conn, self.finished["id"], qty=10, actor="prod1")["id"]
        self.adjust(wo_id, 2.5)
        self.assertEqual(self.allowance(wo_id, self.raw["id"]), 25.0)

    def test_zero_quantity_is_refused(self):
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])
        wo_id = self.make_wo(10)
        with self.assertRaisesRegex(ValueError, "单件用量必须大于零"):
            self.adjust(wo_id, 0)
        self.assertEqual(self.allowance(wo_id, self.raw["id"]), 20.0)


class TestSurface(WoChangeBase):
    """车间是在 /mes 页上改，不是在库里改。"""

    def setUp(self):
        super().setUp()
        self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])
        self.wo_id = self.make_wo(10)

    def test_mes_page_offers_the_adjust_form_to_production(self):
        code, _, body = self.request("/mes", cookie=self.session("prod1"))
        self.assertEqual(code, 200)
        self.assertIn("工单用料", body)
        self.assertIn("改用料", body)
        self.assertIn("现 2/件", body)  # 下拉里带出当前用量，改前先看得到
        self.assertIn(self.raw["code"], body)

    def test_warehouse_cannot_adjust_materials(self):
        """仓库只管收料发料，用量是生产的判断。"""
        code, _, body = self.request("/mes", cookie=self.session("wh1"))
        self.assertEqual(code, 200)
        self.assertNotIn("改用料", body)

    def test_posting_the_form_moves_the_allowance_and_shows_the_log(self):
        cookie = self.session("prod1")
        code, _, _ = self.request("/mes", cookie=cookie, fields={
            "action": "adjust_wo_material", "wo_id": self.wo_id,
            "item_id": self.raw["id"], "qty_per": "3", "loss_rate": "",
            "reason": "毛坯实测一件做不出两个",
        })
        self.assertEqual(code, 303)
        self.assertEqual(self.allowance(self.wo_id, self.raw["id"]), 30.0)
        _, _, body = self.request("/mes", cookie=cookie)
        self.assertIn("用料变更", body)
        self.assertIn("毛坯实测一件做不出两个", body)
        self.assertIn("2 → 3", body)

    def test_form_is_hidden_on_a_closed_order(self):
        with closing(db.connect()) as conn, conn:
            mes.report(conn, self.wo_id, 10, actor="prod1")
        code, _, body = self.request("/mes", cookie=self.session("prod1"))
        self.assertEqual(code, 200)
        self.assertNotIn("改用料", body)


class TestIsolation(WoChangeBase):
    def test_changing_one_order_does_not_touch_the_bom_or_other_orders(self):
        """改的是这一张单的快照，BOM 和别的单一个字都不该动。"""
        bom = self.make_bom("v1", [(self.raw["id"], 2.0, 0.0)])
        first = self.make_wo(10)
        second = self.make_wo(10)
        self.adjust(first, 3.0)
        self.assertEqual(self.allowance(first, self.raw["id"]), 30.0)
        self.assertEqual(self.allowance(second, self.raw["id"]), 20.0)
        with closing(db.connect()) as conn:
            lines = mdm.get_bom_lines(conn, bom["id"])
        self.assertEqual([line["qty_per"] for line in lines], [2.0])

    def test_old_database_gets_the_change_table_on_startup(self):
        """老库升级：变更表是新建的，不会因为缺表把「改用料」按钮点出 500。"""
        wo_id = self.make_wo(10)
        with closing(db.connect()) as conn:
            conn.execute("DROP TABLE work_order_bom_changes")
            conn.commit()
        with closing(db.connect()) as conn:  # 服务启动时走的就是 init_db
            db.init_db(conn)
        self.adjust(wo_id, 3.0)
        self.assertEqual(len(self.changes(wo_id)), 1)


class TestLegacyOrder(WoChangeBase):
    """v1.8 之前的单没有自己的快照，回退「最新 BOM」算应领。

    这种单第一次改用料时，如果只插一行进去，快照就变成「只有这一行」，
    同一版 BOM 里的其他料会当场从应领清单里消失——车间第二天少领一颗螺栓，
    账上还查不出是谁弄丢的。所以先按现行 BOM 整份固化，再改。
    """

    def setUp(self):
        super().setUp()
        self.bolt = self.new_item("RM-9")
        bom = self.make_bom("v1", [(self.raw["id"], 2.0, 0.1), (self.bolt["id"], 4.0, 0.0)])
        self.wo_id = self.make_wo(10)  # 应领 RM-1 22、RM-9 40
        with closing(db.connect()) as conn, conn:
            conn.execute("DELETE FROM work_order_bom_lines WHERE wo_id = ?", (self.wo_id,))
            conn.execute("UPDATE work_orders SET bom_id = NULL, bom_version = '' WHERE id = ?",
                         (self.wo_id,))
            self.assertEqual(stock.workorder_bom_allowance(conn, self.wo_id, self.raw["id"]), 22.0)
        self.bom_id = bom["id"]

    def test_adjusting_a_legacy_order_keeps_the_other_lines(self):
        result = self.adjust(self.wo_id, 3.0)
        # 改的是原来那行（不是新插一行），损耗率沿用 BOM 的 10%
        self.assertEqual(result["action"], "update")
        self.assertEqual(result["old_qty_per"], 2.0)
        self.assertEqual(result["new_loss_rate"], 0.1)
        self.assertEqual(self.allowance(self.wo_id, self.raw["id"]), 33.0)  # 3 × 1.1 × 10
        # 另一颗料没被动过
        self.assertEqual(self.allowance(self.wo_id, self.bolt["id"]), 40.0)
        # 这单从此锁在 BOM v1 上，以后再改 BOM 也不动它
        with closing(db.connect()) as conn:
            wo = mes.get_work_order(conn, self.wo_id)
        self.assertEqual(wo["bom_id"], self.bom_id)
        self.assertEqual(wo["bom_version"], "v1")

    def test_removing_a_line_from_a_legacy_order_keeps_the_rest(self):
        self.remove(self.wo_id, self.bolt["id"])
        self.assertEqual(self.allowance(self.wo_id, self.bolt["id"]), 0.0)
        self.assertEqual(self.allowance(self.wo_id, self.raw["id"]), 22.0)
