"""GT Order Automation - Phase 1 entry point.

Scans the input folder, extracts order evidence from PDFs, Office documents,
Excel workbooks, HTML/MHTML email threads and images, reconciles the final
actionable order per GT, validates it, and writes schema-validated JSON.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import re
import shutil
import sys
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from config.settings import Settings, get_settings
from processing.attachments import AttachmentLink, link_attachments
from processing.cross_check import find_clashes
from processing.document_parser import parse_document
from processing.email_parser import parse_email_file
from processing.excel_parser import parse_excel
from processing import email_signals
from processing.file_classifier import FileKind, classify_file
from processing.file_scanner import FileScanner, ScannedFile
from processing.image_parser import parse_image
from processing.json_generator import (
    SchemaValidationError,
    build_order_output,
    order_payload,
    write_order_json,
)
from processing.logging_setup import configure_logging, get_logger
from processing.non_orders import classify_non_order
from processing.models import ExtractedDocument
from processing.order_extractor import OrderExtractor
from processing.order_reconciler import OrderReconciler
from processing.order_validator import OrderValidator
from processing.pdf_parser import parse_pdf
from processing.sku_catalog import apply_catalog, get_catalog
from processing.utils import is_real_gt, normalize_gt, stable_hash


PARSERS = {
    "pdf_parser": parse_pdf,
    "document_parser": parse_document,
    "excel_parser": parse_excel,
    "email_parser": parse_email_file,
    "image_parser": parse_image,
}

DEFAULT_GEMINI_WORKERS = 3


@dataclasses.dataclass
class Unit:
    """One independently processed order source.

    By default each input file is its own unit; `--combine` makes all files one unit.
    A unit has its own Python extraction, its own Gemini call and its own browser tab.
    """

    label: str  # relative path of the file (or "all files" with --combine)
    files: list[str]
    documents: list[ExtractedDocument]
    snapshots: list[Any]
    python_records: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    python_orders: list[Any] = dataclasses.field(default_factory=list)  # for the Gemini cross-check
    # Excel/PDF names the email lists but that were not supplied (see processing/attachments.py)
    missing_attachments: list[str] = dataclasses.field(default_factory=list)
    # Python's orders whose own totals add up: only these may disagree with Gemini. An order
    # that fails its own total/quantity checks is Python's mistake, not a real second opinion.
    python_trusted_orders: list[Any] = dataclasses.field(default_factory=list)
    # The customer found in the email text (matched to the form's party list), if any
    party_hint: str | None = None
    party_hint_used: bool = False
    # every party name Python took from a file name / email text (one per store sheet)
    hinted_parties: set[str] = dataclasses.field(default_factory=set)
    # (failure folder, message) when the unit is not a GT order at all: not sent to Gemini
    skip: tuple[str, str] | None = None
    # the sentence of the email that cancels the order (Python's text scan or Gemini's reading)
    cancelled: str | None = None
    # the sentence saying the delivery address will be sent later
    address_pending: str | None = None


def _annotate_order(order: Any, unit: "Unit") -> None:
    """Attach missing-attachment info and verify/map SKUs against the master list."""
    if unit.missing_attachments:
        order.reconciliation["missing_attachments"] = list(unit.missing_attachments)
    snapped = None
    try:  # the exact form party for a customer written another way (Gemini varies its wording)
        from processing.parties import snap_to_form_party

        snapped = snap_to_form_party(order.customer)
    except Exception:  # never stop an order over name matching
        get_logger().exception("Customer name matching failed for %s", unit.label)
    if snapped:
        order.reconciliation["customer_as_written"] = order.customer
        order.reconciliation["customer_source"] = (
            f"'{order.customer}' matched to the form party '{snapped}'"
        )
        order.customer = snapped
    elif unit.party_hint_used and order.customer in (unit.hinted_parties | {unit.party_hint}):
        order.reconciliation["customer_source"] = (
            "recognised from the sheet's file name / the email text and matched to a party "
            "of the GT form"
        )
    try:
        apply_catalog(order)
    except Exception:  # the master list must never stop an order from being written
        get_logger().exception("SKU master-list mapping failed for %s", unit.label)


def _parse_embedded_attachments(
    document: ExtractedDocument, settings: Settings, errors: list[dict[str, Any]]
) -> list[ExtractedDocument]:
    """Parse Excel/PDF/Word files found *inside* an email so they are read with it."""
    logger = get_logger()
    parent = document.metadata.get("relative_path", document.path.name)
    parsed: list[ExtractedDocument] = []
    for item in document.metadata.get("embedded_attachments") or []:
        name = item.get("original_filename") or item.get("filename")
        try:
            path = Path(item["saved_path"])
            classification = classify_file(path)
            parser = PARSERS.get(classification.parser)
            if parser is None or classification.kind == FileKind.UNKNOWN:
                raise ValueError(f"Unsupported attachment format: {classification.reason}")
            attachment = parser(path, settings)
            attachment.metadata.update(
                {
                    "relative_path": f"{parent}::{name}",
                    "parent_file": parent,
                    "attachment_name": name,
                    "classification": classification.kind.value,
                }
            )
            parsed.append(attachment)
            logger.info("Parsed email attachment %s (from %s)", name, parent)
        except Exception as exc:
            logger.exception("Could not parse attachment %s of %s", name, parent)
            errors.append(
                {"file": f"{parent}::{name}", "stage": "attachment", "error": str(exc)}
            )
    return parsed


def _build_units(
    documents: list[ExtractedDocument],
    snapshots_by_file: dict[str, list[Any]],
    links: list[AttachmentLink],
    *,
    combine: bool,
) -> list[Unit]:
    """Group documents into order sources; an email is always read with its attachments."""

    def rel(doc: ExtractedDocument) -> str:
        return doc.metadata["relative_path"]

    def snaps(docs: list[ExtractedDocument]) -> list[Any]:
        return [s for d in docs for s in snapshots_by_file.get(rel(d), [])]

    def real_files(docs: list[ExtractedDocument]) -> list[str]:
        return [rel(d) for d in docs if not d.metadata.get("parent_file")]

    if combine:
        if not documents:
            return []
        missing = [name for link in links for name in link.missing]
        return [
            Unit("all files", real_files(documents), documents, snaps(documents),
                 missing_attachments=missing)
        ]

    link_by_email = {id(link.email): link for link in links}
    claimed = {id(doc) for link in links for doc in link.attached}
    embedded: dict[str, list[ExtractedDocument]] = {}
    for doc in documents:
        if doc.metadata.get("parent_file"):
            embedded.setdefault(doc.metadata["parent_file"], []).append(doc)

    units: list[Unit] = []
    for doc in documents:
        if doc.metadata.get("parent_file") or id(doc) in claimed:
            continue
        group = [doc, *embedded.get(rel(doc), [])]
        link = link_by_email.get(id(doc))
        if link:
            group.extend(link.attached)
        units.append(
            Unit(
                label=rel(doc),
                files=real_files(group),
                documents=group,
                snapshots=snaps(group),
                missing_attachments=list(link.missing) if link else [],
            )
        )
    return units


def _report_attachment_links(links: list[AttachmentLink]) -> list[dict[str, Any]]:
    """Console + report entries about what each email lists vs. what was supplied."""
    entries: list[dict[str, Any]] = []
    for link in links:
        email_name = link.email.metadata.get("relative_path", link.email.path.name)
        listed = link.email.metadata.get("referenced_attachments") or []
        entries.append(
            {
                "email": email_name,
                "listed": listed,
                "read_together": [d.metadata.get("relative_path") for d in link.attached],
                "missing": link.missing,
            }
        )
        if link.attached:
            print(
                f"Attachments: '{email_name}' will be read together with: "
                + ", ".join(d.path.name for d in link.attached)
            )
        if link.missing:
            print(f"\nWARNING: '{email_name}' lists attachment(s) that were NOT supplied:")
            for name in link.missing:
                print(f"   - {name}")
            print(
                "   The Excel/PDF usually holds the SKU codes, quantities, prices and addresses. "
                "Put it in inbox/pending next to the email and run again.\n"
            )
    return entries


def _unit_party_hint(unit: Unit) -> str | None:
    """The customer named in the unit's email text / file names, if one party clearly fits."""
    from processing.parties import find_party_in_text, find_party_partial

    parts: list[str] = []
    labels: list[str] = []  # file names and subjects: short, name-like text
    for document in unit.documents:
        name = str(document.metadata.get("relative_path", document.path.name))
        parts.append(name)
        labels.append(_file_stem(name))
        if document.file_type not in {"xlsx", "xls", "csv"}:
            parts.append((document.text or "")[:4000])
            parts.extend(message.subject or "" for message in document.messages)
            labels.extend(message.subject or "" for message in document.messages)
    text = " ".join(parts)
    try:
        staff = _unit_staff(unit)
        found = find_party_in_text(text, exclude=staff)
        if found:
            return found
        # the customer's shorthand ("Saravana Padi") rarely holds the form's whole name
        return find_party_partial(" ".join(labels), exclude=staff)
    except Exception:  # a recognition problem must never stop the run
        get_logger().exception("Party recognition failed for %s", unit.label)
        return None


def _file_stem(name: str) -> str:
    """A file name without folders, the 'email::' prefix of an attachment, and the extension."""
    stem = name.replace("\\", "/").split("/")[-1].split("::")[-1]
    return re.sub(r"\.[A-Za-z0-9]{2,5}$", "", stem)


def _unit_staff(unit: Unit) -> set[str]:
    """Nasher Miles employees named in the unit's emails (never the customer)."""
    from processing.parties import staff_names

    text = " ".join(
        (document.text or "")[:6000] + " " + " ".join(str(m.sender or "") for m in document.messages)
        for document in unit.documents
    )
    return staff_names(text)


def _document_party_hint(unit: Unit, document: Any) -> str | None:
    """The customer a single document's own file name points to ("Saravana Padi PO.xlsx").

    A retailer sends one sheet per store and each store is its own party in the form, so the
    sheet's name, not the whole email, decides which party its lines belong to.
    """
    from processing.parties import find_party_in_text, find_party_partial

    stem = _file_stem(str(document.metadata.get("attachment_name") or document.metadata.get(
        "relative_path", document.path.name
    )))
    try:
        staff = _unit_staff(unit)
        return find_party_in_text(stem, exclude=staff) or find_party_partial(stem, exclude=staff)
    except Exception:
        get_logger().exception("Party recognition failed for %s", document.path)
        return None


def _split_is_ambiguous(unit: Unit, order: Any) -> str | None:
    """Several documents each carry order lines for an order that has no GT number.

    A retailer's PO per store plus its Excel, or two Excel sheets, may be separate
    deliveries (and may even disagree). Python cannot tell, so it gives no opinion: the
    order is flagged and is neither primary nor held against Gemini.
    """
    if any(is_real_gt(gt.gt_number) for gt in order.gt_orders):
        return None
    documents = {snapshot.document_source_id for snapshot in unit.snapshots if snapshot.lines}
    if len(documents) < 2:
        return None
    party_of: dict[str, str | None] = {}
    for snapshot in unit.snapshots:
        if snapshot.lines:
            party_of.setdefault(snapshot.document_source_id, snapshot.party)
    parties = list(party_of.values())
    if all(parties) and len(set(parties)) == len(parties):
        return None  # every document names a different party: separate orders, not one
    return (
        f"{len(documents)} documents carry order lines and there is no GT number to tell the "
        "deliveries apart; Python cannot decide whether they are one order or several."
    )


def _split_by_python_parties(orders: list[Any], unit: Unit) -> list[Any]:
    """Split a Gemini order that merged several stores under one name.

    A retailer sends one sheet per store, and each store is a separate party in the form.
    When Gemini returns ONE order (customer "Saravana", not a form party) with several
    delivery groups, and Python read each sheet as its own order for a recognised party, the
    groups are matched to those orders by quantity and value; when every group matches a
    different party, the order is split by party. Any doubt leaves the order untouched.
    """
    try:
        from processing.parties import load_party_list, snap_to_form_party
        from processing.utils import round_money, stable_hash

        known = {name.lower() for name in load_party_list()}
        python_parties = [
            (order.customer, order.total_quantity, order.total_order_value)
            for order in unit.python_orders
            if order.customer.lower() in known
        ]
        if len({party for party, _, _ in python_parties}) < 2:
            return orders
        result: list[Any] = []
        for order in orders:
            if (
                len(order.gt_orders) < 2
                or order.customer.lower() in known
                or snap_to_form_party(order.customer)
            ):
                result.append(order)
                continue
            taken: set[str] = set()
            assigned: list[str] = []
            for gt in order.gt_orders:
                party = next(
                    (
                        p for p, qty, value in python_parties
                        if p not in taken and qty == gt.total_quantity and abs(value - gt.total_price) <= 1.0
                    ),
                    None,
                )
                if party is None:
                    break
                taken.add(party)
                assigned.append(party)
            if len(assigned) != len(order.gt_orders) or len(set(assigned)) < 2:
                result.append(order)
                continue
            for party in dict.fromkeys(assigned):
                group = [gt for gt, owner in zip(order.gt_orders, assigned) if owner == party]
                result.append(
                    dataclasses.replace(
                        order,
                        customer=party,
                        gt_orders=group,
                        total_quantity=round(sum(gt.total_quantity for gt in group), 4),
                        total_order_value=round_money(sum(gt.total_price for gt in group)) or 0.0,
                        order_id=stable_hash(f"{party}|{[gt.gt_number for gt in group]}|{len(result)}")[:10],
                        reconciliation={
                            **order.reconciliation,
                            "customer_as_written": order.customer,
                            "customer_source": (
                                f"Gemini merged several stores as '{order.customer}'; split by "
                                "store using the sheet file names"
                            ),
                        },
                    )
                )
        return result
    except Exception:  # never stop an order over name matching
        get_logger().exception("Splitting the order by store failed for %s", unit.label)
        return orders


def _self_consistent(validation: Any) -> bool:
    """Python's order adds up on its own: line, GT and source totals and quantity all agree."""
    checks = validation.checks
    return all(
        checks.get(name, True)
        for name in (
            "line_totals_reconcile",
            "gt_totals_reconcile",
            "source_totals_reconcile",
            "source_quantity_reconcile",
        )
    )


def _default_workers() -> int:
    """Parallel Gemini calls: GT_GEMINI_WORKERS env var, else 3."""
    try:
        return max(1, int(os.getenv("GT_GEMINI_WORKERS", DEFAULT_GEMINI_WORKERS)))
    except ValueError:
        return DEFAULT_GEMINI_WORKERS


def _verify_default() -> bool:
    """Gemini checks Python's result by default; GT_VERIFY_WITH_GEMINI=0/false/no/off disables."""
    return os.getenv("GT_VERIFY_WITH_GEMINI", "1").strip().lower() not in {"0", "false", "no", "off"}


def _python_complete(unit: Unit) -> bool:
    """True when Python alone produced a usable order for this unit.

    Complete = Python found at least one order, every order was written as JSON, none is
    flagged for manual review (so customer, prices and master-list SKUs are fine) and no
    attachment the email lists is missing. Only then does Python's order become the
    primary one; otherwise Gemini's order is.
    """
    records = unit.python_records
    return (
        bool(records)
        and len(records) == len(unit.python_orders)
        and len(unit.python_trusted_orders) == len(unit.python_orders)  # adds up on its own
        and not unit.missing_attachments
        and all(
            record.get("output_file")
            and not record.get("validation", {}).get("requires_manual_review")
            for record in records
        )
    )


def _order_record(order: Any, unit_label: str, **extra: Any) -> dict[str, Any]:
    return {
        "order_id": order.order_id,
        "customer": order.customer,
        "status": order.order_status,
        "total_quantity": order.total_quantity,
        "total_order_value": order.total_order_value,
        "gt_numbers": [gt.gt_number for gt in order.gt_orders],
        "unit": unit_label,
        **extra,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="GT Order Automation - document intelligence and final order JSON generation"
    )
    parser.add_argument("--input", type=Path, default=None, help="Input folder (default: ./input)")
    parser.add_argument("--orders", type=Path, default=None, help="Order JSON output folder")
    parser.add_argument("--reports", type=Path, default=None, help="Processing report folder")
    parser.add_argument("--logs", type=Path, default=None, help="Log folder")
    parser.add_argument("--schema", type=Path, default=None, help="Path to order_schema.json")
    parser.add_argument(
        "--include",
        type=Path,
        nargs="*",
        default=[],
        help="Additional individual files to process outside the input folder",
    )
    parser.add_argument("--no-schema", action="store_true", help="Skip JSON schema validation")
    parser.add_argument("--no-ocr", action="store_true", help="Disable OCR even if configured")
    parser.add_argument(
        "--fail-on-review",
        action="store_true",
        help="Exit with code 2 when any order requires manual review",
    )
    parser.add_argument(
        "--no-gemini",
        action="store_true",
        help="Skip Gemini completely; use only the Python extractor (no verification)",
    )
    parser.add_argument(
        "--no-verify",
        action="store_true",
        help="Fast mode: when Python's order is complete, skip the Gemini check for that file "
        "(default: Gemini always runs as a check; env GT_VERIFY_WITH_GEMINI=0 does the same)",
    )
    parser.add_argument(
        "--no-move",
        action="store_true",
        help="Process files where they are; do not move them through "
        "inbox/processing -> inbox/processed|failed",
    )
    parser.add_argument(
        "--no-fill",
        action="store_true",
        help="Only generate JSON; do not fill the web form",
    )
    parser.add_argument(
        "--fill-review",
        action="store_true",
        help="Also fill orders that are flagged for manual review (skipped by default)",
    )
    parser.add_argument(
        "--combine",
        action="store_true",
        help="Treat all pending files as ONE order source (old behaviour). By default every "
        "file is processed on its own: own extraction, own Gemini call, own browser tab",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=0,
        help="Parallel Gemini calls when several files are pending "
        f"(default: GT_GEMINI_WORKERS or {DEFAULT_GEMINI_WORKERS})",
    )
    parser.add_argument("--log-level", default="INFO", help="DEBUG, INFO, WARNING, ERROR")
    return parser.parse_args(argv)


def build_settings(args: argparse.Namespace) -> Settings:
    settings = get_settings()
    overrides: dict[str, Any] = {}
    if args.input:
        overrides["input_dir"] = args.input
    if args.orders:
        overrides["orders_dir"] = args.orders
    if args.reports:
        overrides["reports_dir"] = args.reports
    if args.logs:
        overrides["logs_dir"] = args.logs
    if args.schema:
        overrides["schema_path"] = args.schema
    if args.no_ocr:
        overrides["ocr_enabled"] = False
    if overrides:
        settings = dataclasses.replace(settings, **overrides)
    settings.ensure_directories()
    return settings


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):  # file names may hold characters the console lacks
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError, OSError):
            pass
    args = parse_args(argv)
    settings = build_settings(args)
    logger = configure_logging(settings.logs_dir, args.log_level)
    from processing.gemini_extractor import configure_gemini_logging

    configure_gemini_logging(settings.gemini_logs_dir)

    started_at = datetime.now(tz=timezone.utc)
    run_id = f"run_{started_at.strftime('%Y%m%d_%H%M%S')}_{stable_hash(str(started_at))[:6]}"
    logger.info("Starting %s", run_id)
    # Load the SKU master list (~10 s) in the background while files are parsed.
    threading.Thread(target=get_catalog, name="sku-catalog", daemon=True).start()

    # Inbox mode: everything in inbox/pending is moved to inbox/processing/<run_id>,
    # processed from there, then filed under inbox/processed or inbox/failed.
    move_files = args.input is None and not args.no_move
    scan_dir = settings.input_dir
    if move_files:
        _recover_stale_processing(settings)
        staged = _stage_pending_files(settings, run_id)
        if staged is None and not args.include:
            print(f"No files in {settings.pending_dir}. Drop order files there and run again.")
            return 0
        scan_dir = staged or (settings.processing_dir / run_id)
        scan_dir.mkdir(parents=True, exist_ok=True)
    logger.info("Input: %s", scan_dir)

    scanner = FileScanner(scan_dir, extra_paths=args.include)
    scanned_files = scanner.scan()
    unique_files = [item for item in scanned_files if not item.is_duplicate]
    duplicates = [item for item in scanned_files if item.is_duplicate]
    logger.info(
        "Scanned %s files (%s unique, %s duplicate)",
        len(scanned_files),
        len(unique_files),
        len(duplicates),
    )

    documents: list[ExtractedDocument] = []
    file_records: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    for scanned in unique_files:
        record = _file_record(scanned)
        try:
            classification = classify_file(scanned.path)
            record["classified_as"] = classification.kind.value
            record["parser"] = classification.parser
            parser = PARSERS.get(classification.parser)
            if parser is None or classification.kind == FileKind.UNKNOWN:
                raise ValueError(f"Unsupported file format: {classification.reason}")

            logger.info(
                "Parsing %s as %s using %s",
                scanned.relative_path,
                classification.kind.value,
                classification.parser,
            )
            document = parser(scanned.path, settings)
            if document.errors and not (
                document.text.strip() or document.tables or document.messages or document.images
            ):
                # a corrupt / password-protected file: say so (parse_error), not "no order found"
                raise ValueError(
                    "The file could not be read (corrupt or password-protected?): "
                    + "; ".join(document.errors[:3])
                )
            document.metadata["relative_path"] = scanned.relative_path
            document.metadata["sha256"] = scanned.sha256
            document.metadata["classification"] = classification.kind.value
            documents.append(document)
            documents.extend(_parse_embedded_attachments(document, settings, errors))

            record["status"] = "parsed"
            record["messages"] = len(document.messages)
            record["tables"] = len(document.tables)
            record["text_chars"] = len(document.text)
            record["document_errors"] = document.errors
            if document.errors:
                errors.extend(
                    {
                        "file": scanned.relative_path,
                        "stage": "extraction",
                        "error": message,
                    }
                    for message in document.errors
                )
        except Exception as exc:
            logger.exception("Failed to process %s", scanned.path)
            record["status"] = "failed"
            record["error"] = str(exc)
            errors.append(
                {
                    "file": scanned.relative_path,
                    "stage": "extraction",
                    "error": str(exc),
                    "traceback": traceback.format_exc(limit=3),
                }
            )
        file_records.append(record)

    for duplicate in duplicates:
        file_records.append(
            {
                **_file_record(duplicate),
                "status": "duplicate_skipped",
                "duplicate_of": duplicate.duplicate_of,
            }
        )

    extractor = OrderExtractor()
    snapshots = []
    snapshots_by_file: dict[str, list[Any]] = {}
    for document in documents:
        try:
            document_snapshots = extractor.extract(document)
            snapshots.extend(document_snapshots)
            snapshots_by_file[document.metadata["relative_path"]] = document_snapshots
            logger.info(
                "Extracted %s evidence snapshot(s) from %s",
                len(document_snapshots),
                document.metadata.get("relative_path", document.path.name),
            )
        except Exception as exc:
            logger.exception("Evidence extraction failed for %s", document.path)
            errors.append(
                {
                    "file": document.metadata.get("relative_path", document.path.name),
                    "stage": "order_extraction",
                    "error": str(exc),
                    "traceback": traceback.format_exc(limit=3),
                }
            )

    reconciler = OrderReconciler(settings)
    validator = OrderValidator(settings)
    order_records: list[dict[str, Any]] = []

    # One unit = one independently processed order source. By default every file is
    # its own unit (own extraction, own Gemini call, own browser tab), so a bad file
    # can never disturb the others. --combine puts all files into a single unit
    # (the old behaviour, for files that together make up one order).
    # An email is always read together with its Excel/PDF attachments: embedded ones, and
    # ones dropped in pending next to it (matched by file name). Missing ones are reported.
    attachment_links = link_attachments(documents)
    attachment_report = _report_attachment_links(attachment_links)
    units = _build_units(documents, snapshots_by_file, attachment_links, combine=args.combine)
    if len(units) > 1:
        print(f"Batch: {len(units)} order source(s) will each be processed separately.")

    use_gemini = not args.no_gemini
    seen_order_ids: set[str] = set()
    for unit in units:
        # Not a customer GT order at all (ledger paperwork, a site-to-site stock transfer):
        # no order is built and Gemini is not called; the files are filed with that reason.
        verdict = classify_non_order(
            unit.documents,
            has_order_lines=any(snapshot.lines for snapshot in unit.snapshots),
            has_real_gt=any(
                is_real_gt(str(gt)) for snapshot in unit.snapshots for gt in snapshot.gt_numbers
            ),
        )
        if verdict is not None:
            unit.skip = (verdict.category, verdict.message)
            logger.warning("%s is not a GT order (%s): %s", unit.label, verdict.category, verdict.message)
            print(f"Skipping '{unit.label}': {verdict.message}")
            continue
        # The customer of a PO sheet / one-line email comes from the email text, matched to
        # the form's party list (config/party_list.json); only a clear unique match counts.
        unit.party_hint = _unit_party_hint(unit)
        # what the email says in words: a cancellation, or "the address will be shared later"
        unit.cancelled = email_signals.scan_documents(unit.documents, email_signals.find_cancellation)
        unit.address_pending = email_signals.scan_documents(
            unit.documents, email_signals.find_address_pending
        )
        if unit.cancelled:
            logger.warning("%s says the order is cancelled: %s", unit.label, unit.cancelled)
        # only when Python found no party anywhere in the unit: a recognised name must never
        # compete with (or overwrite) a party the system email itself states. A sheet's own
        # file name wins over the unit-wide guess: one sheet per store = one party per sheet.
        if not any(snapshot.party for snapshot in unit.snapshots):
            by_source = {document.source_id: document for document in unit.documents}
            document_hints: dict[str, str | None] = {}
            for snapshot in unit.snapshots:
                if not snapshot.lines or snapshot.party:
                    continue
                source = snapshot.document_source_id
                if source not in document_hints:
                    document = by_source.get(source)
                    document_hints[source] = _document_party_hint(unit, document) if document else None
                party = document_hints[source] or unit.party_hint
                if party:
                    snapshot.party = party
                    unit.hinted_parties.add(party)
                    unit.party_hint_used = True
        try:
            unit_orders = reconciler.reconcile(unit.snapshots, unit.documents)
        except Exception as exc:
            logger.exception("Reconciliation failed for %s", unit.label)
            unit_orders = []
            errors.append(
                {
                    "file": unit.label,
                    "stage": "reconciliation",
                    "error": str(exc),
                    "traceback": traceback.format_exc(limit=5),
                }
            )

        unit.python_orders = list(unit_orders)
        for order in unit_orders:
            if order.order_id in seen_order_ids:
                logger.warning(
                    "Duplicate order identity detected in this run: %s (%s)",
                    order.order_id,
                    order.customer,
                )
            seen_order_ids.add(order.order_id)
            _annotate_order(order, unit)
            ambiguous = _split_is_ambiguous(unit, order)
            if ambiguous:
                order.requires_manual_review_hint = True
                order.reconciliation["python_note"] = ambiguous
                order.reconciliation.setdefault("review_reasons", []).append(ambiguous)

            try:
                validation = validator.validate(order)
                if ambiguous:
                    logger.warning("%s: %s", unit.label, ambiguous)
                elif _self_consistent(validation):
                    unit.python_trusted_orders.append(order)
                else:
                    logger.warning(
                        "Python's order for %s does not add up on its own (%s); it will not be "
                        "held against Gemini's.",
                        unit.label,
                        "; ".join(validation.errors[:3]),
                    )
                order_output = build_order_output(order, validation, settings)
                output_path = write_order_json(
                    order_output,
                    settings,
                    validate_schema=not args.no_schema,
                )
                record = _order_record(
                    order,
                    unit.label,
                    output_file=str(output_path),
                    validation=validation.model_dump(),
                )
                logger.info(
                    "Generated %s | customer=%s | GTs=%s | qty=%s | value=%s | review=%s",
                    output_path.name,
                    order.customer,
                    ",".join(gt.gt_number for gt in order.gt_orders),
                    order.total_quantity,
                    order.total_order_value,
                    validation.requires_manual_review,
                )
            except SchemaValidationError as exc:
                logger.error("Schema validation failed for %s: %s", order.order_id, exc)
                invalid_path = _write_invalid_payload(order, settings, exc)
                errors.append(
                    {
                        "file": "<generated-json>",
                        "stage": "schema_validation",
                        "order_id": order.order_id,
                        "error": str(exc),
                        "invalid_payload": str(invalid_path),
                    }
                )
                record = _order_record(order, unit.label, output_file=None, schema_error=str(exc))
            except Exception as exc:
                logger.exception("Failed to generate JSON for order %s", order.order_id)
                errors.append(
                    {
                        "file": "<generated-json>",
                        "stage": "json_generation",
                        "order_id": order.order_id,
                        "error": str(exc),
                        "traceback": traceback.format_exc(limit=3),
                    }
                )
                continue
            unit.python_records.append(record)
            order_records.append(record)

    fill_records = order_records
    gemini_summary: dict[str, Any] = {"enabled": use_gemini}
    if use_gemini:
        fill_records, gemini_summary = _run_gemini_step(
            units,
            validator,
            settings,
            errors,
            no_schema=args.no_schema,
            run_id=run_id,
            workers=args.workers or _default_workers(),
            verify=_verify_default() and not args.no_verify,
        )

    finished_at = datetime.now(tz=timezone.utc)
    report = {
        "run": {
            "run_id": run_id,
            "started_at": started_at.isoformat(),
            "finished_at": finished_at.isoformat(),
            "duration_seconds": round((finished_at - started_at).total_seconds(), 3),
            "input_dir": str(scan_dir),
            "files_scanned": len(scanned_files),
            "files_unique": len(unique_files),
            "duplicates_skipped": len(duplicates),
            "files_parsed": sum(1 for record in file_records if record.get("status") == "parsed"),
            "files_failed": sum(1 for record in file_records if record.get("status") == "failed"),
            "evidence_snapshots": len(snapshots),
            "orders_generated": sum(1 for record in order_records if record.get("output_file")),
            "orders_requiring_review": sum(
                1
                for record in order_records
                if record.get("validation", {}).get("requires_manual_review")
            ),
            "errors": len(errors),
            "mode": "combined" if args.combine else "per-file",
            "units": len(units),
            "missing_attachments": sum(len(entry["missing"]) for entry in attachment_report),
        },
        "attachments": attachment_report,
        "gemini": gemini_summary,
        "units": [
            {
                "label": unit.label,
                "files": unit.files,
                "skipped": unit.skip[0] if unit.skip else None,
                "cancelled": unit.cancelled,
                "address_pending": unit.address_pending,
                "customer_from_email_text": unit.party_hint if unit.party_hint_used else None,
                "orders_filled_from": [
                    {
                        "order_id": record["order_id"],
                        "customer": record["customer"],
                        "gt_numbers": record["gt_numbers"],
                        "extractor": record.get("extractor", "python"),
                        "verified_by": record.get("verified_by"),
                        "output_file": record["output_file"],
                    }
                    for record in fill_records
                    if record.get("unit") == unit.label and record.get("output_file")
                ],
            }
            for unit in units
        ],
        "files": file_records,
        "orders": order_records,
        "errors": errors,
    }

    _write_reports(report, settings)
    _update_manifest(report, settings)
    _print_summary(report, settings)

    if move_files:
        produced_by_file: dict[str, bool] = {}
        for unit in units:
            produced = any(
                record.get("unit") == unit.label and record.get("output_file")
                for record in fill_records
            )
            for relative in unit.files:
                # an attachment may be read by several emails: one success is enough
                produced_by_file[relative] = produced_by_file.get(relative, False) or produced
        hints = {
            relative: "The email lists attachment(s) that were not supplied: "
            + "; ".join(unit.missing_attachments)
            + ". Put them in inbox/pending next to the email and run again."
            for unit in units
            for relative in unit.files
            if unit.missing_attachments
        }
        reasons: dict[str, Any] = {}  # file -> (failure folder, text); a plain str = a clash
        for unit in units:
            diffs = gemini_summary.get("clashes", {}).get(unit.label)
            gemini_error = gemini_summary.get("failure_reasons", {}).get(unit.label)
            for relative in unit.files:
                if unit.skip:
                    reasons[relative] = unit.skip
                elif (
                    gemini_error
                    and "returned no orders" not in gemini_error  # it answered: nothing to order
                    and not produced_by_file.get(relative, False)
                ):
                    reasons[relative] = (
                        "gemini_unavailable",
                        "Python found no order in this file and Gemini could not read it "
                        f"({gemini_error[:160]}). Run it again when Gemini is available.",
                    )
                elif diffs:
                    reasons[relative] = (
                        "Gemini and Python disagree about this file, so no order was used:\n  - "
                        + "\n  - ".join(diffs)
                    )
        filed = _finalize_files(
            settings, scan_dir, file_records, produced_by_file, run_id,
            hints=hints, reasons=reasons,
        )
    else:
        filed = {}

    if not args.no_fill:
        failures = _fill_forms(
            fill_records,
            fill_review=args.fill_review,
            settings=settings,
            cancelled={unit.label: unit.cancelled for unit in units if unit.cancelled},
            address_pending={unit.label: unit.address_pending for unit in units if unit.address_pending},
        )
        if move_files and failures:
            _refile_fill_failures(settings, units, filed, failures, run_id)
        elif failures:
            for record, category, message in failures:
                get_logger().error(
                    "Form fill failed for %s (%s): %s", record.get("unit"), category, message
                )

    if args.fail_on_review and report["run"]["orders_requiring_review"]:
        return 2
    if errors and not (fill_records or order_records):  # nothing usable came out of the run
        return 1
    return 0


def _run_gemini_step(
    units: list[Unit],
    validator: OrderValidator,
    settings: Settings,
    errors: list[dict[str, Any]],
    *,
    no_schema: bool,
    run_id: str,
    workers: int,
    verify: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Python is the primary extractor, Gemini the secondary one (check + gap filler).

    Python has already run for every unit (its JSON is in output/python_orders/). Per unit:

    * Python complete (`_python_complete`) and Gemini agrees -> Python's order is used
      (extractor "python", verified_by "gemini").
    * Python found nothing / is incomplete -> Gemini's order is used (extractor "gemini",
      JSON in gemini/orders/), as before.
    * Both produced an order and they disagree -> neither is used (failed/gemini_python_clash).
    * Gemini call fails -> Python's order is used, unverified (extractor "python-fallback").
    * verify=False (fast mode) -> Gemini is not called at all for a unit whose Python order
      is complete (extractor "python", unverified).

    Units are independent; a failure in one never affects another. Returns
    (records to use for form filling, summary).
    """
    from processing import gemini_extractor

    log = get_logger()
    if not units:
        return [], {"enabled": True, "used": False, "error": "No documents to process."}

    gemini_settings = dataclasses.replace(settings, orders_dir=settings.gemini_orders_dir)
    gemini_extractor.reset_circuit()  # a new run: Gemini gets a fresh chance
    py_complete = [_python_complete(unit) for unit in units]
    # Units that are not GT orders at all (ledger paperwork, stock transfers) never go to Gemini.
    not_orders = [i for i, unit in enumerate(units) if unit.skip]
    # Which units get a Gemini call: all of them (verify on), or only those Python could
    # not complete on its own (fast mode).
    call_indexes = [
        i for i in range(len(units))
        if i not in not_orders and (verify or not py_complete[i])
    ]
    skipped_indexes = [
        i for i in range(len(units)) if i not in call_indexes and i not in not_orders
    ]

    def run_id_for(index: int) -> str:
        return run_id if len(units) == 1 else f"{run_id}_f{index + 1:02d}"

    # --- 1. Gemini calls (network bound, so run them side by side) -------------------
    pool_size = max(1, min(workers, max(1, len(call_indexes))))
    if len(call_indexes) > 1:
        print(
            f"\nGemini: {'checking' if verify else 'extracting'} {len(call_indexes)} files "
            f"with up to {pool_size} parallel call(s)..."
        )
    if call_indexes:
        gemini_extractor.api_key()  # load gemini/.env once, before any worker thread starts
    results: dict[int, tuple[list[Any] | None, str | None]] = {}
    with ThreadPoolExecutor(max_workers=pool_size) as pool:
        futures = {
            pool.submit(
                gemini_extractor.extract_orders,
                units[index].documents,
                run_id=run_id_for(index),
                raw_dir=settings.gemini_raw_dir,
            ): index
            for index in call_indexes
        }
        for future in as_completed(futures):
            index = futures[future]
            try:
                orders = future.result()
                results[index] = (orders, None) if orders else (None, "Gemini returned no orders.")
            except gemini_extractor.GeminiUnavailable as exc:
                results[index] = (None, str(exc))
            except Exception as exc:  # never let one file's Gemini problem kill the rest
                log.exception("Gemini step failed for %s", units[index].label)
                results[index] = (None, f"{type(exc).__name__}: {exc}")
            fallback = (
                "Python result will be used" if units[index].python_records
                else "Python found nothing either"
            )
            outcome = "ok" if results[index][1] is None else f"FAILED ({fallback})"
            if len(call_indexes) > 1:
                print(f"  Gemini finished {units[index].label}: {outcome}")

    # --- 2. Decide per unit which order is used, in file order -----------------------
    fill_records: list[dict[str, Any]] = []
    failed_units: list[tuple[str, str]] = []
    clashes: dict[str, list[str]] = {}  # unit label -> how Gemini and Python disagree
    python_primary: list[str] = []   # Python order used, Gemini agreed
    python_unverified: list[str] = []  # Python order used, Gemini skipped (fast mode)
    gemini_primary: list[str] = []   # Python had nothing usable, Gemini's order used

    python_discarded: list[str] = []  # Python's order did not add up, so Gemini's was used

    for index, unit in enumerate(units):
        if index in not_orders:  # not a GT order: filed by reason, nothing to fill
            continue
        if index in skipped_indexes:  # fast mode, Python complete: no Gemini call was made
            python_unverified.append(unit.label)
            fill_records.extend(
                {**record, "extractor": "python", "verified_by": None}
                for record in unit.python_records
            )
            continue
        orders, error = results[index]
        records: list[dict[str, Any]] = []
        if orders is not None:
            orders = _split_by_python_parties(orders, unit)
            for order in orders:
                _annotate_order(order, unit)
                if order.reconciliation.get("cancelled") and not unit.cancelled:
                    unit.cancelled = str(order.reconciliation["cancelled"])[:240]
            # Both extractors produced an order but disagree: trust neither. The file is
            # filed under failed/ and is not filled (Python without orders = no opinion).
            # Only a Python order that adds up on its own can contradict Gemini; one that
            # fails its own totals is Python's mistake and is not held against Gemini.
            if unit.python_orders and not unit.python_trusted_orders:
                python_discarded.append(unit.label)
            diffs = find_clashes(orders, unit.python_trusted_orders)
            if diffs:
                clashes[unit.label] = diffs
                message = "Gemini and Python disagree: " + " ".join(diffs[:5])
                log.error("%s: %s", unit.label, message)
                errors.append(
                    {"file": unit.label, "stage": "gemini_python_clash", "error": message}
                )
                continue
            if py_complete[index]:
                # Python's order is complete and Gemini independently agrees with it:
                # use Python's order. Gemini's own JSON is not written (the raw response
                # is kept in gemini/raw), so nothing is filled twice.
                python_primary.append(unit.label)
                fill_records.extend(
                    {**record, "extractor": "python", "verified_by": "gemini"}
                    for record in unit.python_records
                )
                continue
            try:
                for order in orders:
                    validation = validator.validate(order)
                    order_output = build_order_output(order, validation, settings)
                    path = write_order_json(
                        order_output, gemini_settings, validate_schema=not no_schema
                    )
                    records.append(
                        _order_record(
                            order,
                            unit.label,
                            output_file=str(path),
                            validation=validation.model_dump(),
                            extractor="gemini",
                        )
                    )
            except Exception as exc:
                log.exception("Could not build Gemini order JSON for %s", unit.label)
                error = f"{type(exc).__name__}: {exc}"
                records = []
        if error or not records:
            error = error or "Gemini returned no orders."
            failed_units.append((unit.label, error))
            gemini_extractor.logger.error("Gemini step failed for %s: %s", unit.label, error)
            errors.append({"file": unit.label, "stage": "gemini_extraction", "error": error})
            # Fallback for this file only: the form filler uses its Python JSON in place.
            fill_records.extend(
                {**record, "extractor": "python-fallback", "verified_by": None}
                for record in unit.python_records
                if record.get("output_file")
            )
            continue
        gemini_primary.append(unit.label)
        fill_records.extend(records)

    if failed_units:
        print(
            "\nGemini could not check/extract these file(s) "
            "(Python's result is used, unverified, where it found one):"
        )
        for label, err in failed_units:
            print(f"  - {label}: {err[:200]}")
    if clashes:
        print("\nGemini and Python DISAGREE for these file(s); they go to inbox/failed/ and are not filled:")
        for label, diffs in clashes.items():
            print(f"  - {label}")
            for diff in diffs:
                print(f"      {diff}")

    summary = {
        "enabled": True,
        "used": len(failed_units) + len(clashes) < len(units),
        "error": "; ".join(f"{label}: {err}" for label, err in failed_units) or None,
        "units": len(units),
        "units_failed": [label for label, _ in failed_units],
        "failure_reasons": {label: err for label, err in failed_units},
        "units_clashed": list(clashes),
        "clashes": clashes,
        "workers": pool_size,
        "verify": verify,
        "units_not_orders": [units[i].label for i in not_orders],
        "units_python_discarded": python_discarded,
        "units_python_primary": python_primary,
        "units_python_unverified": python_unverified,
        "units_gemini_primary": gemini_primary,
    }
    return fill_records, summary


# ---------------------------------------------------------------------------
# Inbox file lifecycle: pending -> processing -> processed | failed
# ---------------------------------------------------------------------------


def _unique_target(target: Path) -> Path:
    if not target.exists():
        return target
    stem, suffix = target.stem, target.suffix
    n = 1
    while True:
        candidate = target.with_name(f"{stem}__{n}{suffix}")
        if not candidate.exists():
            return candidate
        n += 1


def _move_file(src: Path, dst: Path) -> Path:
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst = _unique_target(dst)
    shutil.move(str(src), str(dst))
    return dst


def _prune_empty_dirs(root: Path, *, keep_root: bool = True) -> None:
    for directory in sorted((p for p in root.rglob("*") if p.is_dir()), reverse=True):
        try:
            directory.rmdir()
        except OSError:
            pass
    if not keep_root:
        try:
            root.rmdir()
        except OSError:
            pass


def _recover_stale_processing(settings: Settings) -> None:
    """Files left in inbox/processing by a crashed run go back to pending."""
    logger = get_logger()
    root = settings.processing_dir
    if not root.exists():
        return
    for run_dir in [p for p in root.iterdir() if p.is_dir()]:
        for file in [p for p in run_dir.rglob("*") if p.is_file()]:
            target = _move_file(file, settings.pending_dir / file.relative_to(run_dir))
            logger.warning("Recovered unfinished file back to pending: %s", target.name)
        _prune_empty_dirs(run_dir, keep_root=False)


def _stage_pending_files(settings: Settings, run_id: str) -> Path | None:
    """Move every file in inbox/pending into inbox/processing/<run_id>."""
    logger = get_logger()
    pending = [p for p in settings.pending_dir.rglob("*") if p.is_file()]
    if not pending:
        return None
    run_dir = settings.processing_dir / run_id
    for file in pending:
        _move_file(file, run_dir / file.relative_to(settings.pending_dir))
    _prune_empty_dirs(settings.pending_dir)
    logger.info("Moved %s pending file(s) to %s", len(pending), run_dir)
    return run_dir


def _finalize_files(
    settings: Settings,
    scan_dir: Path,
    file_records: list[dict[str, Any]],
    produced_by_file: dict[str, bool],
    run_id: str,
    hints: dict[str, str] | None = None,
    reasons: dict[str, str] | None = None,
) -> dict[str, Path]:
    """File each input under inbox/processed/<date>/<run> or inbox/failed/<reason>/<run>.

    <reason> is one of FAILURE_REASONS, so failed files are sorted by why they failed.
    Returns relative path -> where the successfully processed file now lives.

    `produced_by_file` says, per relative path, whether the file's unit produced at least
    one order. In per-file mode that is decided file by file, so one bad file never drags
    the good ones into failed/.
    """
    logger = get_logger()
    by_path = {record.get("relative_path"): record for record in file_records}
    done_dir = settings.processed_dir / datetime.now().strftime("%Y-%m-%d") / run_id
    moved_ok = moved_failed = 0
    filed: dict[str, Path] = {}
    failed_roots: set[Path] = set()

    def produced(record: dict[str, Any]) -> bool:
        if record.get("status") == "duplicate_skipped":  # follows the file it duplicates
            return produced_by_file.get(record.get("duplicate_of"), False)
        return produced_by_file.get(record.get("relative_path"), False)

    for file in [p for p in scan_dir.rglob("*") if p.is_file()]:
        relative = file.relative_to(scan_dir)
        record = by_path.get(str(relative))
        if record is None:
            category = "unsupported_file"
            reason = "Unsupported or ignored file type; it was not processed."
        elif record.get("status") == "failed":
            category = "parse_error"
            reason = record.get("error") or "File could not be parsed."
        elif not produced(record):
            category = "no_order_found"
            reason = (
                "No order could be produced from this file "
                "(see output/logs/errors.log and the processing report)."
            )
            override = (reasons or {}).get(str(relative))
            if override:  # a (folder, text) pair, or a plain text = Gemini/Python clash
                category, reason = override if isinstance(override, tuple) else (
                    "gemini_python_clash",
                    override,
                )
            if category == "no_order_found" and hints and hints.get(str(relative)):
                reason += " " + hints[str(relative)]
                category = "missing_attachments"
        else:
            filed[str(relative)] = _move_file(file, done_dir / relative)
            moved_ok += 1
            continue
        failed_dir = settings.failed_dir / category / run_id
        failed_roots.add(failed_dir)
        target = _move_file(file, failed_dir / relative)
        target.with_name(target.name + ".error.txt").write_text(reason + "\n", encoding="utf-8")
        moved_failed += 1
        logger.error("Filed %s under failed/%s/: %s", relative, category, reason)

    _prune_empty_dirs(scan_dir, keep_root=False)
    print(f"Inbox: {moved_ok} file(s) -> {done_dir}")
    for root in sorted(failed_roots):
        print(f"Inbox: file(s) FAILED ({root.parent.name}) -> {root}")
    return filed


# Sub-folders of inbox/failed/: one per reason a file can fail.
FAILURE_REASONS = (
    "missing_attachments",    # the email lists Excel/PDF files that were not supplied
    "gemini_python_clash",    # Gemini and Python disagree about the order
    "not_an_order",           # customer paperwork (ledger, GST certificate, cheque), nothing ordered
    "stock_transfer",         # a site-to-site stock transfer (STO), not a customer GT order
    "no_order_found",         # nothing usable could be extracted
    "parse_error",            # the file could not be read
    "unsupported_file",       # not an order file type
    "party_not_in_form",      # order extracted, but its customer is not a party in the form
    "gemini_unavailable",     # Gemini was out of quota/overloaded and Python alone is not sure
    "needs_manual_review",    # order extracted but validation blocks filling it
    "missing_information",   # order extracted, but the form needs data the sources lack (address)
    "cancelled_order",        # the email cancels / withdraws the order: nothing is filled
    "price_mismatch",         # the form cannot give the price the order states: nothing is previewed
    "form_fill_error",        # the GT form could not be filled for another reason
)


def _refile_fill_failures(
    settings: Settings,
    units: list[Unit],
    filed: dict[str, Path],
    failures: list[tuple[dict[str, Any], str, str]],
    run_id: str,
) -> None:
    """Move files whose order could not be put into the form from processed/ to failed/.

    `failures` = (order record, reason folder, message). The order JSON stays in
    gemini/orders/, so the form can be filled later with `python fill_form.py <json>`.
    """
    logger = get_logger()
    by_label = {unit.label: unit for unit in units}
    done: set[str] = set()
    for record, category, message in failures:
        unit = by_label.get(record.get("unit"))
        if category == "gemini_unavailable":
            lead = (
                "Gemini could not check this file (out of quota or overloaded) and Python alone "
                "is not sure enough to fill the form. Run it again when Gemini is available:"
            )
            what = "Order not filled (Gemini unavailable)"
        elif category == "needs_manual_review":
            lead = "The order was extracted but is flagged for manual review, so the form was not filled:"
            what = "Order not filled"
        elif category == "missing_information":
            lead = "The order was extracted but the form needs information the files do not contain:"
            what = "Order incomplete"
        elif category == "cancelled_order":
            lead = (
                "The email says this order is cancelled, so the form was not filled. If it is "
                "still wanted, remove the cancelling message or fill it by hand:"
            )
            what = "Order cancelled"
        elif category == "price_mismatch":
            lead = (
                "The form cannot give the price the order states, so no preview was opened (the "
                "tab is left filled in Chrome for a person):"
            )
            what = "Price mismatch"
        else:
            lead = "The order was extracted but could not be put into the GT form:"
            what = "Form fill failed"
        text = (
            f"{lead} {message} "
            f"The order JSON is kept at {record.get('output_file')}; fix the cause, then run: "
            f"python fill_form.py \"{record.get('output_file')}\""
        )
        logger.error("%s for %s (%s): %s", what, record.get("unit"), category, message)
        if unit is None or unit.label in done:
            continue
        done.add(unit.label)
        target_root = settings.failed_dir / category / run_id
        for relative in unit.files:
            current = filed.get(relative)
            if current is None or not current.exists():
                continue
            target = _move_file(current, target_root / relative)
            target.with_name(target.name + ".error.txt").write_text(text + "\n", encoding="utf-8")
            print(f"Inbox: {relative} moved to {target_root} ({category})")


def _review_reason_text(record: dict[str, Any]) -> str:
    """Why an order is flagged for review (kept in its JSON by the reconciler), as one sentence."""
    try:
        data = json.loads(Path(record["output_file"]).read_text(encoding="utf-8"))
    except (KeyError, OSError, ValueError):
        return ""
    reasons = data.get("reconciliation", {}).get("review_reasons") or []
    return "; ".join(str(reason) for reason in reasons) + ("." if reasons else "")


def _stamp_order_json(path: str, key: str, value: str) -> None:
    """Record a fact about the source emails in the order JSON (read later by the form filler)."""
    try:
        file = Path(path)
        data = json.loads(file.read_text(encoding="utf-8"))
        data.setdefault("reconciliation", {})[key] = value
        file.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except (OSError, ValueError):
        get_logger().exception("Could not record %s in %s", key, path)


def _fill_forms(
    order_records: list[dict[str, Any]],
    *,
    fill_review: bool,
    settings: Settings,
    cancelled: dict[str, str] | None = None,
    address_pending: dict[str, str] | None = None,
) -> list[tuple[dict[str, Any], str, str]]:
    """Fill the GT Sales Order Form: one browser tab per order, each left on its preview.

    Every tab waits for a human to press Confirm or Cancel; nothing is ever submitted
    by the script. Returns (order record, failure reason folder, message) for every order
    that could not be filled, so the caller can log it and file its source as failed.
    """
    failures: list[tuple[dict[str, Any], str, str]] = []
    paths: list[Path] = []
    queued: dict[str, dict[str, Any]] = {}  # order JSON path -> its record
    queued_gts: dict[frozenset[str], str] = {}  # GT set -> source file it was queued from
    for record in order_records:
        if not record.get("output_file"):
            continue
        source = record.get("unit") or "?"
        if cancelled and source in cancelled:
            print(f"Skipping form fill (the email cancels the order): {record['customer']} <- {source}")
            failures.append((record, "cancelled_order", f"The email says: \"{cancelled[source]}\"."))
            continue
        if address_pending and source in address_pending:
            _stamp_order_json(record["output_file"], "address_pending", address_pending[source])
        if record.get("validation", {}).get("requires_manual_review") and not fill_review:
            print(f"Skipping form fill (needs manual review): {record['customer']} <- {source}")
            problems = record.get("validation", {}).get("errors") or [
                "flagged for manual review: " + (_review_reason_text(record) or "see the order JSON")
            ]
            if record.get("extractor") == "python-fallback":
                # Gemini was meant to settle this and could not: say so, not just "review"
                problems = problems + [_review_reason_text(record)]
                failures.append((record, "gemini_unavailable", " ".join(p for p in problems if p)))
            else:
                failures.append((record, "needs_manual_review", " ".join(problems)))
            continue
        # Only real GT numbers identify an order: new requests (no GT yet, "N/A") are
        # never treated as duplicates of each other.
        gts = frozenset(
            normalize_gt(str(g)) for g in record.get("gt_numbers") or [] if is_real_gt(str(g))
        )
        if gts and gts in queued_gts:
            print(
                f"Skipping duplicate: {record['customer']} ({', '.join(sorted(gts))}) from "
                f"{source} has the same GT number(s) as the order already queued from "
                f"{queued_gts[gts]}. Use --combine if these files are parts of one order."
            )
            continue
        for other, other_source in queued_gts.items():
            if gts & other:
                print(
                    f"WARNING: {source} shares GT number(s) {', '.join(sorted(gts & other))} "
                    f"with the order queued from {other_source}; check both previews."
                )
        if gts:
            queued_gts[gts] = source
        path = Path(record["output_file"])
        paths.append(path)
        queued[str(path)] = record
    if not paths:
        print("No orders to fill into the form.")
        return failures

    from automation.form_filler import fill_orders

    print(
        f"\nFilling GT Sales Order Form: {len(paths)} order(s), one browser tab each "
        "(you press Confirm or Cancel in each preview)..."
    )
    settings.form_dir.mkdir(parents=True, exist_ok=True)
    try:
        results = fill_orders(paths)
    except Exception as exc:  # e.g. Chrome could not be started
        get_logger().exception("Form filling could not run")
        print(f"Form filling could not run: {exc}")
        print("The order JSON files are saved; retry later with: python fill_form.py --all")
        return failures + [
            (queued[str(p)], "form_fill_error", f"Form filling could not run: {exc}") for p in paths
        ]

    waiting = 0
    print("\nForm filling summary")
    print("--------------------")
    for result in results:
        name = Path(result.json_file).name
        record = queued.get(str(result.json_file), {})
        with (settings.form_dir / "fill_log.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {
                        "time": datetime.now().isoformat(timespec="seconds"),
                        "json": result.json_file,
                        "source": record.get("unit"),
                        "tab": result.tab_number,
                        "skus_filled": result.skus_filled,
                        "preview_clicked": result.submitted,
                        "preview_open": result.preview_open,
                        "error": result.error,
                        "notes": list(getattr(result, "notes", []) or []),
                    }
                )
                + "\n"
            )
        tab = f"Tab {result.tab_number}" if result.tab_number else "No tab"
        real = [g for g in record.get("gt_numbers", []) if is_real_gt(str(g))]
        who = f"{record.get('customer', name)} ({', '.join(real) if real else 'new order, GT assigned by the form'})"
        source = f" <- {record['unit']}" if record.get("unit") else ""
        if result.error:
            print(f"  {tab}: FAILED  {who}{source}: {result.error}")
            lowered = result.error.lower()
            party_problem = "no party" in lowered or "aliases" in lowered or "did not appear" in lowered
            failures.append(
                (
                    record,
                    result.category or ("party_not_in_form" if party_problem else "form_fill_error"),
                    result.error,
                )
            )
        elif result.preview_open:
            waiting += 1
            print(f"  {tab}: WAITING for your Confirm/Cancel  {who}, {result.skus_filled} SKUs{source}")
            for note in getattr(result, "notes", []) or []:
                print(f"      CHECK: {note}")
        else:
            print(
                f"  {tab}: FILLED but the preview did not open - check this tab  "
                f"{who}, {result.skus_filled} SKUs{source}"
            )
    if waiting:
        print(f"\n{waiting} tab(s) are waiting for your approval in Chrome (window stays open).")
    return failures


def _file_record(scanned: ScannedFile) -> dict[str, Any]:
    return {
        "path": str(scanned.path),
        "relative_path": scanned.relative_path,
        "extension": scanned.extension,
        "size": scanned.size,
        "sha256": scanned.sha256,
        "modified_at": scanned.modified_at.isoformat(),
    }


def _write_invalid_payload(order: Any, settings: Settings, error: Exception) -> Path:
    settings.reports_dir.mkdir(parents=True, exist_ok=True)
    target = settings.reports_dir / f"invalid_{order.order_id}.json"
    try:
        output = build_order_output(order, _failed_validation(str(error)), settings)
        target.write_text(
            json.dumps(order_payload(output), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    except Exception:
        target.write_text(
            json.dumps({"order_id": order.order_id, "error": str(error)}, indent=2),
            encoding="utf-8",
        )
    return target


def _failed_validation(message: str) -> Any:
    from processing.models import ValidationResult

    return ValidationResult(
        quantity_verified=False,
        price_calculated=False,
        total_verified=False,
        requires_manual_review=True,
        errors=[message],
    )


def _write_reports(report: dict[str, Any], settings: Settings) -> None:
    settings.reports_dir.mkdir(parents=True, exist_ok=True)
    json_path = settings.reports_dir / "processing_report.json"
    json_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    lines = [
        "GT Order Automation - Processing Report",
        "=" * 48,
        f"Run: {report['run']['run_id']}",
        f"Started: {report['run']['started_at']}",
        f"Finished: {report['run']['finished_at']}",
        f"Input: {report['run']['input_dir']}",
        "",
        "Summary",
        "-------",
        f"Files scanned: {report['run']['files_scanned']}",
        f"Unique files: {report['run']['files_unique']}",
        f"Duplicates skipped: {report['run']['duplicates_skipped']}",
        f"Files parsed: {report['run']['files_parsed']}",
        f"Files failed: {report['run']['files_failed']}",
        f"Evidence snapshots: {report['run']['evidence_snapshots']}",
        f"Orders generated: {report['run']['orders_generated']}",
        f"Orders requiring review: {report['run']['orders_requiring_review']}",
        f"Errors: {report['run']['errors']}",
        "",
        "Orders",
        "------",
    ]
    if report["orders"]:
        for order in report["orders"]:
            validation = order.get("validation", {})
            lines.append(
                f"- {order['customer']} | GTs: {', '.join(order.get('gt_numbers', []))} | "
                f"qty: {order['total_quantity']} | value: {order['total_order_value']} | "
                f"status: {order['status']} | review: {validation.get('requires_manual_review')}"
            )
            lines.append(f"  File: {order.get('output_file')}")
            for warning in validation.get("warnings", []):
                lines.append(f"  Warning: {warning}")
            for error in validation.get("errors", []):
                lines.append(f"  Error: {error}")
    else:
        lines.append("No orders generated.")
    if report["errors"]:
        lines.extend(["", "Pipeline Errors", "---------------"])
        for error in report["errors"]:
            lines.append(
                f"- [{error.get('stage')}] {error.get('file')}: {error.get('error')}"
            )
    (settings.reports_dir / "processing_report.txt").write_text(
        "\n".join(lines) + "\n", encoding="utf-8"
    )


def _update_manifest(report: dict[str, Any], settings: Settings) -> None:
    settings.logs_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = settings.logs_dir / "processed_manifest.json"
    manifest: dict[str, Any] = {"last_run": None, "files": {}, "orders": {}}
    if manifest_path.exists():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            manifest = {"last_run": None, "files": {}, "orders": {}}

    manifest["last_run"] = {
        "run_id": report["run"]["run_id"],
        "started_at": report["run"]["started_at"],
        "finished_at": report["run"]["finished_at"],
    }
    for file_record in report["files"]:
        digest = file_record.get("sha256")
        if not digest:
            continue
        manifest.setdefault("files", {})[digest] = {
            "path": file_record.get("relative_path"),
            "extension": file_record.get("extension"),
            "status": file_record.get("status"),
            "last_seen": report["run"]["finished_at"],
        }
    for order_record in report["orders"]:
        order_id = order_record.get("order_id")
        if not order_id:
            continue
        manifest.setdefault("orders", {})[order_id] = {
            "customer": order_record.get("customer"),
            "gt_numbers": order_record.get("gt_numbers"),
            "output_file": order_record.get("output_file"),
            "last_processed": report["run"]["finished_at"],
            "requires_manual_review": order_record.get("validation", {}).get(
                "requires_manual_review"
            ),
        }
    temporary = manifest_path.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    temporary.replace(manifest_path)


def _print_summary(report: dict[str, Any], settings: Settings) -> None:
    run = report["run"]
    print("")
    print("GT Order Automation - Phase 1")
    print("=" * 40)
    print(f"Files parsed       : {run['files_parsed']}")
    print(f"Orders generated   : {run['orders_generated']}")
    print(f"Manual review      : {run['orders_requiring_review']}")
    print(f"Errors             : {run['errors']}")
    if run.get("missing_attachments"):
        print(f"Missing attachments: {run['missing_attachments']}  (see warnings above)")
    print(f"Gemini orders      : {settings.gemini_orders_dir}")
    print(f"Python orders      : {settings.orders_dir}")
    print(f"Report             : {settings.reports_dir / 'processing_report.txt'}")
    print(f"Errors log         : {settings.logs_dir / 'errors.log'}")


if __name__ == "__main__":
    sys.exit(main())
