"""Email attachments: what an email lists vs. what was actually supplied.

Saved Gmail pages (.mhtml) and forwarded .eml files often list attachments
("Kempscorner Order.xlsx 18K") without containing the files. The Excel/PDF usually holds
the GT number, SKU codes, quantities and addresses, so it must be read *with* the email:

* attachments embedded in the MIME file are parsed as part of the email's unit;
* attachments dropped in inbox/pending next to the email are matched by file name and
  merged into the email's unit (instead of becoming a separate order);
* data-bearing attachments (xlsx/xls/csv/pdf/docx) that are not found anywhere are
  reported loudly, on the console, in the report, in the Gemini prompt and in the order.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from processing.models import ExtractedDocument

DATA_EXTENSIONS = {".xlsx", ".xlsm", ".xls", ".csv", ".pdf", ".docx", ".doc"}
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tif", ".tiff", ".webp"}
EMAIL_EXTENSIONS = {".mhtml", ".mht", ".eml", ".html", ".htm"}

_SIZE_LINE = re.compile(r"^\d+(?:\.\d+)?\s?(?:[KMG]B?|bytes?)$", re.IGNORECASE)


def extract_attachment_refs(html: str) -> list[str]:
    """Attachment names listed in a Gmail print view / saved page.

    Gmail renders each attachment as a name line followed by a size line ("99K").
    """
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html or "", "html.parser")
    for tag in soup(["style", "script"]):
        tag.decompose()
    lines = [line.strip() for line in soup.get_text("\n").splitlines() if line.strip()]
    names: list[str] = []
    for index in range(len(lines) - 1):
        line, following = lines[index], lines[index + 1]
        if _SIZE_LINE.match(following) and not _SIZE_LINE.match(line) and len(line) <= 200:
            if line not in names:
                names.append(line)
    return names


def extract_attachment_refs_from_text(text: str) -> list[str]:
    """Attachment names listed in a Gmail email printed to PDF.

    The print view has the same layout as the web page - a file name line followed by a
    size line ("11K") - but arrives as plain text. Only names that end in a known file
    extension count, so ordinary lines before a number are never mistaken for files.
    """
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    known = DATA_EXTENSIONS | IMAGE_EXTENSIONS
    names: list[str] = []
    for index in range(len(lines) - 1):
        line, following = lines[index], lines[index + 1]
        if not _SIZE_LINE.match(following) or len(line) > 200:
            continue
        if Path(line).suffix.lower() in known and line not in names:
            names.append(line)
    return names


def norm_name(name: str) -> str:
    """Comparable form of a file name: no extension, lower case, letters/digits only."""
    stem = Path(name).stem if Path(name).suffix.lower() in (DATA_EXTENSIONS | IMAGE_EXTENSIONS) else name
    return re.sub(r"[^a-z0-9]", "", stem.lower())


def names_match(ref: str, candidate: str) -> bool:
    """Same file, allowing browser renames such as 'Order (1).xlsx' for 'Order.xlsx'."""
    a, b = norm_name(ref), norm_name(candidate)
    if not a or not b:
        return False
    if a == b:
        return True
    short, long_ = sorted((a, b), key=len)
    return len(short) >= 8 and long_.startswith(short)


@dataclass
class AttachmentLink:
    email: ExtractedDocument
    attached: list[ExtractedDocument] = field(default_factory=list)  # pending files merged in
    missing: list[str] = field(default_factory=list)  # data-bearing names not supplied
    ignored_images: list[str] = field(default_factory=list)  # listed images not supplied


def link_attachments(documents: list[ExtractedDocument]) -> list[AttachmentLink]:
    """For every email that lists attachments, find them among the parsed documents.

    Embedded attachments (metadata["parent_file"] == the email) always count as found.
    Other documents are matched by file name. Sets `missing_attachments` on the email's
    metadata and returns one link per email that lists anything.
    """
    links: list[AttachmentLink] = []
    for email_doc in documents:
        refs = email_doc.metadata.get("referenced_attachments") or []
        if not refs:
            continue
        rel = email_doc.metadata.get("relative_path", email_doc.path.name)
        link = AttachmentLink(email_doc)
        for ref in refs:
            embedded = [
                d
                for d in documents
                if d.metadata.get("parent_file") == rel
                and names_match(ref, d.metadata.get("attachment_name") or d.path.name)
            ]
            if embedded:
                continue
            pending = [
                d
                for d in documents
                if d is not email_doc
                and not d.metadata.get("parent_file")
                and d.path.suffix.lower() not in EMAIL_EXTENSIONS
                and names_match(ref, d.path.name)
            ]
            if pending:
                for doc in pending:
                    if doc not in link.attached:
                        link.attached.append(doc)
                continue
            suffix = Path(ref).suffix.lower()
            if suffix in DATA_EXTENSIONS:
                link.missing.append(ref)
            elif suffix in IMAGE_EXTENSIONS:
                link.ignored_images.append(ref)
        email_doc.metadata["missing_attachments"] = list(link.missing)
        links.append(link)
    return links
