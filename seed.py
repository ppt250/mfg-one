"""Demo seed runner and AIO8 CSV item importer."""

from __future__ import annotations

import csv
import sqlite3
from pathlib import Path
from typing import Any

import db
import equipment
import mdm
import mes
import plan
import purchase
import quality
import sales
import stock
import workflow


def seed_demo(conn: sqlite3.Connection, actor: str = "seed") -> dict[str, Any]:
    """Seed an end-to-end demonstration dataset covering v0.1 and v0.2 chains.

    Creates:
      - 1 warehouse (WH-01)
      - 3 items (1 finished FG-001 + 2 raw RM-001, RM-002) with safety_stock
      - 1 BOM (FG-001 -> RM-001, RM-002)
      - 1 customer (CUS-001), 1 supplier (SUP-001)
      - 1 sales order confirmed -> planned (creates production todo)
      - 1 production plan -> MRP shortage run -> released (creates purchase todo)
      - 1 purchase order ordered -> goods received into WH-01 (stock increases)
      - 1 failed IQC inspection -> auto-creates NCR case -> advanced to ring 2
      - 1 approval approved -> sends inbox message to applicant
      - v0.2: 2 equipments (EQ-001, EQ-002), 1 released work order,
        1 lot inbound move (LOT-202611-01), 1 sent sales quotation

    Idempotent: if FG-001 already exists, returns immediately without duplicating.
    """
    if not conn.in_transaction:
        has_schema = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'work_orders'"
        ).fetchone()
        if has_schema is None:
            db.init_db(conn)

    with db.atomic(conn):
        existing = mdm.get_item_by_code(conn, "FG-001")
        if existing is not None:
            return {"seeded": False, "reason": "demo data already exists"}

        wh = mdm.create_warehouse(conn, code="WH-01", name="主仓", actor=actor)

        fg = mdm.create_item(
            conn,
            code="FG-001",
            name="精密减速机壳体",
            spec="M120-A",
            material="ADC12",
            unit="台",
            kind="finished",
            drawing_no="DWG-FG-001",
            safety_stock=5,
            cost_cents=12800,
            actor=actor,
        )
        rm1 = mdm.create_item(
            conn,
            code="RM-001",
            name="铝合金锭",
            spec="ADC12",
            material="铝",
            unit="kg",
            kind="raw",
            drawing_no="DWG-RM-001",
            safety_stock=30,
            cost_cents=2400,
            actor=actor,
        )
        rm2 = mdm.create_item(
            conn,
            code="RM-002",
            name="高强螺栓",
            spec="M8x30",
            material="45#钢",
            unit="pcs",
            kind="raw",
            drawing_no="DWG-RM-002",
            safety_stock=20,
            cost_cents=45,
            actor=actor,
        )

        bom = mdm.create_bom(conn, item_id=fg["id"], version="v1", actor=actor)
        mdm.add_bom_line(conn, bom["id"], rm1["id"], qty_per=2.5, loss_rate=0.1, actor=actor)
        mdm.add_bom_line(conn, bom["id"], rm2["id"], qty_per=8.0, loss_rate=0.05, actor=actor)

        # Initial on-hand for RM-002 so MRP demonstrates both partial and full shortage
        stock.post_move(
            conn,
            kind="adjust",
            item_id=rm2["id"],
            warehouse_id=wh["id"],
            qty=20.0,
            ref_type="opening",
            note="期初盘点入账",
            actor=actor,
        )

        cus = mdm.create_partner(
            conn,
            kind="customer",
            code="CUS-001",
            name="华东装备制造有限公司",
            contact="张明",
            phone="000-0000-0001",
            actor=actor,
        )
        sup = mdm.create_partner(
            conn,
            kind="supplier",
            code="SUP-001",
            name="华铝金属材料厂",
            contact="李强",
            phone="000-0000-0002",
            actor=actor,
        )

        # Sales order: draft -> confirmed (todo -> production)
        so = sales.create_order(conn, customer_id=cus["id"], due_date="2026-12-15", actor=actor)
        sales.add_line(conn, so["id"], fg["id"], qty=10.0, price_cents=125000, actor=actor)
        so = sales.transition(conn, so["id"], "confirmed", actor=actor)

        # Production plan + MRP shortage run + release (todo -> purchase)
        pp = plan.create_plan(
            conn,
            item_id=fg["id"],
            qty=10.0,
            sales_order_id=so["id"],
            due_date="2026-12-10",
            actor=actor,
        )
        mrp = plan.run_mrp(conn, pp["id"], actor=actor)
        pp = plan.transition(conn, pp["id"], "released", actor=actor)
        # 计划下达会自动把关联销售单推到「已计划」（P0-2 修复），seed 重复执行时不再重复推进。
        so = sales.get_order(conn, so["id"])
        if so["status"] != "planned":
            so = sales.transition(conn, so["id"], "planned", actor=actor)

        # Purchase order based on MRP shortages -> ordered -> received into WH-01
        po = purchase.create_order(conn, supplier_id=sup["id"], actor=actor)
        po_lines = []
        price_map = {rm1["id"]: 2800, rm2["id"]: 150}
        for ml in mrp["lines"]:
            if ml["suggested_purchase"] > 0:
                pl = purchase.add_line(
                    conn,
                    po["id"],
                    ml["item_id"],
                    qty=ml["suggested_purchase"],
                    price_cents=price_map.get(ml["item_id"], 100),
                    actor=actor,
                )
                po_lines.append(pl)
        po = purchase.transition(conn, po["id"], "ordered", actor=actor)
        for pl in po_lines:
            purchase.receive(conn, pl["id"], qty=pl["qty"], warehouse_id=wh["id"], actor=actor)
        po = purchase.get_order(conn, po["id"])

        # IQC inspection fail -> auto NCR case (ring 1) -> advance to ring 2
        insp = quality.create_inspection(
            conn,
            kind="iqc",
            item_id=rm1["id"],
            qty=27.5,
            result="fail",
            inspector="王检",
            ref_type="purchase_order",
            ref_id=po["id"],
            actor=actor,
        )
        case = quality.advance_case(
            conn,
            insp["case_id"],
            note="来料表面气孔超标，判定熔炼缺陷",
            actor=actor,
        )

        # Sample approval + decision -> triggers inbox message
        appr = workflow.create_approval(
            conn,
            kind="purchase",
            applicant="purchase",
            title=f"采购单 {po['no']} 付款审批",
            amount_cents=po["total_cents"],
            approver="manager",
            actor=actor,
        )
        appr = workflow.decide_approval(
            conn,
            appr["id"],
            approve=True,
            approver="manager",
            actor="manager",
        )

        # v0.2 demo additions: 2 equipments, 1 released WO, 1 lot inbound, 1 quotation
        eq1 = equipment.create_equipment(
            conn,
            code="EQ-001",
            name="CNC立式加工中心",
            workshop="机加车间",
            status="in_use",
            actor=actor,
        )
        eq2 = equipment.create_equipment(
            conn,
            code="EQ-002",
            name="280T压铸机",
            workshop="压铸车间",
            status="in_use",
            actor=actor,
        )

        wo = mes.create_from_plan(conn, pp["id"], assignee="张工", actor=actor)
        wo = mes.transition(conn, wo["id"], "released", actor=actor)

        lot_move = stock.post_move(
            conn,
            kind="in_prod",
            item_id=fg["id"],
            warehouse_id=wh["id"],
            qty=2.0,
            ref_type="work_order",
            ref_id=wo["id"],
            note="成品批次入库示例",
            actor=actor,
            lot_no="LOT-202611-01",
        )

        qt = sales.create_quotation(
            conn,
            customer_id=cus["id"],
            valid_until="2026-12-31",
            actor=actor,
        )
        sales.add_quotation_line(conn, qt["id"], fg["id"], qty=5.0, price_cents=128000, actor=actor)
        qt = sales.transition_quotation(conn, qt["id"], "sent", actor=actor)

    return {
        "seeded": True,
        "warehouse_id": wh["id"],
        "item_ids": {"fg": fg["id"], "rm1": rm1["id"], "rm2": rm2["id"]},
        "bom_id": bom["id"],
        "customer_id": cus["id"],
        "supplier_id": sup["id"],
        "sales_order_id": so["id"],
        "plan_id": pp["id"],
        "mrp_run_id": mrp["run_id"],
        "purchase_order_id": po["id"],
        "inspection_id": insp["id"],
        "case_id": case["id"],
        "approval_id": appr["id"],
        "equipment_ids": [eq1["id"], eq2["id"]],
        "work_order_id": wo["id"],
        "lot_move_id": lot_move["id"],
        "quotation_id": qt["id"],
    }


def import_items_csv(
    conn: sqlite3.Connection,
    path: str | Path,
    actor: str = "csv_import",
) -> tuple[int, int]:
    """Import items from an AIO8 CSV export (columns: code,name,spec,material,unit,kind,drawing_no).

    Existing item codes are skipped and counted. Returns (inserted, skipped).
    """
    inserted = 0
    skipped = 0
    csv_path = Path(path)

    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        with db.atomic(conn):
            for raw_row in reader:
                row = {
                    (k.strip() if k else ""): (v.strip() if v is not None else "")
                    for k, v in raw_row.items()
                }
                code = row.get("code", "")
                name = row.get("name", "")
                if not code and not name:
                    continue
                if not code or not name:
                    raise ValueError(f"CSV row missing required code or name: {row}")

                exists = conn.execute(
                    "SELECT id FROM items WHERE code = ?",
                    (code,),
                ).fetchone()
                if exists is not None:
                    skipped += 1
                    continue

                kind = row.get("kind") or "raw"
                unit = row.get("unit") or "pcs"
                mdm.create_item(
                    conn,
                    code=code,
                    name=name,
                    spec=row.get("spec", ""),
                    material=row.get("material", ""),
                    unit=unit,
                    kind=kind,
                    drawing_no=row.get("drawing_no", ""),
                    actor=actor,
                )
                inserted += 1

    return (inserted, skipped)
