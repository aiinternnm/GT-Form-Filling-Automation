"""Known customers (parties of the GT form), so Python can recognise them in email text.

The GT form holds ~1,160 party names, but only the live form can tell us. Every time the
form filler reads that list it is cached in `config/party_list.json` (or refresh it with
`python fill_form.py --refresh-parties`). The Python extractor then uses the cache offline:
the customer of an order that has none (a PO sheet, a one-line email) is recognised from the
email subject/body when exactly one known party clearly matches. Aliases from
`config/party_aliases.json` count as known names too.

A customer is only ever taken from a clear, unique match; otherwise the order simply has no
customer yet (and is left to Gemini / manual review). Nothing is guessed.
"""

from __future__ import annotations

import difflib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

from config.settings import BASE_DIR
from processing.logging_setup import get_logger

logger = get_logger()

PARTY_LIST_PATH = Path(os.getenv("GT_PARTY_LIST", BASE_DIR / "config" / "party_list.json"))

_FILLER = {
    "pvt", "private", "ltd", "limited", "llp", "inc", "co", "company", "corp", "the", "and",
    "of", "m", "s", "ms", "mr", "for", "to", "in", "at",
}
# words too common in emails to identify a customer on their own
_GENERIC = {
    "bag", "bags", "house", "store", "stores", "mall", "world", "traders", "trading",
    "enterprises", "enterprise", "sales", "marketing", "agencies", "agency", "retail",
    "luggage", "travel", "travels", "gift", "gifts", "mumbai", "delhi", "bangalore",
    "chennai", "pune", "kolkata", "hyderabad", "india", "nasher", "miles",
}


def save_party_list(names: list[str], path: Path | None = None) -> Path | None:
    """Cache the form's party names (atomic write). Never raises: a cache is optional."""
    path = Path(path or PARTY_LIST_PATH)
    unique = sorted({n.strip() for n in names if isinstance(n, str) and n.strip()}, key=str.lower)
    if not unique:
        return None
    payload = {
        "saved_at": datetime.now(tz=timezone.utc).isoformat(),
        "count": len(unique),
        "parties": unique,
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        os.replace(temporary, path)
        return path
    except OSError as exc:
        logger.warning("Could not cache the party list to %s: %s", path, exc)
        return None


def load_party_list(path: Path | None = None) -> list[str]:
    path = Path(path or PARTY_LIST_PATH)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    names = data.get("parties") if isinstance(data, dict) else data
    return [n for n in (names or []) if isinstance(n, str) and n.strip()]


def known_names(path: Path | None = None) -> dict[str, str]:
    """Name as it may appear in an email -> exact party name in the form."""
    names = {n: n for n in load_party_list(path)}
    try:
        from automation.form_filler import load_party_aliases

        for key, target in load_party_aliases().items():
            names.setdefault(key, target)
    except Exception:  # aliases are a bonus
        pass
    return names


def _words(name: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9]+", (name or "").lower()) if w not in _FILLER]


_STAFF = re.compile(
    r"([A-Z][A-Za-z.'\-]+(?:\s+[A-Z][A-Za-z.'\-]+){1,3})\s*[<(\[]?\s*[\w.+\-]+@nashermiles\.com",
)


def staff_names(text: str | None) -> set[str]:
    """Nasher Miles employees named next to their @nashermiles.com address in the text.

    The form also lists people as parties (a salesman can be a customer), and the email
    sender / the person who signs it is often one of them: such a name must never be
    taken for the customer.
    """
    found = set()
    for match in _STAFF.finditer(text or ""):
        words = _words(match.group(1))
        if len(words) >= 2:
            found.add(" ".join(words))
    return found


def find_party_in_text(
    text: str | None,
    names: dict[str, str] | None = None,
    exclude: set[str] | None = None,
) -> str | None:
    """The one known party named in `text`, or None when none / several fit.

    A party matches when all its significant words appear in the text (a word of 6+
    letters may differ by a typo: 'Luggagge' ~ 'Luggage'). The party with the most
    words wins; a party made only of common words ('Bag House', 'World', 'Mumbai') is
    never matched from text.
    """
    names = names if names is not None else known_names()
    if not names or not (text or "").strip():
        return None
    tokens = set(re.findall(r"[a-z0-9]+", text.lower()))
    long_tokens = [t for t in tokens if len(t) >= 6]
    matches: list[tuple[int, str]] = []
    for shown, target in names.items():
        words = _words(shown)
        if not words:
            continue
        if exclude and " ".join(words) in exclude:
            continue  # an employee, not a customer
        if all(w in _GENERIC or len(w) < 4 for w in words):
            continue  # "Bag House" / "World": common words, not a customer
        if not any(w in tokens for w in words):
            continue  # cheap pre-filter: at least one word must appear exactly
        if all(w in tokens or _close(w, long_tokens) for w in words):
            matches.append((len(words), target))
    if not matches:
        return None
    best = max(count for count, _ in matches)
    winners = {target for count, target in matches if count == best}
    return winners.pop() if len(winners) == 1 else None


def _close(word: str, candidates: list[str]) -> bool:
    return len(word) >= 6 and bool(difflib.get_close_matches(word, candidates, n=1, cutoff=0.86))


def snap_to_form_party(name: str | None, path: Path | None = None) -> str | None:
    """The exact form party for a customer name written another way, else None.

    Gemini writes "Rajendra Luggagge World Bangalore" for the form's "Rajendra Luggage World",
    and the wording changes between runs. When exactly one party of the cached list fits
    (same rules as `find_party_in_text`) its exact name is returned. Nothing is returned
    when the name already is a party, is an alias key (the alias decides), or fits none /
    several parties.
    """
    name = (name or "").strip()
    parties = load_party_list(path)
    if not name or not parties:
        return None
    if name.lower() in {party.lower() for party in parties}:
        return None  # already exact
    try:
        from automation.form_filler import _alias_key, load_party_aliases

        if _alias_key(name) in load_party_aliases():
            return None
    except Exception:  # aliases are optional here
        pass
    found = find_party_in_text(name, {party: party for party in parties})
    return found if found and found != name else None

