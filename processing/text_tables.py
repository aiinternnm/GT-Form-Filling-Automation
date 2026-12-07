"""Order lines that a PDF holds as plain text rows, not as a table.

A retailer's purchase order (e.g. Crossword's "PURCHASE ORDER Po No :MS-26-POR-8341")
prints its items as text lines that pdfplumber cannot turn into a table:

    Sl No ISBN/Code Title Author Publisher Qty Curr Price Disc% Value
    1 8904334028216 NM_1304_Paris_Orange_20_NMH130461IS 3 RS. 2250.00 45.00 3712.50
    ...
    21 Value 28289.25

This reads such rows with a strict pattern (serial number, code, title ending in the
Nasher Miles SKU, quantity, currency + price, discount %, value) and the totals line, and
returns an ordinary ExtractedTable, so the normal extraction, validation and totals check
apply. A row that does not match is ignored, never guessed.
"""

from __future__ import annotations

import re

from processing.models import ExtractedTable

_HEADER = re.compile(r"\bQty\b.*\b(?:Price|Rate)\b.*\b(?:Value|Amount)\b", re.IGNORECASE)
_ROW = re.compile(
    r"^\s*\d{1,3}\s+(\d{8,14})\s+(\S.*?)\s+(\d+(?:\.\d+)?)\s+(?:RS\.?|INR|₹)\s*"
    r"([\d,]+(?:\.\d+)?)\s+(\d+(?:\.\d+)?)\s+([\d,]+(?:\.\d+)?)\s*$",
    re.IGNORECASE,
)
_TOTALS = re.compile(r"^\s*(\d+(?:\.\d+)?)\s+Value\s+([\d,]+(?:\.\d+)?)\s*$", re.IGNORECASE)
_SKU_TAIL = re.compile(r"(?:^|_)(NM[A-Z0-9]*\d[A-Z0-9_]*)$", re.IGNORECASE)

HEADERS = ["SKU", "Description", "Qty", "CSP", "Disc%", "Value"]


def tables_from_text(text: str | None, source_reference: str) -> list[ExtractedTable]:
    """The PO item rows found in `text` as one table (plus a totals row); [] if none."""
    lines = [line.strip() for line in (text or "").splitlines()]
    if not any(_HEADER.search(line) for line in lines):
        return []
    rows: list[list[str]] = []
    totals: list[str] | None = None
    for line in lines:
        match = _ROW.match(line)
        if match:
            _code, title, qty, price, disc, value = match.groups()
            sku_match = _SKU_TAIL.search(title.strip())
            sku = sku_match.group(1) if sku_match else title.strip()
            rows.append([sku, title.strip(), qty, price.replace(",", ""), disc, value.replace(",", "")])
            continue
        match = _TOTALS.match(line)
        if match and totals is None:
            totals = ["Total", "", match.group(1), "", "", match.group(2).replace(",", "")]
    if not rows:
        return []
    if totals:
        rows.append(totals)
    return [ExtractedTable(rows=rows, headers=list(HEADERS), source_reference=f"{source_reference}/text-rows")]
