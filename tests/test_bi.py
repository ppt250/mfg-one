"""经营分析报表（v0.7）的口径、权限与导出测试。

报表的特点是没有"自己的数据"——每个数字都必须能从源单据重算出来。
因此这些测试不复用页面的 mock，而是真的建单、收货、发货、报工、归集成本，
再用报表去读，确保报表和业务页说的是同一件事。
"""

from __future__ import annotations

import html as html_lib
import os
import re
import sys
import threading
import unittest
from contextlib import closing
from datetime import date, timedelta
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlencode
from wsgiref.simple_server import WSGIRequestHandler, make_server

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import accounts  # noqa: E402
import app  # noqa: E402
import bi  # noqa: E402
import db  # noqa: E402
import finance  # noqa: E402
import mdm  # noqa: E402
import mes  # noqa: E402
import quality  # noqa: E402
import sales  # noqa: E402
import stock  # noqa: E402


class QuietHandler(WSGIRequestHandler):
    def log_message(self, *_):
        pass


class ReportBase(unittest.TestCase):
    """建一套最小但完整的业务链：采购入库 → 生产 → 发货 → 应收 → 检验不合格。"""

    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = {"MFG_DB_PATH": os.path.join(directory.name, "bi.db")}
        patcher = patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        db.init_db()

        today = date.today()
        self.today = today.isoformat()
        self.month_start = today.replace(day=1).isoformat()

        with closing(db.connect()) as conn, conn:
            self.warehouse = mdm.create_warehouse(conn, "WH-01", "主仓", actor="tester")
            self.finished = mdm.create_item(conn, "FG-1", "成品", kind="finished",
                                           cost_cents=10000, actor="tester")
            self.raw = mdm.create_item(conn, "RM-1", "原料", kind="raw",
                                       cost_cents=200, actor="tester")
            self.supplier = mdm.create_partner(conn, "supplier", "S-1", "供应商", actor="tester")
            self.customer = mdm.create_partner(conn, "customer", "C-1", "客户", actor="tester")

            stock.post_move(conn, kind="in_prod", item_id=self.finished["id"],
                            warehouse_id=self.warehouse["id"], qty=20, actor="tester")
            stock.post_move(conn, kind="in_purchase", item_id=self.raw["id"],
                            warehouse_id=self.warehouse["id"], qty=100, actor="tester")

            order = sales.create_order(conn, self.customer["id"],
                                       order_date=self.today,
                                       due_date=(today + timedelta(days=20)).isoformat(),
                                       actor="tester")
            line = sales.add_line(conn, order["id"], self.finished["id"],
                                  qty=4, price_cents=15000, actor="tester")
            sales.transition(conn, order["id"], "confirmed", actor="tester")
            sales.transition(conn, order["id"], "planned", actor="tester")
            self.order = order
            delivery = sales.create_delivery(conn, order["id"],
                                             warehouse_id=self.warehouse["id"], actor="tester")
            sales.add_delivery_line(conn, delivery["id"], self.finished["id"], qty=4,
                                    sales_line_id=line["id"], actor="tester")
            sales.post_delivery(conn, delivery["id"],
                                warehouse_id=self.warehouse["id"], actor="tester")
            self.delivery = delivery

            report = mes.create_work_order(conn, self.finished["id"], qty=10, actor="tester")
            mes.release_work_order(conn, report["id"], actor="tester")
            mes.transition(conn, report["id"], "in_progress", actor="tester")
            mes.report(conn, report["id"], qty=10, hours=8, actor="tester")
            if conn.execute("SELECT status FROM work_orders WHERE id = ?",
                            (report["id"],)).fetchone()[0] != "completed":
                mes.transition(conn, report["id"], "completed", actor="tester")
            self.work_order = report
            self.cost = finance.compute_cost(conn, report["id"], actor="tester")

            self.inspection = quality.create_inspection(
                conn, "fqc", self.finished["id"], 10, "fail", inspector="检验员", actor="tester",
            )

            for name, role in (("admin1", "admin"), ("mgr1", "manager"), ("sales1", "sales"),
                               ("prod1", "production"), ("qa1", "quality"),
                               ("wh1", "warehouse"), ("buy1", "purchase")):
                accounts.create_user(conn, name, f"{name}-pass", role, name, "tester")


class TestRange(ReportBase):
    def test_default_range_is_current_month(self):
        self.assertEqual(bi.parse_range({}), (self.month_start, self.today))

    def test_presets(self):
        today = date(2026, 3, 15)
        self.assertEqual(bi.preset_range("month", today), ("2026-03-01", "2026-03-15"))
        self.assertEqual(bi.preset_range("last_month", today), ("2026-02-01", "2026-02-28"))
        self.assertEqual(bi.preset_range("quarter", today), ("2026-01-01", "2026-03-15"))
        self.assertEqual(bi.preset_range("year", today), ("2026-01-01", "2026-03-15"))
        self.assertEqual(bi.preset_range("12m", today)[0], "2025-03-01")

    def test_invalid_ranges_are_rejected(self):
        cases = (
            {"from": "2026-13-01"}, {"from": "2026/01/01"},
            {"from": "2026-05-02", "to": "2026-05-01"},
            {"from": "2015-01-01", "to": "2026-01-01"},
            {"range": "no_such_preset"},
        )
        for query in cases:
            with self.subTest(query=query), self.assertRaises(ValueError):
                bi.parse_range(query)

    def test_explicit_dates_win(self):
        self.assertEqual(bi.parse_range({"from": "2026-01-05", "to": "2026-01-20"}),
                         ("2026-01-05", "2026-01-20"))


class TestRoleMatrix(unittest.TestCase):
    def test_who_sees_what(self):
        readable = {
            "admin": {"overview", "sales", "cost", "inventory", "production", "quality"},
            "manager": {"overview", "sales", "cost", "inventory", "production", "quality"},
            "sales": {"sales", "inventory"},
            "production": {"inventory", "production", "quality"},
            "quality": {"inventory", "quality"},
            "warehouse": {"inventory"},
            "purchase": {"inventory"},
        }
        for role, views in readable.items():
            for view in bi.VIEW_KEYS:
                with self.subTest(role=role, view=view):
                    self.assertEqual(accounts.can_read_report(role, view), view in views)

    def test_report_readers_cover_every_view(self):
        self.assertEqual(set(accounts.REPORT_READERS), set(bi.VIEW_KEYS))

    def test_unknown_role_and_view(self):
        self.assertFalse(accounts.can_read_report(None, "overview"))
        self.assertFalse(accounts.can_read_report("intern", "overview"))
        self.assertFalse(accounts.can_read_report("admin", "nope"))


class TestReportNumbers(ReportBase):
    def report(self, view, query=None):
        start, end = bi.parse_range(query or {})
        with closing(db.connect()) as conn:
            return bi.report(conn, view, start, end)

    def test_overview_uses_source_documents(self):
        data = self.report("overview")
        kpi = {item["label"]: item["value"] for item in data["kpis"]}
        self.assertEqual(kpi["本期发货额"], 4 * 15000)
        self.assertEqual(kpi["本期新签订单"], 4 * 15000)
        self.assertEqual(kpi["应收余额"], 4 * 15000)
        self.assertEqual(kpi["其中逾期"], 0)
        # 库存：成品 20−4=16 台 ×100 元 + 原料 100 ×2 元
        self.assertEqual(kpi["库存资金占用"], 16 * 10000 + 100 * 200)
        self.assertEqual(kpi["在制工单"], 0)

    def test_aging_matches_finance_module(self):
        data = self.report("overview")
        with closing(db.connect()) as conn:
            expected = finance.aging(conn, "receivable")
        rows = data["tables"][0]["rows"]
        self.assertEqual([tuple(row) for row in rows],
                         [(bucket["label"], bucket["count"], bucket["cents"]) for bucket in expected])
        self.assertEqual(sum(row[2] for row in rows), 4 * 15000)

    def test_sales_report_totals(self):
        data = self.report("sales")
        kpi = {item["label"]: item["value"] for item in data["kpis"]}
        self.assertEqual(kpi["发货额"], 4 * 15000)
        self.assertEqual(kpi["发货单数"], 1)
        self.assertEqual(kpi["按期发货率"], 100.0)
        customer = data["tables"][0]["rows"][0]
        self.assertEqual(customer, ("客户", 1, 4 * 15000, 0))

    def test_cost_report_structure_stays_balanced(self):
        data = self.report("cost")
        kpi = {item["label"]: item["value"] for item in data["kpis"]}
        self.assertEqual(kpi["归集成本合计"], self.cost["total_cents"])
        self.assertEqual(kpi["材料"] + kpi["人工"] + kpi["制造费用"], kpi["归集成本合计"])
        self.assertEqual(kpi["成本覆盖率"], 100.0)
        row = data["tables"][0]["rows"][0]
        self.assertEqual(row[7], self.cost["total_cents"])

    def test_inventory_report_matches_balances(self):
        data = self.report("inventory")
        kpi = {item["label"]: item["value"] for item in data["kpis"]}
        self.assertEqual(kpi["库存金额"], 16 * 10000 + 100 * 200)
        self.assertEqual(sum(row[3] for row in data["tables"][0]["rows"]), kpi["库存金额"])
        self.assertEqual(kpi["缺货物料"], 0)

    def test_production_report_counts_completion(self):
        data = self.report("production")
        kpi = {item["label"]: item["value"] for item in data["kpis"]}
        self.assertEqual(kpi["开单工单"], 1)
        self.assertEqual(kpi["完工工单"], 1)
        self.assertEqual(kpi["报工工时"], 8)
        self.assertEqual(kpi["逾期未完工"], 0)

    def test_quality_report_reads_inspections(self):
        data = self.report("quality")
        kpi = {item["label"]: item["value"] for item in data["kpis"]}
        self.assertEqual(kpi["检验批数"], 1)
        self.assertEqual(kpi["合格率"], 0.0)
        self.assertEqual(kpi["新开案件"], 1)

    def test_data_quality_flags_uncosted_completion(self):
        with closing(db.connect()) as conn, conn:
            extra = mes.create_work_order(conn, self.finished["id"], qty=5, actor="tester")
            mes.release_work_order(conn, extra["id"], actor="tester")
            mes.transition(conn, extra["id"], "in_progress", actor="tester")
            mes.report(conn, extra["id"], qty=5, hours=1, actor="tester")
        with closing(db.connect()) as conn:
            quality_gate = bi.data_quality(conn)
        labels = {item["label"]: item["value"] for item in quality_gate["items"]}
        self.assertEqual(labels["完工但未归集成本"], 1)
        self.assertFalse(quality_gate["ok"])
        data = self.report("overview")
        self.assertEqual(data["quality"]["items"][0]["value"], 1)


class TestReportHttp(ReportBase):
    def setUp(self) -> None:
        super().setUp()
        self.server = make_server("127.0.0.1", 0, app.application, handler_class=QuietHandler)
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def login(self, username):
        code, headers, _ = self.request("/login", fields={
            "username": username, "password": f"{username}-pass"}, Cookie="")
        self.assertEqual(code, 303)
        return headers["Set-Cookie"].split(";", 1)[0]

    def request(self, path, *, fields=None, **headers):
        headers.setdefault("Cookie", getattr(self, "_cookie", ""))
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            if fields is None:
                connection.request("GET", path, headers=headers)
            else:
                headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
                connection.request("POST", path, body=urlencode(fields), headers=headers)
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read().decode()
        finally:
            connection.close()

    def session(self, username):
        self._cookie = self.login(username)
        return self._cookie

    def test_every_view_renders_with_notes(self):
        cookie = self.session("admin1")
        for view in bi.VIEW_KEYS:
            with self.subTest(view=view):
                code, _, html = self.request(f"/bi?view={view}", Cookie=cookie)
                self.assertEqual(code, 200)
                self.assertIn('class="kpi"', html)
                self.assertIn("口径说明", html)
                self.assertIn('href="/bi" aria-current=page', html)

    def test_default_view_follows_role(self):
        cases = {"sales1": "销售", "qa1": "质量", "wh1": "库存",
                 "prod1": "生产", "buy1": "库存", "admin1": "经营总览"}
        for username, heading in cases.items():
            with self.subTest(username=username):
                cookie = self.session(username)
                code, _, html = self.request("/bi", Cookie=cookie)
                self.assertEqual(code, 200)
                self.assertIn(f"报表 · {heading}", html)

    def test_forbidden_view_is_403(self):
        cookie = self.session("sales1")
        code, _, html = self.request("/bi?view=cost", Cookie=cookie)
        self.assertEqual(code, 403)
        self.assertIn("无权查看此报表", html)
        self.assertEqual(self.request("/bi/export?view=overview", Cookie=cookie)[0], 403)

    def test_unknown_view_and_bad_range_are_400(self):
        cookie = self.session("admin1")
        self.assertEqual(self.request("/bi?view=nope", Cookie=cookie)[0], 400)
        self.assertEqual(self.request("/bi?from=2026-13-01", Cookie=cookie)[0], 400)
        self.assertEqual(self.request("/bi?from=2026-02-02&to=2026-01-01", Cookie=cookie)[0], 400)

    def test_export_csv_carries_the_same_numbers(self):
        cookie = self.session("admin1")
        code, headers, body = self.request("/bi/export?view=sales", Cookie=cookie)
        self.assertEqual(code, 200)
        self.assertIn("text/csv", headers["Content-Type"])
        self.assertIn("attachment", headers["Content-Disposition"])
        self.assertTrue(body.lstrip("\ufeff").startswith("销售分析"))
        self.assertIn("客户排行", body)
        # 金额在 CSV 里是元、两位小数，可直接与页面金额对照
        self.assertIn("600.00", body)
        self.assertIn("发货单数", self.request("/bi?view=sales", Cookie=cookie)[2])

    def test_export_is_audited(self):
        cookie = self.session("admin1")
        self.assertEqual(self.request("/bi/export?view=sales", Cookie=cookie)[0], 200)
        with closing(db.connect()) as conn:
            rows = conn.execute(
                "SELECT actor, action, entity FROM audit_logs WHERE action = 'export'"
            ).fetchall()
        self.assertEqual([tuple(row) for row in rows], [("admin1", "export", "report")])

    def test_export_rejects_post(self):
        cookie = self.session("admin1")
        self.assertEqual(self.request("/bi/export?view=sales", fields={}, Cookie=cookie)[0], 405)


class TestDemoDataFromAdmin(ReportBase):
    """演示数据必须能从界面生成与清除——否则线上空库永远看不到报表长什么样。"""

    def setUp(self) -> None:
        super().setUp()
        self.server = make_server("127.0.0.1", 0, app.application, handler_class=QuietHandler)
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def request(self, path, *, fields=None, cookie=""):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=30)
        try:
            headers = {"Cookie": cookie}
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
            "username": username, "password": f"{username}-pass"})
        self.assertEqual(code, 303)
        return headers["Set-Cookie"].split(";", 1)[0]

    def test_admin_can_seed_and_purge(self):
        import demo_data

        cookie = self.session("admin1")
        code, headers, _ = self.request("/admin", fields={"action": "seed_demo_history"}, cookie=cookie)
        self.assertEqual((code, headers.get("Location")), (303, "/admin"))
        with closing(db.connect()) as conn:
            present = demo_data.present(conn)
            self.assertGreater(present["items"], 0)
            self.assertGreater(present["orders"], 0)
            self.assertEqual(demo_data.audit_invariants(conn), [])
            start, end = bi.parse_range({"range": "12m"})
            report = bi.report(conn, "sales", start, end)
            self.assertGreater({item["label"]: item["value"] for item in report["kpis"]}["发货额"], 0)

        code, _, html = self.request("/bi?view=overview&range=12m", cookie=cookie)
        self.assertEqual(code, 200)
        self.assertIn("清除演示数据", self.request("/admin", cookie=cookie)[2])

        code, _, body = self.request("/admin", fields={"action": "seed_demo_history"}, cookie=cookie)
        self.assertEqual(code, 400)
        self.assertIn("演示数据已存在", body)

        code, headers, _ = self.request("/admin", fields={"action": "purge_demo_history"}, cookie=cookie)
        self.assertEqual((code, headers.get("Location")), (303, "/admin"))
        with closing(db.connect()) as conn:
            self.assertEqual(demo_data.present(conn), {"items": 0, "orders": 0})
            self.assertEqual(demo_data.audit_invariants(conn), [])
            # 真实单据不能被连坐
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM sales_orders").fetchone()[0], 1)
        with closing(db.connect()) as conn:
            actions = {row[0] for row in conn.execute(
                "SELECT action FROM audit_logs WHERE entity = 'demo_data'")}
        self.assertEqual(actions, {"seed_demo", "purge_demo"})


class TestDrillDown(TestReportHttp):
    """报表钻取：点进去的那一页，笔数和金额必须和报表那一行完全一致。

    钻取最容易出的错不是链接断了，而是"点进去数不对"——报表按区间+不含取消算，
    落地页却按全部单据算。所以这里逐条比对，不只看 200。
    """

    def drill_hrefs(self, html_text, title):
        """取某张报表里带钻取的单元格：(href, 首列文本)。"""
        start = html_text.find(title)
        self.assertGreater(start, -1, f"报表里找不到「{title}」")
        segment = html_text[start:]
        return re.findall(r'<td><a class="drill" href="([^"]+)">([^<]+)</a></td>', segment)

    def total_cells(self, html_text):
        """主表合计行里的数字单元格，按顺序返回。"""
        match = re.search(r'<tr class="total">(.*?)</tr>', html_text, re.S)
        self.assertIsNotNone(match, "落地页没有合计行")
        return re.findall(r'<td class="num">([^<]+)</td>', match.group(1))

    def test_customer_rank_drill_reconciles(self):
        cookie = self.session("admin1")
        code, _, html = self.request("/bi?view=sales", Cookie=cookie)
        self.assertEqual(code, 200)
        links = self.drill_hrefs(html, "客户排行")
        self.assertTrue(links, "客户排行没有钻取链接")
        href, name = links[0]
        self.assertEqual(name, "客户")

        code, _, landed = self.request(html_lib.unescape(href), Cookie=cookie)
        self.assertEqual(code, 200)
        # 落地条要说清怎么筛的，并给还原入口
        self.assertIn("来自销售分析 · 客户排行", landed)
        self.assertIn("客户 客户", landed)
        self.assertIn('href="/sales"', landed)
        # 一张单 4 件 × 150 元 = 600 元，报表那一行也是这个数
        self.assertEqual(self.total_cells(landed)[:2], ["1", "600.00"])

    def test_aging_drill_reconciles_and_skips_empty_buckets(self):
        cookie = self.session("admin1")
        _, _, html = self.request("/bi?view=overview", Cookie=cookie)
        start = html.find("应收账龄")
        self.assertGreater(start, -1)
        segment = html[start:start + 2500]
        # 有笔数的桶才有链接，空桶不给死链接
        linked = re.findall(r'<a class="drill" href="([^"]+)">([^<]+)</a>', segment)
        self.assertEqual([label for _, label in linked], ["未到期"])

        code, _, landed = self.request(html_lib.unescape(linked[0][0]), Cookie=cookie)
        self.assertEqual(code, 200)
        self.assertIn("账龄 未到期", landed)
        # 金额 / 已收 / 未收：这笔应收未收 600 元
        self.assertEqual(self.total_cells(landed)[-1], "600.00")

    def test_work_order_drill_opens_that_row(self):
        cookie = self.session("admin1")
        wo_id = self.work_order["id"]
        code, _, landed = self.request(f"/mes?wo={wo_id}", Cookie=cookie)
        self.assertEqual(code, 200)
        self.assertIn('class="rec-detail open"', landed)
        self.assertIn(f"工单 {self.work_order['no']}", landed)
        # 钻进来只剩这一张：计数改由标题行的「全部」胶囊承担，卡片里那行「工单列表」已去掉
        self.assertIn('aria-current="page">全部<em>1</em>', landed)

    def test_work_order_drill_with_unknown_id_is_empty_not_error(self):
        cookie = self.session("admin1")
        code, _, landed = self.request("/mes?wo=999999", Cookie=cookie)
        self.assertEqual(code, 200)
        self.assertIn("不存在或已删除", landed)
        self.assertIn("没有匹配的工单", landed)

    def test_finance_drill_requires_finance_read_permission(self):
        cookie = self.session("sales1")
        code, _, html = self.request("/receivables?bucket=0", Cookie=cookie)
        self.assertEqual(code, 403)
        self.assertNotIn("来自经营总览 · 应收账龄", html)


if __name__ == "__main__":
    unittest.main()
