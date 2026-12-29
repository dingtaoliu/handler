"""Deterministic, typed CSV and xlsx export shared by every harness.

A table is ordered `columns` (`key`, `heading`, `type`, optional `number_format`)
and object `rows`. Types: text, number, boolean, ISO date; null/missing is blank.
Values are always written as computed values: openpyxl does not calculate
formulas, so a formula cell would read back empty in previews and `read_file`.
Formula-looking text is literalized (CSV: apostrophe prefix; xlsx: a string cell).
"""
from __future__ import annotations

import csv
import hashlib
import io
import math
import os
import re
import tempfile
from datetime import date
from pathlib import Path
from typing import Any

from .storage import ensure_workspace_room

MAX_ROWS = 50_000  # per file, across all sheets
MAX_COLUMNS = 100
MAX_SHEETS = 20
MAX_BYTES = 10 * 1024 * 1024
MAX_CELL_CHARS = 20_000
TYPES = {"text", "number", "boolean", "date"}
COLUMN_KEYS = {"key", "heading", "type", "number_format"}
XLSX_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_BAD_SHEET_CHARS = re.compile(r"[\[\]:*?/\\]")


def confined_target(workspace: Path, path: str, suffix: str) -> tuple[Path, Path]:
    """(workspace root, target) for a workspace-relative path ending in `suffix`."""
    root = workspace.resolve()
    target = (root / path).resolve()
    if target == root or root not in target.parents:
        raise ValueError("path escapes the workspace")
    if target.suffix.lower() != suffix:
        raise ValueError(f"path must end in {suffix}")
    return root, target


def publish(target: Path, data: bytes, *, overwrite: bool) -> None:
    """Write `data` to `target` atomically; FileExistsError without `overwrite`."""
    ensure_workspace_room(target, len(data))
    target.parent.mkdir(parents=True, exist_ok=True)
    # Stage the entire validated export; link provides atomic no-clobber creation.
    fd, staging = tempfile.mkstemp(prefix=".out-", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        if overwrite:
            os.replace(staging, target)
        else:
            os.link(staging, target)
    finally:
        Path(staging).unlink(missing_ok=True)


def receipt(root: Path, target: Path, data: bytes, content_type: str, **extra: Any) -> dict:
    return {"path": str(target.relative_to(root)), "filename": target.name,
            "content_type": content_type, "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(), **extra}


def _value(value: Any, kind: str) -> Any:
    """The validated cell value (None, str, int/float, bool or date)."""
    if value is None:
        return None
    if kind == "text":
        if not isinstance(value, str):
            raise ValueError("text cells must be strings")
        if len(value) > MAX_CELL_CHARS or "\0" in value:
            raise ValueError(f"text cells must be NUL-free and at most {MAX_CELL_CHARS} characters")
        return value
    if kind == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("number cells must be finite JSON numbers")
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("number cells must be finite")
        return value
    if kind == "boolean":
        if not isinstance(value, bool):
            raise ValueError("boolean cells must be true or false")
        return value
    if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
        raise ValueError("date cells must be YYYY-MM-DD strings")
    return date.fromisoformat(value)


def _formula_like(text: str) -> bool:
    # Quoting does not prevent spreadsheet apps interpreting text as formulas.
    return text.startswith(("\t", "\r", "\n")) or text.lstrip().startswith(("=", "+", "-", "@"))


def _cell(value: Any, kind: str) -> tuple[str, bool]:
    """The CSV text of a cell and whether it was literalized."""
    value = _value(value, kind)
    if value is None:
        return "", False
    if kind == "text":
        literalized = _formula_like(value)
        return ("'" + value if literalized else value), literalized
    if kind == "boolean":
        return "true" if value else "false", False
    if kind == "date":
        return value.isoformat(), False
    return str(value), False


def check_columns(columns: Any) -> list[dict]:
    if not isinstance(columns, list) or not 1 <= len(columns) <= MAX_COLUMNS:
        raise ValueError(f"use 1–{MAX_COLUMNS} columns")
    keys: set[str] = set()
    for col in columns:
        if (not isinstance(col, dict) or set(col) - COLUMN_KEYS
                or not isinstance(col.get("key"), str)):
            raise ValueError("columns require key, heading and type")
        key = col["key"]
        if not key or key in keys or col.get("type") not in TYPES:
            raise ValueError("column keys must be nonempty/unique; use text, number, boolean or date")
        heading = col.get("heading")
        if not isinstance(heading, str) or not heading.strip():
            raise ValueError("column headings must be nonempty strings")
        _value(heading, "text")
        fmt = col.get("number_format")
        if fmt is not None and (not isinstance(fmt, str) or not 0 < len(fmt) <= 100):
            raise ValueError("number_format must be a short Excel format string")
        keys.add(key)
    return columns


def _check_row(number: int, row: Any, keys: set[str]) -> dict:
    if not isinstance(row, dict) or set(row) - keys:
        raise ValueError(f"row {number}: unknown columns or non-object row")
    return row


def write_csv(workspace: Path, path: str, columns: list[dict], rows: list[dict], *,
              overwrite: bool = False) -> dict:
    root, target = confined_target(workspace, path, ".csv")
    check_columns(columns)
    if not isinstance(rows, list) or len(rows) > MAX_ROWS:
        raise ValueError(f"use at most {MAX_ROWS} rows")
    keys = {c["key"] for c in columns}
    headings = [_cell(c["heading"], "text") for c in columns]
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow([h[0] for h in headings])
    lines = [buffer.getvalue()]
    literalized = sum(h[1] for h in headings)
    encoded_size = 3 + len(buffer.getvalue().encode("utf-8"))
    for number, row in enumerate(rows, 1):
        _check_row(number, row, keys)
        try:
            cells = [_cell(row.get(c["key"]), c["type"]) for c in columns]
        except ValueError as exc:
            raise ValueError(f"row {number}: {exc}") from exc
        buffer.seek(0)
        buffer.truncate()
        writer.writerow([c[0] for c in cells])
        line = buffer.getvalue()
        encoded_size += len(line.encode("utf-8"))
        if encoded_size > MAX_BYTES:
            raise ValueError(f"CSV exceeds {MAX_BYTES} bytes; export fewer rows")
        literalized += sum(c[1] for c in cells)
        lines.append(line)
    data = "".join(lines).encode("utf-8-sig")
    if len(data) > MAX_BYTES:
        raise ValueError(f"CSV exceeds {MAX_BYTES} bytes")
    publish(target, data, overwrite=overwrite)
    return receipt(root, target, data, "text/csv", rows=len(rows), columns=len(columns),
                   literalized_cells=literalized)


def _sheet_name(name: Any, seen: set[str]) -> str:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("each sheet needs a nonempty name")
    name = name.strip()
    if len(name) > 31 or _BAD_SHEET_CHARS.search(name) or name.startswith("'"):
        raise ValueError(f"sheet name {name!r}: at most 31 characters, none of []:*?/\\")
    if name.lower() in seen:
        raise ValueError(f"duplicate sheet name {name!r}")
    seen.add(name.lower())
    return name


def write_xlsx(workspace: Path, path: str, sheets: list[dict], *,
               overwrite: bool = False) -> dict:
    from openpyxl import Workbook
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter

    root, target = confined_target(workspace, path, ".xlsx")
    if not isinstance(sheets, list) or not 1 <= len(sheets) <= MAX_SHEETS:
        raise ValueError(f"use 1–{MAX_SHEETS} sheets")
    total = sum(len(s.get("rows") or []) for s in sheets if isinstance(s, dict))
    if total > MAX_ROWS:
        raise ValueError(f"use at most {MAX_ROWS} rows across all sheets")
    book = Workbook()
    book.remove(book.active)
    seen: set[str] = set()
    literalized = 0
    bold = Font(bold=True)
    for sheet in sheets:
        if not isinstance(sheet, dict) or set(sheet) - {"name", "columns", "rows"}:
            raise ValueError("sheets require name, columns and rows")
        name = _sheet_name(sheet.get("name"), seen)
        columns = check_columns(sheet.get("columns"))
        rows = sheet.get("rows")
        if not isinstance(rows, list):
            raise ValueError(f"sheet {name!r}: rows must be a list")
        keys = {c["key"] for c in columns}
        ws = book.create_sheet(name)
        widths = [min(60, max(8, _width(c["heading"]))) for c in columns]
        for index, col in enumerate(columns, 1):
            cell = ws.cell(row=1, column=index)
            cell.value, cell.data_type, cell.font = col["heading"], "s", bold
        for number, row in enumerate(rows, 1):
            _check_row(number, row, keys)
            for index, col in enumerate(columns, 1):
                try:
                    value = _value(row.get(col["key"]), col["type"])
                except ValueError as exc:
                    raise ValueError(f"sheet {name!r} row {number}: {exc}") from exc
                if value is None:
                    continue
                cell = ws.cell(row=number + 1, column=index)
                cell.value = value
                if col["type"] == "text":
                    cell.data_type = "s"  # never a formula, whatever the text
                    literalized += _formula_like(value)
                    widths[index - 1] = min(60, max(widths[index - 1], _width(value)))
                elif col["type"] == "date":
                    cell.number_format = col.get("number_format") or "yyyy-mm-dd"
                    widths[index - 1] = max(widths[index - 1], 11)
                elif col.get("number_format"):
                    cell.number_format = col["number_format"]
                if col["type"] == "number":
                    widths[index - 1] = min(60, max(widths[index - 1], len(str(value)) + 2))
        for index, width in enumerate(widths, 1):
            ws.column_dimensions[get_column_letter(index)].width = width
        ws.freeze_panes = "A2"
        if rows:
            ws.auto_filter.ref = f"A1:{get_column_letter(len(columns))}{len(rows) + 1}"
    buffer = io.BytesIO()
    book.save(buffer)
    data = buffer.getvalue()
    if len(data) > MAX_BYTES:
        raise ValueError(f"xlsx exceeds {MAX_BYTES} bytes; export fewer rows")
    publish(target, data, overwrite=overwrite)
    return receipt(root, target, data, XLSX_TYPE, sheets=[
        {"name": s["name"].strip(), "rows": len(s["rows"]), "columns": len(s["columns"])}
        for s in sheets], literalized_cells=literalized)


def _width(text: str) -> int:
    """Approximate display width of the longest line (CJK counts double)."""
    line = max(text.split("\n"), key=len) if text else ""
    return sum(2 if ord(ch) > 0x2E80 else 1 for ch in line[:100]) + 2
