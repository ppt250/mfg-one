"""Master data & opening stock bulk importer (CSV / minimal pure-stdlib XLSX).

幂等边界说明：opening_stock 除应用层同批次状态机防重外，数据层还会对文件内容计算规范化 SHA-256
哈希并落表 import_file_hashes，同一期初库存文件再次上传（新批次）或重放时在预检与确认阶段均
明确拒绝并提示「该文件已导入过」；items/partners 依赖编码唯一性跳过既有记录、不覆盖。
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import posixpath
import re
import sqlite3
import xml.etree.ElementTree as ET
import zipfile
import zlib
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import audit
import db
import mdm
import stock

IMPORT_KINDS = frozenset({"items", "partners", "opening_stock"})
ITEM_IMPORT_KINDS = frozenset({"raw", "semi", "finished"})
PARTNER_IMPORT_KINDS = frozenset({"customer", "supplier"})
SQLITE_MAX_INT = (1 << 63) - 1
SAMPLE_CODE_PREFIX = "TEST-"

IMPORT_COLUMNS: dict[str, tuple[str, ...]] = {
    "items": ("code", "name", "unit", "kind", "spec", "material", "safety_stock"),
    "partners": ("code", "name", "kind", "contact", "phone"),
    "opening_stock": ("item_code", "warehouse_code", "qty", "lot_no"),
}

_CELL_REF_RE = re.compile(r"^([A-Za-z]+)([1-9][0-9]*)$")
_ROW_NUM_RE = re.compile(r"^[1-9][0-9]*$")

_CREATE_IMPORT_HASHES_SQL = """
CREATE TABLE IF NOT EXISTS import_file_hashes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT 'system',
    created_count INTEGER NOT NULL DEFAULT 0,
    imported_at TEXT NOT NULL,
    UNIQUE(kind, content_hash)
)
"""


def _has_import_hashes_table(conn: sqlite3.Connection) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'import_file_hashes'"
        ).fetchone()
        is not None
    )


def _ensure_import_hashes_table(conn: sqlite3.Connection) -> None:
    if _has_import_hashes_table(conn):
        return
    with db.atomic(conn):
        conn.execute(_CREATE_IMPORT_HASHES_SQL)


def opening_stock_content_hash(rows: list[dict[str, Any]]) -> str:
    """Compute a deterministic SHA-256 hash of opening_stock row content (independent of _row_no)."""
    canonical: list[dict[str, str]] = []
    for row in rows:
        if isinstance(row, dict):
            canonical.append({
                "item_code": _cell_str(row, "item_code"),
                "warehouse_code": _cell_str(row, "warehouse_code"),
                "qty": _cell_str(row, "qty"),
                "lot_no": _cell_str(row, "lot_no"),
            })
        else:
            canonical.append({"raw": repr(row)})
    encoded = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _find_imported_opening_stock_hash(
    conn: sqlite3.Connection, content_hash: str
) -> dict[str, Any] | None:
    if not _has_import_hashes_table(conn):
        return None
    row = conn.execute(
        """
        SELECT kind, content_hash, actor, created_count, imported_at
        FROM import_file_hashes
        WHERE kind = 'opening_stock' AND content_hash = ?
        """,
        (content_hash,),
    ).fetchone()
    return dict(row) if row is not None else None


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _col_letters_to_index(letters: str) -> int:
    idx = 0
    for ch in letters.upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _extract_inline_text(container: ET.Element) -> str:
    """Extract text from an OOXML <si> or <is> node (direct <t> or rich-text <r><t>)."""
    parts: list[str] = []
    for child in container:
        name = _local_name(child.tag)
        if name == "t":
            parts.append(child.text or "")
        elif name == "r":
            for sub in child:
                if _local_name(sub.tag) == "t":
                    parts.append(sub.text or "")
    return "".join(parts)


def _build_header_map(header_cells: dict[int, str]) -> list[tuple[int, str]]:
    """Build ordered (col_idx, col_name) list from stripped header row cells."""
    ordered = sorted(header_cells.items(), key=lambda kv: kv[0])
    result: list[tuple[int, str]] = []
    seen: set[str] = set()
    for col_idx, raw_name in ordered:
        name = str(raw_name).strip()
        if not name:
            continue
        if name in seen:
            raise ValueError(f"表头存在重复列名: {name}")
        seen.add(name)
        result.append((col_idx, name))
    if not result:
        raise ValueError("文件缺少有效表头")
    return result


def _parse_csv(raw: bytes) -> list[dict[str, Any]]:
    if not raw:
        raise ValueError("CSV 文件为空")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("CSV 文件不是有效的 UTF-8 编码") from exc
    if not text.strip():
        raise ValueError("CSV 文件为空")

    reader = csv.reader(io.StringIO(text, newline=""))
    try:
        header_row = next(reader)
    except StopIteration as exc:
        raise ValueError("CSV 文件缺少表头") from exc

    header_map = _build_header_map({idx: str(val).strip() for idx, val in enumerate(header_row)})

    records: list[dict[str, Any]] = []
    for row_no, raw_row in enumerate(reader, start=2):
        cleaned = [str(cell).strip() for cell in raw_row]
        if not any(cleaned):
            continue
        record: dict[str, Any] = {
            col_name: (cleaned[col_idx] if col_idx < len(cleaned) else "")
            for col_idx, col_name in header_map
        }
        record["_row_no"] = row_no
        records.append(record)
    return records


def _resolve_first_sheet_path(zf: zipfile.ZipFile) -> str:
    """Resolve the archive path of the first worksheet in an XLSX package."""
    names = set(zf.namelist())
    if "xl/workbook.xml" in names:
        try:
            wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
        except ET.ParseError as exc:
            raise ValueError(f"XLSX workbook.xml 解析失败: {exc}") from exc

        first_sheet: ET.Element | None = None
        for elem in wb_root.iter():
            if _local_name(elem.tag) == "sheet":
                first_sheet = elem
                break
        if first_sheet is None:
            raise ValueError("XLSX 工作簿不包含任何工作表")

        rel_id: str | None = None
        for attr_key, attr_val in first_sheet.attrib.items():
            if _local_name(attr_key) == "id" or attr_key == "r:id":
                cleaned_id = (attr_val or "").strip()
                if cleaned_id:
                    rel_id = cleaned_id
                break
        if not rel_id:
            raise ValueError("XLSX 第一个工作表缺少关系标识 r:id")

        rels_path = "xl/_rels/workbook.xml.rels"
        if rels_path not in names:
            raise ValueError(f"XLSX 缺少工作簿关系文件: {rels_path}")

        try:
            rels_root = ET.fromstring(zf.read(rels_path))
        except ET.ParseError as exc:
            raise ValueError(f"XLSX workbook.xml.rels 解析失败: {exc}") from exc

        matched_rel: ET.Element | None = None
        for rel in rels_root.iter():
            if _local_name(rel.tag) == "Relationship" and rel.attrib.get("Id") == rel_id:
                matched_rel = rel
                break
        if matched_rel is None:
            raise ValueError(f"XLSX 工作簿关系中未找到第一个工作表映射: {rel_id}")

        if (matched_rel.attrib.get("TargetMode") or "").strip().lower() == "external":
            raise ValueError(f"XLSX 不支持外部工作表目标: {rel_id}")

        target = (matched_rel.attrib.get("Target") or "").strip()
        if not target:
            raise ValueError(f"XLSX 第一个工作表关系缺少目标路径: {rel_id}")

        if target.startswith("/"):
            resolved = posixpath.normpath(target.lstrip("/"))
        else:
            resolved = posixpath.normpath(posixpath.join("xl", target))
        if resolved in names:
            return resolved
        raise ValueError(f"XLSX 缺少第一个工作表文件: {resolved}")

    if "xl/worksheets/sheet1.xml" in names:
        return "xl/worksheets/sheet1.xml"
    raise ValueError("XLSX 缺少工作表（未找到第一个 sheet）")


def _parse_shared_strings(zf: zipfile.ZipFile) -> list[str] | None:
    if "xl/sharedStrings.xml" not in zf.namelist():
        return None
    try:
        root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
    except ET.ParseError as exc:
        raise ValueError(f"XLSX sharedStrings.xml 解析失败: {exc}") from exc

    strings: list[str] = []
    for child in root:
        if _local_name(child.tag) == "si":
            strings.append(_extract_inline_text(child))
    return strings


def _read_xlsx_cell(cell: ET.Element, shared_strings: list[str] | None) -> str:
    """Read a single XLSX <c> element; supports sharedStrings, inlineStr, and raw numbers."""
    cell_type = cell.attrib.get("t")

    value_elem: ET.Element | None = None
    inline_elem: ET.Element | None = None
    for child in cell:
        cname = _local_name(child.tag)
        if cname == "f":
            raise ValueError("XLSX 不支持包含公式的单元格，请先转换为纯数值或文本")
        elif cname == "v":
            value_elem = child
        elif cname == "is":
            inline_elem = child

    if cell_type == "s":
        if shared_strings is None:
            raise ValueError("XLSX 单元格引用了共享字符串，但缺少 xl/sharedStrings.xml")
        if value_elem is None or value_elem.text is None:
            raise ValueError("XLSX 共享字符串单元格缺少索引值")
        raw_idx = value_elem.text.strip()
        try:
            idx = int(raw_idx)
        except ValueError as exc:
            raise ValueError(f"XLSX 共享字符串索引无效: {raw_idx}") from exc
        if idx < 0 or idx >= len(shared_strings):
            raise ValueError(f"XLSX 共享字符串索引越界: {idx}")
        return shared_strings[idx].strip()

    if cell_type == "inlineStr":
        if inline_elem is None:
            return ""
        return _extract_inline_text(inline_elem).strip()

    if cell_type is None or cell_type == "" or cell_type == "n":
        if value_elem is None or value_elem.text is None:
            return ""
        return str(value_elem.text).strip()

    raise ValueError(
        f"XLSX 不支持的单元格类型: t={cell_type!r}（仅支持共享字符串、内联字符串和纯数字）"
    )


def _parse_xlsx_row(
    row_elem: ET.Element,
    shared_strings: list[str] | None,
    expected_row_no: int,
) -> dict[int, str]:
    cells: dict[int, str] = {}
    next_col = 0
    for child in row_elem:
        if _local_name(child.tag) != "c":
            continue
        cell_ref = (child.attrib.get("r") or "").strip()
        if cell_ref:
            match = _CELL_REF_RE.fullmatch(cell_ref)
            if not match:
                raise ValueError(f"XLSX 单元格坐标格式不支持: {cell_ref}")
            ref_row_no = int(match.group(2))
            if ref_row_no != expected_row_no:
                raise ValueError(
                    f"XLSX 单元格坐标行号与当前行不一致: {cell_ref}（当前行 {expected_row_no}）"
                )
            col_idx = _col_letters_to_index(match.group(1))
        else:
            col_idx = next_col
        if col_idx in cells:
            raise ValueError(
                f"XLSX 第 {expected_row_no} 行存在重复单元格坐标: {cell_ref or f'列 {col_idx + 1}'}"
            )
        next_col = col_idx + 1
        cells[col_idx] = _read_xlsx_cell(child, shared_strings)
    return cells


def _parse_xlsx(raw: bytes) -> list[dict[str, Any]]:
    if not raw:
        raise ValueError("XLSX 文件为空")
    try:
        with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
            sheet_path = _resolve_first_sheet_path(zf)
            shared_strings = _parse_shared_strings(zf)
            sheet_bytes = zf.read(sheet_path)
    except (
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        KeyError,
        OSError,
        EOFError,
        zlib.error,
        NotImplementedError,
    ) as exc:
        raise ValueError(f"无效或损坏的 XLSX 文件: {exc}") from exc

    try:
        sheet_root = ET.fromstring(sheet_bytes)
    except ET.ParseError as exc:
        raise ValueError(f"XLSX 工作表 XML 解析失败: {exc}") from exc

    sheet_data: ET.Element | None = None
    for elem in sheet_root.iter():
        if _local_name(elem.tag) == "sheetData":
            sheet_data = elem
            break
    if sheet_data is None:
        raise ValueError("XLSX 工作表结构不支持：缺少 sheetData 节点")

    row_elems = [child for child in sheet_data if _local_name(child.tag) == "row"]
    if not row_elems:
        raise ValueError("XLSX 工作表为空，缺少表头")

    first_row = row_elems[0]
    first_row_num = (first_row.attrib.get("r") or "").strip()
    if first_row_num:
        if not _ROW_NUM_RE.fullmatch(first_row_num):
            raise ValueError(f"XLSX 行号格式不支持: {first_row_num}")
        if int(first_row_num) != 1:
            raise ValueError("XLSX 第一行缺少表头")

    header_cells = _parse_xlsx_row(first_row, shared_strings, expected_row_no=1)
    header_map = _build_header_map(header_cells)

    records: list[dict[str, Any]] = []
    prev_row_no = 1
    for row_elem in row_elems[1:]:
        row_num_raw = (row_elem.attrib.get("r") or "").strip()
        if row_num_raw:
            if not _ROW_NUM_RE.fullmatch(row_num_raw):
                raise ValueError(f"XLSX 行号格式不支持: {row_num_raw}")
            row_no = int(row_num_raw)
            if row_no <= prev_row_no:
                raise ValueError(f"XLSX 行号顺序无效或重复: {row_no}")
        else:
            row_no = prev_row_no + 1
        prev_row_no = row_no

        row_cells = _parse_xlsx_row(row_elem, shared_strings, expected_row_no=row_no)
        if not any(val for val in row_cells.values()):
            continue
        record: dict[str, Any] = {
            col_name: row_cells.get(col_idx, "") for col_idx, col_name in header_map
        }
        record["_row_no"] = row_no
        records.append(record)
    return records


def parse_table(raw: bytes, filename: str) -> list[dict[str, Any]]:
    """Parse a CSV or XLSX byte payload into row dicts with stripped strings and real '_row_no'."""
    if not isinstance(raw, (bytes, bytearray)):
        raise ValueError("文件内容必须为字节流")
    payload = bytes(raw)
    if not payload:
        raise ValueError("文件内容为空")

    ext = Path(str(filename or "").strip()).suffix.lower()
    if ext == ".csv":
        return _parse_csv(payload)
    if ext == ".xlsx":
        return _parse_xlsx(payload)
    raise ValueError(f"不支持的文件格式: {ext or '(无扩展名)'}，仅支持 .csv 和 .xlsx")


def _cell_str(row: dict[str, Any], key: str) -> str:
    val = row.get(key)
    if val is None:
        return ""
    if isinstance(val, bool):
        return ""
    return str(val).strip()


def _resolve_row_no(row: Any, fallback_row_no: int) -> int:
    if isinstance(row, dict) and "_row_no" in row:
        raw_no = row["_row_no"]
        if isinstance(raw_no, int) and not isinstance(raw_no, bool) and raw_no >= 1:
            return raw_no
        if isinstance(raw_no, str):
            stripped = raw_no.strip()
            if _ROW_NUM_RE.fullmatch(stripped):
                return int(stripped)
    return fallback_row_no


def _parse_non_negative_int(raw_val: Any, default: int = 0) -> int:
    if raw_val is None:
        return default
    if isinstance(raw_val, bool):
        raise ValueError("必须为非负整数")
    text = str(raw_val).strip()
    if not text:
        return default
    try:
        dec = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"数字格式错误: {text}") from exc
    if not dec.is_finite():
        raise ValueError(f"数字格式错误: {text}")
    if dec < 0:
        raise ValueError(f"不能为负数: {text}")
    if dec > SQLITE_MAX_INT:
        raise ValueError(f"超出整数上限（最大 {SQLITE_MAX_INT}）: {text}")
    int_val = int(dec)
    if dec != int_val:
        raise ValueError(f"必须为整数: {text}")
    return int_val


def _parse_positive_qty(raw_val: Any) -> float:
    if raw_val is None or isinstance(raw_val, bool):
        raise ValueError("qty 必须为大于 0 的数字")
    text = str(raw_val).strip()
    if not text:
        raise ValueError("缺少必填字段: qty")
    try:
        dec = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"qty 数字格式错误: {text}") from exc
    if not dec.is_finite() or dec <= 0:
        raise ValueError(f"qty 必须大于 0: {text}")
    try:
        rounded = db.round_qty(dec)
        if not math.isfinite(rounded):
            raise ValueError(f"qty 数值越界: {text}")
        rounded = db.round_qty(rounded)
    except (InvalidOperation, ValueError, OverflowError) as exc:
        raise ValueError(f"qty 数值越界或格式错误: {text}") from exc
    if not math.isfinite(rounded) or rounded <= 0:
        raise ValueError(f"qty 四舍五入后必须大于 0: {text}")
    return rounded


def _validate_and_prepare(
    conn: sqlite3.Connection,
    kind: str,
    rows: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Validate rows without writing to DB; return (prepared_valid_rows, error_list)."""
    if kind not in IMPORT_KINDS:
        raise ValueError(f"不支持的导入类型: {kind}")
    if not isinstance(rows, list):
        raise ValueError("rows 必须为列表")

    errors: list[dict[str, Any]] = []
    valid_rows: list[dict[str, Any]] = []

    if kind == "items":
        existing_codes = {
            str(r["code"]) for r in conn.execute("SELECT code FROM items").fetchall()
        }
        seen_codes: set[str] = set()
        for fallback_row_no, row in enumerate(rows, start=2):
            row_no = _resolve_row_no(row, fallback_row_no)
            if not isinstance(row, dict):
                errors.append({"row": row_no, "reason": "行数据格式错误"})
                continue
            reasons: list[str] = []
            code = _cell_str(row, "code")
            name = _cell_str(row, "name")
            unit = _cell_str(row, "unit")
            item_kind = _cell_str(row, "kind")
            spec = _cell_str(row, "spec")
            material = _cell_str(row, "material")

            if not code:
                reasons.append("缺少必填字段: code")
            if not name:
                reasons.append("缺少必填字段: name")
            if not unit:
                reasons.append("缺少必填字段: unit")
            if not item_kind:
                reasons.append("缺少必填字段: kind")
            elif item_kind not in ITEM_IMPORT_KINDS:
                reasons.append(f"kind 非法: {item_kind}（允许 raw/semi/finished）")

            safety_val = 0
            try:
                safety_val = _parse_non_negative_int(row.get("safety_stock"), default=0)
            except ValueError as exc:
                reasons.append(f"safety_stock {exc}")

            if code:
                if code.startswith(SAMPLE_CODE_PREFIX):
                    reasons.append(f"示例行不导入: {code}")
                if code in seen_codes:
                    reasons.append(f"code 在文件内重复: {code}")
                else:
                    seen_codes.add(code)
                if code in existing_codes:
                    reasons.append(f"code 与库内既有物料冲突: {code}")

            if reasons:
                errors.append({"row": row_no, "reason": "；".join(reasons)})
            else:
                valid_rows.append({
                    "_row_no": row_no,
                    "code": code,
                    "name": name,
                    "unit": unit,
                    "kind": item_kind,
                    "spec": spec,
                    "material": material,
                    "safety_stock": safety_val,
                })

    elif kind == "partners":
        existing_codes = {
            str(r["code"]) for r in conn.execute("SELECT code FROM partners").fetchall()
        }
        seen_codes = set()
        for fallback_row_no, row in enumerate(rows, start=2):
            row_no = _resolve_row_no(row, fallback_row_no)
            if not isinstance(row, dict):
                errors.append({"row": row_no, "reason": "行数据格式错误"})
                continue
            reasons = []
            code = _cell_str(row, "code")
            name = _cell_str(row, "name")
            partner_kind = _cell_str(row, "kind")
            contact = _cell_str(row, "contact")
            phone = _cell_str(row, "phone")

            if not code:
                reasons.append("缺少必填字段: code")
            if not name:
                reasons.append("缺少必填字段: name")
            if not partner_kind:
                reasons.append("缺少必填字段: kind")
            elif partner_kind not in PARTNER_IMPORT_KINDS:
                reasons.append(f"kind 非法: {partner_kind}（允许 customer/supplier）")

            if code:
                if code.startswith(SAMPLE_CODE_PREFIX):
                    reasons.append(f"示例行不导入: {code}")
                if code in seen_codes:
                    reasons.append(f"code 在文件内重复: {code}")
                else:
                    seen_codes.add(code)
                if code in existing_codes:
                    reasons.append(f"code 与库内既有往来单位冲突: {code}")

            if reasons:
                errors.append({"row": row_no, "reason": "；".join(reasons)})
            else:
                valid_rows.append({
                    "_row_no": row_no,
                    "code": code,
                    "name": name,
                    "kind": partner_kind,
                    "contact": contact,
                    "phone": phone,
                })

    else:  # opening_stock
        if rows:
            content_hash = opening_stock_content_hash(rows)
            existing_hash = _find_imported_opening_stock_hash(conn, content_hash)
            if existing_hash is not None:
                raise ValueError(
                    f"该文件已导入过（导入时间：{existing_hash['imported_at']}，"
                    f"操作人：{existing_hash['actor']}），请勿重复导入期初库存"
                )
        item_map = {
            str(r["code"]): int(r["id"])
            for r in conn.execute(
                "SELECT id, code FROM items WHERE deleted_at IS NULL"
            ).fetchall()
        }
        warehouse_map = {
            str(r["code"]): int(r["id"])
            for r in conn.execute(
                "SELECT id, code FROM warehouses WHERE deleted_at IS NULL"
            ).fetchall()
        }
        for fallback_row_no, row in enumerate(rows, start=2):
            row_no = _resolve_row_no(row, fallback_row_no)
            if not isinstance(row, dict):
                errors.append({"row": row_no, "reason": "行数据格式错误"})
                continue
            reasons = []
            item_code = _cell_str(row, "item_code")
            warehouse_code = _cell_str(row, "warehouse_code")
            lot_no_raw = _cell_str(row, "lot_no")
            lot_no = lot_no_raw if lot_no_raw else None

            item_id: int | None = None
            if not item_code:
                reasons.append("缺少必填字段: item_code")
            elif item_code not in item_map:
                reasons.append(f"物料编码不存在: {item_code}")
            else:
                item_id = item_map[item_code]

            warehouse_id: int | None = None
            if not warehouse_code:
                reasons.append("缺少必填字段: warehouse_code")
            elif warehouse_code not in warehouse_map:
                reasons.append(f"仓库编码不存在: {warehouse_code}")
            else:
                warehouse_id = warehouse_map[warehouse_code]

            qty_val: float | None = None
            try:
                qty_val = _parse_positive_qty(row.get("qty"))
            except ValueError as exc:
                reasons.append(str(exc))

            if reasons:
                errors.append({"row": row_no, "reason": "；".join(reasons)})
            else:
                valid_rows.append({
                    "_row_no": row_no,
                    "item_id": item_id,
                    "warehouse_id": warehouse_id,
                    "qty": qty_val,
                    "lot_no": lot_no,
                })

    return valid_rows, errors


def validate_rows(
    conn: sqlite3.Connection,
    kind: str,
    rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Validate import rows without writing to DB; return error entries with real file row numbers."""
    _, errors = _validate_and_prepare(conn, kind, rows)
    return errors


_ROW_APPLY_ERRORS = (
    ValueError,
    OverflowError,
    ArithmeticError,
    sqlite3.IntegrityError,
    sqlite3.DataError,
)


def apply_import(
    conn: sqlite3.Connection,
    kind: str,
    rows: list[dict[str, Any]],
    actor: str = "system",
) -> dict[str, Any]:
    """Import all valid rows atomically, isolating single-row failures, and write an import audit log."""
    if kind not in IMPORT_KINDS:
        raise ValueError(f"不支持的导入类型: {kind}")

    with db.atomic(conn):
        valid_rows, errors = _validate_and_prepare(conn, kind, rows)
        created = 0

        if kind == "items":
            for item_data in valid_rows:
                try:
                    with db.atomic(conn):
                        mdm.create_item(
                            conn,
                            code=item_data["code"],
                            name=item_data["name"],
                            spec=item_data["spec"],
                            material=item_data["material"],
                            unit=item_data["unit"],
                            kind=item_data["kind"],
                            safety_stock=item_data["safety_stock"],
                            actor=actor,
                        )
                except _ROW_APPLY_ERRORS as exc:
                    errors.append({"row": item_data["_row_no"], "reason": str(exc)})
                else:
                    created += 1
        elif kind == "partners":
            for partner_data in valid_rows:
                try:
                    with db.atomic(conn):
                        mdm.create_partner(
                            conn,
                            kind=partner_data["kind"],
                            code=partner_data["code"],
                            name=partner_data["name"],
                            contact=partner_data["contact"],
                            phone=partner_data["phone"],
                            actor=actor,
                        )
                except _ROW_APPLY_ERRORS as exc:
                    errors.append({"row": partner_data["_row_no"], "reason": str(exc)})
                else:
                    created += 1
        else:  # opening_stock
            content_hash = opening_stock_content_hash(rows) if rows else ""
            for stock_data in valid_rows:
                try:
                    with db.atomic(conn):
                        stock.post_move(
                            conn,
                            kind="adjust",
                            item_id=stock_data["item_id"],
                            warehouse_id=stock_data["warehouse_id"],
                            qty=stock_data["qty"],
                            ref_type="import",
                            ref_id=None,
                            note="期初导入",
                            actor=actor,
                            lot_no=stock_data["lot_no"],
                        )
                except _ROW_APPLY_ERRORS as exc:
                    errors.append({"row": stock_data["_row_no"], "reason": str(exc)})
                else:
                    created += 1
            if created > 0 and content_hash:
                _ensure_import_hashes_table(conn)
                conn.execute(
                    """
                    INSERT INTO import_file_hashes (
                        kind, content_hash, actor, created_count, imported_at
                    ) VALUES ('opening_stock', ?, ?, ?, ?)
                    """,
                    (content_hash, actor, created, db.now_iso()),
                )

        errors.sort(key=lambda e: e["row"])
        audit_after: dict[str, Any] = {
            "kind": kind,
            "total": len(rows),
            "created": created,
            "error_count": len(errors),
        }
        if kind == "opening_stock" and rows:
            audit_after["content_hash"] = opening_stock_content_hash(rows)
        audit.log(
            conn,
            actor,
            "apply",
            "import",
            None,
            None,
            audit_after,
        )

    return {"created": created, "errors": errors}
