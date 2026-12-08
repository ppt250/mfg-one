"""Agent 集成验收 v0.4a：工艺路线/工序流转/图纸锁定 实跑。"""
import io, os, re, sqlite3, sys, urllib.parse, urllib.request, http.cookiejar

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["MFG_DB_PATH"] = "/tmp/mfg_v04a.db"
os.environ["MFG_BACKUP_DIR"] = "/tmp/mfg_v04a_backups"
for p in ("/tmp/mfg_v04a.db", "/tmp/mfg_v04a.db-wal", "/tmp/mfg_v04a.db-shm"):
    if os.path.exists(p):
        os.remove(p)
import db as dbmod, mdm, sales, plan, mes, routing
from seed import seed_demo

conn = dbmod.connect("/tmp/mfg_v04a.db")
dbmod.init_db(conn)
seed_demo(conn)

# 物料 + 图纸版本 + 三步路线（内-外-内）
item = mdm.create_item(conn, code="V4A-1", name="验收法兰", spec="DN80", material="304",
                       unit="件", kind="finished", drawing_no="DWG-V4A", drawing_version="A1",
                       actor="acc")
sup = [p for p in mdm.list_partners(conn) if p["kind"] == "supplier"][0]
routing.upsert_routing(conn, item["id"], "V1.0", actor="acc")
routing.add_step(conn, item["id"], "下料", "internal", None, 10, actor="acc")
routing.add_step(conn, item["id"], "热处理", "outsource", sup["id"], None, actor="acc")
routing.add_step(conn, item["id"], "精车", "internal", None, 30, actor="acc")

import stock
wh = conn.execute("SELECT id FROM warehouses LIMIT 1").fetchone()["id"]
stock.post_move(conn, "adjust", item["id"], wh, 100, actor="acc", note="验收备料")
cust = [p for p in mdm.list_partners(conn) if p["kind"] == "customer"][0]
order = sales.create_order(conn, cust["id"], [{"item_id": item["id"], "qty": 10, "price": 50}], actor="acc")
sales.transition(conn, order["id"], "confirmed", actor="acc")
pl = plan.create_plan(conn, item["id"], 10, sales_order_id=order["id"], actor="acc")
plan.transition(conn, pl["id"], "released", actor="acc")
wo = mes.create_work_order(conn, item["id"], 10, plan_id=pl["id"], actor="acc")
mes.transition(conn, wo["id"], "released", actor="acc")
mes.transition(conn, wo["id"], "in_progress", actor="acc")
ops = mes.list_operations(conn, wo["id"])

import app as appmod
appmod.DB_PATH = "/tmp/mfg_v04a.db"
PORT = 8777
import threading
from wsgiref.simple_server import make_server, WSGIRequestHandler
class Q(WSGIRequestHandler):
    def log_message(self, *a): pass
srv = make_server("127.0.0.1", PORT, appmod.application, handler_class=Q)
threading.Thread(target=srv.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{PORT}"
cj = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))

def call(method, path, data=None, raw=False):
    body = urllib.parse.urlencode(data).encode() if data else None
    req = urllib.request.Request(BASE + path, data=body, method=method)
    try:
        r = opener.open(req, timeout=10)
        t = r.read().decode("utf-8", "replace")
        return r.status, t
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")

s, t = call("POST", "/setup", {"username": "admin", "password": "admin12345", "display_name": "管理员"})
s, t = call("POST", "/login", {"username": "admin", "password": "admin12345"})
checks = []
def chk(name, ok):
    checks.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name)

w = conn.execute("SELECT * FROM work_orders WHERE id=?", (wo["id"],)).fetchone()
chk("快照：图号/图纸版本/路线版本已锁定",
    w["drawing_no_snapshot"] == "DWG-V4A" and w["drawing_version_snapshot"] == "A1" and w["routing_version"] == "V1.0")
chk("工序快照 3 道", len(ops) == 3 and [o["name"] for o in ops] == ["下料", "热处理", "精车"])

# 改主数据与路线，快照不变
mdm.update_item(conn, item["id"], actor="acc", drawing_version="A2")
routing.upsert_routing(conn, item["id"], "V2.0", actor="acc")
routing.add_step(conn, item["id"], "终检", "internal", None, 5, actor="acc")
w2 = conn.execute("SELECT * FROM work_orders WHERE id=?", (wo["id"],)).fetchone()
ops2 = mes.list_operations(conn, wo["id"])
chk("快照不可变：改版后工单仍 A1/V1.0/3 道",
    w2["drawing_version_snapshot"] == "A1" and w2["routing_version"] == "V1.0" and len(ops2) == 3)

op1, op2, op3 = ops2
mes.report_operation(conn, wo["id"], op1["id"], 10, actor="acc")
chk("第一道报满置 done", mes.list_operations(conn, wo["id"])[0]["status"] == "done")
# 委外：发 10 收 6 再收 4
mes.send_outsource(conn, wo["id"], op2["id"], 10, actor="acc")
mes.receive_outsource(conn, wo["id"], op2["id"], 6, actor="acc")
o2 = mes.list_operations(conn, wo["id"])[1]
chk("委外部分收回未完工、在外 4", o2["status"] != "done" and float(o2["out_pending_qty"]) == 4.0)
# 第三道此时上限 = 委外 done(6)
try:
    mes.report_operation(conn, wo["id"], op3["id"], 7, actor="acc")
    chk("第三道超上限拦截", False)
except ValueError:
    chk("第三道超上限拦截", True)
mes.report_operation(conn, wo["id"], op3["id"], 6, actor="acc")
mes.receive_outsource(conn, wo["id"], op2["id"], 4, actor="acc")
o2 = mes.list_operations(conn, wo["id"])[1]
chk("委外收齐置 done", o2["status"] == "done")
mes.report_operation(conn, wo["id"], op3["id"], 4, actor="acc")
w3 = conn.execute("SELECT * FROM work_orders WHERE id=?", (wo["id"],)).fetchone()
chk("末道满量工单自动 completed 且 done=10", w3["status"] == "completed" and float(w3["done_qty"]) == 10.0)
fg = conn.execute("SELECT COALESCE(SUM(qty),0) q FROM stock_moves WHERE item_id=? AND kind='in_prod'", (item["id"],)).fetchone()["q"]
chk("口径确认：完工不自动入库（既有口径，黄金链轮待裁定）", float(fg) == 0.0)
# 有工序工单走旧 report 抛错
try:
    mes.report(conn, wo["id"], 1, actor="acc")
    chk("有工序工单旧 report 被拦", False)
except ValueError:
    chk("有工序工单旧 report 被拦", True)
# 工序软删封口
try:
    dbmod.soft_delete(conn, "wo_operations", op1["id"], actor="acc")
    chk("wo_operations 软删封口", False)
except ValueError:
    chk("wo_operations 软删封口", True)

s, t = call("GET", "/mes")
chk("/mes 显示工序与快照 A1", s == 200 and "下料" in t and "热处理" in t and "A1" in t)
s, t = call("GET", f"/items/{item['id']}")
chk("物料页显示路线与图纸版本", s == 200 and "工艺路线" in t and "A2" in t)

# 旧式备份（缺新表）恢复
old = sqlite3.connect("/tmp/mfg_old.db")
if os.path.exists("/tmp/mfg_old.db"):
    os.remove("/tmp/mfg_old.db")
old = sqlite3.connect("/tmp/mfg_old.db")
src = sqlite3.connect("/tmp/mfg_v04a.db")
src.backup(old)
for tbl in ("routings", "routing_steps", "wo_operations"):
    old.execute(f"DROP TABLE IF EXISTS {tbl}")
old.commit(); old.close(); src.close()
os.makedirs("/tmp/mfg_v04a_backups", exist_ok=True)
import shutil
shutil.copy("/tmp/mfg_old.db", "/tmp/mfg_v04a_backups/mfg-legacy-backup.db")
s, t = call("POST", "/admin", {"action": "restore_backup", "filename": "mfg-legacy-backup.db"})
s, t = call("POST", "/login", {"username": "admin", "password": "admin12345"})
s, t = call("GET", "/mes")
chk("旧备份恢复后 /mes 可打开", s == 200)
conn2 = dbmod.connect("/tmp/mfg_v04a.db")
chk("恢复后新表被迁移补齐",
    conn2.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='wo_operations'").fetchone() is not None)

srv.shutdown()
bad = [n for n, ok in checks if not ok]
print(f"\n{len(checks) - len(bad)}/{len(checks)} passed")
sys.exit(1 if bad else 0)
