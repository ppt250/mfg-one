"""Agent 集成验收 v0.7：报表口径自证（报表数 = 单据数）。

做法：真的建一套单据（入库→工单→报工→完工→归集成本→发货→应收），
然后逐项把报表里的数字和源单据的 SQL 汇总对账；再验权限与 CSV 导出。

跑法：python acceptance/INTEGRATION-v07.py
"""
import os
import shutil
import sys
import tempfile
import threading
import urllib.parse
import urllib.request
import http.cookiejar
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler
from wsgiref.simple_server import make_server, WSGIRequestHandler

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

WORK = tempfile.mkdtemp(prefix="mfg_v07_")
os.environ["MFG_DB_PATH"] = os.path.join(WORK, "v07.db")

import accounts  # noqa: E402
import app  # noqa: E402
import bi  # noqa: E402
import db as dbmod  # noqa: E402
import finance  # noqa: E402
import mdm  # noqa: E402
import mes  # noqa: E402
import quality  # noqa: E402
import sales  # noqa: E402
import stock  # noqa: E402

checks = []


def chk(name, ok):
    checks.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name)


conn = dbmod.connect()
dbmod.init_db(conn)
today = date.today()
wh = mdm.create_warehouse(conn, "WH-01", "主仓", actor="v07")
fg = mdm.create_item(conn, "FG-1", "成品", kind="finished", cost_cents=12000, actor="v07")
rm = mdm.create_item(conn, "RM-1", "原料", kind="raw", cost_cents=300, actor="v07")
cus = mdm.create_partner(conn, "customer", "C-1", "客户甲", actor="v07")
sup = mdm.create_partner(conn, "supplier", "S-1", "供应商乙", actor="v07")

stock.post_move(conn, kind="in_purchase", item_id=rm["id"], warehouse_id=wh["id"],
                qty=500, actor="v07")
stock.post_move(conn, kind="in_prod", item_id=fg["id"], warehouse_id=wh["id"],
                qty=30, actor="v07")

order = sales.create_order(conn, cus["id"], order_date=today.isoformat(),
                           due_date=(today + timedelta(days=15)).isoformat(), actor="v07")
line = sales.add_line(conn, order["id"], fg["id"], qty=10, price_cents=20000, actor="v07")
sales.transition(conn, order["id"], "confirmed", actor="v07")
sales.transition(conn, order["id"], "planned", actor="v07")
delivery = sales.create_delivery(conn, order["id"], warehouse_id=wh["id"], actor="v07")
sales.add_delivery_line(conn, delivery["id"], fg["id"], qty=10,
                        sales_line_id=line["id"], actor="v07")
sales.post_delivery(conn, delivery["id"], warehouse_id=wh["id"], actor="v07")

wo = mes.create_work_order(conn, fg["id"], qty=10, actor="v07")
mes.release_work_order(conn, wo["id"], actor="v07")
mes.transition(conn, wo["id"], "in_progress", actor="v07")
mes.report(conn, wo["id"], qty=10, hours=6, actor="v07")
cost = finance.compute_cost(conn, wo["id"], actor="v07")

quality.create_inspection(conn, "fqc", fg["id"], 10, "fail", inspector="检验", actor="v07")

# 部分回款：收 800 元
receivable = conn.execute("SELECT id, amount_cents FROM fin_receivables").fetchone()
finance.register_payment(conn, "receipt", cus["id"], 80000,
                         [("receivable", receivable["id"], 80000)], actor="v07")

for name, role in (("boss", "admin"), ("seller", "sales"), ("worker", "production")):
    accounts.create_user(conn, name, f"{name}-pass", role, name, "v07")

start, end = bi.parse_range({"range": "year"})


def report(view):
    return bi.report(conn, view, start, end)


def kpis(view):
    return {item["label"]: item["value"] for item in report(view)["kpis"]}


# ---- 1. 发货额与订单额必须等于单据金额 ----
delivered = kpis("sales")["发货额"]
expected = conn.execute("""
    SELECT SUM(CAST(ROUND(dl.qty * sl.price_cents) AS INTEGER)) FROM delivery_lines dl
    JOIN deliveries d ON d.id = dl.delivery_id JOIN sales_lines sl ON sl.id = dl.sales_line_id
    WHERE d.status = 'posted' AND dl.deleted_at IS NULL
""").fetchone()[0]
chk("发货额 = 发货行 × 订单单价（2000 元）", delivered == 200000 and delivered == expected)
chk("新签订单 = 订单行金额（2000 元）", kpis("sales")["新签订单"] == 200000)
chk("客户排行金额与发货额同源", report("sales")["tables"][0]["rows"][0][2] == 200000)

# ---- 2. 应收：报表账龄合计 = 财务模块账龄合计 = 单据余额 ----
ar = kpis("overview")["应收余额"]
aging_total = sum(bucket["cents"] for bucket in finance.aging(conn, "receivable"))
overview_aging = sum(row[2] for row in report("overview")["tables"][0]["rows"])
chk("应收余额 = 账龄合计 = 2000−800 元", ar == 120000 == aging_total == overview_aging)
chk("回款 = 800 元", kpis("sales")["回款"] == 80000)

# ---- 3. 成本：三块相加等于合计，覆盖率 100% ----
cost_kpi = kpis("cost")
chk("成本三块相加 = 归集合计", cost_kpi["材料"] + cost_kpi["人工"] + cost_kpi["制造费用"]
    == cost_kpi["归集成本合计"] == cost["total_cents"])
chk("成本覆盖率 100%（1/1 张完工工单已归集）", cost_kpi["成本覆盖率"] == 100.0)

# ---- 4. 库存：报表金额 = 余额表 × 标准成本 ----
stock_value = kpis("inventory")["库存金额"]
expected_value = conn.execute("""
    SELECT SUM(CAST(ROUND(b.qty * i.cost_cents) AS INTEGER)) FROM stock_balances b
    JOIN items i ON i.id = b.item_id WHERE b.qty > 0
""").fetchone()[0]
chk("库存金额 = 余额 × 标准成本（成品 20×120 + 原料 500×3）",
    stock_value == expected_value == 20 * 12000 + 500 * 300)

# ---- 5. 生产与质量 ----
prod = kpis("production")
chk("完工工单 1 张、报工 6 小时", prod["完工工单"] == 1 and prod["报工工时"] == 6)
qa = kpis("quality")
chk("检验 1 批不合格、合格率 0%、案件 1 件", qa["检验批数"] == 1 and qa["合格率"] == 0.0
    and qa["新开案件"] == 1)

# ---- 6. 数据完整度自检为 0（这条链没有缺口）----
gate = bi.data_quality(conn)
chk("数据完整度自检全过", gate["ok"] is True)

# ---- 7. 风险暴露：把一张完工工单的成本删掉，报表必须自己报出来 ----
conn.execute("UPDATE fin_costs SET deleted_at = ? WHERE work_order_id = ?",
             (dbmod.now_iso(), wo["id"]))
conn.commit()
gate = bi.data_quality(conn)
flagged = {item["label"]: item["value"] for item in gate["items"]}
chk("完工未归集成本被报表自曝（1 张）", flagged["完工但未归集成本"] == 1 and gate["ok"] is False)
conn.execute("UPDATE fin_costs SET deleted_at = NULL WHERE work_order_id = ?", (wo["id"],))
conn.commit()

# ---- 8. 区间与非法输入 ----
try:
    bi.parse_range({"from": "2026-02-02", "to": "2026-01-01"})
    chk("倒置区间被拒", False)
except ValueError:
    chk("倒置区间被拒", True)
chk("默认区间为本月 1 日到今天",
    bi.parse_range({}) == (today.replace(day=1).isoformat(), today.isoformat()))


# ---- 9. HTTP 层：权限、导出、404/400 ----
class Quiet(WSGIRequestHandler):
    def log_message(self, *_):
        pass


server = make_server("127.0.0.1", 0, app.application, handler_class=Quiet)
threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
BASE = f"http://127.0.0.1:{server.server_port}"


def session(user):
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    opener.open(BASE + "/login", urllib.parse.urlencode(
        {"username": user, "password": f"{user}-pass"}).encode()).read()
    return opener


def get(opener, path):
    try:
        with opener.open(BASE + path) as response:
            return response.status, response.read().decode(), dict(response.headers)
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode(), dict(error.headers)


boss = session("boss")
code, html, _ = get(boss, "/bi?view=overview&range=year")
chk("老板看经营总览 200 且有 KPI 与图表", code == 200 and 'class="kpi"' in html
    and "<svg" in html and "口径说明" in html)
code, html, _ = get(boss, "/bi?view=inventory&range=year")
chk("库存报表 200 且有合计行", code == 200 and 'class="total"' in html)

seller = session("seller")
code, html, _ = get(seller, "/bi")
chk("销售角色进报表落在销售页", code == 200 and "报表 · 销售" in html)
code, html, _ = get(seller, "/bi?view=cost")
chk("销售角色看成本被拒 403", code == 403 and "无权查看此报表" in html)
code, html, _ = get(seller, "/bi/export?view=overview")
chk("销售角色导出总览被拒 403", code == 403)

code, html, headers = get(boss, "/bi/export?view=sales&range=year")
chk("CSV 导出 200、附件头、含金额 2000.00",
    code == 200 and "attachment" in headers.get("Content-Disposition", "")
    and "2000.00" in html)
code, _, _ = get(boss, "/bi?view=nope")
chk("未知报表 400", code == 400)
code, _, _ = get(boss, "/bi?from=2026-99-01")
chk("非法日期 400", code == 400)
with conn:
    logs = conn.execute("SELECT COUNT(*) FROM audit_logs WHERE action = 'export'").fetchone()[0]
chk("导出留审计痕迹", logs >= 1)

server.shutdown()
conn.close()
shutil.rmtree(WORK, ignore_errors=True)

passed = sum(1 for _, ok in checks if ok)
print(f"\n{passed}/{len(checks)} passed")
sys.exit(0 if passed == len(checks) else 1)
