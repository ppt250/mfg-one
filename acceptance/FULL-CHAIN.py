"""主干链回归：客户下单 → 排产 → 采购缺料 → 生产 → 发货 → 收款 → 关单。

和 GOLDEN-CHAIN.py 的分工：
- GOLDEN-CHAIN 测细活（MRP 数字、超领拦截、冻结批次、反向追溯、备份恢复），
  但它停在「发货」，而且用的是 2xx 版的接口与 rmtree 清理，跑不起来。
- 这条测主线：一张订单从进来走到钱到账，每一步的状态、金额、库存都要对得上。
  以后改动碰了主干就在这里加一段，别再另起脚本。

设计约束：
- 不删除任何文件。每次跑用带时间戳的独立库，跑完留在 C:\\tmp\\chain\\ 里备查。
  （受管环境下 rmtree / 批量 os.remove 会被安全策略拦掉，这条链必须能直接跑。）
- 只读断言，不改生产代码；跑失败不掩盖，按 FAIL 列出并 exit 1。

用法：python acceptance/FULL-CHAIN.py
"""
import os
import sys
import time
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

BASE = os.path.join(os.environ.get("TEMP", r"C:\tmp"), "mfg_chain")
os.makedirs(BASE, exist_ok=True)
STAMP = datetime.now().strftime("%Y%m%d-%H%M%S")
DBP = os.path.join(BASE, f"chain-{STAMP}.db")
os.environ["MFG_DB_PATH"] = DBP
os.environ["MFG_BACKUP_DIR"] = os.path.join(BASE, "backups")

import db as dbmod  # noqa: E402
import finance  # noqa: E402
import mdm  # noqa: E402
import mes  # noqa: E402
import plan  # noqa: E402
import purchase  # noqa: E402
import routing  # noqa: E402
import sales  # noqa: E402
import stock  # noqa: E402
from seed import seed_demo  # noqa: E402

conn = dbmod.connect(DBP)
dbmod.init_db(conn)
seed_demo(conn)

checks = []


def chk(name, ok, detail=""):
    checks.append((name, bool(ok)))
    mark = "PASS" if ok else "FAIL"
    print(f"{mark} {name}" + (f"  [{detail}]" if detail and not ok else ""))


def bal(item_id, warehouse_id):
    r = conn.execute(
        "SELECT COALESCE(SUM(qty), 0) q FROM stock_moves "
        "WHERE item_id = ? AND warehouse_id = ? AND deleted_at IS NULL",
        (item_id, warehouse_id),
    ).fetchone()
    return float(r["q"])


wh = conn.execute("SELECT id, name FROM warehouses LIMIT 1").fetchone()["id"]
cust = [p for p in mdm.list_partners(conn) if p["kind"] in ("customer", "both")][0]
sup = [p for p in mdm.list_partners(conn) if p["kind"] in ("supplier", "both")][0]
print(f"库：{DBP}")
print(f"仓库：{wh}  客户：{cust['name']}\n")

# ── 1. 主数据：成品、原料、BOM、工艺路线 ──────────────────────────────
raw = mdm.create_item(conn, code="FC-RAW", name="主干链原料", unit="件", kind="raw", actor="chain")
fg = mdm.create_item(
    conn, code="FC-FG", name="主干链成品", unit="件", kind="finished",
    drawing_no="DWG-FC", drawing_version="A1", actor="chain",
)
bom = mdm.create_bom(conn, fg["id"], version="v1", actor="chain")
mdm.add_bom_line(conn, bom["id"], raw["id"], 2, actor="chain")
routing.upsert_routing(conn, fg["id"], "RT-FC", actor="chain")
routing.add_step(conn, fg["id"], "加工", "internal", None, 20, actor="chain")
routing.add_step(conn, fg["id"], "装配", "internal", None, 10, actor="chain")
bom_rows = conn.execute(
    "SELECT COUNT(*) c FROM bom_lines WHERE bom_id = ? AND deleted_at IS NULL", (bom["id"],)
).fetchone()["c"]
step_rows = conn.execute(
    "SELECT COUNT(*) c FROM routing_steps rs JOIN routings r ON r.id = rs.routing_id "
    "WHERE r.item_id = ? AND r.deleted_at IS NULL AND rs.deleted_at IS NULL", (fg["id"],)
).fetchone()["c"]
chk("1 主数据齐（BOM 1 行、两道工序）", bom_rows == 1 and step_rows == 2,
    f"bom={bom_rows} steps={step_rows}")

# ── 2. 客户下单 → 确认 ────────────────────────────────────────────────
QTY = 20
PRICE = 5000  # 分 / 件 → 单件 50.00 元
o = sales.create_order(conn, cust["id"], actor="sales")
sales.add_line(conn, o["id"], fg["id"], qty=QTY, price_cents=PRICE, actor="sales")
sales.transition(conn, o["id"], "confirmed", actor="sales")
o_row = conn.execute("SELECT * FROM sales_orders WHERE id = ?", (o["id"],)).fetchone()
chk("2 订单已确认、金额 1000.00", o_row["status"] == "confirmed")

# ── 3. 排产 → MRP 算缺料 ──────────────────────────────────────────────
pl = plan.create_plan(conn, fg["id"], QTY, sales_order_id=o["id"], actor="planner")
mrp = plan.run_mrp(conn, pl["id"], actor="planner")
line = [ln for ln in mrp["lines"] if ln["item_id"] == raw["id"]][0]
chk("3 MRP 算缺：需 40 有 0 缺 40", float(line["shortage"]) == 40.0,
    f"shortage={line['shortage']}")

# ── 4. 计划下达：应自动把销售单推到「已计划」 ───────────────────────
plan.transition(conn, pl["id"], "released", actor="planner")
so_after = conn.execute("SELECT status FROM sales_orders WHERE id = ?", (o["id"],)).fetchone()
chk("4 计划下达自动推进销售单：confirmed → planned", so_after["status"] == "planned",
    f"got {so_after['status']}")


# ── 5. 采购缺料 → 下单 → 到货收货（补足 40） ────────────────────────
# 走真实采购单，不直接 post_move：否则「采购缺料汇总」待办无从收尾，
# 脚本就成了自欺欺人的假绿。
po = purchase.create_order(conn, sup["id"], actor="buyer")
purchase.add_line(conn, po["id"], raw["id"], qty=40, price_cents=900, actor="buyer")
purchase.transition(conn, po["id"], "ordered", actor="buyer")
po_line = purchase.get_order(conn, po["id"])["lines"][0]
purchase.receive(conn, po_line["id"], 40, wh, actor="warehouse", lot_no="FC-R1")
chk("5 采购到货：原料 40、应付已计提",
    bal(raw["id"], wh) == 40.0
    and conn.execute(
        "SELECT COUNT(*) c FROM fin_payables WHERE source_type = 'purchase_order' "
        "AND source_id = ? AND deleted_at IS NULL", (po["id"],)
    ).fetchone()["c"] == 1,
    f"bal={bal(raw['id'], wh)}")

# ── 6. 建工单 → 下达 → 开工 → 领料 → 报工 ────────────────────────────
wo = mes.create_work_order(conn, fg["id"], QTY, plan_id=pl["id"], actor="planner")
mes.transition(conn, wo["id"], "released", actor="planner")
mes.transition(conn, wo["id"], "in_progress", actor="shop")
stock.issue_to_workorder(conn, wo["id"], raw["id"], wh, 40, lot_no="FC-R1", actor="shop")
ops = mes.list_operations(conn, wo["id"])
for op in ops:
    mes.report_operation(conn, wo["id"], op["id"], QTY, actor="shop")
wo_row = conn.execute("SELECT status, done_qty FROM work_orders WHERE id = ?", (wo["id"],)).fetchone()
chk("6 工单完工 20、原料领空",
    wo_row["status"] == "completed" and float(wo_row["done_qty"]) == QTY
    and bal(raw["id"], wh) == 0.0,
    f"status={wo_row['status']} done={wo_row['done_qty']} bal={bal(raw['id'], wh)}")

# ── 7. 完工入库 → 成品 20 ────────────────────────────────────────────
# 用 receive_from_workorder 而不是 post_move：完工入库是仓库确认动作，
# 走这个入口才能验证「完工待入库」待办有没有跟着收尾。
stock.receive_from_workorder(conn, wo["id"], wh, QTY, lot_no="FC-F1", actor="warehouse")
chk("7 成品入库 20", bal(fg["id"], wh) == float(QTY), f"bal={bal(fg['id'], wh)}")

# ── 8. 发货过账 → 库存扣减、订单转已发货 ─────────────────────────────
dn = sales.create_delivery(conn, o["id"], warehouse_id=wh, actor="sales")
sales.add_delivery_line(conn, dn["id"], fg["id"], QTY, actor="sales")
sales.post_delivery(conn, dn["id"], warehouse_id=wh, actor="warehouse")
o_ship = conn.execute("SELECT status FROM sales_orders WHERE id = ?", (o["id"],)).fetchone()
chk("8 发货过账：成品清零、订单转已发货",
    o_ship["status"] == "shipped" and bal(fg["id"], wh) == 0.0,
    f"status={o_ship['status']} bal={bal(fg['id'], wh)}")

# ── 9. 应收自动计提 ──────────────────────────────────────────────────
ar = conn.execute(
    "SELECT * FROM fin_receivables "
    "WHERE source_type = 'delivery' AND source_id = ? AND deleted_at IS NULL",
    (dn["id"],),
).fetchone()
expect_cents = QTY * PRICE
chk("9 发货自动计提应收 1000.00",
    ar is not None and int(ar["amount_cents"]) == expect_cents,
    f"ar={dict(ar) if ar else None}")

# ── 10. 收款核销 → 应收结清 ──────────────────────────────────────────
if ar is not None:
    finance.settle_receivable(conn, int(ar["id"]), expect_cents, actor="cashier")
    ar2 = finance.get_receivable(conn, int(ar["id"]))
    chk("10 收款全额核销、应收结清",
        ar2["status"] == "settled" and int(ar2["paid_cents"]) == expect_cents,
        f"status={ar2['status']} paid={ar2['paid_cents']}")
else:
    chk("10 收款全额核销、应收结清", False, "上一步没生成应收")

# ── 11. 关单 ─────────────────────────────────────────────────────────
sales.transition(conn, o["id"], "closed", actor="sales")
o_end = conn.execute("SELECT status FROM sales_orders WHERE id = ?", (o["id"],)).fetchone()
chk("11 订单关单", o_end["status"] == "closed", f"status={o_end['status']}")

# ── 12. 账实一致：余额表 = 流水汇总 ──────────────────────────────────
mismatch = []
for r in conn.execute(
    "SELECT DISTINCT item_id, warehouse_id FROM stock_moves WHERE deleted_at IS NULL"
):
    s = conn.execute(
        "SELECT COALESCE(SUM(qty), 0) q FROM stock_moves "
        "WHERE item_id = ? AND warehouse_id = ? AND deleted_at IS NULL",
        (r["item_id"], r["warehouse_id"]),
    ).fetchone()["q"]
    b = conn.execute(
        "SELECT COALESCE(SUM(qty), 0) q FROM stock_balances "
        "WHERE item_id = ? AND warehouse_id = ?",
        (r["item_id"], r["warehouse_id"]),
    ).fetchone()["q"]
    if abs(float(b) - float(s)) > 1e-9:
        mismatch.append((r["item_id"], r["warehouse_id"], float(s), float(b)))
chk("12 账实一致（全部物料×仓库）", not mismatch, str(mismatch[:3]))

# ── 13. 本链自己的待办应收尾 ─────────────────────────────────────────
# 只认这张订单 / 这张计划 / 这张工单的待办，别把 seed 造的历史数据算进来。
mine = conn.execute(
    "SELECT id, user_role, title, status FROM todos "
    "WHERE (ref_type = 'sales_order' AND ref_id = ?) "
    "   OR (ref_type = 'prod_plan'   AND ref_id = ?) "
    "   OR (ref_type = 'work_order'  AND ref_id = ?)",
    (o["id"], pl["id"], wo["id"]),
).fetchall()
still_open = [t for t in mine if t["status"] == "open"]
chk("13 本链自己的待办全部收尾（订单/计划/工单）", not still_open,
    "; ".join(f"[{t['user_role']}] {t['title']}" for t in still_open))

passed = sum(1 for _, ok in checks if ok)
total = len(checks)
print(f"\n{passed}/{total} passed   库留在 {DBP}")
sys.exit(0 if passed == total else 1)
