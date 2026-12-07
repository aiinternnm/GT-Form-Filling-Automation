"""Emails + their Excel/PDF attachments are read together; missing ones are reported."""

from __future__ import annotations

import dataclasses
from email.message import EmailMessage as MimeMessage
from pathlib import Path

import main as main_module
from processing.attachments import (
    extract_attachment_refs,
    link_attachments,
    names_match,
)
from processing.email_parser import parse_email_file
from processing.models import ExtractedDocument

GMAIL_HTML = """
<html><body><p>Please process.</p>
<div>3 attachments</div>
<table><tr><td><a>Screenshot 2026-11-03 213409.png</a><span>99K</span></td></tr></table>
<table><tr><td><a>Amicus Technology_Employee Address Confidential.xlsx</a><span>17K</span></td></tr></table>
<table><tr><td><a>Salzburg 55cm_blk-org</a><span>65K</span></td></tr></table>
</body></html>
"""


def _doc(name: str, **meta) -> ExtractedDocument:
    doc = ExtractedDocument(path=Path(name), file_type="x", text="", metadata=dict(meta))
    doc.metadata.setdefault("relative_path", name)
    return doc


def test_extract_refs_reads_gmail_name_and_size_lines():
    refs = extract_attachment_refs(GMAIL_HTML)
    assert refs == [
        "Screenshot 2026-11-03 213409.png",
        "Amicus Technology_Employee Address Confidential.xlsx",
        "Salzburg 55cm_blk-org",
    ]


def test_extract_refs_single_attachment_without_header():
    html = "<p>hi</p><table><tr><td>GT_Order_Template_v1 (30).xlsx</td><td>106K</td></tr></table>"
    assert extract_attachment_refs(html) == ["GT_Order_Template_v1 (30).xlsx"]


def test_names_match_allows_browser_renames():
    assert names_match("Kempscorner Order 04.11.2026.xlsx", "kempscorner_order_04.11.2026.xlsx")
    assert names_match("Kempscorner Order 04.11.2026.xlsx", "Kempscorner Order 04.11.2026 (1).xlsx")
    assert not names_match("Kempscorner Order.xlsx", "Express Avenu Chennai Order.xlsx")
    assert not names_match("a.xlsx", "b.xlsx")


def test_link_finds_pending_attachment_and_reports_missing():
    email = _doc(
        "mail.mhtml",
        referenced_attachments=[
            "Kempscorner Order 04.11.2026.xlsx",
            "Express Avenu Chennai Order 04.11.2026.xlsx",
            "PO-8341.pdf",
            "photo.png",
        ],
    )
    kemps = _doc("Kempscorner Order 04.11.2026.xlsx")
    po = _doc("PO-8341.pdf")
    other = _doc("unrelated.xlsx")
    links = link_attachments([email, kemps, po, other])
    assert len(links) == 1
    link = links[0]
    assert [d.path.name for d in link.attached] == ["Kempscorner Order 04.11.2026.xlsx", "PO-8341.pdf"]
    assert link.missing == ["Express Avenu Chennai Order 04.11.2026.xlsx"]
    assert link.ignored_images == ["photo.png"]
    assert email.metadata["missing_attachments"] == link.missing


def test_embedded_attachment_counts_as_found():
    email = _doc("mail.eml", referenced_attachments=["order.xlsx"])
    embedded = _doc("saved/order.xlsx", parent_file="mail.eml", attachment_name="order.xlsx",
                    relative_path="mail.eml::order.xlsx")
    link = link_attachments([email, embedded])[0]
    assert link.missing == [] and link.attached == []


def test_units_merge_email_with_its_attachment_and_keep_others_separate():
    email = _doc("mail.mhtml", referenced_attachments=["GT_Order_Template_v1 (30).xlsx", "gone.xlsx"])
    template = _doc("GT_Order_Template_v1 (30).xlsx")
    standalone = _doc("other_order.pdf")
    embedded = _doc("x/e.xlsx", parent_file="mail.mhtml", relative_path="mail.mhtml::e.xlsx")
    docs = [template, email, standalone, embedded]  # attachment listed BEFORE its email
    links = link_attachments(docs)
    units = main_module._build_units(docs, {}, links, combine=False)
    assert [u.label for u in units] == ["mail.mhtml", "other_order.pdf"]
    first = units[0]
    assert first.files == ["mail.mhtml", "GT_Order_Template_v1 (30).xlsx"]
    assert [d.path.name for d in first.documents] == [
        "mail.mhtml", "e.xlsx", "GT_Order_Template_v1 (30).xlsx"
    ]
    assert first.missing_attachments == ["gone.xlsx"]
    assert units[1].missing_attachments == []


def test_combine_mode_keeps_one_unit_and_all_missing():
    email = _doc("mail.mhtml", referenced_attachments=["gone.xlsx"])
    other = _doc("o.pdf")
    docs = [email, other]
    units = main_module._build_units(docs, {}, link_attachments(docs), combine=True)
    assert len(units) == 1 and units[0].files == ["mail.mhtml", "o.pdf"]
    assert units[0].missing_attachments == ["gone.xlsx"]


def test_eml_with_embedded_excel_is_saved_for_parsing(tmp_path):
    msg = MimeMessage()
    msg["Subject"] = "Order"
    msg["From"] = "a@x.com"
    msg["To"] = "b@x.com"
    msg.set_content("see attached")
    msg.add_attachment(
        b"PK\x03\x04fake", maintype="application",
        subtype="vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename="Harris Order.xlsx",
    )
    eml = tmp_path / "order.eml"
    eml.write_bytes(bytes(msg))
    settings = dataclasses.replace(main_module.get_settings(), attachments_dir=tmp_path / "att")
    doc = parse_email_file(eml, settings)
    embedded = doc.metadata["embedded_attachments"]
    assert [item["original_filename"] for item in embedded] == ["Harris Order.xlsx"]
    assert Path(embedded[0]["saved_path"]).exists()
    assert all(not img.get("content_type", "").startswith("application") for img in doc.images)


def test_finalize_adds_missing_attachment_hint_to_error_file(tmp_path):
    settings = dataclasses.replace(
        main_module.get_settings(),
        processed_dir=tmp_path / "processed",
        failed_dir=tmp_path / "failed",
    )
    scan = tmp_path / "scan"
    scan.mkdir()
    (scan / "mail.mhtml").write_text("x", encoding="utf-8")
    records = [{"relative_path": "mail.mhtml", "status": "parsed"}]
    main_module._finalize_files(
        settings, scan, records, {"mail.mhtml": False}, "run_1",
        hints={"mail.mhtml": "The email lists attachment(s) that were not supplied: a.xlsx."},
    )
    err = (tmp_path / "failed" / "missing_attachments" / "run_1" / "mail.mhtml.error.txt").read_text("utf-8")
    assert "a.xlsx" in err
