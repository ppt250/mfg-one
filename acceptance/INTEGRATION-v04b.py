"""Agent 集成验收 v0.4b：冻结隔离/领料退料/案件闸门 实跑。"""
import os, sys, threading, urllib.parse, urllib.request, http.cookiejar
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["MFG_DB_PATH"] = "/tmp/mfg_v04b.db"
os.environ["MFG_BACKUP_DIR"] = "/tmp/mfg_v04b_backups"
for p in ("/tmp/mfg_v04b.db", "/tmp/mfg_v04b.db-wal", "/tmp/mfg_v04b.db-shm"):
    if os.path.exists(p):
        os.remove(p)
import db as dbmod, mdm, stock, quality, sales, mes, plan
from seed import seed_demo

conn = dbmod.connect("/tmp/mfg_v04b.db")
dbmod.init_db(conn)
seed_demo(conn)
wh = conn.execute("SELECT id FROM warehouses LIMIT 1").fetchone()["id"]
checks = []
def chk(name, ok):
    checks.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name)

# 物料1：批次 A=60（先入）、B=40
it1 = mdm.create_item(conn, code="V4B-1", name="隔离验收件", spec="", material="", unit="件",
                      kind="raw", actor="acc")
stock.post_move(conn, "in_purchase", it1["id"], wh, 60, lot_no="A", actor="acc")
stock.post_move(conn, "in_purchase", it1["id"], wh, 40, lot_no="B", actor="acc")
stock.freeze(conn, it1["id"], wh, 20, lot_no="A", actor="acc", note="检验隔离")
chk("冻结后可用：A 40 / 总 80",
    float(stock.available_qty(conn, it1["id"], wh, "A")) == 40.0
    and float(stock.available_qty(conn, it1["id"], wh)) == 80.0)
# 发货 50：FIFO 先 A 可用 40，再 B 10
cust = [p for p in mdm.list_partners(conn) if p["kind"] == "customer"][0]
o = sales.create_order(conn, cust["id"], actor="acc")
sales.add_line(conn, o["id"], it1["id"], qty=50, price_cents=1000, actor="acc")
sales.transition(conn, o["id"], "confirmed", actor="acc")
sales.transition(conn, o["id"], "planned", actor="acc")
dn = sales.create_delivery(conn, o["id"], warehouse_id=wh, actor="acc")
sales.add_delivery_line(conn, dn["id"], it1["id"], 50, actor="acc")
sales.post_delivery(conn, dn["id"], warehouse_id=wh, actor="acc")
lots = {r["lot_no"]: float(r["qty"]) for r in stock.lot_balances(conn, it1["id"], wh)}
chk("发货跳过冻结：A 剩 20（全冻结）/ B 剩 30", lots.get("A") == 20.0 and lots.get("B") == 30.0)
chk("冻结部分发不出：A 可用 0", float(stock.available_qty(conn, it1["id"], wh, "A")) == 0.0)

# 案件闸门
case = quality.create_case(conn, "V4B 隔离案件", actor="acc")
fz = quality.freeze_for_case(conn, case["id"], it1["id"], wh, 5, lot_no="B", actor="acc")
for _ in range(7):
    quality.advance_case(conn, case["id"], actor="acc")
try:
    quality.advance_case(conn, case["id"], actor="acc")
    chk("有活跃冻结时案件关闭被拦", False)
except ValueError:
    chk("有活跃冻结时案件关闭被拦", True)
stock.release_freeze(conn, fz["id"], actor="acc")
closed = quality.advance_case(conn, case["id"], actor="acc")
chk("放行后案件可关闭", closed["status"] == "closed")

# 领料/退料
it2 = mdm.create_item(conn, code="V4B-2", name="领料验收料", spec="", material="", unit="件",
                      kind="raw", actor="acc")
stock.post_move(conn, "in_purchase", it2["id"], wh, 100, actor="acc")
wo = mes.create_work_order(conn, it2["id"], 5, actor="acc")
mes.transition(conn, wo["id"], "released", actor="acc")
mes.transition(conn, wo["id"], "in_progress", actor="acc")
stock.issue_to_workorder(conn, wo["id"], it2["id"], wh, 8, actor="acc")
stock.return_from_workorder(conn, wo["id"], it2["id"], wh, 3, actor="acc")
chk("净领料 5", float(stock.workorder_material_balance(conn, wo["id"], it2["id"])) == 5.0)
try:
    stock.return_from_workorder(conn, wo["id"], it2["id"], wh, 6, actor="acc")
    chk("退料超净额被拦", False)
except ValueError:
    chk("退料超净额被拦", True)
stock.post_move(conn, "adjust", it2["id"], wh, 2, note="退料区盘盈", ref_type="work_order",
                ref_id=wo["id"], actor="acc")
chk("「退料区盘盈」不误计退料", float(stock.workorder_material_balance(conn, wo["id"], it2["id"])) == 5.0)

# 整仓报废 FIFO 分配
it3 = mdm.create_item(conn, code="V4B-3", name="报废验收件", spec="", material="", unit="件",
                      kind="raw", actor="acc")
stock.post_move(conn, "in_purchase", it3["id"], wh, 60, lot_no="A", actor="acc")
stock.post_move(conn, "in_purchase", it3["id"], wh, 40, lot_no="B", actor="acc")
fz3 = stock.freeze(conn, it3["id"], wh, 30, actor="acc", note="整仓隔离")
stock.scrap_freeze(conn, fz3["id"], actor="acc")
lots3 = {r["lot_no"]: float(r["qty"]) for r in stock.lot_balances(conn, it3["id"], wh)}
bal3 = [b for b in stock.list_balances(conn) if b["item_id"] == it3["id"] and b["warehouse_id"] == wh][0]
chk("整仓报废 FIFO：A 30 / B 40，仓余额 70 可用 70",
    lots3.get("A") == 30.0 and lots3.get("B") == 40.0
    and float(bal3["qty"]) == 70.0 and float(bal3["available_qty"]) == 70.0)

# HTTP 层：权限边界与页面数字
import app as appmod
from wsgiref.simple_server import make_server, WSGIRequestHandler
class Q(WSGIRequestHandler):
    def log_message(self, *a): pass
srv = make_server("127.0.0.1", 8778, appmod.application, handler_class=Q)
threading.Thread(target=srv.serve_forever, daemon=True).start()
BASE = "http://127.0.0.1:8778"
def opener_new():
    return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
def call(op, method, path, data=None):
    body = urllib.parse.urlencode(data).encode() if data else None
    req = urllib.request.Request(BASE + path, data=body, method=method)
    try:
        r = op.open(req, timeout=10)
        return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
op = opener_new()
call(op, "POST", "/setup", {"username": "admin", "password": "admin12345", "display_name": "管理员"})
call(op, "POST", "/login", {"username": "admin", "password": "admin12345"})
call(op, "POST", "/admin", {"action": "create_user", "username": "wh1", "password": "whpass1234",
                            "role": "warehouse", "display_name": "仓管"})
case2 = quality.create_case(conn, "V4B 权限案件", actor="acc")
fz2 = quality.freeze_for_case(conn, case2["id"], it1["id"], wh, 2, lot_no="B", actor="acc")
opw = opener_new()
call(opw, "POST", "/login", {"username": "wh1", "password": "whpass1234"})
s, t = call(opw, "POST", "/stock", {"action": "release_freeze", "freeze_id": str(fz2["id"])})
row = conn.execute("SELECT status FROM stock_freezes WHERE id=?", (fz2["id"],)).fetchone()
chk("仓管在 /stock 放行案件冻结被拦（400 且仍冻结）", s == 400 and row["status"] == "frozen")
s, t = call(op, "GET", "/stock")
chk("/stock 页面含冻结/可用列", s == 200 and "冻结" in t and "可用" in t)
srv.shutdown()
bad = [n for n, ok in checks if not ok]
print(f"\n{len(checks) - len(bad)}/{len(checks)} passed")
sys.exit(1 if bad else 0)
