"""Secondary extractor: Gemini reads the raw input files and returns structured orders.

The Python rule-based pipeline is the primary extractor. Gemini independently checks
Python's order (a disagreement sends the file to failed/gemini_python_clash) and
provides the order itself when Python found nothing usable (e.g. a plain request email).

Everything Gemini lives in the `gemini/` folder:
    gemini/.env            API key + model settings (secret)
    gemini/orders/         order JSON used when Gemini's order is the one filled
    gemini/raw_responses/  raw model response per run (audit trail)
    gemini/logs/gemini.log all Gemini activity and errors

Configuration (environment variables or gemini/.env):
    GEMINI_API_KEY   required (GOOGLE_API_KEY is also accepted)
    GEMINI_MODEL     default gemini-3.8-flash
    GEMINI_FALLBACK_MODELS  comma list tried in order when the model is unavailable/overloaded
    GEMINI_EFFORT    low | medium | high   (thinking effort, default medium)
"""

from __future__ import annotations

import json
import logging
import mimetypes
import os
import threading
import time
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from config.settings import BASE_DIR, GEMINI_DIR, GEMINI_LOGS_DIR, GEMINI_RAW_DIR
from processing.models import (
    ExtractedDocument,
    GTOrder,
    OrderLine,
    ReconciledOrder,
)
from processing.order_reconciler import _overall_status, _source_file_record
from processing.utils import normalize_key, round_money, stable_hash, status_normalize

logger = logging.getLogger("gt_gemini")

DEFAULT_MODEL = "gemini-3.8-flash"
DEFAULT_FALLBACKS = "gemini-3.7-flash,gemini-3.5-flash"
REQUEST_TIMEOUT_SECONDS = 150  # one stuck model must not block the run
RETRY_DELAYS = (5, 20)  # seconds between attempts on transient errors (429/500/503)
DEFAULT_EFFORT = "medium"
# Thinking-token budgets for models that take a budget (Gemini 2.5 family).
THINKING_BUDGETS = {"low": 2048, "medium": 8192, "high": 24576}


def configure_gemini_logging(logs_dir: Path = GEMINI_LOGS_DIR) -> logging.Logger:
    """Dedicated gemini/logs/gemini.log (separate from the pipeline log)."""
    logs_dir.mkdir(parents=True, exist_ok=True)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
    handler = RotatingFileHandler(
        logs_dir / "gemini.log", maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8"
    )
    handler.setFormatter(
        logging.Formatter("%(asctime)s | %(levelname)-8s | %(message)s", "%Y-%m-%d %H:%M:%S")
    )
    logger.addHandler(handler)
    return logger
MAX_INLINE_BYTES = 18 * 1024 * 1024
BINARY_TYPES = {".pdf": "application/pdf"}
IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}


class GeminiUnavailable(RuntimeError):
    """No API key / SDK, or the API call failed."""


# --------------------------------------------------------------------------
# Structured-output schema Gemini must follow
# --------------------------------------------------------------------------


class GLine(BaseModel):
    sku: str = Field(description="SKU code exactly as in the final system record, e.g. NMHPP0858FM")
    quantity: float
    unit_price: float | None = Field(default=None, description="Net price per unit after discount")
    total_price: float | None = Field(default=None, description="Line value as stated in the source")
    status: str = Field(default="Unknown", description="Confirmed, Allocated, Auto-approved, Pending approval, Rejected, On hold or Unknown")
    description: str | None = None
    mrp: float | None = None
    csp: float | None = None
    discount_percent: float | None = None


class GGT(BaseModel):
    gt_number: str
    status: str = "Unknown"
    delivery_address: str | None = None
    contact_person: str | None = None
    contact_number: str | None = Field(default=None, description="10 digit phone number only")
    delivery_date: str | None = Field(default=None, description="ISO date yyyy-mm-dd")
    customer_code: str | None = Field(
        default=None, description="Vinculum customer code if the source states one, e.g. 1003540"
    )
    lines: list[GLine]


class GOrder(BaseModel):
    customer: str
    channel: str = "GT"
    gts: list[GGT]
    notes: str | None = Field(default=None, description="Anything ambiguous or contradictory")


class GResult(BaseModel):
    orders: list[GOrder]


PROMPT = """You extract GT (General Trade) sales orders for Nasher Miles from the attached \
documents (emails, PDFs, spreadsheets, images). Return one order per customer, with one entry per \
GT number.

Rules:
1. The FINAL system record is authoritative for quantities, prices and statuses: an allocation \
record / "GT Order Created" system email outranks an earlier customer request, even if the request \
has a newer timestamp. Do not use the newest timestamp alone.
2. If a GT has no system record, use the most authoritative remaining evidence.
3. HOLD / REVISE instructions are context only; they do not override a later system record.
4. "Available inventory" numbers are NOT order quantities.
5. Only include SKUs present in the final record for that GT. Do not invent SKUs, quantities or prices.
6. SKU must be the code (e.g. NMH80293CS), not the description.
7. For each GT / delivery group copy the delivery address, contact person, 10-digit contact number \
and delivery date (yyyy-mm-dd) from the system GT-creation message when present; otherwise take \
them from the order email itself (the ship-to / "deliver to" / billing address block, the "Mob" or \
phone number, the person named such as "Mr Karan", a stated delivery date). Use null only when the \
files really contain none. Write the address as in the source (name, street, area, city, state, \
pincode) without GST numbers or phone numbers; if "bill to" and "ship to" differ, use ship-to.
8. unit_price is the net price per unit; total_price is the line value stated in the source \
(null if not stated). discount_percent only if stated.
9. If something is ambiguous or contradictory, put it in the order's notes.
10. Excel/PDF attachments that are provided are part of the order: read them together with the \
email (they usually carry the GT number, SKU codes, quantities, prices and addresses). If an email \
says it has attachments that were NOT provided (see the NOTE line in the file), say so in notes.
11. If an SKU code is not given, set sku to the product wording exactly as written, keeping the \
collection, colour and size words (e.g. "Salzburg 44L Cabin Black & Orange"); do NOT invent a code. \
The system maps it to the master-list SKU. Size equivalents: 44L = 20 inch = 55 cm = Small (S); \
76L = 24 inch = 65 cm = Medium (M); 108L = 28 inch = 75 cm = Large (L). Families: 20-24 (set of 2: \
small+medium), 24-28 (set of 2: medium+large), S3 (set of 3: 20-24-28). Keep such size words in sku.
12. A GT number is NOT required: new orders have none yet (the form creates it after approval). \
Then use gt_number "N/A", with one gts entry per delivery address/store. What matters is the party \
name, SKU, quantity, price and product name. If the price is stated including GST or delivery, copy \
it as unit_price and mention that in notes.
13. customer = the buying/billing party as it would appear in a party list (e.g. "Harris", \
"Amicus Technology Pvt Ltd", "Crossword BookStore Pvt Ltd"), not the Nasher Miles sender, not a \
person's name. When only a PO sheet is attached, take the customer from the email subject, body or \
file name (e.g. "PO Nexus 27th Nov" -> "Nexus"). Put the product name in description.
14. A system email often lists the SAME items twice: once as "Order Items" and again split per \
warehouse / Vinculum order ("Order Punching", "Allocated in Vinculum"). Count every SKU once: use the \
"Order Items" table and treat the per-warehouse tables as a breakdown of it. The stated "Total: Qty" \
must equal the sum of your quantities. A table that continues on the next page is the same table.
15. If the source states a Vinculum "Customer code" for the party, put it in customer_code.
16. Return NO orders (an empty list) for documents that are not customer sales orders: ledger / \
customer creation requests, GST certificates, cancelled cheques, KYC papers, site-to-site stock \
transfers (STO), and plain conversations without any ordered items.
17. If a sheet gives a catalogue name such as "NM_Shibuya_Black_S-3" keep it exactly in sku; do not \
shorten or reformat it.
Numbers must be plain numbers (no currency symbols or thousands separators)."""


# --------------------------------------------------------------------------
# Input preparation
# --------------------------------------------------------------------------


def _load_env() -> None:
    """Load gemini/.env first (preferred), then a project-root .env as a fallback."""
    for env_file in (GEMINI_DIR / ".env", BASE_DIR / ".env"):
        if not env_file.exists():
            continue
        try:
            from dotenv import load_dotenv

            load_dotenv(env_file, override=False)
        except ImportError:  # minimal fallback parser
            for raw in env_file.read_text(encoding="utf-8").splitlines():
                line = raw.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, _, value = line.partition("=")
                    os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def api_key() -> str | None:
    _load_env()
    return os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")


def _table_text(rows: list[list[str]]) -> str:
    return "\n".join(" | ".join(cell.strip() for cell in row) for row in rows)


def document_as_text(document: ExtractedDocument) -> str:
    """Plain-text rendering of an already-parsed document (emails, Word, Excel...)."""
    name = document.metadata.get("relative_path", document.path.name)
    parts = [f"=== FILE: {name} ==="]
    parent = document.metadata.get("parent_file")
    if parent:
        parts.append(f"(attachment of email: {parent})")
    missing = document.metadata.get("missing_attachments")
    if missing:
        parts.append(
            "NOTE: this email lists attachments that were NOT provided to the system: "
            + "; ".join(missing)
        )
    if document.messages:
        for msg in document.messages:
            parts.append(
                f"--- Message {msg.index} | From: {msg.sender} | Sent: {msg.timestamp} | "
                f"Subject: {msg.subject} ---\n{msg.body}"
            )
            for table in msg.tables:
                parts.append("[table]\n" + _table_text(table.all_rows))
    else:
        if document.text:
            parts.append(document.text)
        for table in document.tables:
            parts.append("[table]\n" + _table_text(table.all_rows))
    return "\n".join(parts)


def build_contents(documents: list[ExtractedDocument], types: Any) -> list[Any]:
    contents: list[Any] = []
    for document in documents:
        suffix = document.path.suffix.lower()
        name = document.metadata.get("relative_path", document.path.name)
        raw_bytes = None
        mime = BINARY_TYPES.get(suffix)
        if mime is None and suffix in IMAGE_TYPES:
            mime = mimetypes.guess_type(document.path.name)[0] or "image/png"
        if mime:
            size = document.path.stat().st_size
            if size <= MAX_INLINE_BYTES:
                raw_bytes = document.path.read_bytes()
            else:
                logger.warning("%s is too large to send inline (%s bytes); text only", name, size)
        if raw_bytes is not None:
            contents.append(f"=== FILE: {name} ===")
            contents.append(types.Part.from_bytes(data=raw_bytes, mime_type=mime))
        else:
            contents.append(document_as_text(document))
    return contents


# --------------------------------------------------------------------------
# Gemini call + conversion
# --------------------------------------------------------------------------


def _thinking_config(types: Any, model: str, effort: str) -> Any:
    effort = effort if effort in THINKING_BUDGETS else DEFAULT_EFFORT
    if model.startswith("gemini-2.5"):
        return types.ThinkingConfig(thinking_budget=THINKING_BUDGETS[effort])
    return types.ThinkingConfig(thinking_level=effort)


def _save_raw_response(
    raw_dir: Path | None,
    run_id: str,
    model: str,
    effort: str,
    documents: list[ExtractedDocument],
    response: Any,
) -> None:
    if raw_dir is None:
        return
    try:
        raw_dir.mkdir(parents=True, exist_ok=True)
        usage = getattr(response, "usage_metadata", None)
        record = {
            "run_id": run_id,
            "saved_at": datetime.now(tz=timezone.utc).isoformat(),
            "model": model,
            "effort": effort,
            "documents": [d.metadata.get("relative_path", d.path.name) for d in documents],
            "usage": usage.model_dump() if hasattr(usage, "model_dump") else str(usage),
            "response_text": getattr(response, "text", None),
        }
        path = raw_dir / f"{run_id}.json"
        path.write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")
        logger.info("Saved raw Gemini response to %s", path)
    except Exception as exc:  # the audit trail must never break extraction
        logger.warning("Could not save raw Gemini response: %s", exc)


def call_gemini(
    documents: list[ExtractedDocument],
    *,
    run_id: str = "run",
    raw_dir: Path | None = GEMINI_RAW_DIR,
) -> GResult:
    key = api_key()
    if not key:
        raise GeminiUnavailable(
            "GEMINI_API_KEY is not set (put it in gemini/.env or the environment)."
        )
    try:
        from google import genai
        from google.genai import types
    except ImportError as exc:
        raise GeminiUnavailable("google-genai is not installed (pip install google-genai).") from exc

    effort = os.getenv("GEMINI_EFFORT", DEFAULT_EFFORT).lower()
    models = [os.getenv("GEMINI_MODEL", DEFAULT_MODEL)] + [
        name.strip()
        for name in os.getenv("GEMINI_FALLBACK_MODELS", DEFAULT_FALLBACKS).split(",")
        if name.strip()
    ]
    client = genai.Client(
        api_key=key, http_options=types.HttpOptions(timeout=REQUEST_TIMEOUT_SECONDS * 1000)
    )
    contents = [PROMPT, *build_contents(documents, types)]

    response = None
    model = models[0]
    last_error = "no model attempted"
    for model in models:
        for attempt in range(len(RETRY_DELAYS) + 1):
            logger.info(
                "Calling Gemini model=%s effort=%s documents=%s run=%s attempt=%s",
                model, effort, len(documents), run_id, attempt + 1,
            )
            try:
                response = client.models.generate_content(
                    model=model,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=GResult,
                        temperature=0,
                        thinking_config=_thinking_config(types, model, effort),
                    ),
                )
                break
            except Exception as exc:
                last_error = f"{model}: {exc}"
                text = str(exc)
                # A quota error will not clear in a few seconds: do not wait, go to the
                # next model straight away. Overload (500/503/504) is worth a retry.
                quota = "RESOURCE_EXHAUSTED" in text or "exceeded your current quota" in text.lower()
                transient = not quota and any(code in text[:40] for code in ("429", "500", "503", "504"))
                logger.error("Gemini call failed (%s)", last_error[:300])
                if transient and attempt < len(RETRY_DELAYS):
                    time.sleep(RETRY_DELAYS[attempt])
                    continue
                break  # not transient, quota, or retries used up -> next model
        if response is not None:
            break
    if response is None:
        raise GeminiUnavailable(f"All Gemini models failed. Last error: {last_error}")
    logger.info("Gemini answered using model %s", model)

    _save_raw_response(raw_dir, run_id, model, effort, documents, response)
    parsed = getattr(response, "parsed", None)
    if isinstance(parsed, GResult):
        return parsed
    try:
        return GResult.model_validate(json.loads(response.text))
    except Exception as exc:
        logger.error("Gemini returned unparseable output: %s", exc)
        raise GeminiUnavailable(f"Gemini returned unparseable output: {exc}") from exc


def _digits10(value: str | None) -> str | None:
    digits = "".join(ch for ch in (value or "") if ch.isdigit())
    return digits[-10:] or None


def to_reconciled_orders(
    result: GResult,
    documents: list[ExtractedDocument],
    currency: str = "INR",
) -> list[ReconciledOrder]:
    source_files = [_source_file_record(document) for document in documents]
    orders: list[ReconciledOrder] = []
    for g_order in result.orders:
        gt_orders: list[GTOrder] = []
        for gt in sorted(g_order.gts, key=lambda item: item.gt_number):
            lines = []
            for line in gt.lines:
                total = line.total_price
                if total is None and line.unit_price is not None:
                    total = line.unit_price * line.quantity
                lines.append(
                    OrderLine(
                        SKU=line.sku.strip(),
                        Quantity=line.quantity,
                        Unit_Price=line.unit_price,
                        Total_Cost_Price=round_money(total) if total is not None else None,
                        Line_Status=status_normalize(line.status or gt.status),
                        GT_Number=gt.gt_number,
                        SKU_Description=line.description,
                        MRP=line.mrp,
                        CSP=line.csp,
                        Discount_Percent=line.discount_percent,
                        Source_Reference="gemini",
                    )
                )
            if not lines:  # an order group without any SKU line is not an order
                continue
            gt_orders.append(
                GTOrder(
                    gt_number=gt.gt_number.strip(),
                    order_lines=lines,
                    total_quantity=round(sum(item.quantity for item in lines), 4),
                    total_price=round_money(sum(item.total_cost_price or 0 for item in lines)) or 0.0,
                    status=status_normalize(gt.status),
                    delivery_address=gt.delivery_address,
                    contact_person=gt.contact_person,
                    contact_number=_digits10(gt.contact_number),
                    delivery_date=gt.delivery_date,
                    customer_code=(gt.customer_code or None),
                    source_references=["gemini"],
                )
            )
        if not gt_orders:
            continue
        statuses = [gt.status for gt in gt_orders]
        order_status = _overall_status(statuses)
        order_id = stable_hash(
            f"{normalize_key(g_order.customer)}|{','.join(gt.gt_number for gt in gt_orders)}"
        )[:10]
        orders.append(
            ReconciledOrder(
                order_id=order_id,
                customer=g_order.customer.strip(),
                channel=g_order.channel or "GT",
                currency=currency,
                snapshots=[],
                final_snapshots=[],
                gt_orders=gt_orders,
                total_quantity=round(sum(gt.total_quantity for gt in gt_orders), 4),
                total_order_value=round_money(sum(gt.total_price for gt in gt_orders)) or 0.0,
                order_status=order_status,
                reconciliation={"extractor": "gemini", "notes": g_order.notes},
                source_files=source_files,
                notes=[g_order.notes] if g_order.notes else [],
            )
        )
    return orders


# Circuit breaker: when Gemini is overloaded or out of quota, every further call would
# only burn minutes in retries. After this many calls in a row that got no answer at all,
# the remaining units of the run skip Gemini and use Python's result (unverified).
FAILURE_LIMIT = int(os.getenv("GEMINI_FAILURE_LIMIT", "3"))
_breaker_lock = threading.Lock()
_consecutive_failures = 0


def reset_circuit() -> None:
    """Start of a run: Gemini gets a fresh chance."""
    global _consecutive_failures
    with _breaker_lock:
        _consecutive_failures = 0


def circuit_open() -> bool:
    with _breaker_lock:
        return FAILURE_LIMIT > 0 and _consecutive_failures >= FAILURE_LIMIT


def _note_outcome(answered: bool) -> None:
    global _consecutive_failures
    with _breaker_lock:
        _consecutive_failures = 0 if answered else _consecutive_failures + 1


def extract_orders(
    documents: list[ExtractedDocument],
    *,
    run_id: str = "run",
    raw_dir: Path | None = GEMINI_RAW_DIR,
) -> list[ReconciledOrder]:
    """Run Gemini over all parsed documents and return reconciled-order objects."""
    if circuit_open():
        raise GeminiUnavailable(
            f"Gemini skipped: {FAILURE_LIMIT} calls in a row got no answer (overloaded or out of "
            "quota), so the rest of this run does not wait for it."
        )
    try:
        result = call_gemini(documents, run_id=run_id, raw_dir=raw_dir)
    except GeminiUnavailable as exc:
        # no key / no SDK is a setup problem, not an outage: it does not trip the breaker
        _note_outcome(answered="not set" in str(exc) or "not installed" in str(exc))
        raise
    _note_outcome(True)
    orders = to_reconciled_orders(result, documents)
    logger.info("Gemini produced %s order(s)", len(orders))
    return orders
