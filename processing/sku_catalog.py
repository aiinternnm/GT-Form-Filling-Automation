"""SKU master list lookup: turn product wording from emails into Vinculum SKU codes.

Source of truth is `masterlist_products_skus.xlsx` (sheets `inventorymasterlist` and
`VIN Dump`). The GT form searches by the Vinculum SKU (e.g. NMHPP0216FS), but emails
usually say things like "Salzburg 44L Cabin Bags (Black & Orange)" or "Nile 55cm Blk".

Size rules (single bags):
    44L  = 20 inch = 55 cm  = Small  (S)   -> description suffix _20
    76L  = 24 inch = 65 cm  = Medium (M)   -> description suffix _24
    108L = 28 inch = 75 cm  = Large  (L)   -> description suffix _28
Family (set) categories:
    20-24  (Small + Medium, "Set of 2")     -> suffix _20-24
    24-28  (Medium + Large, "Set of 2")     -> suffix _24-28
    S3     (20-24-28, "Set of 3")           -> suffix _S3

A line is only auto-mapped when exactly one catalogue SKU fits. Anything uncertain
is reported as ambiguous / not found with the candidates, never guessed.
"""

from __future__ import annotations

import os
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from config.settings import BASE_DIR
from processing.logging_setup import get_logger

logger = get_logger()

MASTERLIST_PATH = Path(os.getenv("GT_MASTERLIST", BASE_DIR / "masterlist_products_skus.xlsx"))

# size key (as used in catalogue descriptions) <-> short label
SIZE_LABELS = {"20": "S", "24": "M", "28": "L", "20-24": "SM", "24-28": "ML", "S3": "SML"}
_LITRE_TO_SIZE = {"44": "20", "76": "24", "108": "28"}
_CM_TO_SIZE = {"55": "20", "65": "24", "75": "28"}
_SET_SIZES = {
    frozenset({"20"}): "20",
    frozenset({"24"}): "24",
    frozenset({"28"}): "28",
    frozenset({"20", "24"}): "20-24",
    frozenset({"24", "28"}): "24-28",
    frozenset({"20", "24", "28"}): "S3",
}

COLOUR_ALIASES = {
    "blk": "black",
    "blck": "black",
    "org": "orange",
    "orng": "orange",
    "gry": "grey",
    "gray": "grey",
    "grn": "green",
    "blu": "blue",
    "wht": "white",
    "pnk": "pink",
    "ylw": "yellow",
    "yel": "yellow",
    "nvy": "navy",
    "pur": "purple",
    "brn": "brown",
    "bgn": "beige",
}

NOISE_WORDS = {
    "nm", "nasher", "miles", "bag", "bags", "luggage", "trolley", "trolleys", "cabin",
    "check", "in", "checkin", "hardside", "hardsided", "hard", "suitcase", "suitcases",
    "set", "of", "pcs", "pc", "piece", "pieces", "qty", "quantity", "size", "small",
    "medium", "large", "colour", "color", "and", "the", "a", "for", "with", "unit",
    "units", "no", "nos", "inch", "inches", "cm", "cms", "l", "ltr", "litre", "litres",
    "model", "name", "sku", "code", "x", "pair", "combo", "purchase", "confirmation",
}


@dataclass
class CatalogEntry:
    sku: str
    description: str
    size: str | None  # "20" | "24" | "28" | "20-24" | "24-28" | "S3" | None
    tokens: frozenset[str]  # split words + glued forms ("navy", "blue", "navyblue")
    core: frozenset[str] = frozenset()  # split words only (used to count unmatched words)
    collection: str | None = None
    colour: str | None = None
    mrp: float | None = None
    virtual: bool = False  # "_V" duplicate listing
    active: bool = True
    classification: str | None = None


@dataclass
class Resolution:
    status: str  # verified | resolved | ambiguous | not_found | unknown_code
    sku: str | None = None
    description: str | None = None
    mrp: float | None = None
    size: str | None = None
    size_label: str | None = None
    reason: str = ""
    candidates: list[dict[str, str]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status in {"verified", "resolved"}

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "sku": self.sku,
            "description": self.description,
            "size": self.size_label,
            "reason": self.reason,
            "candidates": self.candidates,
        }


# --------------------------------------------------------------------------
# Text helpers
# --------------------------------------------------------------------------


# "S2", "S-2", "set of 2", "2 pc set": a pair, sizes not named
_PAIR_WORDING = re.compile(r"(?<![a-z0-9])s[\s\-]?2(?![a-z0-9])|\bset\s+of\s+2\b|\b2\s*(?:pc|pcs|piece|pieces)\s+set\b")
# a catalogue description ending in a two-size range: NM_Oslo_Black_Gold_20-26, ..._24-28
_TWO_SIZE_SET = re.compile(r"_\d{2}-\d{2}(?:_V)?\s*$", re.IGNORECASE)


def _camel_split(text: str) -> str:
    return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", text)


def _tokenise(text: str) -> list[str]:
    return [t for t in re.split(r"[^a-z0-9]+", text.lower()) if t]


def _entry_tokens(description: str) -> tuple[frozenset[str], frozenset[str], str | None, bool]:
    """(all tokens, core tokens, size key, is _V listing) of a catalogue description."""
    desc = re.sub(r"\s*_\s*", "_", description.strip())
    virtual = bool(re.search(r"_V$", desc))
    if virtual:
        desc = desc[:-2]
    size = None
    match = re.search(r"_(20-24-28|20-24|24-28|20-28|20|24|28|S3)$", desc, re.IGNORECASE)
    if match:
        size = match.group(1).upper()
        size = "S3" if size == "20-24-28" else size
        desc = desc[: match.start()]
    core: set[str] = set()
    tokens: set[str] = set()
    for part in desc.split("_"):
        part = part.strip()
        if not part or part.upper() == "NM":
            continue
        split = set(_tokenise(_camel_split(part)))
        core.update(split)
        tokens.update(split)
        tokens.add(re.sub(r"[^a-z0-9]", "", part.lower()))
    tokens.discard("")
    return frozenset(tokens), frozenset(core), size, virtual


def _is_code_like(token: str) -> bool:
    """Collection codes such as 1304 or pp08 are not product wording."""
    return bool(re.fullmatch(r"[a-z]{0,3}\d+", token))


def _unmatched(entry: "CatalogEntry", query: set[str]) -> int:
    return sum(1 for t in entry.core - query if not _is_code_like(t))


def detect_size(text: str) -> tuple[str | None, str, str]:
    """Find the bag size in free text.

    Returns (size_key, reason, remaining_text). size_key is one of the catalogue size
    keys or None; `reason` explains None (conflict / not stated / set of 2 unspecified).
    """
    work = " " + text.lower().replace("_", " ") + " "
    text = text.replace("_", " ")
    votes: set[str] = set()
    found_set_word = bool(
        re.search(
            r"\bset\b|\bs[\s\-]?3\b|combo|\bpair\b|\bof\s+[23]\b|\b[23]\s*(?:pc|pcs|piece|pieces)\b",
            work,
        )
    )

    def take(pattern: str, mapper) -> None:
        nonlocal work
        for m in re.finditer(pattern, work):
            mapped = mapper(m)
            if mapped:
                votes.update(mapped)
        work = re.sub(pattern, " ", work)

    # set / family wording first
    # "S3", "S-3", "S 3", "set of 3", "3 pc set", "three piece"
    take(r"\bs[\s\-]?3\b|\bset\s+of\s+3\b|\b3\s*(?:pc|pcs|piece|pieces)\s+set\b|\bthree\s+piece",
         lambda m: {"20", "24", "28"})
    take(r"small[\s,&/+\-]*medium[\s,&/+\-]*large", lambda m: {"20", "24", "28"})
    take(r"small[\s,&/+\-]+medium", lambda m: {"20", "24"})
    take(r"medium[\s,&/+\-]+large", lambda m: {"24", "28"})
    # explicit numbers with or without unit; "20-24-28", "55/65", "44l/76l" ...
    take(r"\b(\d{2,3})\s*(?:l|ltr|ltrs|litre|litres|liter|liters)\b",
         lambda m: {_LITRE_TO_SIZE[m.group(1)]} if m.group(1) in _LITRE_TO_SIZE else None)
    take(r"\b(\d{2})\s*(?:cm|cms)\b",
         lambda m: {_CM_TO_SIZE[m.group(1)]} if m.group(1) in _CM_TO_SIZE else None)
    take(r"\b(20|24|28)\s*(?:inch|inches|in)\b|\b(20|24|28)\s*(?:\"|”|'')",
         lambda m: {m.group(1) or m.group(2)})
    # "20-24", "24/28", "20 & 24" (digits only, size numbers)
    take(r"\b(20|24|28)(?:\s*[-/&+,]\s*(20|24|28))+\b",
         lambda m: set(re.findall(r"20|24|28", m.group(0))))
    take(r"\(\s*([sml])\s*\)", lambda m: {"s": {"20"}, "m": {"24"}, "l": {"28"}}[m.group(1)])
    take(r"\bcabin\b", lambda m: {"20"})
    take(r"\bsmall\b", lambda m: {"20"})
    take(r"\bmedium\b", lambda m: {"24"})
    take(r"\blarge\b", lambda m: {"28"})
    if not votes:
        # last resort: a bare 20 / 24 / 28 as its own word
        take(r"\b(20|24|28)\b", lambda m: {m.group(1)})

    remaining = work
    if not votes:
        return None, "no size stated", remaining
    key = _SET_SIZES.get(frozenset(votes))
    if key is None:
        return None, f"unsupported size combination {sorted(votes)}", remaining
    if len(votes) > 1 and not found_set_word and not re.search(r"\d\s*[-/&+]\s*\d", text):
        return None, f"conflicting sizes {sorted(votes)} (no 'set' wording)", remaining
    return key, "", remaining


def _description_key(text: str) -> str:
    """Comparable form of a catalogue description: 'NM_Shibuya_Black_S-3' == 'nm shibuya black s3'."""
    work = re.sub(r"(?<![a-z0-9])s[\s\-]3(?![a-z0-9])", "s3", (text or "").lower().replace("_", " "))
    return re.sub(r"[^a-z0-9]", "", work)


def _query_tokens(text: str) -> list[str]:
    tokens: list[str] = []
    for raw in _tokenise(_camel_split(text)):
        raw = COLOUR_ALIASES.get(raw, raw)
        for tok in raw.split():
            if tok in NOISE_WORDS:
                continue
            if tok.isdigit() and len(tok) <= 2:
                continue
            tokens.append(tok)
    return tokens


# --------------------------------------------------------------------------
# Catalogue
# --------------------------------------------------------------------------


class SkuCatalog:
    def __init__(self, entries: list[CatalogEntry]) -> None:
        self.entries = entries
        self.by_sku = {e.sku.upper(): e for e in entries}
        # exact (punctuation-insensitive) description index: "NM_Shibuya_Black_S-3" -> entries
        self.by_description: dict[str, list[CatalogEntry]] = {}
        for entry in entries:
            self.by_description.setdefault(_description_key(entry.description), []).append(entry)

    # ---- loading ------------------------------------------------------------
    @classmethod
    def from_excel(cls, path: Path) -> "SkuCatalog":
        import openpyxl

        wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
        info: dict[str, dict[str, Any]] = {}
        inv_collection: dict[str, tuple[str | None, str | None]] = {}

        def rows(name: str):
            if name not in wb.sheetnames:
                return
            it = wb[name].iter_rows(values_only=True)
            header = next(it, None)
            if not header:
                return
            for row in it:
                yield dict(zip(header, row))

        for row in rows("VIN Dump"):
            sku = str(row.get("vinculum_sku") or "").strip()
            if not sku:
                continue
            info[sku] = {
                "description": str(row.get("name") or "").strip(),
                "mrp": row.get("mrp"),
                "active": row.get("isActive") is not False,
                "classification": row.get("classification"),
            }
        for row in rows("inventorymasterlist"):
            sku = str(row.get("vinculum_sku") or "").strip()
            if not sku:
                continue
            desc = str(row.get("vinculum_sku_description") or "").strip()
            slot = info.setdefault(
                sku, {"description": desc, "mrp": None, "active": True, "classification": None}
            )
            if not slot["description"]:
                slot["description"] = desc
            if row.get("Collection") and sku not in inv_collection:
                inv_collection[sku] = (row.get("Collection"), row.get("Colour"))
        wb.close()

        entries: list[CatalogEntry] = []
        for sku, slot in info.items():
            description = slot["description"]
            if not description:
                continue
            tokens, core, size, virtual = _entry_tokens(description)
            virtual = virtual or sku.upper().endswith("_V")
            collection, colour = inv_collection.get(sku, (None, None))
            mrp = slot["mrp"]
            entries.append(
                CatalogEntry(
                    sku=sku,
                    description=description,
                    size=size,
                    tokens=tokens,
                    core=core,
                    collection=collection,
                    colour=colour,
                    mrp=float(mrp) if isinstance(mrp, (int, float)) else None,
                    virtual=virtual,
                    active=slot["active"],
                    classification=slot["classification"],
                )
            )
        logger.info("SKU master list loaded: %s SKUs from %s", len(entries), path.name)
        return cls(entries)

    # ---- lookups -------------------------------------------------------------
    def get(self, sku: str | None) -> CatalogEntry | None:
        return self.by_sku.get((sku or "").strip().upper())

    def resolve(self, text: str | None) -> Resolution:
        """Map product wording (or an SKU code) to exactly one catalogue SKU."""
        text = (text or "").strip()
        if not text:
            return Resolution("not_found", reason="empty product text")
        # A bracketed remark ("... S4 ( Free with Stockholm S-3)") is not part of the product name.
        text = re.sub(r"\([^)]*\b(?:free|foc|gift|complimentary|bonus)\b[^)]*\)", " ", text, flags=re.IGNORECASE).strip()
        text = re.sub(r"\s+", " ", text)
        pair = _PAIR_WORDING.search(" " + text.lower().replace("_", " ") + " ")
        if pair and not re.search(r"(?<!\d)(?:20|24|28|44|55|65|75|76|108)(?!\d)", text):
            return self._resolve_pair(text, pair)

        # 1. a real SKU code anywhere in the text
        for token in re.findall(r"[A-Za-z0-9_\-]{6,}", text):
            entry = self.by_sku.get(token.upper())
            if entry is not None:
                return self._resolution("verified", entry, "SKU code found in master list")

        # 1b. the exact catalogue description (e.g. "NM_Shibuya_Black_S-3" in a PO sheet)
        exact = self.by_description.get(_description_key(text))
        if exact:
            exact = self._prefer(exact)
            if len({e.sku for e in exact}) == 1:
                return self._resolution("resolved", exact[0], "exact master-list description")
            return Resolution(
                "ambiguous",
                reason=f"{len({e.sku for e in exact})} SKUs share this exact description",
                candidates=self._cands(exact),
            )

        # 2. wording -> size + collection/colour tokens
        size, size_reason, remaining = detect_size(text)
        query = set(_query_tokens(remaining))
        if not query:
            return Resolution("not_found", reason="no product name/colour words to match")

        pool = [e for e in self.entries if query <= e.tokens]
        if not pool:
            return Resolution("not_found", reason=f"no master-list SKU matches {sorted(query)}")

        if size is not None:
            sized = [e for e in pool if e.size == size]
            if not sized:
                return Resolution(
                    "not_found",
                    size=size,
                    size_label=SIZE_LABELS.get(size),
                    reason=f"product matched but no SKU exists in size {size}",
                    candidates=self._cands(pool),
                )
            pool = sized
        pool = self._prefer(pool)

        best_extra = min(_unmatched(e, query) for e in pool)
        best = [e for e in pool if _unmatched(e, query) == best_extra]
        pool_skus = {e.sku for e in pool}
        if size is None:
            # Size unknown: only auto-pick when the product itself has a single SKU.
            if len({e.sku for e in best}) == 1 and len(pool_skus) == 1:
                return self._resolution("resolved", best[0], f"unique match ({size_reason})")
            return Resolution(
                "ambiguous",
                reason=f"{size_reason}; {len(pool_skus)} SKUs fit {sorted(query)}",
                candidates=self._cands(pool),
            )
        # Several SKUs share the size: the wording must match one of them completely,
        # otherwise ("Cairo 55cm Blue" vs Purple&Blue / NavyBlue&Yellow) it is a guess.
        if len(pool_skus) > 1 and best_extra > 0:
            return Resolution(
                "ambiguous",
                size=size,
                size_label=SIZE_LABELS.get(size),
                reason=f"{len(pool_skus)} SKUs partly match {sorted(query)}; colour/name incomplete",
                candidates=self._cands(pool),
            )
        if len({e.sku for e in best}) == 1:
            return self._resolution("resolved", best[0], f"size {size} ({SIZE_LABELS[size]})")
        return Resolution(
            "ambiguous",
            size=size,
            size_label=SIZE_LABELS.get(size),
            reason=f"{len({e.sku for e in best})} SKUs fit equally well",
            candidates=self._cands(best),
        )

    def _resolve_pair(self, text: str, pair: "re.Match[str]") -> Resolution:
        """"Oslo Black Gold S2" / "set of 2": the product's two-size set, when it has only one."""
        wording = (" " + text.lower().replace("_", " ") + " ").replace(pair.group(0), " ")
        query = set(_query_tokens(wording))
        if not query:
            return Resolution("not_found", reason="no product name/colour words to match")
        pool = [e for e in self.entries if query <= e.tokens and _TWO_SIZE_SET.search(e.description)]
        if not pool:
            return Resolution("not_found", reason=f"no two-size set matches {sorted(query)}")
        pool = self._prefer(pool)
        best_extra = min(_unmatched(e, query) for e in pool)
        best = [e for e in pool if _unmatched(e, query) == best_extra]
        if len({e.sku for e in best}) == 1:
            return self._resolution("resolved", best[0], "set of 2 (the product's only two-size set)")
        return Resolution(
            "ambiguous",
            reason=f"set of 2: {len({e.sku for e in best})} two-size sets fit {sorted(query)}",
            candidates=self._cands(best),
        )

    # ---- internals ------------------------------------------------------------
    @staticmethod
    def _prefer(pool: list[CatalogEntry]) -> list[CatalogEntry]:
        for predicate in (lambda e: not e.virtual, lambda e: e.active):
            narrowed = [e for e in pool if predicate(e)]
            if narrowed:
                pool = narrowed
        # NMHN80233CSML and NMHN80233CSML_REG carry the same description: they are the same
        # product listed twice, and the plain code is the one to use.
        upper = {e.sku.upper() for e in pool}
        if len(upper) > 1:
            base = [
                e for e in pool
                if not any(o != e.sku.upper() and e.sku.upper().startswith(o + "_") for o in upper)
            ]
            if base:
                pool = base
        return pool

    @staticmethod
    def _cands(entries: list[CatalogEntry], limit: int = 8) -> list[dict[str, str]]:
        seen: dict[str, dict[str, str]] = {}
        for e in entries:
            seen.setdefault(e.sku, {"sku": e.sku, "description": e.description})
        return list(seen.values())[:limit]

    @staticmethod
    def _resolution(status: str, entry: CatalogEntry, reason: str) -> Resolution:
        return Resolution(
            status,
            sku=entry.sku,
            description=entry.description,
            mrp=entry.mrp,
            size=entry.size,
            size_label=SIZE_LABELS.get(entry.size or ""),
            reason=reason,
        )


# --------------------------------------------------------------------------
# Shared instance + order integration
# --------------------------------------------------------------------------

_lock = threading.Lock()
_cache: dict[tuple[str, float], SkuCatalog | None] = {}


def get_catalog(path: Path | None = None) -> SkuCatalog | None:
    """Load (once) the master list. Returns None when the file is missing/unreadable."""
    path = Path(path or MASTERLIST_PATH)
    try:
        key = (str(path), path.stat().st_mtime)
    except OSError:
        logger.warning("SKU master list not found: %s (SKU mapping skipped)", path)
        return None
    with _lock:
        if key not in _cache:
            for attempt in (1, 2):
                try:
                    _cache[key] = SkuCatalog.from_excel(path)
                    break
                except Exception as exc:  # corrupt/locked workbook must not stop the run
                    logger.error("Could not read SKU master list %s (try %s): %s", path, attempt, exc)
                    if attempt == 1:
                        time.sleep(1.5)  # a sync/antivirus lock on the file is usually brief
                    else:
                        _cache[key] = None
        return _cache[key]


def apply_catalog(order: Any, catalog: SkuCatalog | None = None) -> list[dict[str, Any]]:
    """Verify every order line's SKU against the master list; map wording to codes.

    Mutates the order lines in place and stores the outcome per line in
    `order.reconciliation["sku_resolution"]` (the validator turns it into warnings /
    review flags). Returns that list.
    """
    catalog = catalog if catalog is not None else get_catalog()
    if catalog is None:
        return []
    log: list[dict[str, Any]] = []
    for gt in order.gt_orders:
        for line in gt.order_lines:
            original = (line.sku or "").strip()
            entry = catalog.get(original)
            if entry is not None:
                result = catalog._resolution("verified", entry, "SKU code found in master list")
            else:
                result = catalog.resolve(original)
                if not result.ok and line.sku_description:
                    second = catalog.resolve(line.sku_description)
                    if second.ok or result.status == "not_found":
                        result = second
                if not result.ok and not _looks_like_phrase(original):
                    result = Resolution(
                        "unknown_code",
                        reason="SKU code is not in the master list",
                        candidates=result.candidates,
                    )
            record = {
                "gt_number": gt.gt_number,
                "input": original,
                **result.as_dict(),
            }
            if result.status == "resolved" and result.sku:
                if not line.sku_description or line.sku_description == original:
                    line.sku_description = result.description
                if line.mrp is None and result.mrp:
                    line.mrp = result.mrp
                line.sku = result.sku
            elif result.status == "verified" and entry is not None:
                if not line.sku_description:
                    line.sku_description = entry.description
                if line.mrp is None and entry.mrp:
                    line.mrp = entry.mrp
            log.append(record)
    order.reconciliation["sku_resolution"] = log
    return log


def _looks_like_phrase(value: str) -> bool:
    """True for free text ("Nile 55cm Blk"), False for something code-shaped."""
    return " " in value or not re.match(r"^[A-Za-z]{2,6}\d{3,}[A-Za-z0-9_\-]*$", value)
