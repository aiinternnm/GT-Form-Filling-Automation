from __future__ import annotations

import atexit
import logging
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Keep every file the tests generate (attachments, Gemini logs, reports, inbox moves)
# out of the real project folders. This must happen before config.settings is imported,
# because it reads these variables once at import time.
_SCRATCH = Path(tempfile.mkdtemp(prefix="gt_tests_"))


def _cleanup_scratch() -> None:
    logging.shutdown()  # Windows cannot delete log files that are still open
    shutil.rmtree(_SCRATCH, ignore_errors=True)


atexit.register(_cleanup_scratch)
os.environ["GT_INBOX_DIR"] = str(_SCRATCH / "inbox")
os.environ["GT_GEMINI_DIR"] = str(_SCRATCH / "gemini")
os.environ["GT_OUTPUT_DIR"] = str(_SCRATCH / "output")
os.environ["GT_PARTY_LIST"] = str(_SCRATCH / "party_list.json")  # never touch the real cache
os.environ.pop("GT_INPUT_DIR", None)
os.environ.pop("GT_ATTACHMENTS_DIR", None)
os.environ.pop("GT_REPORTS_DIR", None)
os.environ.pop("GT_LOGS_DIR", None)
os.environ.pop("GT_ORDERS_DIR", None)

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _fresh_gemini_key_state():
    """Which API keys are 'exhausted' is remembered on disk: never carry it between tests."""
    from processing import gemini_extractor

    gemini_extractor.reset_key_state()
    gemini_extractor.reset_overload()
    yield
    gemini_extractor.reset_key_state()
    gemini_extractor.reset_overload()


SAMPLE_MHTML = ROOT / "tests" / "fixtures" / "emails" / "GT sample (Bhavya).mhtml"
SAMPLE_PDF = (
    ROOT
    / "tests"
    / "fixtures"
    / "pdf"
    / "GT Order Created - GT011126A3 - VIP Travel (Parel).pdf"
)
SCHEMA_PATH = ROOT / "schemas" / "order_schema.json"
