"""Excel workbook extraction for .xlsx/.xlsm and legacy .xls files."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from config.settings import Settings, get_settings
from processing.models import EmailMessage, ExtractedDocument
from processing.table_utils import build_extracted_table
from processing.utils import file_sha256, most_relevant_date

try:
    from openpyxl import load_workbook
except ImportError:  # pragma: no cover
    load_workbook = None


def parse_excel(path: Path, settings: Settings | None = None) -> ExtractedDocument:
    settings = settings or get_settings()
    suffix = path.suffix.lower()
    source_id = file_sha256(path)
    document = ExtractedDocument(
        path=path,
        file_type=suffix.lstrip("."),
        text="",
        source_id=source_id,
        metadata={
            "source_id": source_id,
            "sha256": source_id,
            "filename": path.name,
            "size": path.stat().st_size,
            "modified_at": datetime.fromtimestamp(
                path.stat().st_mtime, tz=timezone.utc
            ).isoformat(),
        },
    )

    if suffix == ".xls":
        _parse_xls(path, document)
    else:
        _parse_xlsx(path, document)

    if document.text.strip() and not document.messages:
        document.messages.append(
            EmailMessage(
                index=0,
                sender="",
                recipients=[],
                cc=[],
                timestamp=most_relevant_date(document.text)
                or datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc),
                subject=path.stem,
                body=document.text,
                tables=list(document.tables),
                source_reference=f"{path.name}#document",
                metadata={"document_type": "excel"},
            )
        )
    return document


def _parse_xlsx(path: Path, document: ExtractedDocument) -> None:
    if load_workbook is None:
        document.errors.append("openpyxl is not installed; cannot parse Excel files")
        return
    try:
        workbook = load_workbook(str(path), data_only=True, read_only=True)
    except Exception as exc:
        document.errors.append(f"Unable to open workbook: {exc}")
        return

    text_parts: list[str] = []
    sheet_names: list[str] = []
    try:
        for sheet_name in workbook.sheetnames:
            sheet = workbook[sheet_name]
            rows = [list(row) for row in sheet.iter_rows(values_only=True)]
            cleaned_rows = [row for row in rows if any(cell not in (None, "") for cell in row)]
            if not cleaned_rows:
                continue
            sheet_names.append(sheet_name)
            table = build_extracted_table(
                cleaned_rows,
                f"{path.name}#sheet-{sheet_name}/table-1",
                context=f"Sheet: {sheet_name}",
                sheet_name=sheet_name,
            )
            if table is not None:
                document.tables.append(table)
            text_parts.append(f"--- Sheet: {sheet_name} ---")
            for row in cleaned_rows:
                values = [str(cell) for cell in row if cell not in (None, "")]
                if values:
                    text_parts.append(" | ".join(values))
    finally:
        workbook.close()

    document.text = "\n".join(text_parts)
    document.metadata["sheet_names"] = sheet_names
    document.metadata["table_count"] = len(document.tables)


def _parse_xls(path: Path, document: ExtractedDocument) -> None:
    try:
        import xlrd  # type: ignore[import-not-found]
    except ImportError:
        document.errors.append(
            "Legacy .xls requires the xlrd package (pip install xlrd)"
        )
        return

    try:
        workbook = xlrd.open_workbook(str(path))
    except Exception as exc:
        document.errors.append(f"Unable to open legacy Excel workbook: {exc}")
        return

    text_parts: list[str] = []
    sheet_names: list[str] = []
    for sheet in workbook.sheets():
        rows: list[list[Any]] = []
        for row_index in range(sheet.nrows):
            row: list[Any] = []
            for cell in sheet.row(row_index):
                row.append(cell.value)
            rows.append(row)
        cleaned_rows = [row for row in rows if any(cell not in (None, "") for cell in row)]
        if not cleaned_rows:
            continue
        sheet_names.append(sheet.name)
        table = build_extracted_table(
            cleaned_rows,
            f"{path.name}#sheet-{sheet.name}/table-1",
            context=f"Sheet: {sheet.name}",
            sheet_name=sheet.name,
        )
        if table is not None:
            document.tables.append(table)
        text_parts.append(f"--- Sheet: {sheet.name} ---")
        for row in cleaned_rows:
            values = [str(cell) for cell in row if cell not in (None, "")]
            if values:
                text_parts.append(" | ".join(values))

    document.text = "\n".join(text_parts)
    document.metadata["sheet_names"] = sheet_names
    document.metadata["table_count"] = len(document.tables)
