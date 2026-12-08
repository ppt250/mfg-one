"""往来页（v1.0）的合并、别名与对账口径。

这一页合并了原来三个导航项，最怕两件事：
1. 合并把旧链接弄坏——报表钻取、看板卡片、书签都还指着 /receivables。
2. 对账表另算一套数——它对不上应收页和财务概览，人就不敢用。

所以测试全部对着同一份业务数据逐条核对，而不是只看页面能不能打开。
"""

from __future__ import annotations

import os
import re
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
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import app  # noqa: E402
import db  # noqa: E402
import finance  # noqa: E402
import purchase  # noqa: E402
from test_bi import ReportBase  # noqa: E402


class QuietHandler(WSGIRequestHandler):
    def log_message(self, *_):
        pass


def text_of(html):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))


def main_rows(html, table_title):
    """取出某个 sheet 里的主表行文本（跳过展开行）。"""
    start = html.find(table_title)
    assert start >= 0, f"页面上没有 {table_title}"
    block = html[start:start + 200000]
    body = block.find("<tbody>")
    rows = []
    for row in re.findall(r'<tr class="rec"[^>]*>(.*?)</tr>', block[body:], re.S):
        rows.append(text_of(row).strip())
    return rows


def total_row(html):
    match = re.search(r'<tr class="total">(.*?)</tr>', html, re.S)
    if not match:
        return []
    return [cell.strip() for cell in re.findall(r"<td[^>]*>(.*?)</td>", match.group(1), re.S)]


class PartyBase(ReportBase):
    """在报表夹具之上补一张应付，让「对账」两边都有数。"""

    def setUp(self) -> None:
        super().setUp()
        with closing(db.connect()) as conn, conn:
            order = purchase.create_order(conn, self.supplier["id"],
                                          order_date=self.today, actor="tester")
            finance.accrue_payable(conn, order["id"], 50000, order["no"],
                                   self.supplier["id"], actor="tester")
            self.purchase_order = order


class TestPartyHttp(PartyBase):
    def setUp(self) -> None:
        super().setUp()
        self.server = make_server("127.0.0.1", 0, app.application, handler_class=QuietHandler)
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
        self._cookie = ""

    def request(self, path, *, fields=None, **headers):
        headers.setdefault("Cookie", self._cookie)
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
        code, headers, _ = self.request("/login", fields={
            "username": username, "password": f"{username}-pass"}, Cookie="")
        self.assertEqual(code, 303)
        self._cookie = headers["Set-Cookie"].split(";", 1)[0]
        return self._cookie

    # ------------------------------------------------------------------ 结构

    def test_four_tabs_on_one_page(self):
        cookie = self.session("admin1")
        code, _, html = self.request("/party", Cookie=cookie)
        self.assertEqual(code, 200)
        for key, label in app.PARTY_TABS:
            self.assertIn(f'href="/party?tab={key}"', html)
            self.assertIn(f">{label}<em>", html)
        self.assertIn('href="/party?tab=ar" aria-current=page', html)
        self.assertIn('href="/party" aria-current=page', html)
        self.assertIn("应收单据", html)
        self.assertNotIn("应付单据", html)

    def test_unknown_tab_falls_back_to_receivable(self):
        cookie = self.session("admin1")
        code, _, html = self.request("/party?tab=zzz", Cookie=cookie)
        self.assertEqual(code, 200)
        self.assertIn("应收单据", html)
        self.assertIn('href="/party?tab=ar" aria-current=page', html)

    def test_statement_tab_lists_units(self):
        cookie = self.session("admin1")
        code, _, html = self.request("/party?tab=stmt", Cookie=cookie)
        self.assertEqual(code, 200)
        rows = main_rows(html, "往来对账")
        self.assertEqual(len(rows), 2)  # 一个客户欠我们，一个供应商我们欠
        self.assertTrue(any("客户" in row for row in rows))
        self.assertTrue(any("供应商" in row for row in rows))

    # -------------------------------------------------------------- 旧链接

    def test_old_paths_render_the_same_tab(self):
        cookie = self.session("admin1")
        cases = {"/receivables": "ar", "/payables": "ap", "/payments": "pay"}
        for path, tab in cases.items():
            with self.subTest(path=path):
                code, _, html = self.request(path, Cookie=cookie)
                self.assertEqual(code, 200)
                self.assertIn(f'href="/party?tab={tab}" aria-current=page', html)
                self.assertIn('href="/party" aria-current=page', html)
                self.assertIn(f"往来 · ", html)

    def test_receivable_list_identical_through_both_paths(self):
        cookie = self.session("admin1")
        _, _, direct = self.request("/party?tab=ar", Cookie=cookie)
        _, _, alias = self.request("/receivables", Cookie=cookie)
        self.assertEqual(main_rows(direct, "应收单据"), main_rows(alias, "应收单据"))
        self.assertEqual(total_row(direct), total_row(alias))

    # -------------------------------------------------------------- 搜索

    def test_statement_search_keeps_tab_and_explains_empty(self):
        """对账页单位一多就得搜；搜完不能把人甩回应收。"""
        cookie = self.session("admin1")
        code, _, html = self.request("/party?tab=stmt&" + urlencode({"q": "客户"}), Cookie=cookie)
        self.assertEqual(code, 200)
        self.assertEqual(len(main_rows(html, "往来对账")), 1)
        # 搜索表单用 hidden 把页签带回去，否则提交后落到 /party 的默认页签
        self.assertIn('<input type="hidden" name="tab" value="stmt">', html)
        # 口令不许进 hidden
        self.assertNotIn('name="k"', html)

        _, _, empty = self.request("/party?tab=stmt&q=zzz", Cookie=cookie)
        self.assertIn("没有匹配「zzz」的往来单位", empty)
        self.assertNotIn("发货过账或采购收货后会自动生成", empty)

    # ---------------------------------------------------------------- 口径

    def test_statement_totals_match_finance_summary(self):
        cookie = self.session("admin1")
        _, _, html = self.request("/party?tab=stmt", Cookie=cookie)
        with closing(db.connect()) as conn:
            summary = finance.summary(conn)
        total = total_row(html)
        # 合计行首格是展开位，之后依次是「合计 / 家数 / 未收 / 逾期未收 / 未付 / 逾期未付 / 净额 / 单据」
        self.assertEqual(total[3], f"{summary['ar_cents'] // 100:,}.{summary['ar_cents'] % 100:02d}")
        self.assertEqual(total[4], f"{summary['overdue_cents'] // 100:,}.{summary['overdue_cents'] % 100:02d}")
        self.assertEqual(total[5], f"{summary['ap_cents'] // 100:,}.{summary['ap_cents'] % 100:02d}")
        net = summary["ar_cents"] - summary["ap_cents"]
        self.assertEqual(total[7], f"{net // 100:,}.{net % 100:02d}")

    def test_statement_row_matches_receivable_row(self):
        cookie = self.session("admin1")
        _, _, stmt = self.request("/party?tab=stmt", Cookie=cookie)
        _, _, ar = self.request("/party?tab=ar", Cookie=cookie)
        rows = [row for row in main_rows(stmt, "往来对账") if "客户" in row]
        self.assertEqual(len(rows), 1)
        # 客户行未收 = 应收页合计未收
        self.assertIn("600.00", rows[0])
        self.assertEqual(total_row(ar)[6], "600.00")

    # ------------------------------------------------------------ 收款闭环

    def test_collect_prefills_remaining_and_redirects_back(self):
        cookie = self.session("admin1")
        _, _, html = self.request("/party?tab=ar", Cookie=cookie)
        self.assertIn('value="600.00"', html)
        with closing(db.connect()) as conn:
            record = conn.execute(
                "SELECT id FROM fin_receivables WHERE status = 'open' AND deleted_at IS NULL"
            ).fetchone()
        code, headers, _ = self.request("/receivables", Cookie=cookie, fields={
            "action": "settle_receivable", "receivable_id": record["id"], "amount_yuan": "600.00",
        })
        self.assertEqual((code, headers.get("Location")), (303, "/receivables"))
        _, _, after = self.request("/receivables", Cookie=cookie)
        self.assertIn("已结清", after)
        self.assertEqual(total_row(after)[6], "0.00")

    def test_warehouse_role_cannot_collect(self):
        cookie = self.session("wh1")
        code, _, html = self.request("/party?tab=ar", Cookie=cookie)
        self.assertEqual(code, 403)
        self.assertNotIn('action="settle_receivable"', html)
        self.assertNotIn("应收单据", html)
        code, _, _ = self.request("/receivables", Cookie=cookie, fields={
            "action": "settle_receivable", "receivable_id": "1", "amount_yuan": "600.00",
        })
        self.assertEqual(code, 403)


if __name__ == "__main__":
    unittest.main()
