"""Order lines written as plain sentences in an email.

Field staff often write the whole order as one line:

    Ginza pro Blue 65 nos @3250/- per piece.
    20 pcs Nile Blk @ Rs 1,550
    Please send 10 sets of Salzburg 44L Cabin Bags
    Salzburg 44L Cabin Black x 5 @ ₹2,999/-
    Nile Blk - 20pcs - Rs.1550

This module reads such lines with strict rules: a line only counts when it has a quantity
(a number with a unit word - nos / pcs / pieces / sets ... -, "qty 65", "x 5" or "5x") AND a
product name. The product stays as written; the SKU master list (processing/sku_catalog.py)
maps it to a Vinculum SKU and never guesses. Anything that does not fit the pattern is ignored,
so this can only miss an order, never invent one. An amount is never guessed either: "3.25k" or
"2 lakh" leaves the price empty.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_UNIT = r"(?:nos|no|pcs|pc|pieces|piece|units|unit|sets|set|bags|bag)"
# A bare number is never a quantity: sizes such as "44L" or "24 inch" must not become one.
_QTY = re.compile(
    r"(?<![\w.,/-])(?:"
    rf"(\d{{1,5}})\s*{_UNIT}\b\.?"
    r"|(?:qty|quantity|qnty)\s*[:=\-]?\s*(\d{1,5})\b"
    r"|[x×]\s*(\d{1,5})\b(?!\s*(?:l\b|ltr|inch|cm|\"|'|\d))"
    r"|(\d{1,5})\s*[x×](?=\s|$)(?!\s*\d)"
    r")",
    re.IGNORECASE,
)
# A price follows "@", "rate", "price", "at" or a currency mark (Rs / ₹ / INR), or is written
# "3250/-" / "3250/pc".
_AMOUNT = r"(\d[\d,]*(?:\.\d+)?)(?![\d])"
_PRICE = re.compile(
    r"(?:(?:@|\brate\b|\bprice\b|\bat\b)\s*[:=\-]?\s*(?:(?:rs|inr)\b\.?|₹)?\s*"
    r"|(?:\brs\b\.?|₹|\binr\b)\s*[:=\-]?\s*)"
    + _AMOUNT
    + r"|"
    + _AMOUNT
    + r"\s*/\s*(?:-|pc|pcs|piece|pieces|each|nos)(?!\w)",
    re.IGNORECASE,
)
_SCALED = re.compile(r"^\s*(?:k\b|lakh|lac\b|l\b|cr\b|crore)", re.IGNORECASE)
# Email header lines and revision / cancellation sentences are not order lines.
_HEADER = re.compile(r"^\s*(?:subject|fwd?|re|from|to|cc|bcc|date|sent)\s*:|\bmail\s+-\s", re.IGNORECASE)
_REVISION = re.compile(
    r"^\s*(?:make|change|update|revise|increase|reduce|decrease|cancel|remove|add)\b"
    r"|\binstead\s+of\b|\bchanged?\s+to\b|\brevised\b|\bmake\s+it\b",
    re.IGNORECASE,
)
_LEADING = re.compile(
    r"^\s*(?:[-*•>\d]+[.)]\s+|[-*•>#]\s*|#\d+\s+)?"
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
    "b2b", "gt", "free", "message", "messages", "attachment", "attachments", "qty", "quantity",
    "price", "rate", "x",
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


def _price_of(line: str, match: re.Match | None) -> float | None:
    if not match:
        return None
    amount = next((group for group in match.groups() if group), None)
    if not amount:
        return None
    try:
        price = float(amount.replace(",", ""))
    except ValueError:
        return None
    if _SCALED.match(line[match.end():]):
        return None  # "3.25k" / "2 lakh": an amount is never guessed
    return price


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", text.lower()))


def _drop_repeats(lines: list[TextOrderLine]) -> list[TextOrderLine]:
    """The same item written twice (a subject line and the sentence in the body): keep the fuller one."""
    keep: list[TextOrderLine] = []
    for line in lines:
        mine = _words(line.product)
        covered = any(
            other is not line
            and other.quantity == line.quantity
            and line.unit_price in (None, other.unit_price)
            and mine < _words(other.product)
            for other in lines
        )
        if not covered:
            keep.append(line)
    return keep


def parse_text_order_lines(text: str | None) -> list[TextOrderLine]:
    """Order lines found in free text; [] when nothing matches the strict pattern."""
    found: list[TextOrderLine] = []
    seen: set[tuple[str, float, float | None]] = set()
    for raw in re.split(r"[\r\n]+", text or ""):
        line = re.sub(r"\s+", " ", raw).strip()
        if not line or len(line) > 300 or _HEADER.search(line) or _REVISION.search(line):
            continue
        match = _QTY.search(line)
        if not match:
            continue
        price_match = _PRICE.search(line)
        price = _price_of(line, price_match)
        quantity = float(next(group for group in match.groups() if group))
        if quantity <= 0:
            continue
        # a price written before the quantity ("@3250 65 nos") must not be read as part of it
        if price_match and price_match.end() <= match.start():
            end = len(line)
        else:
            end = price_match.start() if price_match and price_match.start() > match.end() else len(line)
        left = _clean_product(line[: match.start()] if not price_match or price_match.start() > match.start()
                              else line[: price_match.start()])
        right = _clean_product(line[match.end() : end])
        # "65nos of Ginza Pro": the product is what follows "of", not the words before the quantity
        of_follows = re.match(r"\s*of\s", line[match.end():], re.IGNORECASE) is not None
        first, second = (right, left) if of_follows else (left, right)
        product = first if _is_product(first) else second if _is_product(second) else ""
        if not product:
            continue
        key = (product.lower(), quantity, price)
        if key in seen:  # the same sentence quoted again further down the thread
            continue
        seen.add(key)
        found.append(TextOrderLine(product, quantity, price, line))
    return _drop_repeats(found)
