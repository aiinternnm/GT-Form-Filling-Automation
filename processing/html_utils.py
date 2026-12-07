"""HTML email parsing shared by .html, .htm, .mhtml, and .eml files.

Gmail/Outlook saved threads usually render each message as a table with the
CSS class ``message``. The parser uses that structure when available and falls
back to a single-message document for ordinary HTML files.
"""

from __future__ import annotations

import re
from typing import Any

from bs4 import BeautifulSoup, Tag

from processing.models import EmailMessage, ExtractedTable
from processing.table_utils import build_extracted_table
from processing.utils import (
    extract_emails,
    normalize_whitespace,
    parse_datetime,
    truncate,
)


def parse_html_document(
    html: str,
    source_name: str,
    *,
    fallback_sender: str = "",
    fallback_date: Any = None,
    fallback_subject: str = "",
) -> tuple[str, list[ExtractedTable], list[EmailMessage], list[str]]:
    soup = BeautifulSoup(html, "lxml")

    for tag in soup.find_all(["script", "style", "noscript"]):
        tag.decompose()

    subject = _document_subject(soup) or fallback_subject or source_name
    message_tables = _top_level_message_tables(soup)
    images = _collect_image_sources(soup)

    messages: list[EmailMessage] = []
    all_tables: list[ExtractedTable] = []

    if message_tables:
        for index, table in enumerate(message_tables, start=1):
            message = _parse_message_table(
                table,
                index=index,
                source_name=source_name,
                subject=subject,
            )
            messages.append(message)
            all_tables.extend(message.tables)
    else:
        body = _clean_body(soup.get_text("\n"))
        tables = _extract_leaf_tables(soup, source_name, "#body")
        messages.append(
            EmailMessage(
                index=1,
                sender=fallback_sender or _meta_content(soup, "author"),
                recipients=extract_emails(_meta_content(soup, "to")),
                cc=[],
                timestamp=fallback_date or parse_datetime(_meta_content(soup, "date")),
                subject=subject,
                body=body,
                tables=tables,
                source_reference=f"{source_name}#body",
                images=images,
                metadata={"message_count": 1},
            )
        )
        all_tables.extend(tables)

    text_parts = []
    for message in messages:
        text_parts.append(
            "\n".join(
                part
                for part in (
                    f"--- Message {message.index} ---",
                    f"From: {message.sender}",
                    f"Date: {message.timestamp.isoformat() if message.timestamp else ''}",
                    f"Subject: {message.subject}",
                    message.body,
                )
                if part
            )
        )
    return "\n\n".join(text_parts), all_tables, messages, images


def _top_level_message_tables(soup: BeautifulSoup) -> list[Tag]:
    tables = soup.find_all("table", class_="message")
    result: list[Tag] = []
    for table in tables:
        if any(_is_message_table(parent) for parent in table.parents if isinstance(parent, Tag)):
            continue
        result.append(table)
    return result


def _is_message_table(tag: Tag) -> bool:
    if tag.name != "table":
        return False
    classes = tag.get("class") or []
    return "message" in classes


def _parse_message_table(
    table: Tag,
    *,
    index: int,
    source_name: str,
    subject: str,
) -> EmailMessage:
    own_rows = _direct_rows(table)
    sender = ""
    timestamp = None
    recipients: list[str] = []
    cc: list[str] = []
    body_rows: list[list[str]] = []
    metadata: dict[str, Any] = {}

    for row_index, row in enumerate(own_rows):
        cells = _direct_cells(row)
        texts = [normalize_whitespace(cell.get_text(" ", strip=True)) for cell in cells]
        if row_index == 0:
            if texts:
                sender = texts[0]
            if len(texts) > 1:
                timestamp = parse_datetime(texts[1])
            continue
        row_text = " ".join(text for text in texts if text)
        if row_index == 1 and re.search(r"\bTo\s*:", row_text, re.IGNORECASE):
            to_part, cc_part = _split_to_cc(row_text)
            recipients = extract_emails(to_part)
            cc = extract_emails(cc_part)
            metadata["to_raw"] = to_part
            metadata["cc_raw"] = cc_part
            continue
        if row_text:
            body_rows.append(texts)

    body = _clean_body(
        "\n".join(" ".join(text for text in row if text) for row in body_rows)
    )

    tables = _extract_leaf_tables(table, source_name, f"#message-{index}")
    images = _collect_image_sources(table)
    metadata["message_count"] = 1

    return EmailMessage(
        index=index,
        sender=sender,
        recipients=recipients,
        cc=cc,
        timestamp=timestamp,
        subject=subject,
        body=body,
        tables=tables,
        source_reference=f"{source_name}#message-{index}",
        images=images,
        metadata=metadata,
    )


def _extract_leaf_tables(container: Tag | BeautifulSoup, source_name: str, suffix: str) -> list[ExtractedTable]:
    tables: list[ExtractedTable] = []
    table_number = 0
    for candidate in container.find_all("table"):
        if _is_message_table(candidate):
            continue
        if candidate.find("table") is not None:
            # Layout wrapper; the real data table is nested inside it.
            continue
        rows = _direct_rows(candidate)
        if not _is_probable_data_table(rows):
            continue
        matrix = [
            [
                normalize_whitespace(cell.get_text(" ", strip=True))
                for cell in _direct_cells(row)
            ]
            for row in rows
        ]
        table_number += 1
        extracted = build_extracted_table(
            matrix,
            f"{source_name}{suffix}/table-{table_number}",
            context=truncate(candidate.get_text(" ", strip=True), 500),
        )
        if extracted is not None:
            tables.append(extracted)
    return tables


def _direct_rows(table: Tag) -> list[Tag]:
    return [
        row
        for row in table.find_all("tr")
        if row.find_parent("table") is table
    ]


def _direct_cells(row: Tag) -> list[Tag]:
    cells = row.find_all(["td", "th"], recursive=False)
    if cells:
        return cells
    return row.find_all(["td", "th"])


def _is_probable_data_table(rows: list[Tag]) -> bool:
    if len(rows) < 2:
        return False
    widths = [len(_direct_cells(row)) for row in rows]
    if max(widths, default=0) < 2:
        return False
    non_empty_cells = 0
    for row in rows:
        for cell in _direct_cells(row):
            if normalize_whitespace(cell.get_text(" ", strip=True)):
                non_empty_cells += 1
    return non_empty_cells >= 4


def _split_to_cc(text: str) -> tuple[str, str]:
    match = re.search(
        r"\bTo\s*:\s*(.*?)(?:\s+\bCc\s*:\s*(.*))?$",
        text,
        re.IGNORECASE | re.DOTALL,
    )
    if not match:
        return text, ""
    return normalize_whitespace(match.group(1)), normalize_whitespace(match.group(2) or "")


def _document_subject(soup: BeautifulSoup) -> str:
    title = soup.find("title")
    if title:
        text = normalize_whitespace(title.get_text(" ", strip=True))
        if text:
            return text
    heading = soup.find(["h1", "h2"])
    if heading:
        return normalize_whitespace(heading.get_text(" ", strip=True))
    return ""


def _meta_content(soup: BeautifulSoup, name: str) -> str:
    tag = soup.find("meta", attrs={"name": re.compile(f"^{name}$", re.IGNORECASE)})
    if tag and tag.get("content"):
        return normalize_whitespace(str(tag.get("content")))
    return ""


def _collect_image_sources(container: Tag | BeautifulSoup) -> list[str]:
    sources: list[str] = []
    for image in container.find_all("img"):
        src = image.get("src")
        if src and src not in sources:
            sources.append(str(src))
    return sources


def _clean_body(text: str) -> str:
    text = text.replace("\xa0", " ")
    lines = [normalize_whitespace(line) for line in text.splitlines()]
    cleaned = "\n".join(line for line in lines if line)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()
