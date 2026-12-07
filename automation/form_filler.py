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
from dataclasses import dataclass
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


def _fill_sku(card, line: dict[str, Any]) -> list[str]:
    sku = str(line.get("SKU") or "").strip()
    if not sku:
        raise FormFillError("Order line has no SKU.")

    box = card.ele("css:.sku-search-input", timeout=3)
    # Pick the SKU, then check that the form really took it (its hidden skuCode field);
    # a dropdown click occasionally does not register, so redo the pick a few times.
    for attempt in range(1, 4):
        box.click()
        box.input(sku, clear=True)
        dropdown = card.ele("css:.sku-search-dropdown", timeout=2)
        opt = _pick_from(dropdown, "css:.sku-search-item", sku)
        if opt is None:
            raise FormFillError(f"SKU '{sku}' did not appear in the suggestions.")
        opt.click()
        time.sleep(0.6)
        code_box = card.ele('css:input[name="skuCode"]', timeout=1)
        taken = (code_box.value or "").strip().upper() if code_box else sku.upper()
        if taken == sku.upper():
            break
        logger.warning("SKU %s was not taken by the form (attempt %s), picking again", sku, attempt)
    else:
        raise FormFillError(f"The form did not accept SKU '{sku}' after 3 attempts.")

    qty = card.ele('css:input[name="skuQty"]', timeout=3)
    qty.click()
    qty.input(_num_text(line.get("Quantity")), clear=True)

    warnings: list[str] = []
    discount = line.get("Discount_Percent")
    csp_box = card.ele('css:input[name="skuCsp"]', timeout=1)
    try:
        form_csp = float((csp_box.value or "").strip()) if csp_box else 0.0
    except ValueError:
        form_csp = 0.0
    unit_price = line.get("Unit_Price")
    if discount is None and unit_price and form_csp > 0:
        # Source gave a net price only: derive the discount that reproduces it.
        needed = round((1 - float(unit_price) / form_csp) * 100, 3)
        if 0 <= needed <= 100:
            discount = needed
        else:
            warnings.append(
                f"{sku}: source unit price {_num_text(unit_price)} cannot be reproduced "
                f"(form CSP is {_num_text(form_csp)}, discount would be {needed}%); "
                f"form will use its own price"
            )
    disc = card.ele('css:input[name="skuDiscount"]', timeout=1)
    if discount is not None and disc:
        shown = (disc.value or "").strip()
        if shown != _num_text(discount):
            if disc.attr("readonly") is not None:
                pencil = card.ele("css:.editable-btn", timeout=1)
                if pencil:
                    pencil.click()
                    time.sleep(0.2)
            disc.click()
            disc.input(_num_text(discount), clear=True)
    logger.info("Filled SKU %s qty=%s discount=%s", sku, line.get("Quantity"), discount)
    return warnings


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


def _shipments_without_address(ctx, count: int) -> list[int]:
    """Indexes of shipment blocks whose delivery-address box is empty.

    A block counts only when it has at least one text area and all are empty; if the page
    changed and no text area is found, nothing is blocked (the form itself will complain).
    """
    missing: list[int] = []
    blocks = _blocks(ctx)
    for g in range(min(count, len(blocks))):
        boxes = blocks[g].eles("css:textarea", timeout=0.5)
        if boxes and not any((box.value or "").strip() for box in boxes):
            missing.append(g)
    return missing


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
    try:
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
                expected_qty[g].append(_num_text(line.get("Quantity")))
                filled += 1
                print(f"  [{labels[g]}] {line['SKU']} x {_num_text(line['Quantity'])}")

        # Shipment details go in last: selecting the party makes the page overwrite
        # contact fields asynchronously, which would clobber earlier values.
        time.sleep(1.0)
        for g, gt in enumerate(gt_orders):
            for note in _fill_shipment(_blocks(ctx)[g], gt):
                print(f"  [{labels[g]}] note: {note}")

        problems = _verify_quantities(ctx, expected_qty)
        for problem in problems:
            print(f"  WARNING qty mismatch -> {problem}")

        # The form refuses to preview a shipment without a delivery address, and the
        # script must never invent one. Stop here, leave the tab filled for a human.
        no_address = _shipments_without_address(ctx, len(gt_orders))
        if submit and no_address:
            names = ", ".join(labels[g] for g in no_address)
            print(f"  Delivery address is missing for: {names}. Not clicking Preview.")
            return FillResult(
                str(json_path),
                False,
                filled,
                error=(
                    f"Delivery address is missing for {names}: neither the order files nor the "
                    "form (party default) provide one. The tab is left filled in Chrome - type "
                    "the address and press Submit Order (Preview) yourself."
                ),
                category="missing_information",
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
        return FillResult(str(json_path), submit and is_open, filled, preview_open=is_open, error=error)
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
