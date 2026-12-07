"""Recognise inputs that are not customer GT sales orders, before spending a Gemini call.

Two kinds are found reliably by wording:

* ``not_an_order``  - ledger / customer-creation requests, GST certificates, cancelled
  cheques, KYC papers: paperwork about a customer, with nothing ordered.
* ``stock_transfer`` - a site-to-site stock transfer (STO, e.g. "po for palladium stock
  transfer"): an internal movement of stock, not a sale to a party, handled outside the GT
  form.

The check is deliberately conservative: a unit that shows order content (order lines read by
Python, SKU codes, a real GT number, quantity sentences) is never classified here.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from processing.text_orders import parse_text_order_lines

_LEDGER = re.compile(
    r"ledger\s+(?:creation|requisition)|new\s+ledger|gst\s+certificate|"
    r"cancell?ed\s+che(?:que|ck)|customer\s+(?:creation|master)|\bkyc\b",
    re.IGNORECASE,
)
_STOCK_TRANSFER = re.compile(
    r"stock\s+transfer|inter[\s-]?(?:store|site|warehouse)\s+transfer|\bSTO\b\s*(?:no|number|#)",
    re.IGNORECASE,
)
_SKU_LIKE = re.compile(r"\bNM[A-Z0-9]{5,}\b|\bNM_[A-Za-z0-9_\- ]{4,}", re.IGNORECASE)
_STO_HEADERS = ({"stono", "extstono"}, {"originsite", "destinationsite"})


@dataclass
class NonOrder:
    category: str  # a main.FAILURE_REASONS folder: "not_an_order" | "stock_transfer"
    message: str


def _header_keys(documents: list[Any]) -> set[str]:
    keys: set[str] = set()
    for document in documents:
        for table in getattr(document, "tables", []) or []:
            for cell in table.headers or (table.rows[0] if table.rows else []):
                keys.add(re.sub(r"[^a-z0-9]", "", str(cell).lower()))
    return keys


def classify_non_order(
    documents: list[Any], *, has_order_lines: bool, has_real_gt: bool
) -> NonOrder | None:
    """A NonOrder verdict for a unit's documents, or None when it may be an order."""
    names = " ".join(
        str(document.metadata.get("relative_path", document.path.name)) for document in documents
    )
    subjects = " ".join(
        str(message.subject or "") for document in documents for message in document.messages
    )
    # the body text only vetoes; the verdict itself rests on file names and subjects
    # (an order email may well mention "ledger requisition" or "stock transfer" in passing)
    prose = " ".join(
        (document.text or "")[:6000]
        for document in documents
        if document.file_type not in {"xlsx", "xls", "csv"}
    )
    headers = _header_keys(documents)
    evidence = f"{names} {subjects}"

    if not has_real_gt:
        sto_sheet = all(group & headers for group in _STO_HEADERS)
        if sto_sheet or _STOCK_TRANSFER.search(evidence):
            return NonOrder(
                "stock_transfer",
                "This is a stock transfer between sites (STO), not a customer GT sales order, "
                "so it is not entered through the GT form. Handle it as a transfer in Vinculum.",
            )

    if has_order_lines or has_real_gt:
        return None
    if not _LEDGER.search(evidence):
        return None
    if _SKU_LIKE.search(evidence) or parse_text_order_lines(prose):
        return None  # it also talks about products: let the extractors look at it
    return NonOrder(
        "not_an_order",
        "This is customer paperwork (ledger creation / GST certificate / cheque / KYC), "
        "not a sales order: nothing is ordered in it.",
    )
