"""Determine the real file format and the parser responsible for it."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from config.settings import (
    EMAIL_EXTENSIONS,
    EXCEL_EXTENSIONS,
    HTML_EXTENSIONS,
    IMAGE_EXTENSIONS,
    MHTML_EXTENSIONS,
    PDF_EXTENSIONS,
    TEXT_EXTENSIONS,
    WORD_EXTENSIONS,
)


class FileKind(str, Enum):
    PDF = "pdf"
    DOCX = "docx"
    DOC = "doc"
    XLSX = "xlsx"
    XLS = "xls"
    HTML = "html"
    MHTML = "mhtml"
    EML = "eml"
    TEXT = "text"
    CSV = "csv"
    IMAGE = "image"
    UNKNOWN = "unknown"


@dataclass
class FileClassification:
    kind: FileKind
    parser: str
    reason: str


def _head(path: Path, size: int = 4096) -> bytes:
    with path.open("rb") as handle:
        return handle.read(size)


def classify_file(path: Path) -> FileClassification:
    suffix = path.suffix.lower()
    try:
        head = _head(path)
    except OSError:
        head = b""

    if head.startswith(b"%PDF") or suffix in PDF_EXTENSIONS:
        return FileClassification(FileKind.PDF, "pdf_parser", "PDF signature/extension")

    if suffix in MHTML_EXTENSIONS:
        return FileClassification(FileKind.MHTML, "email_parser", "MHTML extension")
    if suffix in EMAIL_EXTENSIONS:
        return FileClassification(FileKind.EML, "email_parser", "EML extension")

    if head.startswith(b"PK\x03\x04"):
        if suffix in EXCEL_EXTENSIONS:
            return FileClassification(FileKind.XLSX, "excel_parser", "ZIP signature + Excel extension")
        if suffix in WORD_EXTENSIONS:
            return FileClassification(FileKind.DOCX, "document_parser", "ZIP signature + Word extension")
        return FileClassification(FileKind.DOCX, "document_parser", "ZIP-based Office document")

    if head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        if suffix in EXCEL_EXTENSIONS:
            return FileClassification(FileKind.XLS, "excel_parser", "OLE signature + Excel extension")
        return FileClassification(FileKind.DOC, "document_parser", "OLE signature + Word extension")

    if suffix in EXCEL_EXTENSIONS:
        return FileClassification(FileKind.XLSX, "excel_parser", "Excel extension")
    if suffix in WORD_EXTENSIONS:
        kind = FileKind.DOCX if suffix == ".docx" else FileKind.DOC
        return FileClassification(kind, "document_parser", "Word extension")

    if suffix in HTML_EXTENSIONS:
        return FileClassification(FileKind.HTML, "email_parser", "HTML extension")

    if suffix in IMAGE_EXTENSIONS:
        return FileClassification(FileKind.IMAGE, "image_parser", "Image extension")

    if suffix == ".csv":
        return FileClassification(FileKind.CSV, "document_parser", "CSV extension")
    if suffix in TEXT_EXTENSIONS:
        return FileClassification(FileKind.TEXT, "document_parser", "Text extension")

    sample = head[:2048].lower()
    if b"mime-version" in sample and (b"multipart/related" in sample or b"mhtml" in sample):
        return FileClassification(FileKind.MHTML, "email_parser", "MIME/MHTML signature")
    if b"<html" in sample or b"<!doctype html" in sample:
        return FileClassification(FileKind.HTML, "email_parser", "HTML signature")

    return FileClassification(FileKind.UNKNOWN, "none", "Unrecognised format")
