"""PDF text and table extraction.

Tables and text are extracted with pdfplumber. PyMuPDF is used as a fallback
for text extraction and, when explicitly enabled, for OCR of scanned pages.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from config.settings import Settings, get_settings
from processing.attachments import extract_attachment_refs_from_text
from processing.models import EmailMessage, ExtractedDocument, ExtractedTable
from processing.table_utils import build_extracted_table
from processing.utils import file_sha256, most_relevant_date, normalize_whitespace, truncate

logger = logging.getLogger("gt_order_automation")

try:
    import pdfplumber
except ImportError:  # pragma: no cover - handled at runtime
    pdfplumber = None

try:
    import pymupdf  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    try:
        import fitz as pymupdf  # type: ignore[import-not-found]
    except ImportError:
        pymupdf = None

logging.getLogger("pdfminer").setLevel(logging.ERROR)


def parse_pdf(path: Path, settings: Settings | None = None) -> ExtractedDocument:
    settings = settings or get_settings()
    source_id = file_sha256(path)
    document = ExtractedDocument(
        path=path,
        file_type="pdf",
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

    text_parts: list[str] = []
    pages: list[dict[str, Any]] = []

    if pdfplumber is not None:
        try:
            with pdfplumber.open(str(path)) as pdf:
                document.metadata["page_count"] = len(pdf.pages)
                for page_number, page in enumerate(pdf.pages, start=1):
                    page_text = page.extract_text() or ""
                    page_ref = f"{path.name}#page-{page_number}"
                    text_parts.append(f"--- Page {page_number} ---\n{page_text}")
                    page_tables: list[ExtractedTable] = []
                    try:
                        raw_tables = page.extract_tables() or []
                    except Exception as exc:  # pdfplumber can fail on odd PDFs
                        document.errors.append(
                            f"Table extraction failed on page {page_number}: {exc}"
                        )
                        raw_tables = []
                    for table_number, raw_table in enumerate(raw_tables, start=1):
                        table = build_extracted_table(
                            raw_table,
                            f"{page_ref}/table-{table_number}",
                            context=truncate(page_text, 500),
                        )
                        if table is not None:
                            document.tables.append(table)
                            page_tables.append(table)
                    pages.append(
                        {
                            "page": page_number,
                            "char_count": len(page_text),
                            "table_count": len(page_tables),
                            "image_count": len(getattr(page, "images", []) or []),
                        }
                    )
                    if settings.ocr_enabled and len(page_text.strip()) < 20:
                        ocr_text = _ocr_pdf_page(path, page_number, settings)
                        if ocr_text:
                            document.tables.extend(
                                _tables_from_ocr_text(
                                    ocr_text, f"{path.name}#page-{page_number}/ocr"
                                )
                            )
                            text_parts.append(f"--- OCR Page {page_number} ---\n{ocr_text}")
        except Exception as exc:
            document.errors.append(f"pdfplumber failed: {exc}")
            logger.warning("pdfplumber failed for %s: %s", path, exc)

    full_text = normalize_pdf_text("\n".join(text_parts))
    if not full_text.strip() and pymupdf is not None:
        try:
            with pymupdf.open(str(path)) as pdf:
                fallback_parts = []
                for page_number, page in enumerate(pdf, start=1):
                    fallback_parts.append(
                        f"--- Page {page_number} ---\n{page.get_text('text')}"
                    )
                full_text = "\n".join(fallback_parts)
                document.metadata.setdefault("page_count", len(pdf))
                document.metadata["text_extraction_fallback"] = "pymupdf"
        except Exception as exc:
            document.errors.append(f"pymupdf fallback failed: {exc}")
            logger.error("pymupdf fallback failed for %s: %s", path, exc)

    document.text = full_text
    document.metadata["pages"] = pages
    document.metadata["has_text"] = bool(full_text.strip())
    # a Gmail email printed to PDF lists its attachments by name: they are read WITH it
    document.metadata["referenced_attachments"] = extract_attachment_refs_from_text(full_text)
    document.metadata["date"] = (
        most_relevant_date(full_text).isoformat() if most_relevant_date(full_text) else None
    )

    if full_text.strip():
        document.messages.append(
            EmailMessage(
                index=0,
                sender=_first_header(full_text, "From"),
                recipients=_all_emails(full_text),
                cc=[],
                timestamp=most_relevant_date(full_text),
                subject=_first_header(full_text, "Subject") or path.stem,
                body=full_text,
                tables=list(document.tables),
                source_reference=f"{path.name}#document",
                metadata={"document_type": "pdf"},
            )
        )
    return document


def normalize_pdf_text(text: str) -> str:
    lines = []
    for line in text.splitlines():
        stripped = normalize_whitespace(line)
        lines.append(stripped)
    return "\n".join(lines).strip()


def _first_header(text: str, header: str) -> str:
    import re

    match = re.search(rf"^{header}\s*:\s*(.+)$", text, re.IGNORECASE | re.MULTILINE)
    return normalize_whitespace(match.group(1)) if match else ""


def _all_emails(text: str) -> list[str]:
    from processing.utils import extract_emails

    return extract_emails(text)


def _ocr_pdf_page(path: Path, page_number: int, settings: Settings) -> str:
    if pymupdf is None:
        return ""
    try:
        import pytesseract  # type: ignore[import-not-found]
        from PIL import Image  # type: ignore[import-not-found]
        import io
    except ImportError:
        logger.info("OCR requested but pytesseract/Pillow is not installed")
        return ""
    try:
        with pymupdf.open(str(path)) as pdf:
            page = pdf[page_number - 1]
            pix = page.get_pixmap(dpi=200)
            image = Image.open(io.BytesIO(pix.tobytes("png")))
            return pytesseract.image_to_string(image, lang=settings.ocr_language)
    except Exception as exc:
        logger.warning("OCR failed for %s page %s: %s", path, page_number, exc)
        return ""


def _tables_from_ocr_text(text: str, source_reference: str) -> list[ExtractedTable]:
    # OCR text rarely preserves table structure; keep it as searchable context.
    table = build_extracted_table([[text]], source_reference, context=text[:500], force_header=True)
    return [table] if table else []
