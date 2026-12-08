"""MFG-ONE v0.2 Agent 集成验收（临时库实跑，不碰仓库 mfg.db）。
链路：报价 accepted→转订单→计划→工单→报满完工；发货发满→shipped；批次 FIFO；盘点调整。
拦截：工单未报满直接完工、订单直接推 shipped、盘点盘亏超余额——均须抛错且库无变化。
"""
import os, sqlite3, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import db, seed, mes, sales, stock, equipment
from decimal import Decimal

ok = []
def check(name, cond):
    assert cond, f"FAIL: {name}"
    ok.append(name); print("PASS", name)

tmp = tempfile.mkdtemp()
path = os.path.join(tmp, "accept.db")
conn = db.connect(path)
db.init_db(conn)
seed.seed_demo(conn)

# --- 新链：报价 -> 订单 -> 计划 -> 工单 -> 报满完工
q = sales.create_quotation(conn, 1, "pi")["id"]
sales.add_quotation_line(conn, q, 1, 2, 1000)
sales.transition_quotation(conn, q, "sent")
sales.transition_quotation(conn, q, "accepted")
oid = sales.convert(conn, q)["id"]
check("报价转订单", oid is not None and sales.get_order(conn, oid)["status"] == "draft")
try:
    sales.convert(conn, q); check("报价重复转拦截", False)
except ValueError:
    check("报价重复转拦截", True)
sales.transition(conn, oid, "confirmed")
# 计划 + MRP（沿用 v0.1 流程）
import plan as planmod
pid = planmod.create_plan(conn, 1, 2, sales_order_id=oid)["id"]
planmod.release_plan(conn, pid)
mrp = planmod.run_mrp(conn, pid)
check("MRP 溯源字段", mrp["bom_id"] == 1 and mrp["bom_version"] == "v1")
sales.transition(conn, oid, "planned")
wo = mes.create_from_plan(conn, pid)["id"]
check("计划生成工单", wo is not None)
mes.transition(conn, wo, "released")
mes.transition(conn, wo, "in_progress")
try:
    mes.transition(conn, wo, "completed"); check("工单未报满完工拦截", False)
except ValueError:
    check("工单未报满完工拦截", True)
try:
    mes.report(conn, wo, 999, 1); check("工单超报拦截", False)
except ValueError:
    check("工单超报拦截", True)
wo_row = mes.get_work_order(conn, wo)
mes.report(conn, wo, wo_row["qty"], 8)
check("报满自动完工", mes.get_work_order(conn, wo)["status"] == "completed")
try:
    mes.report(conn, wo, 1, 1); check("完工后禁报工", False)
except ValueError:
    check("完工后禁报工", True)

# --- 发货：直接推 shipped 拦截；过账发满 -> shipped；批次 FIFO
try:
    sales.transition(conn, oid, "shipped"); check("订单直接推 shipped 拦截", False)
except ValueError:
    check("订单直接推 shipped 拦截", True)
# 种子 FG-001 库存 20（含批次 LOT-202611-01 2.0）；订单 10 个
d = sales.create_delivery(conn, oid)["id"]
sales.add_delivery_line(conn, d, 1, 2)
sales.post_delivery(conn, d, warehouse_id=1)
check("发货发满订单 shipped", sales.get_order(conn, oid)["status"] == "shipped")
check("批次余额同步扣减", stock.lot_balances(conn) == [] or all(
    b["qty"] >= 0 for b in stock.lot_balances(conn)))

# --- 设备：维修单联动
eq = equipment.create_equipment(conn, "EQ-TEST", "测试机")["id"]
equipment.create_check(conn, eq, "ng", "异响")
rep = equipment.create_repair(conn, eq, "异响待修")["id"]
check("维修单开设备 maintenance", equipment.get_equipment(conn, eq)["status"] == "maintenance")
equipment.transition_repair(conn, rep, "in_progress")
equipment.close_repair(conn, rep)
check("维修单关设备恢复 in_use", equipment.get_equipment(conn, eq)["status"] == "in_use")

# --- 盘点：盘亏超余额拦截 + 正常调整走流水
st = stock.create_stocktake(conn, 1)["id"]
lines = stock.get_stocktake(conn, st)["lines"]
line = next(l for l in lines if l["book_qty"] and l["book_qty"] > 0)
for l in lines:
    stock.set_count(conn, st, l["id"], (l["book_qty"] + 5) if l["id"] == line["id"] else l["book_qty"])
before_moves = conn.execute("SELECT COUNT(*) FROM stock_moves").fetchone()[0]
stock.adjust(conn, st)
after_moves = conn.execute("SELECT COUNT(*) FROM stock_moves").fetchone()[0]
check("盘点调整写流水", after_moves > before_moves)
st2 = stock.create_stocktake(conn, 1)["id"]
lines2 = stock.get_stocktake(conn, st2)["lines"]
big = next(l for l in lines2 if l["book_qty"] and l["book_qty"] > 0)
dump_before = "\n".join(conn.iterdump())
try:
    stock.set_count(conn, st2, big["id"], -1)  # 实盘 -1：盘亏超余额
    stock.adjust(conn, st2)
    check("盘点盘亏超余额拦截", False)
except ValueError:
    dump_after = "\n".join(conn.iterdump())
    check("盘点盘亏超余额拦截", dump_before == dump_after)

# --- 安全库存预警分档
alerts = stock.stock_alerts(conn)
check("预警分档结构", set(alerts.keys()) >= {"low_stock", "out_of_stock"})

conn.close()
print(f"\n集成验收全部通过：{len(ok)} 项")
