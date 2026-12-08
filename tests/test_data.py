"""Comprehensive unit tests for the MFG-ONE v0.1 data layer."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import sqlite3
import sys
import tempfile
import unittest
import zipfile
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import accounts
import audit
import backup
import bi
import db
import demo_data
import docs
import equipment
import finance
import import_data
import inbox
import mdm
import mes
import oa
import plan
import purchase
import quality
import routing
import sales
import seed
import stock
import workflow


class BaseDataTest(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = db.connect(":memory:")
        db.init_db(self.conn)

    def tearDown(self) -> None:
        self.conn.close()


class TestStateMachines(BaseDataTest):
    def test_sales_order_state_machine_and_planner_todo(self) -> None:
        cus = mdm.create_partner(self.conn, "customer", "C01", "客户A", actor="tester")
        item = mdm.create_item(self.conn, "FG01", "整机", kind="finished", actor="tester")
        so = sales.create_order(self.conn, cus["id"], actor="tester")
        self.assertEqual(so["status"], "draft")
        self.assertTrue(so["no"].startswith("SO"))

        sales.add_line(self.conn, so["id"], item["id"], qty=5.25, price_cents=10000, actor="tester")
        detail = sales.get_order(self.conn, so["id"])
        self.assertEqual(detail["total_cents"], 52500)

        # Illegal jumps from draft
        for bad in ("planned", "shipped", "closed", "draft"):
            with self.assertRaises(ValueError):
                sales.transition(self.conn, so["id"], bad, actor="tester")

        # Legal: draft -> confirmed (creates planner todo)
        so = sales.transition(self.conn, so["id"], "confirmed", actor="tester")
        self.assertEqual(so["status"], "confirmed")
        planner_todos = workflow.list_todos(self.conn, role="production", status="open")
        self.assertEqual(len(planner_todos), 1)
        self.assertEqual(planner_todos[0]["ref_type"], "sales_order")
        self.assertEqual(planner_todos[0]["ref_id"], so["id"])

        # Cannot add lines after confirmed
        with self.assertRaises(ValueError):
            sales.add_line(self.conn, so["id"], item["id"], qty=1, price_cents=100, actor="tester")

        # Illegal jump from confirmed
        for bad in ("shipped", "closed", "draft"):
            with self.assertRaises(ValueError):
                sales.transition(self.conn, so["id"], bad, actor="tester")

        # Legal: confirmed -> planned
        so = sales.transition(self.conn, so["id"], "planned", actor="tester")
        self.assertEqual(so["status"], "planned")

        # Cancelled and direct shipped NOT reachable via public transition from planned
        with self.assertRaises(ValueError):
            sales.transition(self.conn, so["id"], "cancelled", actor="tester")
        with self.assertRaises(ValueError):
            sales.transition(self.conn, so["id"], "shipped", actor="tester")
        self.assertEqual(sales.get_order(self.conn, so["id"])["status"], "planned")

        # Legal: planned -> shipped (via post_delivery only) -> closed
        wh = mdm.create_warehouse(self.conn, "W-SO", "销售成品仓", actor="tester")
        stock.post_move(self.conn, "in_prod", item["id"], wh["id"], 5.25, actor="tester")
        dn = sales.create_delivery(self.conn, so["id"], warehouse_id=wh["id"], actor="tester")
        sales.add_delivery_line(self.conn, dn["id"], item["id"], qty=5.25, actor="tester")
        sales.post_delivery(self.conn, dn["id"], actor="tester")
        self.assertEqual(sales.get_order(self.conn, so["id"])["status"], "shipped")
        with self.assertRaises(ValueError):
            sales.transition(self.conn, so["id"], "cancelled", actor="tester")
        so = sales.transition(self.conn, so["id"], "closed", actor="tester")
        self.assertEqual(so["status"], "closed")

        # Terminal state cannot transition
        with self.assertRaises(ValueError):
            sales.transition(self.conn, so["id"], "draft", actor="tester")

        # Cancel allowed from draft and confirmed
        so2 = sales.create_order(self.conn, cus["id"], actor="tester")
        so2 = sales.transition(self.conn, so2["id"], "cancelled", actor="tester")
        self.assertEqual(so2["status"], "cancelled")
        with self.assertRaises(ValueError):
            sales.transition(self.conn, so2["id"], "confirmed", actor="tester")

        so3 = sales.create_order(self.conn, cus["id"], actor="tester")
        sales.transition(self.conn, so3["id"], "confirmed", actor="tester")
        so3 = sales.transition(self.conn, so3["id"], "cancelled", actor="tester")
        self.assertEqual(so3["status"], "cancelled")

    def test_purchase_order_state_machine(self) -> None:
        wh = mdm.create_warehouse(self.conn, "W-PO", "收货仓", actor="tester")
        sup = mdm.create_partner(self.conn, "supplier", "S01", "供应商A", actor="tester")
        raw = mdm.create_item(self.conn, "RM-PO", "铝材", kind="raw", actor="tester")
        po = purchase.create_order(self.conn, sup["id"], actor="tester")
        self.assertEqual(po["status"], "draft")
        self.assertTrue(po["no"].startswith("PO"))

        # Illegal jumps from draft
        for bad in ("partial", "received"):
            with self.assertRaises(ValueError):
                purchase.transition(self.conn, po["id"], bad, actor="tester")

        # Legal: draft -> ordered (creates warehouse todo)
        po = purchase.transition(self.conn, po["id"], "ordered", actor="tester")
        self.assertEqual(po["status"], "ordered")
        wh_todos = workflow.list_todos(self.conn, role="warehouse", status="open")
        self.assertTrue(any(t["ref_type"] == "purchase_order" and t["ref_id"] == po["id"] for t in wh_todos))

        # 已下单还没到货也能撤（供应商没货、价格谈崩）：撤了收货待办要跟着收掉
        po_cancel = purchase.create_order(self.conn, sup["id"], actor="tester")
        purchase.transition(self.conn, po_cancel["id"], "ordered", actor="tester")
        self.assertEqual(
            purchase.transition(self.conn, po_cancel["id"], "cancelled", actor="tester")["status"],
            "cancelled",
        )
        self.assertEqual(
            [t for t in workflow.list_todos(self.conn, role="warehouse", status="open")
             if t["ref_id"] == po_cancel["id"]], [],
            "取消后不许还挂着收货待办",
        )

        # Empty ordered PO CANNOT enter partial or received via public transition
        for forbidden in ("partial", "received"):
            with self.assertRaises(ValueError):
                purchase.transition(self.conn, po["id"], forbidden, actor="tester")
        self.assertEqual(purchase.get_order(self.conn, po["id"])["status"], "ordered")

        # Non-empty unreceived ordered PO also CANNOT enter partial or received via public transition
        po_with_line = purchase.create_order(self.conn, sup["id"], actor="tester")
        line = purchase.add_line(self.conn, po_with_line["id"], raw["id"], qty=10.0, price_cents=100, actor="tester")
        purchase.transition(self.conn, po_with_line["id"], "ordered", actor="tester")
        for forbidden in ("partial", "received"):
            with self.assertRaises(ValueError):
                purchase.transition(self.conn, po_with_line["id"], forbidden, actor="tester")

        # Partial/received are only derived by receive()
        purchase.receive(self.conn, line["id"], qty=4.0, warehouse_id=wh["id"], actor="wh")
        self.assertEqual(purchase.get_order(self.conn, po_with_line["id"])["status"], "partial")
        for forbidden in ("received", "cancelled", "ordered"):
            with self.assertRaises(ValueError):
                purchase.transition(self.conn, po_with_line["id"], forbidden, actor="tester")

        purchase.receive(self.conn, line["id"], qty=6.0, warehouse_id=wh["id"], actor="wh")
        self.assertEqual(purchase.get_order(self.conn, po_with_line["id"])["status"], "received")
        with self.assertRaises(ValueError):
            purchase.transition(self.conn, po_with_line["id"], "ordered", actor="tester")

        # Cancel allowed from draft (sends inbox message to purchase)
        po2 = purchase.create_order(self.conn, sup["id"], actor="tester")
        po2 = purchase.transition(self.conn, po2["id"], "cancelled", actor="tester")
        self.assertEqual(po2["status"], "cancelled")
        cancel_msgs = inbox.list_messages(self.conn, role="purchase")
        self.assertTrue(any(m["ref_type"] == "purchase_order" and m["ref_id"] == po2["id"] for m in cancel_msgs))

    def test_plan_state_machine_and_release_todo(self) -> None:
        item = mdm.create_item(self.conn, "FG02", "成品B", kind="finished", actor="tester")
        pp = plan.create_plan(self.conn, item["id"], qty=20, actor="tester")
        self.assertEqual(pp["status"], "draft")

        with self.assertRaises(ValueError):
            plan.transition(self.conn, pp["id"], "done", actor="tester")

        pp = plan.transition(self.conn, pp["id"], "released", actor="tester")
        self.assertEqual(pp["status"], "released")
        purchase_todos = workflow.list_todos(self.conn, role="purchase", status="open")
        self.assertEqual(len(purchase_todos), 1)
        self.assertEqual(purchase_todos[0]["ref_type"], "prod_plan")
        self.assertEqual(purchase_todos[0]["ref_id"], pp["id"])

        pp = plan.transition(self.conn, pp["id"], "done", actor="tester")
        self.assertEqual(pp["status"], "done")
        with self.assertRaises(ValueError):
            plan.transition(self.conn, pp["id"], "released", actor="tester")


class TestPurchaseOverReceipt(BaseDataTest):
    def test_partial_full_and_over_receipt_rejected(self) -> None:
        wh = mdm.create_warehouse(self.conn, "WH1", "主仓", actor="tester")
        sup = mdm.create_partner(self.conn, "supplier", "S01", "供应商", actor="tester")
        raw = mdm.create_item(self.conn, "RM01", "钢板", kind="raw", actor="tester")

        po = purchase.create_order(self.conn, sup["id"], actor="tester")
        line = purchase.add_line(self.conn, po["id"], raw["id"], qty=10.0, price_cents=500, actor="tester")

        # Cannot receive before ordered
        with self.assertRaises(ValueError):
            purchase.receive(self.conn, line["id"], qty=5.0, warehouse_id=wh["id"], actor="buyer")

        purchase.transition(self.conn, po["id"], "ordered", actor="buyer")

        # Partial receive 4.5
        res1 = purchase.receive(self.conn, line["id"], qty=4.5, warehouse_id=wh["id"], actor="buyer")
        self.assertEqual(res1["received_qty"], 4.5)
        self.assertEqual(res1["order_status"], "partial")
        self.assertEqual(stock.balance(self.conn, raw["id"], wh["id"]), 4.5)

        # Over-receipt attempt: 4.5 + 5.51 = 10.01 > 10.0 -> rejected & rolled back
        moves_before = len(stock.list_moves(self.conn, item_id=raw["id"]))
        with self.assertRaises(ValueError):
            purchase.receive(self.conn, line["id"], qty=5.51, warehouse_id=wh["id"], actor="buyer")
        self.assertEqual(stock.balance(self.conn, raw["id"], wh["id"]), 4.5)
        self.assertEqual(len(stock.list_moves(self.conn, item_id=raw["id"])), moves_before)
        po_mid = purchase.get_order(self.conn, po["id"])
        self.assertEqual(po_mid["status"], "partial")
        self.assertEqual(po_mid["lines"][0]["received_qty"], 4.5)

        # Exact remainder 5.5 -> received
        res2 = purchase.receive(self.conn, line["id"], qty=5.5, warehouse_id=wh["id"], actor="buyer")
        self.assertEqual(res2["received_qty"], 10.0)
        self.assertEqual(res2["order_status"], "received")
        self.assertEqual(stock.balance(self.conn, raw["id"], wh["id"]), 10.0)

        # Further receipt on received PO rejected
        with self.assertRaises(ValueError):
            purchase.receive(self.conn, line["id"], qty=0.01, warehouse_id=wh["id"], actor="buyer")


class TestStockNegativeGuard(BaseDataTest):
    def test_negative_balance_blocked_for_outbound_and_adjust(self) -> None:
        wh1 = mdm.create_warehouse(self.conn, "W1", "一仓", actor="tester")
        wh2 = mdm.create_warehouse(self.conn, "W2", "二仓", actor="tester")
        item = mdm.create_item(self.conn, "M01", "铜棒", kind="raw", actor="tester")

        # Initial balance is 0
        self.assertEqual(stock.balance(self.conn, item["id"]), 0.0)

        # Outbound from 0 -> ValueError
        with self.assertRaises(ValueError):
            stock.post_move(self.conn, "out_ship", item["id"], wh1["id"], -1.0, actor="wh")
        with self.assertRaises(ValueError):
            stock.post_move(self.conn, "out_prod", item["id"], wh1["id"], 1.0, actor="wh")

        # Adjust negative from 0 even WITH note -> STILL ValueError
        with self.assertRaises(ValueError):
            stock.post_move(
                self.conn, "adjust", item["id"], wh1["id"], -0.5, note="盘亏原因说明", actor="wh"
            )
        self.assertEqual(stock.list_moves(self.conn, item_id=item["id"]), [])

        # Inbound 10.123 -> rounded to 10.12
        mv = stock.post_move(self.conn, "in_purchase", item["id"], wh1["id"], 10.123, actor="wh")
        self.assertEqual(mv["qty"], 10.12)
        self.assertEqual(stock.balance(self.conn, item["id"], wh1["id"]), 10.12)

        # Outbound 10.13 -> ValueError, balance untouched
        with self.assertRaises(ValueError):
            stock.post_move(self.conn, "out_ship", item["id"], wh1["id"], -10.13, actor="wh")
        self.assertEqual(stock.balance(self.conn, item["id"], wh1["id"]), 10.12)

        # Negative adjust exceeding balance -> ValueError
        with self.assertRaises(ValueError):
            stock.post_move(
                self.conn, "adjust", item["id"], wh1["id"], -10.50, note="损耗盘亏", actor="wh"
            )
        self.assertEqual(stock.balance(self.conn, item["id"], wh1["id"]), 10.12)

        # Legal outbound and cross-warehouse aggregation
        stock.post_move(self.conn, "out_prod", item["id"], wh1["id"], -4.12, actor="wh")
        stock.post_move(self.conn, "in_prod", item["id"], wh2["id"], 3.5, actor="wh")
        self.assertEqual(stock.balance(self.conn, item["id"], wh1["id"]), 6.0)
        self.assertEqual(stock.balance(self.conn, item["id"], wh2["id"]), 3.5)
        self.assertEqual(stock.balance(self.conn, item["id"]), 9.5)

        # No direct balance mutation helper exposed
        for forbidden in ("set_balance", "update_balance", "modify_balance", "direct_balance"):
            self.assertFalse(hasattr(stock, forbidden))


class TestMRPCalculation(BaseDataTest):
    def test_mrp_shortage_formula_and_no_auto_po(self) -> None:
        wh = mdm.create_warehouse(self.conn, "W1", "主仓", actor="tester")
        fg = mdm.create_item(self.conn, "FG-A", "泵体总成", kind="finished", actor="tester")
        rm1 = mdm.create_item(self.conn, "RM-A", "铸铁件", kind="raw", actor="tester")
        rm2 = mdm.create_item(self.conn, "RM-B", "密封圈", kind="raw", actor="tester")
        rm3 = mdm.create_item(self.conn, "RM-C", "铭牌", kind="raw", actor="tester")

        bom = mdm.create_bom(self.conn, fg["id"], version="v1", actor="tester")
        # Plan qty = 10:
        # rm1: gross = 2.5 * (1 + 0.1) * 10 = 27.5, on_hand = 0 -> shortage = 27.5
        # rm2: gross = 4.0 * (1 + 0.05) * 10 = 42.0, on_hand = 15.25 -> shortage = 26.75
        # rm3: gross = 1.0 * (1 + 0.0) * 10 = 10.0, on_hand = 12.0 -> shortage = 0.0
        mdm.add_bom_line(self.conn, bom["id"], rm1["id"], qty_per=2.5, loss_rate=0.1, actor="tester")
        mdm.add_bom_line(self.conn, bom["id"], rm2["id"], qty_per=4.0, loss_rate=0.05, actor="tester")
        mdm.add_bom_line(self.conn, bom["id"], rm3["id"], qty_per=1.0, loss_rate=0.0, actor="tester")

        tree = mdm.get_bom_tree(self.conn, fg["id"])
        self.assertEqual(len(tree), 3)
        self.assertEqual(tree[0]["code"], "RM-A")
        self.assertEqual(tree[0]["name"], "铸铁件")
        self.assertEqual(tree[0]["qty_per"], 2.5)
        self.assertEqual(tree[0]["loss_rate"], 0.1)

        stock.post_move(self.conn, "in_purchase", rm2["id"], wh["id"], 15.25, actor="wh")
        stock.post_move(self.conn, "in_purchase", rm3["id"], wh["id"], 12.0, actor="wh")

        pp = plan.create_plan(self.conn, fg["id"], qty=10.0, actor="planner")
        mrp = plan.run_mrp(self.conn, pp["id"], actor="planner")

        by_code = {ln["item_code"]: ln for ln in mrp["lines"]}
        self.assertEqual(by_code["RM-A"]["gross"], 27.5)
        self.assertEqual(by_code["RM-A"]["on_hand"], 0.0)
        self.assertEqual(by_code["RM-A"]["shortage"], 27.5)
        self.assertEqual(by_code["RM-A"]["suggested_purchase"], 27.5)

        self.assertEqual(by_code["RM-B"]["gross"], 42.0)
        self.assertEqual(by_code["RM-B"]["on_hand"], 15.25)
        self.assertEqual(by_code["RM-B"]["shortage"], 26.75)
        self.assertEqual(by_code["RM-B"]["suggested_purchase"], 26.75)

        self.assertEqual(by_code["RM-C"]["gross"], 10.0)
        self.assertEqual(by_code["RM-C"]["on_hand"], 12.0)
        self.assertEqual(by_code["RM-C"]["shortage"], 0.0)
        self.assertEqual(by_code["RM-C"]["suggested_purchase"], 0.0)

        # MRP must NOT auto-create purchase orders
        self.assertEqual(purchase.list_orders(self.conn), [])


class TestQualityAndEightRings(BaseDataTest):
    def test_inspection_fail_auto_case_and_8_ring_progression(self) -> None:
        item = mdm.create_item(self.conn, "RM-Q", "轴承", kind="raw", actor="tester")

        # Pass inspection creates NO case
        ok_insp = quality.create_inspection(
            self.conn, "iqc", item["id"], qty=50, result="pass", inspector="QA1", actor="qa"
        )
        self.assertNotIn("case_id", ok_insp)
        self.assertEqual(quality.list_cases(self.conn), [])

        # Fail inspection auto-creates NCR case at ring 1 + todo for quality
        fail_insp = quality.create_inspection(
            self.conn, "iqc", item["id"], qty=10, result="fail", inspector="QA1", actor="qa"
        )
        self.assertIn("case_id", fail_insp)
        case = quality.get_case(self.conn, fail_insp["case_id"])
        self.assertEqual(case["ring"], 1)
        self.assertEqual(case["status"], "open")
        self.assertEqual(case["owner"], "quality")
        self.assertEqual(case["source_inspection_id"], fail_insp["id"])
        self.assertEqual(len(case["events"]), 1)

        qa_todos = workflow.list_todos(self.conn, role="quality", status="open")
        self.assertEqual(len(qa_todos), 1)
        self.assertEqual(qa_todos[0]["ref_id"], case["id"])

        # Advance to ring 2
        case = quality.advance_case(self.conn, case["id"], note="确认尺寸超差", actor="qa")
        self.assertEqual(case["ring"], 2)
        self.assertEqual(case["owner"], "quality")
        self.assertEqual(case["status"], "open")

        # Verify remaining rings 3..8 owner mapping
        expected_owners = {
            3: "quality",
            4: "warehouse",
            5: "production",
            6: "quality",
            7: "manager",
            8: "quality",
        }
        for target_ring, expected_owner in expected_owners.items():
            extra_cost = 15800 if target_ring == 7 else None
            case = quality.advance_case(
                self.conn,
                case["id"],
                note=f"推进至第{target_ring}环",
                actor=expected_owner,
                cost_cents=extra_cost,
            )
            self.assertEqual(case["ring"], target_ring)
            self.assertEqual(case["owner"], expected_owner)
            self.assertEqual(case["status"], "open")

            role_todos = workflow.list_todos(self.conn, role=expected_owner, status="open")
            self.assertTrue(any(t["ref_id"] == case["id"] for t in role_todos))

        self.assertEqual(case["cost_cents"], 15800)

        # Advance at ring 8 closes the case
        closed = quality.advance_case(self.conn, case["id"], note="复核归档关闭", actor="qa")
        self.assertEqual(closed["ring"], 8)
        self.assertEqual(closed["status"], "closed")

        events = quality.list_case_events(self.conn, case["id"])
        self.assertEqual(len(events), 9)  # initial ring 1 + rings 2..8 + close at 8

        # Cannot advance closed case
        with self.assertRaises(ValueError):
            quality.advance_case(self.conn, case["id"], note="again", actor="qa")


class TestSoftDeleteAndAuditSnapshot(BaseDataTest):
    def test_soft_delete_hides_record_and_logs_pre_delete_snapshot(self) -> None:
        item = mdm.create_item(
            self.conn,
            code="DEL-01",
            name="待删物料",
            spec="S100",
            material="304",
            unit="kg",
            kind="raw",
            drawing_no="DWG-DEL",
            actor="admin",
        )
        deleted = mdm.delete_item(self.conn, item["id"], actor="auditor")
        self.assertIsNotNone(deleted["deleted_at"])

        # Hidden from normal queries
        self.assertIsNone(mdm.get_item(self.conn, item["id"]))
        self.assertEqual(mdm.list_items(self.conn), [])

        # Still physically present in DB (soft delete)
        raw_row = self.conn.execute("SELECT * FROM items WHERE id = ?", (item["id"],)).fetchone()
        self.assertIsNotNone(raw_row)
        self.assertIsNotNone(raw_row["deleted_at"])

        # Audit log contains pre-delete JSON snapshot
        del_logs = audit.list_logs(self.conn, entity="item", entity_id=item["id"], action="delete")
        self.assertEqual(len(del_logs), 1)
        log_entry = del_logs[0]
        self.assertEqual(log_entry["actor"], "auditor")
        before_snapshot = json.loads(log_entry["before_json"])
        after_snapshot = json.loads(log_entry["after_json"])
        self.assertEqual(before_snapshot["code"], "DEL-01")
        self.assertEqual(before_snapshot["name"], "待删物料")
        self.assertIsNone(before_snapshot["deleted_at"])
        self.assertIsNotNone(after_snapshot["deleted_at"])

        # Deleting again raises ValueError
        with self.assertRaises(ValueError):
            mdm.delete_item(self.conn, item["id"], actor="auditor")

        # Stock tables cannot be soft-deleted directly
        with self.assertRaises(ValueError):
            db.soft_delete(self.conn, "stock_moves", 1, actor="auditor")


class TestWorkflowInboxAndCSV(BaseDataTest):
    def test_approval_decision_sends_inbox_message_and_stub(self) -> None:
        appr = workflow.create_approval(
            self.conn,
            kind="expense",
            applicant="sales_rep",
            title="差旅报销",
            amount_cents=32500,
            approver="manager",
            actor="sales_rep",
        )
        self.assertEqual(appr["status"], "pending")

        decided = workflow.decide_approval(
            self.conn, appr["id"], approve=True, approver="manager"
        )
        self.assertEqual(decided["status"], "approved")

        # Cannot decide twice
        with self.assertRaises(ValueError):
            workflow.decide_approval(self.conn, appr["id"], approve=False, approver="manager")

        msgs = inbox.list_messages(self.conn, role="sales_rep", unread_only=True)
        self.assertEqual(len(msgs), 1)
        self.assertIn("通过", msgs[0]["title"])
        self.assertEqual(msgs[0]["is_read"], 0)

        read_msg = inbox.mark_read(self.conn, msgs[0]["id"], actor="sales_rep")
        self.assertEqual(read_msg["is_read"], 1)
        self.assertEqual(inbox.list_messages(self.conn, role="sales_rep", unread_only=True), [])

        # External notification placeholder does not send
        stub = inbox.notify_external("dingtalk", "sales_rep", "test", "body")
        self.assertFalse(stub["sent"])

    def test_csv_import_deduplication(self) -> None:
        mdm.create_item(self.conn, "A001", "已有物料", kind="raw", actor="tester")

        csv_content = (
            "\ufeffcode,name,spec,material,unit,kind,drawing_no\n"
            "A001,重复物料,S1,钢,pcs,raw,D1\n"
            "A002,新原料,M6,不锈钢,pcs,raw,D2\n"
            "A003,新半成品,P10,铝,件,semi,D3\n"
            "A002,文件内重复,M6,不锈钢,pcs,raw,D2\n"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            csv_path = Path(tmpdir) / "aio8_items.csv"
            csv_path.write_text(csv_content, encoding="utf-8")

            inserted, skipped = seed.import_items_csv(self.conn, csv_path)
            self.assertEqual((inserted, skipped), (2, 2))

            # Importing same file again skips all 4 rows
            inserted2, skipped2 = seed.import_items_csv(self.conn, csv_path)
            self.assertEqual((inserted2, skipped2), (0, 4))

        # Existing item A001 was not overwritten
        a001 = mdm.get_item_by_code(self.conn, "A001")
        self.assertEqual(a001["name"], "已有物料")
        a003 = mdm.get_item_by_code(self.conn, "A003")
        self.assertEqual(a003["kind"], "semi")
        self.assertEqual(a003["drawing_no"], "D3")


class TestSeedDemoEndToEnd(BaseDataTest):
    def test_seed_demo_full_chain_and_idempotency(self) -> None:
        summary = seed.seed_demo(self.conn)
        self.assertTrue(summary["seeded"])

        # Idempotent second call
        summary2 = seed.seed_demo(self.conn)
        self.assertFalse(summary2["seeded"])

        # Master data counts
        self.assertEqual(len(mdm.list_warehouses(self.conn)), 1)
        self.assertEqual(len(mdm.list_items(self.conn)), 3)
        self.assertEqual(len(mdm.list_partners(self.conn, kind="customer")), 1)
        self.assertEqual(len(mdm.list_partners(self.conn, kind="supplier")), 1)

        # Sales order confirmed -> planned
        so = sales.get_order(self.conn, summary["sales_order_id"])
        self.assertEqual(so["status"], "planned")

        # Plan released & MRP shortages recorded
        pp = plan.get_plan(self.conn, summary["plan_id"])
        self.assertEqual(pp["status"], "released")
        self.assertIsNotNone(pp["latest_mrp"])
        self.assertEqual(len(pp["latest_mrp"]["lines"]), 2)
        self.assertTrue(all(ln["shortage"] > 0 for ln in pp["latest_mrp"]["lines"]))

        # PO received & stock increased
        po = purchase.get_order(self.conn, summary["purchase_order_id"])
        self.assertEqual(po["status"], "received")
        self.assertEqual(stock.balance(self.conn, summary["item_ids"]["rm1"]), 27.5)
        self.assertEqual(stock.balance(self.conn, summary["item_ids"]["rm2"]), 84.0)

        # Inspection fail -> NCR case advanced to ring 2
        case = quality.get_case(self.conn, summary["case_id"])
        self.assertEqual(case["ring"], 2)
        self.assertEqual(case["status"], "open")
        self.assertEqual(len(case["events"]), 2)

        # Todos & inbox messages & audit logs present
        self.assertGreaterEqual(len(workflow.list_todos(self.conn, status="open")), 4)
        self.assertGreaterEqual(len(inbox.list_messages(self.conn)), 1)
        self.assertGreaterEqual(len(audit.list_logs(self.conn)), 15)

        # v0.2 demo additions
        self.assertEqual(len(equipment.list_equipments(self.conn)), 2)
        wo = mes.get_work_order(self.conn, summary["work_order_id"])
        self.assertIsNotNone(wo)
        self.assertEqual(wo["status"], "released")
        self.assertEqual(wo["plan_id"], summary["plan_id"])
        lots = stock.lot_balances(self.conn)
        self.assertEqual(len(lots), 1)
        self.assertEqual(lots[0]["lot_no"], "LOT-202611-01")
        self.assertEqual(lots[0]["qty"], 2.0)
        qt = sales.get_quotation(self.conn, summary["quotation_id"])
        self.assertIsNotNone(qt)
        self.assertEqual(qt["status"], "sent")
        self.assertEqual(len(qt["lines"]), 1)


class TestReviewFixesRegression(BaseDataTest):
    def test_p1_2_all_state_transitions_emit_todos_or_messages(self) -> None:
        wh = mdm.create_warehouse(self.conn, "W-N", "通知仓", actor="tester")
        cus = mdm.create_partner(self.conn, "customer", "C-N", "客户N", actor="tester")
        sup = mdm.create_partner(self.conn, "supplier", "S-N", "供应商N", actor="tester")
        fg = mdm.create_item(self.conn, "FG-N", "成品N", kind="finished", actor="tester")
        rm = mdm.create_item(self.conn, "RM-N", "原料N", kind="raw", actor="tester")

        # Sales transitions: confirmed -> planned -> shipped (via post_delivery) -> closed
        so = sales.create_order(self.conn, cus["id"], actor="sales_u")
        sales.add_line(self.conn, so["id"], fg["id"], qty=2.0, price_cents=1000, actor="sales_u")
        sales.transition(self.conn, so["id"], "confirmed", actor="sales_u")
        self.assertTrue(any(
            t["ref_type"] == "sales_order" and t["ref_id"] == so["id"]
            for t in workflow.list_todos(self.conn, role="production")
        ))
        sales.transition(self.conn, so["id"], "planned", actor="planner_u")
        self.assertTrue(any(
            t["ref_type"] == "sales_order" and t["ref_id"] == so["id"]
            for t in workflow.list_todos(self.conn, role="warehouse")
        ))
        # Direct transition to shipped must be rejected without writing state or todo
        with self.assertRaises(ValueError):
            sales.transition(self.conn, so["id"], "shipped", actor="wh_u")
        self.assertEqual(sales.get_order(self.conn, so["id"])["status"], "planned")
        self.assertFalse(any(
            t["ref_type"] == "sales_order" and t["ref_id"] == so["id"]
            for t in workflow.list_todos(self.conn, role="sales")
        ))
        stock.post_move(self.conn, "in_prod", fg["id"], wh["id"], 2.0, actor="wh_u")
        dn = sales.create_delivery(self.conn, so["id"], warehouse_id=wh["id"], actor="wh_u")
        sales.add_delivery_line(self.conn, dn["id"], fg["id"], qty=2.0, actor="wh_u")
        sales.post_delivery(self.conn, dn["id"], actor="wh_u")
        self.assertEqual(sales.get_order(self.conn, so["id"])["status"], "shipped")
        # 货出去了，这条待办要自己收尾（done），不是继续挂着当背景噪音
        self.assertTrue(any(
            t["ref_type"] == "sales_order" and t["ref_id"] == so["id"] and t["status"] == "done"
            for t in workflow.list_todos(self.conn, role="sales", status=None)
        ))
        self.assertFalse(any(
            t["ref_type"] == "sales_order" and t["ref_id"] == so["id"]
            for t in workflow.list_todos(self.conn, role="sales", status="open")
        ))
        sales.transition(self.conn, so["id"], "closed", actor="sales_u")
        self.assertTrue(any(
            m["ref_type"] == "sales_order" and m["ref_id"] == so["id"] and "关闭" in m["title"]
            for m in inbox.list_messages(self.conn, role="sales")
        ))

        # Sales cancelled from draft and confirmed
        so_cancel_draft = sales.create_order(self.conn, cus["id"], actor="sales_u")
        sales.transition(self.conn, so_cancel_draft["id"], "cancelled", actor="sales_u")
        self.assertTrue(any(
            m["ref_type"] == "sales_order" and m["ref_id"] == so_cancel_draft["id"]
            for m in inbox.list_messages(self.conn, role="sales")
        ))
        so_cancel_conf = sales.create_order(self.conn, cus["id"], actor="sales_u")
        sales.transition(self.conn, so_cancel_conf["id"], "confirmed", actor="sales_u")
        sales.transition(self.conn, so_cancel_conf["id"], "cancelled", actor="sales_u")
        self.assertTrue(any(
            m["ref_type"] == "sales_order" and m["ref_id"] == so_cancel_conf["id"]
            for m in inbox.list_messages(self.conn, role="sales")
        ))
        self.assertTrue(any(
            m["ref_type"] == "sales_order" and m["ref_id"] == so_cancel_conf["id"]
            for m in inbox.list_messages(self.conn, role="production")
        ))

        # Plan released -> done
        pp = plan.create_plan(self.conn, fg["id"], qty=5, actor="planner_u")
        plan.transition(self.conn, pp["id"], "released", actor="planner_u")
        self.assertTrue(any(
            t["ref_type"] == "prod_plan" and t["ref_id"] == pp["id"]
            for t in workflow.list_todos(self.conn, role="purchase")
        ))
        plan.transition(self.conn, pp["id"], "done", actor="prod_u")
        self.assertTrue(any(
            m["ref_type"] == "prod_plan" and m["ref_id"] == pp["id"] and "完成" in m["title"]
            for m in inbox.list_messages(self.conn, role="production")
        ))

        # Purchase ordered -> partial -> received
        po = purchase.create_order(self.conn, sup["id"], actor="buyer_u")
        pl = purchase.add_line(self.conn, po["id"], rm["id"], qty=10, price_cents=200, actor="buyer_u")
        purchase.transition(self.conn, po["id"], "ordered", actor="buyer_u")
        self.assertTrue(any(
            t["ref_type"] == "purchase_order" and t["ref_id"] == po["id"]
            for t in workflow.list_todos(self.conn, role="warehouse")
        ))
        purchase.receive(self.conn, pl["id"], qty=4, warehouse_id=wh["id"], actor="wh_u")
        self.assertTrue(any(
            t["ref_type"] == "purchase_order" and t["ref_id"] == po["id"]
            for t in workflow.list_todos(self.conn, role="purchase")
        ))
        purchase.receive(self.conn, pl["id"], qty=6, warehouse_id=wh["id"], actor="wh_u")
        self.assertTrue(any(
            m["ref_type"] == "purchase_order" and m["ref_id"] == po["id"] and "全部到货" in m["title"]
            for m in inbox.list_messages(self.conn, role="purchase")
        ))

        # NCR case closed sends inbox message to quality in same transaction
        case = quality.create_case(self.conn, "尺寸异常", actor="qa_u")
        for step in range(2, 9):
            quality.advance_case(self.conn, case["id"], note=f"环{step}", actor="qa_u")
        # Inject failure on inbox.send to verify same-transaction rollback on close
        with patch.object(inbox, "send", side_effect=RuntimeError("inbox fail")):
            with self.assertRaises(RuntimeError):
                quality.advance_case(self.conn, case["id"], note="尝试关闭", actor="qa_u")
        self.assertEqual(quality.get_case(self.conn, case["id"])["status"], "open")

        quality.advance_case(self.conn, case["id"], note="正式关闭", actor="qa_u")
        self.assertTrue(any(
            m["ref_type"] == "case" and m["ref_id"] == case["id"] and "关闭" in m["title"]
            for m in inbox.list_messages(self.conn, role="quality")
        ))

    def test_p1_3_mrp_bom_traceability_and_legacy_migration(self) -> None:
        fg = mdm.create_item(self.conn, "FG-T", "成品T", kind="finished", actor="tester")
        rm1 = mdm.create_item(self.conn, "RM-T1", "原料T1", kind="raw", actor="tester")
        rm2 = mdm.create_item(self.conn, "RM-T2", "原料T2", kind="raw", actor="tester")

        # Plan without BOM records bom_id=None, bom_version=""
        pp = plan.create_plan(self.conn, fg["id"], qty=10, actor="planner")
        run0 = plan.run_mrp(self.conn, pp["id"], actor="planner")
        self.assertIsNone(run0["bom_id"])
        self.assertEqual(run0["bom_version"], "")
        self.assertEqual(run0["lines"], [])

        # BOM v1 -> run_mrp records bom_id & bom_version
        bom_v1 = mdm.create_bom(self.conn, fg["id"], version="v1", actor="tester")
        mdm.add_bom_line(self.conn, bom_v1["id"], rm1["id"], qty_per=2.0, loss_rate=0.0, actor="tester")
        run1 = plan.run_mrp(self.conn, pp["id"], actor="planner")
        self.assertEqual(run1["bom_id"], bom_v1["id"])
        self.assertEqual(run1["bom_version"], "v1")

        # BOM v2 -> new run records v2, old run keeps v1
        bom_v2 = mdm.create_bom(self.conn, fg["id"], version="v2", actor="tester")
        mdm.add_bom_line(self.conn, bom_v2["id"], rm2["id"], qty_per=3.0, loss_rate=0.1, actor="tester")
        run2 = plan.run_mrp(self.conn, pp["id"], actor="planner")
        self.assertEqual(run2["bom_id"], bom_v2["id"])
        self.assertEqual(run2["bom_version"], "v2")
        self.assertEqual(plan.get_mrp_run(self.conn, run1["id"])["bom_version"], "v1")
        self.assertEqual(plan.get_latest_mrp(self.conn, pp["id"])["bom_version"], "v2")

        # Verify plan + BOM read occur inside the write transaction
        in_tx_states: list[bool] = []
        orig_get_latest_bom = mdm.get_latest_bom

        def spy_get_latest_bom(conn: sqlite3.Connection, item_id: int):
            in_tx_states.append(conn.in_transaction)
            return orig_get_latest_bom(conn, item_id)

        with patch.object(mdm, "get_latest_bom", side_effect=spy_get_latest_bom):
            plan.run_mrp(self.conn, pp["id"], actor="planner")
        self.assertEqual(in_tx_states, [True])

        # Legacy DB migration test (mrp_runs without bom_id / bom_version)
        legacy = db.connect(":memory:")
        try:
            legacy.executescript(
                """
                CREATE TABLE items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    code TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
                    spec TEXT NOT NULL DEFAULT '', material TEXT NOT NULL DEFAULT '',
                    unit TEXT NOT NULL DEFAULT 'pcs', kind TEXT NOT NULL,
                    drawing_no TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'active',
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, deleted_at TEXT
                );
                CREATE TABLE prod_plans (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    no TEXT NOT NULL UNIQUE, sales_order_id INTEGER,
                    item_id INTEGER NOT NULL, qty REAL NOT NULL,
                    start_date TEXT NOT NULL DEFAULT '', due_date TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'draft',
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, deleted_at TEXT
                );
                CREATE TABLE mrp_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    plan_id INTEGER NOT NULL,
                    run_at TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    deleted_at TEXT
                );
                INSERT INTO items (code, name, kind, created_at, updated_at)
                VALUES ('L-FG', '老成品', 'finished', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
                INSERT INTO prod_plans (no, item_id, qty, status, created_at, updated_at)
                VALUES ('PP20260101001', 1, 5, 'draft', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
                INSERT INTO mrp_runs (plan_id, run_at, created_at, updated_at)
                VALUES (1, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
                """
            )
            legacy.commit()
            db.init_db(legacy)
            old_run = plan.get_mrp_run(legacy, 1)
            self.assertIsNotNone(old_run)
            self.assertIsNone(old_run["bom_id"])
            self.assertEqual(old_run["bom_version"], "")
        finally:
            legacy.close()

    def test_p1_4_transaction_ownership_preserved_by_helpers_and_seed(self) -> None:
        ts = db.now_iso()
        # 1. Caller starts transaction; audit.log must NOT commit it
        self.conn.execute("BEGIN")
        self.conn.execute(
            "INSERT INTO warehouses (code, name, created_at, updated_at) VALUES (?, ?, ?, ?)",
            ("TX-W1", "事务测试仓", ts, ts),
        )
        self.assertTrue(self.conn.in_transaction)
        audit.log(self.conn, "tester", "custom", "warehouse", 1, None, {"code": "TX-W1"})
        self.assertTrue(self.conn.in_transaction)
        self.conn.rollback()
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(mdm.list_warehouses(self.conn), [])
        self.assertEqual(audit.list_logs(self.conn, action="custom"), [])

        # 2. Failed helper inside caller transaction rolls back only its SAVEPOINT
        self.conn.execute("BEGIN")
        mdm.create_warehouse(self.conn, "TX-W2", "保留仓", actor="tester")
        self.assertTrue(self.conn.in_transaction)
        with self.assertRaises(ValueError):
            mdm.create_warehouse(self.conn, "TX-W2", "重复编码", actor="tester")
        self.assertTrue(self.conn.in_transaction)
        self.conn.commit()
        self.assertEqual(len(mdm.list_warehouses(self.conn)), 1)

        # 3. init_db refuses active caller transaction
        self.conn.execute("BEGIN")
        with self.assertRaises(ValueError):
            db.init_db(self.conn)
        self.conn.rollback()

        # 4. seed_demo inside caller transaction does NOT run executescript/commit
        self.conn.execute("BEGIN")
        res = seed.seed_demo(self.conn)
        self.assertTrue(res["seeded"])
        self.assertTrue(self.conn.in_transaction)
        self.conn.rollback()
        self.assertIsNone(mdm.get_item_by_code(self.conn, "FG-001"))

    def test_p1_5_validations_execute_inside_write_transaction(self) -> None:
        wh = mdm.create_warehouse(self.conn, "W-V", "校验仓", actor="tester")
        cus = mdm.create_partner(self.conn, "customer", "C-V", "客户V", actor="tester")
        sup = mdm.create_partner(self.conn, "supplier", "S-V", "供应商V", actor="tester")
        item = mdm.create_item(self.conn, "I-V", "物料V", kind="raw", actor="tester")
        so = sales.create_order(self.conn, cus["id"], actor="tester")
        po = purchase.create_order(self.conn, sup["id"], actor="tester")

        # Spy on mdm.get_item / mdm.get_warehouse to confirm conn.in_transaction is True
        observed: list[tuple[str, bool]] = []
        orig_get_item = mdm.get_item
        orig_get_wh = mdm.get_warehouse

        def spy_item(conn: sqlite3.Connection, item_id: int):
            observed.append(("item", conn.in_transaction))
            return orig_get_item(conn, item_id)

        def spy_wh(conn: sqlite3.Connection, wh_id: int):
            observed.append(("warehouse", conn.in_transaction))
            return orig_get_wh(conn, wh_id)

        with patch.object(mdm, "get_item", side_effect=spy_item), patch.object(
            mdm, "get_warehouse", side_effect=spy_wh
        ):
            sales.add_line(self.conn, so["id"], item["id"], qty=2, price_cents=100, actor="tester")
            purchase.add_line(self.conn, po["id"], item["id"], qty=2, price_cents=100, actor="tester")
            stock.post_move(self.conn, "in_purchase", item["id"], wh["id"], qty=2, actor="tester")

        self.assertEqual(
            observed,
            [("item", True), ("item", True), ("item", True), ("warehouse", True)],
        )

        # Soft-deleted item/warehouse rejected inside post_move
        item2 = mdm.create_item(self.conn, "I-DEL", "停用物料", kind="raw", actor="tester")
        mdm.delete_item(self.conn, item2["id"], actor="tester")
        with self.assertRaises(ValueError):
            stock.post_move(self.conn, "in_purchase", item2["id"], wh["id"], qty=1, actor="tester")

    def test_p1_6_unified_half_up_line_amount_rounding(self) -> None:
        cus = mdm.create_partner(self.conn, "customer", "C-R", "客户R", actor="tester")
        sup = mdm.create_partner(self.conn, "supplier", "S-R", "供应商R", actor="tester")
        item = mdm.create_item(self.conn, "I-R", "精密件", kind="raw", actor="tester")

        # Sales: 0.50 * 1 cent = 0.5 -> 1 cent (half-up); 2.50 * 1 cent = 2.5 -> 3 cents
        so = sales.create_order(self.conn, cus["id"], actor="tester")
        sales.add_line(self.conn, so["id"], item["id"], qty=0.50, price_cents=1, actor="tester")
        sales.add_line(self.conn, so["id"], item["id"], qty=2.50, price_cents=1, actor="tester")
        so_detail = sales.get_order(self.conn, so["id"])
        so_listed = next(o for o in sales.list_orders(self.conn) if o["id"] == so["id"])
        self.assertEqual(so_detail["lines"][0]["line_total_cents"], 1)
        self.assertEqual(so_detail["lines"][1]["line_total_cents"], 3)
        self.assertEqual(so_detail["total_cents"], 4)
        self.assertEqual(so_listed["total_cents"], so_detail["total_cents"])
        self.assertEqual(so_listed["line_count"], 2)

        # Purchase: identical half-up rounding in detail and list
        po = purchase.create_order(self.conn, sup["id"], actor="tester")
        purchase.add_line(self.conn, po["id"], item["id"], qty=0.50, price_cents=1, actor="tester")
        purchase.add_line(self.conn, po["id"], item["id"], qty=0.01, price_cents=150, actor="tester")
        po_detail = purchase.get_order(self.conn, po["id"])
        po_listed = next(o for o in purchase.list_orders(self.conn) if o["id"] == po["id"])
        self.assertEqual(po_detail["lines"][0]["line_total_cents"], 1)
        self.assertEqual(po_detail["lines"][1]["line_total_cents"], 2)
        self.assertEqual(po_detail["total_cents"], 3)
        self.assertEqual(po_listed["total_cents"], po_detail["total_cents"])
        self.assertEqual(po_listed["line_count"], 2)

    def test_p1_7_soft_delete_blocked_when_nonzero_stock_exists(self) -> None:
        wh = mdm.create_warehouse(self.conn, "W-SD", "库存仓", actor="tester")
        item = mdm.create_item(self.conn, "I-SD", "在库物料", kind="raw", actor="tester")
        stock.post_move(self.conn, "in_purchase", item["id"], wh["id"], qty=5.0, actor="wh")

        # Both item and warehouse soft-delete blocked while balance > 0
        with self.assertRaises(ValueError):
            mdm.delete_item(self.conn, item["id"], actor="admin")
        with self.assertRaises(ValueError):
            mdm.delete_warehouse(self.conn, wh["id"], actor="admin")
        self.assertIsNotNone(mdm.get_item(self.conn, item["id"]))
        self.assertIsNotNone(mdm.get_warehouse(self.conn, wh["id"]))

        # Clear balance to zero via ledger move, then soft-delete succeeds & moves remain queryable
        stock.post_move(self.conn, "out_prod", item["id"], wh["id"], qty=5.0, actor="wh")
        self.assertEqual(stock.balance(self.conn, item["id"], wh["id"]), 0.0)
        mdm.delete_item(self.conn, item["id"], actor="admin")
        mdm.delete_warehouse(self.conn, wh["id"], actor="admin")
        self.assertIsNone(mdm.get_item(self.conn, item["id"]))
        self.assertIsNone(mdm.get_warehouse(self.conn, wh["id"]))
        self.assertEqual(len(stock.list_moves(self.conn, item_id=item["id"])), 2)

    def test_p2_1_stock_adjust_requires_non_empty_note(self) -> None:
        wh = mdm.create_warehouse(self.conn, "W-ADJ", "盘点仓", actor="tester")
        item = mdm.create_item(self.conn, "I-ADJ", "盘点件", kind="raw", actor="tester")

        for blank in ("", "   ", "\t\n"):
            with self.assertRaises(ValueError):
                stock.post_move(self.conn, "adjust", item["id"], wh["id"], qty=3.0, note=blank, actor="wh")
        self.assertEqual(stock.balance(self.conn, item["id"], wh["id"]), 0.0)

        mv = stock.post_move(self.conn, "adjust", item["id"], wh["id"], qty=3.0, note="年度盘盈", actor="wh")
        self.assertEqual(mv["note"], "年度盘盈")
        self.assertEqual(stock.balance(self.conn, item["id"], wh["id"]), 3.0)

        with self.assertRaises(ValueError):
            stock.post_move(self.conn, "adjust", item["id"], wh["id"], qty=-1.0, note="   ", actor="wh")

    def test_p2_2_bom_loss_rate_finite_and_decimal_component_aggregation(self) -> None:
        fg = mdm.create_item(self.conn, "FG-L", "成品L", kind="finished", actor="tester")
        rm = mdm.create_item(self.conn, "RM-L", "原料L", kind="raw", actor="tester")
        bom = mdm.create_bom(self.conn, fg["id"], version="v1", actor="tester")

        for bad_loss in (float("inf"), float("-inf"), float("nan"), -0.01):
            with self.assertRaises(ValueError):
                mdm.add_bom_line(self.conn, bom["id"], rm["id"], qty_per=1.0, loss_rate=bad_loss, actor="tester")

        # Duplicate component lines accumulate exact Decimal before rounding once:
        # 2 * (0.01 * 1.4 * 1) = 0.028 -> rounds to 0.03 (not 0.01 + 0.01 = 0.02)
        mdm.add_bom_line(self.conn, bom["id"], rm["id"], qty_per=0.01, loss_rate=0.4, actor="tester")
        mdm.add_bom_line(self.conn, bom["id"], rm["id"], qty_per=0.01, loss_rate=0.4, actor="tester")
        pp = plan.create_plan(self.conn, fg["id"], qty=1.0, actor="planner")
        mrp = plan.run_mrp(self.conn, pp["id"], actor="planner")
        self.assertEqual(len(mrp["lines"]), 1)
        self.assertEqual(mrp["lines"][0]["gross"], 0.03)
        self.assertEqual(mrp["lines"][0]["shortage"], 0.03)

    def test_p2_3_doc_no_auto_widens_past_999_without_collision(self) -> None:
        cus = mdm.create_partner(self.conn, "customer", "C-NO", "客户NO", actor="tester")
        today_str = datetime.now().strftime("%Y%m%d")
        ts = db.now_iso()
        # Seed SO{YYYYMMDD}999 directly
        self.conn.execute(
            """
            INSERT INTO sales_orders (no, customer_id, order_date, due_date, status, created_at, updated_at)
            VALUES (?, ?, '2026-11-25', '', 'draft', ?, ?)
            """,
            (f"SO{today_str}999", cus["id"], ts, ts),
        )
        self.conn.commit()

        o1000 = sales.create_order(self.conn, cus["id"], actor="tester")
        self.assertEqual(o1000["no"], f"SO{today_str}1000")

        o1001 = sales.create_order(self.conn, cus["id"], actor="tester")
        self.assertEqual(o1001["no"], f"SO{today_str}1001")

        # Also verify widening to 5 digits past 9999
        self.conn.execute(
            """
            INSERT INTO sales_orders (no, customer_id, order_date, due_date, status, created_at, updated_at)
            VALUES (?, ?, '2026-11-25', '', 'draft', ?, ?)
            """,
            (f"SO{today_str}9999", cus["id"], ts, ts),
        )
        self.conn.commit()
        o10000 = sales.create_order(self.conn, cus["id"], actor="tester")
        self.assertEqual(o10000["no"], f"SO{today_str}10000")


class TestSafetyStockAndAlerts(BaseDataTest):
    def test_safety_stock_alert_buckets_and_validation(self) -> None:
        wh = mdm.create_warehouse(self.conn, "W-AL", "预警仓", actor="tester")

        # Invalid safety_stock rejected
        for bad in (-1, True, 1.5, "10"):
            with self.assertRaises(ValueError):
                mdm.create_item(self.conn, "BAD-SS", "错料", kind="raw", safety_stock=bad, actor="tester")

        it_zero_0 = mdm.create_item(self.conn, "AL-01", "零库存零安全", kind="raw", safety_stock=0, actor="tester")
        it_zero_10 = mdm.create_item(self.conn, "AL-02", "零库存高安全", kind="raw", safety_stock=10, actor="tester")
        it_low_eq = mdm.create_item(self.conn, "AL-03", "边界低库存", kind="raw", safety_stock=10, actor="tester")
        it_low_mid = mdm.create_item(self.conn, "AL-04", "中位低库存", kind="raw", safety_stock=10, actor="tester")
        it_ok = mdm.create_item(self.conn, "AL-05", "充足库存", kind="raw", safety_stock=10, actor="tester")
        it_ok_zero_ss = mdm.create_item(self.conn, "AL-06", "无安全线有货", kind="raw", safety_stock=0, actor="tester")

        stock.post_move(self.conn, "in_purchase", it_low_eq["id"], wh["id"], 10.0, actor="wh")
        stock.post_move(self.conn, "in_purchase", it_low_mid["id"], wh["id"], 4.5, actor="wh")
        stock.post_move(self.conn, "in_purchase", it_ok["id"], wh["id"], 10.01, actor="wh")
        stock.post_move(self.conn, "in_purchase", it_ok_zero_ss["id"], wh["id"], 1.0, actor="wh")

        alerts = stock.stock_alerts(self.conn)
        out_codes = {x["item_code"] for x in alerts["out_of_stock"]}
        low_codes = {x["item_code"] for x in alerts["low_stock"]}

        self.assertEqual(out_codes, {"AL-01", "AL-02"})
        self.assertEqual(low_codes, {"AL-03", "AL-04"})
        # Mutually exclusive
        self.assertEqual(out_codes & low_codes, set())

        # Updating safety_stock changes classification immediately
        mdm.update_item(self.conn, it_ok["id"], actor="admin", safety_stock=15)
        alerts2 = stock.stock_alerts(self.conn)
        self.assertIn("AL-05", {x["item_code"] for x in alerts2["low_stock"]})

    def test_ensure_column_legacy_v01_migration(self) -> None:
        legacy = db.connect(":memory:")
        try:
            legacy.executescript(
                """
                CREATE TABLE items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    code TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
                    spec TEXT NOT NULL DEFAULT '', material TEXT NOT NULL DEFAULT '',
                    unit TEXT NOT NULL DEFAULT 'pcs', kind TEXT NOT NULL,
                    drawing_no TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'active',
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, deleted_at TEXT
                );
                CREATE TABLE warehouses (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    code TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, deleted_at TEXT
                );
                CREATE TABLE stock_moves (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    no TEXT NOT NULL UNIQUE, kind TEXT NOT NULL,
                    item_id INTEGER NOT NULL, warehouse_id INTEGER NOT NULL,
                    qty REAL NOT NULL, ref_type TEXT NOT NULL DEFAULT '',
                    ref_id INTEGER, note TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, deleted_at TEXT
                );
                CREATE TABLE sales_orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    no TEXT NOT NULL UNIQUE, customer_id INTEGER NOT NULL,
                    order_date TEXT NOT NULL, due_date TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'draft',
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, deleted_at TEXT
                );
                CREATE TABLE sales_lines (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    order_id INTEGER NOT NULL, item_id INTEGER NOT NULL,
                    qty REAL NOT NULL, price_cents INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, deleted_at TEXT
                );
                INSERT INTO items (code, name, kind, created_at, updated_at)
                VALUES ('OLD-1', '老物料', 'raw', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
                """
            )
            legacy.commit()
            db.init_db(legacy)

            # Columns added with expected defaults
            old_item = mdm.get_item_by_code(legacy, "OLD-1")
            self.assertEqual(old_item["safety_stock"], 0)
            self.assertFalse(db.ensure_column(legacy, "items", "safety_stock", "INTEGER NOT NULL DEFAULT 0"))
            self.assertFalse(db.ensure_column(legacy, "stock_moves", "lot_no", "TEXT"))
            self.assertFalse(db.ensure_column(legacy, "sales_lines", "shipped_qty", "REAL NOT NULL DEFAULT 0.0"))
        finally:
            legacy.close()


class TestMESWorkOrders(BaseDataTest):
    def test_wo_from_plan_over_report_blocked_and_full_report_completes(self) -> None:
        fg = mdm.create_item(self.conn, "FG-MES", "减速箱", kind="finished", actor="tester")
        pp = plan.create_plan(self.conn, fg["id"], qty=10.0, actor="planner")

        wo = mes.create_from_plan(self.conn, pp["id"], actor="planner")
        self.assertTrue(wo["no"].startswith("WO"))
        self.assertEqual(wo["plan_id"], pp["id"])
        self.assertEqual(wo["item_id"], fg["id"])
        self.assertEqual(wo["qty"], 10.0)
        self.assertEqual(wo["done_qty"], 0.0)
        self.assertIsNone(wo["assignee"])
        self.assertEqual(wo["status"], "draft")

        # Cannot report in draft or released
        with self.assertRaises(ValueError):
            mes.report(self.conn, wo["id"], qty=1.0, hours=0.5, actor="op")

        # Illegal jump draft -> in_progress
        with self.assertRaises(ValueError):
            mes.transition(self.conn, wo["id"], "in_progress", actor="op")

        # Release (dispatch with assignee) creates production todo
        wo = mes.release_work_order(self.conn, wo["id"], assignee="李师傅", actor="planner")
        self.assertEqual(wo["status"], "released")
        self.assertEqual(wo["assignee"], "李师傅")
        self.assertTrue(any(
            t["ref_type"] == "work_order" and t["ref_id"] == wo["id"]
            for t in workflow.list_todos(self.conn, role="production", status="open")
        ))

        with self.assertRaises(ValueError):
            mes.report(self.conn, wo["id"], qty=1.0, hours=0.5, actor="op")

        # Start -> in_progress
        wo = mes.transition(self.conn, wo["id"], "in_progress", actor="op")
        self.assertEqual(wo["status"], "in_progress")

        # Partial report 6.0
        r1 = mes.report(self.conn, wo["id"], qty=6.0, hours=3.5, actor="op")
        self.assertEqual(r1["done_qty"], 6.0)
        self.assertEqual(r1["status"], "in_progress")
        self.assertEqual(mes.today_reported_qty(self.conn), 6.0)

        # Over-report 4.01 (6.0 + 4.01 > 10.0) rejected with zero partial write
        reports_before = len(mes.list_reports(self.conn, work_order_id=wo["id"]))
        with self.assertRaises(ValueError):
            mes.report(self.conn, wo["id"], qty=4.01, hours=2.0, actor="op")
        wo_mid = mes.get_work_order(self.conn, wo["id"])
        self.assertEqual(wo_mid["done_qty"], 6.0)
        self.assertEqual(wo_mid["status"], "in_progress")
        self.assertEqual(len(mes.list_reports(self.conn, work_order_id=wo["id"])), reports_before)
        self.assertEqual(mes.today_reported_qty(self.conn), 6.0)

        # Rollback check when planner notification fails on completing report
        with patch.object(inbox, "send", side_effect=RuntimeError("inbox down")):
            with self.assertRaises(RuntimeError):
                mes.report(self.conn, wo["id"], qty=4.0, hours=2.0, actor="op")
        self.assertEqual(mes.get_work_order(self.conn, wo["id"])["status"], "in_progress")
        self.assertEqual(mes.get_work_order(self.conn, wo["id"])["done_qty"], 6.0)

        # Exact remaining 4.0 completes work order and notifies planner (todo + inbox)
        r2 = mes.report(self.conn, wo["id"], qty=4.0, hours=2.0, actor="op")
        self.assertEqual(r2["done_qty"], 10.0)
        self.assertEqual(r2["status"], "completed")
        self.assertEqual(mes.today_reported_qty(self.conn), 10.0)

        self.assertTrue(any(
            m["ref_type"] == "work_order" and m["ref_id"] == wo["id"]
            for m in inbox.list_messages(self.conn, role="production")
        ))
        self.assertTrue(any(
            t["ref_type"] == "work_order" and t["ref_id"] == wo["id"]
            for t in workflow.list_todos(self.conn, role="production", status="open")
        ))

        # Cannot report or cancel after completed
        with self.assertRaises(ValueError):
            mes.report(self.conn, wo["id"], qty=0.5, hours=0.2, actor="op")
        with self.assertRaises(ValueError):
            mes.transition(self.conn, wo["id"], "cancelled", actor="op")

    def test_transition_completed_requires_done_qty_equals_qty(self) -> None:
        fg = mdm.create_item(self.conn, "FG-MES-2", "泵体", kind="finished", actor="tester")
        wo = mes.create_work_order(self.conn, fg["id"], qty=10.0, actor="planner")
        mes.release_work_order(self.conn, wo["id"], assignee="赵师傅", actor="planner")
        mes.transition(self.conn, wo["id"], "in_progress", actor="op")

        # Cannot complete with done_qty == 0 (no status change, no planner notices)
        with self.assertRaises(ValueError):
            mes.transition(self.conn, wo["id"], "completed", actor="op")
        self.assertEqual(mes.get_work_order(self.conn, wo["id"])["status"], "in_progress")
        # 没完工就不该有「完工」这条待办（release 本身派的报工待办不算）
        self.assertFalse(any(
            "完工" in t["title"]
            for t in workflow.list_todos(self.conn, role="production", status="open")))
        self.assertFalse(any(
            "完工" in m["title"] for m in inbox.list_messages(self.conn, role="production")))

        # Partial report (done_qty=6 < qty=10) still blocks transition to completed
        mes.report(self.conn, wo["id"], qty=6.0, hours=2.0, actor="op")
        with self.assertRaises(ValueError):
            mes.transition(self.conn, wo["id"], "completed", actor="op")
        self.assertEqual(mes.get_work_order(self.conn, wo["id"])["status"], "in_progress")
        self.assertEqual(mes.get_work_order(self.conn, wo["id"])["done_qty"], 6.0)
        self.assertFalse(any(
            "完工" in t["title"]
            for t in workflow.list_todos(self.conn, role="production", status="open")))
        self.assertFalse(any(
            "完工" in m["title"] for m in inbox.list_messages(self.conn, role="production")))

        # When done_qty == qty while in_progress, transition to completed succeeds and locks further reports
        self.conn.execute("UPDATE work_orders SET done_qty = 10.0 WHERE id = ?", (wo["id"],))
        completed = mes.transition(self.conn, wo["id"], "completed", actor="op")
        self.assertEqual(completed["status"], "completed")
        self.assertTrue(any(
            t["ref_type"] == "work_order" and t["ref_id"] == wo["id"] and "完工" in t["title"]
            for t in workflow.list_todos(self.conn, role="production", status="open")
        ))
        self.assertTrue(any(
            m["ref_type"] == "work_order" and m["ref_id"] == wo["id"]
            for m in inbox.list_messages(self.conn, role="production")
        ))
        with self.assertRaises(ValueError):
            mes.report(self.conn, wo["id"], qty=1.0, hours=0.5, actor="op")


class TestEquipmentAndRepairs(BaseDataTest):
    def test_check_ng_todo_and_repair_equipment_status_linkage(self) -> None:
        eq = equipment.create_equipment(
            self.conn, code="EQ-T1", name="数控车床", workshop="一车间", status="in_use", actor="admin"
        )
        self.assertEqual(eq["status"], "in_use")

        # Duplicate code rejected
        with self.assertRaises(ValueError):
            equipment.create_equipment(self.conn, code="EQ-T1", name="重名", actor="admin")

        # OK check emits NO todo
        equipment.create_check(self.conn, eq["id"], result="ok", note="运行平稳", actor="op")
        self.assertEqual(workflow.list_todos(self.conn, role="production", status="open"), [])

        # NG check 直接开维修单：设备转保养中，维修待办建一条（不再单独留「点检异常」）
        ng_chk = equipment.create_check(self.conn, eq["id"], result="ng", note="主轴异响", actor="op")
        self.assertEqual(ng_chk["result"], "ng")
        auto_repairs = equipment.list_repairs(self.conn, equipment_id=eq["id"])
        self.assertEqual(len(auto_repairs), 1, "点检不合格就该有维修单，工人不用再建一次")
        self.assertEqual(equipment.get_equipment(self.conn, eq["id"])["status"], "maintenance")
        self.assertTrue(any(
            t["ref_type"] == "repair" and t["ref_id"] == auto_repairs[0]["id"]
            for t in workflow.list_todos(self.conn, role="production", status="open")
        ))

        # Create repair -> equipment stays in maintenance + production todo
        equipment.start_repair(self.conn, auto_repairs[0]["id"], actor="op")
        equipment.close_repair(self.conn, auto_repairs[0]["id"], actor="op")
        rp = equipment.create_repair(self.conn, eq["id"], description="主轴轴承磨损", actor="op")
        self.assertEqual(rp["status"], "open")
        self.assertTrue(rp["no"].startswith("RP"))
        self.assertEqual(equipment.get_equipment(self.conn, eq["id"])["status"], "maintenance")
        self.assertTrue(any(
            t["ref_type"] == "repair" and t["ref_id"] == rp["id"]
            for t in workflow.list_todos(self.conn, role="production", status="open")
        ))

        # Cannot close directly from open
        with self.assertRaises(ValueError):
            equipment.close_repair(self.conn, rp["id"], actor="tech")

        # Open a second concurrent repair to verify equipment stays maintenance until all closed
        rp2 = equipment.create_repair(self.conn, eq["id"], description="冷却泵渗漏", actor="op")

        # Start & close first repair -> still maintenance because rp2 is active
        equipment.start_repair(self.conn, rp["id"], actor="tech")
        closed1 = equipment.close_repair(self.conn, rp["id"], actor="tech")
        self.assertEqual(closed1["status"], "closed")
        self.assertEqual(equipment.get_equipment(self.conn, eq["id"])["status"], "maintenance")

        # Start & close second repair -> equipment returns to in_use + inbox message
        equipment.start_repair(self.conn, rp2["id"], actor="tech")
        closed2 = equipment.close_repair(self.conn, rp2["id"], actor="tech")
        self.assertEqual(closed2["status"], "closed")
        self.assertEqual(equipment.get_equipment(self.conn, eq["id"])["status"], "in_use")
        self.assertTrue(any(
            m["ref_type"] == "repair" and m["ref_id"] == rp2["id"]
            for m in inbox.list_messages(self.conn, role="production")
        ))

    def test_concurrent_repairs_only_restore_in_use_when_none_active(self) -> None:
        eq = equipment.create_equipment(
            self.conn, code="EQ-MULTI", name="立式加工中心", workshop="二车间", status="in_use", actor="admin"
        )
        rp1 = equipment.create_repair(self.conn, eq["id"], description="故障1", actor="op")
        rp2 = equipment.create_repair(self.conn, eq["id"], description="故障2", actor="op")
        rp3 = equipment.create_repair(self.conn, eq["id"], description="故障3", actor="op")
        self.assertEqual(equipment.get_equipment(self.conn, eq["id"])["status"], "maintenance")

        # rp1 in_progress, rp2 open, rp3 in_progress -> closing rp1 keeps maintenance (both open & in_progress exist)
        equipment.start_repair(self.conn, rp1["id"], actor="tech")
        equipment.start_repair(self.conn, rp3["id"], actor="tech")
        res1 = equipment.close_repair(self.conn, rp1["id"], actor="tech")
        self.assertEqual(res1["equipment_status"], "maintenance")
        self.assertEqual(equipment.get_equipment(self.conn, eq["id"])["status"], "maintenance")

        # Closing rp3 while rp2 is still open -> keeps maintenance
        res3 = equipment.close_repair(self.conn, rp3["id"], actor="tech")
        self.assertEqual(res3["equipment_status"], "maintenance")
        self.assertEqual(equipment.get_equipment(self.conn, eq["id"])["status"], "maintenance")

        # Starting and closing the last active repair (rp2) -> restores in_use
        equipment.start_repair(self.conn, rp2["id"], actor="tech")
        res2 = equipment.close_repair(self.conn, rp2["id"], actor="tech")
        self.assertEqual(res2["equipment_status"], "in_use")
        self.assertEqual(equipment.get_equipment(self.conn, eq["id"])["status"], "in_use")


class TestStocktakeAndLots(BaseDataTest):
    def test_lot_balances_aggregation_and_empty_lot_excluded(self) -> None:
        wh1 = mdm.create_warehouse(self.conn, "W-L1", "批次一仓", actor="tester")
        wh2 = mdm.create_warehouse(self.conn, "W-L2", "批次二仓", actor="tester")
        it1 = mdm.create_item(self.conn, "LT-01", "铝锭", kind="raw", actor="tester")
        it2 = mdm.create_item(self.conn, "LT-02", "螺栓", kind="raw", actor="tester")

        # Inbound with lots + without lot
        stock.post_move(self.conn, "in_purchase", it1["id"], wh1["id"], 10.0, lot_no="B2026-01", actor="wh")
        stock.post_move(self.conn, "in_purchase", it1["id"], wh1["id"], 5.5, lot_no="B2026-01", actor="wh")
        stock.post_move(self.conn, "in_purchase", it1["id"], wh1["id"], 8.0, lot_no="B2026-02", actor="wh")
        stock.post_move(self.conn, "in_purchase", it1["id"], wh2["id"], 4.0, lot_no="B2026-01", actor="wh")
        stock.post_move(self.conn, "in_purchase", it2["id"], wh1["id"], 50.0, lot_no=None, actor="wh")
        stock.post_move(self.conn, "in_purchase", it2["id"], wh1["id"], 20.0, lot_no="   ", actor="wh")

        # Outbound from specific lot
        stock.post_move(self.conn, "out_prod", it1["id"], wh1["id"], 3.5, lot_no="B2026-01", actor="wh")
        # Over-issuing specific lot rejected even though total item stock is higher
        with self.assertRaises(ValueError):
            stock.post_move(self.conn, "out_prod", it1["id"], wh1["id"], 9.0, lot_no="B2026-02", actor="wh")

        lots = stock.lot_balances(self.conn)
        by_key = {(x["item_code"], x["warehouse_code"], x["lot_no"]): x["qty"] for x in lots}
        self.assertEqual(
            by_key,
            {
                ("LT-01", "W-L1", "B2026-01"): 12.0,
                ("LT-01", "W-L1", "B2026-02"): 8.0,
                ("LT-01", "W-L2", "B2026-01"): 4.0,
            },
        )
        # Non-lot item LT-02 is completely excluded
        self.assertEqual(stock.lot_balances(self.conn, item_id=it2["id"]), [])

    def test_stocktake_excess_loss_rolls_back_all_and_normal_adjust_posts_moves(self) -> None:
        wh = mdm.create_warehouse(self.conn, "W-ST", "盘点仓", actor="tester")
        it1 = mdm.create_item(self.conn, "ST-01", "物料一", kind="raw", actor="tester")
        it2 = mdm.create_item(self.conn, "ST-02", "物料二", kind="raw", actor="tester")
        it3 = mdm.create_item(self.conn, "ST-03", "物料三", kind="raw", actor="tester")

        stock.post_move(self.conn, "in_purchase", it1["id"], wh["id"], 10.0, actor="wh")
        stock.post_move(self.conn, "in_purchase", it2["id"], wh["id"], 10.0, actor="wh")
        stock.post_move(self.conn, "in_purchase", it3["id"], wh["id"], 5.0, actor="wh")

        # 1) Stocktake where loss exceeds current balance (stock moved out after snapshot)
        st_fail = stock.create_stocktake(self.conn, wh["id"], actor="wh")
        self.assertEqual(st_fail["status"], "draft")
        self.assertEqual(len(st_fail["lines"]), 3)

        # Cannot adjust before all lines counted
        stock.set_count(self.conn, st_fail["id"], it1["id"], 15.0, actor="wh")  # +5 盘盈
        with self.assertRaises(ValueError):
            stock.adjust(self.conn, st_fail["id"], actor="wh")

        stock.set_count(self.conn, st_fail["id"], it2["id"], 2.0, actor="wh")   # -8 盘亏
        res_last = stock.set_count(self.conn, st_fail["id"], it3["id"], 5.0, actor="wh")  # 0 差异
        self.assertEqual(res_last["stocktake_status"], "counted")

        # Between snapshot and adjust, 4 units of it2 are issued -> current balance = 6.0 (< 8.0 loss!)
        stock.post_move(self.conn, "out_prod", it2["id"], wh["id"], 4.0, actor="wh")
        moves_before = len(stock.list_moves(self.conn, warehouse_id=wh["id"]))

        with self.assertRaises(ValueError):
            stock.adjust(self.conn, st_fail["id"], actor="wh")

        # Atomic rollback: NO partial move for it1 (+5), balances untouched, status stays counted
        self.assertEqual(len(stock.list_moves(self.conn, warehouse_id=wh["id"])), moves_before)
        self.assertEqual(stock.balance(self.conn, it1["id"], wh["id"]), 10.0)
        self.assertEqual(stock.balance(self.conn, it2["id"], wh["id"]), 6.0)
        self.assertEqual(stock.get_stocktake(self.conn, st_fail["id"])["status"], "counted")

        # Cancel failed stocktake
        cancelled = stock.cancel_stocktake(self.conn, st_fail["id"], actor="wh")
        self.assertEqual(cancelled["status"], "cancelled")

        # 2) Normal stocktake adjustment
        st_ok = stock.create_stocktake(self.conn, wh["id"], actor="wh")
        stock.set_count(self.conn, st_ok["id"], it1["id"], 13.5, actor="wh")  # +3.5 盘盈
        stock.set_count(self.conn, st_ok["id"], it2["id"], 4.0, actor="wh")   # -2.0 盘亏 (cur=6.0)
        stock.set_count(self.conn, st_ok["id"], it3["id"], 5.0, actor="wh")   # 0 差异

        adjusted = stock.adjust(self.conn, st_ok["id"], actor="wh")
        self.assertEqual(adjusted["status"], "adjusted")
        self.assertEqual(len(adjusted["moves"]), 2)
        self.assertTrue(all(m["ref_type"] == "stocktake" and m["ref_id"] == st_ok["id"] for m in adjusted["moves"]))
        self.assertEqual(stock.balance(self.conn, it1["id"], wh["id"]), 13.5)
        self.assertEqual(stock.balance(self.conn, it2["id"], wh["id"]), 4.0)
        self.assertEqual(stock.balance(self.conn, it3["id"], wh["id"]), 5.0)

        # Ledger sums match balances
        for it in (it1, it2, it3):
            ledger_sum = db.round_qty(sum(m["qty"] for m in stock.list_moves(self.conn, item_id=it["id"], warehouse_id=wh["id"])))
            self.assertEqual(ledger_sum, stock.balance(self.conn, it["id"], wh["id"]))

        # Warehouse inbox message emitted
        self.assertTrue(any(
            m["ref_type"] == "stocktake" and m["ref_id"] == st_ok["id"]
            for m in inbox.list_messages(self.conn, role="warehouse")
        ))

        # Cannot adjust twice or cancel adjusted stocktake
        with self.assertRaises(ValueError):
            stock.adjust(self.conn, st_ok["id"], actor="wh")
        with self.assertRaises(ValueError):
            stock.cancel_stocktake(self.conn, st_ok["id"], actor="wh")


class TestQuotationsAndDeliveries(BaseDataTest):
    def test_quotation_convert_and_duplicate_convert_blocked(self) -> None:
        cus = mdm.create_partner(self.conn, "customer", "C-QT", "报价客户", actor="tester")
        it1 = mdm.create_item(self.conn, "QT-I1", "成品一", kind="finished", actor="tester")
        it2 = mdm.create_item(self.conn, "QT-I2", "成品二", kind="finished", actor="tester")

        qt = sales.create_quotation(self.conn, cus["id"], valid_until="2026-12-31", actor="sales_u")
        self.assertTrue(qt["no"].startswith("QT"))
        self.assertEqual(qt["status"], "draft")
        sales.add_quotation_line(self.conn, qt["id"], it1["id"], qty=2.5, price_cents=1001, actor="sales_u")
        sales.add_quotation_line(self.conn, qt["id"], it2["id"], qty=3.0, price_cents=5000, actor="sales_u")

        # Cannot convert before accepted
        with self.assertRaises(ValueError):
            sales.convert(self.conn, qt["id"], actor="sales_u")

        # draft -> sent
        qt = sales.transition_quotation(self.conn, qt["id"], "sent", actor="sales_u")
        self.assertEqual(qt["status"], "sent")
        with self.assertRaises(ValueError):
            sales.convert(self.conn, qt["id"], actor="sales_u")

        # sent -> accepted
        qt = sales.transition_quotation(self.conn, qt["id"], "accepted", actor="sales_u")
        self.assertEqual(qt["status"], "accepted")

        # Verify list/detail total_cents consistency (2.5 * 1001 = 2502.5 -> 2503; 3 * 5000 = 15000 -> 17503)
        qt_detail = sales.get_quotation(self.conn, qt["id"])
        qt_listed = next(q for q in sales.list_quotations(self.conn) if q["id"] == qt["id"])
        self.assertEqual(qt_detail["total_cents"], 17503)
        self.assertEqual(qt_listed["total_cents"], 17503)

        # Convert -> draft sales order preserving line prices
        order = sales.convert(self.conn, qt["id"], actor="sales_u")
        self.assertEqual(order["status"], "draft")
        self.assertEqual(order["customer_id"], cus["id"])
        self.assertEqual(order["total_cents"], 17503)
        self.assertEqual(len(order["lines"]), 2)
        self.assertEqual(order["lines"][0]["price_cents"], 1001)
        self.assertEqual(order["lines"][1]["price_cents"], 5000)

        # converted_order_id backfilled on quotation
        qt_after = sales.get_quotation(self.conn, qt["id"])
        self.assertEqual(qt_after["converted_order_id"], order["id"])

        # Duplicate conversion blocked
        with self.assertRaises(ValueError):
            sales.convert(self.conn, qt["id"], actor="sales_u")

        # Rejected quotation cannot be converted
        qt_rej = sales.create_quotation(self.conn, cus["id"], actor="sales_u")
        sales.transition_quotation(self.conn, qt_rej["id"], "sent", actor="sales_u")
        sales.transition_quotation(self.conn, qt_rej["id"], "rejected", actor="sales_u")
        with self.assertRaises(ValueError):
            sales.convert(self.conn, qt_rej["id"], actor="sales_u")

    def test_delivery_over_ship_and_negative_stock_blocked_and_full_ship_transitions_order(self) -> None:
        wh = mdm.create_warehouse(self.conn, "W-DN", "成品仓", actor="tester")
        cus = mdm.create_partner(self.conn, "customer", "C-DN", "发货客户", actor="tester")
        fg1 = mdm.create_item(self.conn, "DN-FG1", "主机", kind="finished", actor="tester")
        fg2 = mdm.create_item(self.conn, "DN-FG2", "配件", kind="finished", actor="tester")

        # Stock: fg1=10, fg2=3 (fg2 intentionally less than ordered 5 to test negative stock guard)
        stock.post_move(self.conn, "in_prod", fg1["id"], wh["id"], 10.0, actor="wh")
        stock.post_move(self.conn, "in_prod", fg2["id"], wh["id"], 3.0, actor="wh")

        so = sales.create_order(self.conn, cus["id"], actor="sales_u")
        sales.add_line(self.conn, so["id"], fg1["id"], qty=10.0, price_cents=10000, actor="sales_u")
        sales.add_line(self.conn, so["id"], fg2["id"], qty=5.0, price_cents=2000, actor="sales_u")

        # Delivery cannot be posted while order is draft or confirmed
        dn0 = sales.create_delivery(self.conn, so["id"], warehouse_id=wh["id"], actor="wh")
        sales.add_delivery_line(self.conn, dn0["id"], fg1["id"], qty=2.0, actor="wh")
        with self.assertRaises(ValueError):
            sales.post_delivery(self.conn, dn0["id"], actor="wh")
        sales.transition(self.conn, so["id"], "confirmed", actor="sales_u")
        with self.assertRaises(ValueError):
            sales.post_delivery(self.conn, dn0["id"], actor="wh")
        sales.cancel_delivery(self.conn, dn0["id"], actor="wh")

        # Move order to planned
        sales.transition(self.conn, so["id"], "planned", actor="planner")

        # Partial delivery: fg1=6, fg2=2 -> order stays planned, shipped_qty recorded
        dn1 = sales.create_delivery(self.conn, so["id"], warehouse_id=wh["id"], actor="wh")
        self.assertTrue(dn1["no"].startswith("DN"))
        sales.add_delivery_line(self.conn, dn1["id"], fg1["id"], qty=6.0, actor="wh")
        sales.add_delivery_line(self.conn, dn1["id"], fg2["id"], qty=2.0, actor="wh")
        posted1 = sales.post_delivery(self.conn, dn1["id"], actor="wh")
        self.assertEqual(posted1["status"], "posted")
        self.assertEqual(posted1["order_status"], "planned")
        self.assertEqual(stock.balance(self.conn, fg1["id"], wh["id"]), 4.0)
        self.assertEqual(stock.balance(self.conn, fg2["id"], wh["id"]), 1.0)
        so_mid = sales.get_order(self.conn, so["id"])
        self.assertEqual(so_mid["status"], "planned")
        self.assertEqual(so_mid["lines"][0]["shipped_qty"], 6.0)
        self.assertEqual(so_mid["lines"][0]["remaining_qty"], 4.0)
        self.assertEqual(so_mid["lines"][1]["shipped_qty"], 2.0)

        # Over-delivery attempt (fg1=4 valid, fg2=3.5 -> 2+3.5=5.5 > 5) rejected atomically
        dn_over = sales.create_delivery(self.conn, so["id"], warehouse_id=wh["id"], actor="wh")
        sales.add_delivery_line(self.conn, dn_over["id"], fg1["id"], qty=4.0, actor="wh")
        sales.add_delivery_line(self.conn, dn_over["id"], fg2["id"], qty=3.5, actor="wh")
        with self.assertRaises(ValueError):
            sales.post_delivery(self.conn, dn_over["id"], actor="wh")
        self.assertEqual(stock.balance(self.conn, fg1["id"], wh["id"]), 4.0)
        self.assertEqual(sales.get_delivery(self.conn, dn_over["id"])["status"], "draft")
        self.assertEqual(sales.get_order(self.conn, so["id"])["lines"][0]["shipped_qty"], 6.0)

        # Insufficient stock attempt (fg1=4 valid, fg2=3 ordered-valid but only 1 in stock) rolls back all
        dn_nostock = sales.create_delivery(self.conn, so["id"], warehouse_id=wh["id"], actor="wh")
        sales.add_delivery_line(self.conn, dn_nostock["id"], fg1["id"], qty=4.0, actor="wh")
        sales.add_delivery_line(self.conn, dn_nostock["id"], fg2["id"], qty=3.0, actor="wh")
        with self.assertRaises(ValueError):
            sales.post_delivery(self.conn, dn_nostock["id"], actor="wh")
        self.assertEqual(stock.balance(self.conn, fg1["id"], wh["id"]), 4.0)
        self.assertEqual(stock.balance(self.conn, fg2["id"], wh["id"]), 1.0)
        self.assertEqual(sales.get_delivery(self.conn, dn_nostock["id"])["status"], "draft")

        # Replenish fg2 by 2 so stock is 3, then post remaining delivery -> order becomes shipped!
        stock.post_move(self.conn, "in_prod", fg2["id"], wh["id"], 2.0, actor="wh")
        posted2 = sales.post_delivery(self.conn, dn_nostock["id"], actor="wh")
        self.assertEqual(posted2["status"], "posted")
        self.assertEqual(posted2["order_status"], "shipped")
        self.assertEqual(stock.balance(self.conn, fg1["id"], wh["id"]), 0.0)
        self.assertEqual(stock.balance(self.conn, fg2["id"], wh["id"]), 0.0)
        so_final = sales.get_order(self.conn, so["id"])
        self.assertEqual(so_final["status"], "shipped")
        self.assertEqual(so_final["lines"][0]["shipped_qty"], 10.0)
        self.assertEqual(so_final["lines"][1]["shipped_qty"], 5.0)
        self.assertFalse(any(
            t["ref_type"] == "sales_order" and t["ref_id"] == so["id"]
            for t in workflow.list_todos(self.conn, role="sales", status="open")
        ), "整单发完还有备货待办挂着，说明收尾没做")

        # Cannot cancel posted delivery
        with self.assertRaises(ValueError):
            sales.cancel_delivery(self.conn, dn_nostock["id"], actor="wh")

    def test_delivery_fifo_lot_consumption_and_unassigned_first(self) -> None:
        wh = mdm.create_warehouse(self.conn, "W-FIFO", "批次发货仓", actor="tester")
        cus = mdm.create_partner(self.conn, "customer", "C-FIFO", "批次客户", actor="tester")
        fg_mix = mdm.create_item(self.conn, "FG-MIX", "混合批次成品", kind="finished", actor="tester")
        fg_lot = mdm.create_item(self.conn, "FG-LOT", "纯批次成品", kind="finished", actor="tester")

        # 1) Mixed stock: non-lot 2.0, then LOT-B 3.0 (earlier inbound), then LOT-A 5.0 (later inbound)
        stock.post_move(self.conn, "in_prod", fg_mix["id"], wh["id"], 2.0, lot_no=None, actor="wh")
        stock.post_move(self.conn, "in_prod", fg_mix["id"], wh["id"], 3.0, lot_no="LOT-B", actor="wh")
        stock.post_move(self.conn, "in_prod", fg_mix["id"], wh["id"], 5.0, lot_no="LOT-A", actor="wh")

        # 2) Pure lot stock: LOT-2026-01 qty 2.0
        stock.post_move(self.conn, "in_prod", fg_lot["id"], wh["id"], 2.0, lot_no="LOT-2026-01", actor="wh")

        so = sales.create_order(self.conn, cus["id"], actor="sales_u")
        sales.add_line(self.conn, so["id"], fg_mix["id"], qty=10.0, price_cents=5000, actor="sales_u")
        sales.add_line(self.conn, so["id"], fg_lot["id"], qty=2.0, price_cents=8000, actor="sales_u")
        sales.transition(self.conn, so["id"], "confirmed", actor="sales_u")
        sales.transition(self.conn, so["id"], "planned", actor="planner")

        # Delivery 1: ship 4.0 of fg_mix (takes 2.0 unassigned first, then 2.0 from LOT-B) + 2.0 of fg_lot
        dn1 = sales.create_delivery(self.conn, so["id"], warehouse_id=wh["id"], actor="wh")
        sales.add_delivery_line(self.conn, dn1["id"], fg_mix["id"], qty=4.0, actor="wh")
        sales.add_delivery_line(self.conn, dn1["id"], fg_lot["id"], qty=2.0, actor="wh")
        p1 = sales.post_delivery(self.conn, dn1["id"], actor="wh")
        self.assertEqual(p1["order_status"], "planned")

        mix_moves1 = [(m["qty"], m["lot_no"]) for m in p1["moves"] if m["item_id"] == fg_mix["id"]]
        self.assertEqual(mix_moves1, [(-2.0, None), (-2.0, "LOT-B")])
        lot_moves1 = [(m["qty"], m["lot_no"]) for m in p1["moves"] if m["item_id"] == fg_lot["id"]]
        self.assertEqual(lot_moves1, [(-2.0, "LOT-2026-01")])

        # Warehouse balance and lot balances reduced in sync
        self.assertEqual(stock.balance(self.conn, fg_mix["id"], wh["id"]), 6.0)
        self.assertEqual(
            {x["lot_no"]: x["qty"] for x in stock.lot_balances(self.conn, item_id=fg_mix["id"], warehouse_id=wh["id"])},
            {"LOT-B": 1.0, "LOT-A": 5.0},
        )
        self.assertEqual(stock.balance(self.conn, fg_lot["id"], wh["id"]), 0.0)
        self.assertEqual(stock.lot_balances(self.conn, item_id=fg_lot["id"], warehouse_id=wh["id"]), [])

        # Partial shipped order still cannot bypass post_delivery via transition("shipped")
        with self.assertRaises(ValueError):
            sales.transition(self.conn, so["id"], "shipped", actor="wh")

        # Delivery 2: ship 4.0 of fg_mix -> exhausts LOT-B (1.0) then consumes LOT-A (3.0)
        dn2 = sales.create_delivery(self.conn, so["id"], warehouse_id=wh["id"], actor="wh")
        sales.add_delivery_line(self.conn, dn2["id"], fg_mix["id"], qty=4.0, actor="wh")
        p2 = sales.post_delivery(self.conn, dn2["id"], actor="wh")
        self.assertEqual(p2["order_status"], "planned")
        self.assertEqual([(m["qty"], m["lot_no"]) for m in p2["moves"]], [(-1.0, "LOT-B"), (-3.0, "LOT-A")])
        self.assertEqual(stock.balance(self.conn, fg_mix["id"], wh["id"]), 2.0)
        self.assertEqual(
            {x["lot_no"]: x["qty"] for x in stock.lot_balances(self.conn, item_id=fg_mix["id"], warehouse_id=wh["id"])},
            {"LOT-A": 2.0},
        )

        # Delivery 3: ship final 2.0 of fg_mix -> exhausts LOT-A, total=0, lots=[], order=shipped
        dn3 = sales.create_delivery(self.conn, so["id"], warehouse_id=wh["id"], actor="wh")
        sales.add_delivery_line(self.conn, dn3["id"], fg_mix["id"], qty=2.0, actor="wh")
        p3 = sales.post_delivery(self.conn, dn3["id"], actor="wh")
        self.assertEqual(p3["order_status"], "shipped")
        self.assertEqual([(m["qty"], m["lot_no"]) for m in p3["moves"]], [(-2.0, "LOT-A")])
        self.assertEqual(stock.balance(self.conn, fg_mix["id"], wh["id"]), 0.0)
        self.assertEqual(stock.lot_balances(self.conn, item_id=fg_mix["id"], warehouse_id=wh["id"]), [])


class TestAccountsAndPermissions(BaseDataTest):
    def test_busy_timeout_enabled_on_connect(self) -> None:
        row = self.conn.execute("PRAGMA busy_timeout").fetchone()
        self.assertEqual(row[0], 5000)

    def test_user_lifecycle_audit_sanitization_and_last_admin_guard(self) -> None:
        self.assertEqual(accounts.count_users(self.conn), 0)
        self.assertEqual(accounts.list_users(self.conn), [])

        # Password < 8 chars rejected
        with self.assertRaises(ValueError):
            accounts.create_user(self.conn, "shortpw", "1234567", "admin", "短密码", actor="setup")

        # Invalid role rejected
        with self.assertRaises(ValueError):
            accounts.create_user(self.conn, "badrole", "password123", "superuser", "坏角色", actor="setup")

        # Create first admin
        admin1 = accounts.create_user(
            self.conn, "admin", "AdminPass123", "admin", "系统管理员", actor="setup"
        )
        self.assertEqual(admin1["username"], "admin")
        self.assertEqual(admin1["role"], "admin")
        self.assertEqual(admin1["display_name"], "系统管理员")
        self.assertEqual(admin1["is_active"], 1)
        self.assertNotIn("password_hash", admin1)
        self.assertNotIn("salt", admin1)
        self.assertEqual(accounts.count_users(self.conn), 1)

        # Duplicate username rejected
        with self.assertRaises(ValueError):
            accounts.create_user(self.conn, "admin", "OtherPass123", "sales", "重复", actor="admin")

        # Raw row has 16-byte hex salt and 32-byte hex PBKDF2 hash, never plaintext
        raw = self.conn.execute("SELECT * FROM users WHERE id = ?", (admin1["id"],)).fetchone()
        self.assertEqual(len(bytes.fromhex(raw["salt"])), 16)
        self.assertEqual(len(bytes.fromhex(raw["password_hash"])), 32)
        self.assertNotIn("AdminPass123", raw["password_hash"])

        # Verify user
        ok = accounts.verify_user(self.conn, "admin", "AdminPass123")
        self.assertIsNotNone(ok)
        self.assertEqual(ok["id"], admin1["id"])
        self.assertNotIn("password_hash", ok)
        self.assertNotIn("salt", ok)
        self.assertIsNone(accounts.verify_user(self.conn, "admin", "WrongPass123"))
        self.assertIsNone(accounts.verify_user(self.conn, "admin", "short"))
        self.assertIsNone(accounts.verify_user(self.conn, "nobody", "AdminPass123"))

        # Last admin protection: cannot delete or deactivate the sole admin
        with self.assertRaises(ValueError):
            accounts.delete_user(self.conn, admin1["id"], actor="admin")
        with self.assertRaises(ValueError):
            accounts.set_user_active(self.conn, admin1["id"], False, actor="admin")

        # Create regular warehouse user and second admin
        wh_user = accounts.create_user(
            self.conn, "wh01", "WarePass123", "warehouse", "仓管小王", actor="admin"
        )
        admin2 = accounts.create_user(
            self.conn, "admin2", "Admin2Pass123", "admin", "副管理员", actor="admin"
        )
        self.assertEqual(accounts.count_users(self.conn), 3)
        listed = accounts.list_users(self.conn)
        self.assertEqual(len(listed), 3)
        for u in listed:
            self.assertNotIn("password_hash", u)
            self.assertNotIn("salt", u)

        # Deactivate & reactivate regular user
        wh_token = accounts.create_session(self.conn, wh_user["id"])
        self.assertIsNotNone(accounts.session_user(self.conn, wh_token))
        disabled = accounts.set_user_active(self.conn, wh_user["id"], False, actor="admin")
        self.assertEqual(disabled["is_active"], 0)
        self.assertIsNone(accounts.verify_user(self.conn, "wh01", "WarePass123"))
        self.assertIsNone(accounts.session_user(self.conn, wh_token))

        reenabled = accounts.set_user_active(self.conn, wh_user["id"], True, actor="admin")
        self.assertEqual(reenabled["is_active"], 1)
        self.assertIsNotNone(accounts.verify_user(self.conn, "wh01", "WarePass123"))

        # Reset password invalidates old password & existing sessions
        wh_token2 = accounts.create_session(self.conn, wh_user["id"])
        with self.assertRaises(ValueError):
            accounts.reset_password(self.conn, wh_user["id"], "1234567", actor="admin")
        accounts.reset_password(self.conn, wh_user["id"], "NewWarePass999", actor="admin")
        self.assertIsNone(accounts.verify_user(self.conn, "wh01", "WarePass123"))
        self.assertIsNotNone(accounts.verify_user(self.conn, "wh01", "NewWarePass999"))
        self.assertIsNone(accounts.session_user(self.conn, wh_token2))

        # Soft delete regular user
        deleted_wh = accounts.delete_user(self.conn, wh_user["id"], actor="admin")
        self.assertIsNotNone(deleted_wh["deleted_at"])
        self.assertIsNone(accounts.verify_user(self.conn, "wh01", "NewWarePass999"))
        self.assertEqual(accounts.count_users(self.conn), 2)

        # Deactivate admin2 -> admin1 is now sole active admin and cannot be deleted
        accounts.set_user_active(self.conn, admin2["id"], False, actor="admin")
        with self.assertRaises(ValueError):
            accounts.delete_user(self.conn, admin1["id"], actor="admin")
        # Inactive admin2 CAN be deleted since admin1 remains active
        accounts.delete_user(self.conn, admin2["id"], actor="admin")
        self.assertEqual(accounts.count_users(self.conn), 1)
        # Now admin1 is the last admin and still cannot be deleted
        with self.assertRaises(ValueError):
            accounts.delete_user(self.conn, admin1["id"], actor="admin")

        # Audit logs never contain password, password_hash, or salt; only 4 allowed user fields
        user_logs = audit.list_logs(self.conn, entity="user")
        self.assertGreaterEqual(len(user_logs), 6)
        allowed_keys = {"username", "role", "display_name", "is_active"}
        for entry in user_logs:
            raw_json = (entry["before_json"] or "") + (entry["after_json"] or "")
            for secret in ("AdminPass123", "WarePass123", "NewWarePass999", "password_hash", "salt"):
                self.assertNotIn(secret, raw_json)
            if entry["before"] is not None:
                self.assertEqual(set(entry["before"].keys()), allowed_keys)
            if entry["after"] is not None:
                self.assertEqual(set(entry["after"].keys()), allowed_keys)

    def test_role_write_and_audit_permissions(self) -> None:
        expected_modules = {
            "items", "partners", "warehouses", "sales", "plans", "purchase",
            "stock", "mes", "equipment", "quality", "approvals", "finance",
            "todos", "inbox", "imports", "oa", "docs",
        }
        self.assertEqual(set(accounts.WRITE_PERMISSIONS.keys()), expected_modules)
        self.assertEqual(
            accounts.ROLES,
            ("admin", "manager", "sales", "production", "purchase", "warehouse", "quality"),
        )

        # Admin can write every module
        for mod in expected_modules:
            self.assertTrue(accounts.can_write("admin", mod))
        self.assertFalse(accounts.can_write("admin", "nonexistent_module"))
        self.assertFalse(accounts.can_write("unknown_role", "sales"))

        # Role-specific matrix checks
        self.assertTrue(accounts.can_write("manager", "approvals"))
        self.assertTrue(accounts.can_write("manager", "items"))
        self.assertFalse(accounts.can_write("manager", "sales"))
        self.assertTrue(accounts.can_write("sales", "sales"))
        self.assertFalse(accounts.can_write("sales", "purchase"))
        self.assertTrue(accounts.can_write("production", "plans"))
        self.assertTrue(accounts.can_write("production", "mes"))
        self.assertFalse(accounts.can_write("production", "stock"))
        self.assertTrue(accounts.can_write("purchase", "purchase"))
        self.assertTrue(accounts.can_write("purchase", "partners"))
        self.assertFalse(accounts.can_write("purchase", "stock"))
        self.assertTrue(accounts.can_write("warehouse", "stock"))
        self.assertTrue(accounts.can_write("warehouse", "purchase"))
        self.assertTrue(accounts.can_write("warehouse", "warehouses"))
        self.assertFalse(accounts.can_write("warehouse", "sales"))
        self.assertTrue(accounts.can_write("quality", "quality"))
        self.assertFalse(accounts.can_write("quality", "mes"))

        # todos / inbox writable by all roles
        for role in accounts.ROLES:
            self.assertTrue(accounts.can_write(role, "todos"))
            self.assertTrue(accounts.can_write(role, "inbox"))

        # Audit read: only admin and manager
        for role in accounts.ROLES:
            self.assertEqual(accounts.can_read_audit(role), role in ("admin", "manager"))
        self.assertFalse(accounts.can_read_audit(None))

    def test_session_issue_expiry_and_destroy(self) -> None:
        u1 = accounts.create_user(self.conn, "s_admin", "StrongPass1", "admin", "会话管理", actor="setup")
        u2 = accounts.create_user(self.conn, "s_sales", "StrongPass2", "sales", "会话销售", actor="s_admin")

        tok1 = accounts.create_session(self.conn, u1["id"])
        tok2 = accounts.create_session(self.conn, u1["id"])
        tok_u2 = accounts.create_session(self.conn, u2["id"])
        self.assertNotEqual(tok1, tok2)

        # DB stores only SHA-256 hash, never plaintext token
        expected_hash = hashlib.sha256(tok1.encode("utf-8")).hexdigest()
        s_row = self.conn.execute(
            "SELECT * FROM sessions WHERE token_hash = ?",
            (expected_hash,),
        ).fetchone()
        self.assertIsNotNone(s_row)
        self.assertIsNone(
            self.conn.execute("SELECT * FROM sessions WHERE token_hash = ?", (tok1,)).fetchone()
        )
        # Audit logs never contain plaintext token
        session_logs = audit.list_logs(self.conn, entity="session")
        self.assertGreaterEqual(len(session_logs), 3)
        for entry in session_logs:
            raw_json = (entry["before_json"] or "") + (entry["after_json"] or "")
            self.assertNotIn(tok1, raw_json)

        # Valid session resolves to safe user dict
        resolved = accounts.session_user(self.conn, tok1)
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved["username"], "s_admin")
        self.assertNotIn("password_hash", resolved)
        self.assertNotIn("salt", resolved)
        self.assertIsNone(accounts.session_user(self.conn, "invalid-token"))
        self.assertIsNone(accounts.session_user(self.conn, ""))
        self.assertIsNone(accounts.session_user(self.conn, None))

        # Expire tok1 -> session_user returns None
        self.conn.execute(
            "UPDATE sessions SET expires_at = '2020-01-01T00:00:00Z' WHERE token_hash = ?",
            (expected_hash,),
        )
        self.conn.commit()
        self.assertIsNone(accounts.session_user(self.conn, tok1))
        self.assertIsNotNone(accounts.session_user(self.conn, tok2))

        # destroy_session revokes tok2 only
        self.assertTrue(accounts.destroy_session(self.conn, tok2))
        self.assertFalse(accounts.destroy_session(self.conn, tok2))
        self.assertIsNone(accounts.session_user(self.conn, tok2))
        self.assertIsNotNone(accounts.session_user(self.conn, tok_u2))

        # destroy_user_sessions revokes all sessions of u1 without affecting u2
        tok3 = accounts.create_session(self.conn, u1["id"])
        tok4 = accounts.create_session(self.conn, u1["id"])
        revoked = accounts.destroy_user_sessions(self.conn, u1["id"])
        self.assertGreaterEqual(revoked, 2)
        self.assertIsNone(accounts.session_user(self.conn, tok3))
        self.assertIsNone(accounts.session_user(self.conn, tok4))
        self.assertIsNotNone(accounts.session_user(self.conn, tok_u2))

    def test_accounts_preserves_caller_transaction_ownership(self) -> None:
        self.conn.execute("BEGIN")
        accounts.create_user(self.conn, "tx_user", "TxPassword1", "sales", "事务用户", actor="setup")
        self.assertTrue(self.conn.in_transaction)
        self.conn.rollback()
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(accounts.count_users(self.conn), 0)


class TestBackupAndExport(BaseDataTest):
    def test_create_backup_list_backups_and_failure_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            db_file = root / "live.db"
            bdir = root / "backups"

            # Empty/nonexistent backup dir returns []
            self.assertEqual(backup.list_backups(bdir), [])

            # Build real WAL database with seeded data and user account
            live_conn = db.connect(db_file)
            try:
                db.init_db(live_conn)
                seed.seed_demo(live_conn)
                accounts.create_user(live_conn, "bk_admin", "BackupPass123", "admin", "备份管理员", actor="setup")

                bk1 = backup.create_backup(live_conn, bdir)
                self.assertTrue(bk1.exists())
                self.assertTrue(bk1.name.startswith("mfg-"))
                self.assertEqual(bk1.suffix, ".db")

                # Verify backup file opens cleanly and contains seeded tables/data
                verify_conn = sqlite3.connect(str(bk1))
                try:
                    self.assertEqual(verify_conn.execute("PRAGMA quick_check").fetchone()[0], "ok")
                    tables = {
                        r[0]
                        for r in verify_conn.execute(
                            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                        ).fetchall()
                    }
                    self.assertIn("items", tables)
                    self.assertIn("sales_orders", tables)
                    self.assertIn("users", tables)
                    item_cnt = verify_conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
                    self.assertGreaterEqual(item_cnt, 3)
                finally:
                    verify_conn.close()

                # Second backup does not clobber first; list_backups sorted newest first
                bk2 = backup.create_backup(live_conn, bdir)
                self.assertNotEqual(bk1, bk2)
                (bdir / "ignore.txt").write_text("not a db", encoding="utf-8")

                listed = backup.list_backups(bdir)
                self.assertEqual(len(listed), 2)
                self.assertEqual(listed[0]["name"], bk2.name)
                self.assertEqual(listed[1]["name"], bk1.name)
                for item in listed:
                    self.assertIn("name", item)
                    self.assertIn("size", item)
                    self.assertIn("created_at", item)
                    self.assertGreater(item["size"], 0)
            finally:
                live_conn.close()

            # Failure path: 0-table DB raises ValueError and deletes only temp file
            fail_dir = root / "fail_backups"
            empty_conn = sqlite3.connect(":memory:")
            try:
                with self.assertRaises(ValueError):
                    backup.create_backup(empty_conn, fail_dir)
                self.assertEqual(list(fail_dir.iterdir()), [])
            finally:
                empty_conn.close()

    def test_create_backup_same_second_no_clobber_and_ignores_temp_files(self) -> None:
        fixed_now = datetime(2026, 11, 26, 12, 34, 56)

        class _FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed_now if tz is None else fixed_now.replace(tzinfo=tz)

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            db_file = root / "live.db"
            bdir = root / "backups"

            live_conn = db.connect(db_file)
            try:
                db.init_db(live_conn)
                seed.seed_demo(live_conn)

                with patch.object(backup, "datetime", _FixedDateTime):
                    bk1 = backup.create_backup(live_conn, bdir)
                    bk2 = backup.create_backup(live_conn, bdir)
                    bk3 = backup.create_backup(live_conn, bdir)

                    self.assertEqual(bk1.name, "mfg-20261126-123456.db")
                    self.assertEqual(bk2.name, "mfg-20261126-123456-2.db")
                    self.assertEqual(bk3.name, "mfg-20261126-123456-3.db")
                    self.assertEqual(len({bk1, bk2, bk3}), 3)

                    for bk in (bk1, bk2, bk3):
                        self.assertTrue(bk.exists())
                        vconn = sqlite3.connect(str(bk))
                        try:
                            self.assertEqual(vconn.execute("PRAGMA quick_check").fetchone()[0], "ok")
                            self.assertGreaterEqual(
                                vconn.execute("SELECT COUNT(*) FROM items").fetchone()[0], 3
                            )
                        finally:
                            vconn.close()

                    # Failed backup in same dir & same second never deletes published files or leaves temp files
                    empty_conn = sqlite3.connect(":memory:")
                    try:
                        with self.assertRaises(ValueError):
                            backup.create_backup(empty_conn, bdir)
                    finally:
                        empty_conn.close()

                    self.assertTrue(bk1.exists())
                    self.assertTrue(bk2.exists())
                    self.assertTrue(bk3.exists())
                    self.assertEqual(list(bdir.glob(".tmp-*")), [])

                # list_backups lists only formally named backup files, never temp/stray files
                (bdir / ".tmp-inprogress.db").write_bytes(b"temp")
                (bdir / ".tmp-mfg-20261126-123456.db").write_bytes(b"temp")
                (bdir / "stray.db").write_bytes(b"not a formal backup")
                (bdir / "ignore.txt").write_text("notes", encoding="utf-8")

                listed_names = [entry["name"] for entry in backup.list_backups(bdir)]
                self.assertEqual(
                    listed_names,
                    [
                        "mfg-20261126-123456-3.db",
                        "mfg-20261126-123456-2.db",
                        "mfg-20261126-123456.db",
                    ],
                )
            finally:
                live_conn.close()

    def test_create_backup_rejects_active_transaction_without_creating_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            db_file = root / "live.db"
            fresh_dir = root / "never_created"
            existing_dir = root / "existing"

            live_conn = db.connect(db_file)
            try:
                db.init_db(live_conn)
                seed.seed_demo(live_conn)
                published = backup.create_backup(live_conn, existing_dir)

                live_conn.execute("BEGIN")
                self.assertTrue(live_conn.in_transaction)
                with self.assertRaises(ValueError):
                    backup.create_backup(live_conn, fresh_dir)
                self.assertFalse(fresh_dir.exists())

                with self.assertRaises(ValueError):
                    backup.create_backup(live_conn, existing_dir)
                self.assertTrue(published.exists())
                self.assertEqual([p.name for p in existing_dir.iterdir()], [published.name])

                live_conn.rollback()
                self.assertFalse(live_conn.in_transaction)
                bk_after = backup.create_backup(live_conn, existing_dir)
                self.assertTrue(bk_after.exists())
            finally:
                live_conn.close()

    def test_export_zip_contains_all_business_tables_and_readme(self) -> None:
        seed.seed_demo(self.conn)
        accounts.create_user(self.conn, "exp_admin", "ExportPass123", "admin", "导出管理员", actor="setup")
        accounts.create_session(self.conn, accounts.list_users(self.conn)[0]["id"])

        payload = backup.export_zip(self.conn)
        self.assertIsInstance(payload, bytes)
        self.assertGreater(len(payload), 0)

        with zipfile.ZipFile(io.BytesIO(payload), "r") as zf:
            names = set(zf.namelist())
            self.assertIn("README.txt", names)

            # All business tables (db._ALLOWED_TABLES + audit_logs) present as CSV
            expected_tables = set(db._ALLOWED_TABLES) | {"audit_logs"}
            for table_name in expected_tables:
                self.assertIn(f"{table_name}.csv", names)

            # Auth/session tables excluded from CSV export
            self.assertNotIn("users.csv", names)
            self.assertNotIn("sessions.csv", names)

            # README includes export timestamp and table names
            readme = zf.read("README.txt").decode("utf-8")
            self.assertIn("导出时间", readme)
            for table_name in expected_tables:
                self.assertIn(table_name, readme)

            # CSV is UTF-8-SIG (with BOM) and preserves Chinese data
            raw_items_csv = zf.read("items.csv")
            self.assertTrue(raw_items_csv.startswith(b"\xef\xbb\xbf"))
            reader = list(csv.reader(io.StringIO(raw_items_csv.decode("utf-8-sig"))))
            self.assertIn("code", reader[0])
            self.assertIn("name", reader[0])
            self.assertGreaterEqual(len(reader), 4)  # header + 3 seeded items

    def test_export_zip_snapshot_consistency_and_transaction_ownership(self) -> None:
        def _item_codes_from_zip(payload: bytes) -> set[str]:
            with zipfile.ZipFile(io.BytesIO(payload), "r") as zf:
                rows = list(csv.reader(io.StringIO(zf.read("items.csv").decode("utf-8-sig"))))
            code_idx = rows[0].index("code")
            return {r[code_idx] for r in rows[1:]}

        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = Path(tmpdir) / "wal_export.db"
            conn1 = db.connect(db_file)
            conn2 = db.connect(db_file)
            try:
                db.init_db(conn1)
                mdm.create_item(conn1, "SNAP-INIT", "初始物料", kind="raw", actor="tester")

                # 1. Uncommitted write on another connection is not visible in export
                conn2.execute("BEGIN")
                mdm.create_item(conn2, "SNAP-UNCOMMITTED", "未提交物料", kind="raw", actor="tester")
                self.assertTrue(conn2.in_transaction)

                codes_1 = _item_codes_from_zip(backup.export_zip(conn1))
                self.assertIn("SNAP-INIT", codes_1)
                self.assertNotIn("SNAP-UNCOMMITTED", codes_1)
                self.assertFalse(conn1.in_transaction)
                conn2.rollback()

                # 2. Mid-export concurrent commit on conn2 is isolated from conn1's single read snapshot
                orig_list_tables = backup._list_export_tables
                observed_in_tx: list[bool] = []

                def _spy_list_tables(conn: sqlite3.Connection) -> list[str]:
                    tables = orig_list_tables(conn)
                    observed_in_tx.append(conn.in_transaction)
                    mdm.create_item(conn2, "SNAP-MID-COMMIT", "并发提交物料", kind="raw", actor="tester")
                    return tables

                with patch.object(backup, "_list_export_tables", side_effect=_spy_list_tables):
                    codes_2 = _item_codes_from_zip(backup.export_zip(conn1))

                self.assertEqual(observed_in_tx, [True])
                self.assertFalse(conn1.in_transaction)
                self.assertIn("SNAP-INIT", codes_2)
                self.assertNotIn("SNAP-MID-COMMIT", codes_2)
                # After read transaction closed, conn1 sees the newly committed item
                self.assertIsNotNone(mdm.get_item_by_code(conn1, "SNAP-MID-COMMIT"))

                # 3. Caller-owned transaction is preserved (neither committed nor rolled back)
                conn1.execute("BEGIN")
                conn1.execute("SELECT COUNT(*) FROM items").fetchone()
                mdm.create_item(conn2, "SNAP-AFTER-BEGIN", "外层事务后提交", kind="raw", actor="tester")
                codes_3 = _item_codes_from_zip(backup.export_zip(conn1))
                self.assertTrue(conn1.in_transaction)
                self.assertNotIn("SNAP-AFTER-BEGIN", codes_3)
                conn1.rollback()
                self.assertFalse(conn1.in_transaction)

                # Caller-owned write transaction keeps uncommitted changes uncommitted
                conn1.execute("BEGIN")
                mdm.create_item(conn1, "SNAP-CALLER-TX", "调用方未提交", kind="raw", actor="tester")
                codes_4 = _item_codes_from_zip(backup.export_zip(conn1))
                self.assertTrue(conn1.in_transaction)
                self.assertIn("SNAP-CALLER-TX", codes_4)
                conn1.rollback()
                self.assertFalse(conn1.in_transaction)
                self.assertIsNone(mdm.get_item_by_code(conn1, "SNAP-CALLER-TX"))
            finally:
                conn2.close()
                conn1.close()


def _build_xlsx_bytes(
    sheet_xml: str,
    shared_strings_xml: str | None = None,
    workbook_xml: str | None = None,
    rels_xml: str | None = None,
    sheet_path: str = "xl/worksheets/sheet1.xml",
) -> bytes:
    """Build a minimal OOXML .xlsx zip payload in memory using pure stdlib."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        if workbook_xml is not None:
            zf.writestr("xl/workbook.xml", workbook_xml.encode("utf-8"))
        if rels_xml is not None:
            zf.writestr("xl/_rels/workbook.xml.rels", rels_xml.encode("utf-8"))
        if shared_strings_xml is not None:
            zf.writestr("xl/sharedStrings.xml", shared_strings_xml.encode("utf-8"))
        zf.writestr(sheet_path, sheet_xml.encode("utf-8"))
    return buf.getvalue()


class TestImportData(BaseDataTest):
    def test_imports_permission_is_admin_only_and_roles_unchanged(self) -> None:
        self.assertEqual(
            accounts.ROLES,
            ("admin", "manager", "sales", "production", "purchase", "warehouse", "quality"),
        )
        self.assertIn("imports", accounts.WRITE_PERMISSIONS)
        self.assertEqual(accounts.WRITE_PERMISSIONS["imports"], {"admin"})
        for role in accounts.ROLES:
            self.assertEqual(accounts.can_write(role, "imports"), role == "admin")

    def test_parse_table_csv_chinese_bom_blank_rows_and_errors(self) -> None:
        raw_csv = (
            " code , name , unit , kind , spec , material , safety_stock \r\n"
            "  M-001 , 碳钢螺栓 , 个 , raw , M8x30 , 45号钢 , 50 \r\n"
            " , , , , , , \r\n"
            "\r\n"
            "M-002,铝合金外壳,件,semi\r\n"
        ).encode("utf-8-sig")

        rows = import_data.parse_table(raw_csv, "items.CSV")
        self.assertEqual(len(rows), 2)
        self.assertEqual(
            rows[0],
            {
                "code": "M-001",
                "name": "碳钢螺栓",
                "unit": "个",
                "kind": "raw",
                "spec": "M8x30",
                "material": "45号钢",
                "safety_stock": "50",
                "_row_no": 2,
            },
        )
        self.assertEqual(
            rows[1],
            {
                "code": "M-002",
                "name": "铝合金外壳",
                "unit": "件",
                "kind": "semi",
                "spec": "",
                "material": "",
                "safety_stock": "",
                "_row_no": 5,
            },
        )

        # Invalid extension, empty payload, empty header, duplicate header, bad UTF-8
        with self.assertRaises(ValueError):
            import_data.parse_table(raw_csv, "items.txt")
        with self.assertRaises(ValueError):
            import_data.parse_table(raw_csv, "items.xls")
        with self.assertRaises(ValueError):
            import_data.parse_table(b"", "items.csv")
        with self.assertRaises(ValueError):
            import_data.parse_table(b"\xef\xbb\xbf   \n", "items.csv")
        with self.assertRaises(ValueError):
            import_data.parse_table(b" , , \n1,2,3\n", "items.csv")
        with self.assertRaises(ValueError):
            import_data.parse_table(b"code,name,code\nA,B,C\n", "items.csv")
        with self.assertRaises(ValueError):
            import_data.parse_table("中文GBK".encode("gbk"), "items.csv")

    def test_parse_table_xlsx_shared_strings_inline_numbers_and_unsupported_structures(self) -> None:
        ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
        r_ns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
        rel_ns = "http://schemas.openxmlformats.org/package/2006/relationships"

        workbook_xml = (
            f'<?xml version="1.0" encoding="UTF-8"?>'
            f'<workbook xmlns="{ns}" xmlns:r="{r_ns}">'
            f'<sheets><sheet name="主数据" sheetId="1" r:id="rId1"/></sheets>'
            f'</workbook>'
        )
        rels_xml = (
            f'<?xml version="1.0" encoding="UTF-8"?>'
            f'<Relationships xmlns="{rel_ns}">'
            f'<Relationship Id="rId1" '
            f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="worksheets/sheet1.xml"/>'
            f'</Relationships>'
        )
        shared_strings_xml = (
            f'<?xml version="1.0" encoding="UTF-8"?>'
            f'<sst xmlns="{ns}" count="7" uniqueCount="7">'
            f'<si><t>code</t></si>'
            f'<si><t>name</t></si>'
            f'<si><t>unit</t></si>'
            f'<si><t>kind</t></si>'
            f'<si><t>safety_stock</t></si>'
            f'<si><t>  XLSX-01  </t></si>'
            f'<si><r><t>精密</t></r><r><t>轴承</t></r></si>'
            f'</sst>'
        )
        sheet_xml = (
            f'<?xml version="1.0" encoding="UTF-8"?>'
            f'<worksheet xmlns="{ns}"><sheetData>'
            f'<row r="1">'
            f'<c r="A1" t="s"><v>0</v></c>'
            f'<c r="B1" t="s"><v>1</v></c>'
            f'<c r="C1" t="s"><v>2</v></c>'
            f'<c r="D1" t="s"><v>3</v></c>'
            f'<c r="E1" t="s"><v>4</v></c>'
            f'</row>'
            f'<row r="2">'
            f'<c r="A2" t="s"><v>5</v></c>'
            f'<c r="B2" t="s"><v>6</v></c>'
            f'<c r="C2" t="inlineStr"><is><t> 套 </t></is></c>'
            f'<c r="D2" t="inlineStr"><is><t>finished</t></is></c>'
            f'<c r="E2"><v>25</v></c>'
            f'</row>'
            f'<row r="3">'
            f'<c r="A3" t="inlineStr"><is><t>   </t></is></c>'
            f'</row>'
            f'<row r="4">'
            f'<c r="A4" t="inlineStr"><is><t>XLSX-02</t></is></c>'
            f'<c r="B4" t="inlineStr"><is><t>垫片</t></is></c>'
            f'<c r="C4" t="inlineStr"><is><t>个</t></is></c>'
            f'<c r="D4" t="inlineStr"><is><t>raw</t></is></c>'
            f'</row>'
            f'</sheetData></worksheet>'
        )

        xlsx_bytes = _build_xlsx_bytes(sheet_xml, shared_strings_xml, workbook_xml, rels_xml)
        rows = import_data.parse_table(xlsx_bytes, "master.xlsx")
        self.assertEqual(len(rows), 2)
        self.assertEqual(
            rows[0],
            {
                "code": "XLSX-01",
                "name": "精密轴承",
                "unit": "套",
                "kind": "finished",
                "safety_stock": "25",
                "_row_no": 2,
            },
        )
        self.assertEqual(
            rows[1],
            {
                "code": "XLSX-02",
                "name": "垫片",
                "unit": "个",
                "kind": "raw",
                "safety_stock": "",
                "_row_no": 4,
            },
        )

        # Bad zip
        with self.assertRaises(ValueError):
            import_data.parse_table(b"not-a-zip", "bad.xlsx")

        # Formula cell rejected
        formula_sheet = (
            f'<worksheet xmlns="{ns}"><sheetData>'
            f'<row r="1"><c r="A1" t="inlineStr"><is><t>qty</t></is></c></row>'
            f'<row r="2"><c r="A2"><f>1+2</f><v>3</v></c></row>'
            f'</sheetData></worksheet>'
        )
        with self.assertRaises(ValueError):
            import_data.parse_table(_build_xlsx_bytes(formula_sheet), "formula.xlsx")

        # Unsupported cell type (boolean t="b") rejected
        bool_sheet = (
            f'<worksheet xmlns="{ns}"><sheetData>'
            f'<row r="1"><c r="A1" t="inlineStr"><is><t>flag</t></is></c></row>'
            f'<row r="2"><c r="A2" t="b"><v>1</v></c></row>'
            f'</sheetData></worksheet>'
        )
        with self.assertRaises(ValueError):
            import_data.parse_table(_build_xlsx_bytes(bool_sheet), "bool.xlsx")

        # Missing sharedStrings.xml when t="s" used
        missing_ss_sheet = (
            f'<worksheet xmlns="{ns}"><sheetData>'
            f'<row r="1"><c r="A1" t="s"><v>0</v></c></row>'
            f'</sheetData></worksheet>'
        )
        with self.assertRaises(ValueError):
            import_data.parse_table(_build_xlsx_bytes(missing_ss_sheet), "no_ss.xlsx")

        # Empty sheet rejected
        empty_sheet = f'<worksheet xmlns="{ns}"><sheetData/></worksheet>'
        with self.assertRaises(ValueError):
            import_data.parse_table(_build_xlsx_bytes(empty_sheet), "empty.xlsx")

    def test_validate_rows_typical_errors_across_all_three_kinds_without_writes(self) -> None:
        mdm.create_item(self.conn, "IT-EXIST", "既有物料", unit="pcs", kind="raw", actor="tester")
        mdm.create_partner(self.conn, "supplier", "PT-EXIST", "既有供应商", actor="tester")
        mdm.create_warehouse(self.conn, "WH-01", "主仓", actor="tester")

        # Unknown kind raises ValueError
        with self.assertRaises(ValueError):
            import_data.validate_rows(self.conn, "unknown_kind", [])
        with self.assertRaises(ValueError):
            import_data.apply_import(self.conn, "unknown_kind", [], actor="admin")

        # 1. items errors: missing required, bad kind, negative safety_stock, in-file dup, DB conflict
        item_rows = [
            {"code": "IT-NEW-1", "name": "正常件", "unit": "pcs", "kind": "raw", "safety_stock": "10"},
            {"code": "", "name": "缺编码", "unit": "pcs", "kind": "raw", "safety_stock": "0"},
            {"code": "IT-BAD-KIND", "name": "错类型", "unit": "pcs", "kind": "invalid", "safety_stock": "0"},
            {"code": "IT-BAD-SS", "name": "负安全库存", "unit": "pcs", "kind": "semi", "safety_stock": "-3"},
            {"code": "IT-NEW-1", "name": "文件内重复", "unit": "pcs", "kind": "raw", "safety_stock": "0"},
            {"code": "IT-EXIST", "name": "库内重复", "unit": "pcs", "kind": "finished", "safety_stock": "5"},
        ]
        item_errs = import_data.validate_rows(self.conn, "items", item_rows)
        self.assertEqual([e["row"] for e in item_errs], [3, 4, 5, 6, 7])
        self.assertIn("code", item_errs[0]["reason"])
        self.assertIn("kind", item_errs[1]["reason"])
        self.assertIn("safety_stock", item_errs[2]["reason"])
        self.assertIn("文件内重复", item_errs[3]["reason"])
        self.assertIn("冲突", item_errs[4]["reason"])
        # Validate does not write to DB
        self.assertIsNone(mdm.get_item_by_code(self.conn, "IT-NEW-1"))

        # 2. partners errors: bad kind, missing name, in-file dup, DB conflict
        partner_rows = [
            {"code": "PT-NEW-1", "name": "新客户", "kind": "customer", "contact": "张三", "phone": "000-0000-0000"},
            {"code": "PT-BAD-KIND", "name": "错类型单位", "kind": "both"},
            {"code": "PT-NO-NAME", "name": "", "kind": "supplier"},
            {"code": "PT-NEW-1", "name": "文件内重复", "kind": "customer"},
            {"code": "PT-EXIST", "name": "库内重复", "kind": "supplier"},
        ]
        partner_errs = import_data.validate_rows(self.conn, "partners", partner_rows)
        self.assertEqual([e["row"] for e in partner_errs], [3, 4, 5, 6])
        self.assertIn("kind", partner_errs[0]["reason"])
        self.assertIn("name", partner_errs[1]["reason"])
        self.assertIn("文件内重复", partner_errs[2]["reason"])
        self.assertIn("冲突", partner_errs[3]["reason"])
        self.assertEqual(len(mdm.list_partners(self.conn)), 1)

        # 3. opening_stock errors: missing item, missing warehouse, non-positive qty
        stock_rows = [
            {"item_code": "IT-EXIST", "warehouse_code": "WH-01", "qty": "20", "lot_no": "L01"},
            {"item_code": "IT-MISSING", "warehouse_code": "WH-01", "qty": "10", "lot_no": ""},
            {"item_code": "IT-EXIST", "warehouse_code": "WH-MISSING", "qty": "10", "lot_no": ""},
            {"item_code": "IT-EXIST", "warehouse_code": "WH-01", "qty": "0", "lot_no": ""},
            {"item_code": "IT-EXIST", "warehouse_code": "WH-01", "qty": "-5", "lot_no": ""},
        ]
        stock_errs = import_data.validate_rows(self.conn, "opening_stock", stock_rows)
        self.assertEqual([e["row"] for e in stock_errs], [3, 4, 5, 6])
        self.assertIn("物料编码不存在", stock_errs[0]["reason"])
        self.assertIn("仓库编码不存在", stock_errs[1]["reason"])
        self.assertIn("qty", stock_errs[2]["reason"])
        self.assertIn("qty", stock_errs[3]["reason"])
        self.assertEqual(stock.list_moves(self.conn), [])

    def test_apply_import_partial_success_no_overwrite_and_audit(self) -> None:
        orig_item = mdm.create_item(
            self.conn, "IT-KEEP", "原始物料名", spec="OLD", unit="kg", kind="raw", safety_stock=9, actor="setup"
        )
        orig_partner = mdm.create_partner(
            self.conn, "customer", "PT-KEEP", "原始客户名", contact="老王", phone="111", actor="setup"
        )

        # Items partial import: 2 valid + 3 invalid (DB dup, in-file dup, bad kind)
        item_rows = [
            {"code": "IT-KEEP", "name": "企图覆盖", "unit": "pcs", "kind": "finished", "safety_stock": "99"},
            {"code": "IT-OK-1", "name": "导入原料A", "unit": "kg", "kind": "raw", "spec": "S1", "material": "铜", "safety_stock": ""},
            {"code": "IT-OK-2", "name": "导入成品B", "unit": "台", "kind": "finished", "safety_stock": "15"},
            {"code": "IT-OK-1", "name": "文件内重复A", "unit": "kg", "kind": "raw", "safety_stock": "1"},
            {"code": "IT-BAD", "name": "坏行", "unit": "pcs", "kind": "bad", "safety_stock": "0"},
        ]
        res_items = import_data.apply_import(self.conn, "items", item_rows, actor="admin01")
        self.assertEqual(res_items["created"], 2)
        self.assertEqual([e["row"] for e in res_items["errors"]], [2, 5, 6])

        # Existing item was NOT overwritten
        kept_item = mdm.get_item(self.conn, orig_item["id"])
        self.assertEqual(kept_item["name"], "原始物料名")
        self.assertEqual(kept_item["spec"], "OLD")
        self.assertEqual(kept_item["safety_stock"], 9)

        # New items created with defaults & parsed safety_stock
        ok1 = mdm.get_item_by_code(self.conn, "IT-OK-1")
        ok2 = mdm.get_item_by_code(self.conn, "IT-OK-2")
        self.assertIsNotNone(ok1)
        self.assertEqual(ok1["safety_stock"], 0)
        self.assertEqual(ok1["material"], "铜")
        self.assertIsNotNone(ok2)
        self.assertEqual(ok2["safety_stock"], 15)

        # Partners partial import: 1 valid + 2 invalid (DB dup, bad kind)
        partner_rows = [
            {"code": "PT-KEEP", "name": "企图覆盖客户", "kind": "supplier", "contact": "新联系人"},
            {"code": "PT-OK-1", "name": "导入供应商", "kind": "supplier", "contact": "李四", "phone": "000-0000-0001"},
            {"code": "PT-BAD", "name": "错误枚举", "kind": "other"},
        ]
        res_partners = import_data.apply_import(self.conn, "partners", partner_rows, actor="admin01")
        self.assertEqual(res_partners["created"], 1)
        self.assertEqual([e["row"] for e in res_partners["errors"]], [2, 4])

        # Existing partner was NOT overwritten
        kept_partner = mdm.get_partner(self.conn, orig_partner["id"])
        self.assertEqual(kept_partner["name"], "原始客户名")
        self.assertEqual(kept_partner["kind"], "customer")
        self.assertEqual(kept_partner["contact"], "老王")

        # Audit logs recorded with entity="import"
        import_logs = audit.list_logs(self.conn, entity="import")
        self.assertEqual(len(import_logs), 2)
        kinds_and_counts = {(lg["after"]["kind"], lg["after"]["created"]) for lg in import_logs}
        self.assertEqual(kinds_and_counts, {("items", 2), ("partners", 1)})
        for lg in import_logs:
            self.assertEqual(lg["actor"], "admin01")

    def test_apply_import_opening_stock_balances_lots_and_tx_ownership(self) -> None:
        item = mdm.create_item(self.conn, "IT-STK", "期初物料", unit="pcs", kind="raw", actor="setup")
        wh1 = mdm.create_warehouse(self.conn, "WH-A", "一仓", actor="setup")
        wh2 = mdm.create_warehouse(self.conn, "WH-B", "二仓", actor="setup")

        rows = [
            {"item_code": "IT-STK", "warehouse_code": "WH-A", "qty": "30.5", "lot_no": "LOT-202611"},
            {"item_code": "IT-STK", "warehouse_code": "WH-A", "qty": "19.5", "lot_no": ""},
            {"item_code": "IT-STK", "warehouse_code": "WH-B", "qty": "10", "lot_no": "LOT-B1"},
            {"item_code": "NO-ITEM", "warehouse_code": "WH-A", "qty": "5", "lot_no": ""},
            {"item_code": "IT-STK", "warehouse_code": "WH-A", "qty": "0", "lot_no": ""},
        ]
        res = import_data.apply_import(self.conn, "opening_stock", rows, actor="admin01")
        self.assertEqual(res["created"], 3)
        self.assertEqual([e["row"] for e in res["errors"]], [5, 6])

        # Balances queryable by warehouse and total
        self.assertEqual(stock.balance(self.conn, item["id"], wh1["id"]), 50.0)
        self.assertEqual(stock.balance(self.conn, item["id"], wh2["id"]), 10.0)
        self.assertEqual(stock.balance(self.conn, item["id"]), 60.0)

        # Lot balances reflect lot_no passthrough (empty lot_no excluded from lot_balances)
        lots = stock.lot_balances(self.conn, item_id=item["id"])
        self.assertEqual(
            {(l["warehouse_code"], l["lot_no"]): l["qty"] for l in lots},
            {("WH-A", "LOT-202611"): 30.5, ("WH-B", "LOT-B1"): 10.0},
        )

        # Ledger moves use kind="adjust" and note="期初导入"
        moves = stock.list_moves(self.conn, item_id=item["id"])
        self.assertEqual(len(moves), 3)
        for mv in moves:
            self.assertEqual(mv["kind"], "adjust")
            self.assertEqual(mv["note"], "期初导入")

        # Audit entry written for entity="import"
        imp_logs = audit.list_logs(self.conn, entity="import")
        self.assertEqual(len(imp_logs), 1)
        self.assertEqual(imp_logs[0]["after"]["kind"], "opening_stock")
        self.assertEqual(imp_logs[0]["after"]["created"], 3)

        # Caller-owned transaction ownership preserved (rollback undoes import)
        self.conn.execute("BEGIN")
        tx_res = import_data.apply_import(
            self.conn,
            "opening_stock",
            [{"item_code": "IT-STK", "warehouse_code": "WH-B", "qty": "5", "lot_no": ""}],
            actor="admin01",
        )
        self.assertEqual(tx_res["created"], 1)
        self.assertTrue(self.conn.in_transaction)
        self.conn.rollback()
        self.assertEqual(stock.balance(self.conn, item["id"], wh2["id"]), 10.0)

    def test_parse_table_xlsx_broken_sheet_relationship_no_fallback(self) -> None:
        ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
        r_ns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
        rel_ns = "http://schemas.openxmlformats.org/package/2006/relationships"

        valid_sheet = (
            f'<worksheet xmlns="{ns}"><sheetData>'
            f'<row r="1"><c r="A1" t="inlineStr"><is><t>code</t></is></c></row>'
            f'<row r="2"><c r="A2" t="inlineStr"><is><t>SHEET1-DATA</t></is></c></row>'
            f'</sheetData></worksheet>'
        )
        sheet2 = (
            f'<worksheet xmlns="{ns}"><sheetData>'
            f'<row r="1"><c r="A1" t="inlineStr"><is><t>code</t></is></c></row>'
            f'<row r="2"><c r="A2" t="inlineStr"><is><t>SHEET2-DATA</t></is></c></row>'
            f'</sheetData></worksheet>'
        )

        # 1. workbook.xml declares rId99 which is absent in rels, while sheet1.xml exists -> must raise ValueError
        wb_missing_rel = (
            f'<workbook xmlns="{ns}" xmlns:r="{r_ns}">'
            f'<sheets><sheet name="S1" sheetId="1" r:id="rId99"/></sheets>'
            f'</workbook>'
        )
        rels_other = (
            f'<Relationships xmlns="{rel_ns}">'
            f'<Relationship Id="rId1" Target="worksheets/sheet1.xml"/>'
            f'</Relationships>'
        )
        with self.assertRaises(ValueError):
            import_data.parse_table(
                _build_xlsx_bytes(valid_sheet, workbook_xml=wb_missing_rel, rels_xml=rels_other),
                "bad_rel.xlsx",
            )

        # 2. workbook.xml present, rels file completely missing, while sheet1.xml exists -> must raise ValueError
        wb_rid1 = (
            f'<workbook xmlns="{ns}" xmlns:r="{r_ns}">'
            f'<sheets><sheet name="S1" sheetId="1" r:id="rId1"/></sheets>'
            f'</workbook>'
        )
        with self.assertRaises(ValueError):
            import_data.parse_table(
                _build_xlsx_bytes(valid_sheet, workbook_xml=wb_rid1, rels_xml=None),
                "no_rels.xlsx",
            )

        # 3. workbook.xml declares <sheet> without r:id, while sheet1.xml exists -> must raise ValueError
        wb_no_rid = (
            f'<workbook xmlns="{ns}" xmlns:r="{r_ns}">'
            f'<sheets><sheet name="S1" sheetId="1"/></sheets>'
            f'</workbook>'
        )
        with self.assertRaises(ValueError):
            import_data.parse_table(
                _build_xlsx_bytes(valid_sheet, workbook_xml=wb_no_rid, rels_xml=rels_other),
                "no_rid.xlsx",
            )

        # 4. rels target points to missing sheet2.xml while sheet1.xml exists -> must raise ValueError
        rels_missing_target = (
            f'<Relationships xmlns="{rel_ns}">'
            f'<Relationship Id="rId1" Target="worksheets/sheet2.xml"/>'
            f'</Relationships>'
        )
        with self.assertRaises(ValueError):
            import_data.parse_table(
                _build_xlsx_bytes(valid_sheet, workbook_xml=wb_rid1, rels_xml=rels_missing_target),
                "missing_target.xlsx",
            )

        # 5. Valid rel pointing first sheet to sheet2.xml (even when sheet1.xml also exists) reads sheet2.xml
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("xl/workbook.xml", wb_rid1.encode("utf-8"))
            zf.writestr("xl/_rels/workbook.xml.rels", rels_missing_target.encode("utf-8"))
            zf.writestr("xl/worksheets/sheet1.xml", valid_sheet.encode("utf-8"))
            zf.writestr("xl/worksheets/sheet2.xml", sheet2.encode("utf-8"))
        rows = import_data.parse_table(buf.getvalue(), "sheet2_first.xlsx")
        self.assertEqual(rows, [{"code": "SHEET2-DATA", "_row_no": 2}])

    def test_parse_table_xlsx_cell_ref_validation_and_duplicate_coords(self) -> None:
        ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"

        # 1. Duplicate coordinate in data row (two A2 cells)
        dup_data_sheet = (
            f'<worksheet xmlns="{ns}"><sheetData>'
            f'<row r="1"><c r="A1" t="inlineStr"><is><t>code</t></is></c></row>'
            f'<row r="2">'
            f'<c r="A2" t="inlineStr"><is><t>FIRST</t></is></c>'
            f'<c r="A2" t="inlineStr"><is><t>SECOND</t></is></c>'
            f'</row>'
            f'</sheetData></worksheet>'
        )
        with self.assertRaises(ValueError):
            import_data.parse_table(_build_xlsx_bytes(dup_data_sheet), "dup_data.xlsx")

        # 2. Duplicate coordinate in header row (two A1 cells)
        dup_header_sheet = (
            f'<worksheet xmlns="{ns}"><sheetData>'
            f'<row r="1">'
            f'<c r="A1" t="inlineStr"><is><t>code</t></is></c>'
            f'<c r="A1" t="inlineStr"><is><t>name</t></is></c>'
            f'</row>'
            f'<row r="2"><c r="A2" t="inlineStr"><is><t>X</t></is></c></row>'
            f'</sheetData></worksheet>'
        )
        with self.assertRaises(ValueError):
            import_data.parse_table(_build_xlsx_bytes(dup_header_sheet), "dup_hdr.xlsx")

        # 3. Cell coordinate row number does not match current row (A3 inside row 2)
        mismatch_data_sheet = (
            f'<worksheet xmlns="{ns}"><sheetData>'
            f'<row r="1"><c r="A1" t="inlineStr"><is><t>code</t></is></c></row>'
            f'<row r="2"><c r="A3" t="inlineStr"><is><t>BAD</t></is></c></row>'
            f'</sheetData></worksheet>'
        )
        with self.assertRaises(ValueError):
            import_data.parse_table(_build_xlsx_bytes(mismatch_data_sheet), "row_mismatch.xlsx")

        # 4. Header cell coordinate row number mismatch (A2 inside row 1)
        mismatch_header_sheet = (
            f'<worksheet xmlns="{ns}"><sheetData>'
            f'<row r="1"><c r="A2" t="inlineStr"><is><t>code</t></is></c></row>'
            f'</sheetData></worksheet>'
        )
        with self.assertRaises(ValueError):
            import_data.parse_table(_build_xlsx_bytes(mismatch_header_sheet), "hdr_mismatch.xlsx")

        # 5. Malformed cell references (A2X, A0, A)
        for bad_ref in ("A2X", "A0", "A"):
            bad_ref_sheet = (
                f'<worksheet xmlns="{ns}"><sheetData>'
                f'<row r="1"><c r="A1" t="inlineStr"><is><t>code</t></is></c></row>'
                f'<row r="2"><c r="{bad_ref}" t="inlineStr"><is><t>X</t></is></c></row>'
                f'</sheetData></worksheet>'
            )
            with self.subTest(bad_ref=bad_ref):
                with self.assertRaises(ValueError):
                    import_data.parse_table(_build_xlsx_bytes(bad_ref_sheet), "bad_ref.xlsx")

    def test_parse_table_xlsx_corrupt_crc_zip_raises_value_error(self) -> None:
        ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
        sheet_xml = (
            f'<worksheet xmlns="{ns}"><sheetData>'
            f'<row r="1"><c r="A1" t="inlineStr"><is><t>code</t></is></c></row>'
            f'<row r="2"><c r="A2" t="inlineStr"><is><t>OK-1</t></is></c></row>'
            f'</sheetData></worksheet>'
        )
        # Build uncompressed (STORED) zip so flipping a payload byte guarantees a clean CRC-32 mismatch
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
            zf.writestr("xl/worksheets/sheet1.xml", sheet_xml.encode("utf-8"))
        raw = bytearray(buf.getvalue())
        marker = b"OK-1"
        pos = raw.index(marker)
        raw[pos] ^= 0x01  # Corrupt payload byte without updating ZIP CRC-32
        corrupted = bytes(raw)

        # Confirm standard zipfile raises BadZipFile on read
        with zipfile.ZipFile(io.BytesIO(corrupted), "r") as zf:
            with self.assertRaises(zipfile.BadZipFile):
                zf.read("xl/worksheets/sheet1.xml")

        # parse_table normalizes it to ValueError
        with self.assertRaises(ValueError):
            import_data.parse_table(corrupted, "bad_crc.xlsx")

    def test_validate_and_apply_numeric_overflow_and_row_isolation(self) -> None:
        item = mdm.create_item(self.conn, "IT-NUM", "数值测试件", unit="pcs", kind="raw", actor="setup")
        wh = mdm.create_warehouse(self.conn, "WH-NUM", "数值仓", actor="setup")

        # 1. items: safety_stock overflow (> 2**63-1), non-integer, scientific overflow -> row errors;
        #    max valid SQLite int (2**63-1) and normal row succeed in apply_import
        max_int = (1 << 63) - 1
        item_rows = [
            {"code": "IT-MAX-OK", "name": "边界正常", "unit": "pcs", "kind": "raw", "safety_stock": str(max_int)},
            {"code": "IT-OVERFLOW", "name": "整数越界", "unit": "pcs", "kind": "raw", "safety_stock": str(max_int + 1)},
            {"code": "IT-FLOAT-SS", "name": "小数安全库存", "unit": "pcs", "kind": "raw", "safety_stock": "10.5"},
            {"code": "IT-SCI-OVER", "name": "科学计数越界", "unit": "pcs", "kind": "raw", "safety_stock": "1e30"},
            {"code": "IT-NORM-OK", "name": "普通正常", "unit": "pcs", "kind": "semi", "safety_stock": "12"},
        ]
        errs = import_data.validate_rows(self.conn, "items", item_rows)
        self.assertEqual([e["row"] for e in errs], [3, 4, 5])

        res = import_data.apply_import(self.conn, "items", item_rows, actor="admin01")
        self.assertEqual(res["created"], 2)
        self.assertEqual([e["row"] for e in res["errors"]], [3, 4, 5])
        self.assertEqual(mdm.get_item_by_code(self.conn, "IT-MAX-OK")["safety_stock"], max_int)
        self.assertEqual(mdm.get_item_by_code(self.conn, "IT-NORM-OK")["safety_stock"], 12)
        self.assertIsNone(mdm.get_item_by_code(self.conn, "IT-OVERFLOW"))

        # 2. opening_stock: qty = 1e30 (quantize InvalidOperation) and float-roundtrip overflow -> row errors;
        #    valid rows still import
        stock_rows = [
            {"item_code": "IT-NUM", "warehouse_code": "WH-NUM", "qty": "1e30", "lot_no": ""},
            {"item_code": "IT-NUM", "warehouse_code": "WH-NUM", "qty": "12.5", "lot_no": "L-OK"},
            {"item_code": "IT-NUM", "warehouse_code": "WH-NUM", "qty": "99999999999999999999999999.99", "lot_no": ""},
            {"item_code": "IT-NUM", "warehouse_code": "WH-NUM", "qty": "7.5", "lot_no": ""},
        ]
        s_errs = import_data.validate_rows(self.conn, "opening_stock", stock_rows)
        self.assertEqual([e["row"] for e in s_errs], [2, 4])
        self.assertIn("qty", s_errs[0]["reason"])

        s_res = import_data.apply_import(self.conn, "opening_stock", stock_rows, actor="admin01")
        self.assertEqual(s_res["created"], 2)
        self.assertEqual([e["row"] for e in s_res["errors"]], [2, 4])
        self.assertEqual(stock.balance(self.conn, item["id"], wh["id"]), 20.0)

        # 3. Single-row runtime write failure inside apply_import does NOT roll back sibling valid rows
        orig_create_item = mdm.create_item

        def flaky_create_item(conn, *args, **kwargs):
            if kwargs.get("code") == "IT-BOOM":
                raise OverflowError("simulated single-row overflow")
            return orig_create_item(conn, *args, **kwargs)

        iso_rows = [
            {"code": "IT-ISO-1", "name": "首行", "unit": "pcs", "kind": "raw", "_row_no": 2},
            {"code": "IT-BOOM", "name": "异常行", "unit": "pcs", "kind": "raw", "_row_no": 5},
            {"code": "IT-ISO-2", "name": "末行", "unit": "pcs", "kind": "raw", "_row_no": 8},
        ]
        with patch.object(mdm, "create_item", side_effect=flaky_create_item):
            iso_res = import_data.apply_import(self.conn, "items", iso_rows, actor="admin01")
        self.assertEqual(iso_res["created"], 2)
        self.assertEqual(len(iso_res["errors"]), 1)
        self.assertEqual(iso_res["errors"][0]["row"], 5)
        self.assertIsNotNone(mdm.get_item_by_code(self.conn, "IT-ISO-1"))
        self.assertIsNone(mdm.get_item_by_code(self.conn, "IT-BOOM"))
        self.assertIsNotNone(mdm.get_item_by_code(self.conn, "IT-ISO-2"))

    def test_row_no_preserved_after_blank_rows_and_not_persisted(self) -> None:
        # 1. CSV: row 1 header, row 2 valid, row 3 & 4 blank, row 5 invalid -> must report row 5
        csv_bytes = (
            "code,name,unit,kind\r\n"
            "IT-CSV-OK,合法行,个,raw\r\n"
            ",,,\r\n"
            "\r\n"
            "IT-CSV-BAD,错误类型行,个,bad_kind\r\n"
        ).encode("utf-8")
        csv_rows = import_data.parse_table(csv_bytes, "items.csv")
        self.assertEqual([r["_row_no"] for r in csv_rows], [2, 5])

        csv_val_errs = import_data.validate_rows(self.conn, "items", csv_rows)
        self.assertEqual([e["row"] for e in csv_val_errs], [5])
        csv_res = import_data.apply_import(self.conn, "items", csv_rows, actor="admin01")
        self.assertEqual(csv_res["created"], 1)
        self.assertEqual([e["row"] for e in csv_res["errors"]], [5])
        for err in csv_res["errors"]:
            self.assertEqual(set(err.keys()), {"row", "reason"})

        # 2. XLSX: row 1 header, row 2 valid, row 3 blank, row 4 omitted, row 5 invalid -> must report row 5
        ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
        xlsx_sheet = (
            f'<worksheet xmlns="{ns}"><sheetData>'
            f'<row r="1">'
            f'<c r="A1" t="inlineStr"><is><t>code</t></is></c>'
            f'<c r="B1" t="inlineStr"><is><t>name</t></is></c>'
            f'<c r="C1" t="inlineStr"><is><t>unit</t></is></c>'
            f'<c r="D1" t="inlineStr"><is><t>kind</t></is></c>'
            f'</row>'
            f'<row r="2">'
            f'<c r="A2" t="inlineStr"><is><t>IT-XLSX-OK</t></is></c>'
            f'<c r="B2" t="inlineStr"><is><t>合法XLSX</t></is></c>'
            f'<c r="C2" t="inlineStr"><is><t>件</t></is></c>'
            f'<c r="D2" t="inlineStr"><is><t>semi</t></is></c>'
            f'</row>'
            f'<row r="3"><c r="A3" t="inlineStr"><is><t>   </t></is></c></row>'
            f'<row r="5">'
            f'<c r="A5" t="inlineStr"><is><t>IT-XLSX-BAD</t></is></c>'
            f'<c r="B5" t="inlineStr"><is><t>错误XLSX</t></is></c>'
            f'<c r="C5" t="inlineStr"><is><t>件</t></is></c>'
            f'<c r="D5" t="inlineStr"><is><t>wrong</t></is></c>'
            f'</row>'
            f'</sheetData></worksheet>'
        )
        xlsx_rows = import_data.parse_table(_build_xlsx_bytes(xlsx_sheet), "items.xlsx")
        self.assertEqual([r["_row_no"] for r in xlsx_rows], [2, 5])
        xlsx_val_errs = import_data.validate_rows(self.conn, "items", xlsx_rows)
        self.assertEqual([e["row"] for e in xlsx_val_errs], [5])
        xlsx_res = import_data.apply_import(self.conn, "items", xlsx_rows, actor="admin01")
        self.assertEqual(xlsx_res["created"], 1)
        self.assertEqual([e["row"] for e in xlsx_res["errors"]], [5])

        # Verify _row_no never leaked into DB or audit_logs
        for row in self.conn.execute("SELECT before_json, after_json FROM audit_logs").fetchall():
            self.assertNotIn("_row_no", row["before_json"] or "")
            self.assertNotIn("_row_no", row["after_json"] or "")
        self.assertNotIn("_row_no", mdm.get_item_by_code(self.conn, "IT-CSV-OK"))
        self.assertNotIn("_row_no", mdm.get_item_by_code(self.conn, "IT-XLSX-OK"))

    def test_sample_test_prefix_rows_blocked_for_items_and_partners(self) -> None:
        item_rows = [
            {"code": "TEST-I-1", "name": "示例原料", "unit": "件", "kind": "raw", "safety_stock": "0"},
            {"code": "IT-REAL-1", "name": "正式原料", "unit": "件", "kind": "raw", "safety_stock": "5"},
        ]
        item_errs = import_data.validate_rows(self.conn, "items", item_rows)
        self.assertEqual([e["row"] for e in item_errs], [2])
        self.assertIn("示例行不导入", item_errs[0]["reason"])

        item_res = import_data.apply_import(self.conn, "items", item_rows, actor="admin01")
        self.assertEqual(item_res["created"], 1)
        self.assertEqual([e["row"] for e in item_res["errors"]], [2])
        self.assertIn("示例行不导入", item_res["errors"][0]["reason"])
        self.assertIsNone(mdm.get_item_by_code(self.conn, "TEST-I-1"))
        self.assertIsNotNone(mdm.get_item_by_code(self.conn, "IT-REAL-1"))

        partner_rows = [
            {"code": "TEST-P-1", "name": "示例客户", "kind": "customer", "contact": "", "phone": ""},
            {"code": "PT-REAL-1", "name": "正式客户", "kind": "customer", "contact": "王总", "phone": "000-0000-0002"},
        ]
        partner_errs = import_data.validate_rows(self.conn, "partners", partner_rows)
        self.assertEqual([e["row"] for e in partner_errs], [2])
        self.assertIn("示例行不导入", partner_errs[0]["reason"])

        partner_res = import_data.apply_import(self.conn, "partners", partner_rows, actor="admin01")
        self.assertEqual(partner_res["created"], 1)
        self.assertEqual([e["row"] for e in partner_res["errors"]], [2])
        self.assertIn("示例行不导入", partner_res["errors"][0]["reason"])
        partner_codes = {p["code"] for p in mdm.list_partners(self.conn)}
        self.assertNotIn("TEST-P-1", partner_codes)
        self.assertIn("PT-REAL-1", partner_codes)


class TestRoutingAndWorkOrderOperations(BaseDataTest):
    def test_drawing_version_crud_and_legacy_v03_migration(self) -> None:
        # Default drawing_version is ""
        it_default = mdm.create_item(
            self.conn, "DW-01", "默认图版件", kind="finished", drawing_no="DWG-100", actor="admin"
        )
        self.assertEqual(it_default["drawing_no"], "DWG-100")
        self.assertEqual(it_default["drawing_version"], "")

        # Explicit drawing_version on create and update
        it_ver = mdm.create_item(
            self.conn,
            "DW-02",
            "带版号件",
            kind="finished",
            drawing_no="DWG-200",
            drawing_version=" Rev.A ",
            actor="admin",
        )
        self.assertEqual(it_ver["drawing_version"], "Rev.A")

        updated = mdm.update_item(self.conn, it_ver["id"], actor="admin", drawing_version="Rev.B")
        self.assertEqual(updated["drawing_version"], "Rev.B")
        self.assertEqual(mdm.get_item(self.conn, it_ver["id"])["drawing_version"], "Rev.B")

        # Legacy v0.3 database without drawing_version or work_orders snapshot columns migrates cleanly
        legacy = db.connect(":memory:")
        try:
            legacy.executescript(
                """
                CREATE TABLE items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    code TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
                    spec TEXT NOT NULL DEFAULT '', material TEXT NOT NULL DEFAULT '',
                    unit TEXT NOT NULL DEFAULT 'pcs', kind TEXT NOT NULL,
                    drawing_no TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'active',
                    safety_stock INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, deleted_at TEXT
                );
                CREATE TABLE prod_plans (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    no TEXT NOT NULL UNIQUE, sales_order_id INTEGER,
                    item_id INTEGER NOT NULL, qty REAL NOT NULL,
                    start_date TEXT NOT NULL DEFAULT '', due_date TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'draft',
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, deleted_at TEXT
                );
                CREATE TABLE work_orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    no TEXT NOT NULL UNIQUE, plan_id INTEGER,
                    item_id INTEGER NOT NULL, qty REAL NOT NULL,
                    done_qty REAL NOT NULL DEFAULT 0.0, assignee TEXT,
                    status TEXT NOT NULL DEFAULT 'draft',
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, deleted_at TEXT
                );
                INSERT INTO items (code, name, kind, drawing_no, created_at, updated_at)
                VALUES ('LEG-FG', '老成品', 'finished', 'DWG-OLD', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
                INSERT INTO work_orders (no, item_id, qty, done_qty, status, created_at, updated_at)
                VALUES ('WO20260101001', 1, 5.0, 0.0, 'draft', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
                """
            )
            legacy.commit()
            db.init_db(legacy)

            old_item = mdm.get_item_by_code(legacy, "LEG-FG")
            self.assertEqual(old_item["drawing_version"], "")
            old_wo = mes.get_work_order(legacy, 1)
            self.assertEqual(old_wo["drawing_no_snapshot"], "")
            self.assertEqual(old_wo["drawing_version_snapshot"], "")
            self.assertEqual(old_wo["routing_version"], "")
            self.assertEqual(old_wo["ops_total"], 0)
            self.assertEqual(old_wo["ops_done"], 0)
            self.assertFalse(db.ensure_column(legacy, "items", "drawing_version", "TEXT NOT NULL DEFAULT ''"))
            self.assertFalse(
                db.ensure_column(legacy, "work_orders", "drawing_no_snapshot", "TEXT NOT NULL DEFAULT ''")
            )
            self.assertFalse(
                db.ensure_column(legacy, "work_orders", "drawing_version_snapshot", "TEXT NOT NULL DEFAULT ''")
            )
            self.assertFalse(
                db.ensure_column(legacy, "work_orders", "routing_version", "TEXT NOT NULL DEFAULT ''")
            )
        finally:
            legacy.close()

    def test_routing_crud_validation_and_soft_delete(self) -> None:
        item = mdm.create_item(self.conn, "RT-FG", "阀体", kind="finished", actor="admin")
        sup = mdm.create_partner(self.conn, "supplier", "SUP-HT", "热处理厂", actor="admin")
        cus = mdm.create_partner(self.conn, "customer", "CUS-01", "普通客户", actor="admin")
        both = mdm.create_partner(self.conn, "both", "BOTH-01", "双向单位", actor="admin")

        self.assertIsNone(routing.get_routing(self.conn, item["id"]))
        self.assertEqual(routing.list_steps(self.conn, item["id"]), [])

        # Reject blank version or unknown item
        with self.assertRaises(ValueError):
            routing.upsert_routing(self.conn, item["id"], "   ", actor="prod")
        with self.assertRaises(ValueError):
            routing.upsert_routing(self.conn, 999999, "R1", actor="prod")

        # Create then update single active routing for item
        r1 = routing.upsert_routing(self.conn, item["id"], "R1", actor="prod")
        self.assertEqual(r1["version"], "R1")
        self.assertEqual(r1["steps"], [])
        r2 = routing.upsert_routing(self.conn, item["id"], "R2", actor="prod")
        self.assertEqual(r2["id"], r1["id"])
        self.assertEqual(r2["version"], "R2")

        # Invalid step_type, missing supplier on outsource, non-supplier partner, supplier on internal, bad std_minutes
        with self.assertRaises(ValueError):
            routing.add_step(self.conn, item["id"], "非法工序", "unknown", None, 10, actor="prod")
        with self.assertRaises(ValueError):
            routing.add_step(self.conn, item["id"], "委外热处理", "outsource", None, 60, actor="prod")
        with self.assertRaises(ValueError):
            routing.add_step(self.conn, item["id"], "委外热处理", "outsource", 999999, 60, actor="prod")
        with self.assertRaises(ValueError):
            routing.add_step(self.conn, item["id"], "委外热处理", "outsource", cus["id"], 60, actor="prod")
        with self.assertRaises(ValueError):
            routing.add_step(self.conn, item["id"], "委外热处理", "outsource", both["id"], 60, actor="prod")
        with self.assertRaises(ValueError):
            routing.add_step(self.conn, item["id"], "自制精车", "internal", sup["id"], 30, actor="prod")
        with self.assertRaises(ValueError):
            routing.add_step(self.conn, item["id"], "负工时", "internal", None, -5, actor="prod")
        with self.assertRaises(ValueError):
            routing.add_step(self.conn, item["id"], "   ", "internal", None, 10, actor="prod")

        # Valid steps auto-increment seq = max + 1
        s1 = routing.add_step(self.conn, item["id"], "粗车", "internal", None, 25.5, actor="prod")
        s2 = routing.add_step(self.conn, item["id"], "热处理", "outsource", sup["id"], None, actor="prod")
        s3 = routing.add_step(self.conn, item["id"], "精磨", "internal", None, 15, actor="prod")
        self.assertEqual([s1["seq"], s2["seq"], s3["seq"]], [1, 2, 3])
        self.assertEqual(s1["std_minutes"], 25.5)
        self.assertIsNone(s2["std_minutes"])
        self.assertEqual(s2["supplier_id"], sup["id"])

        full = routing.get_routing(self.conn, item["id"])
        self.assertEqual(full["version"], "R2")
        self.assertEqual([s["name"] for s in full["steps"]], ["粗车", "热处理", "精磨"])
        self.assertEqual([s["seq"] for s in routing.list_steps(self.conn, item["id"])], [1, 2, 3])

        # Soft-delete middle step hides it and writes pre-delete audit snapshot
        removed = routing.remove_step(self.conn, s2["id"], actor="prod")
        self.assertIsNotNone(removed["deleted_at"])
        self.assertEqual([s["name"] for s in routing.list_steps(self.conn, item["id"])], ["粗车", "精磨"])
        del_logs = audit.list_logs(self.conn, entity="routing_step", entity_id=s2["id"], action="delete")
        self.assertEqual(len(del_logs), 1)
        self.assertEqual(del_logs[0]["before"]["name"], "热处理")
        self.assertIsNone(del_logs[0]["before"]["deleted_at"])

        # Adding another step takes max active seq + 1 = 4
        s4 = routing.add_step(self.conn, item["id"], "终检包装", "internal", None, 10, actor="prod")
        self.assertEqual(s4["seq"], 4)

        # Removing already-deleted step fails
        with self.assertRaises(ValueError):
            routing.remove_step(self.conn, s2["id"], actor="prod")

    def test_work_order_snapshot_immutability(self) -> None:
        sup = mdm.create_partner(self.conn, "supplier", "SUP-SN", "电镀厂", actor="admin")
        item = mdm.create_item(
            self.conn,
            "SN-FG",
            "主轴",
            kind="finished",
            drawing_no="DWG-AX-01",
            drawing_version="V1.0",
            actor="admin",
        )
        routing.upsert_routing(self.conn, item["id"], "RT-V1", actor="prod")
        s1 = routing.add_step(self.conn, item["id"], "下料", "internal", None, 10, actor="prod")
        s2 = routing.add_step(self.conn, item["id"], "电镀", "outsource", sup["id"], 60, actor="prod")

        wo1 = mes.create_work_order(self.conn, item["id"], qty=20.0, actor="planner")
        self.assertEqual(wo1["drawing_no_snapshot"], "DWG-AX-01")
        self.assertEqual(wo1["drawing_version_snapshot"], "V1.0")
        self.assertEqual(wo1["routing_version"], "RT-V1")

        # Mutate item drawing_no/drawing_version and routing version/steps AFTER wo1 creation
        mdm.update_item(
            self.conn,
            item["id"],
            actor="admin",
            drawing_no="DWG-AX-02",
            drawing_version="V2.0",
        )
        routing.upsert_routing(self.conn, item["id"], "RT-V2", actor="prod")
        routing.remove_step(self.conn, s2["id"], actor="prod")
        routing.add_step(self.conn, item["id"], "激光打标", "internal", None, 5, actor="prod")

        # Existing wo1 snapshot and operations MUST remain completely unchanged
        wo1_detail = mes.get_work_order(self.conn, wo1["id"])
        self.assertEqual(wo1_detail["drawing_no_snapshot"], "DWG-AX-01")
        self.assertEqual(wo1_detail["drawing_version_snapshot"], "V1.0")
        self.assertEqual(wo1_detail["routing_version"], "RT-V1")
        self.assertEqual(wo1_detail["ops_total"], 2)
        self.assertEqual(wo1_detail["ops_done"], 0)
        self.assertEqual(
            [(op["seq"], op["name"], op["step_type"], op["supplier_id"], op["plan_qty"]) for op in wo1_detail["operations"]],
            [
                (s1["seq"], "下料", "internal", None, 20.0),
                (s2["seq"], "电镀", "outsource", sup["id"], 20.0),
            ],
        )

        # Newly created wo2 captures the updated drawing and routing
        wo2 = mes.create_work_order(self.conn, item["id"], qty=10.0, actor="planner")
        wo2_detail = mes.get_work_order(self.conn, wo2["id"])
        self.assertEqual(wo2_detail["drawing_no_snapshot"], "DWG-AX-02")
        self.assertEqual(wo2_detail["drawing_version_snapshot"], "V2.0")
        self.assertEqual(wo2_detail["routing_version"], "RT-V2")
        self.assertEqual(
            [(op["name"], op["step_type"]) for op in wo2_detail["operations"]],
            [("下料", "internal"), ("激光打标", "internal")],
        )

    def test_operation_sequential_limits_over_report_and_auto_complete(self) -> None:
        item = mdm.create_item(
            self.conn,
            "OP-FG",
            "法兰盘",
            kind="finished",
            drawing_no="DWG-FL-9",
            drawing_version="A2",
            actor="admin",
        )
        routing.upsert_routing(self.conn, item["id"], "R-FL-1", actor="prod")
        routing.add_step(self.conn, item["id"], "下料", "internal", None, 10, actor="prod")
        routing.add_step(self.conn, item["id"], "钻孔", "internal", None, 20, actor="prod")
        routing.add_step(self.conn, item["id"], "检验入库", "internal", None, 15, actor="prod")

        wo = mes.create_work_order(self.conn, item["id"], qty=10.0, actor="planner")
        ops = mes.list_operations(self.conn, wo["id"])
        self.assertEqual(len(ops), 3)
        op1, op2, op3 = ops

        # Cannot report while draft or released
        with self.assertRaises(ValueError):
            mes.report_operation(self.conn, wo["id"], op1["id"], 1.0, actor="op1")
        mes.release_work_order(self.conn, wo["id"], assignee="张工", actor="planner")
        with self.assertRaises(ValueError):
            mes.report_operation(self.conn, wo["id"], op1["id"], 1.0, actor="op1")
        mes.transition(self.conn, wo["id"], "in_progress", actor="op1")

        # Legacy work-order-level report() is blocked when operations exist
        with self.assertRaises(ValueError):
            mes.report(self.conn, wo["id"], qty=1.0, hours=0.5, actor="op1")

        # Zero / negative qty rejected
        with self.assertRaises(ValueError):
            mes.report_operation(self.conn, wo["id"], op1["id"], 0, actor="op1")
        with self.assertRaises(ValueError):
            mes.report_operation(self.conn, wo["id"], op1["id"], -2, actor="op1")

        # Sequential constraint: op2 cannot report before op1 has done_qty
        with self.assertRaises(ValueError):
            mes.report_operation(self.conn, wo["id"], op2["id"], 1.0, actor="op2")

        # Op1 first partial report 6.0 -> in_progress + started_at set, finished_at None
        u1 = mes.report_operation(self.conn, wo["id"], op1["id"], 6.0, actor="op1")
        self.assertEqual(u1["done_qty"], 6.0)
        self.assertEqual(u1["status"], "in_progress")
        self.assertIsNotNone(u1["started_at"])
        self.assertIsNone(u1["finished_at"])

        # Op1 over-report above wo.qty (6 + 4.01 > 10) rejected
        with self.assertRaises(ValueError):
            mes.report_operation(self.conn, wo["id"], op1["id"], 4.01, actor="op1")

        # Op2 cannot exceed op1.done_qty (6.0)
        with self.assertRaises(ValueError):
            mes.report_operation(self.conn, wo["id"], op2["id"], 6.5, actor="op2")
        u2 = mes.report_operation(self.conn, wo["id"], op2["id"], 4.0, actor="op2")
        self.assertEqual(u2["done_qty"], 4.0)
        self.assertEqual(u2["status"], "in_progress")

        # WO done_qty still 0 because last op (op3) has not reported
        self.assertEqual(mes.get_work_order(self.conn, wo["id"])["done_qty"], 0.0)

        # Op3 reports 4.0 -> WO done_qty becomes 4.0, still in_progress
        mes.report_operation(self.conn, wo["id"], op3["id"], 4.0, actor="op3")
        wo_mid = mes.get_work_order(self.conn, wo["id"])
        self.assertEqual(wo_mid["done_qty"], 4.0)
        self.assertEqual(wo_mid["status"], "in_progress")
        self.assertEqual(wo_mid["ops_total"], 3)
        self.assertEqual(wo_mid["ops_done"], 0)

        # Direct transition to completed before done==qty still blocked
        with self.assertRaises(ValueError):
            mes.transition(self.conn, wo["id"], "completed", actor="op3")

        # Finish op1 (+4 -> 10, done) and op2 (+6 -> 10, done)
        u1_done = mes.report_operation(self.conn, wo["id"], op1["id"], 4.0, actor="op1")
        self.assertEqual(u1_done["status"], "done")
        self.assertIsNotNone(u1_done["finished_at"])
        u2_done = mes.report_operation(self.conn, wo["id"], op2["id"], 6.0, actor="op2")
        self.assertEqual(u2_done["status"], "done")
        self.assertIsNotNone(u2_done["finished_at"])

        listed_mid = next(x for x in mes.list_work_orders(self.conn) if x["id"] == wo["id"])
        self.assertEqual(listed_mid["ops_total"], 3)
        self.assertEqual(listed_mid["ops_done"], 2)
        self.assertEqual(listed_mid["drawing_no_snapshot"], "DWG-FL-9")
        self.assertEqual(listed_mid["drawing_version_snapshot"], "A2")
        self.assertEqual(listed_mid["routing_version"], "R-FL-1")

        # Atomicity check: failure during completion notice rolls back both op3 and WO
        with patch.object(inbox, "send", side_effect=RuntimeError("inbox failure")):
            with self.assertRaises(RuntimeError):
                mes.report_operation(self.conn, wo["id"], op3["id"], 6.0, actor="op3")
        wo_after_fail = mes.get_work_order(self.conn, wo["id"])
        self.assertEqual(wo_after_fail["status"], "in_progress")
        self.assertEqual(wo_after_fail["done_qty"], 4.0)
        self.assertEqual(wo_after_fail["ops_done"], 2)

        # Finish op3 (+6 -> 10) -> op3 done AND WO auto-completes via transition() with planner notices
        u3_done = mes.report_operation(self.conn, wo["id"], op3["id"], 6.0, actor="op3")
        self.assertEqual(u3_done["done_qty"], 10.0)
        self.assertEqual(u3_done["status"], "done")
        self.assertIsNotNone(u3_done["finished_at"])

        wo_done = mes.get_work_order(self.conn, wo["id"])
        self.assertEqual(wo_done["done_qty"], 10.0)
        self.assertEqual(wo_done["status"], "completed")
        self.assertEqual(wo_done["ops_total"], 3)
        self.assertEqual(wo_done["ops_done"], 3)
        self.assertTrue(any(
            t["ref_type"] == "work_order" and t["ref_id"] == wo["id"]
            for t in workflow.list_todos(self.conn, role="production", status="open")
        ))
        self.assertTrue(any(
            m["ref_type"] == "work_order" and m["ref_id"] == wo["id"]
            for m in inbox.list_messages(self.conn, role="production")
        ))

        # Further reporting rejected after completion
        with self.assertRaises(ValueError):
            mes.report_operation(self.conn, wo["id"], op3["id"], 1.0, actor="op3")

    def test_outsource_send_receive_cumulative_limits_and_final_op_completion(self) -> None:
        sup = mdm.create_partner(self.conn, "supplier", "SUP-OS", "表面处理外协", actor="admin")
        item = mdm.create_item(self.conn, "OS-FG", "箱体", kind="finished", actor="admin")
        routing.upsert_routing(self.conn, item["id"], "R-OS-1", actor="prod")
        routing.add_step(self.conn, item["id"], "机加工", "internal", None, 30, actor="prod")
        routing.add_step(self.conn, item["id"], "发黑外协", "outsource", sup["id"], 120, actor="prod")
        routing.add_step(self.conn, item["id"], "总装", "internal", None, 20, actor="prod")

        wo = mes.create_work_order(self.conn, item["id"], qty=10.0, actor="planner")
        mes.release_work_order(self.conn, wo["id"], actor="planner")
        mes.transition(self.conn, wo["id"], "in_progress", actor="op")
        op1, op2, op3 = mes.list_operations(self.conn, wo["id"])

        # Cross-type calls blocked
        with self.assertRaises(ValueError):
            mes.report_operation(self.conn, wo["id"], op2["id"], 1.0, actor="op")
        with self.assertRaises(ValueError):
            mes.send_outsource(self.conn, wo["id"], op1["id"], 1.0, actor="op")
        with self.assertRaises(ValueError):
            mes.receive_outsource(self.conn, wo["id"], op1["id"], 1.0, actor="op")

        # Cannot send before upstream op1 produces anything
        with self.assertRaises(ValueError):
            mes.send_outsource(self.conn, wo["id"], op2["id"], 1.0, actor="op")

        # Op1 produces 6.0 -> op2 can send up to 6.0 in batches
        mes.report_operation(self.conn, wo["id"], op1["id"], 6.0, actor="op")
        s1 = mes.send_outsource(self.conn, wo["id"], op2["id"], 4.0, actor="op")
        self.assertEqual(s1["out_qty"], 4.0)
        self.assertEqual(s1["returned_qty"], 0.0)
        self.assertEqual(s1["status"], "in_progress")
        self.assertIsNotNone(s1["started_at"])
        self.assertIsNotNone(s1["out_at"])

        # Over-send rejected (4 + 2.5 > 6)
        with self.assertRaises(ValueError):
            mes.send_outsource(self.conn, wo["id"], op2["id"], 2.5, actor="op")
        s2 = mes.send_outsource(self.conn, wo["id"], op2["id"], 2.0, actor="op")
        self.assertEqual(s2["out_qty"], 6.0)

        # Over-receive rejected (cannot exceed out_qty - returned_qty = 6)
        with self.assertRaises(ValueError):
            mes.receive_outsource(self.conn, wo["id"], op2["id"], 6.5, actor="op")

        # Partial receive 4.0 -> op2 done_qty=4.0, out_pending=2.0, still in_progress
        r1 = mes.receive_outsource(self.conn, wo["id"], op2["id"], 4.0, actor="op")
        self.assertEqual(r1["returned_qty"], 4.0)
        self.assertEqual(r1["done_qty"], 4.0)
        self.assertEqual(r1["status"], "in_progress")
        self.assertIsNotNone(r1["returned_at"])
        self.assertIsNone(r1["finished_at"])

        # Op3 can now report up to 4.0 (not 4.5)
        with self.assertRaises(ValueError):
            mes.report_operation(self.conn, wo["id"], op3["id"], 4.5, actor="op")
        mes.report_operation(self.conn, wo["id"], op3["id"], 4.0, actor="op")

        # Finish op1 (+4), send remaining 4, receive remaining 6 -> op2 becomes done
        mes.report_operation(self.conn, wo["id"], op1["id"], 4.0, actor="op")
        mes.send_outsource(self.conn, wo["id"], op2["id"], 4.0, actor="op")
        r2 = mes.receive_outsource(self.conn, wo["id"], op2["id"], 6.0, actor="op")
        self.assertEqual(r2["out_qty"], 10.0)
        self.assertEqual(r2["returned_qty"], 10.0)
        self.assertEqual(r2["done_qty"], 10.0)
        self.assertEqual(r2["status"], "done")
        self.assertIsNotNone(r2["finished_at"])

        # Finish op3 (+6) -> completes WO
        mes.report_operation(self.conn, wo["id"], op3["id"], 6.0, actor="op")
        self.assertEqual(mes.get_work_order(self.conn, wo["id"])["status"], "completed")

        # Single-op outsource route: first op uses wo.qty as send cap, and full receive completes WO
        item_single = mdm.create_item(self.conn, "OS-SOLE", "纯外协件", kind="finished", actor="admin")
        routing.upsert_routing(self.conn, item_single["id"], "R-SOLE", actor="prod")
        routing.add_step(self.conn, item_single["id"], "整件外协", "outsource", sup["id"], 45, actor="prod")
        wo_s = mes.create_work_order(self.conn, item_single["id"], qty=5.0, actor="planner")
        mes.release_work_order(self.conn, wo_s["id"], actor="planner")
        mes.transition(self.conn, wo_s["id"], "in_progress", actor="op")
        sole_op = mes.list_operations(self.conn, wo_s["id"])[0]

        with self.assertRaises(ValueError):
            mes.send_outsource(self.conn, wo_s["id"], sole_op["id"], 5.5, actor="op")
        mes.send_outsource(self.conn, wo_s["id"], sole_op["id"], 5.0, actor="op")
        mes.receive_outsource(self.conn, wo_s["id"], sole_op["id"], 2.0, actor="op")
        self.assertEqual(mes.get_work_order(self.conn, wo_s["id"])["done_qty"], 2.0)
        self.assertEqual(mes.get_work_order(self.conn, wo_s["id"])["status"], "in_progress")
        mes.receive_outsource(self.conn, wo_s["id"], sole_op["id"], 3.0, actor="op")
        wo_s_final = mes.get_work_order(self.conn, wo_s["id"])
        self.assertEqual(wo_s_final["done_qty"], 5.0)
        self.assertEqual(wo_s_final["status"], "completed")
        self.assertEqual(wo_s_final["ops_done"], 1)

    def test_work_order_without_operations_legacy_report_and_tx_ownership(self) -> None:
        item = mdm.create_item(
            self.conn,
            "NO-OP-FG",
            "简易件",
            kind="finished",
            drawing_no="DWG-SIMPLE",
            drawing_version="V0",
            actor="admin",
        )
        wo = mes.create_work_order(self.conn, item["id"], qty=8.0, actor="planner")
        self.assertEqual(wo["drawing_no_snapshot"], "DWG-SIMPLE")
        self.assertEqual(wo["drawing_version_snapshot"], "V0")
        self.assertEqual(wo["routing_version"], "")

        mes.release_work_order(self.conn, wo["id"], actor="planner")
        mes.transition(self.conn, wo["id"], "in_progress", actor="op")
        r1 = mes.report(self.conn, wo["id"], qty=3.0, hours=1.0, actor="op")
        self.assertEqual(r1["done_qty"], 3.0)
        self.assertEqual(r1["status"], "in_progress")
        r2 = mes.report(self.conn, wo["id"], qty=5.0, hours=1.5, actor="op")
        self.assertEqual(r2["done_qty"], 8.0)
        self.assertEqual(r2["status"], "completed")

        detail = mes.get_work_order(self.conn, wo["id"])
        self.assertEqual(detail["ops_total"], 0)
        self.assertEqual(detail["ops_done"], 0)
        self.assertEqual(detail["operations"], [])

        # Caller-owned transaction rollback reverts routing + WO op writes cleanly
        self.conn.execute("BEGIN")
        routing.upsert_routing(self.conn, item["id"], "TMP-R", actor="prod")
        routing.add_step(self.conn, item["id"], "临时工序", "internal", None, 5, actor="prod")
        self.assertTrue(self.conn.in_transaction)
        self.conn.rollback()
        self.assertIsNone(routing.get_routing(self.conn, item["id"]))

    def test_soft_delete_wo_operations_blocked_and_operations_unchanged(self) -> None:
        item = mdm.create_item(self.conn, "SD-OP-FG", "工序封删件", kind="finished", actor="admin")
        routing.upsert_routing(self.conn, item["id"], "R-SD-1", actor="prod")
        routing.add_step(self.conn, item["id"], "粗加工", "internal", None, 15, actor="prod")
        routing.add_step(self.conn, item["id"], "精加工", "internal", None, 20, actor="prod")

        wo = mes.create_work_order(self.conn, item["id"], qty=5.0, actor="planner")
        ops_before = mes.list_operations(self.conn, wo["id"])
        self.assertEqual(len(ops_before), 2)

        for op in ops_before:
            with self.assertRaises(ValueError):
                db.soft_delete(self.conn, "wo_operations", op["id"], actor="admin")

        ops_after = mes.list_operations(self.conn, wo["id"])
        self.assertEqual(ops_after, ops_before)
        del_logs = audit.list_logs(self.conn, entity="wo_operations", action="delete")
        self.assertEqual(del_logs, [])

    def test_create_item_positional_actor_backward_compatibility(self) -> None:
        item = mdm.create_item(
            self.conn,
            "POS-LEGACY-01",
            "旧签名位置参数件",
            "DN50",
            "304",
            "pcs",
            "finished",
            "DWG-POS-1",
            "active",
            12,
            "legacy_actor",
        )
        self.assertEqual(item["code"], "POS-LEGACY-01")
        self.assertEqual(item["drawing_no"], "DWG-POS-1")
        self.assertEqual(item["safety_stock"], 12)
        self.assertEqual(item["drawing_version"], "")

        logs = audit.list_logs(self.conn, entity="item", entity_id=item["id"], action="create")
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["actor"], "legacy_actor")

        # Positional actor + keyword drawing_version also land in their own slots
        item2 = mdm.create_item(
            self.conn,
            "POS-LEGACY-02",
            "旧签名加图版件",
            "DN80",
            "316L",
            "pcs",
            "finished",
            "DWG-POS-2",
            "active",
            5,
            "legacy_actor_2",
            drawing_version="Rev.C",
        )
        self.assertEqual(item2["drawing_version"], "Rev.C")
        logs2 = audit.list_logs(self.conn, entity="item", entity_id=item2["id"], action="create")
        self.assertEqual(len(logs2), 1)
        self.assertEqual(logs2[0]["actor"], "legacy_actor_2")


class TestStockFreezeMaterialAndCaseGate(BaseDataTest):
    def test_freeze_limits_and_available_qty_semantics(self) -> None:
        wh = mdm.create_warehouse(self.conn, "W-FRZ", "隔离测试仓", actor="admin")
        item = mdm.create_item(self.conn, "RM-FRZ", "精密轴", kind="raw", actor="admin")

        # Stock two lots: LOT-A=10, LOT-B=10 (total=20)
        stock.post_move(self.conn, "in_purchase", item["id"], wh["id"], 10.0, actor="wh", lot_no="LOT-A")
        stock.post_move(self.conn, "in_purchase", item["id"], wh["id"], 10.0, actor="wh", lot_no="LOT-B")
        self.assertEqual(stock.balance(self.conn, item["id"], wh["id"]), 20.0)
        self.assertEqual(stock.available_qty(self.conn, item["id"], wh["id"]), 20.0)
        self.assertEqual(stock.available_qty(self.conn, item["id"], wh["id"], lot_no="LOT-A"), 10.0)

        # Zero / negative / over-available freeze rejected
        for bad_qty in (0, -2.0, 20.01):
            with self.assertRaises(ValueError):
                stock.freeze(self.conn, item["id"], wh["id"], bad_qty, actor="wh")
        with self.assertRaises(ValueError):
            stock.freeze(self.conn, item["id"], wh["id"], 10.5, lot_no="LOT-A", actor="wh")

        # Freeze 3 on LOT-A -> balance untouched, available reflects lot + warehouse
        f_lot = stock.freeze(
            self.conn, item["id"], wh["id"], 3.0, lot_no="LOT-A", actor="wh", note="抽检异常"
        )
        self.assertEqual(f_lot["status"], "frozen")
        self.assertEqual(f_lot["qty"], 3.0)
        self.assertEqual(f_lot["lot_no"], "LOT-A")
        self.assertEqual(f_lot["frozen_by"], "wh")
        self.assertEqual(stock.balance(self.conn, item["id"], wh["id"]), 20.0)
        self.assertEqual(stock.available_qty(self.conn, item["id"], wh["id"]), 17.0)
        self.assertEqual(stock.available_qty(self.conn, item["id"], wh["id"], lot_no="LOT-A"), 7.0)
        self.assertEqual(stock.available_qty(self.conn, item["id"], wh["id"], lot_no="LOT-B"), 10.0)

        # Stack whole-warehouse freeze (lot_no=None) of 12 -> total frozen=15, wh available=5
        # Whole-warehouse freeze occupies total pool first, capping both LOT-A and LOT-B to 5
        f_wh = stock.freeze(
            self.conn, item["id"], wh["id"], 12.0, lot_no=None, actor="qa", note="整仓待复检"
        )
        self.assertIsNone(f_wh["lot_no"])
        self.assertEqual(stock.balance(self.conn, item["id"], wh["id"]), 20.0)
        self.assertEqual(stock.frozen_qty(self.conn, item["id"], wh["id"]), 15.0)
        self.assertEqual(stock.available_qty(self.conn, item["id"], wh["id"]), 5.0)
        self.assertEqual(stock.available_qty(self.conn, item["id"], wh["id"], lot_no="LOT-A"), 5.0)
        self.assertEqual(stock.available_qty(self.conn, item["id"], wh["id"], lot_no="LOT-B"), 5.0)

        # Cannot freeze 6 on LOT-A even though LOT-A own unfrozen is 7 (wh pool only has 5)
        with self.assertRaises(ValueError):
            stock.freeze(self.conn, item["id"], wh["id"], 6.0, lot_no="LOT-A", actor="qa")

        # Freezing remaining 5 on LOT-A succeeds and brings all available to 0
        stock.freeze(self.conn, item["id"], wh["id"], 5.0, lot_no="LOT-A", actor="qa")
        self.assertEqual(stock.available_qty(self.conn, item["id"], wh["id"]), 0.0)
        self.assertEqual(stock.available_qty(self.conn, item["id"], wh["id"], lot_no="LOT-A"), 0.0)
        self.assertEqual(stock.available_qty(self.conn, item["id"], wh["id"], lot_no="LOT-B"), 0.0)

        # list_balances and lot_balances expose frozen_qty & available_qty without altering qty
        bals = stock.list_balances(self.conn, item_id=item["id"], warehouse_id=wh["id"])
        self.assertEqual(len(bals), 1)
        self.assertEqual(bals[0]["qty"], 20.0)
        self.assertEqual(bals[0]["frozen_qty"], 20.0)
        self.assertEqual(bals[0]["available_qty"], 0.0)

        lots = {r["lot_no"]: r for r in stock.lot_balances(self.conn, item_id=item["id"], warehouse_id=wh["id"])}
        self.assertEqual(lots["LOT-A"]["qty"], 10.0)
        self.assertEqual(lots["LOT-A"]["frozen_qty"], 8.0)
        self.assertEqual(lots["LOT-A"]["available_qty"], 0.0)
        self.assertEqual(lots["LOT-B"]["qty"], 10.0)
        self.assertEqual(lots["LOT-B"]["frozen_qty"], 0.0)
        self.assertEqual(lots["LOT-B"]["available_qty"], 0.0)

        # Direct soft_delete of stock_freezes is forbidden
        with self.assertRaises(ValueError):
            db.soft_delete(self.conn, "stock_freezes", f_lot["id"], actor="admin")

    def test_freeze_blocks_outbound_and_fifo_skips_frozen_lots(self) -> None:
        wh = mdm.create_warehouse(self.conn, "W-FIFO", "成品发运仓", actor="admin")
        cus = mdm.create_partner(self.conn, "customer", "C-FIFO", "大客户", actor="admin")
        fg = mdm.create_item(self.conn, "FG-FIFO", "阀体总成", kind="finished", actor="admin")

        # Unassigned=2, LOT-1(oldest)=5, LOT-2(middle)=6, LOT-3(newest)=4 -> total=17
        stock.post_move(self.conn, "in_prod", fg["id"], wh["id"], 2.0, actor="wh", lot_no=None)
        stock.post_move(self.conn, "in_prod", fg["id"], wh["id"], 5.0, actor="wh", lot_no="LOT-1")
        stock.post_move(self.conn, "in_prod", fg["id"], wh["id"], 6.0, actor="wh", lot_no="LOT-2")
        stock.post_move(self.conn, "in_prod", fg["id"], wh["id"], 4.0, actor="wh", lot_no="LOT-3")

        # Freeze all 5 of LOT-1, 2 of LOT-2, and 2 whole-warehouse -> total frozen=9, available=8
        stock.freeze(self.conn, fg["id"], wh["id"], 5.0, lot_no="LOT-1", actor="qa")
        stock.freeze(self.conn, fg["id"], wh["id"], 2.0, lot_no="LOT-2", actor="qa")
        stock.freeze(self.conn, fg["id"], wh["id"], 2.0, lot_no=None, actor="qa")

        # Direct post_move outbound respects freeze
        with self.assertRaises(ValueError):
            stock.post_move(self.conn, "out_ship", fg["id"], wh["id"], 1.0, actor="wh", lot_no="LOT-1")
        with self.assertRaises(ValueError):
            stock.post_move(self.conn, "out_prod", fg["id"], wh["id"], 4.5, actor="wh", lot_no="LOT-2")
        with self.assertRaises(ValueError):
            stock.post_move(self.conn, "out_ship", fg["id"], wh["id"], 8.5, actor="wh", lot_no=None)

        # Delivery FIFO exceeding available (9 > 8) is rejected atomically
        so_over = sales.create_order(self.conn, cus["id"], actor="sales")
        sales.add_line(self.conn, so_over["id"], fg["id"], qty=9.0, price_cents=1000, actor="sales")
        sales.transition(self.conn, so_over["id"], "confirmed", actor="sales")
        sales.transition(self.conn, so_over["id"], "planned", actor="planner")
        dn_over = sales.create_delivery(self.conn, so_over["id"], warehouse_id=wh["id"], actor="wh")
        sales.add_delivery_line(self.conn, dn_over["id"], fg["id"], qty=9.0, actor="wh")
        moves_before = len(stock.list_moves(self.conn, item_id=fg["id"]))
        with self.assertRaises(ValueError):
            sales.post_delivery(self.conn, dn_over["id"], actor="wh")
        self.assertEqual(len(stock.list_moves(self.conn, item_id=fg["id"])), moves_before)
        self.assertEqual(stock.balance(self.conn, fg["id"], wh["id"]), 17.0)

        # Delivery FIFO for exact available 8.0:
        # unassigned first (2.0), LOT-1 skipped (0 avail), LOT-2 takes 4.0, LOT-3 takes 2.0
        so_ok = sales.create_order(self.conn, cus["id"], actor="sales")
        sales.add_line(self.conn, so_ok["id"], fg["id"], qty=8.0, price_cents=1000, actor="sales")
        sales.transition(self.conn, so_ok["id"], "confirmed", actor="sales")
        sales.transition(self.conn, so_ok["id"], "planned", actor="planner")
        dn_ok = sales.create_delivery(self.conn, so_ok["id"], warehouse_id=wh["id"], actor="wh")
        sales.add_delivery_line(self.conn, dn_ok["id"], fg["id"], qty=8.0, actor="wh")
        posted = sales.post_delivery(self.conn, dn_ok["id"], actor="wh")

        self.assertEqual(posted["order_status"], "shipped")
        self.assertEqual([(m["lot_no"], m["qty"]) for m in posted["moves"]], [
            (None, -2.0),
            ("LOT-2", -4.0),
            ("LOT-3", -2.0),
        ])
        self.assertEqual(stock.balance(self.conn, fg["id"], wh["id"]), 9.0)
        self.assertEqual(stock.available_qty(self.conn, fg["id"], wh["id"]), 0.0)
        rem_lots = {r["lot_no"]: r["qty"] for r in stock.lot_balances(self.conn, item_id=fg["id"], warehouse_id=wh["id"])}
        self.assertEqual(rem_lots, {"LOT-1": 5.0, "LOT-2": 2.0, "LOT-3": 2.0})

    def test_release_and_scrap_freeze_and_duplicate_guards(self) -> None:
        wh = mdm.create_warehouse(self.conn, "W-DISP", "处置仓", actor="admin")
        item = mdm.create_item(self.conn, "RM-DISP", "铸件", kind="raw", actor="admin")
        stock.post_move(self.conn, "in_purchase", item["id"], wh["id"], 10.0, actor="wh", lot_no="L-D1")
        case = quality.create_case(self.conn, "铸件砂眼", actor="qa")

        f1 = stock.freeze(self.conn, item["id"], wh["id"], 4.0, lot_no="L-D1", actor="wh", note="复验待定")
        f2 = quality.freeze_for_case(
            self.conn, case["id"], item["id"], wh["id"], 3.0, lot_no="L-D1", actor="qa", note="严重砂眼"
        )
        self.assertEqual(stock.available_qty(self.conn, item["id"], wh["id"], lot_no="L-D1"), 3.0)

        # Release f1 restores 4.0 available without changing balance
        rel = stock.release_freeze(self.conn, f1["id"], actor="qa_mgr")
        self.assertEqual(rel["status"], "released")
        self.assertEqual(rel["released_by"], "qa_mgr")
        self.assertIsNotNone(rel["released_at"])
        self.assertEqual(stock.balance(self.conn, item["id"], wh["id"]), 10.0)
        self.assertEqual(stock.available_qty(self.conn, item["id"], wh["id"], lot_no="L-D1"), 7.0)

        # Duplicate release or scrap after release blocked
        with self.assertRaises(ValueError):
            stock.release_freeze(self.conn, f1["id"], actor="qa_mgr")
        with self.assertRaises(ValueError):
            stock.scrap_freeze(self.conn, f1["id"], actor="qa_mgr")

        # Ref ownership check rejects wrong ref_id / ref_type
        with self.assertRaises(ValueError):
            stock.scrap_freeze(self.conn, f2["id"], actor="qa_mgr", ref_type="case", ref_id=case["id"] + 999)
        with self.assertRaises(ValueError):
            stock.release_freeze(self.conn, f2["id"], actor="qa_mgr", ref_type="other", ref_id=case["id"])

        # Scrap f2 posts adjust -3.0 with note containing '报废' and case['no'], reduces balance
        scr = stock.scrap_freeze(
            self.conn, f2["id"], actor="qa_mgr", ref_type="case", ref_id=case["id"]
        )
        self.assertEqual(scr["status"], "scrapped")
        self.assertEqual(scr["released_by"], "qa_mgr")
        self.assertIsNotNone(scr["released_at"])
        self.assertEqual(scr["move"]["kind"], "adjust")
        self.assertEqual(scr["move"]["qty"], -3.0)
        self.assertEqual(scr["move"]["lot_no"], "L-D1")
        self.assertIn("报废", scr["move"]["note"])
        self.assertIn(case["no"], scr["move"]["note"])
        self.assertEqual(stock.balance(self.conn, item["id"], wh["id"]), 7.0)
        self.assertEqual(stock.available_qty(self.conn, item["id"], wh["id"], lot_no="L-D1"), 7.0)

        # Duplicate scrap or release after scrap blocked
        with self.assertRaises(ValueError):
            stock.scrap_freeze(self.conn, f2["id"], actor="qa_mgr")
        with self.assertRaises(ValueError):
            stock.release_freeze(self.conn, f2["id"], actor="qa_mgr")

        # Audit logs recorded for freeze / release / scrap
        self.assertTrue(len(audit.list_logs(self.conn, entity="stock_freeze", action="freeze")) >= 2)
        self.assertEqual(len(audit.list_logs(self.conn, entity="stock_freeze", action="release")), 1)
        self.assertEqual(len(audit.list_logs(self.conn, entity="stock_freeze", action="scrap")), 1)

    def test_workorder_issue_return_net_balance_and_freeze_enforcement(self) -> None:
        wh = mdm.create_warehouse(self.conn, "W-MAT", "原料仓", actor="admin")
        fg = mdm.create_item(self.conn, "FG-MAT", "泵体", kind="finished", actor="admin")
        rm = mdm.create_item(self.conn, "RM-MAT", "不锈钢棒", kind="raw", actor="admin")
        stock.post_move(self.conn, "in_purchase", rm["id"], wh["id"], 20.0, actor="wh", lot_no="L-RM1")

        wo = mes.create_work_order(self.conn, fg["id"], qty=5.0, actor="planner")

        # Cannot issue to draft work order
        with self.assertRaises(ValueError):
            stock.issue_to_workorder(self.conn, wo["id"], rm["id"], wh["id"], 5.0, actor="wh")

        # Release work order -> issue allowed; freeze blocks exceeding available
        mes.release_work_order(self.conn, wo["id"], actor="planner")
        stock.freeze(self.conn, rm["id"], wh["id"], 8.0, lot_no="L-RM1", actor="qa")

        with self.assertRaises(ValueError):
            stock.issue_to_workorder(
                self.conn, wo["id"], rm["id"], wh["id"], 13.0, lot_no="L-RM1", actor="wh"
            )

        mv1 = stock.issue_to_workorder(
            self.conn, wo["id"], rm["id"], wh["id"], 10.0, lot_no="L-RM1", actor="wh"
        )
        self.assertEqual(mv1["kind"], "out_prod")
        self.assertEqual(mv1["qty"], -10.0)
        self.assertEqual(mv1["ref_type"], "work_order")
        self.assertEqual(mv1["ref_id"], wo["id"])
        self.assertEqual(stock.balance(self.conn, rm["id"], wh["id"]), 10.0)
        self.assertEqual(stock.workorder_material_balance(self.conn, wo["id"], rm["id"]), 10.0)

        # In-progress work order can also issue up to remaining available (2.0)
        mes.transition(self.conn, wo["id"], "in_progress", actor="op")
        stock.issue_to_workorder(
            self.conn, wo["id"], rm["id"], wh["id"], 2.0, lot_no="L-RM1", actor="wh"
        )
        self.assertEqual(stock.workorder_material_balance(self.conn, wo["id"], rm["id"]), 12.0)
        self.assertEqual(stock.available_qty(self.conn, rm["id"], wh["id"], lot_no="L-RM1"), 0.0)

        # Return 4.0 -> adjust +4.0 with note="退料", net becomes 8.0
        ret1 = stock.return_from_workorder(
            self.conn, wo["id"], rm["id"], wh["id"], 4.0, lot_no="L-RM1", actor="wh"
        )
        self.assertEqual(ret1["kind"], "adjust")
        self.assertEqual(ret1["qty"], 4.0)
        self.assertEqual(ret1["note"], "退料")
        self.assertEqual(ret1["ref_type"], "work_order")
        self.assertEqual(ret1["ref_id"], wo["id"])
        self.assertEqual(stock.balance(self.conn, rm["id"], wh["id"]), 12.0)
        self.assertEqual(stock.workorder_material_balance(self.conn, wo["id"], rm["id"]), 8.0)

        # Cumulative return exceeding net balance (8.01 > 8.0) rejected
        with self.assertRaises(ValueError):
            stock.return_from_workorder(self.conn, wo["id"], rm["id"], wh["id"], 8.01, actor="wh")
        self.assertEqual(stock.workorder_material_balance(self.conn, wo["id"], rm["id"]), 8.0)

        # list_workorder_materials summary
        mats = stock.list_workorder_materials(self.conn, wo["id"])
        self.assertEqual(len(mats), 1)
        self.assertEqual(mats[0]["issued_qty"], 12.0)
        self.assertEqual(mats[0]["returned_qty"], 4.0)
        self.assertEqual(mats[0]["net_qty"], 8.0)

        # Return exact remaining 8.0 -> net becomes 0.0; further return rejected
        stock.return_from_workorder(self.conn, wo["id"], rm["id"], wh["id"], 8.0, lot_no="L-RM1", actor="wh")
        self.assertEqual(stock.workorder_material_balance(self.conn, wo["id"], rm["id"]), 0.0)
        with self.assertRaises(ValueError):
            stock.return_from_workorder(self.conn, wo["id"], rm["id"], wh["id"], 0.5, actor="wh")

        # Completed work order rejects new issue
        mes.report(self.conn, wo["id"], qty=5.0, hours=1.0, actor="op")
        self.assertEqual(mes.get_work_order(self.conn, wo["id"])["status"], "completed")
        with self.assertRaises(ValueError):
            stock.issue_to_workorder(self.conn, wo["id"], rm["id"], wh["id"], 1.0, actor="wh")

    def test_case_quarantine_gate_blocks_close_until_disposed(self) -> None:
        wh = mdm.create_warehouse(self.conn, "W-NCR", "质检仓", actor="admin")
        item = mdm.create_item(self.conn, "RM-NCR", "轴承套", kind="raw", actor="admin")
        stock.post_move(self.conn, "in_purchase", item["id"], wh["id"], 15.0, actor="wh", lot_no="L-NC1")

        case1 = quality.create_case(self.conn, "尺寸超差隔离", actor="qa")
        case2 = quality.create_case(self.conn, "另一案件", actor="qa")

        f1 = quality.freeze_for_case(
            self.conn, case1["id"], item["id"], wh["id"], 5.0, lot_no="L-NC1", actor="qa", note="首件超差"
        )
        f2 = quality.freeze_for_case(
            self.conn, case1["id"], item["id"], wh["id"], 3.0, lot_no="L-NC1", actor="qa", note="复检超差"
        )
        self.assertEqual(len(quality.list_case_freezes(self.conn, case1["id"])), 2)
        self.assertEqual(quality.list_case_freezes(self.conn, case1["id"])[0]["case_no"], case1["no"])

        # Advancing rings 1 -> 8 is allowed while freezes are active
        for step in range(2, 9):
            c = quality.advance_case(self.conn, case1["id"], note=f"环{step}", actor="qa")
            self.assertEqual(c["ring"], step)
            self.assertEqual(c["status"], "open")

        # Closing at ring 8 is BLOCKED while active freezes exist
        events_before = len(quality.list_case_events(self.conn, case1["id"]))
        with self.assertRaises(ValueError) as ctx:
            quality.advance_case(self.conn, case1["id"], note="试图直接关闭", actor="qa")
        self.assertIn("放行或报废", str(ctx.exception))
        self.assertEqual(quality.get_case(self.conn, case1["id"])["status"], "open")
        self.assertEqual(len(quality.list_case_events(self.conn, case1["id"])), events_before)

        # Cross-case disposal blocked
        with self.assertRaises(ValueError):
            quality.release_case_freeze(self.conn, case2["id"], f1["id"], actor="qa")
        with self.assertRaises(ValueError):
            quality.scrap_case_freeze(self.conn, case2["id"], f2["id"], actor="qa")

        # Disposing only f2 (scrap) still leaves f1 frozen -> close still blocked
        scr = quality.scrap_case_freeze(self.conn, case1["id"], f2["id"], actor="qa")
        self.assertEqual(scr["status"], "scrapped")
        self.assertEqual(stock.balance(self.conn, item["id"], wh["id"]), 12.0)
        with self.assertRaises(ValueError):
            quality.advance_case(self.conn, case1["id"], note="仍有一条未处置", actor="qa")

        # Releasing f1 clears all active freezes -> close now succeeds
        rel = quality.release_case_freeze(self.conn, case1["id"], f1["id"], actor="qa")
        self.assertEqual(rel["status"], "released")
        closed = quality.advance_case(self.conn, case1["id"], note="隔离已全部处置关闭", actor="qa")
        self.assertEqual(closed["status"], "closed")
        self.assertEqual(stock.balance(self.conn, item["id"], wh["id"]), 12.0)
        self.assertEqual(stock.available_qty(self.conn, item["id"], wh["id"], lot_no="L-NC1"), 12.0)

        # Closed case rejects new freeze
        with self.assertRaises(ValueError):
            quality.freeze_for_case(self.conn, case1["id"], item["id"], wh["id"], 1.0, actor="qa")

        # Caller-owned transaction rollback reverts freeze cleanly
        self.conn.execute("BEGIN")
        quality.freeze_for_case(self.conn, case2["id"], item["id"], wh["id"], 2.0, actor="qa")
        self.assertTrue(self.conn.in_transaction)
        self.conn.rollback()
        self.assertEqual(quality.list_case_freezes(self.conn, case2["id"]), [])
        self.assertEqual(stock.available_qty(self.conn, item["id"], wh["id"]), 12.0)

    def test_legacy_db_migration_adds_stock_freezes(self) -> None:
        conn = db.connect(":memory:")
        try:
            db.init_db(conn)
            conn.execute("DROP TABLE stock_freezes")
            conn.commit()
            db.init_db(conn)
            tbl = conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'stock_freezes'"
            ).fetchone()
            self.assertIsNotNone(tbl)
        finally:
            conn.close()

    def test_p2_1_whole_warehouse_scrap_fifo_lot_allocation(self) -> None:
        wh = mdm.create_warehouse(self.conn, "W-SCR-FIFO", "整仓报废仓", actor="admin")

        # Case 1 (BRIEF): A=60 / B=40 (unassigned=0), whole-warehouse freeze 30 -> scrap
        # Expect A=30 / B=40, warehouse balance=70, available=70
        item1 = mdm.create_item(self.conn, "RM-SF1", "整仓报废件1", kind="raw", actor="admin")
        stock.post_move(self.conn, "in_purchase", item1["id"], wh["id"], 60.0, actor="wh", lot_no="A")
        stock.post_move(self.conn, "in_purchase", item1["id"], wh["id"], 40.0, actor="wh", lot_no="B")
        frz1 = stock.freeze(self.conn, item1["id"], wh["id"], 30.0, lot_no=None, actor="qa", note="整仓不合格")
        scr1 = stock.scrap_freeze(self.conn, frz1["id"], actor="qa")

        self.assertEqual(scr1["status"], "scrapped")
        self.assertEqual([(m["lot_no"], m["qty"]) for m in scr1["moves"]], [("A", -30.0)])
        lots1 = {
            r["lot_no"]: r["qty"]
            for r in stock.lot_balances(self.conn, item_id=item1["id"], warehouse_id=wh["id"])
        }
        self.assertEqual(lots1, {"A": 30.0, "B": 40.0})
        self.assertEqual(sum(lots1.values()), 70.0)
        self.assertEqual(stock.balance(self.conn, item1["id"], wh["id"]), 70.0)
        self.assertEqual(stock.available_qty(self.conn, item1["id"], wh["id"]), 70.0)

        # Case 2: Unassigned + multi-lot FIFO + coexisting lot-specific freeze preserved
        # Unassigned=10, LOT-1=25 (lot-frozen 20 -> 5 unfrozen), LOT-2=40 -> total=75, avail=55
        # Whole-warehouse freeze 30 -> scrap deducts unassigned 10, LOT-1 5, LOT-2 15
        item2 = mdm.create_item(self.conn, "RM-SF2", "整仓报废件2", kind="raw", actor="admin")
        stock.post_move(self.conn, "in_purchase", item2["id"], wh["id"], 10.0, actor="wh", lot_no=None)
        stock.post_move(self.conn, "in_purchase", item2["id"], wh["id"], 25.0, actor="wh", lot_no="LOT-1")
        stock.post_move(self.conn, "in_purchase", item2["id"], wh["id"], 40.0, actor="wh", lot_no="LOT-2")
        frz_lot = stock.freeze(self.conn, item2["id"], wh["id"], 20.0, lot_no="LOT-1", actor="qa")
        frz_wh = stock.freeze(self.conn, item2["id"], wh["id"], 30.0, lot_no=None, actor="qa")
        scr2 = stock.scrap_freeze(self.conn, frz_wh["id"], actor="qa")

        self.assertEqual([(m["lot_no"], m["qty"]) for m in scr2["moves"]], [
            (None, -10.0),
            ("LOT-1", -5.0),
            ("LOT-2", -15.0),
        ])
        self.assertEqual(sum(m["qty"] for m in scr2["moves"]), -30.0)
        lots2 = {
            r["lot_no"]: r["qty"]
            for r in stock.lot_balances(self.conn, item_id=item2["id"], warehouse_id=wh["id"])
        }
        self.assertEqual(lots2, {"LOT-1": 20.0, "LOT-2": 25.0})
        self.assertEqual(stock.balance(self.conn, item2["id"], wh["id"]), 45.0)
        self.assertEqual(stock.available_qty(self.conn, item2["id"], wh["id"]), 25.0)
        # Coexisting lot-specific freeze on LOT-1 can still be scrapped cleanly
        scr_lot = stock.scrap_freeze(self.conn, frz_lot["id"], actor="qa")
        self.assertEqual([(m["lot_no"], m["qty"]) for m in scr_lot["moves"]], [("LOT-1", -20.0)])
        self.assertEqual(stock.balance(self.conn, item2["id"], wh["id"]), 25.0)
        self.assertEqual(stock.available_qty(self.conn, item2["id"], wh["id"]), 25.0)

        # Case 3: Pure non-lot stock (no lot balances) -> single non-lot adjust move
        item3 = mdm.create_item(self.conn, "RM-SF3", "无批次件", kind="raw", actor="admin")
        stock.post_move(self.conn, "in_purchase", item3["id"], wh["id"], 50.0, actor="wh", lot_no=None)
        frz3 = stock.freeze(self.conn, item3["id"], wh["id"], 15.0, lot_no=None, actor="qa")
        scr3 = stock.scrap_freeze(self.conn, frz3["id"], actor="qa")
        self.assertEqual([(m["lot_no"], m["qty"]) for m in scr3["moves"]], [(None, -15.0)])
        self.assertEqual(stock.balance(self.conn, item3["id"], wh["id"]), 35.0)
        self.assertEqual(stock.available_qty(self.conn, item3["id"], wh["id"]), 35.0)

    def test_p2_2_workorder_return_exact_note_match(self) -> None:
        wh = mdm.create_warehouse(self.conn, "W-RET-EX", "退料校验仓", actor="admin")
        fg = mdm.create_item(self.conn, "FG-RET-EX", "成品EX", kind="finished", actor="admin")
        rm = mdm.create_item(self.conn, "RM-RET-EX", "原料EX", kind="raw", actor="admin")
        stock.post_move(self.conn, "in_purchase", rm["id"], wh["id"], 30.0, actor="wh")

        wo = mes.create_work_order(self.conn, fg["id"], qty=5.0, actor="planner")
        mes.release_work_order(self.conn, wo["id"], actor="planner")
        stock.issue_to_workorder(self.conn, wo["id"], rm["id"], wh["id"], 12.0, actor="wh")
        self.assertEqual(stock.workorder_material_balance(self.conn, wo["id"], rm["id"]), 12.0)

        # Positive adjust with same ref_type/ref_id and prefix-matching note '退料区盘盈'
        # must NOT be counted as return or reduce net issued balance
        stock.post_move(
            self.conn,
            kind="adjust",
            item_id=rm["id"],
            warehouse_id=wh["id"],
            qty=5.0,
            ref_type="work_order",
            ref_id=wo["id"],
            note="退料区盘盈",
            actor="wh",
        )
        self.assertEqual(stock.workorder_material_balance(self.conn, wo["id"], rm["id"]), 12.0)
        mats = stock.list_workorder_materials(self.conn, wo["id"])
        self.assertEqual(len(mats), 1)
        self.assertEqual(mats[0]["issued_qty"], 12.0)
        self.assertEqual(mats[0]["returned_qty"], 0.0)
        self.assertEqual(mats[0]["net_qty"], 12.0)

        # Full return of 12.0 is still permitted (upper bound not mis-reduced by '退料区盘盈')
        ret = stock.return_from_workorder(self.conn, wo["id"], rm["id"], wh["id"], 12.0, actor="wh")
        self.assertEqual(ret["note"], "退料")
        self.assertEqual(stock.workorder_material_balance(self.conn, wo["id"], rm["id"]), 0.0)
        mats_after = stock.list_workorder_materials(self.conn, wo["id"])
        self.assertEqual(mats_after[0]["returned_qty"], 12.0)
        self.assertEqual(mats_after[0]["net_qty"], 0.0)
        with self.assertRaises(ValueError):
            stock.return_from_workorder(self.conn, wo["id"], rm["id"], wh["id"], 0.5, actor="wh")


class TestAutoBackupAndRestoreDrill(unittest.TestCase):
    def _create_seeded_db(self, db_path: Path) -> None:
        conn = db.connect(db_path)
        try:
            db.init_db(conn)
            seed.seed_demo(conn)
        finally:
            conn.close()

    def test_auto_backup_generation_pruning_preserves_manual_backups(self) -> None:
        import os

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "live.db"
            bdir = root / "backups"
            self._create_seeded_db(db_path)

            # Create manual backups before auto backups
            live_conn = db.connect(db_path)
            try:
                manual_mfg = backup.create_backup(live_conn, bdir, prefix="mfg")
                manual_pre = backup.create_backup(live_conn, bdir, prefix="pre-restore")
            finally:
                live_conn.close()
            manual_custom = bdir / "manual-keep.db"
            manual_custom.write_bytes(b"manual-copy-marker")

            # Run 4 auto backups with controlled distinct mtimes and keep=2
            created_files: list[Path] = []
            base_ts = 1_700_000_000
            for idx in range(4):
                rec = backup.run_auto_backup(db_path, bdir, keep=4 if idx < 3 else 2, actor="auto")
                self.assertEqual(rec["kind"], "backup")
                self.assertEqual(rec["ok"], 1, rec["detail"])
                self.assertTrue(rec["filename"].startswith("auto-"))
                self.assertIsInstance(rec["id"], int)
                fpath = bdir / rec["filename"]
                self.assertTrue(fpath.is_file())
                self.assertEqual(rec["size"], fpath.stat().st_size)
                self.assertEqual(rec["sha256"], hashlib.sha256(fpath.read_bytes()).hexdigest())
                # Assign strictly increasing mtimes so pruning order is deterministic
                ts = base_ts + idx * 60
                os.utime(fpath, (ts, ts))
                created_files.append(fpath)

            # Run one more backup with keep=2 after setting mtimes so oldest 3 auto-* are pruned
            rec_final = backup.run_auto_backup(db_path, bdir, keep=2, actor="auto")
            self.assertEqual(rec_final["ok"], 1, rec_final["detail"])
            final_file = bdir / rec_final["filename"]
            self.assertTrue(final_file.is_file())

            remaining_auto = sorted(
                p.name for p in bdir.iterdir() if p.is_file() and p.name.startswith("auto-")
            )
            self.assertEqual(len(remaining_auto), 2)
            # Newest auto backup plus the previous highest-mtime auto backup remain
            self.assertIn(final_file.name, remaining_auto)
            self.assertIn(created_files[-1].name, remaining_auto)

            # Manual backups must NEVER be deleted
            self.assertTrue(manual_mfg.is_file())
            self.assertTrue(manual_pre.is_file())
            self.assertTrue(manual_custom.is_file())
            self.assertEqual(manual_custom.read_bytes(), b"manual-copy-marker")

    def test_auto_backup_offsite_copy_and_failure_handling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "live.db"
            bdir = root / "backups"
            offsite = root / "offsite"
            self._create_seeded_db(db_path)

            # Normal run with offsite copy + SHA-256 verification
            ok_rec = backup.run_auto_backup(db_path, bdir, offsite_dir=offsite, keep=5, actor="cron")
            self.assertEqual(ok_rec["ok"], 1, ok_rec["detail"])
            local_file = bdir / ok_rec["filename"]
            offsite_file = offsite / ok_rec["filename"]
            self.assertTrue(local_file.is_file())
            self.assertTrue(offsite_file.is_file())
            self.assertEqual(
                hashlib.sha256(offsite_file.read_bytes()).hexdigest(),
                ok_rec["sha256"],
            )

            # Simulated SHA-256 mismatch during offsite copy -> ok=0, no exception, no corrupt file left
            real_sha = backup._sha256_file
            call_count = {"n": 0}

            def _tampered_sha(path: Path) -> str:
                call_count["n"] += 1
                if call_count["n"] == 2:
                    return "0" * 64
                return real_sha(path)

            with patch.object(backup, "_sha256_file", side_effect=_tampered_sha):
                bad_rec = backup.run_auto_backup(db_path, bdir, offsite_dir=offsite, keep=1)
            self.assertEqual(bad_rec["ok"], 0)
            self.assertIn("SHA-256", bad_rec["detail"])
            self.assertIsInstance(bad_rec["id"], int)
            # Corrupt offsite file was NOT published and temp file cleaned up
            self.assertFalse((offsite / bad_rec["filename"]).exists())
            self.assertEqual([p.name for p in offsite.iterdir()], [offsite_file.name])
            # Earlier local backup was NOT pruned because this run failed
            self.assertTrue(local_file.is_file())

            # Missing db_path -> ok=0 without raising and without creating stray file
            missing_db = root / "does_not_exist.db"
            missing_rec = backup.run_auto_backup(missing_db, bdir, keep=3)
            self.assertEqual(missing_rec["ok"], 0)
            self.assertFalse(missing_db.exists())

            # Invalid keep <= 0 -> ok=0 without raising
            bad_keep = backup.run_auto_backup(db_path, bdir, keep=0)
            self.assertEqual(bad_keep["ok"], 0)
            self.assertIn("keep", bad_keep["detail"])

    def test_restore_drill_success_corrupt_backup_and_live_db_isolation(self) -> None:
        import os

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "live.db"
            bdir = root / "backups"
            self._create_seeded_db(db_path)

            bk_rec = backup.run_auto_backup(db_path, bdir, keep=5)
            self.assertEqual(bk_rec["ok"], 1)
            bk_file = bdir / bk_rec["filename"]
            bk_bytes_before = bk_file.read_bytes()

            # Mutate live DB AFTER backup so we can prove drill never restores over live DB
            live_conn = db.connect(db_path)
            try:
                mdm.create_item(live_conn, "LIVE-ONLY-ITEM", "现行库新增件", kind="raw", actor="admin")
            finally:
                live_conn.close()

            drill_ok = backup.run_restore_drill(db_path, bdir)
            self.assertEqual(drill_ok["kind"], "drill")
            self.assertEqual(drill_ok["ok"], 1, drill_ok["detail"])
            self.assertEqual(drill_ok["filename"], bk_rec["filename"])
            self.assertEqual(drill_ok["sha256"], bk_rec["sha256"])
            self.assertIn("integrity_check=ok", drill_ok["detail"])
            self.assertIn("init_db=ok", drill_ok["detail"])
            self.assertIn("items=", drill_ok["detail"])
            self.assertIn("work_orders=", drill_ok["detail"])

            # Backup file was NOT modified by db.init_db during drill
            self.assertEqual(bk_file.read_bytes(), bk_bytes_before)

            # Live DB business data was NOT touched by drill
            verify_conn = db.connect(db_path)
            try:
                row = verify_conn.execute(
                    "SELECT code FROM items WHERE code = 'LIVE-ONLY-ITEM'"
                ).fetchone()
                self.assertIsNotNone(row)
            finally:
                verify_conn.close()

            # Corrupt backup (non-SQLite garbage) as newest file -> ok=0
            corrupt_path = bdir / "auto-20991231-235959.db"
            corrupt_path.write_bytes(b"NOT A VALID SQLITE DATABASE" * 100)
            future_ts = 2_000_000_000
            os.utime(corrupt_path, (future_ts, future_ts))

            drill_bad = backup.run_restore_drill(db_path, bdir)
            self.assertEqual(drill_bad["kind"], "drill")
            self.assertEqual(drill_bad["ok"], 0)
            self.assertEqual(drill_bad["filename"], corrupt_path.name)
            self.assertIn("恢复演练失败", drill_bad["detail"])

            # Empty SQLite file (valid header, 0 tables) -> ok=0 (missing core tables)
            empty_sqlite = bdir / "auto-20991231-235959-2.db"
            econn = sqlite3.connect(str(empty_sqlite))
            econn.execute("CREATE TABLE unrelated(x INT)")
            econn.commit()
            econn.close()
            os.utime(empty_sqlite, (future_ts + 60, future_ts + 60))

            drill_empty = backup.run_restore_drill(db_path, bdir)
            self.assertEqual(drill_empty["ok"], 0)
            self.assertIn("缺少核心数据表", drill_empty["detail"])

            # Empty directory -> ok=0
            empty_dir = root / "no_backups"
            empty_dir.mkdir()
            drill_none = backup.run_restore_drill(db_path, empty_dir)
            self.assertEqual(drill_none["ok"], 0)

    def test_latest_status_shape_and_readonly_behavior(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "live.db"
            bdir = root / "backups"
            self._create_seeded_db(db_path)

            # Before any backup/drill: latest_status returns None pair and does NOT create backup_log
            conn = db.connect(db_path)
            try:
                st0 = backup.latest_status(conn)
                self.assertEqual(st0, {"last_backup": None, "last_drill": None})
                has_tbl = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='backup_log'"
                ).fetchone()
                self.assertIsNone(has_tbl)
            finally:
                conn.close()

            # After backup only
            bk = backup.run_auto_backup(db_path, bdir, keep=5)
            conn = db.connect(db_path)
            try:
                st1 = backup.latest_status(conn)
                self.assertEqual(set(st1.keys()), {"last_backup", "last_drill"})
                self.assertIsNotNone(st1["last_backup"])
                self.assertIsNone(st1["last_drill"])
                expected_keys = {"id", "kind", "filename", "size", "sha256", "ok", "detail", "at"}
                self.assertEqual(set(st1["last_backup"].keys()), expected_keys)
                self.assertEqual(st1["last_backup"]["id"], bk["id"])
                self.assertEqual(st1["last_backup"]["ok"], 1)
            finally:
                conn.close()

            # After drill
            dr = backup.run_restore_drill(db_path, bdir)
            conn = db.connect(db_path)
            try:
                st2 = backup.latest_status(conn)
                self.assertIsNotNone(st2["last_backup"])
                self.assertIsNotNone(st2["last_drill"])
                self.assertEqual(st2["last_drill"]["id"], dr["id"])
                self.assertEqual(st2["last_drill"]["kind"], "drill")
                self.assertEqual(st2["last_drill"]["ok"], 1)
            finally:
                conn.close()

    def test_cli_autobackup_and_restore_drill_exit_codes(self) -> None:
        import os
        import subprocess

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "live.db"
            bdir = root / "backups"
            offsite = root / "offsite"
            self._create_seeded_db(db_path)

            env = os.environ.copy()
            env.update({
                "MFG_DB_PATH": str(db_path),
                "MFG_BACKUP_DIR": str(bdir),
                "MFG_OFFSITE_DIR": str(offsite),
                "MFG_BACKUP_KEEP": "3",
            })

            r1 = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "autobackup.py")],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(r1.returncode, 0, r1.stderr)
            p1 = json.loads(r1.stdout)
            self.assertEqual(p1["ok"], 1)
            self.assertEqual(p1["kind"], "backup")

            r2 = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "restore_drill.py")],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(r2.returncode, 0, r2.stderr)
            p2 = json.loads(r2.stdout)
            self.assertEqual(p2["ok"], 1)
            self.assertEqual(p2["kind"], "drill")

            # Failure exit codes (missing DB / empty backup dir)
            bad_env = env.copy()
            bad_env["MFG_DB_PATH"] = str(root / "missing.db")
            bad_env["MFG_BACKUP_DIR"] = str(root / "empty_bdir")
            r3 = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "autobackup.py")],
                env=bad_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(r3.returncode, 1)
            self.assertEqual(json.loads(r3.stderr)["ok"], 0)

            r4 = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "restore_drill.py")],
                env=bad_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(r4.returncode, 1)
            self.assertEqual(json.loads(r4.stderr)["ok"], 0)

    def test_restore_drill_live_db_tables_and_row_counts_unchanged_except_backup_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "live.db"
            bdir = root / "backups"
            self._create_seeded_db(db_path)

            # Create an initial backup first (so backup_log already exists or can be compared cleanly)
            bk_rec = backup.run_auto_backup(db_path, bdir, keep=5)
            self.assertEqual(bk_rec["ok"], 1, bk_rec["detail"])

            # Drop a non-core table on live DB to verify drill does NOT run db.init_db on live DB
            conn = db.connect(db_path)
            try:
                conn.execute("DROP TABLE stock_freezes")
                conn.commit()
                before_counts = {
                    row[0]: int(conn.execute(f'SELECT COUNT(*) FROM "{row[0]}"').fetchone()[0])
                    for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
                    ).fetchall()
                    if row[0] != "backup_log"
                }
                before_log_count = int(conn.execute("SELECT COUNT(*) FROM backup_log").fetchone()[0])
            finally:
                conn.close()

            init_db_targets: list[str] = []
            real_init_db = db.init_db

            def _spy_init_db(target_conn=None):
                if isinstance(target_conn, sqlite3.Connection):
                    row = target_conn.execute("PRAGMA database_list").fetchone()
                    init_db_targets.append(str(row[2]) if row else "")
                return real_init_db(target_conn)

            with patch.object(db, "init_db", side_effect=_spy_init_db):
                drill = backup.run_restore_drill(db_path, bdir)

            self.assertEqual(drill["ok"], 1, drill["detail"])
            self.assertIsInstance(drill["id"], int)
            # db.init_db ran exactly once and ONLY on the temporary drill copy, never on live db_path
            self.assertEqual(len(init_db_targets), 1)
            self.assertNotEqual(Path(init_db_targets[0]).resolve(), db_path.resolve())

            conn = db.connect(db_path)
            try:
                after_counts = {
                    row[0]: int(conn.execute(f'SELECT COUNT(*) FROM "{row[0]}"').fetchone()[0])
                    for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
                    ).fetchall()
                    if row[0] != "backup_log"
                }
                after_log_count = int(conn.execute("SELECT COUNT(*) FROM backup_log").fetchone()[0])
            finally:
                conn.close()

            self.assertEqual(after_counts, before_counts)
            self.assertNotIn("stock_freezes", after_counts)
            self.assertEqual(after_log_count, before_log_count + 1)

    def test_auto_backup_pruning_excludes_live_db_named_auto_and_sidecars(self) -> None:
        import os

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bdir = root / "backups"
            bdir.mkdir()
            live_db = bdir / "auto-20000101-000001.db"
            self._create_seeded_db(live_db)

            # Create an older non-live auto backup that SHOULD be pruned when keep=1
            stale_auto = bdir / "auto-20000102-000001.db"
            stale_auto.write_bytes(live_db.read_bytes())

            # Give live_db the OLDEST mtime so naive pruning would delete it first
            os.utime(live_db, (1_000_000_000, 1_000_000_000))
            os.utime(stale_auto, (1_100_000_000, 1_100_000_000))

            rec = backup.run_auto_backup(live_db, bdir, keep=1, actor="auto")
            self.assertEqual(rec["ok"], 1, rec["detail"])
            self.assertTrue(live_db.is_file())
            self.assertNotEqual(rec["filename"], live_db.name)
            self.assertTrue((bdir / rec["filename"]).is_file())
            self.assertFalse(stale_auto.exists())

            # Verify live DB is still intact and has the backup_log entry
            conn = db.connect(live_db)
            try:
                st = backup.latest_status(conn)
                self.assertIsNotNone(st["last_backup"])
                self.assertEqual(st["last_backup"]["id"], rec["id"])
            finally:
                conn.close()

    def test_missing_core_tables_and_drill_rejects_backup_missing_sales_lines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "live.db"
            bdir = root / "backups"
            self._create_seeded_db(db_path)

            bk_rec = backup.run_auto_backup(db_path, bdir, keep=5)
            self.assertEqual(bk_rec["ok"], 1, bk_rec["detail"])
            bk_file = bdir / bk_rec["filename"]

            # Healthy backup reports no missing core tables
            conn = sqlite3.connect(str(bk_file))
            try:
                self.assertEqual(backup.missing_core_tables(conn), [])
                conn.execute("PRAGMA foreign_keys = OFF")
                conn.execute("DROP TABLE sales_lines")
                conn.commit()
                self.assertEqual(backup.missing_core_tables(conn), ["sales_lines"])
            finally:
                conn.close()

            # Drill must fail with ok=0 and list sales_lines without calling db.init_db to recreate it
            with patch.object(db, "init_db", wraps=db.init_db) as init_spy:
                drill = backup.run_restore_drill(db_path, bdir)
            self.assertEqual(drill["ok"], 0)
            self.assertIn("缺少核心数据表", drill["detail"])
            self.assertIn("sales_lines", drill["detail"])
            self.assertIsInstance(drill["id"], int)
            init_spy.assert_not_called()

    def test_auto_backup_invalid_keep_records_failed_log_with_id_in_api_and_cli(self) -> None:
        import os
        import subprocess

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "live.db"
            bdir = root / "backups"
            self._create_seeded_db(db_path)

            bad_rec = backup.run_auto_backup(db_path, bdir, keep=0, actor="auto")
            self.assertEqual(bad_rec["ok"], 0)
            self.assertIsInstance(bad_rec["id"], int)
            self.assertIn("keep", bad_rec["detail"])

            conn = db.connect(db_path)
            try:
                st = backup.latest_status(conn)
                self.assertIsNotNone(st["last_backup"])
                self.assertEqual(st["last_backup"]["id"], bad_rec["id"])
                self.assertEqual(st["last_backup"]["ok"], 0)
            finally:
                conn.close()

            for bad_keep in ("0", "abc"):
                env = os.environ.copy()
                env.update({
                    "MFG_DB_PATH": str(db_path),
                    "MFG_BACKUP_DIR": str(bdir),
                    "MFG_BACKUP_KEEP": bad_keep,
                })
                proc = subprocess.run(
                    [sys.executable, str(ROOT / "scripts" / "autobackup.py")],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 1)
                payload = json.loads(proc.stderr)
                self.assertEqual(payload["ok"], 0)
                self.assertIsInstance(payload["id"], int)
                self.assertIn("keep", payload["detail"])

    def test_restore_drill_uses_whitelist_by_mtime_and_does_not_fallback_on_corrupt_latest(self) -> None:
        import os

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "live.db"
            bdir = root / "backups"
            self._create_seeded_db(db_path)

            # Older valid auto backup
            bk_rec = backup.run_auto_backup(db_path, bdir, keep=5)
            self.assertEqual(bk_rec["ok"], 1, bk_rec["detail"])
            older_valid = bdir / bk_rec["filename"]
            os.utime(older_valid, (1_700_000_000, 1_700_000_000))

            # Newer corrupt whitelisted backup (mfg-*) -> must fail with ok=0, never fall back to older_valid
            newer_corrupt = bdir / "mfg-20261126-120000.db"
            newer_corrupt.write_bytes(b"corrupt-backup-content" * 32)
            os.utime(newer_corrupt, (1_800_000_000, 1_800_000_000))

            # Even newer non-whitelisted .db -> must be ignored by candidate selection
            non_whitelisted = bdir / "newest-stray.db"
            non_whitelisted.write_bytes(older_valid.read_bytes())
            os.utime(non_whitelisted, (1_900_000_000, 1_900_000_000))

            drill_bad = backup.run_restore_drill(db_path, bdir)
            self.assertEqual(drill_bad["ok"], 0)
            self.assertEqual(drill_bad["filename"], newer_corrupt.name)
            self.assertIsInstance(drill_bad["id"], int)

            # Newer valid pre-restore-* backup overrides older corrupt mfg-* and passes
            newest_pre = bdir / "pre-restore-20261126-130000.db"
            newest_pre.write_bytes(older_valid.read_bytes())
            os.utime(newest_pre, (1_850_000_000, 1_850_000_000))

            drill_pre = backup.run_restore_drill(db_path, bdir)
            self.assertEqual(drill_pre["ok"], 1, drill_pre["detail"])
            self.assertEqual(drill_pre["filename"], newest_pre.name)


class TestPurchaseReceiveLotNo(BaseDataTest):
    def test_receive_with_lot_no_populates_lot_balances_and_move(self) -> None:
        wh = mdm.create_warehouse(self.conn, "WH-LOT", "来料仓", actor="tester")
        sup = mdm.create_partner(self.conn, "supplier", "SUP-LOT", "批次供应商", actor="tester")
        raw = mdm.create_item(self.conn, "RM-LOT", "精密轴承", kind="raw", actor="tester")

        po = purchase.create_order(self.conn, sup["id"], actor="tester")
        line = purchase.add_line(
            self.conn, po["id"], raw["id"], qty=10.0, price_cents=1200, actor="tester"
        )
        purchase.transition(self.conn, po["id"], "ordered", actor="buyer")

        res1 = purchase.receive(
            self.conn, line["id"], 4.0, wh["id"], actor="wh_u", lot_no="LOT-20261126-A"
        )
        self.assertEqual(res1["order_status"], "partial")
        self.assertEqual(res1["received_qty"], 4.0)

        res2 = purchase.receive(
            self.conn, line["id"], 6.0, wh["id"], "wh_u", "  LOT-20261126-B  "
        )
        self.assertEqual(res2["order_status"], "received")
        self.assertEqual(res2["received_qty"], 10.0)

        lots = stock.lot_balances(self.conn, item_id=raw["id"], warehouse_id=wh["id"])
        lot_map = {r["lot_no"]: r["qty"] for r in lots}
        self.assertEqual(lot_map, {"LOT-20261126-A": 4.0, "LOT-20261126-B": 6.0})
        self.assertEqual(stock.balance(self.conn, raw["id"], wh["id"]), 10.0)

        moves = stock.list_moves(
            self.conn, item_id=raw["id"], warehouse_id=wh["id"], kind="in_purchase"
        )
        move_by_id = {m["id"]: m for m in moves}
        self.assertEqual(move_by_id[res1["stock_move_id"]]["lot_no"], "LOT-20261126-A")
        self.assertEqual(move_by_id[res1["stock_move_id"]]["qty"], 4.0)
        self.assertEqual(move_by_id[res2["stock_move_id"]]["lot_no"], "LOT-20261126-B")
        self.assertEqual(move_by_id[res2["stock_move_id"]]["qty"], 6.0)

    def test_receive_without_lot_no_preserves_legacy_signature_and_behavior(self) -> None:
        wh = mdm.create_warehouse(self.conn, "WH-NOLOT", "常规仓", actor="tester")
        sup = mdm.create_partner(self.conn, "supplier", "SUP-NOLOT", "常规供应商", actor="tester")
        raw = mdm.create_item(self.conn, "RM-NOLOT", "普通紧固件", kind="raw", actor="tester")

        po = purchase.create_order(self.conn, sup["id"], actor="tester")
        line = purchase.add_line(
            self.conn, po["id"], raw["id"], qty=5.0, price_cents=300, actor="tester"
        )
        purchase.transition(self.conn, po["id"], "ordered", actor="buyer")

        # Positional actor call without lot_no remains backward compatible
        res = purchase.receive(self.conn, line["id"], 5.0, wh["id"], "wh_legacy")
        self.assertEqual(res["order_status"], "received")
        self.assertEqual(res["received_qty"], 5.0)
        self.assertEqual(stock.balance(self.conn, raw["id"], wh["id"]), 5.0)
        self.assertEqual(stock.lot_balances(self.conn, item_id=raw["id"], warehouse_id=wh["id"]), [])

        moves = stock.list_moves(
            self.conn, item_id=raw["id"], warehouse_id=wh["id"], kind="in_purchase"
        )
        self.assertEqual(len(moves), 1)
        self.assertIsNone(moves[0]["lot_no"])
        self.assertEqual(moves[0]["id"], res["stock_move_id"])

        logs = audit.list_logs(self.conn, entity="purchase_line", entity_id=line["id"])
        recv_logs = [lg for lg in logs if lg["action"] == "receive"]
        self.assertEqual(len(recv_logs), 1)
        self.assertEqual(recv_logs[0]["actor"], "wh_legacy")


class TestFixRoundDataLayer(BaseDataTest):
    """Regression tests for data-layer fixes FIX-D1 through FIX-D13."""

    def test_fix_d1_d2_d3_payment_validation_and_cash_account(self) -> None:
        wh = mdm.create_warehouse(self.conn, "WH-FIN", "主仓", actor="admin")
        cus1 = mdm.create_partner(self.conn, "customer", "C-FIN1", "客户一", actor="admin")
        cus2 = mdm.create_partner(self.conn, "customer", "C-FIN2", "客户二", actor="admin")
        sup1 = mdm.create_partner(self.conn, "supplier", "S-FIN1", "供应一", actor="admin")
        fg = mdm.create_item(self.conn, "FG-FIN", "成品", kind="finished", actor="admin")
        rm = mdm.create_item(self.conn, "RM-FIN", "原料", kind="raw", actor="admin")
        stock.post_move(self.conn, "in_prod", fg["id"], wh["id"], 10.0, actor="wh")

        # Create AP (100.00) via purchase receive
        po = purchase.create_order(self.conn, sup1["id"], actor="pur")
        pl = purchase.add_line(self.conn, po["id"], rm["id"], qty=10.0, price_cents=1000, actor="pur")
        purchase.transition(self.conn, po["id"], "ordered", actor="pur")
        purchase.receive(self.conn, pl["id"], 10.0, wh["id"], actor="wh")
        ap = finance.list_payables(self.conn)[0]
        self.assertEqual(ap["amount_cents"], 10000)

        # Create AR (600.00) for cus1 via sales delivery
        so = sales.create_order(self.conn, cus1["id"], actor="sales")
        sl = sales.add_line(self.conn, so["id"], fg["id"], qty=2.0, price_cents=30000, actor="sales")
        sales.transition(self.conn, so["id"], "confirmed", actor="sales")
        sales.transition(self.conn, so["id"], "planned", actor="planner")
        dn = sales.create_delivery(self.conn, so["id"], wh["id"], actor="sales")
        sales.add_delivery_line(self.conn, dn["id"], fg["id"], qty=2.0, sales_line_id=sl["id"], actor="sales")
        sales.post_delivery(self.conn, dn["id"], wh["id"], actor="sales")
        ar = finance.list_receivables(self.conn)[0]
        self.assertEqual(ar["amount_cents"], 60000)

        # FIX-D1: receipt cannot settle payable; payment cannot settle receivable
        with self.assertRaises(ValueError):
            finance.register_payment(
                self.conn, "receipt", sup1["id"], 10000, [("payable", ap["id"], 10000)], actor="mgr"
            )
        with self.assertRaises(ValueError):
            finance.register_payment(
                self.conn, "payment", cus1["id"], 60000, [("receivable", ar["id"], 60000)], actor="mgr"
            )
        self.assertEqual(finance.list_payments(self.conn), [])
        self.assertEqual(finance.get_payable(self.conn, ap["id"])["status"], "open")
        self.assertEqual(finance.get_receivable(self.conn, ar["id"])["status"], "open")

        # FIX-D2: cross-partner settlement blocked and rolled back
        with self.assertRaises(ValueError):
            finance.register_payment(
                self.conn, "receipt", cus2["id"], 60000, [("receivable", ar["id"], 60000)], actor="mgr"
            )
        self.assertEqual(finance.list_payments(self.conn), [])
        self.assertEqual(finance.get_receivable(self.conn, ar["id"])["paid_cents"], 0)

        # FIX-D3: method='cash' uses 1001 on both booking and void; method='bank' uses 1002
        cash_pay = finance.settle_payable(self.conn, ap["id"], 10000, method="cash", actor="mgr")
        pay_voucher = self.conn.execute(
            "SELECT id FROM fin_vouchers WHERE source_type='payment' AND source_id=?",
            (cash_pay["id"],),
        ).fetchone()
        pay_lines = finance.get_voucher(self.conn, pay_voucher["id"])["lines"]
        self.assertEqual([(l["account_code"], l["debit_cents"], l["credit_cents"]) for l in pay_lines],
                         [("2202", 10000, 0), ("1001", 0, 10000)])

        finance.cancel_payment(self.conn, cash_pay["id"], actor="mgr")
        void_voucher = self.conn.execute(
            "SELECT id FROM fin_vouchers WHERE source_type='payment_void' AND source_id=?",
            (cash_pay["id"],),
        ).fetchone()
        void_lines = finance.get_voucher(self.conn, void_voucher["id"])["lines"]
        self.assertEqual([(l["account_code"], l["debit_cents"], l["credit_cents"]) for l in void_lines],
                         [("1001", 10000, 0), ("2202", 0, 10000)])

        cash_rc = finance.settle_receivable(self.conn, ar["id"], 60000, method="cash", actor="mgr")
        rc_voucher = self.conn.execute(
            "SELECT id FROM fin_vouchers WHERE source_type='payment' AND source_id=?",
            (cash_rc["id"],),
        ).fetchone()
        rc_lines = finance.get_voucher(self.conn, rc_voucher["id"])["lines"]
        self.assertEqual([(l["account_code"], l["debit_cents"], l["credit_cents"]) for l in rc_lines],
                         [("1001", 60000, 0), ("1122", 0, 60000)])
        finance.cancel_payment(self.conn, cash_rc["id"], actor="mgr")
        rc_void = self.conn.execute(
            "SELECT id FROM fin_vouchers WHERE source_type='payment_void' AND source_id=?",
            (cash_rc["id"],),
        ).fetchone()
        rc_void_lines = finance.get_voucher(self.conn, rc_void["id"])["lines"]
        self.assertEqual([(l["account_code"], l["debit_cents"], l["credit_cents"]) for l in rc_void_lines],
                         [("1122", 60000, 0), ("1001", 0, 60000)])

    def test_fix_d4_delivery_sales_line_backfill_and_intercept(self) -> None:
        wh = mdm.create_warehouse(self.conn, "WH-D4", "成品仓", actor="admin")
        cus = mdm.create_partner(self.conn, "customer", "C-D4", "客户D4", actor="admin")
        fg = mdm.create_item(self.conn, "FG-D4", "整机D4", kind="finished", actor="admin")
        stock.post_move(self.conn, "in_prod", fg["id"], wh["id"], 20.0, actor="wh")

        # Case 1: unlinked delivery line uniquely attributable to one sales line -> auto-backfilled + AR accrued
        so1 = sales.create_order(self.conn, cus["id"], actor="sales")
        sl1 = sales.add_line(self.conn, so1["id"], fg["id"], qty=2.0, price_cents=60000, actor="sales")
        sales.transition(self.conn, so1["id"], "confirmed", actor="sales")
        sales.transition(self.conn, so1["id"], "planned", actor="planner")
        dn1 = sales.create_delivery(self.conn, so1["id"], wh["id"], actor="sales")
        dl1 = sales.add_delivery_line(self.conn, dn1["id"], fg["id"], qty=2.0, sales_line_id=None, actor="sales")
        self.assertIsNone(dl1["sales_line_id"])
        sales.post_delivery(self.conn, dn1["id"], wh["id"], actor="sales")

        dl1_after = self.conn.execute("SELECT sales_line_id FROM delivery_lines WHERE id = ?", (dl1["id"],)).fetchone()
        self.assertEqual(dl1_after["sales_line_id"], sl1["id"])
        ars = finance.list_receivables(self.conn)
        self.assertEqual(len(ars), 1)
        self.assertEqual(ars[0]["amount_cents"], 120000)

        # Case 2: unlinked delivery line spanning two sales lines -> posting rejected & rolled back
        so2 = sales.create_order(self.conn, cus["id"], actor="sales")
        sales.add_line(self.conn, so2["id"], fg["id"], qty=2.0, price_cents=50000, actor="sales")
        sales.add_line(self.conn, so2["id"], fg["id"], qty=3.0, price_cents=70000, actor="sales")
        sales.transition(self.conn, so2["id"], "confirmed", actor="sales")
        sales.transition(self.conn, so2["id"], "planned", actor="planner")
        dn2 = sales.create_delivery(self.conn, so2["id"], wh["id"], actor="sales")
        sales.add_delivery_line(self.conn, dn2["id"], fg["id"], qty=4.0, sales_line_id=None, actor="sales")
        bal_before = stock.balance(self.conn, fg["id"], wh["id"])
        with self.assertRaises(ValueError):
            sales.post_delivery(self.conn, dn2["id"], wh["id"], actor="sales")
        self.assertEqual(sales.get_delivery(self.conn, dn2["id"])["status"], "draft")
        self.assertEqual(sales.get_order(self.conn, so2["id"])["status"], "planned")
        self.assertEqual(stock.balance(self.conn, fg["id"], wh["id"]), bal_before)

        # Case 3: direct accrue_receivable rejects unlinked delivery line instead of silently returning None
        with self.assertRaises(ValueError):
            finance.accrue_receivable(self.conn, dn2["id"], actor="sales")

    def test_fix_d5_zero_price_purchase_receive(self) -> None:
        wh = mdm.create_warehouse(self.conn, "WH-D5", "原料仓", actor="admin")
        sup = mdm.create_partner(self.conn, "supplier", "S-D5", "赠品商", actor="admin")
        rm = mdm.create_item(self.conn, "RM-D5", "免费样品", kind="raw", actor="admin")
        po = purchase.create_order(self.conn, sup["id"], actor="pur")
        pl = purchase.add_line(self.conn, po["id"], rm["id"], qty=5.0, price_cents=0, actor="pur")
        purchase.transition(self.conn, po["id"], "ordered", actor="pur")

        res = purchase.receive(self.conn, pl["id"], 5.0, wh["id"], actor="wh")
        self.assertEqual(res["order_status"], "received")
        self.assertEqual(res["received_qty"], 5.0)
        self.assertEqual(stock.balance(self.conn, rm["id"], wh["id"]), 5.0)
        self.assertEqual(finance.list_payables(self.conn), [])
        self.assertEqual(finance.list_vouchers(self.conn), [])

    def test_fix_d6_cost_decimal_round_half_up_and_bi_unit_cost(self) -> None:
        wh = mdm.create_warehouse(self.conn, "WH-D6", "成本仓", actor="admin")
        rm1 = mdm.create_item(self.conn, "RM-D6-1", "小数料1", kind="raw", actor="admin")
        rm2 = mdm.create_item(self.conn, "RM-D6-2", "小数料2", kind="raw", actor="admin")
        rm3 = mdm.create_item(self.conn, "RM-D6-3", "小数料3", kind="raw", actor="admin")
        fg = mdm.create_item(self.conn, "FG-D6", "小数成品", kind="finished", actor="admin")
        self.conn.execute("UPDATE items SET cost_cents = 105 WHERE id = ?", (rm1["id"],))
        self.conn.execute("UPDATE items SET cost_cents = 30 WHERE id = ?", (rm2["id"],))
        self.conn.execute("UPDATE items SET cost_cents = 107 WHERE id = ?", (rm3["id"],))
        stock.post_move(self.conn, "in_purchase", rm1["id"], wh["id"], 10.0, actor="wh")
        stock.post_move(self.conn, "in_purchase", rm2["id"], wh["id"], 10.0, actor="wh")
        stock.post_move(self.conn, "in_purchase", rm3["id"], wh["id"], 10.0, actor="wh")

        wo1 = mes.create_work_order(self.conn, fg["id"], qty=3.0, actor="prod")
        mes.release_work_order(self.conn, wo1["id"], actor="prod")
        mes.transition(self.conn, wo1["id"], "in_progress", actor="prod")
        stock.issue_to_workorder(self.conn, wo1["id"], rm1["id"], wh["id"], 0.50, actor="wh")
        stock.issue_to_workorder(self.conn, wo1["id"], rm2["id"], wh["id"], 0.60, actor="wh")
        mes.report(self.conn, wo1["id"], qty=3.0, hours=0.01, actor="prod")
        c1 = finance.compute_cost(self.conn, wo1["id"], actor="mgr")
        # 0.50*105=52.5->53, 0.60*30=18 => material=71; labor=0.01*8000=80; overhead=71*0.15=10.65->11; total=162; unit=162/3=54
        self.assertEqual(
            (c1["material_cents"], c1["labor_cents"], c1["overhead_cents"], c1["total_cents"], c1["unit_cost_cents"]),
            (71, 80, 11, 162, 54),
        )

        wo2 = mes.create_work_order(self.conn, fg["id"], qty=3.0, actor="prod")
        mes.release_work_order(self.conn, wo2["id"], actor="prod")
        mes.transition(self.conn, wo2["id"], "in_progress", actor="prod")
        stock.issue_to_workorder(self.conn, wo2["id"], rm3["id"], wh["id"], 1.00, actor="wh")
        mes.report(self.conn, wo2["id"], qty=3.0, hours=0.01, actor="prod")
        c2 = finance.compute_cost(self.conn, wo2["id"], actor="mgr")
        self.assertEqual(
            (c2["material_cents"], c2["labor_cents"], c2["overhead_cents"], c2["total_cents"], c2["unit_cost_cents"]),
            (107, 80, 16, 203, 68),
        )

        today = db.today_iso()
        rep = bi.cost_report(self.conn, today, today)
        by_item_row = rep["tables"][0]["rows"][0]
        # total = 162 + 203 = 365, qty = 6 => 365/6 = 60.833... => 61 (not truncated to 60)
        self.assertEqual(by_item_row[7], 365)
        self.assertEqual(by_item_row[8], 61)
        # Exact half-cent boundary: 363 / 6 = 60.5 => 61 (ROUND_HALF_UP)
        self.assertEqual(bi._unit_cost_cents(363, 6.0), 61)

    def test_fix_d7_soft_delete_blocks_posted_docs_and_fin_tables_and_bi_filters(self) -> None:
        wh = mdm.create_warehouse(self.conn, "WH-D7", "主仓", actor="admin")
        cus = mdm.create_partner(self.conn, "customer", "C-D7", "客户D7", actor="admin")
        sup = mdm.create_partner(self.conn, "supplier", "S-D7", "供应D7", actor="admin")
        fg = mdm.create_item(self.conn, "FG-D7", "成品D7", kind="finished", actor="admin")
        rm = mdm.create_item(self.conn, "RM-D7", "原料D7", kind="raw", actor="admin")
        self.conn.execute("UPDATE items SET cost_cents = 500 WHERE id = ?", (rm["id"],))
        stock.post_move(self.conn, "in_prod", fg["id"], wh["id"], 10.0, actor="wh")

        # Posted delivery & AR & payment & voucher
        so = sales.create_order(self.conn, cus["id"], actor="sales")
        sl = sales.add_line(self.conn, so["id"], fg["id"], qty=2.0, price_cents=10000, actor="sales")
        sales.transition(self.conn, so["id"], "confirmed", actor="sales")
        sales.transition(self.conn, so["id"], "planned", actor="planner")
        dn = sales.create_delivery(self.conn, so["id"], wh["id"], actor="sales")
        dl = sales.add_delivery_line(self.conn, dn["id"], fg["id"], qty=2.0, sales_line_id=sl["id"], actor="sales")
        sales.post_delivery(self.conn, dn["id"], wh["id"], actor="sales")
        ar = finance.list_receivables(self.conn)[0]
        pay = finance.settle_receivable(self.conn, ar["id"], 20000, actor="mgr")
        voucher = finance.list_vouchers(self.conn)[0]
        link_row = self.conn.execute("SELECT id FROM fin_payment_links LIMIT 1").fetchone()
        vline_row = self.conn.execute("SELECT id FROM fin_voucher_lines LIMIT 1").fetchone()

        # Received PO & AP
        po = purchase.create_order(self.conn, sup["id"], actor="pur")
        pl = purchase.add_line(self.conn, po["id"], rm["id"], qty=4.0, price_cents=500, actor="pur")
        purchase.transition(self.conn, po["id"], "ordered", actor="pur")
        purchase.receive(self.conn, pl["id"], 4.0, wh["id"], actor="wh")
        ap = finance.list_payables(self.conn)[0]

        # Costed WO
        wo = mes.create_work_order(self.conn, fg["id"], qty=2.0, actor="prod")
        mes.release_work_order(self.conn, wo["id"], actor="prod")
        mes.transition(self.conn, wo["id"], "in_progress", actor="prod")
        stock.issue_to_workorder(self.conn, wo["id"], rm["id"], wh["id"], 2.0, actor="wh")
        mes.report(self.conn, wo["id"], qty=2.0, hours=1.0, actor="prod")
        cost = finance.compute_cost(self.conn, wo["id"], actor="mgr")
        rep_row = self.conn.execute("SELECT id FROM work_order_reports WHERE work_order_id = ?", (wo["id"],)).fetchone()

        blocked_targets = [
            ("deliveries", dn["id"]),
            ("delivery_lines", dl["id"]),
            ("sales_orders", so["id"]),
            ("sales_lines", sl["id"]),
            ("purchase_orders", po["id"]),
            ("purchase_lines", pl["id"]),
            ("work_orders", wo["id"]),
            ("work_order_reports", rep_row["id"]),
            ("fin_receivables", ar["id"]),
            ("fin_payables", ap["id"]),
            ("fin_payments", pay["id"]),
            ("fin_payment_links", link_row["id"]),
            ("fin_vouchers", voucher["id"]),
            ("fin_voucher_lines", vline_row["id"]),
            ("fin_costs", cost["id"]),
        ]
        for table_name, row_id in blocked_targets:
            with self.subTest(table=table_name):
                with self.assertRaises(ValueError):
                    db.soft_delete(self.conn, table_name, row_id, actor="admin")

        # Draft delivery is still soft-deletable
        so_draft = sales.create_order(self.conn, cus["id"], actor="sales")
        sales.add_line(self.conn, so_draft["id"], fg["id"], qty=1.0, price_cents=1000, actor="sales")
        sales.transition(self.conn, so_draft["id"], "confirmed", actor="sales")
        sales.transition(self.conn, so_draft["id"], "planned", actor="planner")
        dn_draft = sales.create_delivery(self.conn, so_draft["id"], wh["id"], actor="sales")
        sales.delete_delivery(self.conn, dn_draft["id"], actor="admin")
        self.assertIsNone(sales.get_delivery(self.conn, dn_draft["id"]))

        # BI cost_report filters soft-deleted parent work_order
        today = db.today_iso()
        self.assertGreater(bi.cost_report(self.conn, today, today)["kpis"][0]["value"], 0)
        self.conn.execute("UPDATE work_orders SET deleted_at = ? WHERE id = ?", (db.now_iso(), wo["id"]))
        self.assertEqual(bi.cost_report(self.conn, today, today)["kpis"][0]["value"], 0)
        self.assertEqual(bi.cost_report(self.conn, today, today)["tables"][0]["rows"], [])
        self.assertEqual(bi.cost_report(self.conn, today, today)["tables"][1]["rows"], [])

    def test_fix_d8_obsolete_document_cannot_be_released(self) -> None:
        accounts.create_user(self.conn, "mgr_d8", "Pass1234!", "manager", "经理", actor="system")
        accounts.create_user(self.conn, "prod_d8", "Pass1234!", "production", "生产", actor="system")
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict("os.environ", {"MFG_DOC_DIR": tmp}):
                doc = docs.create_document(self.conn, "检验规范", "standard", "all", "prod_d8", actor="prod_d8")
                ver = docs.add_version(self.conn, doc["id"], "spec.txt", b"v1 content", actor="prod_d8")
                docs.release_version(self.conn, doc["id"], ver["id"], actor="mgr_d8")
                docs.obsolete_document(self.conn, doc["id"], actor="mgr_d8")
                with self.assertRaises(ValueError):
                    docs.release_version(self.conn, doc["id"], ver["id"], actor="mgr_d8")
                row = self.conn.execute("SELECT status, current_version_id FROM documents WHERE id = ?", (doc["id"],)).fetchone()
                self.assertEqual(row["status"], "obsolete")
                self.assertIsNone(row["current_version_id"])

    def test_fix_d9_archive_announcement_role_check(self) -> None:
        accounts.create_user(self.conn, "admin_d9", "Pass1234!", "admin", "管理员", actor="system")
        accounts.create_user(self.conn, "mgr_d9", "Pass1234!", "manager", "经理", actor="system")
        accounts.create_user(self.conn, "sales_d9", "Pass1234!", "sales", "销售", actor="system")
        ann1 = oa.create_announcement(self.conn, "停电通知", "周六检修", actor="mgr_d9")
        ann2 = oa.create_announcement(self.conn, "放假通知", "元旦调休", actor="admin_d9")

        with self.assertRaises(PermissionError):
            oa.archive_announcement(self.conn, ann1["id"], actor="sales_d9")
        with self.assertRaises(PermissionError):
            oa.archive_announcement(self.conn, ann1["id"], actor="ghost_user")
        row1 = self.conn.execute("SELECT status FROM announcements WHERE id = ?", (ann1["id"],)).fetchone()
        self.assertEqual(row1["status"], "published")

        oa.archive_announcement(self.conn, ann1["id"], actor="mgr_d9")
        oa.archive_announcement(self.conn, ann2["id"], actor="admin_d9")
        self.assertEqual(
            self.conn.execute("SELECT status FROM announcements WHERE id = ?", (ann1["id"],)).fetchone()["status"],
            "archived",
        )
        self.assertEqual(
            self.conn.execute("SELECT status FROM announcements WHERE id = ?", (ann2["id"],)).fetchone()["status"],
            "archived",
        )

    def test_fix_d10_opening_stock_duplicate_file_blocked(self) -> None:
        wh = mdm.create_warehouse(self.conn, "WH-D10", "主仓", actor="admin")
        it1 = mdm.create_item(self.conn, "IMP-D10-1", "期初料1", kind="raw", actor="admin")
        it2 = mdm.create_item(self.conn, "IMP-D10-2", "期初料2", kind="raw", actor="admin")
        csv_bytes = (
            "item_code,warehouse_code,qty,lot_no\n"
            "IMP-D10-1,WH-D10,25.5,LOT-OPEN-1\n"
            "IMP-D10-2,WH-D10,12,\n"
            "NO-SUCH-ITEM,WH-D10,5,\n"
        ).encode("utf-8")

        rows1 = import_data.parse_table(csv_bytes, "期初库存导入.csv")
        errs1 = import_data.validate_rows(self.conn, "opening_stock", rows1)
        self.assertEqual(len(errs1), 1)
        res1 = import_data.apply_import(self.conn, "opening_stock", rows1, actor="admin")
        self.assertEqual(res1["created"], 2)
        self.assertEqual(stock.balance(self.conn, it1["id"], wh["id"]), 25.5)
        self.assertEqual(stock.balance(self.conn, it2["id"], wh["id"]), 12.0)

        # Re-uploading identical file must be blocked at both validate_rows (preview) and apply_import (confirm)
        rows2 = import_data.parse_table(csv_bytes, "期初库存导入_副本.csv")
        with self.assertRaises(ValueError) as ctx_val:
            import_data.validate_rows(self.conn, "opening_stock", rows2)
        self.assertIn("该文件已导入过", str(ctx_val.exception))
        with self.assertRaises(ValueError) as ctx_app:
            import_data.apply_import(self.conn, "opening_stock", rows2, actor="admin")
        self.assertIn("该文件已导入过", str(ctx_app.exception))

        # Stock balances did NOT double
        self.assertEqual(stock.balance(self.conn, it1["id"], wh["id"]), 25.5)
        self.assertEqual(stock.balance(self.conn, it2["id"], wh["id"]), 12.0)

        # Different content file still imports cleanly
        other_csv = b"item_code,warehouse_code,qty,lot_no\nIMP-D10-2,WH-D10,3,\n"
        rows3 = import_data.parse_table(other_csv, "补录.csv")
        self.assertEqual(import_data.validate_rows(self.conn, "opening_stock", rows3), [])
        res3 = import_data.apply_import(self.conn, "opening_stock", rows3, actor="admin")
        self.assertEqual(res3["created"], 1)
        self.assertEqual(stock.balance(self.conn, it2["id"], wh["id"]), 15.0)

    def test_fix_d11_demo_data_payment_links_and_cancel_rollback(self) -> None:
        mdm.create_warehouse(self.conn, "WH-DEMO", "主仓", actor="admin")
        demo_data.seed(self.conn, months=4)
        self.assertEqual(demo_data.audit_invariants(self.conn), [])

        demo_ap_payments = self.conn.execute(
            "SELECT * FROM fin_payments WHERE no LIKE 'PM-D%' AND kind = 'payment' AND deleted_at IS NULL"
        ).fetchall()
        self.assertGreater(len(demo_ap_payments), 0)
        for p in demo_ap_payments:
            link_sum = self.conn.execute(
                """
                SELECT COALESCE(SUM(amount_cents), 0) FROM fin_payment_links
                WHERE payment_id = ? AND target_type = 'payable' AND deleted_at IS NULL
                """,
                (p["id"],),
            ).fetchone()[0]
            self.assertEqual(link_sum, p["amount_cents"])

        # Cancelling a demo supplier payment must roll back linked fin_payables status and paid_cents
        sample_pay = demo_ap_payments[0]
        link = self.conn.execute(
            "SELECT target_id FROM fin_payment_links WHERE payment_id = ? AND target_type = 'payable'",
            (sample_pay["id"],),
        ).fetchone()
        ap_before = finance.get_payable(self.conn, link["target_id"])
        self.assertGreater(ap_before["paid_cents"], 0)
        finance.cancel_payment(self.conn, sample_pay["id"], actor="admin")
        ap_after = finance.get_payable(self.conn, link["target_id"])
        self.assertEqual(ap_after["paid_cents"], 0)
        self.assertEqual(ap_after["status"], "open")

    def test_fix_d12_issue_to_workorder_without_lot_uses_fifo(self) -> None:
        wh = mdm.create_warehouse(self.conn, "WH-D12", "领料仓", actor="admin")
        fg = mdm.create_item(self.conn, "FG-D12", "成品D12", kind="finished", actor="admin")
        rm = mdm.create_item(self.conn, "RM-D12", "批次料", kind="raw", actor="admin")
        stock.post_move(self.conn, "in_purchase", rm["id"], wh["id"], 10.0, actor="wh", lot_no="LOT-FRZ-1")
        stock.post_move(self.conn, "in_purchase", rm["id"], wh["id"], 4.0, actor="wh", lot_no="LOT-FRZ-2")
        stock.freeze(self.conn, rm["id"], wh["id"], 10.0, lot_no="LOT-FRZ-1", actor="qa")

        wo = mes.create_work_order(self.conn, fg["id"], qty=2.0, actor="prod")
        mes.release_work_order(self.conn, wo["id"], actor="prod")

        # Unspecified lot_no -> FIFO skips frozen LOT-FRZ-1 and deducts from LOT-FRZ-2
        res = stock.issue_to_workorder(self.conn, wo["id"], rm["id"], wh["id"], 3.0, lot_no=None, actor="wh")
        self.assertEqual(res["kind"], "out_prod")
        self.assertEqual(res["lot_no"], "LOT-FRZ-2")
        self.assertEqual(res["qty"], -3.0)
        self.assertEqual(stock.balance(self.conn, rm["id"], wh["id"]), 11.0)
        lots = {l["lot_no"]: l["qty"] for l in stock.lot_balances(self.conn, rm["id"], wh["id"])}
        self.assertEqual(lots, {"LOT-FRZ-1": 10.0, "LOT-FRZ-2": 1.0})
        unassigned = self.conn.execute(
            """
            SELECT COALESCE(SUM(qty), 0.0) FROM stock_moves
            WHERE item_id = ? AND warehouse_id = ? AND deleted_at IS NULL
              AND (lot_no IS NULL OR TRIM(lot_no) = '')
            """,
            (rm["id"], wh["id"]),
        ).fetchone()[0]
        self.assertEqual(unassigned, 0.0)
        self.assertEqual(sum(lots.values()) + unassigned, stock.balance(self.conn, rm["id"], wh["id"]))

        # Exceeding remaining available (1.0) still rejected
        with self.assertRaises(ValueError):
            stock.issue_to_workorder(self.conn, wo["id"], rm["id"], wh["id"], 2.0, lot_no="", actor="wh")

        # Multi-lot spanning issue (non-lot + oldest lot + next lot)
        stock.post_move(self.conn, "in_purchase", rm["id"], wh["id"], 2.0, actor="wh", lot_no=None)
        stock.post_move(self.conn, "in_purchase", rm["id"], wh["id"], 5.0, actor="wh", lot_no="LOT-FRZ-3")
        res_span = stock.issue_to_workorder(self.conn, wo["id"], rm["id"], wh["id"], 5.0, lot_no="", actor="wh")
        self.assertEqual(res_span["qty"], -5.0)
        self.assertEqual([(m["lot_no"], m["qty"]) for m in res_span["moves"]],
                         [(None, -2.0), ("LOT-FRZ-2", -1.0), ("LOT-FRZ-3", -2.0)])
        lots_after = {l["lot_no"]: l["qty"] for l in stock.lot_balances(self.conn, rm["id"], wh["id"])}
        self.assertEqual(lots_after, {"LOT-FRZ-1": 10.0, "LOT-FRZ-3": 3.0})
        self.assertEqual(stock.balance(self.conn, rm["id"], wh["id"]), 13.0)

    def test_fix_d13_auto_backup_same_second_no_offsite_clobber(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "live.db"
            bdir = root / "backups"
            offsite = root / "offsite"
            conn = db.connect(db_path)
            try:
                db.init_db(conn)
                mdm.create_item(conn, "BK-D13", "备份件", kind="raw", actor="admin")
            finally:
                conn.close()

            fixed_now = datetime(2026, 11, 27, 12, 9, 18, 123456)

            class _FrozenDatetime(datetime):
                @classmethod
                def now(cls, tz=None):
                    return fixed_now

            names: list[str] = []
            with patch.object(backup, "datetime", _FrozenDatetime):
                for _ in range(3):
                    rec = backup.run_auto_backup(db_path, bdir, offsite_dir=offsite, keep=1, actor="auto")
                    self.assertEqual(rec["ok"], 1, rec["detail"])
                    self.assertIsNotNone(backup._AUTO_BACKUP_NAME_RE.match(rec["filename"]))
                    self.assertIsNotNone(backup._VALID_BACKUP_NAME_RE.match(rec["filename"]))
                    names.append(rec["filename"])

            self.assertEqual(len(set(names)), 3)
            local_files = sorted(p.name for p in bdir.iterdir() if p.is_file() and p.name.startswith("auto-"))
            offsite_files = sorted(p.name for p in offsite.iterdir() if p.is_file())
            self.assertEqual(len(local_files), 1)
            self.assertEqual(local_files[0], names[-1])
            self.assertEqual(offsite_files, sorted(names))


class TestFixRound2DataLayer(BaseDataTest):
    """Regression tests for Round 2 P0 data-layer fixes FIX2-D1 through FIX2-D4."""

    def _account_net_balance(self, account_code: str) -> int:
        row = self.conn.execute(
            """
            SELECT COALESCE(SUM(l.debit_cents - l.credit_cents), 0) AS net
            FROM fin_voucher_lines l
            JOIN fin_vouchers v ON v.id = l.voucher_id
            WHERE l.account_code = ? AND l.deleted_at IS NULL AND v.deleted_at IS NULL
            """,
            (account_code,),
        ).fetchone()
        return int(row["net"] or 0)

    def test_fix2_d1_cancel_payment_mirrors_original_voucher_lines(self) -> None:
        wh = mdm.create_warehouse(self.conn, "WH-R2D1", "主仓", actor="admin")
        cus = mdm.create_partner(self.conn, "customer", "C-R2D1", "客户R2D1", actor="admin")
        sup = mdm.create_partner(self.conn, "supplier", "S-R2D1", "供应R2D1", actor="admin")
        fg = mdm.create_item(self.conn, "FG-R2D1", "成品R2D1", kind="finished", actor="admin")
        rm = mdm.create_item(self.conn, "RM-R2D1", "原料R2D1", kind="raw", actor="admin")
        stock.post_move(self.conn, "in_prod", fg["id"], wh["id"], 10.0, actor="wh")

        # Create AR = 100 cents
        so = sales.create_order(self.conn, cus["id"], actor="sales")
        sl = sales.add_line(self.conn, so["id"], fg["id"], qty=1.0, price_cents=100, actor="sales")
        sales.transition(self.conn, so["id"], "confirmed", actor="sales")
        sales.transition(self.conn, so["id"], "planned", actor="planner")
        dn = sales.create_delivery(self.conn, so["id"], wh["id"], actor="sales")
        sales.add_delivery_line(self.conn, dn["id"], fg["id"], qty=1.0, sales_line_id=sl["id"], actor="sales")
        sales.post_delivery(self.conn, dn["id"], wh["id"], actor="sales")
        ar = finance.list_receivables(self.conn)[0]

        # Create AP = 100 cents
        po = purchase.create_order(self.conn, sup["id"], actor="pur")
        pl = purchase.add_line(self.conn, po["id"], rm["id"], qty=1.0, price_cents=100, actor="pur")
        purchase.transition(self.conn, po["id"], "ordered", actor="pur")
        purchase.receive(self.conn, pl["id"], 1.0, wh["id"], actor="wh")
        ap = finance.list_payables(self.conn)[0]

        # Case 1: legacy cash receipt (method='cash') whose original PV booked 1002
        ts = db.now_iso()
        cur = self.conn.execute(
            """
            INSERT INTO fin_payments (no, kind, partner_id, amount_cents, method, pay_date,
                                      memo, status, created_at, updated_at)
            VALUES ('RC-LEGACY-001', 'receipt', ?, 100, 'cash', ?, '旧现金收款', 'posted', ?, ?)
            """,
            (cus["id"], db.today_iso(), ts, ts),
        )
        legacy_rc_id = int(cur.lastrowid)
        self.conn.execute(
            """
            INSERT INTO fin_payment_links (payment_id, target_type, target_id, amount_cents, created_at, updated_at)
            VALUES (?, 'receivable', ?, 100, ?, ?)
            """,
            (legacy_rc_id, ar["id"], ts, ts),
        )
        finance.refresh_status(self.conn, "receivable", ar["id"])
        finance.post_voucher(
            self.conn,
            db.today_iso(),
            "旧收款 RC-LEGACY-001",
            [("1002", 100, 0, "银行存款"), ("1122", 0, 100, "应收账款")],
            source_type="payment",
            source_id=legacy_rc_id,
            actor="mgr",
        )
        finance.cancel_payment(self.conn, legacy_rc_id, actor="mgr")
        void_rc = self.conn.execute(
            "SELECT id FROM fin_vouchers WHERE source_type='payment_void' AND source_id=?",
            (legacy_rc_id,),
        ).fetchone()
        void_rc_lines = finance.get_voucher(self.conn, void_rc["id"])["lines"]
        self.assertEqual(
            [(l["account_code"], l["debit_cents"], l["credit_cents"]) for l in void_rc_lines],
            [("1122", 100, 0), ("1002", 0, 100)],
        )
        self.assertEqual(self._account_net_balance("1001"), 0)
        self.assertEqual(self._account_net_balance("1002"), 0)
        self.assertEqual(finance.get_receivable(self.conn, ar["id"])["status"], "open")

        # Case 2: legacy cash payment (method='cash') whose original PV booked 1002
        cur = self.conn.execute(
            """
            INSERT INTO fin_payments (no, kind, partner_id, amount_cents, method, pay_date,
                                      memo, status, created_at, updated_at)
            VALUES ('PY-LEGACY-001', 'payment', ?, 100, 'cash', ?, '旧现金付款', 'posted', ?, ?)
            """,
            (sup["id"], db.today_iso(), ts, ts),
        )
        legacy_py_id = int(cur.lastrowid)
        self.conn.execute(
            """
            INSERT INTO fin_payment_links (payment_id, target_type, target_id, amount_cents, created_at, updated_at)
            VALUES (?, 'payable', ?, 100, ?, ?)
            """,
            (legacy_py_id, ap["id"], ts, ts),
        )
        finance.refresh_status(self.conn, "payable", ap["id"])
        finance.post_voucher(
            self.conn,
            db.today_iso(),
            "旧付款 PY-LEGACY-001",
            [("2202", 100, 0, "应付账款"), ("1002", 0, 100, "银行存款")],
            source_type="payment",
            source_id=legacy_py_id,
            actor="mgr",
        )
        finance.cancel_payment(self.conn, legacy_py_id, actor="mgr")
        void_py = self.conn.execute(
            "SELECT id FROM fin_vouchers WHERE source_type='payment_void' AND source_id=?",
            (legacy_py_id,),
        ).fetchone()
        void_py_lines = finance.get_voucher(self.conn, void_py["id"])["lines"]
        self.assertEqual(
            [(l["account_code"], l["debit_cents"], l["credit_cents"]) for l in void_py_lines],
            [("1002", 100, 0), ("2202", 0, 100)],
        )
        self.assertEqual(self._account_net_balance("1001"), 0)
        self.assertEqual(self._account_net_balance("1002"), 0)

        # Case 3: new cash (1001) and new bank (1002) settlements both zero out after cancel
        new_cash = finance.settle_receivable(self.conn, ar["id"], 100, method="cash", actor="mgr")
        self.assertEqual(self._account_net_balance("1001"), 100)
        self.assertEqual(self._account_net_balance("1002"), 0)
        finance.cancel_payment(self.conn, new_cash["id"], actor="mgr")
        self.assertEqual(self._account_net_balance("1001"), 0)
        self.assertEqual(self._account_net_balance("1002"), 0)

        new_bank = finance.settle_receivable(self.conn, ar["id"], 100, method="bank", actor="mgr")
        self.assertEqual(self._account_net_balance("1001"), 0)
        self.assertEqual(self._account_net_balance("1002"), 100)
        finance.cancel_payment(self.conn, new_bank["id"], actor="mgr")
        self.assertEqual(self._account_net_balance("1001"), 0)
        self.assertEqual(self._account_net_balance("1002"), 0)

    def test_fix2_d2_accrue_receivable_requires_posted_and_matching_sales_line(self) -> None:
        wh = mdm.create_warehouse(self.conn, "WH-R2D2", "成品仓", actor="admin")
        cus = mdm.create_partner(self.conn, "customer", "C-R2D2", "客户R2D2", actor="admin")
        fg1 = mdm.create_item(self.conn, "FG-R2D2-1", "成品一", kind="finished", actor="admin")
        fg2 = mdm.create_item(self.conn, "FG-R2D2-2", "成品二", kind="finished", actor="admin")
        stock.post_move(self.conn, "in_prod", fg1["id"], wh["id"], 10.0, actor="wh")
        stock.post_move(self.conn, "in_prod", fg2["id"], wh["id"], 10.0, actor="wh")

        # Case 1: draft delivery with valid sales_line_id must be rejected by accrue_receivable
        so1 = sales.create_order(self.conn, cus["id"], actor="sales")
        sl1 = sales.add_line(self.conn, so1["id"], fg1["id"], qty=1.0, price_cents=100, actor="sales")
        sl2 = sales.add_line(self.conn, so1["id"], fg2["id"], qty=1.0, price_cents=100, actor="sales")
        sales.transition(self.conn, so1["id"], "confirmed", actor="sales")
        sales.transition(self.conn, so1["id"], "planned", actor="planner")
        dn = sales.create_delivery(self.conn, so1["id"], wh["id"], actor="sales")
        sales.add_delivery_line(self.conn, dn["id"], fg1["id"], qty=1.0, sales_line_id=sl1["id"], actor="sales")
        with self.assertRaises(ValueError):
            finance.accrue_receivable(self.conn, dn["id"], actor="sales")
        self.assertEqual(finance.list_receivables(self.conn), [])

        # Adding line 2 and posting accrues full 200 cents (not locked at 100)
        sales.add_delivery_line(self.conn, dn["id"], fg2["id"], qty=1.0, sales_line_id=sl2["id"], actor="sales")
        sales.post_delivery(self.conn, dn["id"], wh["id"], actor="sales")
        ars = finance.list_receivables(self.conn)
        self.assertEqual(len(ars), 1)
        self.assertEqual(ars[0]["amount_cents"], 200)
        # Idempotent on already-accrued posted delivery
        self.assertIsNone(finance.accrue_receivable(self.conn, dn["id"], actor="sales"))

        # Case 2: cancelled delivery rejected
        so2 = sales.create_order(self.conn, cus["id"], actor="sales")
        so2_sl1 = sales.add_line(self.conn, so2["id"], fg1["id"], qty=2.0, price_cents=100, actor="sales")
        so2_sl2 = sales.add_line(self.conn, so2["id"], fg2["id"], qty=2.0, price_cents=150, actor="sales")
        sales.transition(self.conn, so2["id"], "confirmed", actor="sales")
        sales.transition(self.conn, so2["id"], "planned", actor="planner")
        dn_cancel = sales.create_delivery(self.conn, so2["id"], wh["id"], actor="sales")
        sales.add_delivery_line(self.conn, dn_cancel["id"], fg1["id"], qty=1.0, sales_line_id=so2_sl1["id"], actor="sales")
        sales.cancel_delivery(self.conn, dn_cancel["id"], actor="sales")
        with self.assertRaises(ValueError):
            finance.accrue_receivable(self.conn, dn_cancel["id"], actor="sales")

        # Case 3: posted delivery with sales_line belonging to a different order -> rejected
        ts = db.now_iso()
        cur = self.conn.execute(
            """
            INSERT INTO deliveries (no, order_id, warehouse_id, status, created_at, updated_at)
            VALUES ('DN-BAD-ORD', ?, ?, 'posted', ?, ?)
            """,
            (so2["id"], wh["id"], ts, ts),
        )
        dn_bad_ord = int(cur.lastrowid)
        self.conn.execute(
            """
            INSERT INTO delivery_lines (delivery_id, sales_line_id, item_id, qty, created_at, updated_at)
            VALUES (?, ?, ?, 1.0, ?, ?)
            """,
            (dn_bad_ord, sl1["id"], fg1["id"], ts, ts),
        )
        with self.assertRaises(ValueError):
            finance.accrue_receivable(self.conn, dn_bad_ord, actor="sales")

        # Case 4: posted delivery with sales_line belonging to same order but different item -> rejected
        cur = self.conn.execute(
            """
            INSERT INTO deliveries (no, order_id, warehouse_id, status, created_at, updated_at)
            VALUES ('DN-BAD-ITEM', ?, ?, 'posted', ?, ?)
            """,
            (so2["id"], wh["id"], ts, ts),
        )
        dn_bad_item = int(cur.lastrowid)
        self.conn.execute(
            """
            INSERT INTO delivery_lines (delivery_id, sales_line_id, item_id, qty, created_at, updated_at)
            VALUES (?, ?, ?, 1.0, ?, ?)
            """,
            (dn_bad_item, so2_sl2["id"], fg1["id"], ts, ts),
        )
        with self.assertRaises(ValueError):
            finance.accrue_receivable(self.conn, dn_bad_item, actor="sales")

    def test_fix2_d3_decimal_aggregation_before_sum_in_cost_and_bi(self) -> None:
        wh = mdm.create_warehouse(self.conn, "WH-R2D3", "成本仓", actor="admin")
        rm = mdm.create_item(self.conn, "RM-R2D3", "精确料", kind="raw", actor="admin")
        fg1 = mdm.create_item(self.conn, "FG-R2D3-1", "工时测试件", kind="finished", actor="admin")
        fg2 = mdm.create_item(self.conn, "FG-R2D3-2", "BI聚合件", kind="finished", actor="admin")
        self.conn.execute("UPDATE items SET cost_cents = 50 WHERE id = ?", (rm["id"],))
        stock.post_move(self.conn, "in_purchase", rm["id"], wh["id"], 10.0, actor="wh")

        # Example 1: two labor reports 0.01h + 0.06h at 50 cents/h -> 0.07 * 50 = 3.5 -> 4 cents (not 3)
        # Also verify material net qty 0.01 + 0.06 at 50 cents -> 3.5 -> 4 cents (not 3)
        wo_labor = mes.create_work_order(self.conn, fg1["id"], qty=2.0, actor="prod")
        mes.release_work_order(self.conn, wo_labor["id"], actor="prod")
        mes.transition(self.conn, wo_labor["id"], "in_progress", actor="prod")
        stock.issue_to_workorder(self.conn, wo_labor["id"], rm["id"], wh["id"], 0.01, actor="wh")
        stock.issue_to_workorder(self.conn, wo_labor["id"], rm["id"], wh["id"], 0.06, actor="wh")
        mes.report(self.conn, wo_labor["id"], qty=1.0, hours=0.01, actor="prod")
        mes.report(self.conn, wo_labor["id"], qty=1.0, hours=0.06, actor="prod")
        with patch.object(finance, "LABOR_RATE_CENTS", 50):
            cost_labor = finance.compute_cost(self.conn, wo_labor["id"], actor="mgr")
        self.assertEqual(cost_labor["material_cents"], 4)
        self.assertEqual(cost_labor["labor_cents"], 4)

        # Example 2: two WOs for same item qty 0.01 + 0.23, total cost 3 cents -> unit 3/0.24 = 12.5 -> 13 cents (not 12)
        wo_bi_1 = mes.create_work_order(self.conn, fg2["id"], qty=0.01, actor="prod")
        mes.release_work_order(self.conn, wo_bi_1["id"], actor="prod")
        mes.transition(self.conn, wo_bi_1["id"], "in_progress", actor="prod")
        mes.report(self.conn, wo_bi_1["id"], qty=0.01, hours=0.01, actor="prod")

        wo_bi_2 = mes.create_work_order(self.conn, fg2["id"], qty=0.23, actor="prod")
        mes.release_work_order(self.conn, wo_bi_2["id"], actor="prod")
        mes.transition(self.conn, wo_bi_2["id"], "in_progress", actor="prod")
        mes.report(self.conn, wo_bi_2["id"], qty=0.23, hours=0.02, actor="prod")

        with patch.object(finance, "LABOR_RATE_CENTS", 100):
            c_bi_1 = finance.compute_cost(self.conn, wo_bi_1["id"], actor="mgr")
            c_bi_2 = finance.compute_cost(self.conn, wo_bi_2["id"], actor="mgr")
        self.assertEqual(c_bi_1["total_cents"], 1)
        self.assertEqual(c_bi_2["total_cents"], 2)

        today = db.today_iso()
        rep = bi.cost_report(self.conn, today, today)
        fg2_rows = [r for r in rep["tables"][0]["rows"] if r[0] == "FG-R2D3-2"]
        self.assertEqual(len(fg2_rows), 1)
        self.assertEqual(fg2_rows[0][3], 0.24)
        self.assertEqual(fg2_rows[0][7], 3)
        self.assertEqual(fg2_rows[0][8], 13)

    def test_fix2_d4_soft_delete_blocks_work_order_reports_and_active_work_orders(self) -> None:
        sup = mdm.create_partner(self.conn, "supplier", "S-R2D4", "委外商R2D4", actor="admin")
        fg_plain = mdm.create_item(self.conn, "FG-R2D4-P", "无路线件", kind="finished", actor="admin")
        fg_rt_int = mdm.create_item(self.conn, "FG-R2D4-I", "工序报工件", kind="finished", actor="admin")
        fg_rt_out = mdm.create_item(self.conn, "FG-R2D4-O", "委外工序件", kind="finished", actor="admin")

        # Case 1: in-progress WO with 1 report only (no moves, no cost) -> both report and WO soft-delete blocked
        wo_plain = mes.create_work_order(self.conn, fg_plain["id"], qty=5.0, actor="prod")
        mes.release_work_order(self.conn, wo_plain["id"], actor="prod")
        mes.transition(self.conn, wo_plain["id"], "in_progress", actor="prod")
        rep_res = mes.report(self.conn, wo_plain["id"], qty=1.0, hours=0.5, actor="prod")
        rep_id = rep_res["report_id"]

        with self.assertRaises(ValueError):
            db.soft_delete(self.conn, "work_order_reports", rep_id, actor="admin")
        wo_after = mes.get_work_order(self.conn, wo_plain["id"])
        self.assertEqual(wo_after["done_qty"], 1.0)
        self.assertEqual(len(wo_after["reports"]), 1)
        self.assertEqual(sum(r["qty"] for r in wo_after["reports"]), wo_after["done_qty"])

        with self.assertRaises(ValueError):
            db.soft_delete(self.conn, "work_orders", wo_plain["id"], actor="admin")

        # Case 2: routing WO where only first internal op is reported (no work_order_reports yet) -> WO soft-delete blocked
        routing.upsert_routing(self.conn, fg_rt_int["id"], "v1", actor="admin")
        routing.add_step(self.conn, fg_rt_int["id"], "粗加工", step_type="internal", actor="admin")
        routing.add_step(self.conn, fg_rt_int["id"], "精加工", step_type="internal", actor="admin")
        wo_int = mes.create_work_order(self.conn, fg_rt_int["id"], qty=5.0, actor="prod")
        mes.release_work_order(self.conn, wo_int["id"], actor="prod")
        mes.transition(self.conn, wo_int["id"], "in_progress", actor="prod")
        ops_int = mes.list_operations(self.conn, wo_int["id"])
        mes.report_operation(self.conn, wo_int["id"], ops_int[0]["id"], 1.0, actor="prod")
        with self.assertRaises(ValueError):
            db.soft_delete(self.conn, "work_orders", wo_int["id"], actor="admin")

        # Case 3: routing WO with outsource sent (out_qty > 0, done_qty == 0, no reports/moves/cost) -> WO soft-delete blocked
        routing.upsert_routing(self.conn, fg_rt_out["id"], "v1", actor="admin")
        routing.add_step(
            self.conn, fg_rt_out["id"], "电镀委外", step_type="outsource", supplier_id=sup["id"], actor="admin"
        )
        wo_out = mes.create_work_order(self.conn, fg_rt_out["id"], qty=5.0, actor="prod")
        mes.release_work_order(self.conn, wo_out["id"], actor="prod")
        mes.transition(self.conn, wo_out["id"], "in_progress", actor="prod")
        ops_out = mes.list_operations(self.conn, wo_out["id"])
        mes.send_outsource(self.conn, wo_out["id"], ops_out[0]["id"], 2.0, actor="prod")
        with self.assertRaises(ValueError):
            db.soft_delete(self.conn, "work_orders", wo_out["id"], actor="admin")

        # Case 4: clean WO with routing snapshot but zero progress/reports/moves/cost is still soft-deletable
        wo_clean = mes.create_work_order(self.conn, fg_rt_int["id"], qty=5.0, actor="prod")
        mes.delete_work_order(self.conn, wo_clean["id"], actor="admin")
        self.assertIsNone(mes.get_work_order(self.conn, wo_clean["id"]))


if __name__ == "__main__":
    unittest.main()
