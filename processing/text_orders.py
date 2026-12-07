"""Order lines written as plain sentences in an email.

Field staff often write the whole order as one line:

    Ginza pro Blue 65 nos @3250/- per piece.
    20 pcs Nile Blk @ Rs 1,550
    Please send 10 sets of Salzburg 44L Cabin Bags

This module reads such lines with strict rules: a line only counts when it has a
quantity followed by a unit word (nos / pcs / pieces / sets ...) AND a product name.
The product stays as written; the SKU master list (processing/sku_catalog.py) maps it to
a Vinculum SKU and never guesses. Anything that does not fit the pattern is ignored, so
this can only miss an order, never invent one.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_UNIT = r"(?:nos|no|pcs|pc|pieces|piece|units|unit|sets|set|bags|bag)"
_QTY = re.compile(rf"(?<![\w.,/-])(\d{{1,5}})\s*{_UNIT}\b\.?", re.IGNORECASE)
_PRICE = re.compile(
    r"(?:@|\brate\b|\bprice\b)\s*[:=\-]?\s*(?:rs\.?|₹|inr)?\s*(\d[\d,]*(?:\.\d+)?)",
    re.IGNORECASE,
)
_LEADING = re.compile(
    r"^\s*(?:[-*•>\d]+[.)]\s+|[-*•>]\s*)?"
    r"(?:(?:please|pls|pl|kindly)(?:\s+|$))*"
    r"(?:(?:process|send|dispatch|book|raise|create|need|required|require|order|supply|ship)(?:\s+|$))*"
    r"(?:(?:the|below|following|b2b|gt|order|orders|of|for)(?:\s+|$))*",
    re.IGNORECASE,
)
_CUT_AFTER = re.compile(
    r"\s+(?:to|for|per|each|only|from|at|by|with|deliver\w*|ship\w*|dispatch\w*)\b.*$|[.;,]\s.*$",
    re.IGNORECASE,
)
_NOISE_ONLY = {
    "nos", "no", "pcs", "pc", "pieces", "piece", "unit", "units", "set", "sets", "bag", "bags",
    "per", "piece.", "each", "only", "order", "orders", "of", "the", "and", "a", "to", "rs",
    "b2b", "gt", "free", "message", "messages", "attachment", "attachments",
}


@dataclass
class TextOrderLine:
    product: str
    quantity: float
    unit_price: float | None
    source_text: str


def _clean_product(text: str) -> str:
    text = _LEADING.sub("", text.strip())
    text = _CUT_AFTER.sub("", text)
    text = _LEADING.sub("", text)
    text = re.sub(r"^\s*(?:x|of|:|-)+\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"[\s\-:,;/@|]+$", "", text)
    return re.sub(r"\s+", " ", text).strip(" .\"'()")


def _is_product(text: str) -> bool:
    words = re.findall(r"[A-Za-z0-9]+", text)
    letters = sum(len(w) for w in words if re.search(r"[A-Za-z]", w))
    meaningful = [w for w in words if w.lower() not in _NOISE_ONLY]
    return letters >= 4 and len(meaningful) >= 1 and len(text) <= 120


def parse_text_order_lines(text: str | None) -> list[TextOrderLine]:
    """Order lines found in free text; [] when nothing matches the strict pattern."""
    found: list[TextOrderLine] = []
    seen: set[tuple[str, float, float | None]] = set()
    for raw in re.split(r"[\r\n]+", text or ""):
        line = re.sub(r"\s+", " ", raw).strip()
        if not line or len(line) > 300:
            continue
        match = _QTY.search(line)
        if not match:
            continue
        price_match = _PRICE.search(line)
        price = None
        if price_match:
            try:
                price = float(price_match.group(1).replace(",", ""))
            except ValueError:
                price = None
        quantity = float(match.group(1))
        if quantity <= 0:
            continue
        end = price_match.start() if price_match and price_match.start() > match.end() else len(line)
        left = _clean_product(line[: match.start()])
        right = _clean_product(line[match.end() : end])
        product = left if _is_product(left) else right if _is_product(right) else ""
        if not product:
            continue
        key = (product.lower(), quantity, price)
        if key in seen:  # the same sentence quoted again further down the thread
            continue
        seen.add(key)
        found.append(TextOrderLine(product, quantity, price, line))
    return found
