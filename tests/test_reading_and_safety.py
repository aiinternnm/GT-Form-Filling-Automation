"""How order lines are written in real emails, and the safety nets around the form.

* free-text order lines in many phrasings (`@`, `/-`, `Rs.`, `x 5`, "qty", dashes, numbering ...)
* cancellation / "address will follow" sentences in an email
* the price the form shows must equal the price the order states
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import main
from automation import form_filler as ff
from processing import email_signals as es
from processing import gemini_extractor as gx
from processing.models import ExtractedDocument
from processing.text_orders import parse_text_order_lines

READING_CASES = [
    ("Ginza pro Blue  65 nos @3250/- per piece.", [("ginza pro blue", 65, 3250)]),
    ("20 pcs Nile Blk @ Rs 1,550", [("nile blk", 20, 1550)]),
    ("Please send 10 sets of Salzburg 44L Cabin Bags", [("salzburg 44l cabin bags", 10, None)]),
    ("Salzburg 44L Cabin Black x 5 @ ₹2,999/-", [("salzburg 44l cabin black", 5, 2999)]),
    ("5x Salzburg 44L Cabin Black @2999", [("salzburg 44l cabin black", 5, 2999)]),
    ("Nile Blk - 20pcs - Rs.1550", [("nile blk", 20, 1550)]),
    ("Nile Blk (20 pcs) @1550/pc", [("nile blk", 20, 1550)]),
    ("Ginza Pro Blue: 65 nos, rate 3250", [("ginza pro blue", 65, 3250)]),
    ("Ginza Pro Blue 65 nos at 3250", [("ginza pro blue", 65, 3250)]),
    ("Ginza Pro Blue 65 nos @ Rs. 3250 per pc + GST", [("ginza pro blue", 65, 3250)]),
    ("Ginza Pro Blue - Qty: 65 - Price: 3250", [("ginza pro blue", 65, 3250)]),
    ("Ginza Pro Blue qty 65 @3250", [("ginza pro blue", 65, 3250)]),
    ("65 nos Ginza Pro Blue @ 3250/-", [("ginza pro blue", 65, 3250)]),
    ("#1 Ginza Pro Blue 65 nos @3250", [("ginza pro blue", 65, 3250)]),
    (
        "1) Ginza Pro Blue 65 nos @3250/-\n2) Nile Blk 20 pcs @1550/-",
        [("ginza pro blue", 65, 3250), ("nile blk", 20, 1550)],
    ),
    # an amount is never guessed
    ("Ginza Pro Blue 65 nos @3.25k", [("ginza pro blue", 65, None)]),
    # revision sentences and email headers are not order lines
    ("Make it 50 nos instead of 65", []),
    ("Subject: Re: Top priority B2b Order- 65nos of Ginza Pro. Blue", []),
    ("Fwd: Top priority B2b Order- 65nos of Ginza Pro. Blue", []),
    ("Salzburg 44L Cabin Black & Orange 12 nos @ 2,450/- each", [("salzburg 44l cabin black & orange", 12, 2450)]),
    ("Nile Blk / Teal - 20 pcs @ 1550", [("nile blk / teal", 20, 1550)]),
    ("Ginza Pro Blue @3250/- 65 nos", [("ginza pro blue", 65, 3250)]),
    ("Ginza Pro Blue 65 Pcs. @ Rs.3250/- (inclusive of GST)", [("ginza pro blue", 65, 3250)]),
    # the same sentence quoted again further down the thread
    ("Ginza Pro Blue 65 nos @3250/- per piece.\nGinza Pro Blue 65 nos @3250/- per piece.", [("ginza pro blue", 65, 3250)]),
    # a subject line and the body sentence name the same item: only the fuller one counts
    ("Top priority B2b Order- 65nos of Ginza Pro.\nGinza pro Blue  65 nos @3250/- per piece.", [("ginza pro blue", 65, 3250)]),
    # sizes are not quantities
    ("Salzburg 44L Cabin Black 76L Check-in", []),
]


@pytest.mark.parametrize("text,expected", READING_CASES)
def test_free_text_order_lines(text, expected):
    got = [(line.product.lower(), line.quantity, line.unit_price) for line in parse_text_order_lines(text)]
    assert len(got) == len(expected), got
    for (product, quantity, price), (want_product, want_quantity, want_price) in zip(got, expected):
        assert want_product in product
        assert (quantity, price) == (want_quantity, want_price)


# --- sentences that change what must be done with an email --------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "As per confirmation on whats up and your reply we are treating this order as cancelled",
        "Please cancel the order",
        "kindly cancel this PO",
        "The PO has been cancelled by the customer.",
        "Order is cancelled",
        "Don't process this order",
        "order cancellation request from Rajendra",
    ],
)
def test_cancellation_sentences_are_found(text):
    assert es.find_cancellation(f"Hi\n{text}\nThanks") is not None


@pytest.mark.parametrize(
    "text",
    [
        "Dear Amit, please process the below B2B order",
        "Cancellation policy: items can be returned within 7 days",
        "If the order is cancelled we will let you know",
        "The order will not be cancelled",
        "> we are treating this order as cancelled",  # quoted history
        "GT Order Created -- GT271126A4R",
    ],
)
def test_ordinary_sentences_are_not_cancellations(text):
    assert es.find_cancellation(text) is None


def test_address_to_follow_is_found():
    assert es.find_address_pending("Badal will share the delivery address and payment.")
    assert es.find_address_pending("Delivery address to follow")
    assert es.find_address_pending("Address will be shared tomorrow")
    assert es.find_address_pending("Deliver to 12 Main Road, Bengaluru 560018") is None


def test_spreadsheets_are_never_scanned_for_signals():
    sheet = ExtractedDocument(
        path=Path("PO.xlsx"), file_type="text", metadata={"relative_path": "PO.xlsx"},
        text="Remarks: cancel the order",
    )
    mail = ExtractedDocument(
        path=Path("mail.eml"), file_type="text", metadata={"relative_path": "mail.eml"},
        text="we are treating this order as cancelled",
    )
    assert es.scan_documents([sheet], es.find_cancellation) is None
    assert es.scan_documents([sheet, mail], es.find_cancellation)


def test_gemini_cancelled_order_is_rejected_on_every_line():
    result = gx.GResult(
        orders=[
            gx.GOrder(
                customer="Rajendra",
                cancelled=True,
                notes="Order treated as cancelled",
                gts=[gx.GGT(gt_number="N/A", lines=[gx.GLine(sku="NMH802958FS_PRO", quantity=65, unit_price=3250)])],
            )
        ]
    )
    document = ExtractedDocument(path=Path("a.eml"), file_type="eml", metadata={"relative_path": "a.eml"}, text="t")
    (order,) = gx.to_reconciled_orders(result, [document])
    assert order.order_status == "Rejected"
    assert order.gt_orders[0].order_lines[0].line_status == "Rejected"
    assert order.reconciliation["cancelled"]


# --- the cancelled / address-to-follow paths of the form step ------------------------------


def _record(tmp_path: Path, name: str = "order.json") -> dict:
    path = tmp_path / name
    path.write_text(json.dumps({"customer": "Rajendra", "gt_orders": [], "reconciliation": {}}), encoding="utf-8")
    return {"customer": "Rajendra", "unit": "mail.pdf", "output_file": str(path), "validation": {}}


def test_a_cancelled_order_is_never_filled(tmp_path, monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("the form must not be opened for a cancelled order")

    monkeypatch.setattr(ff, "fill_orders", boom)
    record = _record(tmp_path)
    failures = main._fill_forms(
        [record], fill_review=True, settings=SimpleNamespace(form_dir=tmp_path),
        cancelled={"mail.pdf": "we are treating this order as cancelled"},
    )
    assert [(category) for _r, category, _m in failures] == ["cancelled_order"]
    assert "treating this order as cancelled" in failures[0][2]


def test_address_to_follow_is_recorded_for_the_form_filler(tmp_path, monkeypatch):
    monkeypatch.setattr(ff, "fill_orders", lambda paths: [])
    record = _record(tmp_path)
    main._fill_forms(
        [record], fill_review=True, settings=SimpleNamespace(form_dir=tmp_path),
        address_pending={"mail.pdf": "Badal will share the delivery address"},
    )
    data = json.loads(Path(record["output_file"]).read_text(encoding="utf-8"))
    assert data["reconciliation"]["address_pending"] == "Badal will share the delivery address"


def test_new_failure_folders_exist():
    assert {"cancelled_order", "price_mismatch"} <= set(main.FAILURE_REASONS)


# --- the form must show the price the order states -----------------------------------------


class _Box:
    def __init__(self, value):
        self.value = value


class _Card:
    def __init__(self, **values):
        self.values = values

    def ele(self, selector, timeout=0):
        name = selector.split('"')[1]
        return _Box(self.values[name]) if name in self.values else None


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(ff.time, "sleep", lambda _s: None)


def test_a_price_above_the_csp_is_reported_not_silently_replaced():
    # the order says 3250 each (65 pcs = 211,250); the form priced it at its default 35 % off CSP 3000
    card = _Card(skuFinalValue="126750", skuCsp="3000", skuDiscount="35")
    line = {"SKU": "NMH802958FS_PRO", "Quantity": 65, "Unit_Price": 3250, "Total_Cost_Price": 211250}
    problem = ff._price_problem(card, line)
    assert problem and "3250" in problem and "1950" in problem and "CSP 3000" in problem


def test_a_price_the_form_reproduces_passes_within_rounding():
    line = {"SKU": "X", "Quantity": 1, "Unit_Price": 2039.32, "Total_Cost_Price": 2039.32}
    assert ff._price_problem(_Card(skuFinalValue="2039", skuCsp="2999", skuDiscount="32"), line) is None
    big = {"SKU": "X", "Quantity": 65, "Unit_Price": 1950, "Total_Cost_Price": 126750}
    assert ff._price_problem(_Card(skuFinalValue="126750", skuCsp="3000", skuDiscount="35"), big) is None


def test_a_line_without_a_price_is_left_to_the_form():
    line = {"SKU": "X", "Quantity": 3, "Unit_Price": None, "Total_Cost_Price": None}
    assert ff._price_problem(_Card(skuFinalValue="900"), line) is None


def test_a_missing_form_price_is_a_problem():
    line = {"SKU": "X", "Quantity": 2, "Unit_Price": 500, "Total_Cost_Price": 1000}
    assert ff._price_problem(_Card(skuFinalValue="", skuCsp="", skuDiscount=""), line)


# --- the CSP is read only once the form has loaded it; the discount is recomputed on a mismatch ---


class _Seq:
    """An input whose value changes on every read (the form fills the CSP a moment late)."""

    def __init__(self, *values):
        self._values, self._i = list(values), 0
        self.readonly = False

    @property
    def value(self):
        value = self._values[min(self._i, len(self._values) - 1)]
        self._i += 1
        return value

    def attr(self, name):
        return None

    def click(self):
        pass

    def input(self, text, clear=False):
        self._values, self._i = [text], 0


class _CardOf:
    def __init__(self, **boxes):
        self.boxes = boxes

    def ele(self, selector, timeout=0):
        return self.boxes.get(selector.split('"')[1]) if '"' in selector else None


def test_the_csp_is_waited_for_until_the_form_has_loaded_it():
    card = _CardOf(skuCsp=_Seq("", "0", "1600", "1600", "1600"))
    assert ff._settled_csp(card) == 1600.0


def test_a_late_csp_gives_the_right_discount_not_the_forms_default():
    # blank CSP at first (the old code skipped the discount and the form kept its 35 %)
    card = _CardOf(
        skuCsp=_Seq("", "1600", "1600", "1600"), skuDiscount=_Seq("35"),
        skuQty=_Seq("253"), skuCode=_Seq("NMH80293CS"),
    )
    line = {"SKU": "NMH80293CS", "Quantity": 253, "Unit_Price": 1550}
    # the discount is worked out from the CSP once loaded: 1 - 1550/1600 = 3.125 %
    assert ff._retry_discount(card, line) is True
    assert card.boxes["skuDiscount"].value == "3.125"


def test_a_price_above_the_csp_is_entered_as_a_negative_discount():
    # the form accepts a negative discount: -8.333 % on CSP 3000 gives exactly 3250
    card = _CardOf(skuCsp=_Seq("3000"), skuDiscount=_Seq("35"))
    assert ff._retry_discount(card, {"SKU": "X", "Quantity": 65, "Unit_Price": 3250}) is True
    assert card.boxes["skuDiscount"].value == "-8.333"


def test_an_impossible_discount_is_still_refused():
    far = _CardOf(skuCsp=_Seq("100"), skuDiscount=_Seq("35"))
    assert ff._retry_discount(far, {"SKU": "X", "Quantity": 1, "Unit_Price": 5000}) is False  # -4900 %


def test_the_discount_is_unlocked_with_its_own_pencil_not_the_first_one_of_the_card():
    clicked = []

    class Pencil:
        def __init__(self, name):
            self.name = name

        def click(self):
            clicked.append(self.name)

    class Wrapper:
        def __init__(self, name):
            self.pencil = Pencil(name)

        def ele(self, selector, timeout=0):
            return self.pencil

    class Locked:
        def __init__(self, name):
            self.wrapper = Wrapper(name)

        def attr(self, name):
            return "true"

        def parent(self, selector, timeout=0):
            return self.wrapper

    ff._unlock(Locked("discount"))
    assert clicked == ["discount"]
    unlocked = SimpleNamespace(attr=lambda name: None)
    ff._unlock(unlocked)  # already editable: nothing is clicked
    assert clicked == ["discount"]


class _Menu:
    def __init__(self, *texts):
        self.items = [SimpleNamespace(text=t) for t in texts]

    def eles(self, css, timeout=0):
        return self.items


def test_the_regular_variant_of_a_code_is_taken_when_the_plain_code_is_not_listed():
    menu = _Menu("Shibuya Navy Blue S3 - NMHN802358FSML_REG", "Shibuya Navy Blue 24-28 - NMHN802358FML_REG")
    pick = ff._pick_sku(menu, "css:x", "NMHN802358FSML", timeout=0.2)
    assert pick.text.endswith("NMHN802358FSML_REG")
    # the single bag is still never swapped for the set that merely starts with its code
    assert ff._pick_sku(_Menu("NMH2409346HSM - set"), "css:x", "NMH2409346HS", timeout=0.2).text.startswith("NMH2409346HSM")


def test_the_item_whose_code_is_exactly_the_wanted_one_comes_first_not_the_v_listing():
    menu = _Menu(
        "A6608 Peach Pink 20-24-28 - NMHA6608290DSML_V",
        "Springfield Peach Pink 20-24-28 - NMHA6608290DSML",
    )
    assert ff._pick_sku(menu, "css:x", "NMHA6608290DSML", timeout=0.2).text.endswith("DSML")


class _PickCard:
    """A SKU card whose first suggestion click does not register (the real form does that sometimes)."""

    def __init__(self, ignore_clicks: int):
        self.ignore = ignore_clicks
        self.clicked: list[str] = []
        self.code = ""
        outer = self

        class Item:
            def __init__(self, text):
                self.text = text

            def click(self):
                outer.clicked.append(self.text)
                if outer.ignore > 0:
                    outer.ignore -= 1
                else:
                    outer.code = self.text.rsplit(" - ", 1)[1]

        self.items = [Item("Springfield Peach Pink - NMHA6608290DSML"), Item("A6608 Peach Pink - NMHA6608290DSML_V")]

    def ele(self, selector, timeout=0):
        outer = self
        if "sku-search-input" in selector:
            return SimpleNamespace(click=lambda: None, input=lambda text, clear=False: None, value="")
        if "sku-search-dropdown" in selector:
            return SimpleNamespace(eles=lambda css, timeout=0: outer.items)
        if "skuCode" in selector:
            return SimpleNamespace(value=outer.code)
        if "skuQty" in selector:
            return SimpleNamespace(click=lambda: None, input=lambda text, clear=False: None, value="")
        return None


def test_a_click_that_did_not_register_is_repeated_on_the_same_suggestion(monkeypatch):
    card = _PickCard(ignore_clicks=2)
    monkeypatch.setattr(ff, "_settled_csp", lambda c: 0.0)
    ff._fill_sku(card, {"SKU": "NMHA6608290DSML", "Quantity": 2})
    # never the "_V" listing: nothing was taken, so the same (first) suggestion is clicked again
    assert card.clicked == ["Springfield Peach Pink - NMHA6608290DSML"] * 3
    assert card.code == "NMHA6608290DSML"


def test_a_sku_without_any_csp_gets_the_orders_price_as_its_csp():
    class Pencil:
        def __init__(self):
            self.clicked = 0

        def click(self):
            self.clicked += 1

    class Locked(_Seq):
        def __init__(self, *values):
            super().__init__(*values)
            self.pencil = Pencil()
            self._locked = True

        def attr(self, name):
            return "true" if self._locked else None

        def parent(self, selector, timeout=0):
            outer = self
            return SimpleNamespace(ele=lambda s, timeout=0: SimpleNamespace(click=lambda: setattr(outer, "_locked", False)))

    csp = Locked("0")
    card = _CardOf(skuCsp=csp, skuDiscount=_Seq("0"), skuQty=_Seq("10"))
    line = {"SKU": "NMH802993OSML", "Quantity": 10, "Unit_Price": 5850}
    assert ff._retry_discount(card, line) is True  # no CSP in the form: the price is typed into the CSP
    assert csp.value == "5850" and card.boxes["skuDiscount"].value == "0"


# --- a header split over two rows (the Sri Globus PO of 2026-12-09) --------------------------


def test_a_header_split_over_two_rows_is_merged():
    from processing.models import ExtractedTable
    from processing.order_extractor import analyse_table

    rows = [
        ["Category", "Model", "MOP", "Dist. Landing", "Globus"],
        ["", "", "", "", "Qty", "Inv Value"],
        ["Backpack", "NM_Amsterdam_Black_Backpack", "3499", "2274.35", "2", "4548.7"],
        ["Hard Luggage", "NM_Ginza_Black_S3", "", "5850", "75", "438750"],
    ]
    analysis = analyse_table(ExtractedTable(rows=rows, headers=[], source_reference="t"))
    assert analysis is not None and not analysis.inferred
    assert analysis.mapping == {"sku": 1, "unit_price": 3, "quantity": 4, "value": 5}
    assert len(analysis.data_rows) == 2  # both header rows are gone
    assert analysis.kind == "priced_items"


class _LiveCard:
    """A SKU card that computes its total like the form: qty x CSP x (1 - discount %). A flat-price
    card ignores the discount box (the form says "Flat price ... no distributor discount")."""

    def __init__(self, csp: float, qty: int, flat: bool = False):
        self.state = {"csp": csp, "disc": 0.0, "qty": qty}
        self.flat = flat
        outer = self

        class Box:
            def __init__(self, name):
                self.name = name

            @property
            def value(self):
                s = outer.state
                if self.name == "skuFinalValue":
                    return str(round(s["qty"] * s["csp"] * (1 - s["disc"] / 100)))
                return {"skuCsp": str(s["csp"]), "skuDiscount": str(s["disc"]), "skuQty": str(s["qty"])}[self.name]

            def attr(self, name):
                return None  # already editable

            def click(self):
                pass

            def input(self, text, clear=False):
                if self.name == "skuCsp":
                    outer.state["csp"] = float(text)
                elif self.name == "skuDiscount" and not outer.flat:
                    outer.state["disc"] = float(text)

        self._box = Box

    def ele(self, selector, timeout=0):
        return self._box(selector.split('"')[1]) if '"' in selector else None

    def run_js(self, script, *args):
        return "Flat price (no sku_csp rate set) - no distributor discount." if self.flat else ""


def test_the_price_ladder_uses_a_discount_when_the_form_honours_it():
    card = _LiveCard(csp=3000, qty=65)
    typed: list[str] = []
    line = {"SKU": "X", "Quantity": 65, "Unit_Price": 3250, "Total_Cost_Price": 211250}
    assert ff._repair_price(card, line, typed) is None
    assert card.state["disc"] == -8.333 and card.state["csp"] == 3000 and typed == []


def test_the_price_ladder_types_the_csp_on_a_flat_price_sku():
    card = _LiveCard(csp=5300, qty=75, flat=True)
    typed: list[str] = []
    line = {"SKU": "NMH80293CSML", "Quantity": 75, "Unit_Price": 5850, "Total_Cost_Price": 438750}
    assert ff._repair_price(card, line, typed) is None
    assert card.state["csp"] == 5850 and card.state["disc"] == 0
    assert typed and "flat-price SKU" in typed[0]


def test_a_price_the_form_already_shows_is_left_alone():
    card = _LiveCard(csp=1550, qty=10)
    typed: list[str] = []
    assert ff._repair_price(card, {"SKU": "X", "Quantity": 10, "Unit_Price": 1550}, typed) is None
    assert card.state["csp"] == 1550 and card.state["disc"] == 0.0 and typed == []


# --- free / token-price items and unusual discounts ------------------------------------------


class _SkuCard:
    """The bits of a SKU card that _fill_sku touches; the form's CSP and the typed values are recorded."""

    def ele(self, selector, timeout=0):
        noop = dict(click=lambda: None, input=lambda text, clear=False: None)
        if "sku-search-dropdown" in selector:
            return SimpleNamespace(eles=lambda css, timeout=0: [])
        if "skuCode" in selector:
            return SimpleNamespace(value="NMTB82123CM")
        return SimpleNamespace(value="", **noop)


def _fill(monkeypatch, line, csp):
    typed = {"csp": [], "discount": []}
    monkeypatch.setattr(ff, "_pick_sku", lambda *a, **k: SimpleNamespace(click=lambda: None))
    monkeypatch.setattr(ff, "_settled_csp", lambda card: csp)
    monkeypatch.setattr(ff, "_set_csp", lambda card, value: typed["csp"].append(value))
    monkeypatch.setattr(ff, "_set_discount", lambda card, value: typed["discount"].append(value))
    monkeypatch.setattr(ff.time, "sleep", lambda s: None)
    return ff._fill_sku(_SkuCard(), {"SKU": "NMTB82123CM", "Quantity": 25, **line}), typed


def test_a_one_rupee_item_is_entered_as_its_price_not_a_99_percent_discount(monkeypatch):
    warnings, typed = _fill(monkeypatch, {"Unit_Price": 1}, csp=900)
    assert typed == {"csp": [1.0], "discount": [0]}
    assert len(warnings) == 1 and warnings[0].startswith(ff.FREE_ITEM)


def test_a_zero_price_is_a_free_item_with_a_full_discount(monkeypatch):
    warnings, typed = _fill(monkeypatch, {"Unit_Price": 0.0}, csp=900)
    assert typed == {"csp": [], "discount": [100]}
    assert len(warnings) == 1 and warnings[0].startswith(ff.FREE_ITEM)


def test_an_unknown_price_is_not_taken_for_a_free_item(monkeypatch):
    warnings, typed = _fill(monkeypatch, {"Unit_Price": None}, csp=900)
    assert typed == {"csp": [], "discount": []} and warnings == []


def test_a_big_but_not_free_discount_is_flagged(monkeypatch):
    warnings, typed = _fill(monkeypatch, {"Unit_Price": 300}, csp=900)  # 66.667 %
    assert typed["discount"] == [66.667]
    assert len(warnings) == 1 and warnings[0].startswith(ff.UNUSUAL_DISCOUNT)


def test_an_ordinary_discount_and_a_party_style_discount_are_not_flagged(monkeypatch):
    warnings, typed = _fill(monkeypatch, {"Unit_Price": 585}, csp=900)  # 35 %
    assert typed["discount"] == [35.0] and warnings == []


def test_a_discount_given_by_the_source_above_the_limit_is_flagged(monkeypatch):
    warnings, typed = _fill(monkeypatch, {"Discount_Percent": 75}, csp=900)
    assert typed["discount"] == [75]
    assert len(warnings) == 1 and warnings[0].startswith(ff.UNUSUAL_DISCOUNT)


def test_a_free_line_is_checked_against_a_zero_total_and_repaired_with_a_full_discount():
    card = _LiveCard(csp=900, qty=25)
    line = {"SKU": "X", "Quantity": 25, "Unit_Price": 0.0, "Total_Cost_Price": 0.0}
    assert ff._price_problem(card, line) is not None  # the form still charges 900 x 25
    assert ff._repair_price(card, line, []) is None
    assert card.state["disc"] == 100


@pytest.mark.parametrize(
    "price_cell, product, expected",
    [
        ("FOC", "NM_PackingCube_Black_S4", 0.0),
        ("Free", "NM_PackingCube_Black_S4", 0.0),
        ("free of cost", "NM_PackingCube_Black_S4", 0.0),
        ("", "NM_PackingCube_Black_S4 ( Free with Stockholm S-3)", 0.0),
        ("", "NM_PackingCube_Black_S4", None),  # a blank price is unknown, not free
        ("1", "NM_PackingCube_Black_S4 ( Free with Stockholm S-3)", 1.0),  # a stated price wins
        ("", "NM_Carefree_Black_S3", None),  # "free" inside a name is not a free item
    ],
)
def test_the_python_reader_marks_free_rows_with_a_zero_price(price_cell, product, expected):
    from processing.order_extractor import _line_from_row

    line = _line_from_row(
        row=[product, "25", price_cell],
        row_index=1,
        mapping={"sku": 0, "quantity": 1, "unit_price": 2},
        evidence_type="priced_items",
        source_reference="t",
        timestamp=None,
        default_gt=None,
        default_status=None,
    )
    assert line is not None and line.unit_price == expected
