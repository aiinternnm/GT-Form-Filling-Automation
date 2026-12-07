"""Shared parsing, normalisation, and arithmetic helpers."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from config.settings import (
    APPROVAL_REQUEST_PHRASES,
    CURRENCY_SYMBOLS,
    GT_NUMBER_PATTERN,
    INSTRUCTION_KEYWORDS,
)

_WHITESPACE_RE = re.compile(r"[\s\u00a0]+")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w.-]+\.\w+")
_NUMBER_RE = re.compile(r"-?\d+(?:\.\d+)?")
_DATE_TEXT_RE = re.compile(
    r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun),\s+"
    r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+"
    r"\d{1,2},\s+\d{4}(?:\s+at\s+\d{1,2}:\d{2}(?:\s*[AP]M)?)?",
    re.IGNORECASE,
)
_DATE_DMY_RE = re.compile(
    r"\b\d{1,2}[-/ ](?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*[-/ ]\d{2,4}\b",
    re.IGNORECASE,
)
_DATE_LONG_RE = re.compile(
    r"\b\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{4}"
    r"(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?\b",
    re.IGNORECASE,
)

_DATETIME_FORMATS = (
    "%a, %b %d, %Y at %I:%M %p",
    "%a, %b %d, %Y at %I:%M:%S %p",
    "%a, %b %d, %Y at %I:%M%p",
    "%a, %b %d, %Y, %I:%M %p",
    "%a, %d %b %Y %H:%M:%S %z",
    "%a, %d %b %Y %H:%M:%S",
    "%a, %d %b %Y %H:%M",
    "%d-%b-%Y",
    "%d-%b-%Y %H:%M",
    "%d/%m/%Y",
    "%d/%m/%Y %H:%M",
    "%m/%d/%Y",
    "%m/%d/%y, %I:%M %p",
    "%d/%m/%y, %I:%M %p",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M:%S",
)


def normalize_whitespace(value: str | None) -> str:
    if value is None:
        return ""
    return _WHITESPACE_RE.sub(" ", str(value)).strip()


def normalize_key(value: str | None) -> str:
    return _NON_ALNUM_RE.sub("", normalize_whitespace(value).lower())


def normalize_description(value: str | None) -> str:
    """Loose key for comparing SKU codes to human-readable descriptions."""
    return _NON_ALNUM_RE.sub("", normalize_whitespace(value).lower())


def normalize_gt(value: str | None) -> str | None:
    if not value:
        return None
    match = re.search(GT_NUMBER_PATTERN, value, re.IGNORECASE)
    if match:
        return match.group(0).upper()
    cleaned = normalize_whitespace(value).upper()
    return cleaned or None


def is_real_gt(value: str | None) -> bool:
    """True only for an actual GT number (GT161026A2R). "N/A", "Unknown", "" are not."""
    return bool(value) and re.search(GT_NUMBER_PATTERN, value, re.IGNORECASE) is not None


def extract_gt_numbers(text: str | None) -> list[str]:
    if not text:
        return []
    found: list[str] = []
    for match in re.finditer(GT_NUMBER_PATTERN, text, re.IGNORECASE):
        gt = match.group(0).upper()
        if gt not in found:
            found.append(gt)
    return found


def extract_emails(text: str | None) -> list[str]:
    if not text:
        return []
    result: list[str] = []
    for match in _EMAIL_RE.finditer(text):
        email = match.group(0)
        if email.lower() not in {e.lower() for e in result}:
            result.append(email)
    return result


def parse_money(value: Any) -> float | None:
    """Parse a currency-ish cell such as '₹ 3,20,000' into 320000.0."""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float, Decimal)):
        return float(value)
    text = normalize_whitespace(str(value))
    if not text:
        return None
    negative = text.startswith("(") and text.endswith(")")
    for symbol in CURRENCY_SYMBOLS:
        text = text.replace(symbol, " ")
    text = text.replace(",", "")
    match = _NUMBER_RE.search(text)
    if not match:
        return None
    try:
        number = float(match.group(0))
    except ValueError:
        return None
    return -abs(number) if negative else number


def parse_number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float, Decimal)):
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
    text = normalize_whitespace(str(value)).replace(",", "")
    match = _NUMBER_RE.search(text)
    if not match:
        return None
    try:
        return float(match.group(0))
    except ValueError:
        return None


def parse_percent(value: Any) -> float | None:
    number = parse_number(value)
    if number is None:
        return None
    return number


def parse_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return _ensure_aware(value)
    text = normalize_whitespace(str(value))
    if not text:
        return None

    # Python's email parser is very tolerant of RFC 2822 dates.
    try:
        from email.utils import parsedate_to_datetime

        parsed = parsedate_to_datetime(text)
        if parsed is not None:
            return _ensure_aware(parsed)
    except (TypeError, ValueError, OverflowError):
        pass

    candidates = [text, text.replace(" at ", " "), text.replace(",", "")]
    for candidate in candidates:
        for fmt in _DATETIME_FORMATS:
            try:
                return _ensure_aware(datetime.strptime(candidate, fmt))
            except ValueError:
                continue
    return None


def _ensure_aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def find_dates(text: str | None) -> list[datetime]:
    if not text:
        return []
    dates: list[datetime] = []
    for pattern in (_DATE_TEXT_RE, _DATE_DMY_RE, _DATE_LONG_RE):
        for match in pattern.finditer(text):
            parsed = parse_datetime(match.group(0))
            if parsed and parsed not in dates:
                dates.append(parsed)
    dates.sort()
    return dates


def most_relevant_date(text: str | None) -> datetime | None:
    dates = find_dates(text)
    return dates[-1] if dates else None


def slugify(value: str | None, fallback: str = "order") -> str:
    text = normalize_whitespace(value)
    if not text:
        text = fallback
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", ascii_text).strip("_").lower()
    return slug or fallback


def stable_hash(value: str | bytes) -> str:
    if isinstance(value, str):
        value = value.encode("utf-8")
    return hashlib.sha256(value).hexdigest()


def file_sha256(path: Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def to_decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def round_money(value: Any) -> float | None:
    decimal_value = to_decimal(value)
    if decimal_value is None:
        return None
    return float(decimal_value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def clean_number(value: Any) -> Any:
    """Make JSON numbers compact: 50.0 -> 50, 2274.567 -> 2274.57."""
    if isinstance(value, Decimal):
        value = float(value)
    if isinstance(value, float):
        if value.is_integer():
            return int(value)
        return round(value, 2)
    return value


def clean_json(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: clean_json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean_json(item) for item in value]
    return clean_number(value)


def status_normalize(value: str | None) -> str:
    text = normalize_whitespace(value).lower()
    if not text:
        return "Unknown"
    compact = text.replace("_", " ").replace("-", " ")
    if "auto approved" in compact or "autoapproved" in compact:
        return "Auto-approved"
    if "pending" in compact or "awaiting approval" in compact:
        return "Pending approval"
    if "reject" in compact:
        return "Rejected"
    if "hold" in compact:
        return "On hold"
    if "allocat" in compact:
        return "Allocated"
    if "confirm" in compact:
        return "Confirmed"
    if "approved" in compact or "approval" in compact:
        return "Confirmed"
    return "Unknown"


def strip_approval_request_phrases(text: str) -> str:
    cleaned = text
    for phrase in APPROVAL_REQUEST_PHRASES:
        cleaned = re.sub(phrase, " ", cleaned, flags=re.IGNORECASE)
    return cleaned


def detect_instructions(text: str | None) -> list[dict[str, str]]:
    """Return instruction signals found in a message.

    The caller must still interpret chronology and authority. A keyword alone is
    never treated as the final decision.
    """
    if not text:
        return []
    cleaned = truncate_quoted_content(text)
    instructions: list[dict[str, str]] = []
    seen: set[str] = set()

    for name, patterns in INSTRUCTION_KEYWORDS.items():
        searchable = cleaned
        if name in {"APPROVED", "REJECTED"}:
            searchable = strip_approval_request_phrases(cleaned)
        for pattern in patterns:
            match = re.search(pattern, searchable, re.IGNORECASE | re.DOTALL)
            if match and name not in seen:
                instructions.append(
                    {
                        "type": name,
                        "matched_text": normalize_whitespace(match.group(0))[:200],
                    }
                )
                seen.add(name)
                break

    # "Auto-approved" already implies approval; avoid duplicate noise.
    if any(item["type"] == "APPROVED" for item in instructions) and re.search(
        r"auto[-\s]?approved", cleaned, re.IGNORECASE
    ):
        instructions = [item for item in instructions if item["type"] != "APPROVED"]
        if "AUTO_APPROVED" not in seen:
            instructions.append({"type": "AUTO_APPROVED", "matched_text": "auto-approved"})

    return instructions


def truncate_quoted_content(text: str) -> str:
    """Drop forwarded/quoted bodies that could inject stale instructions."""
    markers = (
        r"\n?From:\s",
        r"\n?Sent:\s",
        r"\n?Subject:\s",
        r"\n?On .* wrote:",
        r"\[Quoted text hidden\]",
        r"\n?--\s*\n",
    )
    cut = len(text)
    for marker in markers:
        match = re.search(marker, text, re.IGNORECASE)
        if match and match.start() > 0:
            cut = min(cut, match.start())
    return text[:cut]


def safe_read_text(path: Path) -> str:
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def truncate(value: str | None, length: int = 300) -> str:
    text = normalize_whitespace(value)
    if len(text) <= length:
        return text
    return text[: length - 3] + "..."


def is_sku_code(value: str | None) -> bool:
    """Heuristic: actual GT SKU codes look like NMH80293CS, not descriptions."""
    text = normalize_whitespace(value)
    if not text or " " in text:
        return False
    if not re.match(r"^[A-Z]{2,6}[0-9]{4,}[A-Z0-9_\-]*$", text, re.IGNORECASE):
        return False
    return not text.lower().startswith(("nm_ginza", "nm_pp", "nm_shibuya"))


def header_looks_like_data(cells: list[str]) -> bool:
    keys = {normalize_key(cell) for cell in cells}
    known = {
        "sku",
        "skucode",
        "skudesc",
        "description",
        "qty",
        "quantity",
        "orderqty",
        "total",
        "mrp",
        "csp",
        "disc",
        "discount",
        "value",
        "unitprice",
        "linestatus",
        "externorderno",
        "orderno",
        "availablequantity",
    }
    return len(keys & known) >= 2
