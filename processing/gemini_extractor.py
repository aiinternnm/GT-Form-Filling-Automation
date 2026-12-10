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
    GEMINI_API_KEY   required: one key, or several to rotate when a key's quota is reached:
                     GEMINI_API_KEY_1, GEMINI_API_KEY_2, ... or GEMINI_API_KEYS=a,b,c
                     (GOOGLE_API_KEY is also accepted)
    GEMINI_KEY_DAILY_LIMIT  optional N: set a key aside after N requests per model per
                     Pacific day, before the API refuses (0 = off, only a 429 switches key)
    GEMINI_TIME_BUDGET_SECONDS  most time per file spent on retries/rotation when Gemini is
                     overloaded, then Python's result is used (default 240, 0 = no limit)
    GEMINI_MODEL     default gemini-3.8-flash
    GEMINI_FALLBACK_MODELS  comma list tried in order when the model is unavailable/overloaded
    GEMINI_EFFORT    low | medium | high   (thinking effort, default medium)
"""

from __future__ import annotations

import hashlib
import json
import logging
import mimetypes
import os
import re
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
MIN_ATTEMPT_SECONDS = 45  # no attempt gets a shorter deadline than this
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
    customer: str | None = Field(
        default=None,
        description=(
            "Only when this delivery group belongs to a DIFFERENT store/outlet/party than the "
            "order's customer: that store's name as written in its sheet name or the email, "
            "e.g. 'Saravana Padi' or 'Saravana T Nagar'. Null otherwise."
        ),
    )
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
    cancelled: bool = Field(
        default=False,
        description=(
            "true when the emails say this order is cancelled, withdrawn or must not be processed "
            "(even in a later reply, with the original request quoted below it)"
        ),
    )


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
18. A retailer often sends ONE SHEET PER STORE (file names like "Saravana T Nagar PO.xlsx" and \
"Saravana Padi PO.xlsx"). Every store is a separate customer (party) in the system. Return one \
order per store, with that store's name in customer exactly as the sheet name / email says (keep \
the store words: "Saravana T Nagar", not just "Saravana"); or, if you keep one order, give each \
gts entry its own customer. Never merge the sheets of different stores into one customer.
19. The file name of a sheet is evidence: when the email body does not name the customer, the \
sheet's file name does.
20. CANCELLATION: if the newest message of the thread says the order is cancelled / withdrawn / "treating this order as cancelled" / "do not process", set cancelled=true on that order, give its lines status Rejected and quote the sentence in notes - the quoted original request below it is then history, not an order. (Only a later system record such as "GT Order Created" outranks it.) A message that CHANGES the order (other quantity, colour, price, address) is a revision: use the latest instruction and say so in notes.
21. A delivery date written as a weekday ("Tuesday", "by Friday") is relative to the date of the message that says it; resolve it to a date (yyyy-mm-dd) and mention the sentence in notes. If the email says the delivery address or contact will be shared later, leave them null and say so in notes.
22. A line that is free of charge ("FOC", "free", "free with ...", "complimentary", "no charge") gets unit_price 0 and total_price 0 (a stated token price such as 1 stays 1) and a note saying it is free. A price that is simply not stated stays null - never 0.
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


def api_key_slots() -> list[tuple[str, str]]:
    """Every configured API key as (name of the setting, key), in the order they are tried.

    Accepted: GEMINI_API_KEY, GEMINI_API_KEYS (comma list), GEMINI_API_KEY_1, _2, _3 ... and
    GOOGLE_API_KEY. Duplicates are dropped. The key itself is never logged or printed.
    """
    _load_env()
    slots: list[tuple[str, str]] = []

    def add(name: str, value: str | None) -> None:
        value = (value or "").strip().strip('"').strip("'")
        if value and all(value != existing for _, existing in slots):
            slots.append((name, value))

    add("GEMINI_API_KEY", os.getenv("GEMINI_API_KEY"))
    for position, part in enumerate((os.getenv("GEMINI_API_KEYS") or "").split(","), start=1):
        add(f"GEMINI_API_KEYS[{position}]", part)
    numbered = []
    for name, value in os.environ.items():
        match = re.fullmatch(r"GEMINI_API_KEY_(\d+)", name.strip(), re.IGNORECASE)
        if match:
            numbered.append((int(match.group(1)), name.strip().upper(), value))
    for _, name, value in sorted(numbered):
        add(name, value)
    add("GOOGLE_API_KEY", os.getenv("GOOGLE_API_KEY"))
    return slots


def api_keys() -> list[str]:
    return [key for _, key in api_key_slots()]


def api_key() -> str | None:
    """The first configured key (also loads gemini/.env)."""
    keys = api_keys()
    return keys[0] if keys else None


# --------------------------------------------------------------------------
# Several API keys: use the next one when a key's quota is reached
# --------------------------------------------------------------------------
#
# Quota is per key and per model. A key that answers "429 RESOURCE_EXHAUSTED" is skipped for
# that model until the time the API names (retryDelay), also by later runs: the state is kept
# in gemini/key_state.json (key fingerprints only, never the keys). With
# GEMINI_KEY_DAILY_LIMIT=N a key is also set aside once it has answered N requests for a model
# on the current (Pacific) day, so the next key takes over before the limit is hit. 0 = off.

_state_lock = threading.Lock()
_dead_keys: set[str] = set()  # keys the API rejected (invalid / revoked) during this process
_warned: set[str] = set()  # keys already reported on the console in this process
# A key the API rejected (expired, invalid, revoked, suspended, leaked) is not used by later
# runs for this long; then it gets one more chance (it may have been renewed). Putting a
# different key in .env makes it count as a new key at once.
DEAD_KEY_RECHECK_SECONDS = float(os.getenv("GEMINI_DEAD_KEY_RECHECK_HOURS", "6") or 6) * 3600


def _state_path() -> Path:
    return Path(os.getenv("GT_GEMINI_KEY_STATE") or (GEMINI_DIR / "key_state.json"))


def _key_id(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:10]


def _pacific_day(now: float | None = None) -> str:
    """Date on the Pacific clock: the free-tier daily quota resets at midnight there."""
    stamp = time.time() if now is None else now
    try:
        from zoneinfo import ZoneInfo

        return datetime.fromtimestamp(stamp, ZoneInfo("America/Los_Angeles")).strftime("%Y-%m-%d")
    except Exception:  # no tz database on this machine: Pacific standard time is UTC-8
        return datetime.fromtimestamp(stamp - 8 * 3600, timezone.utc).strftime("%Y-%m-%d")


def _load_state() -> dict[str, Any]:
    try:
        data = json.loads(_state_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(state: dict[str, Any]) -> None:
    try:
        path = _state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(state, indent=1), encoding="utf-8")
        os.replace(temporary, path)
    except OSError as exc:  # the cache is optional: Gemini must work without it
        logger.warning("Could not save the API key state: %s", exc)


def reset_key_state() -> None:
    """Forget which keys are exhausted (tests; or after changing the keys)."""
    with _state_lock:
        _dead_keys.clear()
        _warned.clear()
        try:
            _state_path().unlink()
        except OSError:
            pass


def _clock() -> float:
    return time.monotonic()


def time_budget_seconds() -> float:
    """Most time one file may spend on Gemini retries/rotation (0 = no limit). Never cuts a call
    that is already running; it only stops starting new attempts."""
    try:
        return max(0.0, float(os.getenv("GEMINI_TIME_BUDGET_SECONDS", "240") or 0))
    except ValueError:
        return 240.0


def key_daily_limit() -> int:
    try:
        return max(0, int(os.getenv("GEMINI_KEY_DAILY_LIMIT", "0") or 0))
    except ValueError:
        return 0


# A model that is overloaded (503/504) is overloaded for every key: Google's capacity, not a key's
# quota. It is remembered for a few minutes, in the state file, so the next file (and a run started
# a minute later) does not sit through the same stuck calls again.
OVERLOAD_COOLDOWN_SECONDS = 300
QUICK_FAILURE_SECONDS = 20  # an error this fast is worth one more try; a deadline error is not
NON_FINAL_ATTEMPT_SECONDS = 100  # longest wait on a better model before the weaker one gets a go


def _model_overloaded(model: str) -> bool:
    with _state_lock:
        entry = _load_state().get(f"overload|{model}")
    return bool(entry) and float(entry.get("until", 0)) > time.time()


def _mark_overloaded(model: str) -> None:
    with _state_lock:
        state = _load_state()
        state[f"overload|{model}"] = {"until": time.time() + OVERLOAD_COOLDOWN_SECONDS}
        _save_state(state)


def reset_overload() -> None:
    with _state_lock:
        state = _load_state()
        for name in [name for name in state if name.startswith("overload|")]:
            del state[name]
        if state:
            _save_state(state)


def _slot_blocked(key: str, model: str) -> str | None:
    """Why this key must not be used for this model right now, or None when it may."""
    key_id = _key_id(key)
    if key_id in _dead_keys:
        return "the API rejected this key (expired / invalid)"
    now = time.time()
    with _state_lock:
        state = _load_state()
    dead = state.get(f"dead|{key_id}")
    if dead and float(dead.get("until", 0)) > now:
        _dead_keys.add(key_id)
        return "the API rejected this key earlier (expired / invalid)"
    entry = state.get(f"{key_id}|{model}")
    if not entry:
        return None
    if float(entry.get("until", 0)) > now:
        minutes = int((float(entry["until"]) - now) / 60) + 1
        return f"quota exhausted (retry in about {minutes} min)"
    limit = key_daily_limit()
    if limit and entry.get("day") == _pacific_day() and int(entry.get("count", 0)) >= limit:
        return f"daily limit of {limit} requests reached"
    return None


def _retry_seconds(text: str) -> float:
    """How long the API says to wait ('retryDelay': '8436s' / 'retry in 1h19m3.7s'); else 15 min."""
    match = re.search(r"retryDelay['\"]?\s*:\s*['\"]?([\d.]+)s", text)
    if match:
        return float(match.group(1))
    match = re.search(r"retry in\s+(?:(\d+)h)?(?:(\d+)m)?(?:([\d.]+)s)?", text)
    if match and any(match.groups()):
        hours, minutes, seconds = (float(part or 0) for part in match.groups())
        return hours * 3600 + minutes * 60 + seconds
    return 15 * 60.0


def _mark_dead(key: str, slot_name: str, reason: str) -> None:
    """The API rejected this key: skip it now and in later runs (until the recheck time)."""
    key_id = _key_id(key)
    _dead_keys.add(key_id)
    with _state_lock:
        state = _load_state()
        state[f"dead|{key_id}"] = {
            "until": time.time() + DEAD_KEY_RECHECK_SECONDS,
            "setting": slot_name,
            "reason": reason[:120],
        }
        _save_state(state)
    if key_id not in _warned:
        _warned.add(key_id)
        message = (
            f"WARNING: {slot_name} was rejected by Google ({reason[:80]}); the next API key is "
            "used instead. Replace it in gemini/.env."
        )
        logger.error(message)
        print(message, flush=True)


def _mark_exhausted(key: str, model: str, seconds: float) -> None:
    until = time.time() + min(max(seconds, 20.0), 24 * 3600.0) + 30
    with _state_lock:
        state = _load_state()
        entry = state.setdefault(f"{_key_id(key)}|{model}", {})
        entry["until"] = until
        _save_state(state)


def _count_request(key: str, model: str) -> None:
    """One answered request for the daily-limit guard (a no-op while the limit is off)."""
    if not key_daily_limit():
        return
    today = _pacific_day()
    with _state_lock:
        state = _load_state()
        entry = state.setdefault(f"{_key_id(key)}|{model}", {})
        if entry.get("day") != today:
            entry["day"], entry["count"] = today, 0
        entry["count"] = int(entry.get("count", 0)) + 1
        _save_state(state)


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
    slots = api_key_slots()
    if not slots:
        raise GeminiUnavailable(
            "GEMINI_API_KEY (or GEMINI_API_KEY_1, GEMINI_API_KEY_2 ...) is not set "
            "(put it in gemini/.env or the environment)."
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
    http_options = types.HttpOptions(timeout=REQUEST_TIMEOUT_SECONDS * 1000)
    clients: dict[str, Any] = {}
    secrets = [key for _, key in slots]

    def scrub(text: str) -> str:  # a key must never reach a log or an error message
        for secret in secrets:
            text = text.replace(secret, "***")
        return text

    contents = [PROMPT, *build_contents(documents, types)]

    response = None
    model = models[0]
    used_slot = ""
    last_error = "no model attempted"
    skipped: list[str] = []
    started = _clock()
    budget = time_budget_seconds()
    out_of_time = False
    final_model = models[-1]
    # The best model first, on every key, before falling back to a weaker model: a key whose
    # quota is reached (now or in an earlier run) is passed over for the next key. Overload
    # belongs to the model: once two keys met it, the model is skipped. The weakest model is
    # always tried (a little past the budget) so a busy day still gives Gemini a chance.
    for model in models:
        is_final = model == final_model
        if is_final and budget:
            # the weakest model gets its own allowance, counted from when it starts
            limit = (_clock() - started) + REQUEST_TIMEOUT_SECONDS
        else:
            limit = budget
        if _model_overloaded(model) and not is_final:
            skipped.append(f"{model}: overloaded a moment ago, skipped")
            continue
        overloaded_keys = 0  # keys that already met this model's overload
        for slot_name, key in slots:
            if limit and _clock() - started > limit:
                out_of_time = True  # an outage must not hold the whole run up: Python's result is used
                break
            if overloaded_keys >= 2 and not is_final:
                _mark_overloaded(model)
                skipped.append(f"{model}: overloaded on {overloaded_keys} keys, skipped")
                break
            blocked = _slot_blocked(key, model)
            if blocked:
                skipped.append(f"{model} / {slot_name}: {blocked}")
                continue
            if key not in clients:
                clients[key] = genai.Client(api_key=key, http_options=http_options)
            outcome = ""
            for attempt in range(len(RETRY_DELAYS) + 1):
                logger.info(
                    "Calling Gemini model=%s key=%s effort=%s documents=%s run=%s attempt=%s",
                    model, slot_name, effort, len(documents), run_id, attempt + 1,
                )
                # a call must not run past the file's budget (a stuck model burns its whole deadline)
                remaining = (limit - (_clock() - started)) if limit else REQUEST_TIMEOUT_SECONDS
                timeout_s = REQUEST_TIMEOUT_SECONDS if is_final else max(
                    MIN_ATTEMPT_SECONDS, min(NON_FINAL_ATTEMPT_SECONDS, remaining)
                )
                attempt_started = _clock()
                try:
                    response = clients[key].models.generate_content(
                        model=model,
                        contents=contents,
                        config=types.GenerateContentConfig(
                            response_mime_type="application/json",
                            response_schema=GResult,
                            temperature=0,
                            thinking_config=_thinking_config(types, model, effort),
                            http_options=types.HttpOptions(timeout=int(timeout_s * 1000)),
                        ),
                    )
                    break
                except Exception as exc:
                    text = scrub(str(exc))
                    last_error = f"{model} ({slot_name}): {text}"
                    # A quota error will not clear in a few seconds: do not wait, switch to
                    # the next key at once. Overload (500/503/504) is worth a retry.
                    quota = "RESOURCE_EXHAUSTED" in text or "exceeded your current quota" in text.lower()
                    lowered = text.lower()
                    rejected = (
                        "API_KEY_INVALID" in text
                        or "PERMISSION_DENIED" in text
                        or "UNAUTHENTICATED" in text
                        or text[:3] in ("401", "403")
                        or any(
                            phrase in lowered
                            for phrase in (
                                "api key not valid", "api key expired", "api key was reported as leaked",
                                "has been suspended", "api key is invalid", "invalid api key",
                                "expired api key",
                            )
                        )
                    )
                    transient = not quota and not rejected and any(
                        code in text[:40] for code in ("429", "500", "503", "504")
                    )
                    quick = _clock() - attempt_started < QUICK_FAILURE_SECONDS
                    logger.error("Gemini call failed (%s)", last_error[:300])
                    if quota:
                        _mark_exhausted(key, model, _retry_seconds(text))
                        outcome = "quota"
                    elif rejected:
                        _mark_dead(key, slot_name, text[:80])
                        outcome = "rejected"
                    elif (
                        transient
                        and quick  # a failure that took its whole deadline will not clear in 5 s
                        and attempt < len(RETRY_DELAYS)
                        and overloaded_keys == 0
                        and not (limit and _clock() - started > limit)
                    ):
                        time.sleep(RETRY_DELAYS[attempt])
                        continue
                    else:
                        outcome = "transient" if transient else "error"
                    break
            if response is not None:
                used_slot = slot_name
                _count_request(key, model)
                break
            if outcome == "transient":
                # overload is a property of the model: the next key gets ONE try (no waiting
                # again); a second overloaded key skips the model
                overloaded_keys += 1
            elif outcome == "error":
                break  # the request itself is bad: another key will not help
        if response is not None or (out_of_time and is_final):
            break
    if response is None:
        if out_of_time:
            last_error = f"time budget of {budget:.0f} s used up; {last_error}"
        if skipped and last_error == "no model attempted":
            last_error = "every API key is unusable (out of quota or rejected): " + "; ".join(skipped[:6])
        raise GeminiUnavailable(
            f"All Gemini models failed ({len(slots)} API key(s) tried). Last error: {last_error}"
        )
    logger.info("Gemini answered using model %s (key %s)", model, used_slot)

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
        gt_customers: list[str] = []  # the party of each entry of gt_orders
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
            gt_customers.append((gt.customer or "").strip() or g_order.customer.strip())
        if not gt_orders:
            continue
        # Delivery groups that Gemini assigned to different customers (one sheet per store)
        # become separate orders: every store is its own party in the form.
        grouped: dict[str, list[GTOrder]] = {}
        for customer, gt_order in zip(gt_customers, gt_orders):
            grouped.setdefault(customer, []).append(gt_order)
        for customer, group in grouped.items():
            if g_order.cancelled:  # the email cancels the order: nothing may be filled from it
                for gt_order in group:
                    gt_order.status = "Rejected"
                    for item in gt_order.order_lines:
                        item.line_status = "Rejected"
            statuses = [gt.status for gt in group]
            order_status = _overall_status(statuses)
            order_id = stable_hash(
                f"{normalize_key(customer)}|{','.join(gt.gt_number for gt in group)}"
                f"|{round(sum(gt.total_price for gt in group), 2)}"
            )[:10]
            orders.append(
                ReconciledOrder(
                    order_id=order_id,
                    customer=customer,
                    channel=g_order.channel or "GT",
                    currency=currency,
                    snapshots=[],
                    final_snapshots=[],
                    gt_orders=group,
                    total_quantity=round(sum(gt.total_quantity for gt in group), 4),
                    total_order_value=round_money(sum(gt.total_price for gt in group)) or 0.0,
                    order_status=order_status,
                    reconciliation={
                        "extractor": "gemini",
                        "notes": g_order.notes,
                        **({"cancelled": g_order.notes or "the email cancels this order"} if g_order.cancelled else {}),
                    },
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
