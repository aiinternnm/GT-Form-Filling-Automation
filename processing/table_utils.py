"""Table normalisation helpers shared by all document parsers."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from processing.models import ExtractedTable
from processing.utils import header_looks_like_data, normalize_whitespace


def cell_to_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return normalize_whitespace(str(value))


def trim_matrix(rows: list[list[Any]]) -> list[list[str]]:
    cleaned: list[list[str]] = []
    for row in rows:
        cells = [cell_to_text(cell) for cell in row]
        while cells and not cells[-1]:
            cells.pop()
        if any(cells):
            cleaned.append(cells)
    return cleaned


def build_extracted_table(
    rows: list[list[Any]],
    source_reference: str,
    *,
    context: str = "",
    sheet_name: str | None = None,
    force_header: bool = False,
) -> ExtractedTable | None:
    matrix = trim_matrix(rows)
    if not matrix:
        return None
    if len(matrix) == 1:
        if not force_header:
            return None
        return ExtractedTable(
            rows=[],
            headers=matrix[0],
            source_reference=source_reference,
            context=context,
            sheet_name=sheet_name,
        )

    first = matrix[0]
    if force_header or header_looks_like_data(first):
        headers = first
        data_rows = matrix[1:]
    else:
        headers = []
        data_rows = matrix
    return ExtractedTable(
        rows=data_rows,
        headers=headers,
        source_reference=source_reference,
        context=context,
        sheet_name=sheet_name,
    )
