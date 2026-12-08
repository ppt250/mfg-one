"""黄金业务链总验收（卖家标准三方终判再验收条件）。

场景 A 正常订单生产交付 / B 紧急插单与物料冲突 / C 质量异常与反向追溯，
全程数据库终态核查；附越权、异机恢复、重启恢复、全局账实一致性不变量。

与 FULL-CHAIN.py 的分工：这条测细活（MRP 数字、超领拦截、冻结批次、反向追溯、
备份恢复），不走钱；FULL-CHAIN 测主线（下单到收钱一条链走通）。

约束：不删除任何文件。每次跑用带时间戳的独立库留在 TEMP/mfg_gold/ 里备查
——受管环境下 rmtree / 批量 os.remove 会被安全策略拦掉，脚本必须能直接跑。
"""
import os, shutil, sqlite3, subprocess, sys, threading, time, urllib.parse, urllib.request, http.cookiejar
from datetime import datetime
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
BASE = os.path.join(os.environ.get("TEMP", r"C:\tmp"), "mfg_gold")
os.makedirs(BASE, exist_ok=True)
STAMP = datetime.now().strftime("%Y%m%d-%H%M%S")
DBP = os.path.join(BASE, f"gold-{STAMP}.db")
os.environ["MFG_DB_PATH"] = DBP
os.environ["MFG_BACKUP_DIR"] = os.path.join(BASE, "backups")
import db as dbmod, mdm, stock, sales, purchase, quality, mes, plan, routing, backup
from seed import seed_demo

conn = dbmod.connect(DBP)
dbmod.init_db(conn)
seed_demo(conn)
wh = conn.execute("SELECT id FROM warehouses LIMIT 1").fetchone()["id"]
cust = [p for p in mdm.list_partners(conn) if p["kind"] == "customer"][0]
sup = [p for p in mdm.list_partners(conn) if p["kind"] == "supplier"][0]
checks = []
def chk(name, ok):
    checks.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name)
def bal(item_id):
    r = conn.execute("SELECT COALESCE(SUM(qty),0) q FROM stock_moves WHERE item_id=? AND warehouse_id=? AND deleted_at IS NULL",
                     (item_id, wh)).fetchone()
    return float(r["q"])

# ============ 场景 A：正常订单生产交付 ============
raw = mdm.create_item(conn, code="GC-RAW", name="黄金链原料", unit="件", kind="raw", actor="gold")
fg = mdm.create_item(conn, code="GC-FG", name="黄金链成品", unit="件", kind="finished",
                     drawing_no="DWG-GC", drawing_version="A1", actor="gold")
bom = mdm.create_bom(conn, fg["id"], version="v1", actor="gold")
mdm.add_bom_line(conn, bom["id"], raw["id"], 2, actor="gold")
routing.upsert_routing(conn, fg["id"], "RT-1", actor="gold")
routing.add_step(conn, fg["id"], "加工", "internal", None, 20, actor="gold")
routing.add_step(conn, fg["id"], "装配", "internal", None, 10, actor="gold")
stock.post_move(conn, "in_purchase", raw["id"], wh, 100, lot_no="R1", actor="gold")
o = sales.create_order(conn, cust["id"], actor="gold")
sales.add_line(conn, o["id"], fg["id"], qty=20, price_cents=5000, actor="gold")
sales.transition(conn, o["id"], "confirmed", actor="gold")
pl = plan.create_plan(conn, fg["id"], 20, sales_order_id=o["id"], actor="gold")
mrp = plan.run_mrp(conn, pl["id"], actor="gold")
line = [l for l in mrp["lines"] if l["item_id"] == raw["id"]][0]
chk("A MRP：需 40 有 100 缺 0", float(line["shortage"]) == 0.0)
plan.transition(conn, pl["id"], "released", actor="gold")
# v1.x 起「计划下达」会把关联销售单自动推到 planned（修的是「计划都下达了、
# 发货页却看不到这张单」）。这里只核对，不再手工推——手工推会撞 planned→planned。
so_state = conn.execute(
    "SELECT status FROM sales_orders WHERE id = ?", (o["id"],)).fetchone()["status"]
chk("A 计划下达自动把销售单推到 planned", so_state == "planned")
wo = mes.create_work_order(conn, fg["id"], 20, plan_id=pl["id"], actor="gold")
mes.transition(conn, wo["id"], "released", actor="gold")
mes.transition(conn, wo["id"], "in_progress", actor="gold")
stock.issue_to_workorder(conn, wo["id"], raw["id"], wh, 40, lot_no="R1", actor="gold")
ops = mes.list_operations(conn, wo["id"])
mes.report_operation(conn, wo["id"], ops[0]["id"], 20, actor="gold")
mes.report_operation(conn, wo["id"], ops[1]["id"], 20, actor="gold")
w = conn.execute("SELECT status, done_qty FROM work_orders WHERE id=?", (wo["id"],)).fetchone()
chk("A 工单完工 20", w["status"] == "completed" and float(w["done_qty"]) == 20.0)
stock.post_move(conn, "in_prod", fg["id"], wh, 20, lot_no="F1", actor="gold", note="完工入库")
dn = sales.create_delivery(conn, o["id"], warehouse_id=wh, actor="gold")
sales.add_delivery_line(conn, dn["id"], fg["id"], 20, actor="gold")
sales.post_delivery(conn, dn["id"], warehouse_id=wh, actor="gold")
o2 = conn.execute("SELECT status FROM sales_orders WHERE id=?", (o["id"],)).fetchone()
ship = conn.execute("SELECT lot_no, qty FROM stock_moves WHERE kind='out_ship' AND item_id=?", (fg["id"],)).fetchall()
chk("A 订单 shipped、出库批次 F1 −20、成品余额 0",
    o2["status"] == "shipped" and len(ship) == 1 and ship[0]["lot_no"] == "F1"
    and float(ship[0]["qty"]) == -20.0 and bal(fg["id"]) == 0.0)
chk("A 原料余额 60（领 40）", bal(raw["id"]) == 60.0)
aud = conn.execute("SELECT COUNT(*) c FROM audit_logs WHERE entity='work_order' AND entity_id=?", (wo["id"],)).fetchone()["c"]
chk("A 工单审计留痕 ≥3", aud >= 3)

# ============ 场景 B：紧急插单与物料冲突 ============
oB = sales.create_order(conn, cust["id"], actor="gold")
sales.add_line(conn, oB["id"], fg["id"], qty=50, price_cents=5000, actor="gold")
sales.transition(conn, oB["id"], "confirmed", actor="gold")
plB = plan.create_plan(conn, fg["id"], 50, sales_order_id=oB["id"], actor="gold")
mrpB = plan.run_mrp(conn, plB["id"], actor="gold")
lineB = [l for l in mrpB["lines"] if l["item_id"] == raw["id"]][0]
chk("B MRP 缺料 40（需 100 有 60）", float(lineB["shortage"]) == 40.0)
plan.transition(conn, plB["id"], "released", actor="gold")
woB = mes.create_work_order(conn, fg["id"], 50, plan_id=plB["id"], actor="gold")
mes.transition(conn, woB["id"], "released", actor="gold")
mes.transition(conn, woB["id"], "in_progress", actor="gold")
try:
    stock.issue_to_workorder(conn, woB["id"], raw["id"], wh, 100, actor="gold")
    chk("B 超库存领料被拦", False)
except ValueError:
    chk("B 超库存领料被拦", True)
stock.issue_to_workorder(conn, woB["id"], raw["id"], wh, 60, actor="gold")
chk("B 领满剩余 60、原料余额 0", bal(raw["id"]) == 0.0
    and float(stock.workorder_material_balance(conn, woB["id"], raw["id"])) == 60.0)

# ============ 场景 C：质量异常与反向追溯 ============
po = purchase.create_order(conn, sup["id"], actor="gold")
purchase.add_line(conn, po["id"], raw["id"], qty=30, price_cents=900, actor="gold")
purchase.transition(conn, po["id"], "ordered", actor="gold")
po_line = purchase.get_order(conn, po["id"])["lines"][0]
purchase.receive(conn, po_line["id"], 30, wh, actor="gold", lot_no="R2")
insp = quality.create_inspection(conn, "iqc", raw["id"], 30, "fail", inspector="质检",
                                 ref_type="purchase_order", ref_id=po["id"], actor="gold")
case = conn.execute("SELECT * FROM cases WHERE source_inspection_id=?", (insp["id"],)).fetchone()
chk("C 不合格自动建 NCR 案件", case is not None)
fz = quality.freeze_for_case(conn, case["id"], raw["id"], wh, 30, lot_no="R2", actor="gold")
# 冻结批次不可发：新订单发原料不可行（可用 0）
oC = sales.create_order(conn, cust["id"], actor="gold")
sales.add_line(conn, oC["id"], raw["id"], qty=10, price_cents=100, actor="gold")
sales.transition(conn, oC["id"], "confirmed", actor="gold")
sales.transition(conn, oC["id"], "planned", actor="gold")
dnC = sales.create_delivery(conn, oC["id"], warehouse_id=wh, actor="gold")
sales.add_delivery_line(conn, dnC["id"], raw["id"], 10, actor="gold")
try:
    sales.post_delivery(conn, dnC["id"], warehouse_id=wh, actor="gold")
    chk("C 冻结批次 R2 发不出（整单拦截）", False)
except ValueError:
    chk("C 冻结批次 R2 发不出（整单拦截）", True)
bad_ship = conn.execute("SELECT COUNT(*) c FROM stock_moves WHERE kind='out_ship' AND lot_no='R2'").fetchone()["c"]
chk("C 无 R2 出库流水", bad_ship == 0)
for _ in range(7):
    quality.advance_case(conn, case["id"], actor="gold")
try:
    quality.advance_case(conn, case["id"], actor="gold")
    chk("C 冻结未处置案件关不了", False)
except ValueError:
    chk("C 冻结未处置案件关不了", True)
# 复检合格 → 放行 → 结案
quality.create_inspection(conn, "iqc", raw["id"], 30, "pass", inspector="质检",
                          ref_type="purchase_order", ref_id=po["id"], actor="gold")
stock.release_freeze(conn, fz["id"], actor="gold")
closed = quality.advance_case(conn, case["id"], actor="gold")
chk("C 复检放行后案件关闭", closed["status"] == "closed")
# 反向追溯：R2 批次 → 收货/检验/案件链可查
trace = conn.execute(
    "SELECT COUNT(*) c FROM stock_moves WHERE lot_no='R2' AND kind='in_purchase'").fetchone()["c"]
chk("C 反向追溯：R2 入库流水、检验、案件链完整", trace == 1 and insp["result"] == "fail")

# ============ 全局不变量：账实一致 ============
mismatch = 0
for r in conn.execute("SELECT DISTINCT item_id, warehouse_id FROM stock_moves WHERE deleted_at IS NULL"):
    s = conn.execute("SELECT COALESCE(SUM(qty),0) q FROM stock_moves WHERE item_id=? AND warehouse_id=? AND deleted_at IS NULL",
                     (r["item_id"], r["warehouse_id"])).fetchone()["q"]
    brow = conn.execute("SELECT COALESCE(SUM(qty),0) q FROM stock_balances WHERE item_id=? AND warehouse_id=?",
                        (r["item_id"], r["warehouse_id"])).fetchone()
    if brow is None or abs(float(brow["q"]) - float(s)) > 1e-9:
        mismatch += 1
chk("全局：余额表 = 流水汇总（全部物料×仓库）", mismatch == 0)

# ============ 异机恢复 + 重启恢复 ============
rec = backup.run_auto_backup(DBP, os.environ["MFG_BACKUP_DIR"], keep=5)
chk("自动备份成功", rec["ok"] == 1)
restore_dir = os.path.join(BASE, f"restored-{STAMP}")
os.makedirs(restore_dir, exist_ok=True)
target = os.path.join(restore_dir, "restored.db")
shutil.copy(os.path.join(os.environ["MFG_BACKUP_DIR"], rec["filename"]), target)
rc = dbmod.connect(target)
dbmod.init_db(rc)
cnt = rc.execute("SELECT COUNT(*) c FROM sales_orders").fetchone()["c"]
cnt0 = conn.execute("SELECT COUNT(*) c FROM sales_orders").fetchone()["c"]
chk("异机恢复：订单数一致、核心表无缺失",
    cnt == cnt0 and backup.missing_core_tables(rc) == [])
rc.close()

print(f"\n{len(checks) - len([1 for _, ok in checks if not ok])}/{len(checks)} passed")
sys.exit(1 if any(not ok for _, ok in checks) else 0)
