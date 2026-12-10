"""Fill the GT Sales Order Form (Google Apps Script web app) from an order JSON.

Uses DrissionPage to drive Chrome with a dedicated profile. On the first run
the form may redirect to Google sign-in: log in once in the opened window and
the session is saved in the profile for later runs.

Flow per order JSON:
  * Party Name: the order's customer is searched in the form's party list and the
    matching party is picked (GT_PARTY_MODE=test keeps the old "Test Party Name"
    placeholder for safe testing). No GT number is needed: the form creates it.
  * One "Shipping Address" section per GT / order group (extra ones via
    "Add Another Shipping Address").
  * One SKU card per order line (extra ones via "Add SKU Manually"):
    SKU code (autocomplete pick), Qty, and Distributor Discount % when it
    differs from the one the form shows.
  * Click "Submit Order (Preview)".
"""

from __future__ import annotations

import difflib
import json
import os
import re
import time
from datetime import date
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from config.settings import BASE_DIR
from processing.logging_setup import get_logger

logger = get_logger()

_DEFAULT_FORM_URL = (
    "https://script.google.com/a/macros/nashermiles.com/s/"
    "AKfycbxApcMnmEVofQcpPltGi7lnjXalhd_bm8MjJ_FAycD-xM8OdQhVrodcXWX88tZMAh-r5g/exec"
)
FORM_URL = os.getenv("GT_FORM_URL", _DEFAULT_FORM_URL)  # override via env var if the link changes
PROFILE_DIR = Path(os.getenv("GT_BROWSER_PROFILE", BASE_DIR / "output" / "browser_profile"))
BROWSER_PORT = int(os.getenv("GT_BROWSER_PORT", "9333"))
DEBUG_DIR = BASE_DIR / "output" / "form_fill" / "debug"

# "match" (default): pick the form party that matches the order's customer.
# "test": always pick the "Test Party Name" placeholder (safe for trial runs).
PARTY_MODE = os.getenv("GT_PARTY_MODE", "match").strip().lower()
PARTY_MIN_SCORE = 0.6  # minimum name similarity to accept a party
PARTY_ALIASES_PATH = Path(
    os.getenv("GT_PARTY_ALIASES", BASE_DIR / "config" / "party_aliases.json")
)
PARTY_SEARCH_TEXT = "test"
PARTY_OPTION_PREFERENCE = "Test Party Name"  # one of: 1st order test / ATest Party Name 2 /
#                                              CTest Party Name 3 / Test Party Name
LOGIN_WAIT_SECONDS = 900

PARTY_INPUT = 'x://input[contains(@placeholder,"Search Party Name")]'


class FormFillError(RuntimeError):
    pass


@dataclass
class FillResult:
    json_file: str
    submitted: bool  # "Submit Order (Preview)" was clicked
    skus_filled: int
    error: str | None = None
    preview_open: bool = False  # the preview window is showing, waiting for Confirm/Cancel
    tab_number: int | None = None  # 1-based position of the order in this batch
    category: str | None = None  # failure folder when the cause is known (e.g. missing_information)
    # things the human must check in the preview (e.g. an address the form supplied)
    notes: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------
# Browser / frame handling
# --------------------------------------------------------------------------

_BLANK_URLS = ("", "about:blank", "chrome://newtab/", "chrome://new-tab-page/")


def _open_browser():
    from DrissionPage import Chromium, ChromiumOptions

    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    options = ChromiumOptions().set_local_port(BROWSER_PORT)
    options.set_user_data_path(str(PROFILE_DIR))
    return Chromium(options)


def _acquire_tab(browser):
    """Return a tab to fill one order in, without touching tabs that are in use.

    Chrome from an earlier run may still be open with previews waiting for approval.
    Re-using one of those tabs would navigate away from the preview and lose it, so a
    tab is only re-used when it is the browser's single, blank start tab.
    """
    try:
        if len(browser.tab_ids) == 1:
            tab = browser.latest_tab
            if (tab.url or "").strip().lower() in _BLANK_URLS:
                return tab
    except Exception:
        pass
    return browser.new_tab()


def _has_form(ctx) -> bool:
    try:
        return bool(ctx.ele(PARTY_INPUT, timeout=0.3))
    except Exception:
        return False


def _find_form_context(root, depth: int = 0):
    """Return the page/frame that contains the form (Apps Script nests iframes)."""
    if depth == 0:
        # Standard Apps Script layout: #sandboxFrame > #userHtmlFrame
        try:
            inner = root.get_frame("#sandboxFrame", timeout=5).get_frame("#userHtmlFrame", timeout=5)
            if inner and inner.ele(PARTY_INPUT, timeout=1):
                return inner
        except Exception:
            pass
    if _has_form(root):
        return root
    if depth >= 4:
        return None
    try:
        frames = root.eles("t:iframe", timeout=0.3)
    except Exception:
        return None
    for fr in frames:
        try:
            frame = root.get_frame(fr)
        except Exception:
            continue
        found = _find_form_context(frame, depth + 1)
        if found is not None:
            return found
    return None


def _home_frame(tab):
    try:
        return tab.get_frame("#sandboxFrame", timeout=3).get_frame("#userHtmlFrame", timeout=3)
    except Exception:
        return None


def _open_gt_form_from_home(tab) -> bool:
    """The web app lands on a Home page; click the 'General Trade (GT)' card."""
    frame = _home_frame(tab)
    if frame is None:
        return False
    try:
        card = frame.ele("x://*[normalize-space(text())='General Trade (GT)']", timeout=1)
        if card:
            card.click()
            return True
    except Exception:
        pass
    return False


def _capture_dialogs(ctx) -> None:
    """Replace alert/confirm in the form so validation popups never block automation."""
    ctx.run_js(
        "window.__alerts = window.__alerts || [];"
        "window.alert = m => { window.__alerts.push(String(m)); };"
        # "Replace this Delivery Address with the Vinculum ship-to address...?" -> Cancel:
        # keep the address taken from the order email. Any other confirm is answered OK.
        "window.confirm = m => { window.__alerts.push('confirm: ' + String(m));"
        " return !/Replace this Delivery Address/i.test(String(m)); };"
    )


def _read_dialogs(ctx) -> list[str]:
    try:
        return list(ctx.run_js("return window.__alerts || [];") or [])
    except Exception:
        return []


def _wait_for_form(tab):
    try:
        tab.set.auto_handle_alert(accept=True)  # "Leave site?" / confirm dialogs would freeze the tab
    except Exception:
        pass
    tab.get(FORM_URL)
    deadline = time.time() + LOGIN_WAIT_SECONDS
    announced = False
    while time.time() < deadline:
        ctx = _find_form_context(tab)
        if ctx is not None:
            return ctx
        if _open_gt_form_from_home(tab):
            time.sleep(2)
            continue
        if not announced and "accounts.google.com" in (tab.url or ""):
            print(">>> Please sign in to Google in the opened Chrome window. Waiting...")
            announced = True
        time.sleep(1.5)
    raise FormFillError(
        "GT Sales Order Form did not appear (not logged in, or the page layout changed)."
    )


def _dump_debug(ctx, name: str) -> None:
    try:
        DEBUG_DIR.mkdir(parents=True, exist_ok=True)
        (DEBUG_DIR / f"{name}.html").write_text(ctx.html, encoding="utf-8")
    except Exception:  # best effort
        pass


# --------------------------------------------------------------------------
# Field helpers (selectors come from the real GT Sales Order Form markup)
# --------------------------------------------------------------------------


def _wait_for(fn, timeout: float = 6.0, interval: float = 0.25):
    end = time.time() + timeout
    while time.time() < end:
        value = fn()
        if value:
            return value
        time.sleep(interval)
    return None


def _pick_from(container, css: str, wanted: str, timeout: float = 6.0):
    """Click the visible suggestion in `container` matching `wanted` (exact, else contains)."""
    wanted_l = wanted.strip().lower()

    def find():
        items = [i for i in container.eles(css, timeout=0.2) if (i.text or "").strip()]
        for item in items:
            if item.text.strip().lower() == wanted_l:
                return item
        for item in items:
            if wanted_l in item.text.strip().lower():
                return item
        return None

    return _wait_for(find, timeout)


def _pick_sku(container, css: str, sku: str, nth: int = 0, timeout: float = 6.0):
    """Click the suggestion for exactly this SKU code.

    "NMH2409346HS" is also the start of the set "NMH2409346HSM": a plain 'contains' match took
    the set, and the form never accepted the single bag. Candidates are ranked: the item that
    is exactly the code, then items whose first word is the code, then items that start with
    it followed by a non-letter, and only last any item that contains it. `nth` takes the next
    candidate when the form did not accept the first pick.
    """
    wanted = sku.strip().lower()

    def ranked():
        items = [i for i in container.eles(css, timeout=0.2) if (i.text or "").strip()]
        exact, regular, first_word, prefixed, contains = [], [], [], [], []
        for item in items:
            text = item.text.strip().lower()
            words = re.split(r"[\s|,;()\[\]]+", text)
            if text == wanted:
                exact.append(item)
            elif wanted + "_reg" in words:
                regular.append(item)
            elif wanted in words:  # "<name> - <code>" or "<code> - <name>": the code is a word of its own
                first_word.append(item)
            elif re.match(re.escape(wanted) + r"(?![a-z0-9_])", text):
                prefixed.append(item)
            elif wanted in text:
                contains.append(item)
        return exact + first_word + regular + prefixed + contains

    def find():
        found = ranked()
        if not found:
            return None
        return found[min(nth, len(found) - 1)]

    return _wait_for(find, timeout)


_PARTY_FILLER_WORDS = {
    "pvt", "private", "ltd", "limited", "llp", "inc", "co", "company", "corp", "the", "and",
    "of", "m", "s", "ms", "mr",
}


def _party_words(name: str) -> list[str]:
    words = re.findall(r"[a-z0-9]+", (name or "").lower())
    return [w for w in words if w not in _PARTY_FILLER_WORDS]


def party_match_score(customer: str, candidate: str) -> float:
    """0..1 similarity between the order's customer and a party name from the form."""
    words_a, words_b = _party_words(customer), _party_words(candidate)
    a, b = set(words_a), set(words_b)
    if not a or not b:
        return 0.0
    common = len(a & b)
    score = 0.0
    if common:
        recall, precision = common / len(a), common / len(b)
        score = 2 * recall * precision / (recall + precision)
    # word order kept, spaces dropped: "Kemps Corner" ~ "Kempscorner"
    ratio = difflib.SequenceMatcher(None, "".join(words_a), "".join(words_b)).ratio()
    return max(score, ratio if ratio >= 0.85 else 0.0)  # tolerates "Kemps Corner"/"Kempscorner"


def best_party(customer: str, candidates: list[str]) -> tuple[str | None, list[tuple[float, str]]]:
    """Pick the one party that clearly matches `customer`, else None (never guess).

    Returns (name or None, all candidates ranked best first). A match must reach
    PARTY_MIN_SCORE and beat the runner-up by a clear margin.
    """
    ranked = sorted(
        ((party_match_score(customer, name), name) for name in dict.fromkeys(candidates)),
        key=lambda item: (-item[0], item[1]),
    )
    if not ranked or ranked[0][0] < PARTY_MIN_SCORE:
        return None, ranked
    if len(ranked) > 1 and ranked[0][0] - ranked[1][0] < 0.05:
        return None, ranked
    return ranked[0][1], ranked


def _party_queries(customer: str) -> list[str]:
    """Search texts to try in the party box: full name, then shorter forms."""
    clean = re.sub(r"\(.*?\)", " ", customer or "")
    clean = re.sub(r"\s+", " ", clean).strip()
    words = [w for w in re.findall(r"[A-Za-z0-9]+", clean) if w.lower() not in _PARTY_FILLER_WORDS]
    queries = [clean, " ".join(words[:2]), words[0] if words else ""]
    return [q for i, q in enumerate(queries) if q and q not in queries[:i]]


def _party_options(dropdown) -> list[tuple[str, Any]]:
    items = [i for i in dropdown.eles("css:.party-search-item", timeout=0.2)]
    return [((i.text or "").strip(), i) for i in items if (i.text or "").strip()]


def _alias_key(name: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", (name or "").lower()))


def load_party_aliases(path: Path | None = None) -> dict[str, str]:
    """Customer name as written in orders/emails -> exact party name in the form.

    Read from config/party_aliases.json (GT_PARTY_ALIASES overrides the path); keys that
    start with an underscore are comments. A missing or broken file means no aliases.
    """
    path = Path(path or PARTY_ALIASES_PATH)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        logger.warning("Could not read party aliases %s: %s", path, exc)
        return {}
    return {
        _alias_key(str(key)): str(value).strip()
        for key, value in raw.items()
        if not str(key).startswith("_") and str(value).strip()
    }


def _form_party_names(ctx) -> list[str]:
    """Every party name the form knows (window.allParties); [] if it cannot be read."""
    try:
        raw = ctx.run_js(
            "return JSON.stringify((window.allParties||[]).map(function(p){"
            "return typeof p==='string'?p:((p&&(p.name||p.partyName||p.PartyName))||'');}));"
        )
        names = json.loads(raw) if isinstance(raw, str) else []
    except Exception:
        return []
    cleaned = [n.strip() for n in names if isinstance(n, str) and n.strip()]
    if cleaned:
        try:  # keep an offline copy so the Python extractor can recognise customers
            from processing.parties import save_party_list

            save_party_list(cleaned)
        except Exception as exc:  # the cache is optional
            logger.warning("Could not cache the party list: %s", exc)
    return cleaned


def refresh_party_list() -> int:
    """Open the form once and cache its party names; returns how many were read."""
    browser = _open_browser()
    tab = _acquire_tab(browser)
    ctx = _wait_for_form(tab)

    def ready():
        try:
            return ctx.run_js("return (window.allParties||[]).length>0")
        except Exception:
            return False

    if not _wait_for(ready, timeout=60, interval=1):
        raise FormFillError("The form's party list did not finish loading.")
    return len(_form_party_names(ctx))


def _select_party_from_list(ctx, box, dropdown, customer: str, names: list[str]) -> str:
    """Choose the party from the form's full list, then pick it in the dropdown."""
    target = load_party_aliases().get(_alias_key(customer))
    if target:
        chosen = next((n for n in names if n.lower() == target.lower()), None)
        if chosen is None:
            raise FormFillError(
                f"config/party_aliases.json maps '{customer}' to '{target}', "
                "but the form has no party with that name."
            )
    else:
        chosen, ranked = best_party(customer, names)
        if chosen is None:
            # "Saravana T Nagar" is not similar to "THE LEGEND NEW SARAVANA STORES (T Nagar)" as
            # a whole, but its distinctive words point to exactly one party
            from processing.parties import find_party_partial

            chosen = find_party_partial(customer, {n: n for n in names}, min_coverage=0.66)
        if chosen is None:
            closest = ", ".join(f"{n} ({s:.2f})" for s, n in ranked[:5] if s > 0)
            raise FormFillError(
                f"No party in the form clearly matches '{customer}' (checked {len(names)} parties)."
                + (f" Closest: {closest}." if closest else " Nothing similar exists.")
                + " Add the party to the form, map the name in config/party_aliases.json, "
                "or set GT_PARTY_MODE=test to use the test party."
            )
    box.click()
    box.input(chosen, clear=True)
    option = _pick_from(dropdown, "css:.party-search-item", chosen, timeout=6)
    if option is None:
        raise FormFillError(f"Party '{chosen}' did not appear in the form's suggestions.")
    picked = option.text.strip()
    option.click()
    time.sleep(0.8)
    return picked


def _select_party_by_name(ctx, box, dropdown, customer: str) -> str:
    names = _form_party_names(ctx)
    if names:
        return _select_party_from_list(ctx, box, dropdown, customer, names)
    return _select_party_by_search(ctx, box, dropdown, customer)  # list unreadable: type and look


def _select_party_by_search(ctx, box, dropdown, customer: str) -> str:
    seen: dict[str, float] = {}
    for query in _party_queries(customer):
        box.click()
        box.input(query, clear=True)
        options = _wait_for(lambda: _party_options(dropdown), 3) or []
        by_name = {name: element for name, element in options}
        name, ranked = best_party(customer, list(by_name))
        for score, candidate in ranked:
            seen[candidate] = max(seen.get(candidate, 0.0), score)
        if name is not None:
            by_name[name].click()
            time.sleep(0.8)
            return name
    closest = ", ".join(
        f"{n} ({s:.2f})" for n, s in sorted(seen.items(), key=lambda kv: -kv[1])[:5]
    )
    raise FormFillError(
        f"No party in the form clearly matches '{customer}'."
        + (f" Closest: {closest}." if closest else " The party search showed no suggestions.")
        + " Add/rename the party, or set GT_PARTY_MODE=test to use the test party."
    )


def _select_party(ctx, customer: str = "") -> str:
    # The party / SKU lists are loaded asynchronously by the page; wait for them.
    def lists_ready():
        try:
            return ctx.run_js(
                "return (window.allParties||[]).length>0 && (window.allSkuObjects||[]).length>0"
            )
        except Exception:
            return False

    if not _wait_for(lists_ready, timeout=60, interval=1):
        raise FormFillError("Party/SKU lists did not finish loading on the form.")

    box = ctx.ele(PARTY_INPUT, timeout=10)
    if PARTY_MODE != "test" and (customer or "").strip():
        return _select_party_by_name(ctx, box, ctx.ele("#partyDropdown", timeout=3), customer)
    return _select_test_party(ctx, box)


def _select_test_party(ctx, box) -> str:
    dropdown = ctx.ele("#partyDropdown", timeout=3)
    opt = None
    for _ in range(3):
        box.click()
        box.input(PARTY_SEARCH_TEXT, clear=True)
        opt = _pick_from(dropdown, "css:.party-search-item", PARTY_OPTION_PREFERENCE, timeout=5)
        if opt is None:
            opt = _wait_for(
                lambda: next(iter(dropdown.eles("css:.party-search-item", timeout=0.2)), None), 1
            )
        if opt is not None:
            break
    if opt is None:
        raise FormFillError("No party suggestions appeared after typing 'test'.")
    chosen = opt.text.strip()
    opt.click()
    time.sleep(0.8)
    return chosen


def _blocks(ctx):
    return ctx.eles("css:.shipment-block", timeout=1)


def _ensure_shipping_blocks(ctx, needed: int) -> None:
    while len(_blocks(ctx)) < needed:
        before = len(_blocks(ctx))
        btn = ctx.ele("#addShipmentBtn", timeout=3)
        if not btn:
            raise FormFillError("'Add Another Shipping Address' button not found.")
        btn.click()
        if not _wait_for(lambda: len(_blocks(ctx)) > before, 4):
            raise FormFillError("Clicking 'Add Another Shipping Address' added nothing.")


def _ensure_sku_card(ctx, block_index: int, card_index: int):
    """Return SKU card `card_index` of shipment block `block_index`, adding it if needed."""
    block = _blocks(ctx)[block_index]
    while len(block.eles("css:.sku-container", timeout=0.5)) <= card_index:
        before = len(block.eles("css:.sku-container", timeout=0.5))
        btn = block.ele('css:[data-action="add-sku"]', timeout=3)
        if not btn:
            raise FormFillError("'Add SKU Manually' button not found.")
        btn.click()
        if not _wait_for(lambda: len(block.eles("css:.sku-container", timeout=0.3)) > before, 4):
            raise FormFillError("Clicking 'Add SKU Manually' added nothing.")
    return block.eles("css:.sku-container", timeout=0.5)[card_index]


def _num_text(value: Any) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value or "")
    return str(int(number)) if number == int(number) else str(number)


ABOVE_CSP = "PRICE ABOVE CSP:"
NO_CSP = "NO CSP IN FORM:"
FREE_ITEM = "FREE / TOKEN-PRICE ITEM:"
UNUSUAL_DISCOUNT = "UNUSUAL DISCOUNT:"

HIGH_DISCOUNT_PERCENT = 60.0  # a discount above this is flagged: it is rarely what a distributor gets
FREE_DISCOUNT_PERCENT = 99.0  # a price this far below the CSP is a free / token-price item (e.g. Rs 1)


_SET_INPUT_JS = (
    "this.removeAttribute('readonly');"
    "this.value = arguments[0];"
    "this.dispatchEvent(new Event('input', {bubbles: true}));"
    "this.dispatchEvent(new Event('change', {bubbles: true}));"
)


def _enter(box, text: str) -> None:
    """Put `text` into a pencil-protected input and make sure the form took it.

    First the way a person does it (the box's own pencil, then typing). When the value read back
    is not what was typed (the pencil was in the other state, or the form re-locked the box), the
    value is set directly and the `input` event the form listens for is fired.
    """
    _unlock(box)
    box.click()
    box.input(text, clear=True)
    time.sleep(0.15)
    if str(box.value or "").strip() != text:
        try:
            box.run_js(_SET_INPUT_JS, text)
        except Exception:
            logger.warning("Could not set %s directly", text)


def _set_csp(card, value: float) -> None:
    csp = card.ele('css:input[name="skuCsp"]', timeout=1)
    if csp:
        _enter(csp, _num_text(value))


def _settled_csp(card) -> float:
    """The CSP the form shows for the picked SKU, once the form has loaded it.

    The CSP box is filled a moment after the SKU is chosen (it is 0 / blank before). Reading it
    too early made the discount calculation skip the line, and the form then applied its own
    default discount without a word. Waits (about 4 s) until the value is above 0 and unchanged.
    """
    box = card.ele('css:input[name="skuCsp"]', timeout=1)
    if not box:
        return 0.0
    previous = None
    for _ in range(16):
        value = _float_or_none(box.value) or 0.0
        if value > 0 and value == previous:
            return value
        previous = value if value > 0 else None
        time.sleep(0.25)
    return _float_or_none(box.value) or 0.0


def _unlock(box) -> None:
    """Make a pencil-protected input editable: click the pencil that sits NEXT TO this input.

    A SKU card has three of them (CSP, discount, total value), each in its own
    `.editable-wrapper`; the first pencil of the card belongs to the CSP, so clicking "the card's
    pencil" left the discount locked and every typed discount was silently dropped.
    """
    if box.attr("readonly") is None:
        return
    wrapper = box.parent("css:.editable-wrapper", timeout=0.5)
    pencil = wrapper.ele("css:.editable-btn", timeout=0.5) if wrapper else None
    if pencil:
        pencil.click()
        time.sleep(0.2)


def _set_discount(card, discount: float) -> None:
    disc = card.ele('css:input[name="skuDiscount"]', timeout=1)
    if not disc:
        return
    shown = (disc.value or "").strip()
    if shown != _num_text(discount):
        _enter(disc, _num_text(discount))


def _is_free_line(line: dict[str, Any]) -> bool:
    """The order states a price of exactly 0 (free of cost): an unknown price is None, not 0."""
    return line.get("Unit_Price") is not None and _float_or_none(line.get("Unit_Price")) == 0.0


def _retry_discount(card, line: dict[str, Any]) -> bool:
    """The price did not match: compute the discount again from the CSP the form shows now."""
    unit_price = line.get("Unit_Price")
    if _is_free_line(line):
        _set_discount(card, 100)
        return True
    csp = _settled_csp(card)
    if not unit_price:
        return False
    if csp <= 0:  # the form has no CSP for this SKU: the order's price becomes the CSP
        _set_csp(card, float(unit_price))
        _set_discount(card, 0)
        return True
    needed = round((1 - float(unit_price) / csp) * 100, 3)
    if not -100 <= needed <= 100:
        return False
    _set_discount(card, needed)
    return True


def _is_flat_price(card) -> bool:
    """The form shows "Flat price (no sku_csp rate set) - no distributor discount" on such a card:
    its discount box is locked and ignored, so the CSP is the only way to set the price."""
    try:
        text = card.run_js("return this.innerText") or ""
    except Exception:
        return False
    return "flat price" in str(text).lower()


def _price_via_csp(card, line: dict[str, Any]) -> bool:
    """Type the order's unit price into the CSP box (no discount): for a SKU the form has no
    discountable list price for (flat price / no CSP)."""
    unit_price = line.get("Unit_Price")
    if not unit_price:
        return False
    _set_csp(card, float(unit_price))
    _set_discount(card, 0)
    return True


def _repair_price(card, line: dict[str, Any], csp_typed: list[str]) -> str | None:
    """None when the form shows the order's price for this line (after repairing it if needed),
    else why it does not. Ladder: discount (unless the card is flat-price), then the CSP box."""
    problem = _price_problem(card, line)
    if not problem:
        return None
    flat = _is_flat_price(card)
    if not flat and _retry_discount(card, line):
        problem = _price_problem(card, line)
        if not problem:
            return None
    if _price_via_csp(card, line):
        csp_typed.append(
            f"{line.get('SKU')}: {'flat-price SKU' if flat else 'no usable discount'}, the order's "
            f"price {_num_text(line.get('Unit_Price'))} was typed into the CSP box"
        )
        problem = _price_problem(card, line)
        if not problem:
            return None
        csp_typed.pop()
    return problem


def _final_price_pass(ctx, gt_orders: list[dict[str, Any]], labels: list[str], csp_typed: list[str]) -> list[str]:
    """Read every line's price back once more, after everything else is filled: the form resets
    some values late (a slow price lookup finishing after the discount was typed)."""
    problems: list[str] = []
    for g, gt in enumerate(gt_orders):
        cards = _blocks(ctx)[g].eles("css:.sku-container", timeout=0.5)
        for k, line in enumerate(gt.get("order_lines", [])):
            if k >= len(cards):
                break
            problem = _repair_price(cards[k], line, csp_typed)
            if problem:
                print(f"  [{labels[g]}] PRICE MISMATCH {problem}")
                problems.append(f"[{labels[g]}] {problem}")
    return problems


def _fill_sku(card, line: dict[str, Any]) -> list[str]:
    sku = str(line.get("SKU") or "").strip()
    if not sku:
        raise FormFillError("Order line has no SKU.")

    box = card.ele("css:.sku-search-input", timeout=3)
    # Pick the SKU, then check that the form really took it (its hidden skuCode field);
    # a dropdown click occasionally does not register, so redo the pick a few times.
    candidate = 0  # which suggestion to click; the next one only when the form took a different item
    for attempt in range(1, 5):
        box.click()
        box.input(sku, clear=True)
        time.sleep(0.4)  # let the list finish filtering, so the item clicked is not a stale one
        dropdown = card.ele("css:.sku-search-dropdown", timeout=2)
        opt = _pick_sku(dropdown, "css:.sku-search-item", sku, nth=candidate)
        if opt is None:
            raise FormFillError(f"SKU '{sku}' did not appear in the suggestions.")
        opt.click()
        time.sleep(0.6)
        code_box = card.ele('css:input[name="skuCode"]', timeout=1)
        taken = (code_box.value or "").strip().upper() if code_box else sku.upper()
        if taken in (sku.upper(), sku.upper() + "_REG"):
            # the form lists some products only as "<code>_REG": same item, same description
            break
        if taken:  # a different item was taken (e.g. the "_V" listing): try the next suggestion
            candidate += 1
        # nothing taken: the click did not register, so the same suggestion is clicked again
        logger.warning("SKU %s was not taken by the form (attempt %s), picking again", sku, attempt)
    else:
        raise FormFillError(f"The form did not accept SKU '{sku}' after 4 attempts.")

    qty = card.ele('css:input[name="skuQty"]', timeout=3)
    qty.click()
    qty.input(_num_text(line.get("Quantity")), clear=True)

    warnings: list[str] = []
    discount = line.get("Discount_Percent")
    unit_price = line.get("Unit_Price")
    form_csp = _settled_csp(card) if discount is None and unit_price else 0.0
    if discount is None and unit_price and form_csp > 0:
        # Source gave a net price only: derive the discount that reproduces it.
        needed = round((1 - float(unit_price) / form_csp) * 100, 3)
        if needed < 0 or needed > 100:
            # an unusual discount may only mean the CSP shown was a placeholder: look again
            time.sleep(1.2)
            again = _settled_csp(card)
            if again > 0 and again != form_csp:
                form_csp = again
                needed = round((1 - float(unit_price) / form_csp) * 100, 3)
        if FREE_DISCOUNT_PERCENT <= needed <= 100:
            # a free / token-price item (e.g. a gift at Rs 1): a 99.9 % discount would look like a
            # mistake in the preview, so the price itself is typed as the CSP, with no discount
            _set_csp(card, float(unit_price))
            discount = 0
            warnings.append(
                f"{FREE_ITEM} {sku}: the order prices it at {_num_text(unit_price)} per piece (the "
                f"form's CSP is {_num_text(form_csp)}), so that price was entered as the CSP with no "
                "discount"
            )
        elif -100 <= needed <= 100:
            discount = needed
            if needed < 0:
                # the form accepts a negative discount: it is how a price above the CSP is entered
                warnings.append(
                    f"{ABOVE_CSP} {sku}: the order's price {_num_text(unit_price)} is above the "
                    f"form's CSP {_num_text(form_csp)}; a discount of {_num_text(needed)}% is used "
                    "so the line total equals the order"
                )
        else:
            warnings.append(
                f"{sku}: source unit price {_num_text(unit_price)} cannot be reproduced "
                f"(form CSP is {_num_text(form_csp)}, discount would be {needed}%); "
                f"form will use its own price"
            )
    elif discount is None and unit_price:
        # the form has no CSP for this SKU: there is no list price to deviate from, so the order's
        # price is entered as the CSP (through its pencil) with no discount
        _set_csp(card, float(unit_price))
        discount = 0
        warnings.append(
            f"{NO_CSP} {sku}: the form has no CSP for this SKU; the order's price "
            f"{_num_text(unit_price)} was entered as the CSP"
        )
    elif discount is None and _is_free_line(line):
        discount = 100
        warnings.append(
            f"{FREE_ITEM} {sku}: the order lists it free of charge (price 0), so a 100% discount "
            "was entered and the line total is 0"
        )
    if discount is not None and discount > HIGH_DISCOUNT_PERCENT and discount < 100 and not any(
        w.startswith(FREE_ITEM) for w in warnings
    ):
        warnings.append(
            f"{UNUSUAL_DISCOUNT} {sku}: a discount of {_num_text(discount)}% is entered "
            "(more than usual: check the order's price or the CSP in the form)"
        )
    if discount is not None:
        _set_discount(card, discount)
    logger.info("Filled SKU %s qty=%s discount=%s", sku, line.get("Quantity"), discount)
    return warnings


def _float_or_none(text: Any) -> float | None:
    try:
        return float(str(text).replace(",", "").strip())
    except ValueError:
        return None


def _price_tolerance(expected: float) -> float:
    """The form shows whole rupees and a 3-decimal discount: a rupee (or 0.1 %) is rounding."""
    return max(1.0, 0.001 * abs(expected))


def _price_problem(card, line: dict[str, Any]) -> str | None:
    """Why the price the form shows for this line differs from the order's, or None when it matches.

    The form prices a line as CSP x (1 - discount %). A net price above the CSP cannot be reached
    with a discount, so the form quietly applies the party's default discount instead; and a
    discount that did not stick, or a CSP read too early, give a wrong total just as silently.
    Reading the line total back is the only proof the preview shows what the order says.
    """
    unit_price = line.get("Unit_Price")
    quantity = _float_or_none(line.get("Quantity")) or 0.0
    if _is_free_line(line):
        expected = 0.0
        if quantity <= 0:
            return None
    elif unit_price:
        expected = float(unit_price) * quantity
    else:
        expected = _float_or_none(line.get("Total_Cost_Price"))
    if (not expected and not _is_free_line(line)) or quantity <= 0:
        return None  # the order states no price: the form's own price is the answer

    def read(name: str) -> float | None:
        box = card.ele(f'css:input[name="{name}"]', timeout=0.5)
        return _float_or_none(box.value) if box else None

    final = None
    for _ in range(8):  # the total is recalculated a moment after the discount is typed
        final = read("skuFinalValue")
        if final is not None and abs(final - expected) <= _price_tolerance(expected):
            return None
        time.sleep(0.3)
    sku = line.get("SKU")
    csp, discount = read("skuCsp"), read("skuDiscount")
    per_unit = f"{_num_text(round(final / quantity, 2))}" if final else "no price"
    return (
        f"{sku}: the order says {_num_text(unit_price) if unit_price is not None else '?'} per piece "
        f"(line total {_num_text(round(expected, 2))}) but the form prices it at {per_unit} "
        f"(line total {_num_text(final) if final is not None else '-'}; CSP {_num_text(csp) if csp is not None else '-'}, "
        f"discount {_num_text(discount) if discount is not None else '-'}%)"
    )


# --------------------------------------------------------------------------
# Public API
# --------------------------------------------------------------------------


def _set_editable(block, index: int, value: str) -> None:
    """Fill the index-th pencil-protected input (0=Contact Person, 1=Contact Number)."""
    wrappers = block.eles("css:.editable-wrapper", timeout=1)
    # only wrappers outside SKU cards belong to the shipment header
    header = [w for w in wrappers if not w.parent("css:.sku-container", timeout=0.1)]
    if index >= len(header):
        return
    wrapper = header[index]
    box = wrapper.ele("css:input", timeout=1)
    if box.attr("readonly") is not None:
        pencil = wrapper.ele("css:.editable-btn", timeout=1)
        if pencil:
            pencil.click()
            time.sleep(0.2)
    box.click()
    box.input(value, clear=True)


def _fill_shipment(block, gt: dict[str, Any]) -> list[str]:
    """Fill contact, delivery date and delivery address for one shipment block."""
    notes: list[str] = []
    if gt.get("contact_person"):
        _set_editable(block, 0, gt["contact_person"])
    if gt.get("contact_number"):
        _set_editable(block, 1, gt["contact_number"])

    wanted_date = gt.get("delivery_date")
    date_box = block.ele('css:input[type="date"]', timeout=1)
    if wanted_date and date_box:
        if wanted_date >= date.today().isoformat():
            date_box.run_js(
                "this.value = arguments[0];"
                "this.dispatchEvent(new Event('input', {bubbles: true}));"
                "this.dispatchEvent(new Event('change', {bubbles: true}));",
                wanted_date,
            )
        else:
            notes.append(f"delivery date {wanted_date} is in the past; kept the form's default")

    address = gt.get("delivery_address")
    box = block.ele("css:textarea:not([readonly])", timeout=1)
    if address and box:
        box.click()
        box.input(address, clear=True)
    elif not address:
        notes.append("no delivery address found in the source files")

    # The system email states the Vinculum customer code; enter it up front when the box
    # is empty and editable (otherwise the form asks for it after the first Preview click).
    code = str(gt.get("customer_code") or "").strip()
    if code:
        code_box = block.ele('css:input[placeholder^="e.g."]', timeout=0.5)
        if code_box and code_box.attr("readonly") is None and not (code_box.value or "").strip():
            code_box.click()
            code_box.input(code, clear=True)
            notes.append(f"customer code {code} entered from the order")
    return notes


# The form refuses to preview a shipment that lacks one of these (validateOrderForm).
_REQUIRED_FIELDS = (
    ("deliveryAddress", "delivery address"),
    ("contact", "contact person"),
    ("number", "contact number"),
)
_FIELD_WORDS = dict(_REQUIRED_FIELDS)


def _field_box(block, name: str):
    return block.ele(f'css:[data-field="{name}"]', timeout=0.3)


def _missing_shipment_fields(ctx, count: int) -> dict[int, list[str]]:
    """Per shipment block (index): the required fields that are empty right now.

    Only the real input of each field counts: the read-only "Last Used Address" box next to the
    delivery address is not the delivery address. A field whose box cannot be found is not
    reported (the page may have changed; the form itself will complain).
    """
    missing: dict[int, list[str]] = {}
    blocks = _blocks(ctx)
    for g in range(min(count, len(blocks))):
        names = []
        for name, _words in _REQUIRED_FIELDS:
            box = _field_box(blocks[g], name)
            if box is not None and not (box.value or "").strip():
                names.append(name)
        if names:
            missing[g] = names
    return missing


def _shipments_without_address(ctx, count: int) -> list[int]:
    """Indexes of shipment blocks whose delivery-address box is empty."""
    return [g for g, names in _missing_shipment_fields(ctx, count).items() if "deliveryAddress" in names]


_SET_VALUE_JS = (
    "this.value = arguments[0];"
    "this.dispatchEvent(new Event('input', {bubbles: true}));"
    "this.dispatchEvent(new Event('change', {bubbles: true}));"
)


def _party_last_used_address(ctx) -> str:
    """The "Last Used Address" the form shows for the selected party ('' when it has none)."""
    try:
        return str(
            ctx.run_js("var e = document.getElementById('lastAddress'); return e ? (e.value || '') : '';")
            or ""
        ).strip()
    except Exception:
        return ""


def _fill_missing_from_form(
    ctx, missing: dict[int, list[str]], gt_orders: list[dict[str, Any]], labels: list[str]
) -> list[str]:
    """Get what the order files lack from the form itself, never from a guess.

    1. the party's "Last Used Address" (the form shows it once the party is chosen) goes into
       an empty delivery address;
    2. a Vinculum customer code (from the order, or already typed) makes the form look up the
       customer's ship-to address and phone: wait for them to appear.
    Returns notes for the human; what is still empty afterwards is reported by the caller.
    """
    notes: list[str] = []
    last = _party_last_used_address(ctx)
    blocks = _blocks(ctx)
    for g, names in missing.items():
        if "deliveryAddress" in names and last and g < len(blocks):
            box = _field_box(blocks[g], "deliveryAddress")
            if box is not None:
                box.run_js(_SET_VALUE_JS, last)
                notes.append(
                    f"[{labels[g]}] no delivery address in the files: used the party's last used "
                    f"address from the form ({' '.join(last.split())[:70]}). Check it in the preview."
                )
    still = _missing_shipment_fields(ctx, len(gt_orders))
    for g, names in still.items():
        if g >= len(blocks):
            continue
        block = blocks[g]
        code_box = block.ele('css:input[data-field="customerCode"]', timeout=0.3) or block.ele(
            'css:input[placeholder^="e.g."]', timeout=0.3
        )
        if code_box is None:
            continue
        code = (code_box.value or "").strip() or str(gt_orders[g].get("customer_code") or "").strip()
        if not code:
            continue
        if not (code_box.value or "").strip():
            code_box.click()
            code_box.input(code, clear=True)
        code_box.run_js(
            "this.dispatchEvent(new Event('change', {bubbles: true}));"
            "if (typeof vcLookupForInput === 'function') { vcLookupForInput(this); }"
        )
        filled = _wait_for(lambda: g not in _missing_shipment_fields(ctx, len(gt_orders)), 15, 0.5)
        got = [_FIELD_WORDS[n] for n in names if n not in _missing_shipment_fields(ctx, len(gt_orders)).get(g, [])]
        if got:
            notes.append(
                f"[{labels[g]}] {', '.join(got)} filled by the form from customer code {code}"
                f"{'' if filled else ' (others still missing)'}. Check it in the preview."
            )
    return notes


def _describe_missing(missing: dict[int, list[str]], labels: list[str]) -> str:
    return "; ".join(
        f"{labels[g]}: {', '.join(_FIELD_WORDS.get(n, n) for n in names)}" for g, names in missing.items()
    )


def _verify_quantities(ctx, expected: list[list[str]]) -> list[str]:
    """Re-read every SKU qty from the page, re-entering any that did not stick."""
    problems: list[str] = []
    for g, quantities in enumerate(expected):
        block = _blocks(ctx)[g]
        cards = block.eles("css:.sku-container", timeout=0.5)
        for k, want in enumerate(quantities):
            qty = cards[k].ele('css:input[name="skuQty"]', timeout=1)
            for _ in range(2):
                if (qty.value or "").strip() == want:
                    break
                qty.click()
                qty.input(want, clear=True)
                time.sleep(0.4)
            if (qty.value or "").strip() != want:
                sku = cards[k].ele("css:.sku-search-input", timeout=1).value
                problems.append(f"{sku}: wanted qty {want}, form shows {qty.value}")
    return problems


_CUSTOMER_CODE_RE = re.compile(r"Customer Code is required.*?=\s*(\d{4,})", re.IGNORECASE | re.DOTALL)


def _required_customer_code(messages: list[str]) -> str | None:
    """The code the form asks for, e.g. '... (CROSSWORD BOOKSTORES PRIVATE LIMITED = 1004544)'."""
    for message in messages:
        match = _CUSTOMER_CODE_RE.search(message)
        if match:
            return match.group(1)
    return None


def _fill_customer_codes(ctx, code: str) -> int:
    """Type `code` into the customer-code box of every shipment block; returns how many."""
    entered = 0
    for block in _blocks(ctx):
        box = block.ele('css:input[placeholder^="e.g."]', timeout=1)
        if box:
            box.click()
            box.input(code, clear=True)
            entered += 1
    return entered


def _gt_label(gt: dict[str, Any], position: int) -> str:
    """A GT number when the order has one, else 'new order' (the form creates the GT)."""
    number = str(gt.get("gt_number") or "").strip()
    if re.search(r"\bGT[0-9]{6,}", number, re.IGNORECASE):
        return number
    return f"new order {position}"


def _fill_in_tab(tab, json_path: Path, submit: bool) -> FillResult:
    payload = json.loads(Path(json_path).read_text(encoding="utf-8"))
    gt_orders = payload.get("gt_orders") or []
    if not any(gt.get("order_lines") for gt in gt_orders):
        return FillResult(str(json_path), False, 0, error="no order lines in JSON")

    ctx = None
    filled = 0
    is_open = False
    fill_notes: list[str] = []
    price_problems: list[str] = []
    above_csp: list[str] = []
    no_csp: list[str] = []
    free_items: list[str] = []
    unusual: list[str] = []
    reconciliation = payload.get("reconciliation") or {}
    try:
        try:  # Chrome slows the scripts of a background tab: fill the tab in the foreground
            tab.set.activate()
        except Exception:
            pass
        ctx = _wait_for_form(tab)
        labels = [_gt_label(g, n) for n, g in enumerate(gt_orders, start=1)]
        print(f"Filling form for {payload.get('customer')} ({', '.join(labels)})")
        print(f"  Party selected: {_select_party(ctx, payload.get('customer') or '')}")
        _ensure_shipping_blocks(ctx, len(gt_orders))

        expected_qty: list[list[str]] = []
        for g, gt in enumerate(gt_orders):
            expected_qty.append([])
            for k, line in enumerate(gt.get("order_lines", [])):
                card = _ensure_sku_card(ctx, g, k)
                for warning in _fill_sku(card, line):
                    print(f"  [{labels[g]}] WARNING {warning}")
                    if warning.startswith(ABOVE_CSP):
                        above_csp.append(f"[{labels[g]}] {warning[len(ABOVE_CSP):].strip()}")
                    elif warning.startswith(NO_CSP):
                        no_csp.append(f"[{labels[g]}] {warning[len(NO_CSP):].strip()}")
                    elif warning.startswith(FREE_ITEM):
                        free_items.append(f"[{labels[g]}] {warning[len(FREE_ITEM):].strip()}")
                    elif warning.startswith(UNUSUAL_DISCOUNT):
                        unusual.append(f"[{labels[g]}] {warning[len(UNUSUAL_DISCOUNT):].strip()}")
                _repair_price(card, line, no_csp)  # a final pass below decides what is still wrong
                expected_qty[g].append(_num_text(line.get("Quantity")))
                filled += 1
                print(f"  [{labels[g]}] {line['SKU']} x {_num_text(line['Quantity'])}")

        # Shipment details go in last: selecting the party makes the page overwrite
        # contact fields asynchronously, which would clobber earlier values.
        time.sleep(1.0)
        for g, gt in enumerate(gt_orders):
            for note in _fill_shipment(_blocks(ctx)[g], gt):
                print(f"  [{labels[g]}] note: {note}")
                if not note.startswith("no delivery address"):  # the address fallback reports that
                    fill_notes.append(f"[{labels[g]}] {note}")

        problems = _verify_quantities(ctx, expected_qty)
        for problem in problems:
            print(f"  WARNING qty mismatch -> {problem}")
        time.sleep(1.5)  # let late price lookups of the form finish before the final read-back
        price_problems = _final_price_pass(ctx, gt_orders, labels, no_csp)

        # The form refuses to preview a shipment without a delivery address, contact person
        # or contact number, and the script must never invent them. What the order files lack
        # is first taken from the form itself (the party's last used address, the ship-to of a
        # known Vinculum customer code); only if that gives nothing the tab is left filled
        # for a human.
        if above_csp:
            fill_notes.append(
                f"{len(above_csp)} line(s) are priced ABOVE the form's CSP, so the form shows a "
                "negative discount to reproduce the order's price: " + "; ".join(above_csp[:6])
                + (f"; and {len(above_csp) - 6} more" if len(above_csp) > 6 else "")
            )
        if free_items:
            fill_notes.append(
                f"{len(free_items)} line(s) are free or token-price items: "
                + "; ".join(free_items[:6])
                + (f"; and {len(free_items) - 6} more" if len(free_items) > 6 else "")
            )
        if unusual:
            fill_notes.append(
                f"{len(unusual)} line(s) carry a discount above {_num_text(HIGH_DISCOUNT_PERCENT)}%: "
                + "; ".join(unusual[:6])
                + (f"; and {len(unusual) - 6} more" if len(unusual) > 6 else "")
            )
        if no_csp:
            fill_notes.append(
                f"{len(no_csp)} line(s) have a flat price or no CSP in the form, so the order's price "
                "was typed into the CSP box: " + "; ".join(no_csp[:6])
                + (f"; and {len(no_csp) - 6} more" if len(no_csp) > 6 else "")
            )
        if submit and price_problems:
            shown = "; ".join(price_problems[:4]) + (
                f"; and {len(price_problems) - 4} more" if len(price_problems) > 4 else ""
            )
            print("  Price differs from the order: not clicking Preview.")
            return FillResult(
                str(json_path),
                False,
                filled,
                error=(
                    "The form does not price these lines as the order does, so no preview was "
                    f"opened: {shown}. The tab is left filled in Chrome: correct the price there "
                    "(or the CSP in the form) and press Submit Order (Preview) yourself."
                ),
                category="price_mismatch",
                notes=fill_notes,
            )

        missing = _missing_shipment_fields(ctx, len(gt_orders)) if submit else {}
        pending_sentence = str(reconciliation.get("address_pending") or "")
        if pending_sentence and any("deliveryAddress" in names for names in missing.values()):
            # the email says the address will be sent later: the party's old address is no answer
            print(f"  The email says the delivery address is still to come: \"{pending_sentence}\"")
            return FillResult(
                str(json_path),
                False,
                filled,
                error=(
                    f"The email says the delivery address will be sent later (\"{pending_sentence}\"), "
                    "so none was filled in. The tab is left filled in Chrome: type the address "
                    "when you have it and press Submit Order (Preview) yourself."
                ),
                category="missing_information",
                notes=fill_notes,
            )
        if missing:
            print(f"  Missing in the files: {_describe_missing(missing, labels)}. Looking in the form...")
            for note in _fill_missing_from_form(ctx, missing, gt_orders, labels):
                print(f"  {note}")
                fill_notes.append(note)
            missing = _missing_shipment_fields(ctx, len(gt_orders))
        if submit and missing:
            what = _describe_missing(missing, labels)
            print(f"  Still missing: {what}. Not clicking Preview.")
            return FillResult(
                str(json_path),
                False,
                filled,
                error=(
                    f"Missing for the form ({what}): neither the order files nor the form "
                    "(the party's last used address / Vinculum customer code) provide it. The "
                    "tab is left filled in Chrome - type it and press Submit Order (Preview) "
                    "yourself."
                ),
                category="missing_information",
                notes=fill_notes,
            )

        error = None
        if submit:
            btn = ctx.ele("#previewBtn", timeout=3)
            if not btn:
                raise FormFillError("'Submit Order (Preview)' button not found.")

            def _preview_open():
                return ctx.run_js(
                    "const r=document.getElementById('previewModal').getBoundingClientRect();"
                    "return r.width>0 && r.height>0;"
                )

            def _click_preview() -> list[str]:
                _capture_dialogs(ctx)
                btn.click()
                time.sleep(1.5)
                print("  Clicked 'Submit Order (Preview)'.")
                found = _read_dialogs(ctx)
                for message in found:
                    print(f"  Form message: {message}")
                return found

            messages = _click_preview()
            is_open = bool(_wait_for(_preview_open, 12 if not messages else 3))
            code = _required_customer_code(messages)
            checking = any("still being checked" in m.lower() for m in messages)
            if not is_open and (code or checking):
                if code:
                    # The form says which Vinculum customer code this party needs: enter it
                    # in every shipment block and try once more.
                    entered = _fill_customer_codes(ctx, code)
                    print(f"  Entered customer code {code} in {entered} shipment(s); retrying preview.")
                else:
                    # a code typed up front is validated in the background: just wait and retry
                    entered = 1
                    print("  The form is still checking the customer code; waiting, then retrying preview.")
                if entered:
                    # The form validates the code in the background ("still being checked"):
                    # wait for that and click again, for up to about 40 seconds.
                    for _ in range(10):
                        time.sleep(4)
                        messages = _click_preview()
                        is_open = bool(_wait_for(_preview_open, 12 if not messages else 2))
                        if is_open or not any("still being checked" in m.lower() for m in messages):
                            break
            print(f"  Preview window open: {is_open}")
            if is_open:
                print("  >> Review the preview and press Confirm or Cancel yourself. "
                      "The script never clicks Confirm & Submit.")
            else:
                error = "The form did not open the preview. Form said: " + (
                    " | ".join(" ".join(m.split()) for m in messages) or "(no message)"
                )
        return FillResult(
            str(json_path), submit and is_open, filled, preview_open=is_open, error=error,
            notes=fill_notes,
        )
    except Exception as exc:
        if ctx is not None:
            _dump_debug(ctx, Path(json_path).stem[:60])
        logger.error("Form filling failed for %s: %s", json_path, exc)
        return FillResult(str(json_path), False, filled, error=str(exc))


def fill_orders(json_paths: list[Path], *, submit: bool = True) -> list[FillResult]:
    """Fill the form once per order JSON, each in its own tab of one Chrome window.

    Tabs are opened as needed (one per order) and filled one after another. Each tab is
    left on its preview, waiting for a human to press Confirm or Cancel, and the browser
    stays open. A failure in one order never stops the others.
    """
    if not json_paths:
        return []
    browser = _open_browser()
    results: list[FillResult] = []
    for number, path in enumerate(json_paths, start=1):
        try:
            tab = _acquire_tab(browser)
            result = _fill_in_tab(tab, Path(path), submit)
        except Exception as exc:  # unreadable JSON, browser tab could not be opened, ...
            logger.error("Order %s could not be filled: %s", path, exc)
            result = FillResult(str(path), False, 0, error=str(exc))
        result.tab_number = number
        results.append(result)
    return results
