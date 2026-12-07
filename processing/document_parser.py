"""Word, plain-text, and CSV extraction."""

from __future__ import annotations

import csv
import io
from datetime import datetime, timezone
from pathlib import Path

from config.settings import Settings, get_settings
from processing.models import EmailMessage, ExtractedDocument
from processing.table_utils import build_extracted_table
from processing.utils import file_sha256, most_relevant_date, safe_read_text, truncate

try:
    from docx import Document as DocxDocument
except ImportError:  # pragma: no cover
    DocxDocument = None


def parse_document(path: Path, settings: Settings | None = None) -> ExtractedDocument:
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

    if suffix == ".docx":
        _parse_docx(path, document)
    elif suffix == ".doc":
        _parse_legacy_doc(path, document)
    elif suffix == ".csv":
        _parse_csv(path, document)
    else:
        document.text = safe_read_text(path)
        document.file_type = "text"
        document.metadata["encoding"] = "auto"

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
                metadata={"document_type": document.file_type},
            )
        )
    return document


def _parse_docx(path: Path, document: ExtractedDocument) -> None:
    if DocxDocument is None:
        document.errors.append("python-docx is not installed; cannot parse .docx")
        return
    try:
        docx = DocxDocument(str(path))
    except Exception as exc:
        document.errors.append(f"Unable to open DOCX: {exc}")
        return

    paragraphs = [para.text.strip() for para in docx.paragraphs if para.text.strip()]
    text_parts = list(paragraphs)
    for table_number, table in enumerate(docx.tables, start=1):
        rows = []
        for row in table.rows:
            rows.append([cell.text for cell in row.cells])
        extracted = build_extracted_table(
            rows,
            f"{path.name}#table-{table_number}",
            context=truncate("\n".join(paragraphs), 500),
        )
        if extracted is not None:
            document.tables.append(extracted)
            text_parts.append(
                "\n".join(" | ".join(row) for row in rows)
            )
    document.text = "\n\n".join(text_parts)
    document.metadata["paragraph_count"] = len(paragraphs)
    document.metadata["table_count"] = len(docx.tables)


def _parse_legacy_doc(path: Path, document: ExtractedDocument) -> None:
    try:
        import win32com.client  # type: ignore[import-not-found]
    except ImportError:
        document.errors.append(
            "Legacy .doc requires Microsoft Word (win32com) or conversion to .docx"
        )
        return

    word = None
    try:
        word = win32com.client.DispatchEx("Word.Application")
        word.Visible = False
        word.DisplayAlerts = 0
        word_doc = word.Documents.Open(str(path), ReadOnly=True)
        try:
            document.text = str(word_doc.Content.Text)
        finally:
            word_doc.Close(False)
        document.metadata["extraction_method"] = "win32com"
    except Exception as exc:
        document.errors.append(f"Unable to parse legacy .doc: {exc}")
    finally:
        if word is not None:
            try:
                word.Quit()
            except Exception:
                pass


def _parse_csv(path: Path, document: ExtractedDocument) -> None:
    text = safe_read_text(path)
    document.text = text
    document.file_type = "csv"
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    rows = list(csv.reader(io.StringIO(text), dialect))
    table = build_extracted_table(rows, f"{path.name}#csv-1")
    if table is not None:
        document.tables.append(table)
