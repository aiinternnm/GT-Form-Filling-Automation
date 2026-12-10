"""Things an order email says in words that change what must be done with it.

* **Cancellation** - "we are treating this order as cancelled", "please cancel the order",
  "do not process this order". A cancelled order must never be put into the form: the file is
  held (failed/cancelled_order/) for a person to look at.
* **Address to follow** - "Badal will share the delivery address". The order has no delivery
  address yet; the form's old "last used address" for the party must not be used instead.

Both read free text only (an email body, an email printed to PDF), never a spreadsheet, and
quoted history lines ("> ...") are ignored. A match is a reason for a person to look, so the
patterns are deliberately plain sentences, not guesses.
"""

from __future__ import annotations

import re
from typing import Iterable

_FLAGS = re.IGNORECASE
_CANCEL_PATTERNS = (
    # "we are treating this order as cancelled", "consider the PO as cancelled"
    re.compile(r"\b(?:treat|treating|treated|consider|considering|considered|mark|marking|marked)\b"
               r"[^.\n]{0,25}\bas\s+(?:being\s+)?cancel+ed\b", _FLAGS),
    # "the order is cancelled", "PO has been cancelled", "order stands cancelled"
    re.compile(r"\b(?:order|po|purchase order)\b[^.\n]{0,40}"
               r"\b(?:is|was|has been|have been|stands?|got|gets|being|now)\s+(?:now\s+)?cancel+ed\b", _FLAGS),
    # "please cancel the order", "cancel this PO"
    re.compile(r"\bcancel\s+(?:the\s+|this\s+|that\s+|my\s+|our\s+|above\s+|same\s+)?"
               r"(?:order|po|purchase order)\b", _FLAGS),
    # "order cancellation", "cancellation of the order"
    re.compile(r"\border\s+cancell?ation\b|\bcancell?ation\s+of\s+(?:the\s+|this\s+)?(?:order|po)\b", _FLAGS),
    # "do not process this order", "don't dispatch the order"
    re.compile(r"\b(?:do\s+not|don'?t|dont)\s+(?:process|proceed|dispatch|ship)\b[^.\n]{0,30}\b(?:order|po)\b", _FLAGS),
)
_NEGATED = re.compile(r"\b(?:not|no|never|don'?t|cannot|can'?t|without|if|unless|in case)\b[^.\n]{0,20}$", _FLAGS)

_ADDRESS_PENDING_PATTERNS = (
    re.compile(r"\baddress\b[^.\n]{0,40}\b(?:will|shall|to)\s+(?:be\s+)?(?:share|shared|send|sent|provide|provided|given|follow)", _FLAGS),
    re.compile(r"\b(?:will|shall|to)\s+(?:share|send|provide|give|confirm)\b[^.\n]{0,50}\baddress\b", _FLAGS),
    re.compile(r"\baddress\s*(?:to\s+follow|will\s+follow|awaited|pending|tbd)\b", _FLAGS),
)


def _body_lines(text: str | None) -> Iterable[str]:
    for raw in re.split(r"[\r\n]+", text or ""):
        line = " ".join(raw.split())
        if line and not line.startswith(">"):
            yield line


def find_cancellation(text: str | None) -> str | None:
    """The sentence that cancels the order, or None."""
    for line in _body_lines(text):
        for pattern in _CANCEL_PATTERNS:
            match = pattern.search(line)
            if match and not _NEGATED.search(line[: match.start()]):
                return line[:240]
    return None


def find_address_pending(text: str | None) -> str | None:
    """The sentence that says the delivery address will be sent later, or None."""
    for line in _body_lines(text):
        for pattern in _ADDRESS_PENDING_PATTERNS:
            if pattern.search(line):
                return line[:240]
    return None


def scan_documents(documents: Iterable, finder) -> str | None:
    """First match of `finder` in the free text of the documents (spreadsheets are not read)."""
    for document in documents:
        if str(getattr(document, "path", "")).lower().endswith((".xlsx", ".xls", ".xlsm", ".csv")):
            continue
        found = finder(getattr(document, "text", None))
        if found:
            return found
    return None
