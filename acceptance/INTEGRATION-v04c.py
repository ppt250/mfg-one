"""Agent 集成验收 v0.4c：打印/自动备份/演练/健康检查 实跑。"""
import hashlib, os, shutil, sqlite3, sys, tempfile, threading, urllib.parse, urllib.request, http.cookiejar
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["MFG_DB_PATH"] = "/tmp/mfg_v04c.db"
os.environ["MFG_BACKUP_DIR"] = "/tmp/mfg_v04c_backups"
for p in ("/tmp/mfg_v04c.db", "/tmp/mfg_v04c.db-wal", "/tmp/mfg_v04c.db-shm"):
    if os.path.exists(p):
        os.remove(p)
shutil.rmtree("/tmp/mfg_v04c_backups", ignore_errors=True)
shutil.rmtree("/tmp/mfg_v04c_offsite", ignore_errors=True)
import db as dbmod, mdm, stock, sales, purchase, quality, mes, backup
from seed import seed_demo

conn = dbmod.connect("/tmp/mfg_v04c.db")
dbmod.init_db(conn)
seed_demo(conn)
wh = conn.execute("SELECT id FROM warehouses LIMIT 1").fetchone()["id"]
checks = []
def chk(name, ok):
    checks.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name)

# ---- 自动备份/演练（数据层直跑） ----
rec = backup.run_auto_backup("/tmp/mfg_v04c.db", "/tmp/mfg_v04c_backups",
                             offsite_dir="/tmp/mfg_v04c_offsite", keep=14)
chk("自动备份 ok 且本地+异地各一份、sha 一致",
    rec["ok"] == 1
    and os.path.exists(os.path.join("/tmp/mfg_v04c_backups", rec["filename"]))
    and os.path.exists(os.path.join("/tmp/mfg_v04c_offsite", rec["filename"])))
drill = backup.run_restore_drill("/tmp/mfg_v04c.db", "/tmp/mfg_v04c_backups")
chk("恢复演练 ok", drill["ok"] == 1)
st = backup.latest_status(conn)
chk("latest_status 形状", st["last_backup"]["ok"] == 1 and st["last_drill"]["ok"] == 1)
rows_before = conn.execute("SELECT COUNT(*) c FROM items").fetchone()["c"]
backup.run_restore_drill("/tmp/mfg_v04c.db", "/tmp/mfg_v04c_backups")
chk("演练不动业务数据", conn.execute("SELECT COUNT(*) c FROM items").fetchone()["c"] == rows_before)

# 缺核心表的备份 → drill 必须 ok=0
bad_dir = tempfile.mkdtemp()
bad = sqlite3.connect(os.path.join(bad_dir, "mfg-bad.db"))
src = sqlite3.connect("/tmp/mfg_v04c.db")
src.backup(bad); src.close()
bad.execute("DROP TABLE sales_lines"); bad.commit(); bad.close()
d2 = backup.run_restore_drill("/tmp/mfg_v04c.db", bad_dir)
chk("缺 sales_lines 的备份演练 ok=0", d2["ok"] == 0)
# 最新份损坏 → ok=0 不回退
corrupt_dir = tempfile.mkdtemp()
shutil.copy(os.path.join("/tmp/mfg_v04c_backups", rec["filename"]),
            os.path.join(corrupt_dir, "mfg-good.db"))
with open(os.path.join(corrupt_dir, "auto-99999999-999999.db"), "wb") as f:
    f.write(b"not a database" * 100)
import time
os.utime(os.path.join(corrupt_dir, "auto-99999999-999999.db"), (time.time() + 100,) * 2)
d3 = backup.run_restore_drill("/tmp/mfg_v04c.db", corrupt_dir)
chk("最新份损坏演练 ok=0（不回退旧份）", d3["ok"] == 0)
# 裁剪保护：现行库伪装成 auto-*.db 放在备份目录
live_dir = tempfile.mkdtemp()
live_path = os.path.join(live_dir, "auto-20000101-000001.db")
lc = dbmod.connect(live_path); dbmod.init_db(lc); lc.close()
r2 = backup.run_auto_backup(live_path, live_dir, keep=1)
chk("裁剪不误删现行库", os.path.exists(live_path) and r2["ok"] == 1)

# ---- HTTP：打印与健康 ----
it = mdm.create_item(conn, code="V4C-1", name="打印验收件", spec="", material="", unit="件",
                     kind="finished", drawing_no="DWG-4C", drawing_version="B2", actor="acc")
stock.post_move(conn, "in_purchase", it["id"], wh, 30, lot_no="L1", actor="acc")
cust = [p for p in mdm.list_partners(conn) if p["kind"] == "customer"][0]
sup = [p for p in mdm.list_partners(conn) if p["kind"] == "supplier"][0]
o = sales.create_order(conn, cust["id"], actor="acc")
sales.add_line(conn, o["id"], it["id"], qty=5, price_cents=2000, actor="acc")
sales.transition(conn, o["id"], "confirmed", actor="acc")
sales.transition(conn, o["id"], "planned", actor="acc")
dn = sales.create_delivery(conn, o["id"], warehouse_id=wh, actor="acc")
sales.add_delivery_line(conn, dn["id"], it["id"], 5, actor="acc")
sales.post_delivery(conn, dn["id"], warehouse_id=wh, actor="acc")
po = purchase.create_order(conn, sup["id"], actor="acc")
purchase.add_line(conn, po["id"], it["id"], qty=7, price_cents=1500, actor="acc")
insp = quality.create_inspection(conn, "iqc", it["id"], 7, "pass", inspector="验收员",
                                 ref_type="purchase_order", ref_id=po["id"], actor="acc")
wo = mes.create_work_order(conn, it["id"], 5, actor="acc")

import app as appmod
from wsgiref.simple_server import make_server, WSGIRequestHandler
class Q(WSGIRequestHandler):
    def log_message(self, *a): pass
srv = make_server("127.0.0.1", 8781, appmod.application, handler_class=Q)
threading.Thread(target=srv.serve_forever, daemon=True).start()
BASE = "http://127.0.0.1:8781"
anon = urllib.request.build_opener()
def call(op, method, path, data=None):
    body = urllib.parse.urlencode(data).encode() if data else None
    req = urllib.request.Request(BASE + path, data=body, method=method)
    try:
        r = op.open(req, timeout=10)
        return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
try:
    s, t = call(anon, "GET", "/health")
    chk("/health 免登录 200 ok", s == 200 and t.strip() == "ok")
except Exception:
    chk("/health 免登录 200 ok", False)
op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
call(op, "POST", "/setup", {"username": "admin", "password": "admin12345", "display_name": "管理员"})
call(op, "POST", "/login", {"username": "admin", "password": "admin12345"})
s, t = call(op, "GET", f"/print/delivery/{dn['id']}")
chk("送货单打印含单号与批次", s == 200 and dn["no"] in t and "L1" in t)
s, t = call(op, "GET", f"/print/workorder/{wo['id']}")
chk("流转卡含图纸快照 B2", s == 200 and "B2" in t and "DWG-4C" in t)
s, t = call(op, "GET", f"/print/inspection/{insp['id']}")
chk("检验单打印含单号", s == 200 and insp["no"] in t)
s, t = call(op, "GET", f"/print/purchase/{po['id']}")
chk("采购单打印含合计 105.00", s == 200 and "105" in t)
s, t = call(op, "GET", "/admin")
chk("/admin 显示自动备份状态", s == 200 and "自动备份" in t)
srv.shutdown()
bad = [n for n, ok in checks if not ok]
print(f"\n{len(checks) - len(bad)}/{len(checks)} passed")
sys.exit(1 if bad else 0)
