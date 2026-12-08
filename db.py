"""Database connection, schema initialization, transaction and soft-delete helpers."""

from __future__ import annotations

import math
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Iterator

DEFAULT_DB_PATH = "mfg.db"

_TX_DEPTH: dict[int, int] = {}

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    entity TEXT NOT NULL,
    entity_id INTEGER,
    before_json TEXT,
    after_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    spec TEXT NOT NULL DEFAULT '',
    material TEXT NOT NULL DEFAULT '',
    unit TEXT NOT NULL DEFAULT 'pcs',
    kind TEXT NOT NULL CHECK(kind IN ('raw', 'semi', 'finished')),
    drawing_no TEXT NOT NULL DEFAULT '',
    drawing_version TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    safety_stock INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS boms (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL REFERENCES items(id),
    version TEXT NOT NULL DEFAULT 'v1',
    status TEXT NOT NULL DEFAULT 'active',
    note TEXT NOT NULL DEFAULT '',
    submitted_by TEXT NOT NULL DEFAULT '',
    decided_by TEXT NOT NULL DEFAULT '',
    decided_at TEXT,
    decision_note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS bom_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bom_id INTEGER NOT NULL REFERENCES boms(id),
    component_item_id INTEGER NOT NULL REFERENCES items(id),
    qty_per REAL NOT NULL,
    loss_rate REAL NOT NULL DEFAULT 0.0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS partners (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK(kind IN ('customer', 'supplier', 'both')),
    code TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    contact TEXT NOT NULL DEFAULT '',
    phone TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS warehouses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS sales_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    no TEXT NOT NULL UNIQUE,
    customer_id INTEGER NOT NULL REFERENCES partners(id),
    order_date TEXT NOT NULL,
    due_date TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'draft' CHECK(status IN ('draft', 'confirmed', 'planned', 'shipped', 'closed', 'cancelled')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS sales_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER NOT NULL REFERENCES sales_orders(id),
    item_id INTEGER NOT NULL REFERENCES items(id),
    qty REAL NOT NULL,
    price_cents INTEGER NOT NULL DEFAULT 0,
    shipped_qty REAL NOT NULL DEFAULT 0.0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS prod_plans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    no TEXT NOT NULL UNIQUE,
    sales_order_id INTEGER REFERENCES sales_orders(id),
    item_id INTEGER NOT NULL REFERENCES items(id),
    qty REAL NOT NULL,
    start_date TEXT NOT NULL DEFAULT '',
    due_date TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'draft' CHECK(status IN ('draft', 'released', 'done')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS mrp_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id INTEGER NOT NULL REFERENCES prod_plans(id),
    bom_id INTEGER REFERENCES boms(id),
    bom_version TEXT NOT NULL DEFAULT '',
    run_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS mrp_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES mrp_runs(id),
    item_id INTEGER NOT NULL REFERENCES items(id),
    gross REAL NOT NULL,
    on_hand REAL NOT NULL,
    shortage REAL NOT NULL,
    suggested_purchase REAL NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS purchase_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    no TEXT NOT NULL UNIQUE,
    supplier_id INTEGER NOT NULL REFERENCES partners(id),
    order_date TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft' CHECK(status IN ('draft', 'ordered', 'partial', 'received', 'cancelled')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS purchase_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER NOT NULL REFERENCES purchase_orders(id),
    item_id INTEGER NOT NULL REFERENCES items(id),
    qty REAL NOT NULL,
    price_cents INTEGER NOT NULL DEFAULT 0,
    received_qty REAL NOT NULL DEFAULT 0.0,
    returned_qty REAL NOT NULL DEFAULT 0.0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS purchase_returns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    no TEXT NOT NULL UNIQUE,
    order_id INTEGER NOT NULL REFERENCES purchase_orders(id),
    case_id INTEGER REFERENCES cases(id),
    return_date TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    total_cents INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'posted',
    void_reason TEXT NOT NULL DEFAULT '',
    voided_by TEXT NOT NULL DEFAULT '',
    voided_at TEXT,
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS purchase_return_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    return_id INTEGER NOT NULL REFERENCES purchase_returns(id),
    po_line_id INTEGER NOT NULL REFERENCES purchase_lines(id),
    item_id INTEGER NOT NULL REFERENCES items(id),
    warehouse_id INTEGER NOT NULL REFERENCES warehouses(id),
    lot_no TEXT,
    qty REAL NOT NULL,
    price_cents INTEGER NOT NULL DEFAULT 0,
    amount_cents INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS stock_moves (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    no TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL CHECK(kind IN ('in_purchase', 'in_prod', 'out_ship', 'out_prod', 'out_purchase', 'adjust')),
    item_id INTEGER NOT NULL REFERENCES items(id),
    warehouse_id INTEGER NOT NULL REFERENCES warehouses(id),
    qty REAL NOT NULL,
    lot_no TEXT,
    ref_type TEXT NOT NULL DEFAULT '',
    ref_id INTEGER,
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS stock_balances (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL REFERENCES items(id),
    warehouse_id INTEGER NOT NULL REFERENCES warehouses(id),
    qty REAL NOT NULL DEFAULT 0.0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT,
    UNIQUE(item_id, warehouse_id)
);

CREATE TABLE IF NOT EXISTS stock_freezes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL REFERENCES items(id),
    warehouse_id INTEGER NOT NULL REFERENCES warehouses(id),
    lot_no TEXT,
    qty REAL NOT NULL CHECK(qty > 0),
    status TEXT NOT NULL DEFAULT 'frozen' CHECK(status IN ('frozen', 'released', 'scrapped')),
    ref_type TEXT NOT NULL DEFAULT '',
    ref_id INTEGER,
    frozen_by TEXT NOT NULL DEFAULT '',
    frozen_at TEXT NOT NULL,
    released_by TEXT,
    released_at TEXT,
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS inspections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    no TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL CHECK(kind IN ('iqc', 'ipqc', 'fqc')),
    ref_type TEXT NOT NULL DEFAULT '',
    ref_id INTEGER,
    item_id INTEGER NOT NULL REFERENCES items(id),
    qty REAL NOT NULL,
    result TEXT NOT NULL CHECK(result IN ('pass', 'fail')),
    inspector TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS cases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    no TEXT NOT NULL UNIQUE,
    source_inspection_id INTEGER REFERENCES inspections(id),
    source_return_id INTEGER REFERENCES purchase_returns(id),
    title TEXT NOT NULL,
    ring INTEGER NOT NULL DEFAULT 1 CHECK(ring BETWEEN 1 AND 8),
    status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open', 'closed')),
    owner TEXT NOT NULL,
    cost_cents INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS case_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id INTEGER NOT NULL REFERENCES cases(id),
    ring INTEGER NOT NULL CHECK(ring BETWEEN 1 AND 8),
    note TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL,
    at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS todos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_role TEXT NOT NULL,
    title TEXT NOT NULL,
    ref_type TEXT NOT NULL DEFAULT '',
    ref_id INTEGER,
    ref_key TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open', 'done')),
    created_at TEXT NOT NULL,
    done_at TEXT,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK(kind IN ('leave', 'expense', 'purchase', 'general')),
    applicant TEXT NOT NULL,
    title TEXT NOT NULL,
    amount_cents INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'approved', 'rejected')),
    approver TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    to_role TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    ref_type TEXT NOT NULL DEFAULT '',
    ref_id INTEGER,
    is_read INTEGER NOT NULL DEFAULT 0 CHECK(is_read IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS work_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    no TEXT NOT NULL UNIQUE,
    plan_id INTEGER REFERENCES prod_plans(id),
    item_id INTEGER NOT NULL REFERENCES items(id),
    qty REAL NOT NULL,
    done_qty REAL NOT NULL DEFAULT 0.0,
    assignee TEXT,
    status TEXT NOT NULL DEFAULT 'draft' CHECK(status IN ('draft', 'released', 'in_progress', 'completed', 'cancelled')),
    drawing_no_snapshot TEXT NOT NULL DEFAULT '',
    drawing_version_snapshot TEXT NOT NULL DEFAULT '',
    routing_version TEXT NOT NULL DEFAULT '',
    bom_id INTEGER REFERENCES boms(id),
    bom_version TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS work_order_bom_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    wo_id INTEGER NOT NULL REFERENCES work_orders(id),
    component_item_id INTEGER NOT NULL REFERENCES items(id),
    qty_per REAL NOT NULL,
    loss_rate REAL NOT NULL DEFAULT 0.0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

-- 在制工单用料变更（v2.1）：锁死的快照也得留个有痕迹的出口。
CREATE TABLE IF NOT EXISTS work_order_bom_changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    wo_id INTEGER NOT NULL REFERENCES work_orders(id),
    item_id INTEGER NOT NULL REFERENCES items(id),
    action TEXT NOT NULL CHECK(action IN ('add', 'update', 'remove')),
    old_qty_per REAL NOT NULL DEFAULT 0.0,
    new_qty_per REAL NOT NULL DEFAULT 0.0,
    old_loss_rate REAL NOT NULL DEFAULT 0.0,
    new_loss_rate REAL NOT NULL DEFAULT 0.0,
    reason TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

-- 工单数量变更（v2.4）：数量填错了也得能改，改过要留下从多少到多少。
CREATE TABLE IF NOT EXISTS work_order_qty_changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    wo_id INTEGER NOT NULL REFERENCES work_orders(id),
    old_qty REAL NOT NULL DEFAULT 0.0,
    new_qty REAL NOT NULL DEFAULT 0.0,
    reason TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS routings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL REFERENCES items(id),
    version TEXT NOT NULL DEFAULT 'v1',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS routing_steps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    routing_id INTEGER NOT NULL REFERENCES routings(id),
    seq INTEGER NOT NULL,
    name TEXT NOT NULL,
    step_type TEXT NOT NULL DEFAULT 'internal' CHECK(step_type IN ('internal', 'outsource')),
    supplier_id INTEGER REFERENCES partners(id),
    std_minutes REAL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS wo_operations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    wo_id INTEGER NOT NULL REFERENCES work_orders(id),
    seq INTEGER NOT NULL,
    name TEXT NOT NULL,
    step_type TEXT NOT NULL CHECK(step_type IN ('internal', 'outsource')),
    supplier_id INTEGER REFERENCES partners(id),
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'in_progress', 'done')),
    done_qty REAL NOT NULL DEFAULT 0.0,
    assignee TEXT,
    started_at TEXT,
    finished_at TEXT,
    out_qty REAL NOT NULL DEFAULT 0.0,
    out_at TEXT,
    returned_qty REAL NOT NULL DEFAULT 0.0,
    returned_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS work_order_reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    work_order_id INTEGER NOT NULL REFERENCES work_orders(id),
    qty REAL NOT NULL,
    hours REAL NOT NULL DEFAULT 0.0,
    reported_date TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS equipments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    workshop TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'in_use' CHECK(status IN ('in_use', 'idle', 'maintenance', 'down')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS equipment_checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    equipment_id INTEGER NOT NULL REFERENCES equipments(id),
    check_date TEXT NOT NULL,
    result TEXT NOT NULL CHECK(result IN ('ok', 'ng')),
    note TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS repairs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    no TEXT NOT NULL UNIQUE,
    equipment_id INTEGER NOT NULL REFERENCES equipments(id),
    description TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open', 'in_progress', 'closed')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS stocktakes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    no TEXT NOT NULL UNIQUE,
    warehouse_id INTEGER NOT NULL REFERENCES warehouses(id),
    status TEXT NOT NULL DEFAULT 'draft' CHECK(status IN ('draft', 'counted', 'adjusted', 'cancelled')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS stocktake_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    stocktake_id INTEGER NOT NULL REFERENCES stocktakes(id),
    item_id INTEGER NOT NULL REFERENCES items(id),
    book_qty REAL NOT NULL,
    counted_qty REAL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT,
    UNIQUE(stocktake_id, item_id)
);

CREATE TABLE IF NOT EXISTS quotations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    no TEXT NOT NULL UNIQUE,
    customer_id INTEGER NOT NULL REFERENCES partners(id),
    quote_date TEXT NOT NULL,
    valid_until TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'draft' CHECK(status IN ('draft', 'sent', 'accepted', 'rejected', 'expired')),
    converted_order_id INTEGER REFERENCES sales_orders(id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS quotation_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    quotation_id INTEGER NOT NULL REFERENCES quotations(id),
    item_id INTEGER NOT NULL REFERENCES items(id),
    qty REAL NOT NULL,
    price_cents INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS deliveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    no TEXT NOT NULL UNIQUE,
    order_id INTEGER NOT NULL REFERENCES sales_orders(id),
    warehouse_id INTEGER REFERENCES warehouses(id),
    status TEXT NOT NULL DEFAULT 'draft' CHECK(status IN ('draft', 'posted', 'cancelled')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS delivery_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    delivery_id INTEGER NOT NULL REFERENCES deliveries(id),
    sales_line_id INTEGER REFERENCES sales_lines(id),
    item_id INTEGER NOT NULL REFERENCES items(id),
    qty REAL NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_audit_entity ON audit_logs(entity, entity_id);
CREATE INDEX IF NOT EXISTS idx_bom_item ON boms(item_id);
CREATE INDEX IF NOT EXISTS idx_bom_lines_bom ON bom_lines(bom_id);
CREATE INDEX IF NOT EXISTS idx_sales_lines_order ON sales_lines(order_id);
CREATE INDEX IF NOT EXISTS idx_purchase_lines_order ON purchase_lines(order_id);
CREATE INDEX IF NOT EXISTS idx_stock_moves_item_wh ON stock_moves(item_id, warehouse_id);
CREATE INDEX IF NOT EXISTS idx_stock_freezes_item_wh_status ON stock_freezes(item_id, warehouse_id, status);
CREATE INDEX IF NOT EXISTS idx_stock_freezes_ref ON stock_freezes(ref_type, ref_id);
CREATE INDEX IF NOT EXISTS idx_todos_role_status ON todos(user_role, status);
CREATE INDEX IF NOT EXISTS idx_messages_role_read ON messages(to_role, is_read);
CREATE INDEX IF NOT EXISTS idx_work_orders_plan ON work_orders(plan_id);
CREATE INDEX IF NOT EXISTS idx_work_orders_status ON work_orders(status);
CREATE INDEX IF NOT EXISTS idx_work_order_reports_date ON work_order_reports(reported_date);
CREATE INDEX IF NOT EXISTS idx_equipment_checks_eq ON equipment_checks(equipment_id);
CREATE INDEX IF NOT EXISTS idx_repairs_eq_status ON repairs(equipment_id, status);
CREATE INDEX IF NOT EXISTS idx_stocktake_lines_st ON stocktake_lines(stocktake_id);
CREATE INDEX IF NOT EXISTS idx_quotation_lines_qt ON quotation_lines(quotation_id);
CREATE INDEX IF NOT EXISTS idx_deliveries_order ON deliveries(order_id);
CREATE INDEX IF NOT EXISTS idx_delivery_lines_dn ON delivery_lines(delivery_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_routings_item_active ON routings(item_id) WHERE deleted_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_routing_steps_routing ON routing_steps(routing_id, seq);
CREATE INDEX IF NOT EXISTS idx_wo_operations_wo ON wo_operations(wo_id, seq);

CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_no TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'other'
        CHECK(category IN ('drawing', 'process', 'standard', 'contract', 'other')),
    scope TEXT NOT NULL DEFAULT 'all'
        CHECK(scope IN ('all', 'manager', 'production', 'quality', 'purchase', 'warehouse', 'sales')),
    owner TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'draft' CHECK(status IN ('draft', 'released', 'obsolete')),
    current_version_id INTEGER,
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS doc_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id INTEGER NOT NULL REFERENCES documents(id),
    version_no INTEGER NOT NULL,
    file_name TEXT NOT NULL,
    stored_name TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'draft' CHECK(status IN ('draft', 'released', 'superseded')),
    uploaded_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT,
    UNIQUE(doc_id, version_no)
);

CREATE INDEX IF NOT EXISTS idx_doc_versions_doc ON doc_versions(doc_id, version_no);

CREATE TABLE IF NOT EXISTS announcements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    author TEXT NOT NULL,
    pinned INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'published' CHECK(status IN ('published', 'archived')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS leave_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    no TEXT NOT NULL UNIQUE,
    employee TEXT NOT NULL,
    leave_type TEXT NOT NULL
        CHECK(leave_type IN ('annual', 'sick', 'personal', 'compensatory', 'other')),
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    days REAL NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    approval_id INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS expense_claims (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    no TEXT NOT NULL UNIQUE,
    employee TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'other'
        CHECK(category IN ('travel', 'meal', 'supply', 'freight', 'other')),
    amount_cents INTEGER NOT NULL DEFAULT 0,
    occur_date TEXT NOT NULL,
    memo TEXT NOT NULL DEFAULT '',
    doc_id INTEGER,
    approval_id INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS fin_accounts (
    code TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('asset', 'liability', 'equity', 'revenue', 'expense')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS fin_receivables (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    no TEXT NOT NULL UNIQUE,
    partner_id INTEGER REFERENCES partners(id),
    source_type TEXT NOT NULL DEFAULT '',
    source_id INTEGER,
    source_no TEXT NOT NULL DEFAULT '',
    amount_cents INTEGER NOT NULL CHECK(amount_cents >= 0),
    paid_cents INTEGER NOT NULL DEFAULT 0 CHECK(paid_cents >= 0),
    due_date TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open'
        CHECK(status IN ('open', 'partial', 'settled', 'cancelled')),
    memo TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS fin_payables (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    no TEXT NOT NULL UNIQUE,
    partner_id INTEGER REFERENCES partners(id),
    source_type TEXT NOT NULL DEFAULT '',
    source_id INTEGER,
    source_no TEXT NOT NULL DEFAULT '',
    amount_cents INTEGER NOT NULL CHECK(amount_cents >= 0),
    paid_cents INTEGER NOT NULL DEFAULT 0 CHECK(paid_cents >= 0),
    due_date TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open'
        CHECK(status IN ('open', 'partial', 'settled', 'cancelled')),
    memo TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS fin_payments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    no TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL CHECK(kind IN ('receipt', 'payment')),
    partner_id INTEGER REFERENCES partners(id),
    amount_cents INTEGER NOT NULL CHECK(amount_cents > 0),
    method TEXT NOT NULL DEFAULT 'bank' CHECK(method IN ('bank', 'cash')),
    pay_date TEXT NOT NULL,
    memo TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'posted' CHECK(status IN ('posted', 'cancelled')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS fin_payment_links (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    payment_id INTEGER NOT NULL REFERENCES fin_payments(id),
    target_type TEXT NOT NULL CHECK(target_type IN ('receivable', 'payable')),
    target_id INTEGER NOT NULL,
    amount_cents INTEGER NOT NULL CHECK(amount_cents > 0),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS fin_vouchers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    no TEXT NOT NULL UNIQUE,
    voucher_date TEXT NOT NULL,
    memo TEXT NOT NULL DEFAULT '',
    source_type TEXT NOT NULL DEFAULT '',
    source_id INTEGER,
    status TEXT NOT NULL DEFAULT 'posted' CHECK(status IN ('posted', 'void')),
    total_debit_cents INTEGER NOT NULL DEFAULT 0,
    total_credit_cents INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS fin_voucher_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    voucher_id INTEGER NOT NULL REFERENCES fin_vouchers(id),
    account_code TEXT NOT NULL REFERENCES fin_accounts(code),
    debit_cents INTEGER NOT NULL DEFAULT 0 CHECK(debit_cents >= 0),
    credit_cents INTEGER NOT NULL DEFAULT 0 CHECK(credit_cents >= 0),
    memo TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS fin_costs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    work_order_id INTEGER NOT NULL REFERENCES work_orders(id),
    material_cents INTEGER NOT NULL DEFAULT 0,
    labor_cents INTEGER NOT NULL DEFAULT 0,
    overhead_cents INTEGER NOT NULL DEFAULT 0,
    total_cents INTEGER NOT NULL DEFAULT 0,
    unit_cost_cents INTEGER NOT NULL DEFAULT 0,
    qty REAL NOT NULL DEFAULT 0.0,
    computed_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_fin_ar_status ON fin_receivables(status, due_date);
CREATE INDEX IF NOT EXISTS idx_fin_ap_status ON fin_payables(status, due_date);
CREATE INDEX IF NOT EXISTS idx_fin_payment_links_pay ON fin_payment_links(payment_id);
CREATE INDEX IF NOT EXISTS idx_fin_payment_links_target ON fin_payment_links(target_type, target_id);
CREATE INDEX IF NOT EXISTS idx_fin_voucher_lines_v ON fin_voucher_lines(voucher_id);
CREATE INDEX IF NOT EXISTS idx_fin_costs_wo ON fin_costs(work_order_id);

CREATE TABLE IF NOT EXISTS import_file_hashes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT 'system',
    created_count INTEGER NOT NULL DEFAULT 0,
    imported_at TEXT NOT NULL,
    UNIQUE(kind, content_hash)
);
"""

_ALLOWED_TABLES = frozenset({
    "items",
    "boms",
    "bom_lines",
    "partners",
    "warehouses",
    "sales_orders",
    "sales_lines",
    "prod_plans",
    "mrp_runs",
    "mrp_lines",
    "purchase_orders",
    "purchase_lines",
    "purchase_returns",
    "stock_moves",
    "stock_balances",
    "stock_freezes",
    "inspections",
    "cases",
    "case_events",
    "todos",
    "approvals",
    "messages",
    "work_orders",
    "work_order_reports",
    "routings",
    "routing_steps",
    "wo_operations",
    "equipments",
    "equipment_checks",
    "repairs",
    "stocktakes",
    "stocktake_lines",
    "quotations",
    "quotation_lines",
    "deliveries",
    "delivery_lines",
    "fin_accounts",
    "fin_receivables",
    "fin_payables",
    "fin_payments",
    "fin_payment_links",
    "fin_vouchers",
    "fin_voucher_lines",
    "fin_costs",
    "documents",
    "doc_versions",
    "announcements",
    "leave_requests",
    "expense_claims",
})


def now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def today_iso() -> str:
    """Return current local date in YYYY-MM-DD format."""
    return datetime.now().strftime("%Y-%m-%d")


def round_qty(value: float | int | Decimal) -> float:
    """Lock quantity precision to 2 decimal places using half-up rounding."""
    if value is None or isinstance(value, bool):
        raise ValueError("Invalid quantity")
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("Quantity must be finite")
        dec = value
    else:
        f = float(value)
        if not math.isfinite(f):
            raise ValueError("Quantity must be finite")
        try:
            dec = Decimal(str(f))
        except InvalidOperation as exc:
            raise ValueError("Invalid quantity") from exc
    quantized = dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    result = float(quantized)
    return 0.0 if result == 0.0 else result


def validate_cents(value: int) -> int:
    """Validate integer cents amount."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("Amount in cents must be an integer")
    if value < 0:
        raise ValueError("Amount in cents cannot be negative")
    return value


def calc_line_total_cents(qty: float | int | Decimal, price_cents: int) -> int:
    """Calculate integer cents for an order line using exact Decimal half-up rounding.

    Shared by both detail and list queries across sales and purchase modules so
    totals are strictly consistent (ROUND_HALF_UP / 标准四舍五入).
    """
    qty_dec = Decimal(str(round_qty(qty)))
    price_dec = Decimal(validate_cents(int(price_cents)))
    return int((qty_dec * price_dec).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def connect(db_path: str | Path | None = None) -> sqlite3.Connection:
    """Connect to the SQLite database with foreign keys and Row factory enabled."""
    if db_path is None:
        resolved = os.environ.get("MFG_DB_PATH", DEFAULT_DB_PATH)
    else:
        resolved = str(db_path)
    conn = sqlite3.connect(resolved)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    if resolved != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
    return conn


def ensure_column(
    conn: sqlite3.Connection,
    table: str,
    column: str,
    ddl_type: str,
) -> bool:
    """Idempotently add a column to an existing table if missing.

    Returns True when the column was added, False if it already existed.
    """
    if table not in _ALLOWED_TABLES:
        raise ValueError(f"Unsupported table: {table}")
    if not column or not all(ch.isalnum() or ch == "_" for ch in column) or column[0].isdigit():
        raise ValueError(f"Invalid column name: {column}")
    ddl = str(ddl_type or "").strip()
    if not ddl:
        raise ValueError("ddl_type is required")

    existing = {
        row["name"]
        for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
    }
    if column in existing:
        return False
    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
    return True


def _ensure_stock_move_kinds(conn: sqlite3.Connection) -> None:
    """让老库的 stock_moves 也接受新增的移动类型。

    kind 的合法值写死在建表语句的 CHECK 里，ADD COLUMN 改不了，只能重建表。
    当前只为 'out_purchase'（采购退货出库）做过一次：建新表 → 搬数据 → 换名 →
    重建索引。搬移前后行数必须一致，不一致整笔回滚，宁可启动失败也不留半张表。
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'stock_moves'"
    ).fetchone()
    if row is None or "out_purchase" in str(row[0] or ""):
        return

    before = conn.execute("SELECT COUNT(*) FROM stock_moves").fetchone()[0]
    with atomic(conn):
        conn.execute(
            """
            CREATE TABLE stock_moves_v16 (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                no TEXT NOT NULL UNIQUE,
                kind TEXT NOT NULL CHECK(kind IN ('in_purchase', 'in_prod', 'out_ship',
                                                  'out_prod', 'out_purchase', 'adjust')),
                item_id INTEGER NOT NULL REFERENCES items(id),
                warehouse_id INTEGER NOT NULL REFERENCES warehouses(id),
                qty REAL NOT NULL,
                lot_no TEXT,
                ref_type TEXT NOT NULL DEFAULT '',
                ref_id INTEGER,
                note TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                deleted_at TEXT
            )
            """
        )
        conn.execute(
            """
            INSERT INTO stock_moves_v16 (
                id, no, kind, item_id, warehouse_id, qty, lot_no, ref_type, ref_id,
                note, created_at, updated_at, deleted_at
            )
            SELECT id, no, kind, item_id, warehouse_id, qty, lot_no, ref_type, ref_id,
                   note, created_at, updated_at, deleted_at
            FROM stock_moves
            """
        )
        moved = conn.execute("SELECT COUNT(*) FROM stock_moves_v16").fetchone()[0]
        if moved != before:
            raise ValueError(
                f"stock_moves 重建失败：搬移 {moved} 行，原表 {before} 行"
            )
        conn.execute("DROP TABLE stock_moves")
        conn.execute("ALTER TABLE stock_moves_v16 RENAME TO stock_moves")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_stock_moves_lot "
            "ON stock_moves(item_id, warehouse_id, lot_no)"
        )


def _ensure_single_active_bom(conn: sqlite3.Connection) -> None:
    """一个物料只留一版「生效」的 BOM。

    v1.9 之前没有状态列，一个物料可能建过好几版、全都算数；而 get_latest_bom
    一直只取 id 最大的那份，其余其实从没被用过。补状态列时把它们标成
    superseded，页面上的版本历史才和实际发生过的事一致。
    """
    rows = conn.execute(
        "SELECT item_id, MAX(id) AS keep FROM boms"
        " WHERE status = 'active' AND deleted_at IS NULL"
        " GROUP BY item_id HAVING COUNT(*) > 1"
    ).fetchall()
    for row in rows:
        conn.execute(
            "UPDATE boms SET status = 'superseded'"
            " WHERE item_id = ? AND status = 'active' AND id <> ? AND deleted_at IS NULL",
            (row["item_id"], row["keep"]),
        )


def _migrate_schema(conn: sqlite3.Connection) -> None:
    """Apply idempotent schema migrations for older databases."""
    ensure_column(conn, "mrp_runs", "bom_id", "INTEGER REFERENCES boms(id)")
    ensure_column(conn, "mrp_runs", "bom_version", "TEXT NOT NULL DEFAULT ''")
    ensure_column(conn, "items", "safety_stock", "INTEGER NOT NULL DEFAULT 0")
    ensure_column(conn, "items", "cost_cents", "INTEGER NOT NULL DEFAULT 0")
    ensure_column(conn, "items", "drawing_version", "TEXT NOT NULL DEFAULT ''")
    ensure_column(conn, "stock_moves", "lot_no", "TEXT")
    ensure_column(conn, "sales_lines", "shipped_qty", "REAL NOT NULL DEFAULT 0.0")
    ensure_column(conn, "purchase_lines", "returned_qty", "REAL NOT NULL DEFAULT 0.0")
    ensure_column(conn, "work_orders", "drawing_no_snapshot", "TEXT NOT NULL DEFAULT ''")
    ensure_column(conn, "work_orders", "drawing_version_snapshot", "TEXT NOT NULL DEFAULT ''")
    ensure_column(conn, "work_orders", "routing_version", "TEXT NOT NULL DEFAULT ''")
    ensure_column(conn, "work_orders", "bom_id", "INTEGER REFERENCES boms(id)")
    ensure_column(conn, "work_orders", "bom_version", "TEXT NOT NULL DEFAULT ''")
    # BOM 变更审批（v1.9）：老库的 BOM 全部视为已生效，行为与改版前一致。
    ensure_column(conn, "boms", "status", "TEXT NOT NULL DEFAULT 'active'")
    ensure_column(conn, "boms", "note", "TEXT NOT NULL DEFAULT ''")
    ensure_column(conn, "boms", "submitted_by", "TEXT NOT NULL DEFAULT ''")
    ensure_column(conn, "boms", "decided_by", "TEXT NOT NULL DEFAULT ''")
    ensure_column(conn, "boms", "decided_at", "TEXT")
    ensure_column(conn, "boms", "decision_note", "TEXT NOT NULL DEFAULT ''")
    # 采购退货挂质量案件（v2.0）：案件知道自己是被哪张退货单提出来的。
    ensure_column(conn, "cases", "source_return_id", "INTEGER REFERENCES purchase_returns(id)")
    # 待办业务键（v2.2）：同一工单同一物料的用料变更只该有一条未结待办，
    # 反复调参不该把仓库的待办列表刷成十条。空串 = 老待办，行为不变。
    ensure_column(conn, "todos", "ref_key", "TEXT NOT NULL DEFAULT ''")
    # 从案件反向开退货（v2.3）：退货单记「这张单是处理哪个案子的」。
    # 与 cases.source_return_id（案件由退货触发）方向相反，各记各的。
    ensure_column(conn, "purchase_returns", "case_id", "INTEGER REFERENCES cases(id)")
    # 退货单作废（v2.5）：退错了要能撤回，但只能标记、不能删——号要给供应商对账，
    # 谁在什么时候为什么撤的，也得留得住。老单一律视为已过账。
    ensure_column(conn, "purchase_returns", "status", "TEXT NOT NULL DEFAULT 'posted'")
    ensure_column(conn, "purchase_returns", "void_reason", "TEXT NOT NULL DEFAULT ''")
    ensure_column(conn, "purchase_returns", "voided_by", "TEXT NOT NULL DEFAULT ''")
    ensure_column(conn, "purchase_returns", "voided_at", "TEXT")
    _ensure_single_active_bom(conn)
    _ensure_stock_move_kinds(conn)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_stock_moves_lot ON stock_moves(item_id, warehouse_id, lot_no)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_return_lines_po_line ON purchase_return_lines(po_line_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_wo_bom_lines_wo ON work_order_bom_lines(wo_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_cases_source_return ON cases(source_return_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_wo_bom_changes_wo ON work_order_bom_changes(wo_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_wo_qty_changes_wo ON work_order_qty_changes(wo_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_todos_ref_key ON todos(ref_type, ref_id, ref_key)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_purchase_returns_case ON purchase_returns(case_id)"
    )


def init_db(conn: sqlite3.Connection | str | Path | None = None) -> sqlite3.Connection | None:
    """Initialize all tables and run schema migrations.

    Accepts an existing sqlite3.Connection, a path string/Path, or None (uses default path).
    Refuses to run DDL on a connection with an active caller transaction.
    """
    owns_conn = False
    if conn is None:
        target = connect()
        owns_conn = True
    elif isinstance(conn, (str, Path)):
        target = connect(conn)
        owns_conn = True
    else:
        if conn.in_transaction:
            raise ValueError("Cannot run init_db while a transaction is active")
        target = conn
        target.row_factory = sqlite3.Row
        target.execute("PRAGMA foreign_keys = ON")

    target.executescript(SCHEMA_SQL)
    _migrate_schema(target)
    target.commit()
    if owns_conn:
        target.close()
        return None
    return target


@contextmanager
def atomic(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Transaction helper that preserves caller transaction ownership.

    - If the connection is not currently in a transaction and depth == 0,
      starts an immediate transaction and commits/rolls it back on exit.
    - Otherwise (nested atomic or caller-owned transaction), uses a SQLite
      SAVEPOINT so only this block's changes are released or rolled back
      without committing or rolling back the caller's outer transaction.
    """
    key = id(conn)
    depth = _TX_DEPTH.get(key, 0)
    owns_tx = depth == 0 and not conn.in_transaction
    next_depth = depth + 1
    _TX_DEPTH[key] = next_depth

    if owns_tx:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.commit()
        except Exception:
            if conn.in_transaction:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
            raise
        finally:
            _TX_DEPTH.pop(key, None)
    else:
        sp_name = f"mfg_sp_{next_depth}"
        conn.execute(f"SAVEPOINT {sp_name}")
        try:
            yield conn
            conn.execute(f"RELEASE SAVEPOINT {sp_name}")
        except Exception:
            try:
                conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                conn.execute(f"RELEASE SAVEPOINT {sp_name}")
            except sqlite3.Error:
                pass
            raise
        finally:
            if depth == 0:
                _TX_DEPTH.pop(key, None)
            else:
                _TX_DEPTH[key] = depth


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    """Convert sqlite3.Row to a plain dict."""
    return dict(row) if row is not None else None


def rows_to_dicts(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    """Convert a list of sqlite3.Row objects to plain dicts."""
    return [dict(r) for r in rows]


def next_doc_no(conn: sqlite3.Connection, table: str, prefix: str, column: str = "no") -> str:
    """Generate unique document number formatted as {prefix}{YYYYMMDD}{seq:03d}.

    Automatically widens sequence digits beyond 999 (4+ digits) using numeric MAX
    to prevent lexicographical collisions. 单据号列默认叫 no；documents 表是 doc_no，
    走 column 参数，不为了统一而改掉业务上更清楚的名字。
    """
    if table not in _ALLOWED_TABLES:
        raise ValueError(f"Unsupported table: {table}")
    if column not in ("no", "doc_no"):
        raise ValueError(f"Unsupported number column: {column}")
    date_part = datetime.now().strftime("%Y%m%d")
    base = f"{prefix}{date_part}"
    start = len(base) + 1
    row = conn.execute(
        f"""
        SELECT MAX(CAST(SUBSTR({column}, ?) AS INTEGER)) AS max_seq
        FROM {table}
        WHERE {column} GLOB ? AND SUBSTR({column}, ?) NOT GLOB '*[^0-9]*'
        """,
        (start, f"{base}[0-9]*", start),
    ).fetchone()
    max_seq = int(row["max_seq"]) if row is not None and row["max_seq"] is not None else 0
    seq = max_seq + 1
    return f"{base}{seq:03d}"


_NO_SOFT_DELETE_FIN_TABLES = frozenset({
    "fin_accounts",
    "fin_receivables",
    "fin_payables",
    "fin_payments",
    "fin_payment_links",
    "fin_vouchers",
    "fin_voucher_lines",
    "fin_costs",
})


def soft_delete(
    conn: sqlite3.Connection,
    table: str,
    entity_id: int,
    actor: str = "system",
    entity: str | None = None,
) -> dict[str, Any]:
    """Soft-delete a business record and write pre-delete snapshot to audit log."""
    if table not in _ALLOWED_TABLES:
        raise ValueError(f"Unsupported table for soft delete: {table}")
    if table in ("stock_moves", "stock_balances", "stock_freezes"):
        raise ValueError("Stock ledger, balances, and freezes cannot be deleted directly")
    if table == "wo_operations":
        raise ValueError("Work order operations are immutable snapshots and cannot be soft-deleted")
    if table == "work_order_reports":
        raise ValueError("Work order reports are immutable progress records and cannot be soft-deleted")
    if table in _NO_SOFT_DELETE_FIN_TABLES:
        raise ValueError(f"财务账表 {table} 不允许软删，请使用冲红或作废操作")

    import audit

    entity_name = entity or table
    with atomic(conn):
        row = conn.execute(
            f"SELECT * FROM {table} WHERE id = ? AND deleted_at IS NULL",
            (entity_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"{entity_name} {entity_id} not found")
        if table == "deliveries":
            if row["status"] == "posted":
                raise ValueError("已过账的发货单不允许软删")
        elif table == "delivery_lines":
            parent = conn.execute(
                "SELECT status FROM deliveries WHERE id = ?",
                (row["delivery_id"],),
            ).fetchone()
            if parent is not None and parent["status"] == "posted":
                raise ValueError("已过账发货单的明细行不允许软删")
        elif table == "purchase_orders":
            if row["status"] in ("partial", "received"):
                raise ValueError("已收货的采购订单不允许软删")
        elif table == "purchase_lines":
            parent = conn.execute(
                "SELECT status FROM purchase_orders WHERE id = ?",
                (row["order_id"],),
            ).fetchone()
            if float(row["received_qty"] or 0.0) > 1e-9 or (
                parent is not None and parent["status"] in ("partial", "received")
            ):
                raise ValueError("已收货的采购明细行不允许软删")
        elif table == "sales_orders":
            has_posted_dn = conn.execute(
                """
                SELECT 1 FROM deliveries
                WHERE order_id = ? AND status = 'posted' AND deleted_at IS NULL
                LIMIT 1
                """,
                (entity_id,),
            ).fetchone()
            has_shipped_line = conn.execute(
                """
                SELECT 1 FROM sales_lines
                WHERE order_id = ? AND shipped_qty > 1e-9 AND deleted_at IS NULL
                LIMIT 1
                """,
                (entity_id,),
            ).fetchone()
            if (
                row["status"] in ("shipped", "closed")
                or has_posted_dn is not None
                or has_shipped_line is not None
            ):
                raise ValueError("已发货或已关闭的销售订单不允许软删")
        elif table == "sales_lines":
            parent = conn.execute(
                "SELECT status FROM sales_orders WHERE id = ?",
                (row["order_id"],),
            ).fetchone()
            if float(row["shipped_qty"] or 0.0) > 1e-9 or (
                parent is not None and parent["status"] in ("shipped", "closed")
            ):
                raise ValueError("已发货的销售明细行不允许软删")
        elif table == "stocktakes":
            if row["status"] == "adjusted":
                raise ValueError("已过账调整的盘点单不允许软删")
        elif table == "stocktake_lines":
            parent = conn.execute(
                "SELECT status FROM stocktakes WHERE id = ?",
                (row["stocktake_id"],),
            ).fetchone()
            if parent is not None and parent["status"] == "adjusted":
                raise ValueError("已过账调整盘点单的明细行不允许软删")
        elif table == "work_orders":
            has_cost = conn.execute(
                "SELECT 1 FROM fin_costs WHERE work_order_id = ? AND deleted_at IS NULL LIMIT 1",
                (entity_id,),
            ).fetchone()
            has_move = conn.execute(
                """
                SELECT 1 FROM stock_moves
                WHERE ref_type = 'work_order' AND ref_id = ? AND deleted_at IS NULL
                LIMIT 1
                """,
                (entity_id,),
            ).fetchone()
            has_report = conn.execute(
                """
                SELECT 1 FROM work_order_reports
                WHERE work_order_id = ? AND deleted_at IS NULL
                LIMIT 1
                """,
                (entity_id,),
            ).fetchone()
            has_op_progress = conn.execute(
                """
                SELECT 1 FROM wo_operations
                WHERE wo_id = ? AND deleted_at IS NULL
                  AND (done_qty > 1e-9 OR out_qty > 1e-9 OR returned_qty > 1e-9)
                LIMIT 1
                """,
                (entity_id,),
            ).fetchone()
            if (
                row["status"] == "completed"
                or float(row["done_qty"] or 0.0) > 1e-9
                or has_cost is not None
                or has_move is not None
                or has_report is not None
                or has_op_progress is not None
            ):
                raise ValueError("已完工、已报工、已委外、已归集成本或已发生领退料流水的工单不允许软删")
        elif table == "items":
            nonzero = conn.execute(
                """
                SELECT 1 FROM stock_balances
                WHERE item_id = ? AND deleted_at IS NULL AND ABS(qty) > 1e-9
                LIMIT 1
                """,
                (entity_id,),
            ).fetchone()
            if nonzero is not None:
                raise ValueError(
                    f"Cannot delete item {entity_id} with non-zero stock balance; "
                    "transfer or adjust stock to zero first"
                )
        elif table == "warehouses":
            nonzero = conn.execute(
                """
                SELECT 1 FROM stock_balances
                WHERE warehouse_id = ? AND deleted_at IS NULL AND ABS(qty) > 1e-9
                LIMIT 1
                """,
                (entity_id,),
            ).fetchone()
            if nonzero is not None:
                raise ValueError(
                    f"Cannot delete warehouse {entity_id} with non-zero stock balance; "
                    "transfer or adjust stock to zero first"
                )
        before = dict(row)
        ts = now_iso()
        conn.execute(
            f"UPDATE {table} SET deleted_at = ?, updated_at = ? WHERE id = ?",
            (ts, ts, entity_id),
        )
        after_row = conn.execute(
            f"SELECT * FROM {table} WHERE id = ?",
            (entity_id,),
        ).fetchone()
        after = dict(after_row)
        audit.log(conn, actor, "delete", entity_name, entity_id, before, after)
    return after
