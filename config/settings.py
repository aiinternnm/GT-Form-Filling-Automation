"""Central configuration for the GT Order Automation system.

All paths are resolved relative to the project root unless overridden through
environment variables or command-line arguments.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

# ---------------------------------------------------------------------------
# Folder layout (see README "Folder structure")
#   inbox/    everything that comes IN   (pending -> processing -> processed|failed)
#   gemini/   everything Gemini          (.env key, orders, raw responses, logs)
#   output/   everything else that goes OUT (python orders, reports, logs...)
# ---------------------------------------------------------------------------
INBOX_DIR = Path(os.getenv("GT_INBOX_DIR", BASE_DIR / "inbox"))
PENDING_DIR = Path(os.getenv("GT_INPUT_DIR", INBOX_DIR / "pending"))
PROCESSING_DIR = INBOX_DIR / "processing"
PROCESSED_DIR = INBOX_DIR / "processed"
FAILED_DIR = INBOX_DIR / "failed"

GEMINI_DIR = Path(os.getenv("GT_GEMINI_DIR", BASE_DIR / "gemini"))
GEMINI_ORDERS_DIR = GEMINI_DIR / "orders"
GEMINI_RAW_DIR = GEMINI_DIR / "raw_responses"
GEMINI_LOGS_DIR = GEMINI_DIR / "logs"

OUTPUT_DIR = Path(os.getenv("GT_OUTPUT_DIR", BASE_DIR / "output"))
PYTHON_ORDERS_DIR = Path(os.getenv("GT_ORDERS_DIR", OUTPUT_DIR / "python_orders"))
REPORTS_DIR = Path(os.getenv("GT_REPORTS_DIR", OUTPUT_DIR / "reports"))
LOGS_DIR = Path(os.getenv("GT_LOGS_DIR", OUTPUT_DIR / "logs"))
FORM_DIR = OUTPUT_DIR / "form_fill"
ATTACHMENTS_DIR = Path(os.getenv("GT_ATTACHMENTS_DIR", REPORTS_DIR / "attachments"))
SCHEMAS_DIR = BASE_DIR / "schemas"
SCHEMA_PATH = Path(os.getenv("GT_SCHEMA_PATH", SCHEMAS_DIR / "order_schema.json"))

SUPPORTED_EXTENSIONS = {
    ".pdf",
    ".docx",
    ".doc",
    ".xlsx",
    ".xls",
    ".xlsm",
    ".html",
    ".htm",
    ".mhtml",
    ".mht",
    ".eml",
    ".txt",
    ".csv",
    ".png",
    ".jpg",
    ".jpeg",
    ".tif",
    ".tiff",
    ".bmp",
    ".webp",
}

TEXT_EXTENSIONS = {".txt"}
HTML_EXTENSIONS = {".html", ".htm"}
MHTML_EXTENSIONS = {".mhtml", ".mht"}
EMAIL_EXTENSIONS = {".eml"}
PDF_EXTENSIONS = {".pdf"}
WORD_EXTENSIONS = {".docx", ".doc"}
EXCEL_EXTENSIONS = {".xlsx", ".xls", ".xlsm"}
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp"}

IGNORED_NAMES = {
    "desktop.ini",
    "thumbs.db",
    ".ds_store",
    "icon\r",
}
IGNORED_PATTERNS = (
    "~$",
    "~",
    ".tmp",
    ".temp",
    ".crdownload",
    ".part",
    ".partial",
    ".lock",
    ".pyc",
    ".log",
)
IGNORED_DIRECTORIES = {
    ".git",
    ".svn",
    ".hg",
    "__pycache__",
    ".venv",
    "venv",
    "node_modules",
    "output",
}

OCR_ENABLED = os.getenv("GT_OCR_ENABLED", "0").strip().lower() in {"1", "true", "yes", "on"}
OCR_LANGUAGE = os.getenv("GT_OCR_LANGUAGE", "eng")

# Money / arithmetic tolerance used when comparing calculated values with
# values explicitly stated by the source documents.
AMOUNT_ABS_TOLERANCE = float(os.getenv("GT_AMOUNT_ABS_TOLERANCE", "2.00"))
AMOUNT_PCT_TOLERANCE = float(os.getenv("GT_AMOUNT_PCT_TOLERANCE", "0.01"))
QUANTITY_TOLERANCE = float(os.getenv("GT_QUANTITY_TOLERANCE", "0.0001"))

DEFAULT_CURRENCY = "INR"
CHANNEL = "GT"
SCHEMA_VERSION = "1.0.0"

STATUS_VALUES = (
    "Confirmed",
    "Allocated",
    "Auto-approved",
    "Pending approval",
    "Rejected",
    "On hold",
    "Unknown",
)

# Authority ranking used by the reconciliation engine. Higher values win when
# documents disagree, unless a newer record of equal authority exists.
AUTHORITY = {
    "allocation_record": 100,
    "system_gt_creation": 70,
    "revised_request": 35,
    "request": 25,
    "instruction": 20,
    "available_inventory": 5,
}

# Signals in email text. These are interpreted together with chronology and
# system-generated records; the latest timestamp is never used as the sole
# decision factor.
INSTRUCTION_KEYWORDS = {
    "HOLD": (
        r"\bhold\b",
        r"\bon hold\b",
        r"\bhold the gt\b",
        r"\bhold gt\b",
        r"\bput .* on hold\b",
    ),
    "REVISE": (
        r"\brevise\b",
        r"\brevision\b",
        r"\bcorrect(?:ed|ion)?\b",
        r"\bwrong pric",
        r"\bproper pric",
        r"\bamend\b",
        r"\bupdate[d]? .*(?:qty|quantity|price|sku)\b",
    ),
    "CREATE": (
        r"\bcreate\b.{0,20}\bgt\b",
        r"\benter\b.{0,20}\bgt\b",
        r"\bpunch\b.{0,30}\bgt\b",
        r"\bcreate\b.{0,10}\bthe order\b",
    ),
    "APPROVED": (r"\bapproved\b",),
    "REJECTED": (r"\breject(?:ed)?\b",),
}

# Phrases that describe a request for approval rather than an actual approval
# decision. They are removed before looking for APPROVED / REJECTED.
APPROVAL_REQUEST_PHRASES = (
    r"reply with\s+approved\s+or\s+reject",
    r"respond with\s+approved\s+or\s+reject",
    r"requested approval",
    r"pending approval",
    r"approval required",
    r"reason for approval",
    r"awaiting approval",
    r"approval pending",
)

GT_NUMBER_PATTERN = r"\bGT[0-9]{6,}[A-Z0-9]*\b"
CURRENCY_SYMBOLS = ("₹", "Rs.", "Rs", "INR", "$")


@dataclass(frozen=True)
class Settings:
    input_dir: Path = PENDING_DIR  # where new files are dropped
    pending_dir: Path = PENDING_DIR
    processing_dir: Path = PROCESSING_DIR
    processed_dir: Path = PROCESSED_DIR
    failed_dir: Path = FAILED_DIR
    gemini_dir: Path = GEMINI_DIR
    gemini_orders_dir: Path = GEMINI_ORDERS_DIR
    gemini_raw_dir: Path = GEMINI_RAW_DIR
    gemini_logs_dir: Path = GEMINI_LOGS_DIR
    orders_dir: Path = PYTHON_ORDERS_DIR  # Python (primary) order JSON
    form_dir: Path = FORM_DIR
    reports_dir: Path = REPORTS_DIR
    logs_dir: Path = LOGS_DIR
    attachments_dir: Path = ATTACHMENTS_DIR
    schema_path: Path = SCHEMA_PATH
    ocr_enabled: bool = OCR_ENABLED
    ocr_language: str = OCR_LANGUAGE
    amount_abs_tolerance: float = AMOUNT_ABS_TOLERANCE
    amount_pct_tolerance: float = AMOUNT_PCT_TOLERANCE
    quantity_tolerance: float = QUANTITY_TOLERANCE
    currency: str = DEFAULT_CURRENCY
    channel: str = CHANNEL
    schema_version: str = SCHEMA_VERSION
    supported_extensions: frozenset[str] = field(
        default_factory=lambda: frozenset(SUPPORTED_EXTENSIONS)
    )

    def ensure_directories(self) -> None:
        for directory in (
            self.pending_dir,
            self.processing_dir,
            self.processed_dir,
            self.failed_dir,
            self.gemini_dir,
            self.gemini_orders_dir,
            self.gemini_raw_dir,
            self.gemini_logs_dir,
            self.orders_dir,
            self.form_dir,
            self.reports_dir,
            self.logs_dir,
            self.attachments_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)


def get_settings() -> Settings:
    settings = Settings()
    settings.ensure_directories()
    return settings
