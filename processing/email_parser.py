"""MHTML, EML, and HTML email conversation extraction."""

from __future__ import annotations

import email
from datetime import datetime, timezone
from email import policy
from email.message import Message
from pathlib import Path
from typing import Any

from config.settings import Settings, get_settings
from processing.attachments import DATA_EXTENSIONS, extract_attachment_refs
from processing.html_utils import parse_html_document
from processing.logging_setup import get_logger
from processing.models import EmailMessage, ExtractedDocument
from processing.utils import (
    file_sha256,
    most_relevant_date,
    normalize_whitespace,
    parse_datetime,
    safe_read_text,
    slugify,
)

logger = get_logger()


def parse_email_file(path: Path, settings: Settings | None = None) -> ExtractedDocument:
    settings = settings or get_settings()
    suffix = path.suffix.lower()
    if suffix in {".mhtml", ".mht"}:
        return _parse_mime(path, settings, default_file_type="mhtml")
    if suffix == ".eml":
        return _parse_mime(path, settings, default_file_type="eml")
    return _parse_html_file(path, settings)


def _base_document(path: Path, file_type: str) -> ExtractedDocument:
    source_id = file_sha256(path)
    stat = path.stat()
    return ExtractedDocument(
        path=path,
        file_type=file_type,
        text="",
        source_id=source_id,
        metadata={
            "source_id": source_id,
            "sha256": source_id,
            "filename": path.name,
            "size": stat.st_size,
            "modified_at": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
        },
    )


def _parse_mime(path: Path, settings: Settings, default_file_type: str) -> ExtractedDocument:
    document = _base_document(path, default_file_type)
    try:
        with path.open("rb") as handle:
            mime = email.message_from_binary_file(handle, policy=policy.default)
    except Exception as exc:
        document.errors.append(f"Unable to parse MIME file: {exc}")
        return document

    document.metadata.update(
        {
            "subject": normalize_whitespace(mime.get("Subject", "")),
            "from": normalize_whitespace(mime.get("From", "")),
            "to": normalize_whitespace(mime.get("To", "")),
            "date": mime.get("Date", ""),
            "content_type": mime.get_content_type(),
        }
    )
    fallback_date = parse_datetime(mime.get("Date"))

    html_parts: list[str] = []
    plain_parts: list[str] = []
    image_records = _save_attachments(mime, path, settings)

    for part in mime.walk():
        if part.is_multipart():
            continue
        content_type = part.get_content_type()
        if content_type == "text/html":
            html_parts.append(_decode_part(part))
        elif content_type == "text/plain":
            plain_parts.append(_decode_part(part))
        elif content_type.startswith("image/"):
            # Images may be embedded rather than attachments; already saved.
            continue

    html = "\n".join(part for part in html_parts if part.strip())
    # Split saved attachments: pictures stay "images"; Excel/PDF/Word are parsed with the email.
    parseable = [
        r for r in image_records
        if not r["content_type"].startswith("image/")
        and Path(r["filename"]).suffix.lower() in DATA_EXTENSIONS
    ]
    image_records = [r for r in image_records if r not in parseable]
    document.metadata["embedded_attachments"] = parseable
    document.metadata["referenced_attachments"] = extract_attachment_refs(html) if html else []
    if html.strip():
        text, tables, messages, images = parse_html_document(
            html,
            path.name,
            fallback_sender=document.metadata.get("from", ""),
            fallback_date=fallback_date,
            fallback_subject=document.metadata.get("subject", "") or path.stem,
        )
        document.text = text
        document.tables = tables
        document.messages = messages
        document.images = image_records
        document.metadata["image_sources"] = images
    else:
        plain = "\n\n".join(part for part in plain_parts if part.strip())
        document.text = normalize_whitespace(plain)
        if document.text:
            document.messages.append(
                EmailMessage(
                    index=1,
                    sender=document.metadata.get("from", ""),
                    recipients=[],
                    cc=[],
                    timestamp=fallback_date or most_relevant_date(document.text),
                    subject=document.metadata.get("subject", "") or path.stem,
                    body=document.text,
                    tables=[],
                    source_reference=f"{path.name}#body",
                    metadata={"message_count": 1},
                )
            )

    if not document.metadata.get("subject") and document.messages:
        document.metadata["subject"] = document.messages[0].subject
    if not document.metadata.get("date"):
        dated_messages = [m for m in document.messages if m.timestamp]
        if dated_messages:
            document.metadata["date"] = max(m.timestamp for m in dated_messages).isoformat()
    document.metadata["message_count"] = len(document.messages)
    return document


def _parse_html_file(path: Path, settings: Settings) -> ExtractedDocument:
    document = _base_document(path, "html")
    try:
        html = safe_read_text(path)
    except OSError as exc:
        document.errors.append(f"Unable to read HTML: {exc}")
        return document

    document.metadata["referenced_attachments"] = extract_attachment_refs(html)
    text, tables, messages, images = parse_html_document(html, path.name)
    document.text = text
    document.tables = tables
    document.messages = messages
    document.images = images
    document.metadata["message_count"] = len(messages)
    if messages:
        document.metadata["subject"] = messages[0].subject
        dated = [message.timestamp for message in messages if message.timestamp]
        if dated:
            document.metadata["date"] = max(dated).isoformat()
    return document


def _decode_part(part: Message) -> str:
    payload = part.get_payload(decode=True)
    if payload is None:
        return ""
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except LookupError:
        return payload.decode("utf-8", errors="replace")


def _save_attachments(mime: Message, path: Path, settings: Settings) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    source_id = file_sha256(path)
    target_dir = settings.attachments_dir / source_id[:16]
    index = 0

    for part in mime.walk():
        if part.is_multipart():
            continue
        content_type = part.get_content_type()
        disposition = (part.get_content_disposition() or "").lower()
        filename = part.get_filename()
        is_image = content_type.startswith("image/")
        if not is_image and disposition != "attachment" and not filename:
            continue
        payload = part.get_payload(decode=True)
        if not payload:
            continue
        index += 1
        safe_name = _attachment_name(filename, content_type, index)
        target_dir.mkdir(parents=True, exist_ok=True)
        target_path = target_dir / safe_name
        try:
            target_path.write_bytes(payload)
        except OSError as exc:
            logger.warning("Unable to save attachment %s: %s", safe_name, exc)
            continue
        records.append(
            {
                "filename": safe_name,
                "original_filename": filename,
                "content_type": content_type,
                "content_id": (part.get("Content-ID") or "").strip("<>"),
                "size": len(payload),
                "saved_path": str(target_path),
            }
        )
    return records


def _attachment_name(filename: str | None, content_type: str, index: int) -> str:
    if filename:
        stem = slugify(Path(filename).stem, fallback=f"attachment_{index}")
        suffix = Path(filename).suffix
    else:
        stem = f"attachment_{index}"
        suffix = _extension_for_content_type(content_type)
    return f"{stem}{suffix}"


def _extension_for_content_type(content_type: str) -> str:
    mapping = {
        "image/png": ".png",
        "image/jpeg": ".jpg",
        "image/gif": ".gif",
        "image/bmp": ".bmp",
        "image/tiff": ".tiff",
        "application/pdf": ".pdf",
    }
    return mapping.get(content_type, ".bin")
