"""走查 P2 五项：报错说人话、金额字段名、导航裁剪、卡点提示、手动备份留痕。

每一项都对应 `reports/WALKTHROUGH-多角色走查-20261127.md` 里的一条：
用户看到英文异常并丢了页面 / 表单 name 写 amount_cents 但单位是元 /
28 个入口对所有人全摊开 / 下一步该干什么全靠人记 / 手动备份不进备份状态区。
"""

from __future__ import annotations

import sys
import threading
import unittest
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode
from wsgiref.simple_server import WSGIRequestHandler, make_server

ROOT = Path(__file__).resolve().parent.parent
for candidate in (ROOT, Path(__file__).resolve().parent):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

import accounts  # noqa: E402
import app  # noqa: E402
import backup  # noqa: E402
import db  # noqa: E402
import errors  # noqa: E402
import mes  # noqa: E402
import plan  # noqa: E402
import sales  # noqa: E402
import stock  # noqa: E402
import workflow  # noqa: E402
from test_role_guard import GuardBase  # noqa: E402


class QuietHandler(WSGIRequestHandler):
    def log_message(self, *_):
        pass


class HttpBase(GuardBase):
    def setUp(self):
        super().setUp()
        self.server = make_server("127.0.0.1", 0, app.application, handler_class=QuietHandler)
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever,
                                  kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def request(self, path, *, fields=None, cookie=""):
        headers = {"Cookie": cookie}
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            if fields is None:
                connection.request("GET", path, headers=headers)
            else:
                headers["Content-Type"] = "application/x-www-form-urlencoded"
                connection.request("POST", path, body=urlencode(fields), headers=headers)
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read().decode()
        finally:
            connection.close()

    def session(self, username):
        code, headers, _ = self.request("/login", fields={
            "username": username, "password": f"{username}-pass"}, cookie="")
        self.assertEqual(code, 303)
        return headers["Set-Cookie"].split(";", 1)[0]


# --------------------------------------------------------------- P2-1 报错说人话

class TestHumanize(unittest.TestCase):
    """翻译层单测：数字要算出来，英文不能漏。"""

    def test_over_report_says_how_many_left(self):
        text = errors.humanize(ValueError(
            "Over-report rejected for work order WO1: qty=10.0, done=0.0, attempt=999.0"))
        self.assertIn("超量报工", text)
        self.assertIn("最多还能报 10", text)
        self.assertNotIn("Over-report", text)

    def test_stock_short_drops_float_noise(self):
        text = errors.humanize(ValueError(
            "Insufficient stock for item 20 in warehouse 1: "
            "current=150.0, available=150.0, delta=-9999.0"))
        self.assertIn("库存不足", text)
        self.assertIn("9999", text)
        self.assertNotIn(".0", text)

    def test_chinese_message_passes_through(self):
        self.assertEqual(errors.humanize(ValueError("金额不能为空")), "金额不能为空")

    def test_unknown_english_never_reaches_page(self):
        text = errors.humanize(ValueError("sqlite3.OperationalError: no such column: x"))
        self.assertEqual(text, errors.FALLBACK)
        self.assertNotIn("sqlite", text)


class TestErrorPage(HttpBase):
    def test_over_report_keeps_the_page(self):
        with closing(db.connect()) as conn, conn:
            order = mes.create_work_order(conn, self.finished["id"], qty=2, actor="prod1")
            mes.release_work_order(conn, order["id"], actor="prod1")
            mes.transition(conn, order["id"], "in_progress", actor="prod1")
        cookie = self.session("prod1")
        code, _, html = self.request("/mes", fields={
            "action": "report", "wo_id": str(order["id"]), "qty": "999", "hours": "1",
        }, cookie=cookie)
        self.assertEqual(code, 400)
        self.assertIn('role="alert"', html)
        self.assertIn("超量报工", html)
        self.assertIn("最多还能报 2", html)
        self.assertNotIn("Over-report rejected", html)
        # 不是一张空白报错页：原页面还在，工单列表仍可见
        self.assertIn("<main>", html)
        self.assertIn("工单", html)

    def test_receive_over_pending_is_chinese(self):
        cookie = self.session("wh1")
        code, _, html = self.request("/stock", fields={
            "action": "receive_production", "wo_id": str(self.work_order["id"]),
            "warehouse_id": str(self.warehouse["id"]), "qty": "99",
        }, cookie=cookie)
        self.assertEqual(code, 400)
        self.assertIn("入库数量超过待入库量", html)
        self.assertIn("还剩 10", html)
        self.assertNotIn("exceeds pending", html)

    def test_untranslatable_error_hides_stack(self):
        cookie = self.session("prod1")
        with patch.object(app.mes, "report", side_effect=ValueError("kernel panic 0xdeadbeef")):
            code, _, html = self.request("/mes", fields={
                "action": "report", "wo_id": str(self.work_order["id"]),
                "qty": "1", "hours": "1",
            }, cookie=cookie)
        self.assertEqual(code, 400)
        self.assertIn(errors.FALLBACK, html)
        self.assertNotIn("kernel panic", html)


# --------------------------------------------------------------- P2-2 金额字段名

class TestAmountYuan(HttpBase):
    def test_forms_name_the_unit(self):
        cookie = self.session("admin1")
        for path in ("/approvals", "/party?tab=ar", "/costs", "/oa"):
            with self.subTest(path=path):
                _, _, html = self.request(path, cookie=cookie)
                self.assertNotIn('name="amount_cents"', html, "元就是元，别叫 cents")
        _, _, html = self.request("/approvals", cookie=cookie)
        self.assertIn('name="amount_yuan"', html)

    def test_approval_yuan_is_stored_as_cents(self):
        cookie = self.session("admin1")
        code, _, _ = self.request("/approvals", fields={
            "action": "create_approval", "kind": "expense",
            "title": "差旅报销", "amount_yuan": "3200.50",
        }, cookie=cookie)
        self.assertEqual(code, 303)
        with closing(db.connect()) as conn:
            row = conn.execute(
                "SELECT amount_cents FROM approvals WHERE title = '差旅报销'"
            ).fetchone()
        self.assertEqual(row[0], 320050, "3200.50 元应存成 320050 分")


# --------------------------------------------------------------- P2-3 导航裁剪

class TestNavByRole(HttpBase):
    def test_warehouse_nav_drops_unrelated_modules(self):
        _, _, html = self.request("/", cookie=self.session("wh1"))
        for path in ("/sales", "/quotations", "/quality", "/party", "/costs", "/admin"):
            with self.subTest(path=path):
                self.assertNotIn(f'href="{path}"', html)
        for path in ("/stock", "/deliveries", "/purchase", "/stocktakes"):
            with self.subTest(path=path):
                self.assertIn(f'href="{path}"', html)

    def test_sales_keeps_stock_for_availability(self):
        _, _, html = self.request("/", cookie=self.session("sales1"))
        self.assertIn('href="/stock"', html)
        self.assertNotIn('href="/purchase"', html)
        self.assertNotIn('href="/finance"', html)

    def test_admin_still_sees_everything(self):
        _, _, html = self.request("/", cookie=self.session("admin1"))
        for path in ("/", "/sales", "/plans", "/mes", "/stocktakes", "/quality",
                     "/finance", "/party", "/bi", "/audit", "/import", "/admin"):
            with self.subTest(path=path):
                self.assertIn(f'href="{path}"', html)

    def test_unregistered_path_is_closed_by_default(self):
        self.assertTrue(accounts.can_see_module("admin", "/brand-new-page"))
        self.assertFalse(accounts.can_see_module("warehouse", "/brand-new-page"))
        self.assertTrue(accounts.can_see_module("warehouse", "/stock"))


# --------------------------------------------------------------- P2-4 卡点提示

class TestBlockers(HttpBase):
    @staticmethod
    def bar(html, cls="blockers"):
        """只取提示条本身：首页待办列表里也会出现同样的字样。"""
        start = html.find(f'<div class="{cls}"')
        if start < 0:
            return ""
        return html[start:html.find("</div>", start)]

    def test_warehouse_sees_finished_goods_waiting(self):
        _, _, html = self.request("/", cookie=self.session("wh1"))
        bar = self.bar(html)
        self.assertIn("待你处理", bar)
        self.assertIn("完工待入库", bar)
        self.assertIn('href="/stock"', bar)

    def test_blocker_disappears_after_receipt(self):
        with closing(db.connect()) as conn, conn:
            stock.receive_from_workorder(conn, self.work_order["id"],
                                         self.warehouse["id"], 10, actor="wh1")
        _, _, html = self.request("/", cookie=self.session("wh1"))
        self.assertNotIn("完工待入库", self.bar(html))

    def test_sales_sees_delivery_waiting_not_receipt(self):
        """过账是仓库的活儿，销售看到的是「等别人」，不该挂在「待你处理」里。"""
        _, _, html = self.request("/", cookie=self.session("sales1"))
        self.assertNotIn("发货单待过账", self.bar(html))
        waiting = self.bar(html, "blockers waiting")
        self.assertIn("发货单待过账", waiting)
        self.assertIn("完工待入库", waiting)


# --------------------------------------------------------------- P2-5 手动备份留痕

class TestManualBackup(HttpBase):
    def test_manual_backup_is_logged_and_shown(self):
        cookie = self.session("admin1")
        code, _, _ = self.request("/admin", fields={"action": "create_backup"}, cookie=cookie)
        self.assertEqual(code, 303)
        with closing(db.connect()) as conn:
            record = backup.latest_manual(conn)
        self.assertIsNotNone(record, "手动备份应当写进 backup_log")
        self.assertEqual(record["kind"], "manual")
        self.assertEqual(record["ok"], 1)
        _, _, html = self.request("/admin", cookie=cookie)
        self.assertIn("最近手动备份", html)
        self.assertIn(record["filename"], html)

    def test_auto_backup_status_untouched(self):
        """手动备份不该冒充自动备份：自动那条仍然「暂无记录」。"""
        cookie = self.session("admin1")
        self.request("/admin", fields={"action": "create_backup"}, cookie=cookie)
        with closing(db.connect()) as conn:
            self.assertEqual(backup.latest_status(conn)["last_backup"], None)


if __name__ == "__main__":
    unittest.main()


# --------------------------------------------------- P1-2 报表里的金额按角色

class TestBiAmount(HttpBase):
    """报表能进 ≠ 金额能看：仓管该看到数量，不该看到库存值多少钱。"""

    def test_warehouse_sees_quantity_without_money(self):
        _, _, html = self.request("/bi?view=inventory", cookie=self.session("wh1"))
        self.assertIn("库存金额", html, "指标本身还在")
        self.assertNotIn("¥", html, "仓管看到的报表里不该出现任何金额")
        self.assertIn("—", html, "金额位置显示破折号")

    def test_manager_still_sees_money(self):
        _, _, html = self.request("/bi?view=inventory", cookie=self.session("admin1"))
        self.assertIn("¥1,800.00", html, "管理层要看得到库存资金占用")

    def test_csv_export_follows_the_same_rule(self):
        code, _, body = self.request("/bi/export?view=inventory", cookie=self.session("wh1"))
        self.assertEqual(code, 200)
        self.assertNotIn("1800.00", body, "导出也不该把金额带出去")


# --------------------------------------------------- P1-3 待办只看自己的

class TestTodoScope(HttpBase):
    """「待办」页该是我的待办。别人的活儿可以看，但不能冒充成我的。"""

    @staticmethod
    def seed():
        with closing(db.connect()) as conn, conn:
            workflow.create_todo(conn, user_role="manager", title="经理专属待办ZZZ", actor="t")
            workflow.create_todo(conn, user_role="warehouse", title="仓管专属待办ZZZ", actor="t")
            workflow.create_todo(conn, user_role="quality", title="质检专属待办ZZZ", actor="t")

    def test_worker_defaults_to_own_role(self):
        self.seed()
        _, _, html = self.request("/todos", cookie=self.session("wh1"))
        self.assertIn("仓管专属待办ZZZ", html)
        self.assertNotIn("经理专属待办ZZZ", html, "仓管不该在待办里看到经理的活儿")
        self.assertNotIn("质检专属待办ZZZ", html)

    def test_worker_cannot_ask_for_all(self):
        self.seed()
        _, _, html = self.request("/todos?scope=all", cookie=self.session("wh1"))
        self.assertNotIn("经理专属待办ZZZ", html, "普通角色要「全部」也不给")

    def test_manager_can_switch_to_all(self):
        self.seed()
        _, _, html = self.request("/todos?scope=all", cookie=self.session("mgr1"))
        self.assertIn("经理专属待办ZZZ", html)
        self.assertIn("仓管专属待办ZZZ", html)

    def test_manager_default_is_still_own_role(self):
        self.seed()
        _, _, html = self.request("/todos", cookie=self.session("mgr1"))
        self.assertIn("经理专属待办ZZZ", html)
        self.assertNotIn("仓管专属待办ZZZ", html)

    def test_production_still_sees_legacy_planner_todos(self):
        """planner/finance 已并进 production/manager：老库里挂在这两个名下的待办不能被吞掉。"""
        with closing(db.connect()) as conn, conn:
            # 绕过新校验直接落库，模拟升级前的历史数据
            ts = db.now_iso()
            conn.execute(
                "INSERT INTO todos (user_role, title, ref_type, ref_id, status, "
                "created_at, done_at, updated_at) VALUES (?, ?, '', NULL, 'open', ?, NULL, ?)",
                ("planner", "计划员专属待办ZZZ", ts, ts),
            )
        _, _, html = self.request("/todos", cookie=self.session("prod1"))
        self.assertIn("计划员专属待办ZZZ", html)
        self.assertEqual(app.todo_roles("production"), ("production", "planner"))


# --------------------------------------------------- P1-4 页面准入（侧栏与直连一致）

class TestReadGuard(HttpBase):
    """侧栏藏了、地址还能进，比不藏更糟：用户以为隔离了，实际裸奔。"""

    def test_warehouse_cannot_open_sales(self):
        code, _, html = self.request("/sales", cookie=self.session("wh1"))
        self.assertEqual(code, 403)
        self.assertIn("无权", html)
        self.assertNotIn("SO2026", html, "403 页不该顺手把别人的单据吐出来")

    def test_sales_cannot_open_purchase(self):
        code, _, _ = self.request("/purchase", cookie=self.session("sales1"))
        self.assertEqual(code, 403)

    def test_quality_cannot_open_plans(self):
        code, _, _ = self.request("/plans", cookie=self.session("qa1"))
        self.assertEqual(code, 403)

    def test_own_module_still_opens(self):
        for user, path in (("wh1", "/stock"), ("sales1", "/sales"),
                           ("prod1", "/mes"), ("qa1", "/quality"),
                           ("buy1", "/purchase"), ("mgr1", "/finance")):
            with self.subTest(user=user, path=path):
                code, _, _ = self.request(path, cookie=self.session(user))
                self.assertEqual(code, 200)

    def test_detail_page_follows_its_module(self):
        # 环 4 的活儿归仓库，案件页对它开放；能不能推进由当前环负责人决定
        code, _, _ = self.request("/cases/1", cookie=self.session("wh1"))
        self.assertIn(code, (200, 404), "仓管是环4责任人，不该连案件都打不开")
        code, _, _ = self.request("/cases/1", cookie=self.session("qa1"))
        self.assertIn(code, (200, 404), "质检能进案件模块，明细至少不是 403")

    def test_print_follows_its_module(self):
        code, _, _ = self.request("/print/workorder/1", cookie=self.session("buy1"))
        self.assertEqual(code, 403, "采购不在工单模块，也不该能打印工单")


# --------------------------------------------------- P2-1 成功也要有反馈

class TestSuccessNotice(HttpBase):
    """失败有红条，成功什么都没有：用户只看到数字变了，会怀疑没存上、重复提交。"""

    def follow(self, code, headers, cookie):
        """成功后会种一个一次性记号，下一页读它并立刻作废。"""
        self.assertEqual(code, 303)
        set_cookie = headers.get("Set-Cookie", "")
        self.assertIn("mfg_flash=", set_cookie, "成功跳转要带上「刚做了什么」")
        flash = set_cookie.split("mfg_flash=", 1)[1].split(";", 1)[0]
        return self.request(headers["Location"], cookie=f"{cookie}; mfg_flash={flash}")

    def test_create_order_says_what_happened(self):
        cookie = self.session("sales1")
        code, headers, _ = self.request("/sales", fields={
            "action": "create_order", "customer_id": str(self.customer["id"]),
            "order_date": self.today, "due_date": self.today,
        }, cookie=cookie)
        _, _, html = self.follow(code, headers, cookie)
        self.assertIn("销售订单已建", html)
        self.assertIn('role="status"', html)

    def test_report_says_what_happened(self):
        with closing(db.connect()) as conn, conn:
            order = mes.create_work_order(conn, self.finished["id"], qty=3, actor="prod1")
            mes.release_work_order(conn, order["id"], actor="prod1")
            mes.transition(conn, order["id"], "in_progress", actor="prod1")
        cookie = self.session("prod1")
        code, headers, _ = self.request("/mes", fields={
            "action": "report", "wo_id": str(order["id"]), "qty": "1", "hours": "1",
        }, cookie=cookie)
        _, _, html = self.follow(code, headers, cookie)
        self.assertIn("报工已登记", html)

    def test_unknown_flash_is_ignored(self):
        cookie = self.session("sales1")
        _, _, html = self.request("/sales", cookie=f"{cookie}; mfg_flash=<script>")
        self.assertNotIn("<script>", html)
        self.assertNotIn("已保存", html)


# ------------------------------- P2-2~5 卡点语义、流程引导、入库不用手填

class TestFlowGuides(HttpBase):
    @staticmethod
    def bar(html, cls="blockers"):
        start = html.find(f'<div class="{cls}"')
        if start < 0:
            return ""
        return html[start:html.find("</div>", start)]

    def test_sales_sees_plan_as_someone_elses_job(self):
        """销售确认订单后，下一步是生产建计划，不该挂在销售的「待你处理」里。"""
        with closing(db.connect()) as conn, conn:
            order = sales.create_order(conn, self.customer["id"],
                                       order_date=self.today, due_date=self.today,
                                       actor="tester")
            sales.add_line(conn, order["id"], self.finished["id"], qty=1,
                           price_cents=100, actor="tester")
            sales.transition(conn, order["id"], "confirmed", actor="tester")
        _, _, html = self.request("/", cookie=self.session("sales1"))
        self.assertNotIn("待你处理", self.bar(html).replace("等别人", ""))
        waiting = self.bar(html, "blockers waiting")
        self.assertIn("等别人", waiting)
        self.assertIn("已确认待下达", waiting)

    def test_production_owns_the_plan_step(self):
        with closing(db.connect()) as conn, conn:
            order = sales.create_order(conn, self.customer["id"],
                                       order_date=self.today, due_date=self.today,
                                       actor="tester")
            sales.add_line(conn, order["id"], self.finished["id"], qty=1,
                           price_cents=100, actor="tester")
            sales.transition(conn, order["id"], "confirmed", actor="tester")
        _, _, html = self.request("/", cookie=self.session("prod1"))
        self.assertIn("已确认待下达", self.bar(html))

    def test_draft_work_order_shows_up_as_todo(self):
        with closing(db.connect()) as conn, conn:
            mes.create_work_order(conn, self.finished["id"], qty=2, actor="tester")
        _, _, html = self.request("/", cookie=self.session("prod1"))
        self.assertIn("工单待下达", self.bar(html))

    def test_create_from_plan_lists_only_released_and_unbuilt(self):
        with closing(db.connect()) as conn, conn:
            done = plan.create_plan(conn, item_id=self.finished["id"], qty=1,
                                    start_date=self.today, due_date=self.today, actor="t")
            plan.transition(conn, done["id"], "released", actor="t")
            plan.transition(conn, done["id"], "done", actor="t")
            ready = plan.create_plan(conn, item_id=self.finished["id"], qty=2,
                                     start_date=self.today, due_date=self.today, actor="t")
            plan.transition(conn, ready["id"], "released", actor="t")
            built = plan.create_plan(conn, item_id=self.finished["id"], qty=3,
                                     start_date=self.today, due_date=self.today, actor="t")
            plan.transition(conn, built["id"], "released", actor="t")
            mes.create_from_plan(conn, built["id"], actor="t")
        _, _, html = self.request("/mes", cookie=self.session("prod1"))
        self.assertIn(f'value="{ready["id"]}"', html)
        self.assertNotIn(f'value="{done["id"]}"', html, "已完成的计划不该还能建工单")
        self.assertNotIn(f'value="{built["id"]}"', html, "已经建过工单的计划不该再列")

    def test_receipt_without_qty_takes_all_pending(self):
        with closing(db.connect()) as conn, conn:
            order = mes.create_work_order(conn, self.finished["id"], qty=4, actor="t")
            mes.release_work_order(conn, order["id"], actor="t")
            mes.transition(conn, order["id"], "in_progress", actor="t")
            mes.report(conn, order["id"], qty=4, hours=1, actor="t")
        code, _, _ = self.request("/stock", fields={
            "action": "receive_production", "wo_id": str(order["id"]),
            "warehouse_id": str(self.warehouse["id"]), "qty": "",
        }, cookie=self.session("wh1"))
        self.assertEqual(code, 303, "数量留空就该按待入库量全收")
        with closing(db.connect()) as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM stock_moves WHERE ref_type = 'work_order' AND ref_id = ?",
                (order["id"],)).fetchone()
        self.assertEqual(row[0], 1)


# --------------------------------------- P2-6 质检关联改选单号，不再填内部 id

class TestQualityRef(HttpBase):
    """原来「关联类型」是自由文本、「关联编号」要填内部 id，检验员根本填不出来。"""

    def post(self, **fields):
        return self.request("/quality", fields={"action": "create_inspection",
                                                "kind": "ipqc",
                                                "item_id": str(self.finished["id"]),
                                                "qty": "1", "result": "pass",
                                                "inspector": "qa1", **fields},
                            cookie=self.session("qa1"))

    def last_inspection(self):
        with closing(db.connect()) as conn:
            return conn.execute(
                "SELECT ref_type, ref_id FROM inspections ORDER BY id DESC LIMIT 1"
            ).fetchone()

    def test_form_lists_document_numbers(self):
        _, _, html = self.request("/quality", cookie=self.session("qa1"))
        self.assertIn('name="ref"', html)
        self.assertNotIn('name="ref_id"', html, "不该再让人填内部 id")
        with closing(db.connect()) as conn:
            wo_no = conn.execute(
                "SELECT no FROM work_orders WHERE id = ?", (self.work_order["id"],)
            ).fetchone()[0]
        self.assertIn(f'value="work_order:{self.work_order["id"]}"', html)
        self.assertIn(wo_no, html, "选项上要看得见单号，不是 id")

    def test_choose_work_order_links_it(self):
        code, _, _ = self.post(ref=f'work_order:{self.work_order["id"]}')
        self.assertEqual(code, 303)
        row = self.last_inspection()
        self.assertEqual((row["ref_type"], row["ref_id"]),
                         ("work_order", self.work_order["id"]))

    def test_empty_ref_means_no_link(self):
        code, _, _ = self.post(ref="")
        self.assertEqual(code, 303)
        row = self.last_inspection()
        self.assertEqual((row["ref_type"], row["ref_id"]), ("", None))

    def test_bad_ref_is_chinese(self):
        code, _, html = self.post(ref="wo:1")
        self.assertEqual(code, 400)
        self.assertIn("关联单号无效", html)

    def test_list_is_capped(self):
        """真工厂里工单上千张：下拉每类只留最近 50 张，页面别被拖死。"""
        with closing(db.connect()) as conn, conn:
            for _ in range(app.REF_CHOICE_LIMIT + 5):
                mes.create_work_order(conn, self.finished["id"], qty=1, actor="t")
        _, _, html = self.request("/quality", cookie=self.session("qa1"))
        self.assertEqual(html.count('value="work_order:'), app.REF_CHOICE_LIMIT)

# ------------------------------------------- P2-8 盘点整单一次提交，不再一行一次

class TestStocktakeBatch(HttpBase):
    """一张盘点单 11 行，原来要提交 11 次；接真实仓库前必须改成一次提交。"""

    def counts_in_page(self, html, stocktake_id):
        return html.count(f'name="count_')

    def test_page_has_one_form_for_whole_sheet(self):
        with closing(db.connect()) as conn, conn:
            sheet = stock.create_stocktake(conn, self.warehouse["id"], actor="wh1")
        _, _, html = self.request("/stocktakes", cookie=self.session("wh1"))
        self.assertIn('value="set_counts"', html)
        self.assertNotIn('value="set_count"', html, "单行提交入口该退场了")
        self.assertEqual(html.count(f'name="stocktake_id" value="{sheet["id"]}"'), 1)
        self.assertGreaterEqual(html.count('name="count_'), len(sheet["lines"]))

    def test_save_all_lines_in_one_request(self):
        with closing(db.connect()) as conn, conn:
            sheet = stock.create_stocktake(conn, self.warehouse["id"], actor="wh1")
        fields = {"action": "set_counts", "stocktake_id": str(sheet["id"])}
        expected = {}
        for index, line in enumerate(sheet["lines"]):
            counted = db.round_qty(line["book_qty"] - (1 if index % 2 == 0 else 0))
            fields[f'count_{line["item_id"]}'] = str(counted)
            expected[line["item_id"]] = counted
        code, _, _ = self.request("/stocktakes", fields=fields, cookie=self.session("wh1"))
        self.assertEqual(code, 303)
        with closing(db.connect()) as conn:
            saved = {row["item_id"]: row["counted_qty"] for row in conn.execute(
                "SELECT item_id, counted_qty FROM stocktake_lines "
                "WHERE stocktake_id = ? AND deleted_at IS NULL", (sheet["id"],))}
        self.assertEqual(saved, expected)
        self.assertEqual(len(saved), len(sheet["lines"]), "一次请求就该把整张单填完")

    def test_blank_lines_stay_untouched(self):
        with closing(db.connect()) as conn, conn:
            sheet = stock.create_stocktake(conn, self.warehouse["id"], actor="wh1")
            first = sheet["lines"][0]
            stock.set_count(conn, sheet["id"], first["item_id"],
                            db.round_qty(first["book_qty"]), actor="wh1")
        second = sheet["lines"][1]
        code, _, _ = self.request("/stocktakes", fields={
            "action": "set_counts", "stocktake_id": str(sheet["id"]),
            f'count_{first["item_id"]}': "",
            f'count_{second["item_id"]}': str(db.round_qty(second["book_qty"])),
        }, cookie=self.session("wh1"))
        self.assertEqual(code, 303)
        with closing(db.connect()) as conn:
            kept = conn.execute(
                "SELECT counted_qty FROM stocktake_lines WHERE stocktake_id = ? AND item_id = ?",
                (sheet["id"], first["item_id"])).fetchone()[0]
            filled = conn.execute(
                "SELECT counted_qty FROM stocktake_lines WHERE stocktake_id = ? AND item_id = ?",
                (sheet["id"], second["item_id"])).fetchone()[0]
        self.assertEqual(kept, db.round_qty(first["book_qty"]), "空白的行不该被清零")
        self.assertEqual(filled, db.round_qty(second["book_qty"]))

    def test_empty_submit_is_chinese(self):
        with closing(db.connect()) as conn, conn:
            sheet = stock.create_stocktake(conn, self.warehouse["id"], actor="wh1")
        code, _, html = self.request("/stocktakes", fields={
            "action": "set_counts", "stocktake_id": str(sheet["id"]),
            f'count_{sheet["lines"][0]["item_id"]}': "",
        }, cookie=self.session("wh1"))
        self.assertEqual(code, 400)
        self.assertIn("没有填任何实盘数量", html)

    def test_bad_number_rolls_whole_batch_back(self):
        with closing(db.connect()) as conn, conn:
            sheet = stock.create_stocktake(conn, self.warehouse["id"], actor="wh1")
        first, second = sheet["lines"][0], sheet["lines"][1]
        code, _, _ = self.request("/stocktakes", fields={
            "action": "set_counts", "stocktake_id": str(sheet["id"]),
            f'count_{first["item_id"]}': "1",
            f'count_{second["item_id"]}': "-3",
        }, cookie=self.session("wh1"))
        self.assertEqual(code, 400)
        with closing(db.connect()) as conn:
            saved = [row[0] for row in conn.execute(
                "SELECT counted_qty FROM stocktake_lines WHERE stocktake_id = ?",
                (sheet["id"],))]
        self.assertEqual(saved, [None] * len(sheet["lines"]), "整批回滚，不能留半张盘点")

    def test_only_stock_role_can_submit(self):
        with closing(db.connect()) as conn, conn:
            sheet = stock.create_stocktake(conn, self.warehouse["id"], actor="wh1")
        code, _, _ = self.request("/stocktakes", fields={
            "action": "set_counts", "stocktake_id": str(sheet["id"]),
            f'count_{sheet["lines"][0]["item_id"]}': "1",
        }, cookie=self.session("sales1"))
        self.assertIn(code, (403, 400))
