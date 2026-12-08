"""HTTP routes and field names for the application contract."""

import os
import threading
import unittest
from contextlib import ExitStack, closing
from datetime import date, timedelta
from html import escape
from html.parser import HTMLParser
from io import BytesIO
from zipfile import ZipFile
from tempfile import TemporaryDirectory
from http.client import HTTPConnection
from unittest.mock import patch
from urllib.parse import urlencode
from wsgiref.util import setup_testing_defaults
from wsgiref.simple_server import WSGIRequestHandler, make_server


import app


class FormNames(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.forms = []
        self.attributes = []
        self.current = None
        self.feed(html)

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        if tag == "form":
            self.attributes.append(attrs)
            self.current = {}
        elif self.current is not None and tag in ("input", "select", "textarea") and "name" in attrs:
            self.current[attrs["name"]] = attrs.get("value")

    def handle_endtag(self, tag):
        if tag == "form":
            self.forms.append(self.current)
            self.current = None


ITEM = dict(id=1, code="I-1", name="物料", spec="", material="", unit="件",
            kind="finished", drawing_no="", status="active", safety_stock=4)
ORDERS = [
    dict(id=1, no="SO-1", customer_name="客户", status="draft", order_date="2026-11-25", due_date="2026-11-30"),
    dict(id=2, no="SO-2", customer_name="客户", status="confirmed", order_date="2026-11-25", due_date="2026-11-30"),
    dict(id=3, no="SO-3", customer_name="客户", status="planned", order_date="2026-11-25", due_date="2026-11-30"),
]


CASE = dict(id=1, no="NC-1", title="案件", ring=1, status="open", owner="quality",
            cost_cents=0, source_inspection_id=1,
            events=[dict(ring=1, note="登记记录", actor="local", at="2026-11-25")])
MRP = dict(run_at="2026-11-25", bom_id=3, bom_version="v3",
           lines=[dict(item_code="MRP-1", item_name="原料", gross=3, on_hand=1,
                       shortage=2, suggested_purchase=2)])


class QuietHandler(WSGIRequestHandler):
    def log_message(self, *_):
        pass


class AppRoutes(unittest.TestCase):
    def setUp(self):
        mocks = ExitStack()
        self.addCleanup(mocks.close)
        env = {key: value for key, value in os.environ.items()
               if key not in ("MFG_AUTH_USER", "MFG_AUTH_PASS", "MFG_BACKUP_DIR")}
        mocks.enter_context(patch.dict(os.environ, env, clear=True))
        directory = mocks.enter_context(TemporaryDirectory())
        mocks.enter_context(patch.dict(os.environ, {
            "MFG_DB_PATH": f"{directory}/test.db",
            "MFG_AUTH_USER": "local", "MFG_AUTH_PASS": "local-pass",
        }))
        app.db.init_db()
        self.cookie = ""
        reads = {
            app.mes: {
                "list_work_orders": [dict(id=1, no="WO-1", item_name="物料", qty=2, done_qty=1,
                                          assignee="操作员", status="in_progress"),
                                     dict(id=2, no="WO-2", item_name="物料", qty=2, done_qty=0,
                                          assignee="", status="draft"),
                                     dict(id=3, no="WO-3", item_name="物料", qty=2, done_qty=0,
                                          assignee="", status="released")],
                "today_reported_qty": 1,
            },
            app.equipment: {
                "list_equipments": [dict(id=1, code="EQ-1", name="设备样例", status="in_use")],
                "list_checks": [dict(id=1, equipment_name="历史设备", check_date="2026-11-26",
                                     result="ng", note="异常样例")],
                "list_repairs": [
                    dict(id=1, equipment_id=1, equipment_name="历史设备", description="故障一", status="open"),
                    dict(id=2, equipment_id=1, equipment_name="历史设备", description="故障二", status="in_progress"),
                ],
            },
            app.audit: {"list_logs": [dict(created_at="2026-11-25", actor="local", action="update",
                                           entity="item", entity_id=1, before_json=None,
                                           after_json='{"name":"审计样例"}')]},
            app.mdm: {
                "list_items": [ITEM], "get_item": ITEM,
                "get_bom_tree": [dict(component_code="BOM-1", component_name="原料",
                                      qty_per=1, loss_rate=0)],
                # BOM 改成「生效版本 + 待审版本」两段读（v1.9），页面要的是这两份
                "get_latest_bom": dict(id=1, version="v1", status="active",
                                       updated_at="2026-11-25T09:00:00"),
                "get_pending_bom": None,
                "list_bom_versions": [dict(id=1, version="v1", status="active", line_count=1,
                                           submitted_by="", note="", decided_by="",
                                           decision_note="", decided_at=None,
                                           created_at="2026-11-25T09:00:00",
                                           updated_at="2026-11-25T09:00:00")],
                "get_bom_lines": [dict(id=1, component_item_id=2, component_code="BOM-1",
                                       component_name="原料", unit="件", qty_per=1,
                                       loss_rate=0)],
                "list_partners": [dict(id=1, kind="both", code="P-1", name="往来单位", contact="", phone="")],
                "list_warehouses": [dict(id=1, code="W-1", name="仓库")],
            },
            app.sales: {
                "list_orders": ORDERS, "get_order": {"lines": [
                    dict(id=1, item_id=1, item_code="SALE-1", item_name="物料", qty=2,
                         price_cents=125000, shipped_qty=0),
                ]},
                "list_quotations": [dict(id=index, no=f"QT-{index}", customer_id=1, customer_name="历史客户",
                                         status=state, converted_order_id=None)
                                    for index, state in enumerate(("accepted", "draft", "sent"), 1)],
                "get_quotation": {"lines": [dict(item_id=1, item_name="历史报价物料", qty=1, price_cents=100)]},
                "list_deliveries": [dict(id=1, no="DN-1", order_id=3, order_no="发货关联单号", status="draft")],
                "get_delivery": {"lines": [dict(item_id=1, sales_line_id=1, item_name="物料", qty=1)]},
            },
            app.plan: {
                "list_plans": [dict(id=1, no="PL-1", item_name="物料", status="draft",
                                    qty=2, start_date="2026-11-25", due_date="2026-11-30")],
                "get_latest_mrp": MRP,
            },
            app.purchase: {
                "list_orders": [
                    dict(id=1, no="PO-1", supplier_name="供应商", status="draft", order_date="2026-11-25"),
                    dict(id=2, no="PO-2", supplier_name="供应商", status="ordered", order_date="2026-11-25"),
                ],
                "get_order": {"lines": [
                    dict(id=1, item_code="I-1", item_name="物料", qty=2, price_cents=100,
                         received_qty=0, remaining_qty=2)
                ]},
            },
            app.quality: {
                "list_cases": [CASE], "get_case": CASE, "list_inspections": [
                    dict(id=1, no="QC-1", kind="iqc", item_id=1, item_name="物料", qty=1,
                         ref_type="purchase_order", ref_id=1,
                         result="fail", inspector="检验员"),
                ],
            },
            app.stock: {
                "stock_alerts": {"out_of_stock": [{"qty": 0}], "low_stock": [
                    dict(item_name="低库存样例", qty=1, safety_stock=2)
                ]},
                "lot_balances": [dict(item_name="物料", warehouse_code="W-1", warehouse_name="批次仓库", lot_no="LOT-1", qty=2)],
                "list_stocktakes": [dict(id=1, no="ST-1", warehouse_id=1, warehouse_name="历史仓库", status="counted")],
                "get_stocktake": {"lines": [dict(item_id=1, item_name="历史盘点物料", book_qty=3, counted_qty=2)]},
                "list_moves": [dict(no="MOVE-1", kind="in_purchase", item_name="物料",
                                    warehouse_name="仓库", qty=2, note="", item_id=1,
                                    ref_type="purchase_order", ref_id=1)],
                "list_balances": [dict(item_id=1, warehouse_id=1, item_name="余额样例", warehouse_name="仓库",
                                       qty=0, frozen_qty=0, available_qty=0)],
            },
            app.workflow: {
                "list_todos": [dict(id=1, title="待办", user_role="quality", ref_type="case", ref_id=1)],
                "list_approvals": [dict(id=1, kind="expense", title="审批", applicant="local",
                                        amount_cents=100, status="pending", approver=None)],
            },
            app.inbox: {"list_messages": [dict(id=1, title="消息", body="内容", to_role="quality", is_read=0,
                                               ref_type="case", ref_id=1)]},
        }
        for module, methods in reads.items():
            for method, result in methods.items():
                mocks.enter_context(patch.object(module, method, return_value=result))
        self.server = make_server("127.0.0.1", 0, app.application, handler_class=QuietHandler)
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

        self.cookie = self.login("local", "local-pass")
        with closing(app.db.connect()) as conn, conn:
            app.accounts.create_user(conn, "operator", "operator-pass", "admin", "操作员", "local")

    def login(self, username, password):
        code, headers, _ = self.request("/login", fields={
            "username": username, "password": password,
        }, Cookie="")
        self.assertEqual((code, headers.get("Location")), (303, "/"))
        return headers["Set-Cookie"].split(";", 1)[0]

    def request(self, path, *, fields=None, **headers):
        headers.setdefault("Cookie", self.cookie)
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

    def test_page_routes(self):
        for path in (
            "/", "/todos?role=quality", "/inbox", "/items", "/items/1", "/partners",
            "/warehouses", "/sales", "/plans", "/purchase", "/stock", "/quality", "/cases",
            "/cases/1", "/approvals", "/audit",
        ):
            with self.subTest(path=path):
                code, _, html = self.request(path)
                self.assertEqual(code, 200)
                self.assertIn("<main>", html)

    def test_v02_routes(self):
        for path in ("/mes", "/equipment", "/lots", "/stocktakes", "/quotations",
                     "/deliveries", "/lean"):
            with self.subTest(path=path):
                code, _, html = self.request(path)
                self.assertEqual(code, 200)
                self.assertIn(f'href="{path}" aria-current=page', html)
                self.assertEqual(self.request(path, Cookie="")[0], 302)
                self.assertEqual(self.request(path, Cookie=self.login("operator", "operator-pass"))[0], 200)

    def test_v02_post_actions(self):
        examples = (
            ("/mes", "report", "report", {"wo_id": "1", "qty": "2.5", "hours": "1.25"},
             {"wo_id": 1, "qty": 2.5, "hours": 1.25}),
            ("/stocktakes", "adjust", "adjust", {"stocktake_id": "1"}, {"stocktake_id": 1}),
            ("/quotations", "convert", "convert", {"quotation_id": "1"}, {"quotation_id": 1}),
            ("/deliveries", "post_delivery", "post_delivery", {"delivery_id": "1", "warehouse_id": "2"},
             {"delivery_id": 1, "warehouse_id": 2}),
        )
        for path, action, method, fields, expected in examples:
            module = {"/mes": app.mes, "/stocktakes": app.stock,
                      "/quotations": app.sales, "/deliveries": app.sales}[path]
            with self.subTest(path=path), patch.object(module, method) as operation:
                payload = dict(fields, action=action)
                self.assertEqual(self.request(path, fields=payload, Cookie="")[0], 302)
                operation.assert_not_called()
                cookie = self.login("operator", "operator-pass")
                code, headers, _ = self.request(path, fields=payload, Cookie=cookie)
                self.assertEqual((code, headers.get("Location")), (303, path))
                self.assertEqual(operation.call_args.kwargs, dict(expected, actor="operator"))

    def test_v02_pages_render_backing_data(self):
        for path, fragments in {
            "/mes": ("WO-1", 'value="report"'),
            "/equipment": ("EQ-1", "历史设备", "异常样例", 'id="equipment-check-1"',
                           'id="repair-1">故障一</span></td><td><span class="status t-warn">待处理</span>',
                           'id="repair-2">故障二</span></td><td><span class="status t-info">进行中</span>'),
            "/items": ("安全库存</th>", '<td class="num">4</td>'),
            "/lots": ("LOT-1", "批次仓库"),
            "/stocktakes": ('<tr class="difference">', 'value="adjust"', "历史仓库", "历史盘点物料"),
            "/quotations": ("QT-1", 'value="convert"', "历史客户", "历史报价物料"),
            "/deliveries": ("DN-1", "未发量", "发货关联单号", 'value="post_delivery"'),
            "/lean": ("低库存样例", "WO-1", "<dt>今日报工总量</dt><dd>1</dd>",
                      "<dt>待检</dt><dd>1</dd>"),
        }.items():
            with self.subTest(path=path):
                code, _, html = self.request(path)
                self.assertEqual(code, 200)
                for fragment in fragments:
                    self.assertIn(fragment, html)

    def test_post_forms_confirm_and_disable_submission(self):
        confirm_actions = {"adjust", "post_delivery", "cancel_delivery", "cancel_wo", "convert"}
        confirmed = set()
        paths = (*dict(app.NAV), "/items/1", "/cases/1")
        for path in paths:
            code, _, html = self.request(path)
            self.assertEqual(code, 200)
            parsed = FormNames(html)
            for attrs, fields in zip(parsed.attributes, parsed.forms):
                action = fields.get("action")
                with self.subTest(path=path, action=action):
                    if attrs["method"] == "get":
                        self.assertNotIn("onsubmit", attrs)
                        continue
                    handler = attrs.get("onsubmit", "")
                    self.assertIn(".disabled = true", handler)
                    needs_confirmation = action in confirm_actions or fields.get("to_status") == "cancelled"
                    self.assertEqual("confirm(" in handler, needs_confirmation)
                    if needs_confirmation:
                        self.assertLess(handler.index("confirm("), handler.index(".disabled = true"))
                        confirmed.add(action)
        self.assertEqual(confirmed, confirm_actions | {"transition_sales"})

    def test_edit_safety_stock(self):
        with patch.object(app.mdm, "update_item", autospec=True) as update:
            code, headers, _ = self.request("/items/1", fields={
                "action": "update_safety_stock", "safety_stock": "4",
            })
            self.assertEqual((code, headers.get("Location")), (303, "/items/1"))
            self.assertEqual(update.call_args.args[1:], (1,))
            self.assertEqual(update.call_args.kwargs, {"actor": "local", "safety_stock": 4})

    def test_session_login_route(self):
        code, headers, _ = self.request("/", Cookie="")
        self.assertEqual((code, headers.get("Location")), (302, "/login"))
        self.assertEqual(self.request("/login", Cookie="")[0], 200)
        code, headers, body = self.request("/login", fields={
            "username": "operator", "password": "wrong",
        }, Cookie="")
        self.assertEqual(code, 200)
        self.assertIn('role="alert"', body)
        self.assertNotIn("Set-Cookie", headers)
        code, headers, _ = self.request("/login", fields={
            "username": "operator", "password": "operator-pass",
        }, Cookie="")
        self.assertEqual((code, headers.get("Location")), (303, "/"))
        for attribute in ("HttpOnly", "Path=/", "Max-Age=604800"):
            self.assertIn(attribute, headers["Set-Cookie"])
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        code, _, body = self.request(headers["Location"], Cookie=cookie)
        self.assertEqual(code, 200)
        self.assertIn("操作员", body)
        code, headers, _ = self.request("/logout", fields={}, Cookie=cookie)
        self.assertEqual((code, headers.get("Location")), (303, "/login"))
        self.assertEqual(self.request("/", Cookie=cookie)[0], 302)

    def test_existing_account_with_incomplete_bootstrap_configuration(self):
        for config in (
            {"MFG_AUTH_USER": "operator"},
            {"MFG_AUTH_PASS": "secret"},
            {"MFG_AUTH_USER": "", "MFG_AUTH_PASS": "secret"},
            {"MFG_AUTH_USER": "operator", "MFG_AUTH_PASS": ""},
            {"MFG_AUTH_USER": "", "MFG_AUTH_PASS": ""},
        ):
            with self.subTest(config=config), patch.dict(os.environ, config):
                code, _, html = self.request("/approvals")
                self.assertEqual(code, 200)
                self.assertIn('<div class="who-name">local</div>', html)
                self.assertNotIn('name="applicant"', html)

    def test_populated_result_rows(self):
        for path, cells in {
            "/items/1": ("<td>BOM-1</td>",),
            "/sales": ("<td>SALE-1</td>", '<td class="num">1,250.00</td>'),
            "/plans": ("<td>MRP-1</td>",),
            "/stock": ("<td>MOVE-1</td>", "<td>余额样例</td>"),
            "/quality": ('<span id="inspection-1">QC-1</span>', '<a href="/cases/1">NC-1</a>'),
            "/cases/1": ("登记记录</td>",),
            "/audit": ("<pre>" + escape('{"name":"审计样例"}') + "</pre>",),
        }.items():
            with self.subTest(path=path):
                code, _, html = self.request(path)
                self.assertEqual(code, 200)
                for cell in cells:
                    self.assertIn(cell, html)

    def test_case_current_ring_is_highlighted(self):
        for ring, state, label in ((2, "open", "判问题"), (8, "closed", "关闭")):
            with self.subTest(ring=ring):
                app.quality.get_case.return_value = dict(CASE, ring=ring, status=state)
                code, _, html = self.request("/cases/1")
                self.assertEqual(code, 200)
                self.assertEqual(html.count('<li aria-current="step">'), 1)
                self.assertIn(f'<li aria-current="step">{label}</li>', html)
                self.assertIn('li[aria-current="step"]{color:var(--accent);', html)
                self.assertIn("--accent:#4f5bd5", html)

    def test_mrp_bom_version(self):
        code, _, html = self.request("/plans")
        self.assertEqual(code, 200)
        self.assertIn("<h2>MRP · BOM 版本 v3 · 2026-11-25</h2>", html)
        for legacy in (dict(run_at=MRP["run_at"], lines=MRP["lines"]),
                       dict(MRP, bom_id=None, bom_version=None)):
            with self.subTest(legacy=legacy):
                app.plan.get_latest_mrp.return_value = legacy
                code, _, html = self.request("/plans")
                self.assertEqual(code, 200)
                self.assertIn("<h2>MRP · 2026-11-25</h2>", html)
                self.assertIn("<td>MRP-1</td>", html)

    def test_dashboard_stockout_label_and_threshold(self):
        code, _, html = self.request("/")
        self.assertEqual(code, 200)
        self.assertIn('<span>缺货物料</span><b>1<em>项</em></b>', html)
        self.assertIn('<span>低库存</span><b>1<em>项</em></b>', html)
        app.stock.stock_alerts.assert_called_once()

    def test_not_found(self):
        app.mdm.get_item.return_value = None
        app.quality.get_case.return_value = None
        for path, message in (("/unknown", "页面不存在"), ("/items/1", "物料不存在"),
                              ("/cases/1", "案件不存在")):
            with self.subTest(path=path):
                code, _, html = self.request(path)
                self.assertEqual(code, 404)
                self.assertIn(message, html)

    def test_html_escaping(self):
        name = '<script>alert("样例")</script>&'
        item = dict(ITEM, name=name)
        app.mdm.list_items.return_value = [item]
        app.mdm.get_item.return_value = item
        for path in ("/items", "/items/1"):
            with self.subTest(path=path):
                code, _, html = self.request(path)
                self.assertEqual(code, 200)
                self.assertIn(escape(name), html)
                self.assertNotIn(name, html)

    def test_data_value_error_renders_alert(self):
        message = '状态 <无效>'
        with patch.object(app.sales, "transition", side_effect=ValueError(message)):
            code, _, html = self.request("/sales", fields={
                "action": "transition_sales", "order_id": "1", "to_status": "planned",
            })
        self.assertEqual(code, 400)
        self.assertIn(f'<p role="alert">{escape(message)}</p>', html)

    def test_sales_order_shipping_requires_delivery_post(self):
        with patch.object(app.sales, "transition", autospec=True) as transition:
            code, _, html = self.request("/sales", fields={
                "action": "transition_sales", "order_id": "3", "to_status": "shipped",
            })
            self.assertEqual(code, 400)
            self.assertIn("请通过发货单过账", html)
            transition.assert_not_called()

    def test_form_post_routes(self):
        for (route, action), (_, module, operation, fields) in app.POST_ACTIONS.items():
            path = route.replace(":id", "1")
            with self.subTest(path=path, action=action):
                with patch.object(module, operation, autospec=True), patch.object(
                    app.routing, "list_steps", return_value=[{"id": 1}],
                ):
                    code, headers, _ = self.request(path, fields={
                        # ref 是「类型:编号」，塞个 "1" 不可能解析，这里给空表示不关联
                        "action": action, **dict.fromkeys(fields, "1"), "ref": "",
                    })
                self.assertEqual((code, headers.get("Location")), (303, path))
        with patch.object(app.quality, "advance_case", autospec=True):
            code, headers, _ = self.request("/cases/1", fields={"action": "advance_case", "note": ""})
        self.assertEqual((code, headers.get("Location")), (303, "/cases/1"))

    def test_optional_form_fields_may_be_omitted(self):
        cases = (
            ("/items", "create_item", app.mdm, "create_item",
             dict(code="I-2", name="样例", unit="件", kind="raw"),
             dict(spec="", material="", drawing_no="", status="")),
            ("/partners", "create_partner", app.mdm, "create_partner",
             dict(kind="customer", code="P-2", name="样例"), dict(contact="", phone="")),
            ("/plans", "create_plan", app.plan, "create_plan",
             dict(item_id=1, qty=2.5, start_date="2026-11-25", due_date="2026-11-30"),
             dict(sales_order_id=None)),
            ("/quality", "create_inspection", app.quality, "create_inspection",
             dict(kind="iqc", item_id=1, qty=2.5, result="pass", inspector="local"),
             dict(ref_type="", ref_id=None)),
        )
        for path, action, module, operation, required, optional in cases:
            with self.subTest(path=path), patch.object(module, operation, autospec=True) as write:
                code, headers, _ = self.request(path, fields=dict(required, action=action))
                self.assertEqual((code, headers.get("Location")), (303, path))
                write.assert_called_once()
                self.assertEqual(write.call_args.kwargs, dict(required, **optional, actor="local"))
        with patch.object(app.quality, "advance_case", autospec=True) as advance:
            code, headers, _ = self.request("/cases/1", fields={"action": "advance_case"})
            self.assertEqual((code, headers.get("Location")), (303, "/cases/1"))
            self.assertEqual(advance.call_args.args[1:], (1, ""))

    def test_missing_required_field_returns_bad_request(self):
        with patch.object(app.mdm, "create_item", autospec=True) as create:
            code, _, html = self.request("/items", fields={
                "action": "create_item", "code": "I-2", "unit": "件", "kind": "raw",
            })
        self.assertEqual(code, 400)
        self.assertIn('<p role="alert">缺少字段 name</p>', html)
        create.assert_not_called()

    def test_form_content_type(self):
        for media_type, expected in (
            ("application/x-www-form-urlencoded; charset=UTF-8", 303),
            ("Application/X-WWW-Form-Urlencoded  ; charset=UTF-8", 303),
            ("application/json", 400),
        ):
            with self.subTest(media_type=media_type):
                with patch.object(app.mdm, "create_warehouse", autospec=True) as create:
                    code, _, html = self.request(
                        "/warehouses", fields=dict(action="create_warehouse", code="W-2", name="样例"),
                        **{"Content-Type": media_type},
                    )
                self.assertEqual(code, expected)
                if expected == 303:
                    create.assert_called_once()
                else:
                    self.assertIn('<p role="alert">无效表单格式</p>', html)
                    create.assert_not_called()

    def test_post_to_read_only_routes(self):
        for path in ("/", "/cases", "/audit", "/lots", "/lean"):
            with self.subTest(path=path):
                code, headers, _ = self.request(path, fields={})
                self.assertEqual((code, headers.get("Allow")), (405, "GET"))

    def test_form_field_names(self):
        expected = {
            "/mes": {
                "create_from_plan": "plan_id", "release_wo": "wo_id assignee",
                "start_wo": "wo_id", "report": "wo_id qty hours", "cancel_wo": "wo_id",
            },
            "/equipment": {
                "create_equipment": "code name workshop status", "create_check": "equipment_id check_date result note",
                "create_repair": "equipment_id description", "start_repair": "repair_id", "close_repair": "repair_id",
            },
            "/stocktakes": {
                # 实盘录入改成整单一次提交（count_<item_id> 动态字段），
                # 字段名随行数变，不在这张静态表里断言；见 TestStocktakeBatch。
                "create_stocktake": "warehouse_id", "adjust": "stocktake_id",
            },
            "/quotations": {
                "create_quotation": "customer_id", "add_quotation_line": "quotation_id item_id qty price_yuan",
                "transition_quotation": "quotation_id to_status", "convert": "quotation_id",
            },
            "/deliveries": {
                "create_delivery": "order_id", "add_delivery_line": "delivery_id item_id sales_line_id qty",
                "post_delivery": "delivery_id warehouse_id", "cancel_delivery": "delivery_id",
            },
            "/todos": {"done_todo": "todo_id scope"},
            "/inbox": {"mark_read": "message_id role"},
            "/items": {"create_item": "code name spec material unit kind drawing_no status safety_stock"},
            "/items/1": {"update_safety_stock": "safety_stock"},
            "/partners": {"create_partner": "kind code name contact phone"},
            "/warehouses": {"create_warehouse": "code name"},
            "/sales": {
                "create_order": "customer_id order_date due_date",
                "add_sales_line": "order_id item_id qty price_yuan",
                "transition_sales": "order_id to_status",
            },
            "/plans": {
                "create_plan": "sales_order_id item_id qty start_date due_date",
                "run_mrp": "plan_id", "release_plan": "plan_id",
            },
            "/purchase": {
                "create_purchase": "supplier_id order_date",
                "add_purchase_line": "order_id item_id qty price_yuan",
                "order_purchase": "order_id to_status", "receive": "po_line_id qty warehouse_id",
            },
            "/stock": {
                "freeze": "item_id warehouse_id lot_no qty note",
                "issue_to_workorder": "wo_id item_id warehouse_id lot_no qty",
                "return_from_workorder": "wo_id item_id warehouse_id lot_no qty",
            },
            "/quality": {"create_inspection": "kind ref item_id qty result inspector"},
            "/cases/1": {"advance_case": "note", "freeze_for_case": "item_id warehouse_id lot_no qty"},
            "/approvals": {
                "create_approval": "kind title amount_yuan",
                "decide_approval": "id approve",
            },
        }
        expected["/purchase"]["receive"] += " lot_no"
        for path, actions in expected.items():
            code, _, html = self.request(path)
            self.assertEqual(code, 200)
            forms = FormNames(html).forms
            for action, names in actions.items():
                with self.subTest(path=path, action=action):
                    self.assertTrue(any(
                        form.get("action") == action and set(names.split()) | {"action"} == form.keys()
                        for form in forms
                    ))
            if path == "/inbox":
                self.assertTrue(any("role" in form and "action" not in form for form in forms))


class AppBusinessFlows(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {
            "MFG_DB_PATH": f"{directory}/test.db", "MFG_AUTH_USER": "", "MFG_AUTH_PASS": "",
            "MFG_BACKUP_DIR": "",
        }))
        self.conn = self.enterContext(closing(app.db.connect()))
        app.db.init_db(self.conn)
        with self.conn:
            item = app.mdm.create_item(self.conn, "TEST-I", "物料", kind="finished")
            customer = app.mdm.create_partner(self.conn, "customer", "TEST-C", "客户")
            warehouse = app.mdm.create_warehouse(self.conn, "TEST-W", "仓库")
            app.stock.post_move(self.conn, "in_prod", item["id"], warehouse["id"], 10)
        self.cookie = ""
        code, headers, _ = self.request("/setup", {
            "username": "local", "password": "local-pass", "display_name": "测试管理员",
        })
        self.assertEqual((code, headers.get("Location")), ("303 See Other", "/login"))
        self.cookie = self.login("local", "local-pass")
        self.item_id = item["id"]
        self.customer_id = customer["id"]
        self.warehouse_id = warehouse["id"]

    def login(self, username, password):
        code, headers, _ = self.request("/login", {
            "username": username, "password": password,
        }, cookie="")
        self.assertEqual((code, headers.get("Location")), ("303 See Other", "/"))
        return headers["Set-Cookie"].split(";", 1)[0]

    def request(self, path, fields=None, *, cookie=None, binary=False, multipart=None):
        environ = {}
        setup_testing_defaults(environ)
        environ["PATH_INFO"], _, environ["QUERY_STRING"] = path.partition("?")
        environ["HTTP_COOKIE"] = self.cookie if cookie is None else cookie
        if fields is not None:
            payload = urlencode(fields).encode()
            environ.update(REQUEST_METHOD="POST", CONTENT_LENGTH=str(len(payload)),
                           CONTENT_TYPE="application/x-www-form-urlencoded")
            environ["wsgi.input"] = BytesIO(payload)
        if multipart is not None:
            environ.update(REQUEST_METHOD="POST", CONTENT_LENGTH=str(len(multipart)),
                           CONTENT_TYPE="multipart/form-data; boundary=test-boundary")
            environ["wsgi.input"] = BytesIO(multipart)
        result = {}

        def start_response(status, headers):
            result.update(status=status, headers=dict(headers))

        body = b"".join(app.application(environ, start_response))
        if not binary:
            body = body.decode()
        return result["status"], result["headers"], body

    def submit(self, path, action, **fields):
        status, headers, body = self.request(path, dict(fields, action=action))
        self.assertEqual(status, "303 See Other", body)
        self.assertEqual(headers["Location"], path)

    def reject(self, path, action, message, **fields):
        status, _, body = self.request(path, dict(fields, action=action))
        self.assertEqual(status, "400 Bad Request", body)
        self.assertIn('role="alert"', body)
        self.assertIn(message, body)

    def upload_import(self, contents, *, cookie=None):
        payload = (
            b'--test-boundary\r\nContent-Disposition: form-data; name="kind"\r\n\r\nitems'
            b'\r\n--test-boundary\r\nContent-Disposition: form-data; name="file"; '
            b'filename="../../items.csv"\r\nContent-Type: application/octet-stream\r\n\r\n'
            + contents + b'\r\n--test-boundary--\r\n'
        )
        return self.request("/import", multipart=payload, cookie=cookie)

    def test_print_documents(self):
        with self.conn:
            sales = app.sales
            oid = sales.create_order(self.conn, self.customer_id)["id"]
            line = sales.add_line(self.conn, oid, self.item_id, qty=11, price_cents=100)
            sales.transition(self.conn, oid, "confirmed")
            sales.transition(self.conn, oid, "planned")
            delivery = sales.create_delivery(self.conn, oid)
            sales.add_delivery_line(self.conn, delivery["id"], self.item_id, 11, sales_line_id=line["id"])
            app.stock.post_move(self.conn, "in_prod", self.item_id, self.warehouse_id, 1, lot_no="SHIP-LOT")
            draft_delivery = sales.create_delivery(self.conn, oid)
            cancelled_delivery = sales.create_delivery(self.conn, oid)
            sales.cancel_delivery(self.conn, cancelled_delivery["id"])
            sales.post_delivery(self.conn, delivery["id"], self.warehouse_id)
            app.mdm.update_item(self.conn, self.item_id, drawing_no="DWG-42", drawing_version="D1")
            app.routing.upsert_routing(self.conn, self.item_id, "R1")
            app.routing.add_step(self.conn, self.item_id, "车削")
            workorder = app.mes.create_work_order(self.conn, self.item_id, 2)
            app.mdm.update_item(self.conn, self.item_id, drawing_version="D2")
            app.routing.upsert_routing(self.conn, self.item_id, "R2")
            inspection = app.quality.create_inspection(self.conn, "fqc", self.item_id, 2, "pass", "检验人")
            supplier = app.mdm.create_partner(self.conn, "supplier", "TEST-P", "测试供应商")
            purchase = app.purchase.create_order(self.conn, supplier["id"], "2026-11-26")
            app.purchase.add_line(self.conn, purchase["id"], self.item_id, qty=1.5, price_cents=101)

        with patch.dict(os.environ, {"MFG_COMPANY_NAME": "甲 & 乙"}):
            for kind, record, source, fields in (
                ("delivery", delivery, "/deliveries", ("SHIP-LOT", "合计", "11.0", "签收签字", "客户", "仓库")),
                ("workorder", workorder, "/mes", ("DWG-42", "D1", "R1", "车削", "实作数量")),
                ("inspection", inspection, "/quality", ("检验人", "处置意见")),
                ("purchase", purchase, "/purchase", ("测试供应商", "2026-11-26", "合计金额", "1.52")),
            ):
                with self.subTest(kind=kind):
                    path = f"/print/{kind}/{record['id']}"
                    code, _, body = self.request(path)
                    self.assertEqual(code, "200 OK", body)
                    for value in (record["no"], "@media print", "甲 &amp; 乙", *fields):
                        self.assertIn(value, body)
                    self.assertNotIn("<nav", body)
                    if kind == "workorder":
                        self.assertNotIn("D2", body)
                        self.assertNotIn("R2", body)
                    self.assertIn(f'href="{path}">打印</a>', self.request(source)[2])
                    code, headers, _ = self.request(path, cookie="")
                    self.assertEqual((code, headers.get("Location")), ("302 Found", "/login"))
                    self.assertEqual(self.request(path, {})[0], "405 Method Not Allowed")
                    self.assertEqual(self.request(f"/print/{kind}/999")[0], "404 Not Found")

        for kind, record, label in (
            ("delivery", draft_delivery, "草稿"),
            ("delivery", cancelled_delivery, "已取消"),
            ("delivery", delivery, None),
            ("workorder", workorder, "草稿"),
            ("purchase", purchase, "草稿"),
            ("inspection", inspection, None),
        ):
            with self.subTest(kind=kind, label=label):
                code, _, body = self.request(f"/print/{kind}/{record['id']}")
                self.assertEqual(code, "200 OK")
                header = body.split("</header>", 1)[0]
                if label:
                    self.assertIn(f"状态：{label}", header)
                else:
                    self.assertNotIn("状态：", body)

        with patch.dict(os.environ, {"MFG_COMPANY_NAME": ""}):
            body = self.request(f"/print/delivery/{delivery['id']}")[2]
        self.assertIn("<h1>送货单</h1>", body)
        self.assertNotIn('class="company"', body)

    def test_health_without_login(self):
        code, headers, body = self.request("/health", cookie="")
        self.assertEqual(code, "200 OK")
        self.assertEqual(headers["Content-Type"], "text/plain; charset=utf-8")
        self.assertEqual(body, "ok\n")
        with patch.object(app.db, "connect", side_effect=app.sqlite3.OperationalError("/private/path")):
            code, headers, body = self.request("/health", cookie="")
        self.assertEqual(code, "503 Service Unavailable")
        self.assertEqual(headers["Content-Type"], "text/plain; charset=utf-8")
        self.assertNotIn("/private/path", body)
        self.assertEqual(self.request("/health", {}, cookie="")[0], "405 Method Not Allowed")

    def test_admin_lists_downloads_and_restores_automatic_backup(self):
        path = app.save_backup(self.conn, app.backup_directory(), prefix="auto")
        code, _, body = self.request("/admin")
        self.assertEqual(code, "200 OK")
        self.assertIn(f"/admin?download={path.name}", body)
        code, _, data = self.request(f"/admin?download={path.name}", binary=True)
        self.assertEqual(code, "200 OK")
        self.assertEqual(data, path.read_bytes())
        code, headers, _ = self.request("/admin", {"action": "restore_backup", "name": path.name})
        self.assertEqual((code, headers.get("Location")), ("303 See Other", "/login?restored=1"))

    def test_admin_automatic_backup_status(self):
        empty = {"last_backup": None, "last_drill": None}
        with patch.object(app.backup, "latest_status", return_value=empty, create=True), \
                patch.object(app.backup, "latest_manual", return_value=None, create=True):
            code, _, body = self.request("/admin")
        self.assertEqual(code, "200 OK")
        self.assertIn("备份与演练状态", body)
        # 手动 / 自动 / 演练三块各一条空态：手动备份不该藏在自动备份里
        self.assertIn("最近手动备份", body)
        self.assertEqual(body.count("暂无记录"), 3)

        recorded = {
            "last_backup": dict(at="2026-11-26T01:00:00", filename="auto-test.db", size=12345,
                                ok=1, detail="备份成功摘要"),
            "last_drill": dict(at="2026-11-26T02:00:00", ok=0, detail="演练 <失败>"),
        }
        with patch.object(app.backup, "latest_status", return_value=recorded, create=True), \
                patch.object(app.backup, "latest_manual", return_value=None, create=True):
            code, _, body = self.request("/admin")
        self.assertEqual(code, "200 OK")
        for value in ("2026-11-26T01:00:00", "auto-test.db", "12345", "成功",
                      "2026-11-26T02:00:00", "演练 &lt;失败&gt;"):
            self.assertIn(value, body)
        self.assertNotIn("备份成功摘要", body)

    def test_admin_backup_details_only_show_on_failure(self):
        records = {
            "last_backup": dict(at="2026-11-26T01:00:00", filename="auto-test.db", size=0,
                                ok=0, detail="备份 <失败>"),
            "last_drill": dict(at="2026-11-26T02:00:00", ok=1, detail="演练成功摘要"),
        }
        with patch.object(app.backup, "latest_status", return_value=records):
            code, _, body = self.request("/admin")
        self.assertEqual(code, "200 OK")
        self.assertIn("备份 &lt;失败&gt;", body)
        self.assertNotIn("演练成功摘要", body)

    def test_import_access_and_templates(self):
        self.assertEqual(self.request("/import", cookie="")[0], "302 Found")
        app.accounts.create_user(self.conn, "store", "store-pass", "warehouse", "仓管", "local")
        cookie = self.login("store", "store-pass")
        self.assertNotIn('href="/import"', self.request("/", cookie=cookie)[2])
        self.assertEqual(self.request("/import?template=items", cookie=cookie)[0], "403 Forbidden")
        self.assertEqual(self.upload_import(b"bad", cookie=cookie)[0], "403 Forbidden")
        self.assertEqual(self.request("/import?action=confirm&batch=1", {},
                                      cookie=cookie)[0], "403 Forbidden")
        self.assertIn('href="/import"', self.request("/")[2])
        page = FormNames(self.request("/import")[2])
        upload_form = next(index for index, attrs in enumerate(page.attributes)
                           if attrs.get("enctype") == "multipart/form-data")
        self.assertEqual(page.attributes[upload_form]["action"], "/import")
        self.assertEqual(set(page.forms[upload_form]), {"kind", "file"})
        for kind, header in (
            ("items", "code,name,unit,kind,spec,material,safety_stock"),
            ("partners", "code,name,kind,contact,phone"),
            ("opening_stock", "item_code,warehouse_code,qty,lot_no"),
        ):
            with self.subTest(kind=kind):
                code, headers, body = self.request(f"/import?template={kind}", binary=True)
                self.assertEqual(code, "200 OK")
                self.assertIn("attachment", headers["Content-Disposition"])
                self.assertTrue(body.startswith(bytes.fromhex("efbbbf")))
                self.assertEqual(body.decode("utf-8-sig").splitlines()[0], header)
                self.assertEqual(len(body.splitlines()), 3)

    def test_import_preview_confirm_and_repeated_submission(self):
        payload = ("code,name,unit,kind\nIMPORT-OK,示例物料,件,raw\n"
                   "IMPORT-BAD,坏行,件,invalid\n").encode()
        code, _, body = self.upload_import(payload)
        self.assertEqual(code, "200 OK", body)
        for value in ("总行数 2", "可导入 1", "错误清单", "前 20 行预览", "IMPORT-BAD"):
            self.assertIn(value, body)
        self.assertNotIn("IMPORT-OK", self.request("/items")[2])
        target = next(attrs["action"] for attrs in FormNames(body).attributes
                      if "action=confirm" in attrs.get("action", ""))
        code, _, body = self.request(target, {})
        self.assertEqual(code, "200 OK", body)
        self.assertIn("成功 1 条，跳过错误 1 条", body)
        self.assertIn("IMPORT-OK", self.request("/items")[2])
        self.assertNotIn("IMPORT-BAD", self.request("/items")[2])
        code, _, body = self.request(target, {})
        self.assertEqual(code, "400 Bad Request", body)
        self.assertIn("已导入", body)
        count = self.conn.execute(
            "SELECT COUNT(*) FROM items WHERE code = ?", ("IMPORT-OK",),
        ).fetchone()[0]
        self.assertEqual(count, 1)

    def test_import_invalid_and_oversize_uploads(self):
        code, _, body = self.upload_import(b"")
        self.assertEqual(code, "400 Bad Request", body)
        self.assertIn("错误清单", body)
        self.assertEqual(self.upload_import(b"x" * (5 * 1024 * 1024 + 1))[0], "400 Bad Request")

    def test_import_preview_accepts_international_filenames(self):
        for filename in (
            'filename="物料.csv"'.encode(),
            b"filename*=UTF-8''%E7%89%A9%E6%96%99.csv",
        ):
            with self.subTest(filename=filename):
                payload = (
                    b'--test-boundary\r\nContent-Disposition: form-data; name="kind"\r\n\r\nitems'
                    b'\r\n--test-boundary\r\nContent-Disposition: form-data; name="file"; '
                    + filename + b'\r\n\r\ncode,name,unit,kind\nIMPORT-CN,Example,pc,raw\n'
                    b'\r\n--test-boundary--\r\n'
                )
                status, _, body = self.request("/import", multipart=payload)
                self.assertEqual(status, "200 OK", body)
                self.assertIn("可导入 1", body)

    def test_import_rejects_control_characters_in_filename(self):
        for filename in (b'filename="bad\x00.csv"', b"filename*=UTF-8''bad%0D%0A.csv",
                         b"filename*=UTF-8''bad.csv%0D%0A", b'filename="bad\r\n .csv"'):
            with self.subTest(filename=filename):
                payload = (
                    b'--test-boundary\r\nContent-Disposition: form-data; name="kind"\r\n\r\nitems'
                    b'\r\n--test-boundary\r\nContent-Disposition: form-data; name="file"; '
                    + filename + b'\r\n\r\ncode,name,unit,kind\nIMPORT-CN,Example,pc,raw\n'
                    b'\r\n--test-boundary--\r\n'
                )
                status, _, body = self.request("/import", multipart=payload)
                self.assertEqual(status, "400 Bad Request", body)
                self.assertFalse(app.import_batches_exist(self.conn))

    def test_import_invalid_utf8_has_fixed_error(self):
        status, _, body = self.upload_import(b"code,name,unit,kind\nINVALID,\xff,pc,raw\n")
        self.assertEqual(status, "400 Bad Request", body)
        self.assertIn("请求格式无效", body)
        self.assertNotIn("UnicodeDecodeError", body)
        self.assertFalse(app.import_batches_exist(self.conn))

    def test_import_confirm_rejects_new_code_conflict(self):
        payload = b"code,name,unit,kind\nIMPORT-CLASH,Example,pc,raw\nIMPORT-SAFE,Other,pc,raw\n"
        status, _, body = self.upload_import(payload)
        self.assertEqual(status, "200 OK", body)
        self.assertIn("可导入 2", body)
        target = next(attrs["action"] for attrs in FormNames(body).attributes
                      if "action=confirm" in attrs.get("action", ""))
        app.mdm.create_item(self.conn, "IMPORT-CLASH", "先入库物料")
        status, _, body = self.request(target, {})
        self.assertEqual(status, "400 Bad Request", body)
        self.assertIn("库内数据已变更，请重新预检", body)
        self.assertEqual(self.conn.execute("SELECT status FROM import_batches").fetchone()[0], "pending")
        self.assertNotIn("IMPORT-SAFE", self.request("/items")[2])

    def test_import_confirm_rejects_newly_valid_row(self):
        payload = (
            b'--test-boundary\r\nContent-Disposition: form-data; name="kind"\r\n\r\nopening_stock'
            b'\r\n--test-boundary\r\nContent-Disposition: form-data; name="file"; filename="stock.csv"'
            b'\r\n\r\nitem_code,warehouse_code,qty,lot_no\nTEST-I,IMPORT-W,3,\n'
            b'\r\n--test-boundary--\r\n'
        )
        status, _, body = self.request("/import", multipart=payload)
        self.assertEqual(status, "200 OK", body)
        self.assertIn("可导入 0", body)
        target = next(attrs["action"] for attrs in FormNames(body).attributes
                      if "action=confirm" in attrs.get("action", ""))
        app.mdm.create_warehouse(self.conn, "IMPORT-W", "新仓库")
        moves = self.conn.execute("SELECT COUNT(*) FROM stock_moves").fetchone()[0]
        status, _, body = self.request(target, {})
        self.assertEqual(status, "400 Bad Request", body)
        self.assertIn("库内数据已变更，请重新预检", body)
        self.assertEqual(self.conn.execute("SELECT status FROM import_batches").fetchone()[0], "pending")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM stock_moves").fetchone()[0], moves)

    def test_import_confirm_records_batch_audit_and_timestamp(self):
        timestamp = "2026-11-26T13:14:15+00:00"
        with patch.object(app.db, "now_iso", return_value=timestamp):
            status, _, body = self.upload_import(b"code,name,unit,kind\nIMPORT-AUDIT,Example,pc,raw\n")
        self.assertEqual(status, "200 OK", body)
        batch = self.conn.execute("SELECT id, created_at FROM import_batches").fetchone()
        self.assertEqual(batch["created_at"], timestamp)
        target = next(attrs["action"] for attrs in FormNames(body).attributes
                      if "action=confirm" in attrs.get("action", ""))
        app.accounts.create_user(self.conn, "reviewer", "reviewer-pass", "admin", "复核人", "local")
        cookie = self.login("reviewer", "reviewer-pass")
        status, _, body = self.request(target, {}, cookie=cookie)
        self.assertEqual(status, "200 OK", body)
        log = app.audit.list_logs(self.conn, entity="import_batch")[0]
        self.assertEqual(str(log["entity_id"]), str(batch["id"]))
        self.assertEqual(log["actor"], "reviewer")
        self.assertEqual(log["after"]["created"], 1)
        self.assertEqual(log["after"]["confirmer"], "reviewer")

    def test_restore_backup_without_import_batches(self):
        self.submit("/admin", "create_backup")
        directory = app.backup_directory()
        name = app.backup.list_backups(directory)[0]["name"]
        with closing(app.db.connect(directory / name)) as snapshot:
            self.assertFalse(app.import_batches_exist(snapshot))
        status, _, body = self.upload_import(b"code,name,unit,kind\nIMPORT-RESTORE,Example,pc,raw\n")
        self.assertEqual(status, "200 OK", body)
        self.assertTrue(app.import_batches_exist(self.conn))
        status, headers, body = self.request("/admin", {"action": "restore_backup", "name": name})
        self.assertEqual((status, headers.get("Location")), ("303 See Other", "/login?restored=1"), body)
        self.assertFalse(app.import_batches_exist(self.conn))

    def test_import_cancelled_batch_cannot_be_confirmed(self):
        payload = b"code,name,unit,kind\nIMPORT-CANCELLED,Example,pc,raw\n"
        code, _, body = self.upload_import(payload)
        self.assertEqual(code, "200 OK", body)
        target = next(attrs["action"] for attrs in FormNames(body).attributes
                      if "action=cancel" in attrs.get("action", ""))
        self.assertEqual(self.request(target, {})[0], "200 OK")
        self.assertIn("已取消", self.request("/import")[2])
        self.assertEqual(self.request(target.replace("action=cancel", "action=confirm"), {})[0],
                         "400 Bad Request")
        self.assertNotIn("IMPORT-CANCELLED", self.request("/items")[2])

    def test_setup_is_once_only(self):
        self.assertEqual(self.request("/setup", cookie="")[0], "403 Forbidden")
        self.assertEqual(self.request("/setup", {
            "username": "second", "password": "second-pass", "display_name": "第二位",
        }, cookie="")[0], "403 Forbidden")
        with TemporaryDirectory() as directory, patch.dict(os.environ, {
            "MFG_DB_PATH": f"{directory}/new.db",
        }):
            app.db.init_db()
            for path in ("/", "/login", "/items"):
                code, headers, _ = self.request(path, cookie="")
                self.assertEqual((code, headers.get("Location")), ("302 Found", "/setup"))
            self.assertEqual(self.request("/setup", cookie="")[0], "200 OK")

    def test_warehouse_permissions(self):
        app.accounts.create_user(self.conn, "store", "store-pass", "warehouse", "仓管", "local")
        cookie = self.login("store", "store-pass")
        for path in ("/admin", "/audit"):
            self.assertEqual(self.request(path, cookie=cookie)[0], "403 Forbidden")
        code, _, body = self.request("/sales", cookie=cookie)
        self.assertEqual(code, "403 Forbidden", "销售模块不归仓管，整页拦")
        self.assertNotIn('value="create_order"', body)
        self.assertNotIn("系统管理", body)
        for path, action in (("/sales", "create_order"), ("/purchase", "create_purchase"),
                             ("/items/1", "update_safety_stock")):
            self.assertEqual(self.request(path, {"action": action}, cookie=cookie)[0],
                             "403 Forbidden")
        # 案件：能看（环4 要返工），但当前环不归它就推不动
        case = app.quality.create_case(self.conn, "仓库只能看")
        self.assertEqual(self.request(f'/cases/{case["id"]}', cookie=cookie)[0], "200 OK")
        self.assertEqual(self.request(f'/cases/{case["id"]}', {"action": "advance_case"},
                                      cookie=cookie)[0], "403 Forbidden")
        code, _, body = self.request("/warehouses", {
            "action": "create_warehouse", "code": "W-2", "name": "新仓库",
        }, cookie=cookie)
        self.assertEqual(code, "303 See Other", body)
        code, _, body = self.request("/stocktakes", {
            "action": "create_stocktake", "warehouse_id": self.warehouse_id,
        }, cookie=cookie)
        self.assertEqual(code, "303 See Other", body)
        self.assertTrue(any(row["actor"] == "store" and row["entity"] == "warehouse"
                            for row in app.audit.list_logs(self.conn)))

    def test_admin_user_management_and_session_revocation(self):
        self.submit("/admin", "create_user", username="reviewer", password="reviewer-pass",
                    display_name="审计员", role="manager")
        reviewer = next(user for user in app.accounts.list_users(self.conn)
                        if user["username"] == "reviewer")
        user_id = reviewer["id"]
        cookie = self.login("reviewer", "reviewer-pass")
        self.assertEqual(self.request("/audit", cookie=cookie)[0], "200 OK")
        self.assertEqual(self.request("/admin", cookie=cookie)[0], "403 Forbidden")
        self.submit("/admin", "disable_user", user_id=user_id)
        self.assertEqual(self.request("/", cookie=cookie)[0], "302 Found")
        self.submit("/admin", "enable_user", user_id=user_id)
        cookie = self.login("reviewer", "reviewer-pass")
        self.submit("/admin", "reset_password", user_id=user_id, password="changed-pass")
        self.assertEqual(self.request("/", cookie=cookie)[0], "302 Found")
        cookie = self.login("reviewer", "changed-pass")
        self.submit("/admin", "delete_user", user_id=user_id)
        self.assertEqual(self.request("/", cookie=cookie)[0], "302 Found")
        self.assertNotIn("reviewer", self.request("/admin")[2])

    def test_todo_and_inbox_writes_require_recipient_role(self):
        app.accounts.create_user(self.conn, "store", "store-pass", "warehouse", "仓管", "local")
        cookie = self.login("store", "store-pass")
        for path, creator, action, id_field in (
            ("/todos", app.workflow.create_todo, "done_todo", "todo_id"),
            ("/inbox", app.inbox.send, "mark_read", "message_id"),
        ):
            denied = creator(self.conn, "quality", "检验任务")
            allowed = creator(self.conn, "warehouse", "仓库任务")
            for record, expected in ((denied, "403 Forbidden"), (allowed, "303 See Other")):
                with self.subTest(path=path, expected=expected):
                    code, _, _ = self.request(path, {"action": action, id_field: record["id"],
                                                     "role": "quality"}, cookie=cookie)
                    self.assertEqual(code, expected)

    def test_backup_restore_and_export(self):
        self.submit("/admin", "create_backup")
        directory = app.backup_directory()
        name = app.backup.list_backups(directory)[0]["name"]
        code, headers, data = self.request(f"/admin?download={name}", binary=True)
        self.assertEqual(code, "200 OK")
        self.assertEqual(data, (directory / name).read_bytes())
        self.assertIn(name, headers["Content-Disposition"])
        code, _, data = self.request("/admin?export=1", binary=True)
        self.assertEqual(code, "200 OK")
        with ZipFile(BytesIO(data)) as zipped:
            self.assertIn("items.csv", zipped.namelist())
            self.assertIn("README.txt", zipped.namelist())
        self.submit("/warehouses", "create_warehouse", code="RESTORE-W", name="恢复后应消失")
        code, headers, _ = self.request("/admin", {"action": "restore_backup", "name": name})
        self.assertEqual((code, headers.get("Location")), ("303 See Other", "/login?restored=1"))
        safety_copies = list(directory.glob("pre-restore-*.db"))
        self.assertEqual(len(safety_copies), 1)
        with closing(app.db.connect(safety_copies[0])) as before_restore:
            self.assertTrue(any(row["code"] == "RESTORE-W" for row in app.mdm.list_warehouses(before_restore)))
        self.assertEqual(self.request("/")[0], "302 Found")
        self.assertIn("已恢复", self.request("/login?restored=1", cookie="")[2])
        self.cookie = self.login("local", "local-pass")
        self.assertNotIn("恢复后应消失", self.request("/warehouses")[2])
        self.assertIn(safety_copies[0].name, self.request("/admin")[2])


    def test_backup_download_rejects_invalid_filenames(self):
        self.submit("/admin", "create_backup")
        directory = app.backup_directory()
        name = app.backup.list_backups(directory)[0]["name"]
        backup_data = (directory / name).read_bytes()
        (directory.parent / name).write_bytes(backup_data)
        (directory / "other.db").write_bytes(backup_data)
        for invalid in (f"../{name}", "other.db"):
            with self.subTest(name=invalid):
                query = urlencode({"download": invalid})
                code, headers, _ = self.request(f"/admin?{query}", binary=True)
                self.assertEqual(code, "400 Bad Request")
                self.assertNotIn("Content-Disposition", headers)

    def test_backup_download_rejects_symlink(self):
        self.submit("/admin", "create_backup")
        directory = app.backup_directory()
        name = app.backup.list_backups(directory)[0]["name"]
        alias = "mfg-20000101-000000.db"
        try:
            (directory / alias).symlink_to(directory / name)
        except (NotImplementedError, OSError):
            # Windows 未开「开发者模式」时普通账号建不了符号链接（WinError 1314），
            # 这条安全断言在这里没法造样本，跳过而不是让整套回归挂着一条红。
            self.skipTest("当前环境不允许创建符号链接")
        code, headers, _ = self.request(f"/admin?download={alias}", binary=True)
        self.assertEqual(code, "404 Not Found")
        self.assertNotIn("Content-Disposition", headers)

    def test_setup_is_locked_after_env_bootstrap(self):
        with TemporaryDirectory() as directory, patch.dict(os.environ, {
            "MFG_DB_PATH": f"{directory}/bootstrap.db",
            "MFG_AUTH_USER": "bootstrap-admin", "MFG_AUTH_PASS": "bootstrap-pass",
        }):
            app.db.init_db()
            self.login("bootstrap-admin", "bootstrap-pass")
            self.assertEqual(self.request("/setup", cookie="")[0], "403 Forbidden")
            self.assertEqual(self.request("/setup", {
                "username": "second", "password": "second-pass", "display_name": "第二位",
            }, cookie="")[0], "403 Forbidden")

    def test_admin_high_risk_forms_require_confirmation(self):
        self.submit("/admin", "create_user", username="reviewer", password="reviewer-pass",
                    display_name="审计员", role="manager")
        self.submit("/admin", "create_backup")
        code, _, body = self.request("/admin")
        self.assertEqual(code, "200 OK")
        forms = FormNames(body)
        high_risk = {"disable_user", "reset_password", "delete_user", "restore_backup"}
        confirmed = set()
        for fields, attributes in zip(forms.forms, forms.attributes):
            action = fields.get("action")
            if action in high_risk:
                with self.subTest(action=action):
                    handler = attributes.get("onsubmit", "")
                    self.assertIn("confirm(", handler)
                    self.assertLess(handler.index("confirm("), handler.index(".disabled = true"))
                    confirmed.add(action)
        self.assertEqual(confirmed, high_risk)

    def test_stock_freeze_forms_and_disposal(self):
        code, _, body = self.request("/stock")
        self.assertEqual(code, "200 OK")
        self.assertIn('<th class="num">冻结</th><th class="num">可用</th>', body)
        payload = dict(item_id=self.item_id, warehouse_id=self.warehouse_id, qty=3)
        app.accounts.create_user(self.conn, "stock-quality", "quality-pass", "quality", "质检", "local")
        cookie = self.login("stock-quality", "quality-pass")
        self.assertEqual(self.request("/stock", dict(payload, action="freeze"),
                                      cookie=cookie)[0], "403 Forbidden")
        self.submit("/stock", "freeze", **payload, note="待复检")
        body = self.request("/stock")[2]
        self.assertIn('<td class="num">10</td><td class="num">3</td><td class="num">7</td>', body)
        forms = FormNames(body)
        disposals = {fields["action"]: (fields, attrs)
                     for fields, attrs in zip(forms.forms, forms.attributes)
                     if fields.get("action") in ("release_freeze", "scrap_freeze")}
        self.assertEqual(set(disposals), {"release_freeze", "scrap_freeze"})
        read_only_body = self.request("/stock", cookie=cookie)[2]
        self.assertNotIn("<th>操作</th>", read_only_body)
        read_only = FormNames(read_only_body)
        self.assertFalse(any(fields.get("action") in disposals for fields in read_only.forms))
        for _, attrs in disposals.values():
            handler = attrs["onsubmit"]
            self.assertLess(handler.index("confirm("), handler.index(".disabled = true"))
        self.submit("/stock", "scrap_freeze", freeze_id=disposals["scrap_freeze"][0]["freeze_id"])
        self.assertEqual(app.stock.balance(self.conn, self.item_id, self.warehouse_id), 7)

    def test_stock_material_forms_and_mes_balance(self):
        order = app.mes.create_work_order(self.conn, self.item_id, 2)
        app.mes.release_work_order(self.conn, order["id"])
        forms = FormNames(self.request("/stock")[2])
        actions = {fields.get("action") for fields in forms.forms}
        self.assertTrue({"issue_to_workorder", "return_from_workorder"} <= actions)
        payload = dict(wo_id=order["id"], item_id=self.item_id, warehouse_id=self.warehouse_id)
        self.submit("/stock", "issue_to_workorder", **payload, qty=4)
        self.submit("/stock", "return_from_workorder", **payload, qty=1)
        body = self.request("/mes")[2]
        self.assertIn("净领料", body)
        self.assertIn("TEST-I · 物料 3.0", body)
        self.assertEqual(app.stock.balance(self.conn, self.item_id, self.warehouse_id), 7)

    def test_case_isolation_scope_and_close_gate(self):
        case = app.quality.create_case(self.conn, "待隔离")
        other = app.quality.create_case(self.conn, "其他案件")
        path = f'/cases/{case["id"]}'
        for _ in range(7):
            self.submit(path, "advance_case")
        self.assertIn("隔离", self.request(path)[2])
        payload = dict(item_id=self.item_id, warehouse_id=self.warehouse_id, qty=2)
        self.submit(path, "freeze_for_case", **payload)
        body = self.request(path)[2]
        freeze_id = next(fields["freeze_id"] for fields in FormNames(body).forms
                         if fields.get("action") == "release_freeze")
        for action in ("release_freeze", "scrap_freeze"):
            code, _, body = self.request(f'/cases/{other["id"]}', {"action": action, "freeze_id": freeze_id})
            self.assertEqual(code, "400 Bad Request", body)
            self.assertIn('role="alert"', body)
        self.assertEqual(app.quality.list_case_freezes(self.conn, case["id"])[0]["status"], "frozen")
        app.accounts.create_user(self.conn, "case-store", "store-pass", "warehouse", "仓管", "local")
        cookie = self.login("case-store", "store-pass")
        self.assertEqual(self.request(path, {"action": "scrap_freeze", "freeze_id": freeze_id},
                                      cookie=cookie)[0], "403 Forbidden")
        code, _, body = self.request(path, {"action": "advance_case"})
        self.assertEqual(code, "400 Bad Request", body)
        self.assertIn("放行", body)
        self.assertEqual(app.quality.get_case(self.conn, case["id"])["status"], "open")
        self.submit(path, "release_freeze", freeze_id=freeze_id)
        self.submit(path, "freeze_for_case", **payload)
        body = self.request(path)[2]
        scrap_id = next(fields["freeze_id"] for fields in FormNames(body).forms
                        if fields.get("action") == "scrap_freeze")
        self.submit(path, "scrap_freeze", freeze_id=scrap_id)
        self.assertEqual(app.stock.balance(self.conn, self.item_id, self.warehouse_id), 8)
        self.submit(path, "advance_case")
        self.assertEqual(app.quality.get_case(self.conn, case["id"])["status"], "closed")

    def test_case_freeze_disposal_is_hidden_on_stock_page(self):
        case = app.quality.create_case(self.conn, "待隔离")
        path = f'/cases/{case["id"]}'
        self.submit(path, "freeze_for_case", item_id=self.item_id,
                    warehouse_id=self.warehouse_id, qty=2)
        app.accounts.create_user(self.conn, "case-warehouse", "store-pass", "warehouse", "仓管", "local")
        cookie = self.login("case-warehouse", "store-pass")

        body = self.request("/stock", cookie=cookie)[2]
        self.assertIn(f'href="{path}">{case["no"]}</a>', body)
        actions = {fields.get("action") for fields in FormNames(body).forms}
        self.assertTrue(actions.isdisjoint({"release_freeze", "scrap_freeze"}))
        self.assertNotIn("<th>操作</th>", self.request(path, cookie=cookie)[2])

    def test_case_freeze_disposal_requires_case_page(self):
        case = app.quality.create_case(self.conn, "待隔离")
        path = f'/cases/{case["id"]}'
        app.accounts.create_user(self.conn, "case-quality", "quality-pass", "quality", "质检", "local")
        quality_cookie = self.login("case-quality", "quality-pass")
        code, _, body = self.request(path, dict(action="freeze_for_case", item_id=self.item_id,
                                               warehouse_id=self.warehouse_id, qty=2),
                                     cookie=quality_cookie)
        self.assertEqual(code, "303 See Other", body)
        freeze_id = app.quality.list_case_freezes(self.conn, case["id"])[0]["id"]
        app.accounts.create_user(self.conn, "case-warehouse", "store-pass", "warehouse", "仓管", "local")
        warehouse_cookie = self.login("case-warehouse", "store-pass")

        for action in ("release_freeze", "scrap_freeze"):
            with self.subTest(action=action):
                code, _, body = self.request("/stock", dict(action=action, freeze_id=freeze_id),
                                             cookie=warehouse_cookie)
                self.assertEqual(code, "400 Bad Request", body)
                self.assertIn("请到案件页处置", body)
                self.assertEqual(app.stock.get_freeze(self.conn, freeze_id)["status"], "frozen")

        code, headers, body = self.request(path, dict(action="release_freeze", freeze_id=freeze_id),
                                           cookie=quality_cookie)
        self.assertEqual((code, headers.get("Location")), ("303 See Other", path), body)
        self.assertEqual(app.stock.get_freeze(self.conn, freeze_id)["status"], "released")

    def test_case_post_checks_permissions_before_action(self):
        case = app.quality.create_case(self.conn, "仓管不能替质检推")
        path = f'/cases/{case["id"]}'
        app.accounts.create_user(self.conn, "store", "store-pass", "warehouse", "仓管", "local")
        cookie = self.login("store", "store-pass")
        for fields in ({}, {"action": "unknown"}, {"action": "advance_case"}):
            with self.subTest(fields=fields):
                self.assertEqual(self.request(path, fields, cookie=cookie)[0],
                                 "403 Forbidden")
        # 管理员：动作不认识就是 400，不是权限问题
        self.assertEqual(self.request(path, {"action": "unknown"})[0],
                         "400 Bad Request")

    def test_dashboard_filters_account_events_before_limiting_activity(self):
        with self.conn:
            for number in range(1, 10):
                app.audit.log(self.conn, "local", f"business-event-{number}", "item", number)
            for _ in range(5):
                app.audit.log(self.conn, "local", "account-creation-event", "user", 1)
                app.audit.log(self.conn, "local", "session-login-event", "session", 1)

        code, _, body = self.request("/")
        self.assertEqual(code, "200 OK")
        for number in range(2, 10):
            self.assertIn(f"business-event-{number}", body)
        self.assertNotIn("business-event-1", body)
        self.assertNotIn("account-creation-event", body)
        self.assertNotIn("session-login-event", body)
        code, _, body = self.request("/audit")
        self.assertEqual(code, "200 OK")
        self.assertIn("account-creation-event", body)
        self.assertIn("session-login-event", body)

    def test_dashboard_shows_seeded_details(self):
        from seed import seed_demo

        seed_demo(self.conn)
        status, _, body = self.request("/")
        self.assertEqual(status, "200 OK")
        self.assertIn("<h2>待办</h2>", body)
        self.assertIn("跟进报价客户确认", body)
        self.assertIn("<h2>库存预警</h2>", body)
        self.assertIn('data-item="FG-001"', body)
        self.assertIn("<h2>最近动态</h2>", body)
        self.assertIn('data-entity="quotation"', body)

    def test_dashboard_shows_only_first_five_todos(self):
        with self.conn:
            for number in range(1, 7):
                app.workflow.create_todo(self.conn, "production", f"驾驶舱待办-{number}")

        status, _, body = self.request("/")
        self.assertEqual(status, "200 OK")
        self.assertIn('<span>待办</span><b>6<em>件</em></b>', body)
        for number in range(2, 7):
            self.assertIn(f'驾驶舱待办-{number}</b>', body)
        self.assertNotIn("驾驶舱待办-1", body)

    def test_dashboard_hides_stock_warning_when_stock_is_sufficient(self):
        status, _, body = self.request("/")
        self.assertEqual(status, "200 OK")
        self.assertNotIn("<h2>库存预警</h2>", body)

    def test_dashboard_charts_go_to_money_roles_only(self):
        """驾驶舱的两张图：先有数才画，且只有能看钱的角色拿得到这段 HTML。"""
        sales = app.sales
        order_id = sales.create_order(self.conn, self.customer_id)["id"]
        sales.add_line(self.conn, order_id, self.item_id, qty=2, price_cents=100)
        with self.conn:
            sales.transition(self.conn, order_id, "confirmed")
            sales.transition(self.conn, order_id, "planned")
        self.submit("/deliveries", "create_delivery", order_id=order_id)
        delivery_id = sales.list_deliveries(self.conn)[0]["id"]
        line_id = sales.get_order(self.conn, order_id)["lines"][0]["id"]
        self.submit("/deliveries", "add_delivery_line", delivery_id=delivery_id,
                    item_id=self.item_id, sales_line_id=line_id, qty=2)
        self.submit("/deliveries", "post_delivery", delivery_id=delivery_id,
                    warehouse_id=self.warehouse_id)

        # 过账即计提应收，把到期日推到 100 天前造一笔逾期
        overdue_days = 100
        with self.conn:
            self.conn.execute(
                "UPDATE fin_receivables SET due_date = ? WHERE deleted_at IS NULL",
                ((date.today() - timedelta(days=overdue_days)).isoformat(),),
            )

        status, _, body = self.request("/")
        self.assertEqual(status, "200 OK")
        self.assertIn("已发货与已回款", body)
        self.assertIn("逾期未收 TOP 5", body)
        self.assertIn(f"逾期 {overdue_days} 天", body)
        # 2 件 × 1.00 元 = 2.00 元未结；金额只在这一处出现，不会撞别的数字
        self.assertIn('<span class="od-amt">2.00</span>', body)

        # 仓管能进首页，但金额图不该出现在他的页面源码里
        with self.conn:
            app.accounts.create_user(self.conn, "dash-wh", "dash-wh-pass", "warehouse", "仓管")
        cookie = self.login("dash-wh", "dash-wh-pass")
        _, _, seen = self.request("/", cookie=cookie)
        self.assertIn("待办", seen)
        self.assertNotIn("已发货与已回款", seen)
        self.assertNotIn("逾期未收 TOP 5", seen)

    def test_equipment_and_safety_stock_forms(self):
        self.submit("/equipment", "create_equipment", code="TEST-E", name="设备",
                    status="in_use")
        equipment_id = app.equipment.list_equipments(self.conn)[0]["id"]
        self.submit("/equipment", "create_check", equipment_id=equipment_id,
                    check_date=app.db.today_iso(), result="ng", note="异常")
        self.submit("/equipment", "create_repair", equipment_id=equipment_id, description="故障")
        repair_id = app.equipment.list_repairs(self.conn)[0]["id"]
        status, _, body = self.request("/equipment")
        self.assertEqual(status, "200 OK")
        self.assertIn('value="start_repair"', body)
        # 只看内容，不钉 class：备注列会带 class="wrap"（允许换行的列），
        # 断言写死 <td> 会在样式一动时就红。
        self.assertIn("异常</td>", body)
        status, _, body = self.request("/todos")
        self.assertEqual(status, "200 OK")
        self.assertIn(f'href="/equipment#repair-{repair_id}"', body,
                      "点检不合格要指向维修单，不是一条没有下文的点检记录")
        # 点检 ng 自动开了一张维修单，加上手工这张，两张都关掉设备才回「在用」
        for record in app.equipment.list_repairs(self.conn):
            if record["status"] == "open":
                self.submit("/equipment", "start_repair", repair_id=record["id"])
            self.submit("/equipment", "close_repair", repair_id=record["id"])
        self.assertEqual(app.equipment.get_equipment(self.conn, equipment_id)["status"], "in_use")

        self.submit("/items", "create_item", code="TEST-I2", name="第二件物料", unit="件",
                    kind="raw", safety_stock=5)
        item = app.mdm.get_item_by_code(self.conn, "TEST-I2")
        self.assertEqual(item["safety_stock"], 5)
        self.submit(f"/items/{self.item_id}", "update_safety_stock", safety_stock=10)
        status, _, body = self.request("/")
        self.assertEqual(status, "200 OK")
        self.assertIn('<span>缺货物料</span><b>1<em>项</em></b>', body)
        self.assertIn('<span>低库存</span><b>1<em>项</em></b>', body)
        status, _, body = self.request("/lean")
        self.assertEqual(status, "200 OK")
        self.assertIn("<dt>低库存与缺货</dt><dd>2</dd>", body)

        path = f"/items/{self.item_id}"
        self.reject(path, "update_safety_stock", "安全库存须为非负整数", safety_stock=-1)
        self.assertEqual(app.mdm.get_item(self.conn, self.item_id)["safety_stock"], 10)
        self.submit(path, "update_safety_stock", safety_stock=0)
        self.assertEqual(app.mdm.get_item(self.conn, self.item_id)["safety_stock"], 0)

    def test_delivery_post_rejects_over_delivery_and_negative_stock(self):
        with self.conn:
            sales = app.sales
            order_id = sales.create_order(self.conn, self.customer_id)["id"]
            sales.add_line(self.conn, order_id, self.item_id, qty=12, price_cents=100)
            sales.transition(self.conn, order_id, "confirmed")
            sales.transition(self.conn, order_id, "planned")
        order_line_id = sales.get_order(self.conn, order_id)["lines"][0]["id"]
        for qty, message in ((13, "超量发货"), (12, "库存不足")):
            with self.subTest(qty=qty):
                self.submit("/deliveries", "create_delivery", order_id=order_id)
                delivery_id = sales.list_deliveries(self.conn)[0]["id"]
                self.submit("/deliveries", "add_delivery_line", delivery_id=delivery_id,
                            item_id=self.item_id, sales_line_id=order_line_id, qty=qty)
                self.reject("/deliveries", "post_delivery", message,
                            delivery_id=delivery_id, warehouse_id=self.warehouse_id)
                self.assertEqual(sales.get_delivery(self.conn, delivery_id)["status"], "draft")
                self.assertEqual(sales.get_order(self.conn, order_id)["lines"][0]["shipped_qty"], 0)
                self.assertEqual(app.stock.balance(self.conn, self.item_id, self.warehouse_id), 10)

    def test_delivery_list_search_filters_and_explains_empty(self):
        """发货单一长就得搜；搜出来是空的要说明为什么，而不是一片空白。"""
        sales = app.sales
        order_id = sales.create_order(self.conn, self.customer_id)["id"]
        sales.add_line(self.conn, order_id, self.item_id, qty=2, price_cents=100)
        with self.conn:
            sales.transition(self.conn, order_id, "confirmed")
            sales.transition(self.conn, order_id, "planned")
        self.submit("/deliveries", "create_delivery", order_id=order_id)
        number = sales.list_deliveries(self.conn)[0]["no"]

        status, _, body = self.request("/deliveries?" + urlencode({"q": number}))
        self.assertEqual(status, "200 OK")
        self.assertIn(number, body)
        self.assertIn('action="/deliveries"', body)  # 搜索框在页面上
        self.assertNotIn("没有匹配", body)

        _, _, empty = self.request("/deliveries?" + urlencode({"q": "zzz"}))
        self.assertIn("没有匹配「zzz」的发货单", empty)
        self.assertNotIn(number, empty)

        # 手改页码越界不该给空表：夹回最后一页，数据仍在
        status, _, far = self.request("/deliveries?p=99")
        self.assertEqual(status, "200 OK")
        self.assertIn(number, far)

    def test_stocktake_adjust_rejects_loss_above_current_balance(self):
        self.submit("/stocktakes", "create_stocktake", warehouse_id=self.warehouse_id)
        stocktake_id = app.stock.list_stocktakes(self.conn)[0]["id"]
        self.submit("/stocktakes", "set_count", stocktake_id=stocktake_id,
                    item_id=self.item_id, counted_qty=2)
        with self.conn:
            app.stock.post_move(self.conn, "out_prod", self.item_id, self.warehouse_id, 4)
        self.reject("/stocktakes", "adjust", "库存不足", stocktake_id=stocktake_id)
        self.assertEqual(app.stock.get_stocktake(self.conn, stocktake_id)["status"], "counted")
        self.assertEqual(app.stock.balance(self.conn, self.item_id, self.warehouse_id), 6)

    def test_routed_work_order_through_mes(self):
        path = f"/items/{self.item_id}"
        with self.conn:
            app.mdm.update_item(self.conn, self.item_id, drawing_no="DWG-42")
            supplier = app.mdm.create_partner(self.conn, "supplier", "TEST-S", "委外供应商")
            plan = app.plan.create_plan(self.conn, item_id=self.item_id, qty=2)
            app.plan.release_plan(self.conn, plan["id"])

        self.submit(path, "update_drawing_version", drawing_version="D1")
        self.submit(path, "upsert_routing", version="R1")
        self.submit(path, "add_step", name="车削", step_type="internal", std_minutes="15")
        self.submit(path, "add_step", name="热处理", step_type="outsource", supplier_id=supplier["id"])
        self.submit(path, "add_step", name="临时工序", step_type="internal")
        route = app.routing.get_routing(self.conn, self.item_id)
        page = FormNames(self.request(path)[2])
        self.assertTrue(any(fields.get("action") == "remove_step" and "window.confirm" in attrs["onsubmit"]
                            for fields, attrs in zip(page.forms, page.attributes)))
        self.submit(path, "remove_step", step_id=route["steps"][-1]["id"])

        self.submit("/mes", "create_from_plan", plan_id=plan["id"])
        wo_id = app.mes.list_work_orders(self.conn)[0]["id"]
        self.submit(path, "update_drawing_version", drawing_version="D2")
        self.submit(path, "upsert_routing", version="R2")
        self.submit("/mes", "release_wo", wo_id=wo_id, assignee="操作员")
        self.submit("/mes", "start_wo", wo_id=wo_id)
        code, _, body = self.request("/mes")
        self.assertEqual(code, "200 OK")
        for value in ("DWG-42", "D1", "R1", "0/2", "车削", "热处理"):
            self.assertIn(value, body)
        forms = {f["action"]: f for f in FormNames(body).forms if "action" in f}
        self.assertNotIn("report", forms)
        for action, qty in (("report_operation", 2), ("send_outsource", 2), ("receive_outsource", 1)):
            self.submit("/mes", action, wo_id=wo_id, op_id=forms[action]["op_id"], qty=qty)
        received = self.conn.execute(
            "SELECT returned_qty FROM wo_operations WHERE wo_id = ? AND id = ?",
            (wo_id, forms["receive_outsource"]["op_id"]),
        ).fetchone()
        self.assertEqual(received["returned_qty"], 1)
        self.submit("/mes", "receive_outsource", wo_id=wo_id, op_id=forms["receive_outsource"]["op_id"], qty=1)
        self.assertEqual(app.mes.get_work_order(self.conn, wo_id)["status"], "completed")
        self.assertIn("2/2", self.request("/mes")[2])

    def test_restore_legacy_backup_migrates_mes_schema(self):
        order = app.mes.create_work_order(self.conn, self.item_id, qty=2)
        self.submit("/admin", "create_backup")
        directory = app.backup_directory()
        name = app.backup.list_backups(directory)[0]["name"]
        with closing(app.db.connect(directory / name)) as snapshot, snapshot:
            for table in ("wo_operations", "routing_steps", "routings"):
                snapshot.execute(f"DROP TABLE {table}")
            snapshot.execute("ALTER TABLE items DROP COLUMN drawing_version")
            for column in ("drawing_no_snapshot", "drawing_version_snapshot", "routing_version"):
                snapshot.execute(f"ALTER TABLE work_orders DROP COLUMN {column}")
        code, headers, body = self.request("/admin", {"action": "restore_backup", "name": name})
        self.assertEqual((code, headers.get("Location")), ("303 See Other", "/login?restored=1"), body)
        self.assertEqual(self.request("/mes")[0], "302 Found")
        self.cookie = self.login("local", "local-pass")
        code, _, body = self.request("/mes")
        self.assertEqual(code, "200 OK", body)
        self.assertIn(order["no"], body)
        self.assertEqual(app.mes.list_operations(self.conn, order["id"]), [])
        self.assertIsNone(app.routing.get_routing(self.conn, self.item_id))
        self.assertEqual(app.mdm.get_item(self.conn, self.item_id)["drawing_version"], "")

    def test_routed_operation_over_report_returns_400(self):
        path = f"/items/{self.item_id}"
        self.submit(path, "upsert_routing", version="R1")
        self.submit(path, "add_step", name="车削", step_type="internal")
        order = app.mes.create_work_order(self.conn, self.item_id, qty=2)
        wo_id = order["id"]
        self.submit("/mes", "release_wo", wo_id=wo_id)
        self.submit("/mes", "start_wo", wo_id=wo_id)
        operation = app.mes.list_operations(self.conn, wo_id)[0]
        self.reject("/mes", "report_operation", "超量报工：工序",
                    wo_id=wo_id, op_id=operation["id"], qty=3)
        self.assertEqual(app.mes.list_operations(self.conn, wo_id)[0]["done_qty"], 0)

    def test_remove_step_rejects_step_from_another_item(self):
        item = app.mdm.create_item(self.conn, "TEST-OTHER-ROUTE", "其他物料")
        path = f'/items/{item["id"]}'
        self.submit(path, "upsert_routing", version="R1")
        self.submit(path, "add_step", name="车削", step_type="internal")
        step = app.routing.list_steps(self.conn, item["id"])[0]
        self.reject(f"/items/{self.item_id}", "remove_step", "工序不属于此物料", step_id=step["id"])
        self.assertEqual(app.routing.list_steps(self.conn, item["id"])[0]["id"], step["id"])

    def test_sales_cannot_see_drawing_routing_or_operation_forms(self):
        path = f"/items/{self.item_id}"
        supplier = app.mdm.create_partner(self.conn, "supplier", "TEST-ROUTE-S", "工序供应商")
        self.submit(path, "upsert_routing", version="R1")
        self.submit(path, "add_step", name="车削", step_type="internal")
        self.submit(path, "add_step", name="热处理", step_type="outsource", supplier_id=supplier["id"])
        order = app.mes.create_work_order(self.conn, self.item_id, qty=2)
        self.submit("/mes", "release_wo", wo_id=order["id"])
        self.submit("/mes", "start_wo", wo_id=order["id"])
        app.accounts.create_user(self.conn, "sales-route", "password", "sales", "销售")
        cookie = self.login("sales-route", "password")
        for url, hidden_actions in (
            (path, {"update_drawing_version", "upsert_routing", "add_step", "remove_step"}),
        ):
            with self.subTest(url=url):
                admin_forms = FormNames(self.request(url)[2]).forms
                self.assertTrue(hidden_actions <= {fields.get("action") for fields in admin_forms})
                code, _, body = self.request(url, cookie=cookie)
                self.assertEqual(code, "200 OK", body)
                self.assertIn("车削", body)
                self.assertTrue(hidden_actions.isdisjoint(
                    fields.get("action") for fields in FormNames(body).forms
                ))
        # 工单页在 v1.4 起不归销售看：连页面都不给，比「能看不能动」干净。
        self.assertEqual(self.request("/mes", cookie=cookie)[0], "403 Forbidden")

    def test_routing_shows_soft_deleted_supplier_and_mes_shows_snapshot(self):
        path = f"/items/{self.item_id}"
        supplier = app.mdm.create_partner(self.conn, "supplier", "TEST-OLD-S", "原委外供应商")
        app.mdm.update_item(self.conn, self.item_id, drawing_no="DWG-42", drawing_version="D1")
        self.submit(path, "upsert_routing", version="R1")
        self.submit(path, "add_step", name="热处理", step_type="outsource", supplier_id=supplier["id"])
        order = app.mes.create_work_order(self.conn, self.item_id, qty=2)
        app.mdm.delete_partner(self.conn, supplier["id"])
        self.submit(path, "update_drawing_version", drawing_version="D2")
        self.submit(path, "upsert_routing", version="R2")

        code, _, body = self.request(path)
        self.assertEqual(code, "200 OK", body)
        self.assertIn("<td>原委外供应商</td>", body)
        self.assertNotIn(f'<option value="{supplier["id"]}">', body)
        code, _, body = self.request("/mes")
        self.assertEqual(code, "200 OK", body)
        self.assertIn("DWG-42 / D1 / R1", body)
        self.assertIn("图纸快照", body)

    def test_restore_migration_failure_preserves_live_database(self):
        self.submit("/admin", "create_backup")
        name = app.backup.list_backups(app.backup_directory())[0]["name"]
        self.submit("/warehouses", "create_warehouse", code="LIVE-W", name="恢复前仓库")
        with patch.object(app.db, "init_db", side_effect=app.sqlite3.OperationalError("migration failed")):
            code, _, body = self.request("/admin", {"action": "restore_backup", "name": name})
        self.assertEqual(code, "500 Internal Server Error", body)
        code, _, body = self.request("/warehouses")
        self.assertEqual(code, "200 OK", body)
        self.assertIn("LIVE-W", body)

    def test_routing_and_drawing_use_distinct_permissions(self):
        path = f"/items/{self.item_id}"
        with self.conn:
            app.accounts.create_user(self.conn, "line-lead", "password", "production", "班组长")
            app.accounts.create_user(self.conn, "item-lead", "password", "manager", "物料主管")
        production = self.login("line-lead", "password")
        manager = self.login("item-lead", "password")
        actions = ("upsert_routing", "add_step", "remove_step")
        ops = ("report_operation", "send_outsource", "receive_outsource")
        for action, route, cookie in (
            ("update_drawing_version", path, production),
            *((action, path, manager) for action in actions),
            *((action, "/mes", manager) for action in ops),
        ):
            with self.subTest(action=action):
                self.assertEqual(self.request(route, {"action": action}, cookie=cookie)[0], "403 Forbidden")

    def test_post_quotation_mes_delivery_and_stocktake(self):
        self.submit("/quotations", "create_quotation", customer_id=self.customer_id)
        quotation = app.sales.list_quotations(self.conn)[0]
        quotation_id = quotation["id"]
        self.submit("/quotations", "add_quotation_line", quotation_id=quotation_id,
                    item_id=self.item_id, qty=2, price_yuan="3.41")
        for to_status in ("sent", "accepted"):
            self.submit("/quotations", "transition_quotation", quotation_id=quotation_id,
                        to_status=to_status)
        self.submit("/quotations", "convert", quotation_id=quotation_id)
        self.reject("/quotations", "convert", "已经转过销售单", quotation_id=quotation_id)
        self.assertEqual(len(app.sales.list_orders(self.conn)), 1)
        order_id = app.sales.get_quotation(self.conn, quotation_id)["converted_order_id"]
        order = app.sales.get_order(self.conn, order_id)
        self.assertEqual(order["status"], "draft")
        self.assertEqual(order["lines"][0]["price_cents"], 341)
        order_line_id = order["lines"][0]["id"]

        with self.conn:
            app.sales.transition(self.conn, order_id, "confirmed")
            production_plan = app.plan.create_plan(self.conn, item_id=self.item_id, qty=2,
                                                   sales_order_id=order_id)
            app.plan.release_plan(self.conn, production_plan["id"])
        # 计划下达即推销售单到「已计划」，不再需要回销售页手工点一下
        self.assertEqual(app.sales.get_order(self.conn, order_id)["status"], "planned")

        self.submit("/mes", "create_from_plan", plan_id=production_plan["id"])
        mes = app.mes
        wo_id = mes.list_work_orders(self.conn)[0]["id"]
        self.submit("/mes", "release_wo", wo_id=wo_id, assignee="操作员")
        self.submit("/mes", "start_wo", wo_id=wo_id)
        self.reject("/mes", "report", "超量报工", wo_id=wo_id, qty=3, hours=1.5)
        self.assertEqual(mes.list_work_orders(self.conn)[0]["done_qty"], 0)
        self.submit("/mes", "report", wo_id=wo_id, qty=2, hours=1.5)
        order = mes.list_work_orders(self.conn)[0]
        self.assertEqual((order["status"], order["done_qty"]), ("completed", 2))

        self.submit("/deliveries", "create_delivery", order_id=order_id)
        delivery_id = app.sales.list_deliveries(self.conn)[0]["id"]
        self.submit("/deliveries", "add_delivery_line", delivery_id=delivery_id,
                    item_id=self.item_id, sales_line_id=order_line_id, qty=2)
        status, _, body = self.request("/deliveries")
        self.assertEqual(status, "200 OK")
        self.assertNotIn("可加数量", body)
        self.submit("/deliveries", "post_delivery", delivery_id=delivery_id, warehouse_id=self.warehouse_id)
        self.assertEqual(app.sales.get_order(self.conn, order_id)["status"], "shipped")

        self.submit("/stocktakes", "create_stocktake", warehouse_id=self.warehouse_id)
        stocktake_id = app.stock.list_stocktakes(self.conn)[0]["id"]
        stocktake = app.stock.get_stocktake(self.conn, stocktake_id)
        self.assertEqual(stocktake["lines"][0]["book_qty"], 8)
        self.submit("/stocktakes", "set_count", stocktake_id=stocktake_id, item_id=self.item_id,
                    counted_qty=7)
        self.submit("/stocktakes", "adjust", stocktake_id=stocktake_id)
        self.assertEqual(app.stock.get_stocktake(self.conn, stocktake_id)["status"], "adjusted")
        self.assertEqual(app.stock.list_balances(self.conn)[0]["qty"], 7)

        for path in ("/", "/mes", "/equipment", "/lots", "/stocktakes", "/quotations",
                     "/deliveries", "/lean"):
            with self.subTest(path=path):
                status, _, body = self.request(path)
                self.assertEqual(status, "200 OK", body)


    def test_purchase_receipt_with_optional_lot_number(self):
        with self.conn:
            supplier = app.mdm.create_partner(self.conn, "supplier", "TEST-S", "供应商")
            order = app.purchase.create_order(self.conn, supplier["id"])
            line = app.purchase.add_line(self.conn, order["id"], self.item_id, qty=3, price_cents=100)
            app.purchase.transition(self.conn, order["id"], "ordered")

        status, _, body = self.request("/purchase")
        self.assertEqual(status, "200 OK")
        receipt = next(form for form in FormNames(body).forms if form.get("action") == "receive")
        self.assertEqual(receipt["lot_no"], "")

        for fields, expected_lot in (({"lot_no": "LOT-001"}, "LOT-001"), ({"lot_no": ""}, None), ({}, None)):
            with self.subTest(fields=fields):
                self.submit("/purchase", "receive", po_line_id=line["id"], qty=1,
                            warehouse_id=self.warehouse_id, **fields)
                move = self.conn.execute(
                    "SELECT lot_no, qty FROM stock_moves WHERE kind = 'in_purchase' "
                    "AND ref_type = 'purchase_order' AND ref_id = ? ORDER BY id DESC LIMIT 1",
                    (order["id"],),
                ).fetchone()
                self.assertEqual(tuple(move), (expected_lot, 1))

        received = app.purchase.get_order(self.conn, order["id"])
        self.assertEqual(received["status"], "received")
        self.assertEqual(received["lines"][0]["received_qty"], 3)


    def test_purchase_receipt_lot_appears_on_lots_page(self):
        with self.conn:
            supplier = app.mdm.create_partner(self.conn, "supplier", "TEST-S", "供应商")
            order = app.purchase.create_order(self.conn, supplier["id"])
            line = app.purchase.add_line(self.conn, order["id"], self.item_id, qty=1, price_cents=100)
            app.purchase.transition(self.conn, order["id"], "ordered")

        self.submit("/purchase", "receive", po_line_id=line["id"], qty=1,
                    warehouse_id=self.warehouse_id, lot_no="RECEIPT-LOT-001")

        status, _, body = self.request("/lots")
        self.assertEqual(status, "200 OK")
        self.assertIn("<td>RECEIPT-LOT-001</td>", body)

    def test_purchase_receipt_with_whitespace_lot_stores_null(self):
        with self.conn:
            supplier = app.mdm.create_partner(self.conn, "supplier", "TEST-S", "供应商")
            order = app.purchase.create_order(self.conn, supplier["id"])
            line = app.purchase.add_line(self.conn, order["id"], self.item_id, qty=1, price_cents=100)
            app.purchase.transition(self.conn, order["id"], "ordered")

        self.submit("/purchase", "receive", po_line_id=line["id"], qty=1,
                    warehouse_id=self.warehouse_id, lot_no=" \t  ")

        moves = self.conn.execute(
            "SELECT lot_no FROM stock_moves WHERE kind = 'in_purchase' "
            "AND ref_type = 'purchase_order' AND ref_id = ?",
            (order["id"],),
        ).fetchall()
        self.assertEqual([move["lot_no"] for move in moves], [None])


class AppStartup(unittest.TestCase):
    def test_nonempty_v02_table_prevents_demo_seed(self):
        with TemporaryDirectory() as directory, patch.dict(os.environ, {
            "MFG_DB_PATH": f"{directory}/test.db", "MFG_AUTH_USER": "", "MFG_AUTH_PASS": "",
        }):
            app.db.init_db()
            with closing(app.db.connect()) as conn, conn:
                conn.execute(
                    "INSERT INTO equipments (code, name, created_at, updated_at) VALUES (?, ?, ?, ?)",
                    ("EQ-1", "设备", app.db.now_iso(), app.db.now_iso()),
                )
            with patch.object(app.seed, "seed_demo") as seed_demo, patch.object(app, "make_server"):
                app.main()
            seed_demo.assert_not_called()


if __name__ == "__main__":
    unittest.main()
