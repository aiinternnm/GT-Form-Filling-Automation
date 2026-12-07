"""Orders without a GT number (the form creates it) and real party selection."""

from __future__ import annotations

import pytest

import main as main_module
from automation import form_filler
from processing import gemini_extractor
from processing.models import GTOrder, OrderLine, ReconciledOrder
from processing.order_validator import OrderValidator
from processing.utils import is_real_gt


def _order(status: str, gt_number: str = "N/A", customer: str = "Harris") -> ReconciledOrder:
    line = OrderLine(SKU="NMH80423CS", Quantity=1, Unit_Price=1750, Total_Cost_Price=1750,
                     SKU_Description="NM_Nile_Black_20", GT_Number=gt_number)
    gt = GTOrder(gt_number=gt_number, order_lines=[line], total_quantity=1, total_price=1750)
    return ReconciledOrder(
        order_id="x", customer=customer, channel="GT", currency="INR", snapshots=[],
        final_snapshots=[], gt_orders=[gt], total_quantity=1, total_order_value=1750,
        order_status=status, reconciliation={}, source_files=[],
    )


# ---- GT number is optional --------------------------------------------------------


@pytest.mark.parametrize("value", ["N/A", "Unknown", "UNKNOWN", "", None, "GT-12"])
def test_placeholders_are_not_real_gts(value):
    assert not is_real_gt(value)


def test_real_gt_numbers():
    assert is_real_gt("GT161026A2R") and is_real_gt("gt011126a3")


@pytest.mark.parametrize("status", ["Unknown", "Pending approval", "Confirmed"])
def test_new_request_without_gt_needs_no_review_for_missing_gt_or_status(status):
    result = OrderValidator().validate(_order(status))
    assert result.checks["new_order_request"] is True
    assert not any("GT number" in e for e in result.errors)
    assert result.errors == []
    assert result.requires_manual_review is False


@pytest.mark.parametrize("status", ["Rejected", "On hold"])
def test_new_request_explicitly_rejected_or_on_hold_still_blocks(status):
    assert OrderValidator().validate(_order(status)).requires_manual_review is True


def test_order_with_real_gt_keeps_the_old_status_rule():
    assert OrderValidator().validate(_order("Pending approval", "GT161026A2R")).requires_manual_review
    assert not OrderValidator().validate(_order("Allocated", "GT161026A2R")).requires_manual_review


def test_missing_party_still_blocks():
    result = OrderValidator().validate(_order("Confirmed", customer="Unknown Customer"))
    assert result.requires_manual_review and any("Customer" in e for e in result.errors)


def test_unmatched_sku_still_blocks_a_new_request():
    order = _order("Confirmed")
    order.reconciliation["sku_resolution"] = [
        {"input": "Salzburg Black", "status": "ambiguous", "reason": "no size", "candidates": []}
    ]
    assert OrderValidator().validate(order).requires_manual_review


# ---- two different new orders are never "duplicates" -------------------------------


def test_new_orders_without_gt_are_all_queued(monkeypatch, tmp_path, capsys):
    import dataclasses

    filled: list[list] = []
    monkeypatch.setattr(form_filler, "fill_orders", lambda paths, **kw: filled.append(list(paths)) or [])
    records = []
    for name in ("Harris", "Amicus"):
        path = tmp_path / f"{name}.json"
        path.write_text("{}", encoding="utf-8")
        records.append({"output_file": str(path), "customer": name, "gt_numbers": ["N/A"],
                        "unit": f"{name}.mhtml", "validation": {"requires_manual_review": False}})
    settings = dataclasses.replace(main_module.get_settings(), form_dir=tmp_path / "form")
    main_module._fill_forms(records, fill_review=False, settings=settings)
    assert len(filled[0]) == 2
    assert "duplicate" not in capsys.readouterr().out.lower()


def test_same_real_gt_is_still_deduplicated(monkeypatch, tmp_path, capsys):
    import dataclasses

    filled: list[list] = []
    monkeypatch.setattr(form_filler, "fill_orders", lambda paths, **kw: filled.append(list(paths)) or [])
    records = []
    for name in ("a", "b"):
        path = tmp_path / f"{name}.json"
        path.write_text("{}", encoding="utf-8")
        records.append({"output_file": str(path), "customer": "X", "gt_numbers": ["GT161026A2R"],
                        "unit": f"{name}.pdf", "validation": {"requires_manual_review": False}})
    settings = dataclasses.replace(main_module.get_settings(), form_dir=tmp_path / "form")
    main_module._fill_forms(records, fill_review=False, settings=settings)
    assert len(filled[0]) == 1
    assert "duplicate" in capsys.readouterr().out.lower()


def test_gt_label():
    assert form_filler._gt_label({"gt_number": "GT161026A2R"}, 1) == "GT161026A2R"
    assert form_filler._gt_label({"gt_number": "N/A"}, 2) == "new order 2"
    assert form_filler._gt_label({}, 1) == "new order 1"


# ---- party name matching ------------------------------------------------------------

PARTIES = [
    "Test Party Name", "Harris", "Harris Mumbai", "Amicus Technology Private Limited",
    "Crossword Bookstores Pvt Ltd", "Vip Travel Parel", "Kemps Corner Stores",
]


@pytest.mark.parametrize(
    "customer, expected",
    [
        ("Harris Chandigarh", "Harris"),
        ("Harris", "Harris"),
        ("Amicus Technology Pvt Ltd", "Amicus Technology Private Limited"),
        ("Crossword BookStore Pvt Ltd", "Crossword Bookstores Pvt Ltd"),
        ("VIP Travel (Parel)", "Vip Travel Parel"),
    ],
)
def test_best_party_picks_the_clear_match(customer, expected):
    name, _ = form_filler.best_party(customer, PARTIES)
    assert name == expected


def test_unknown_customer_matches_nothing():
    name, ranked = form_filler.best_party("Zenith Gifts LLP", PARTIES)
    assert name is None and ranked


def test_two_equally_good_parties_are_not_guessed():
    name, _ = form_filler.best_party("Crossword", ["Crossword Mumbai", "Crossword Chennai"])
    assert name is None


def test_tolerates_spacing_differences():
    assert form_filler.party_match_score("Kempscorner", "Kemps Corner") >= form_filler.PARTY_MIN_SCORE
    name, _ = form_filler.best_party("Kemps Corner Stores", ["Kempscorner Stores", "Other"])
    assert name == "Kempscorner Stores"
    # but a different word is still a different party
    assert form_filler.best_party("Harris Mumbai", ["Harris Delhi", "Harris Pune"])[0] is None


def test_party_queries_go_from_full_to_short():
    assert form_filler._party_queries("Crossword BookStore Pvt Ltd (Kempscorner Mumbai)") == [
        "Crossword BookStore Pvt Ltd", "Crossword BookStore", "Crossword",
    ]


# ---- driving the form's party box with a fake page ------------------------------------


class _Item:
    def __init__(self, text, log):
        self.text, self._log = text, log

    def click(self):
        self._log.append(self.text)


class _Box:
    def __init__(self):
        self.typed = ""

    def click(self):
        pass

    def input(self, text, clear=False):
        self.typed = text


class _Dropdown:
    def __init__(self, box, parties, log):
        self.box, self.parties, self.log = box, parties, log

    def eles(self, css, timeout=0):
        needle = self.box.typed.lower()
        return [_Item(p, self.log) for p in self.parties if needle in p.lower()]


class _Ctx:
    def __init__(self, parties):
        self.clicks: list[str] = []
        self.box = _Box()
        self.dropdown = _Dropdown(self.box, parties, self.clicks)

    def run_js(self, script):
        return True

    def ele(self, locator, timeout=0):
        return self.box if locator == form_filler.PARTY_INPUT else self.dropdown


@pytest.fixture
def fast(monkeypatch):
    monkeypatch.setattr(form_filler.time, "sleep", lambda s: None)


def test_select_party_clicks_the_matching_suggestion(fast, monkeypatch):
    monkeypatch.setattr(form_filler, "PARTY_MODE", "match")
    ctx = _Ctx(PARTIES)
    chosen = form_filler._select_party(ctx, "Amicus Technology Pvt Ltd")
    assert chosen == "Amicus Technology Private Limited"
    assert ctx.clicks == ["Amicus Technology Private Limited"]


def test_select_party_falls_back_to_shorter_search_text(fast, monkeypatch):
    monkeypatch.setattr(form_filler, "PARTY_MODE", "match")
    ctx = _Ctx(PARTIES)
    # the full text finds nothing in the list; "Harris" does
    assert form_filler._select_party(ctx, "Harris Chandigarh") == "Harris"


def test_select_party_fails_clearly_when_no_party_matches(fast, monkeypatch):
    monkeypatch.setattr(form_filler, "PARTY_MODE", "match")
    ctx = _Ctx(PARTIES)
    with pytest.raises(form_filler.FormFillError) as err:
        form_filler._select_party(ctx, "Zenith Gifts LLP")
    assert "Zenith Gifts LLP" in str(err.value) and "GT_PARTY_MODE=test" in str(err.value)
    assert ctx.clicks == []  # nothing was picked


def test_test_mode_keeps_the_placeholder_party(fast, monkeypatch):
    monkeypatch.setattr(form_filler, "PARTY_MODE", "test")
    ctx = _Ctx(PARTIES)
    assert form_filler._select_party(ctx, "Harris") == "Test Party Name"


# ---- matching against the form's full party list + aliases ----------------------------

import json  # noqa: E402

FORM_PARTIES = [
    "CROSSWORD BOOKSTORES PRIVATE LIMITED", "Harris", "M/S NEW GLOBUS MARKETING",
    "Sri Globus Marketing", "VIP Travel (Parel)", "Test Party Name",
]


class _ListCtx(_Ctx):
    """A page that exposes window.allParties like the real form."""

    def __init__(self, parties):
        super().__init__(parties)
        self.names = parties

    def run_js(self, script):
        return json.dumps(self.names) if "JSON.stringify" in script else True


@pytest.fixture
def no_aliases(monkeypatch, tmp_path):
    monkeypatch.setattr(form_filler, "PARTY_ALIASES_PATH", tmp_path / "none.json")
    monkeypatch.setattr(form_filler, "PARTY_MODE", "match")


def test_party_is_matched_in_the_full_list(fast, no_aliases):
    ctx = _ListCtx(FORM_PARTIES)
    assert form_filler._select_party(ctx, "Crossword BookStore Pvt Ltd") == (
        "CROSSWORD BOOKSTORES PRIVATE LIMITED"
    )
    assert ctx.clicks == ["CROSSWORD BOOKSTORES PRIVATE LIMITED"]
    assert form_filler._select_party(_ListCtx(FORM_PARTIES), "Harris Chandigarh") == "Harris"


def test_missing_party_error_lists_closest_and_how_many_were_checked(fast, no_aliases):
    ctx = _ListCtx(FORM_PARTIES)
    with pytest.raises(form_filler.FormFillError) as err:
        form_filler._select_party(ctx, "Amicus Technology Pvt Ltd")
    message = str(err.value)
    assert "checked 6 parties" in message
    assert "party_aliases.json" in message and "GT_PARTY_MODE=test" in message
    assert ctx.clicks == []


def test_alias_maps_a_customer_to_an_exact_form_party(fast, monkeypatch, tmp_path):
    aliases = tmp_path / "aliases.json"
    aliases.write_text(json.dumps({
        "_help": "ignored", "Amicus Technology Pvt Ltd": "sri globus marketing",
    }), encoding="utf-8")
    monkeypatch.setattr(form_filler, "PARTY_ALIASES_PATH", aliases)
    monkeypatch.setattr(form_filler, "PARTY_MODE", "match")
    ctx = _ListCtx(FORM_PARTIES)
    assert form_filler._select_party(ctx, "AMICUS technology PVT. ltd") == "Sri Globus Marketing"


def test_alias_to_a_party_the_form_does_not_have_is_an_error(fast, monkeypatch, tmp_path):
    aliases = tmp_path / "aliases.json"
    aliases.write_text(json.dumps({"Amicus": "Nonexistent Party"}), encoding="utf-8")
    monkeypatch.setattr(form_filler, "PARTY_ALIASES_PATH", aliases)
    monkeypatch.setattr(form_filler, "PARTY_MODE", "match")
    with pytest.raises(form_filler.FormFillError, match="no party with that name"):
        form_filler._select_party(_ListCtx(FORM_PARTIES), "Amicus")


def test_load_party_aliases_handles_missing_and_broken_files(tmp_path):
    assert form_filler.load_party_aliases(tmp_path / "missing.json") == {}
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    assert form_filler.load_party_aliases(broken) == {}
    ok = tmp_path / "ok.json"
    ok.write_text(json.dumps({"_x": "c", "A  B": "Party"}), encoding="utf-8")
    assert form_filler.load_party_aliases(ok) == {"a b": "Party"}


def test_real_alias_file_is_valid_json_with_only_string_values():
    aliases = json.loads(form_filler.PARTY_ALIASES_PATH.read_text(encoding="utf-8"))
    assert all(isinstance(v, str) for v in aliases.values())


# ---- failed/<reason>/ folders and refiling form-fill failures --------------------------


def _settings(tmp_path):
    import dataclasses

    return dataclasses.replace(
        main_module.get_settings(),
        processed_dir=tmp_path / "processed",
        failed_dir=tmp_path / "failed",
        form_dir=tmp_path / "form",
    )


def test_each_failure_kind_gets_its_own_reason_folder(tmp_path):
    settings = _settings(tmp_path)
    scan = tmp_path / "scan"
    scan.mkdir()
    for name in ("bad.pdf", "empty.mhtml", "notes.txt", "clash.mhtml", "mail.mhtml", "att.xlsx"):
        (scan / name).write_text("x", encoding="utf-8")
    records = [
        {"relative_path": "bad.pdf", "status": "failed", "error": "corrupt"},
        {"relative_path": "empty.mhtml", "status": "parsed"},
        {"relative_path": "clash.mhtml", "status": "parsed"},
        {"relative_path": "mail.mhtml", "status": "parsed"},
        {"relative_path": "att.xlsx", "status": "parsed"},
    ]
    main_module._finalize_files(
        settings, scan, records,
        {"bad.pdf": False, "empty.mhtml": False, "clash.mhtml": False,
         "mail.mhtml": False, "att.xlsx": False},
        "run_1",
        reasons={"clash.mhtml": "Gemini and Python disagree"},
        hints={"mail.mhtml": "attachments missing", "att.xlsx": "attachments missing"},
    )
    failed = tmp_path / "failed"
    assert (failed / "parse_error" / "run_1" / "bad.pdf.error.txt").exists()
    assert (failed / "no_order_found" / "run_1" / "empty.mhtml.error.txt").exists()
    assert (failed / "unsupported_file" / "run_1" / "notes.txt.error.txt").exists()
    assert (failed / "gemini_python_clash" / "run_1" / "clash.mhtml.error.txt").exists()
    # the email and its attachment stay together
    assert (failed / "missing_attachments" / "run_1" / "mail.mhtml").exists()
    assert (failed / "missing_attachments" / "run_1" / "att.xlsx").exists()


def test_form_failure_moves_the_files_from_processed_to_failed(tmp_path, caplog):
    settings = _settings(tmp_path)
    scan = tmp_path / "scan"
    scan.mkdir()
    (scan / "amicus.mhtml").write_text("x", encoding="utf-8")
    filed = main_module._finalize_files(
        settings, scan, [{"relative_path": "amicus.mhtml", "status": "parsed"}],
        {"amicus.mhtml": True}, "run_1",
    )
    assert filed["amicus.mhtml"].exists()
    unit = main_module.Unit("amicus.mhtml", ["amicus.mhtml"], [], [])
    record = {"unit": "amicus.mhtml", "output_file": "gemini/orders/amicus.json"}
    main_module._refile_fill_failures(
        settings, [unit], filed,
        [(record, "party_not_in_form", "No party in the form clearly matches 'Amicus'.")],
        "run_1",
    )
    assert not filed["amicus.mhtml"].exists()
    moved = tmp_path / "failed" / "party_not_in_form" / "run_1" / "amicus.mhtml"
    assert moved.exists()
    text = moved.with_name("amicus.mhtml.error.txt").read_text("utf-8")
    assert "No party in the form" in text and "fill_form.py" in text and "amicus.json" in text


def test_fill_forms_reports_failures_with_a_reason_folder(monkeypatch, tmp_path):
    def fake_fill(paths, **_):
        return [
            form_filler.FillResult(str(paths[0]), False, 0,
                                   error="No party in the form clearly matches 'Amicus' (checked 5)."),
            form_filler.FillResult(str(paths[1]), True, 1, preview_open=True, tab_number=2),
        ]

    monkeypatch.setattr(form_filler, "fill_orders", fake_fill)
    records = []
    for name in ("a", "b"):
        path = tmp_path / f"{name}.json"
        path.write_text("{}", encoding="utf-8")
        records.append({"output_file": str(path), "customer": name, "gt_numbers": ["N/A"],
                        "unit": f"{name}.mhtml", "validation": {"requires_manual_review": False}})
    records.append({"output_file": str(tmp_path / "c.json"), "customer": "c", "gt_numbers": [],
                    "unit": "c.mhtml",
                    "validation": {"requires_manual_review": True, "errors": ["bad qty"]}})
    import dataclasses

    settings = dataclasses.replace(main_module.get_settings(), form_dir=tmp_path / "form")
    failures = main_module._fill_forms(records, fill_review=False, settings=settings)
    assert [(r["unit"], cat) for r, cat, _ in failures] == [
        ("c.mhtml", "needs_manual_review"), ("a.mhtml", "party_not_in_form"),
    ]
    assert "bad qty" in failures[0][2]
    assert {cat for _, cat, _ in failures} <= set(main_module.FAILURE_REASONS)


# ---- customer code required by the form + odd statuses from Gemini -----------------------


def test_required_customer_code_is_read_from_the_forms_message():
    msg = ("Please fix:\n\nShipment 1: Customer Code is required for Crossword orders - enter the "
           "store's Vinculum customer code (CROSSWORD BOOKSTORES PRIVATE LIMITED = 1004544)")
    assert form_filler._required_customer_code([msg]) == "1004544"
    assert form_filler._required_customer_code(["Quantity missing"]) is None
    assert form_filler._required_customer_code([]) is None


def test_customer_code_is_typed_into_every_shipment(monkeypatch):
    typed = []

    class Box:
        def click(self): pass
        def input(self, value, clear=False): typed.append(value)

    class Block:
        def ele(self, css, timeout=0):
            return Box() if css == 'css:input[placeholder^="e.g."]' else None

    class Ctx:
        def eles(self, css, timeout=0):
            return [Block(), Block()] if css == "css:.shipment-block" else []

    assert form_filler._fill_customer_codes(Ctx(), "1004544") == 2
    assert typed == ["1004544", "1004544"]


def test_odd_gemini_status_is_normalised_not_a_schema_error():
    result = gemini_extractor.GResult(orders=[gemini_extractor.GOrder(
        customer="Amicus", gts=[gemini_extractor.GGT(
            gt_number="N/A", status=":pending",
            lines=[gemini_extractor.GLine(sku="NMH1", quantity=1, unit_price=10, status=":pending")])])])
    order = gemini_extractor.to_reconciled_orders(result, [])[0]
    assert order.gt_orders[0].order_lines[0].line_status == "Pending approval"
    assert order.gt_orders[0].status == "Pending approval"


def test_confirm_override_keeps_the_typed_address_but_accepts_other_confirms():
    scripts = []

    class Ctx:
        def run_js(self, script):
            scripts.append(script)

    form_filler._capture_dialogs(Ctx())
    js = scripts[0]
    assert "Replace this Delivery Address" in js and "return !/Replace this Delivery Address/i" in js
