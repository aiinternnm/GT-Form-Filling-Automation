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
import math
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


# email / office wording that appears in subjects and file names, never in a customer's name
_OFFICE_WORDS = {
    "order", "orders", "test", "priority", "urgent", "top", "topmost", "po", "pos", "purchase",
    "dated", "date", "nov", "dec", "jan", "feb", "oct", "sep", "confirmed", "confirmation",
    "material", "bulk", "billed", "bill", "process", "attached", "attachment", "fwd", "fw", "re",
    "mail", "pending", "new", "old", "final", "revised", "copy", "sheet", "file", "pdf", "xlsx",
    "gt", "b2b", "sample", "format", "creation", "created", "request", "details", "nos", "pcs",
    "pieces", "please", "pls", "kindly", "regards", "thanks", "dear", "fyi", "imp", "important",
    "stock", "transfer", "update", "updated", "week", "month", "day", "today", "tomorrow",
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


_STAFF_ADDRESS = re.compile(r"([A-Za-z][A-Za-z0-9._\-]*)@nashermiles\.com", re.IGNORECASE)
# words that mark a party as a business, not a person who happens to be in the form
_BUSINESS_WORDS = _GENERIC | {
    "retail", "textiles", "textile", "bookstores", "bookstore", "technologies", "technology",
    "solutions", "industries", "exports", "export", "mart", "bazaar", "emporium", "center",
    "centre", "shop", "shoppe", "plaza", "palace", "legend", "global", "group",
}


def staff_names(text: str | None) -> set[str]:
    """Nasher Miles employees found in the text, to keep them from being taken as customers.

    The form also lists people as parties (a salesman can be a customer), and the email
    sender / the person who signs it is often one of them. Two kinds of entries come back:
    full names written next to an @nashermiles.com address ("amit rane"), and single words
    taken from the address itself ("ramakanth" from `<ramakanth@nashermiles.com>`, which
    carries no name at all). `find_party_in_text` skips a party that is a person's name
    containing such a word.
    """
    found = set()
    for match in _STAFF.finditer(text or ""):
        words = _words(match.group(1))
        if len(words) >= 2:
            found.add(" ".join(words))
    for match in _STAFF_ADDRESS.finditer(text or ""):
        for token in re.split(r"[._\-]+", match.group(1).lower()):
            if len(token) >= 4 and token.isalpha() and token not in _FILLER:
                found.add(token)  # a single word marks an address part, see above
    return found


def _is_staff_party(words: list[str], exclude: set[str] | None) -> bool:
    """The party is an employee: its full name is listed, or it is a person-like name
    (at most 3 words, none of them a business word) containing a word of a staff address."""
    if not exclude:
        return False
    if " ".join(words) in exclude:
        return True
    if len(words) > 3 or any(w in _BUSINESS_WORDS for w in words):
        return False
    return any(w in exclude for w in words)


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
        if _is_staff_party(words, exclude):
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


def find_party_partial(
    text: str | None,
    names: dict[str, str] | None = None,
    exclude: set[str] | None = None,
    *,
    min_coverage: float = 0.0,
) -> str | None:
    """The one party that the *distinctive* words of `text` point to, else None.

    `find_party_in_text` needs every word of a party in the text; a customer's shorthand
    ("Saravana T Nagar", "Saravana Padi") never has them all, because the form's name is
    "THE LEGEND NEW SARAVANA STORES (T Nagar)". Here each word of a party is weighted by how
    rare it is across the whole party list (idf), and a party wins only when

    * it matched at least one non-generic word of 4+ letters,
    * its score is high (it matched something rare, not just "new" / "stores"),
    * it beats every other party clearly (so "Saravana" alone, which fits three stores
      equally, gives nothing), and
    * with `min_coverage` > 0, that share of the text's own meaningful words is found in it
      (used for customer names, where extra words mean a different customer).
    """
    names = names if names is not None else known_names()
    # office wording and employees' address words never identify a customer
    tokens = {
        t
        for t in re.findall(r"[a-z0-9]+", (text or "").lower())
        if t not in _OFFICE_WORDS and not (exclude and t in exclude)
    }
    if not names or not tokens:
        return None
    entries = [(shown, target, _words(shown)) for shown, target in names.items()]
    entries = [entry for entry in entries if entry[2]]
    document_frequency: dict[str, int] = {}
    for _shown, _target, words in entries:
        for word in set(words):
            document_frequency[word] = document_frequency.get(word, 0) + 1
    total = len(entries)
    own_words = [t for t in tokens if t not in _FILLER and t not in _GENERIC and len(t) >= 2]
    def weight(word: str) -> float:
        return math.log(total / document_frequency[word])

    scored: dict[str, tuple[float, set[str]]] = {}
    for _shown, target, words in entries:
        if _is_staff_party(words, exclude):
            continue
        matched = {w for w in set(words) if w in tokens}
        specific = {w for w in set(words) if w not in _BUSINESS_WORDS and w not in _OFFICE_WORDS and len(w) >= 3 and not w.isdigit()}
        # a party named by two specific words (PVS EXPRESS) needs both found; one word of it
        # ("express" in "Express Avenue") is not enough
        if len(matched & specific) < min(2, len(specific)) or not matched & specific:
            continue
        if min_coverage and own_words:
            covered = sum(1 for t in own_words if t in set(words))
            if covered / len(own_words) < min_coverage:
                continue
        score = sum(weight(w) for w in matched)
        if score > scored.get(target, (0.0, set()))[0]:
            scored[target] = (score, matched)
    if not scored:
        return None
    ranked = sorted(scored.items(), key=lambda item: item[1][0], reverse=True)
    best_target, (best_score, best_words) = ranked[0]
    # thresholds scale with the list size (the same as 5.0 / 1.5 / 4.5 for 1,160 parties)
    scale = math.log(max(total, 2))
    if best_score < 0.7 * scale:
        return None
    for other, (other_score, other_words) in ranked[1:]:
        if best_score - other_score < 0.21 * scale:
            return None  # two parties fit about equally well ("Saravana" alone)
        if any(weight(w) >= 0.63 * scale and w not in best_words for w in other_words):
            return None  # the text also names something specific to another party
    return best_target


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
    table = {party: party for party in parties}
    found = find_party_in_text(name, table) or find_party_partial(name, table, min_coverage=0.66)
    return found if found and found != name else None

