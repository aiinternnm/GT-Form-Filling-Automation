"""Turn parsed documents into order evidence snapshots.

This module only understands document content. It does not decide which
snapshot is final; that is the reconciliation engine's responsibility.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from config.settings import AUTHORITY
from processing.logging_setup import get_logger
from processing.models import (
    EmailMessage,
    ExtractedDocument,
    ExtractedTable,
    LineCandidate,
    Snapshot,
)
from processing.utils import (
    detect_instructions,
    extract_gt_numbers,
    is_sku_code,
    normalize_gt,
    normalize_whitespace,
    parse_money,
    parse_number,
    parse_percent,
    status_normalize,
)

logger = get_logger()


HEADER_SYNONYMS: dict[str, str] = {
    "sku": "sku",
    "skucode": "sku",
    "skuno": "sku",
    "description": "description",
    "skudesc": "description",
    "skudescription": "description",
    "itemdescription": "description",
    "productdescription": "description",
    "qty": "quantity",
    "quantity": "quantity",
    "orderqty": "quantity",
    "orderquantity": "quantity",
    "total": "quantity",
    "totalqty": "quantity",
    "totalquantity": "quantity",
    "available": "available_quantity",
    "availableqty": "available_quantity",
    "availablequantity": "available_quantity",
    "mrp": "mrp",
    "csp": "csp",
    "unitprice": "unit_price",
    "price": "unit_price",
    "rate": "unit_price",
    "disc": "discount",
    "discount": "discount",
    "discountpercent": "discount",
    "discpct": "discount",
    "discountpct": "discount",
    "value": "value",
    "ordervalue": "value",
    "totalvalue": "value",
    "totalcostprice": "value",
    "amount": "value",
    "linestatus": "line_status",
    "status": "line_status",
    "externorderno": "gt_number",
    "gtnumber": "gt_number",
    "gtno": "gt_number",
    "gt": "gt_number",
    "gtfinal": "gt_number",
    "orderno": "order_number",
    "ordernumber": "order_number",
    "reasonforapproval": "reason",
    "hierarchycode": "hierarchy",
    "size": "size",
    "sitelocation": "location",
    "locationname": "location",
    # PO sheets from the field use many names for the same columns
    "skuname": "description",
    "item": "description",
    "itemname": "description",
    "product": "description",
    "productname": "description",
    "particulars": "description",
    "articlename": "description",
    "model": "sku",
    "modelno": "sku",
    "modelcode": "sku",
    "modelname": "sku",
    "article": "sku",
    "articleno": "sku",
    "articlecode": "sku",
    "itemcode": "sku",
    "productcode": "sku",
    "styleno": "sku",
    "stylecode": "sku",
    "vinculumsku": "sku",
    "nos": "quantity",
    "pcs": "quantity",
    "pieces": "quantity",
    "noofpcs": "quantity",
    "noofpieces": "quantity",
    "orderedqty": "quantity",
    "orderedquantity": "quantity",
    "reqqty": "quantity",
    "requiredqty": "quantity",
    "qtypcs": "quantity",
    "qtynos": "quantity",
    "transferqty": "quantity",
    "transferquantity": "quantity",
    "unitrate": "unit_price",
    "rateperpc": "unit_price",
    "rateperpiece": "unit_price",
    "priceperpc": "unit_price",
    "priceperpiece": "unit_price",
    "netrate": "unit_price",
    "netprice": "unit_price",
    "dealerprice": "unit_price",
    "sellingprice": "unit_price",
    "landedprice": "unit_price",
    "distlanding": "unit_price",
    "distlandingprice": "unit_price",
    "distributorlanding": "unit_price",
    "distributorlandingprice": "unit_price",
    "landing": "unit_price",
    "invvalue": "value",
    "invoicevalue": "value",
    "billingrate": "unit_price",
    "perunitbillingprices": "unit_price",
    "perunitbillingprice": "unit_price",
    "perunitprice": "unit_price",
    "billingprice": "unit_price",
    "billingprices": "unit_price",
    "linevalue": "value",
    "linetotal": "value",
    "lineamount": "value",
    "netamount": "value",
    "totalamount": "value",
    "totalprice": "value",
}

SUMMARY_ROW_PREFIXES = ("total", "grandtotal", "subtotal", "ordertotal")


@dataclass
class SystemFields:
    gt_base: str | None = None
    gt_final: str | None = None
    gt_numbers: list[str] = field(default_factory=list)
    party: str | None = None
    status: str = "Unknown"
    status_raw: str = ""
    delivery_date: str | None = None
    channel: str | None = None
    contact: str | None = None
    delivery_address: str | None = None
    created_by: str | None = None
    total_quantity: float | None = None
    total_value: float | None = None


@dataclass
class TableAnalysis:
    table: ExtractedTable
    headers: list[str]
    mapping: dict[str, int]
    data_rows: list[list[str]]
    kind: str
    total_quantity: float | None = None
    total_value: float | None = None
    inferred: bool = False  # columns were guessed from cell content, not from headers


def header_key(value: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", "", normalize_whitespace(value).lower())


def map_headers(headers: list[str]) -> dict[str, int]:
    mapping: dict[str, int] = {}
    for index, header in enumerate(headers):
        key = header_key(header)
        canonical = HEADER_SYNONYMS.get(key)
        if canonical and canonical not in mapping:
            mapping[canonical] = index
    return mapping


def analyse_table(table: ExtractedTable) -> TableAnalysis | None:
    headers = list(table.headers)
    data_rows = list(table.rows)
    stated_quantity: float | None = None  # a total written above the header row

    if not headers and data_rows:
        # The header row is not always the first one: a sheet may start with a stray cell
        # (e.g. the total quantity "21" above the column names).
        header_index = next(
            (i for i, row in enumerate(data_rows[:8]) if _is_usable_mapping(map_headers(row))),
            None,
        )
        merged: list[str] | None = None
        first_header_row = header_index
        if header_index is None:
            # a header split over two rows: "Model | Dist. Landing | Globus" above "Qty | Inv Value"
            for i in range(min(len(data_rows), 8) - 1):
                candidate = _merge_header_rows(data_rows[i], data_rows[i + 1])
                if _is_usable_mapping(map_headers(candidate)):
                    merged, first_header_row, header_index = candidate, i, i + 1
                    break
        if header_index is None:
            return None
        above = data_rows[:first_header_row]
        headers = merged if merged is not None else data_rows[header_index]
        data_rows = data_rows[header_index + 1 :]
        stated_quantity = _lone_number(above, map_headers(headers))

    mapping = map_headers(headers)
    inferred = False
    if not _is_usable_mapping(mapping):
        guessed = _infer_roles(headers, data_rows, mapping)
        if guessed is None:
            return None
        mapping, inferred = guessed, True
    elif ("sku" in mapping or "description" in mapping) and not any(
        key in mapping for key in ("quantity", "available_quantity")
    ):
        # product and price columns are named, but the quantity column is headed with
        # something else (a store name such as "Kempscorner"): find it from the cells
        column = _infer_quantity_column(mapping, data_rows, width=len(headers))
        if column is not None:
            mapping = {**mapping, "quantity": column}
            inferred = True

    if "gt_number" in mapping and "line_status" in mapping and "quantity" in mapping:
        kind = "allocation"
    elif "available_quantity" in mapping:
        kind = "available_inventory"
    elif ("sku" in mapping or "description" in mapping) and (
        "quantity" in mapping or "csp" in mapping or "value" in mapping
    ):
        if any(key in mapping for key in ("csp", "mrp", "value", "unit_price")):
            kind = "priced_items"
        else:
            kind = "request"
    else:
        return None

    analysis = TableAnalysis(
        table=table,
        headers=headers,
        mapping=mapping,
        data_rows=data_rows,
        kind=kind,
        inferred=inferred,
    )
    _capture_summary_rows(analysis)
    if analysis.total_quantity is None:
        analysis.total_quantity = stated_quantity
    if inferred and analysis.total_quantity is not None:
        # a guess confirmed by the sheet's own total (sum of the quantities == stated total)
        found = sum(_table_quantities(analysis).values())
        if abs(found - analysis.total_quantity) < 1e-9 and found > 0:
            analysis.inferred = False
    return analysis


def _merge_header_rows(upper: list[str], lower: list[str]) -> list[str]:
    """One header from two rows: per column the lower cell when it is a known column name
    ("Qty", "Inv Value" under a store name), else the upper cell."""
    width = max(len(upper), len(lower))
    merged: list[str] = []
    for col in range(width):
        top = normalize_whitespace(upper[col]) if col < len(upper) else ""
        low = normalize_whitespace(lower[col]) if col < len(lower) else ""
        merged.append(low if low and header_key(low) in HEADER_SYNONYMS else (top or low))
    return merged


def _lone_number(rows: list[list[str]], mapping: dict[str, int]) -> float | None:
    """A single number written alone above the header row (a stated total), if any."""
    for row in rows:
        numbers = [parse_number(cell) for cell in row if normalize_whitespace(cell)]
        if len(numbers) == 1 and numbers[0] is not None:
            return numbers[0]
    return None


def _infer_quantity_column(
    mapping: dict[str, int], rows: list[list[str]], *, width: int
) -> int | None:
    """The column of positive whole numbers (the ordered quantities) among unnamed columns."""
    sample = [row for row in rows if any(cell for cell in row)][:300]
    taken = set(mapping.values())
    identity = mapping.get("sku", mapping.get("description", 0))
    for col in range(width):
        if col in taken or col <= identity:
            continue
        cells = [_cell(row, col) for row in sample if _cell(row, col)]
        numbers = [parse_number(cell) for cell in cells]
        whole = [n for n in numbers if n is not None and n > 0 and float(n).is_integer()]
        if cells and len(whole) / len(cells) >= 0.9 and max(whole) <= 5000:
            return col
    return None


def _is_usable_mapping(mapping: dict[str, int]) -> bool:
    has_identity = "sku" in mapping or "description" in mapping
    has_quantity = any(
        key in mapping for key in ("quantity", "available_quantity", "csp", "value")
    )
    return bool((has_identity and has_quantity) or "gt_number" in mapping)


def _looks_like_product(value: str) -> bool:
    """A Nasher Miles SKU code or catalogue name such as NMHPP0216FS / NM_Shibuya_Black_S3."""
    text = normalize_whitespace(value)
    return bool(is_sku_code(text) or re.match(r"^NM[_ ]\w", text, re.IGNORECASE))


def _infer_roles(
    headers: list[str], rows: list[list[str]], mapping: dict[str, int]
) -> dict[str, int] | None:
    """Guess the product and quantity columns from cell content when headers are unknown.

    Only used when the header names gave no usable mapping. Needs one column where nearly
    every cell is a product code/name and one column of positive whole numbers. The result
    is flagged `inferred`, which makes the order go to manual review: it is a guess.
    """
    sample = [row for row in rows if any(cell for cell in row)][:300]
    if len(sample) < 1:
        return None
    width = max(len(row) for row in sample)
    result = dict(mapping)
    taken = set(result.values())

    if "sku" not in result and "description" not in result:
        for col in range(width):
            if col in taken:
                continue
            cells = [_cell(row, col) for row in sample if _cell(row, col)]
            hits = sum(1 for cell in cells if _looks_like_product(cell))
            if cells and hits >= 1 and hits / len(cells) >= 0.7:
                result["sku"] = col
                taken.add(col)
                break
        else:
            return None

    if not any(key in result for key in ("quantity", "available_quantity", "csp", "value")):
        identity = result.get("sku", result.get("description", 0))
        for col in range(width):
            if col in taken or col <= identity:
                continue
            cells = [_cell(row, col) for row in sample if _cell(row, col)]
            numbers = [parse_number(cell) for cell in cells]
            whole = [n for n in numbers if n is not None and n > 0 and float(n).is_integer()]
            if cells and len(whole) / len(cells) >= 0.9 and max(whole) <= 5000:
                result["quantity"] = col
                break
        else:
            return None
    return result if _is_usable_mapping(result) else None


def _identity_cell(row: list[str], mapping: dict[str, int]) -> str:
    """The product cell of a row: the SKU column, else the description column."""
    return _cell(row, mapping.get("sku")) or _cell(row, mapping.get("description"))


def _capture_summary_rows(analysis: TableAnalysis) -> None:
    for row in analysis.data_rows:
        if not _is_summary_row(row, analysis.mapping):
            continue
        numbers = [parse_number(cell) for cell in row]
        numbers = [number for number in numbers if number is not None]
        if analysis.total_quantity is None and numbers:
            analysis.total_quantity = numbers[0]
        if analysis.total_value is None and len(numbers) > 1:
            analysis.total_value = numbers[-1]


def _cell(row: list[str], index: int | None) -> str:
    if index is None or index >= len(row):
        return ""
    return normalize_whitespace(row[index])


def _is_summary_row(row: list[str], mapping: dict[str, int]) -> bool:
    """A totals row: 'Total ...', or a row with numbers but no product (e.g. '130 | 751625')."""
    text = normalize_whitespace(" ".join(row))
    key = header_key(text)
    if any(key.startswith(prefix) for prefix in SUMMARY_ROW_PREFIXES):
        return True
    if re.match(r"total\s+order\s+qty", text, re.IGNORECASE):
        return True
    identity = _identity_cell(row, mapping)
    if identity and header_key(identity).startswith(SUMMARY_ROW_PREFIXES):
        return True
    if "gt_number" in mapping:
        return False  # allocation rows are identified by their GT number, not a product
    if not identity:
        return sum(1 for cell in row if parse_number(cell) is not None) >= 2
    return (
        parse_number(identity) is not None
        and not re.search(r"[A-Za-z]", identity)
        and len(re.sub(r"\D", "", identity)) <= 7  # a long number is a barcode, not a total
    )


def _row_is_data(row: list[str], mapping: dict[str, int]) -> bool:
    """A row with a product cell and a numeric quantity, and not a 'Total' row."""
    if _is_summary_row(row, mapping):
        return False
    identity = _identity_cell(row, mapping)
    quantity_col = mapping.get("quantity", mapping.get("available_quantity"))
    if not identity or quantity_col is None:
        return False
    quantity = parse_number(_cell(row, quantity_col))
    return quantity is not None


def merge_continuations(tables: list[ExtractedTable]) -> list[ExtractedTable]:
    """Give headerless tables that continue the previous table (page break) its headers.

    A PDF table that runs over a page break is parsed as a second table without headers.
    It continues the table right before it when it has the same number of columns and its
    rows look like order lines (a product cell and a numeric quantity).
    """
    result: list[ExtractedTable] = []
    previous: TableAnalysis | None = None
    for table in tables:
        analysis = analyse_table(table)
        if analysis is not None:
            result.append(table)
            previous = analysis
            continue
        if previous is not None and not table.headers and table.rows:
            width = len(previous.headers)
            rows = [row for row in table.rows if any(cell for cell in row)]
            same_width = [row for row in rows if len(row) == width]
            data = [row for row in same_width if _row_is_data(row, previous.mapping)]
            if rows and len(same_width) == len(rows) and len(data) >= max(1, len(rows) - 1):
                result.append(
                    ExtractedTable(
                        rows=table.rows,
                        source_reference=table.source_reference,
                        headers=list(previous.headers),
                        context=table.context,
                        sheet_name=table.sheet_name,
                    )
                )
                continue
        result.append(table)
        previous = None
    return result


def _sku_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", normalize_whitespace(value).lower())


def _table_quantities(analysis: TableAnalysis) -> dict[str, float]:
    quantities: dict[str, float] = {}
    for row in analysis.data_rows:
        if _is_summary_row(row, analysis.mapping):
            continue
        identity = _identity_cell(row, analysis.mapping)
        quantity = parse_number(_cell(row, analysis.mapping.get("quantity")))
        if identity and quantity is not None:
            key = _sku_key(identity)
            quantities[key] = quantities.get(key, 0.0) + quantity
    return quantities


def split_breakdowns(
    analyses: list[TableAnalysis],
) -> tuple[list[TableAnalysis], list[TableAnalysis]]:
    """Separate real order tables from tables that only repeat them.

    System emails list the order once ("Order Items") and then again split per warehouse
    ("Order Punching": 3 pieces from one warehouse, 2 from another). Adding both counts
    every SKU twice. A later priced/request table whose SKUs are all already present, with
    no larger quantity, is a breakdown of the earlier table: it is kept aside (its precise
    unit prices still refine the main lines) and is not added to the order.
    Allocation tables carry their own GT numbers and are never treated as breakdowns.
    """
    accepted: list[TableAnalysis] = []
    breakdowns: list[TableAnalysis] = []
    seen: dict[str, float] = {}
    for analysis in analyses:
        if analysis.kind not in {"priced_items", "request"}:
            accepted.append(analysis)
            continue
        quantities = _table_quantities(analysis)
        if (
            seen
            and quantities
            and all(key in seen and quantities[key] <= seen[key] + 1e-9 for key in quantities)
        ):
            breakdowns.append(analysis)
            continue
        accepted.append(analysis)
        for key, quantity in quantities.items():
            seen[key] = seen.get(key, 0.0) + quantity
    return accepted, breakdowns


def refine_prices_from_breakdowns(
    lines: list[LineCandidate], breakdowns: list[TableAnalysis]
) -> int:
    """Use the exact unit prices of breakdown rows (e.g. 1,151.28) for the rounded main lines.

    The main table shows a rounded value (1,151); the split tables show the exact price the
    system billed. A main line adopts the exact price only when it reproduces its value to
    within a rupee, so a different price is never swapped in. Returns how many were refined.
    """
    exact: dict[str, tuple[float, float]] = {}
    for analysis in breakdowns:
        for row in analysis.data_rows:
            if _is_summary_row(row, analysis.mapping):
                continue
            identity = _identity_cell(row, analysis.mapping)
            unit = parse_money(_cell(row, analysis.mapping.get("unit_price")))
            if identity and unit is not None:
                exact.setdefault(_sku_key(identity), (unit, 0.0))
    refined = 0
    for line in lines:
        found = exact.get(_sku_key(line.sku))
        if not found or line.quantity is None or line.quantity <= 0 or line.value is None:
            continue
        unit = found[0]
        total = round(unit * line.quantity, 2)
        if abs(total - line.value) <= 1.0 and total != line.value:
            line.unit_price = unit
            line.value = total
            refined += 1
    return refined


_KEY_VALUE_LABELS = {
    "customer code": "customer_code",
    "customercode": "customer_code",
    "party": "party",
    "party name": "party",
    "ship to": "delivery_address",
    "gt no": "gt_number",
}


def key_value_fields(tables: list[ExtractedTable]) -> dict[str, str]:
    """Two-column 'label | value' tables of system emails: customer code, party, ship-to."""
    found: dict[str, str] = {}
    for table in tables:
        for row in table.all_rows:
            cells = [normalize_whitespace(cell) for cell in row if normalize_whitespace(cell)]
            if len(cells) != 2:
                continue
            field_name = _KEY_VALUE_LABELS.get(cells[0].lower())
            if field_name and field_name not in found:
                found[field_name] = cells[1]
    return found


def extract_system_fields(text: str | None) -> SystemFields:
    flat = normalize_whitespace(text)
    fields = SystemFields()
    if not flat:
        return fields

    fields.gt_base = _first_group(r"GT\s*Base\s*[:：]\s*(GT[0-9A-Z]+)", flat)
    fields.gt_final = _first_group(r"GT\s*Final\s*[:：]\s*(GT[0-9A-Z]+)", flat)
    fields.gt_numbers = extract_gt_numbers(flat)

    party = _first_group(
        r"\bParty\s*[:：]\s*(.+?)(?=\s+(?:Delivery Date|Channel|Delivery Address|Contact|Status|Order Items|Total)\s*[:：]|$)",
        flat,
    )
    fields.party = normalize_whitespace(party) or None

    status_raw = _first_group(
        r"\bStatus\s*[:：]\s*(.+?)(?=\s+(?:Order Items|Total|⚠|👉|Vijay|Thanks|Regards|$))",
        flat,
    )
    fields.status_raw = normalize_whitespace(status_raw)
    fields.status = status_normalize(fields.status_raw)

    fields.delivery_date = _first_group(
        r"\bDelivery Date\s*[:：]\s*([0-9]{1,2}-[A-Za-z]{3}-[0-9]{4})", flat
    )
    fields.channel = _first_group(r"\bChannel\s*[:：]\s*([A-Za-z0-9 ]{1,20})", flat)
    fields.contact = _first_group(
        r"\bContact\s*[:：]\s*(.+?)(?=\s+(?:Status|Order Items|Total)\s*[:：]|$)", flat
    )
    fields.delivery_address = _first_group(
        r"\bDelivery Address\s*[:：]\s*(.+?)(?=\s+(?:Contact|Status|Order Items|Total)\s*[:：]|$)",
        flat,
    )
    fields.created_by = _first_group(
        r"Order created by\s*[:：]?\s*([A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+|[A-Za-z][A-Za-z .'\-]{1,60}?)(?=\s+(?:GT Base|GT Final|Party|Delivery|Channel|Contact|Status|Order Items|Total)\s*[:：]|$)",
        flat,
    )

    total_match = re.search(
        r"\bTotal\s*[:：]\s*Qty\s*([\d,]+)\s*\|\s*[^0-9]{0,8}([\d,]+)",
        flat,
        re.IGNORECASE,
    )
    if total_match:
        fields.total_quantity = parse_number(total_match.group(1))
        fields.total_value = parse_number(total_match.group(2))

    if not fields.party and fields.gt_numbers:
        fields.party = None
    return fields


def _first_group(pattern: str, text: str) -> str:
    match = re.search(pattern, text, re.IGNORECASE | re.DOTALL)
    return normalize_whitespace(match.group(1)) if match else ""


class OrderExtractor:
    """Extract order evidence from every supported document type."""

    def __init__(self) -> None:
        self._sequence = 0

    def extract(self, document: ExtractedDocument) -> list[Snapshot]:
        snapshots: list[Snapshot] = []
        if document.messages:
            for message in document.messages:
                snapshots.extend(self._extract_from_message(document, message))
        else:
            snapshots.extend(self._extract_from_document(document))
        return snapshots

    def _extract_from_message(
        self, document: ExtractedDocument, message: EmailMessage
    ) -> list[Snapshot]:
        timestamp = message.timestamp
        if document.file_type == "pdf":
            timestamp = _pdf_system_timestamp(document.text) or timestamp
        return self._extract_content(
            document=document,
            text=message.body,
            tables=message.tables,
            timestamp=timestamp,
            source_reference=message.source_reference,
        )

    def _extract_from_document(self, document: ExtractedDocument) -> list[Snapshot]:
        return self._extract_content(
            document=document,
            text=document.text,
            tables=document.tables,
            timestamp=document.messages[0].timestamp if document.messages else None,
            source_reference=f"{document.path.name}#document",
        )

    def _extract_content(
        self,
        *,
        document: ExtractedDocument,
        text: str,
        tables: list[ExtractedTable],
        timestamp: datetime | None,
        source_reference: str,
    ) -> list[Snapshot]:
        fields = extract_system_fields(text)
        instructions = detect_instructions(text)
        if not any(analyse_table(table) for table in tables):
            # item rows printed as plain text (a retailer's PO PDF): read them as a table
            from processing.text_tables import tables_from_text

            tables = [*tables, *tables_from_text(text, source_reference)]
        tables = merge_continuations(tables)
        all_analyses = [analysis for table in tables if (analysis := analyse_table(table))]
        analyses, breakdowns = split_breakdowns(all_analyses)
        key_values = key_value_fields(tables)
        if not fields.party and key_values.get("party"):
            fields.party = key_values["party"]
        if not fields.delivery_address and key_values.get("delivery_address"):
            fields.delivery_address = key_values["delivery_address"]
        snapshots = self._snapshots_from_analyses(
            document, text, fields, instructions, analyses, timestamp, source_reference
        )
        if not any(snapshot.lines for snapshot in snapshots):
            # no usable table: try order lines written as sentences; they replace an
            # instruction-only snapshot because they carry the actual order
            from_text = self._snapshots_from_text(document, text, fields, timestamp, source_reference)
            if from_text:
                snapshots = from_text
        for snapshot in snapshots:
            if snapshot.lines and breakdowns:
                refine_prices_from_breakdowns(snapshot.lines, breakdowns)
            if key_values.get("customer_code"):
                snapshot.metadata["customer_code"] = key_values["customer_code"]
            if any(analysis.inferred for analysis in analyses):
                snapshot.metadata["columns_inferred"] = True
                snapshot.notes.append(
                    "Product/quantity columns were guessed from the cell contents because "
                    "the headers were not recognised."
                )
        return snapshots

    def _snapshots_from_text(
        self,
        document: ExtractedDocument,
        text: str,
        fields: SystemFields,
        timestamp: datetime | None,
        source_reference: str,
    ) -> list[Snapshot]:
        """Order lines written as plain sentences ('Ginza pro Blue 65 nos @3250/- per piece')."""
        from processing.text_orders import parse_text_order_lines

        parsed = parse_text_order_lines(text)
        if not parsed:
            return []
        lines = [
            LineCandidate(
                sku=item.product,
                description=item.product,
                quantity=item.quantity,
                mrp=None,
                csp=None,
                discount_percent=None,
                value=round(item.quantity * item.unit_price, 2) if item.unit_price is not None else None,
                unit_price=item.unit_price,
                line_status=None,
                gt_number=None,
                order_number=None,
                evidence_type="requested",
                source_reference=f"{source_reference}/text-line-{index}",
                timestamp=timestamp,
                authority=0,
                sku_is_code=False,
                raw={"text": item.source_text},
            )
            for index, item in enumerate(parsed, start=1)
        ]
        snapshot = self._make_snapshot(
            document=document,
            kind="request",
            party=fields.party,
            gt_numbers=[],
            status="Unknown",
            lines=lines,
            timestamp=timestamp,
            authority=AUTHORITY["request"],
            source_reference=source_reference,
            instructions=detect_instructions(text),
            total_quantity=sum(line.quantity or 0 for line in lines) or None,
            total_value=None,
            metadata={"table_kind": "text_sentence", "text_parsed": True},
        )
        snapshot.notes.append("Order lines were read from plain sentences in the email text.")
        return [snapshot]

    def _snapshots_from_analyses(
        self,
        document: ExtractedDocument,
        text: str,
        fields: SystemFields,
        instructions: list[dict[str, str]],
        analyses: list[TableAnalysis],
        timestamp: datetime | None,
        source_reference: str,
    ) -> list[Snapshot]:
        snapshots: list[Snapshot] = []
        allocation = [item for item in analyses if item.kind == "allocation"]
        priced = [item for item in analyses if item.kind == "priced_items"]
        requests = [item for item in analyses if item.kind == "request"]
        inventory = [item for item in analyses if item.kind == "available_inventory"]

        if allocation:
            lines = self._lines_from_analyses(
                allocation, evidence_type="allocated", timestamp=timestamp
            )
            status = _status_from_lines(lines) or "Unknown"
            gt_numbers = _unique(
                [gt for line in lines if line.gt_number for gt in [line.gt_number]]
                + fields.gt_numbers
            )
            total_quantity = next(
                (item.total_quantity for item in allocation if item.total_quantity is not None),
                None,
            )
            if total_quantity is None:
                total_quantity = sum(line.quantity or 0 for line in lines) or None
            total_value = next(
                (item.total_value for item in allocation if item.total_value is not None),
                None,
            )
            snapshots.append(
                self._make_snapshot(
                    document=document,
                    kind="allocation_record",
                    party=fields.party,
                    gt_numbers=gt_numbers,
                    status=status,
                    lines=lines,
                    timestamp=timestamp,
                    authority=AUTHORITY["allocation_record"],
                    source_reference=source_reference,
                    instructions=instructions,
                    total_quantity=total_quantity,
                    total_value=total_value,
                    metadata={
                        "table_kind": "allocation",
                        "order_numbers": _unique(
                            [line.order_number for line in lines if line.order_number]
                        ),
                        "status_mix": _status_counts(lines),
                    },
                )
            )

        if fields.gt_numbers and priced:
            lines = self._lines_from_analyses(
                priced,
                evidence_type="gt_created",
                timestamp=timestamp,
                default_gt=fields.gt_final or fields.gt_base,
                default_status=_line_status_for(fields.status),
            )
            status = fields.status if fields.status != "Unknown" else _status_from_lines(lines)
            total_quantity = fields.total_quantity
            if total_quantity is None:
                total_quantity = sum(line.quantity or 0 for line in lines) or None
            snapshots.append(
                self._make_snapshot(
                    document=document,
                    kind="system_gt_creation",
                    party=fields.party,
                    gt_numbers=fields.gt_numbers,
                    status=status or "Unknown",
                    lines=lines,
                    timestamp=timestamp,
                    authority=AUTHORITY["system_gt_creation"],
                    source_reference=source_reference,
                    instructions=instructions,
                    total_quantity=total_quantity,
                    total_value=fields.total_value,
                    metadata={
                        "gt_base": fields.gt_base,
                        "gt_final": fields.gt_final,
                        "status_raw": fields.status_raw,
                        "delivery_date": fields.delivery_date,
                        "channel": fields.channel,
                        "contact": fields.contact,
                        "delivery_address": fields.delivery_address,
                        "created_by": fields.created_by,
                    },
                )
            )
        elif priced and not allocation:
            lines = self._lines_from_analyses(
                priced, evidence_type="requested", timestamp=timestamp
            )
            snapshots.append(
                self._make_snapshot(
                    document=document,
                    kind="revised_request",
                    party=fields.party,
                    gt_numbers=fields.gt_numbers,
                    status=_instruction_status(instructions) or "Unknown",
                    lines=lines,
                    timestamp=timestamp,
                    authority=AUTHORITY["revised_request"],
                    source_reference=source_reference,
                    instructions=instructions,
                    # a stated "130 | 751625" totals row is kept so the validator can check it
                    total_quantity=next(
                        (item.total_quantity for item in priced if item.total_quantity is not None),
                        None,
                    )
                    or sum(line.quantity or 0 for line in lines)
                    or None,
                    total_value=next(
                        (item.total_value for item in priced if item.total_value is not None), None
                    ),
                    metadata={"table_kind": "priced_request"},
                )
            )

        if requests and not allocation and not priced:
            lines = self._lines_from_analyses(
                requests, evidence_type="requested", timestamp=timestamp
            )
            status = _instruction_status(instructions) or "Unknown"
            total_quantity = next(
                (item.total_quantity for item in requests if item.total_quantity is not None),
                None,
            )
            if total_quantity is None:
                total_quantity = sum(line.quantity or 0 for line in lines) or None
            kind = "revised_request" if _has_revision(instructions) else "request"
            snapshots.append(
                self._make_snapshot(
                    document=document,
                    kind=kind,
                    party=fields.party,
                    gt_numbers=fields.gt_numbers,
                    status=status,
                    lines=lines,
                    timestamp=timestamp,
                    authority=AUTHORITY[kind],
                    source_reference=source_reference,
                    instructions=instructions,
                    total_quantity=total_quantity,
                    total_value=next(
                        (item.total_value for item in requests if item.total_value is not None), None
                    ),
                    metadata={"table_kind": "request"},
                )
            )

        if inventory:
            lines = self._lines_from_analyses(
                inventory, evidence_type="available_inventory", timestamp=timestamp
            )
            snapshots.append(
                self._make_snapshot(
                    document=document,
                    kind="available_inventory",
                    party=fields.party,
                    gt_numbers=fields.gt_numbers,
                    status="Unknown",
                    lines=lines,
                    timestamp=timestamp,
                    authority=AUTHORITY["available_inventory"],
                    source_reference=source_reference,
                    instructions=instructions,
                    total_quantity=sum(line.quantity or 0 for line in lines) or None,
                    total_value=None,
                    metadata={"table_kind": "available_inventory"},
                )
            )

        if not snapshots and instructions:
            snapshots.append(
                self._make_snapshot(
                    document=document,
                    kind="instruction",
                    party=fields.party,
                    gt_numbers=fields.gt_numbers,
                    status=_instruction_status(instructions) or "Unknown",
                    lines=[],
                    timestamp=timestamp,
                    authority=AUTHORITY["instruction"],
                    source_reference=source_reference,
                    instructions=instructions,
                    total_quantity=None,
                    total_value=None,
                    metadata={"instruction_only": True},
                )
            )

        return snapshots

    def _lines_from_analyses(
        self,
        analyses: list[TableAnalysis],
        *,
        evidence_type: str,
        timestamp: datetime | None,
        default_gt: str | None = None,
        default_status: str | None = None,
    ) -> list[LineCandidate]:
        lines: list[LineCandidate] = []
        for analysis in analyses:
            for row_index, row in enumerate(analysis.data_rows, start=1):
                if _is_summary_row(row, analysis.mapping):
                    continue
                line = _line_from_row(
                    row=row,
                    row_index=row_index,
                    mapping=analysis.mapping,
                    evidence_type=evidence_type,
                    source_reference=f"{analysis.table.source_reference}/row-{row_index}",
                    timestamp=timestamp,
                    default_gt=default_gt,
                    default_status=default_status,
                )
                if line is not None:
                    lines.append(line)
        return lines

    def _make_snapshot(
        self,
        *,
        document: ExtractedDocument,
        kind: str,
        party: str | None,
        gt_numbers: list[str],
        status: str,
        lines: list[LineCandidate],
        timestamp: datetime | None,
        authority: int,
        source_reference: str,
        instructions: list[dict[str, str]],
        total_quantity: float | None,
        total_value: float | None,
        metadata: dict[str, Any],
    ) -> Snapshot:
        self._sequence += 1
        return Snapshot(
            document_source_id=document.source_id,
            document_kind=kind,
            party=party,
            gt_numbers=_unique(gt_numbers),
            status=status,
            lines=lines,
            timestamp=timestamp,
            authority=authority,
            source_reference=source_reference,
            instructions=instructions,
            total_quantity=total_quantity,
            total_value=total_value,
            metadata={
                **metadata,
                "filename": document.path.name,
                "file_type": document.file_type,
                "relative_path": document.metadata.get("relative_path", document.path.name),
            },
            sequence=self._sequence,
        )


_FREE_WORD = re.compile(
    r"^\W*(?:free(?: of (?:cost|charge))?|f\.?o\.?c\.?|complimentary|gratis|no charge|nil)\W*$",
    re.IGNORECASE,
)
_FREE_REMARK = re.compile(r"\([^)]*\b(?:free|foc|complimentary)\b[^)]*\)", re.IGNORECASE)


def _line_from_row(
    *,
    row: list[str],
    row_index: int,
    mapping: dict[str, int],
    evidence_type: str,
    source_reference: str,
    timestamp: datetime | None,
    default_gt: str | None,
    default_status: str | None,
) -> LineCandidate | None:
    sku_raw = _cell(row, mapping.get("sku"))
    description_raw = _cell(row, mapping.get("description"))
    quantity = parse_number(_cell(row, mapping.get("quantity")))
    if quantity is None:
        quantity = parse_number(_cell(row, mapping.get("available_quantity")))
    if quantity is None:
        return None

    sku = sku_raw
    description = description_raw
    if not sku and description:
        sku = description
    if not sku:
        return None
    if normalize_whitespace(sku).upper() in {"TOTAL", "GRAND TOTAL"}:
        return None
    if not description:
        description = sku

    csp = parse_money(_cell(row, mapping.get("csp")))
    unit_price = parse_money(_cell(row, mapping.get("unit_price")))
    mrp = parse_money(_cell(row, mapping.get("mrp")))
    value = parse_money(_cell(row, mapping.get("value")))
    discount = parse_percent(_cell(row, mapping.get("discount")))
    if unit_price is None and value is None and csp is None and discount is None:
        # a free item: the price cell says so ("FOC", "Free"), or the product carries a
        # "(Free with ...)" remark and no price. An explicit 0 is not the same as an unknown price.
        price_cells = [_cell(row, mapping.get(name)) for name in ("unit_price", "value")]
        if any(_FREE_WORD.match(text) for text in price_cells if text) or _FREE_REMARK.search(
            f"{sku_raw} {description_raw}"
        ):
            unit_price = 0.0
    line_status_raw = _cell(row, mapping.get("line_status"))
    gt_number = normalize_gt(_cell(row, mapping.get("gt_number"))) or default_gt
    order_number = _cell(row, mapping.get("order_number")) or None

    line_status = status_normalize(line_status_raw) if line_status_raw else default_status
    if line_status == "Unknown":
        line_status = default_status

    effective_evidence = evidence_type
    if evidence_type == "allocated" and line_status == "Confirmed":
        effective_evidence = "confirmed"

    raw = {
        header: value
        for header, value in zip(
            [str(index) for index in range(len(row))],
            row,
        )
    }
    return LineCandidate(
        sku=normalize_whitespace(sku),
        description=normalize_whitespace(description),
        quantity=quantity,
        mrp=mrp,
        csp=csp,
        discount_percent=discount,
        value=value,
        unit_price=unit_price,
        line_status=line_status,
        gt_number=gt_number,
        order_number=order_number,
        evidence_type=effective_evidence,
        source_reference=source_reference,
        timestamp=timestamp,
        authority=0,
        sku_is_code=is_sku_code(sku),
        raw=raw,
    )


def _line_status_for(status: str) -> str:
    if status == "Auto-approved":
        return "Confirmed"
    if status in {"Pending approval", "Rejected", "On hold", "Allocated", "Confirmed"}:
        return status
    return "Unknown"


def _status_from_lines(lines: list[LineCandidate]) -> str:
    statuses = [line.line_status for line in lines if line.line_status]
    if not statuses:
        return "Unknown"
    unique = _unique(statuses)
    if len(unique) == 1:
        return unique[0] or "Unknown"
    if "Allocated" in unique:
        return "Allocated"
    if "Confirmed" in unique:
        return "Confirmed"
    return unique[0] or "Unknown"


def _status_counts(lines: list[LineCandidate]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for line in lines:
        status = line.line_status or "Unknown"
        counts[status] = counts.get(status, 0) + 1
    return counts


def _instruction_status(instructions: list[dict[str, str]]) -> str | None:
    kinds = {item["type"] for item in instructions}
    if "REJECTED" in kinds:
        return "Rejected"
    if "HOLD" in kinds:
        return "On hold"
    if "APPROVED" in kinds or "AUTO_APPROVED" in kinds:
        return "Confirmed"
    return None


def _has_revision(instructions: list[dict[str, str]]) -> bool:
    return any(item["type"] in {"REVISE", "HOLD"} for item in instructions)


def _unique(values: list[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not value:
            continue
        key = value.lower()
        if key in seen:
            continue
        seen.add(key)
        result.append(value)
    return result


def _pdf_system_timestamp(text: str) -> datetime | None:
    from processing.utils import most_relevant_date, parse_datetime

    match = re.search(
        r"From\s*:\s*GT Ordering System.*?Date\s*:\s*(.+?)\s*Subject\s*:",
        text,
        re.IGNORECASE | re.DOTALL,
    )
    if match:
        parsed = parse_datetime(match.group(1))
        if parsed:
            return parsed
    if "GT Ordering System" in text:
        dates = []
        for match in re.finditer(r"Date\s*:\s*(.+?)(?:\n|Subject)", text, re.IGNORECASE):
            parsed = parse_datetime(match.group(1))
            if parsed:
                dates.append(parsed)
        if dates:
            return min(dates)
    return most_relevant_date(text)
