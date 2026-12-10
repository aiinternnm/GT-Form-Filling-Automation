"""Python extractor readiness: the failures of the 2026-12-04 run, each with a test.

* system emails that repeat the order per warehouse were double counted
* a table running over a page break lost its second half
* PO sheets with other column names (Model / Qty / Rate / Value) were not recognised
* 'S-3' set names did not match the master list
* Gmail emails printed to PDF were never linked to their attachments
* customers named only in the email text, one-line orders, non-order paperwork
* Gemini quota errors were retried for minutes; a dead Gemini stalled the whole run
* a shipment without a delivery address was sent to the form anyway
"""

from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

import main as main_module
from automation import form_filler
from processing import gemini_extractor, parties
from processing.attachments import extract_attachment_refs_from_text, link_attachments
from processing.models import EmailMessage, ExtractedDocument, ExtractedTable
from processing.non_orders import classify_non_order
from processing.order_extractor import (
    OrderExtractor,
    analyse_table,
    merge_continuations,
    split_breakdowns,
)
from processing.order_reconciler import OrderReconciler
from processing.order_validator import OrderValidator
from processing.sku_catalog import CatalogEntry, SkuCatalog, _entry_tokens
from processing.text_orders import parse_text_order_lines


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _table(rows, headers=None, ref="t"):
    return ExtractedTable(rows=rows, headers=headers or [], source_reference=ref)


def _document(text, tables, name="mail.pdf", file_type="pdf"):
    doc = ExtractedDocument(
        path=Path(name), file_type=file_type, text=text, tables=list(tables), source_id=name,
        metadata={"relative_path": name},
    )
    doc.messages.append(
        EmailMessage(
            index=0, sender="", recipients=[], cc=[], timestamp=None, subject=name, body=text,
            tables=list(tables), source_reference=f"{name}#document",
        )
    )
    return doc


SYSTEM_TEXT = (
    "GT Order Ready for Processing Order created by: x@y.com GT Base: GT271126A4R "
    "GT Final: GT271126A4R Party: Sri Globus Marketing Delivery Date: 04-Dec-2026 Channel: GT "
    "Delivery Address: 1 Main Road, Hyderabad Contact: Srinivas (9885155503) "
    "Status: Auto-approved Order Items Total: Qty 5 | \u20b9 4,250"
)
MAIN_HEADERS = ["SKU", "Description", "Qty", "MRP", "CSP", "Disc%", "Value"]


def _main_rows():
    return [
        [f"NMB9000{i}FM", f"NM_Item_{i}", "1", "\u20b9 3,499", "\u20b9 850", "0%", "\u20b9 850"]
        for i in range(1, 6)
    ]


def _punching_tables():
    headers = ["#", "SKU", "SKU name", "Qty", "Unit price", "Line value"]
    first = _table(
        [["1", "NMB90001FM", "NM_Item_1", "1", "\u20b9850.00", "\u20b9850.00"],
         ["2", "NMB90002FM", "NM_Item_2", "1", "\u20b9850.00", "\u20b9850.00"],
         ["3", "NMB90003FM", "NM_Item_3", "1", "\u20b9850.00", "\u20b9850.00"],
         ["Total", "", "", "3", "\u2014", "\u20b92,550.00"]],
        headers, "split-1",
    )
    second = _table(
        [["1", "NMB90004FM", "NM_Item_4", "1", "\u20b9850.00", "\u20b9850.00"],
         ["2", "NMB90005FM", "NM_Item_5", "1", "\u20b9850.00", "\u20b9850.00"],
         ["Total", "", "", "2", "\u2014", "\u20b91,700.00"]],
        headers, "split-2",
    )
    return [first, second]


# ---------------------------------------------------------------------------
# P1/P2: double counting and page-break continuation
# ---------------------------------------------------------------------------


def test_warehouse_split_tables_are_not_counted_twice():
    tables = [_table(_main_rows(), MAIN_HEADERS, "main"), *_punching_tables()]
    snapshots = OrderExtractor().extract(_document(SYSTEM_TEXT, tables))
    assert len(snapshots) == 1
    lines = snapshots[0].lines
    assert len(lines) == 5
    assert sum(line.quantity for line in lines) == 5
    assert snapshots[0].total_quantity == 5


def test_split_breakdowns_keeps_real_second_tables():
    a = analyse_table(_table([["NMB1", "NM_A", "2", "10"]], ["SKU", "Description", "Qty", "CSP"]))
    b = analyse_table(_table([["NMB2", "NM_B", "1", "10"]], ["SKU", "Description", "Qty", "CSP"]))
    kept, breakdowns = split_breakdowns([a, b])
    assert len(kept) == 2 and not breakdowns  # different SKUs: both are real order tables
    same = analyse_table(_table([["NMB1", "NM_A", "5", "10"]], ["SKU", "Description", "Qty", "CSP"]))
    kept, breakdowns = split_breakdowns([a, same])
    assert len(kept) == 2 and not breakdowns  # a larger quantity is not a breakdown


def test_exact_unit_prices_of_the_split_tables_refine_rounded_values():
    rows = [["NMB90001FM", "NM_Item_1", "1", "\u20b9 3,499", "\u20b9 1,299", "28%", "\u20b9 935"]]
    split = _table(
        [["1", "NMB90001FM", "NM_Item_1", "1", "\u20b9935.28", "\u20b9935.28"]],
        ["#", "SKU", "SKU name", "Qty", "Unit price", "Line value"], "split",
    )
    snapshots = OrderExtractor().extract(
        _document(SYSTEM_TEXT, [_table(rows, MAIN_HEADERS, "main"), split])
    )
    line = snapshots[0].lines[0]
    assert (line.unit_price, line.value) == (935.28, 935.28)


def test_table_over_a_page_break_is_continued_not_dropped():
    first = _table(_main_rows()[:3], MAIN_HEADERS, "p1")
    rest = _table(_main_rows()[3:], [], "p2")  # headerless continuation on the next page
    assert analyse_table(rest) is None
    merged = merge_continuations([first, rest])
    assert merged[1].headers == MAIN_HEADERS
    snapshots = OrderExtractor().extract(_document(SYSTEM_TEXT, [first, rest]))
    assert len(snapshots[0].lines) == 5


def test_unrelated_headerless_table_is_not_merged():
    first = _table(_main_rows(), MAIN_HEADERS, "p1")
    other = _table([["GT no", "GT271126A4R"], ["Party", "Sri Globus Marketing"]], [], "kv")
    assert merge_continuations([first, other])[1].headers == []


def test_customer_code_party_and_total_of_a_system_pdf_are_kept():
    kv = _table(
        [["GT no", "GT271126A4R"], ["Party", "Sri Globus Marketing"], ["Customer code", "1000558"]],
        [], "kv",
    )
    doc = _document(SYSTEM_TEXT, [_table(_main_rows(), MAIN_HEADERS, "main"), kv])
    snapshots = OrderExtractor().extract(doc)
    assert snapshots[0].metadata["customer_code"] == "1000558"
    orders = OrderReconciler().reconcile(snapshots, [doc])
    assert orders[0].gt_orders[0].customer_code == "1000558"
    assert orders[0].source_total_quantity == 5 and orders[0].total_quantity == 5


# ---------------------------------------------------------------------------
# P3: other column names, totals rows, guessed columns
# ---------------------------------------------------------------------------


NEXUS_ROWS = [
    ["NM_Shibuya_Black_S-3", "30", "6250", "187500"],
    ["NM_Backbay_Black_20", "5", "1550", "7750"],
]


@pytest.mark.parametrize("totals_row", [["35", "195250"], ["", "", "35", "195250"], ["Total", "35", "", "195250"]])
def test_model_qty_rate_value_sheet_is_read_and_totals_row_is_not_a_line(totals_row):
    table = _table([*NEXUS_ROWS, totals_row], ["Model", "Qty", "Rate", "Value"])
    analysis = analyse_table(table)
    assert analysis is not None and not analysis.inferred
    snapshots = OrderExtractor().extract(_document("PO", [table], "po.xlsx", "xlsx"))
    assert [(l.sku, l.quantity, l.unit_price) for l in snapshots[0].lines] == [
        ("NM_Shibuya_Black_S-3", 30, 6250),
        ("NM_Backbay_Black_20", 5, 1550),
    ]
    assert snapshots[0].total_quantity == 35 and snapshots[0].total_value == 195250


def test_unknown_headers_are_guessed_from_content_and_flagged():
    table = _table(
        [["NMH80353CS", "5", "x"], ["NMH80263CS", "10", "y"]], ["Foo", "Bar", "Baz"]
    )
    analysis = analyse_table(table)
    assert analysis is not None and analysis.inferred
    snapshots = OrderExtractor().extract(_document("PO", [table], "po.xlsx", "xlsx"))
    assert snapshots[0].metadata["columns_inferred"] is True
    orders = OrderReconciler().reconcile(snapshots, [])
    assert orders[0].requires_manual_review_hint  # a guess is never trusted blindly


def test_nothing_is_guessed_when_no_column_looks_like_products():
    table = _table([["Delhi", "5"], ["Mumbai", "10"]], ["Foo", "Bar"])
    assert analyse_table(table) is None


# ---------------------------------------------------------------------------
# new requests: review hint, sentences
# ---------------------------------------------------------------------------


def test_new_request_with_customer_is_not_flagged_for_its_unknown_status():
    table = _table([["NMH80353CS", "5", "1550", "7750"]], ["SKU", "Qty", "Rate", "Value"])
    doc = _document("PO Nexus", [table], "po.xlsx", "xlsx")
    snapshots = OrderExtractor().extract(doc)
    for snapshot in snapshots:
        snapshot.party = "Nexus Stores"
    order = OrderReconciler().reconcile(snapshots, [doc])[0]
    assert not order.requires_manual_review_hint
    assert OrderValidator().validate(order).checks["new_order_request"] is True


def test_sentence_order_becomes_a_guessed_python_order():
    doc = _document(
        "Dear Amit\nPlease process the below B2B order\nGinza pro Blue 65 nos @3250/- per piece.\n"
        "To Rajendra Luggage World Bangalore.",
        [], "mail.eml", "eml",
    )
    snapshots = OrderExtractor().extract(doc)
    assert snapshots[0].metadata["text_parsed"] is True
    line = snapshots[0].lines[0]
    assert (line.sku, line.quantity, line.unit_price) == ("Ginza pro Blue", 65, 3250)
    assert OrderReconciler().reconcile(snapshots, [doc])[0].requires_manual_review_hint


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Ginza pro Blue 65 nos @3250/- per piece.", [("Ginza pro Blue", 65, 3250)]),
        ("20 pcs Nile Blk @ Rs 1,550", [("Nile Blk", 20, 1550)]),
        ("Please send 10 sets of Salzburg 44L Cabin Bags", [("Salzburg 44L Cabin Bags", 10, None)]),
        ("1. Cairo Teal 24 inch - 5 pcs rate 2100", [("Cairo Teal 24 inch", 5, 2100)]),
        ("2 messages\n6 attachments\nMob: (91) 9833686264\n5th floor, MGM building\nbill a minimum of 7000 per set", []),
        ("Kindly process 30 nos.", []),
        ("Nile Blk 5 nos @ 100\nNile Blk 5 nos @ 100", [("Nile Blk", 5, 100)]),  # quoted twice
    ],
)
def test_text_order_lines(text, expected):
    found = [(l.product, l.quantity, l.unit_price) for l in parse_text_order_lines(text)]
    assert found == expected


# ---------------------------------------------------------------------------
# SKU master list: S-3, exact description, _REG duplicates
# ---------------------------------------------------------------------------


def _catalog(rows):
    entries = []
    for sku, description in rows:
        tokens, core, size, virtual = _entry_tokens(description)
        entries.append(CatalogEntry(sku, description, size, tokens, core, virtual=virtual))
    return SkuCatalog(entries)


def test_s_dash_3_names_match_the_catalogue_set_names():
    catalog = _catalog([
        ("NMHN80233CSML", "NM_Shibuya_Black_S3"),
        ("NMHN80233CSML_REG", "NM_Shibuya_Black_S3"),
        ("NMHN802358FSML", "NM_Shibuya_NavyBlue_S3"),
        ("NMH80353CS", "NM_Backbay_Black_20"),
    ])
    for text, sku in [
        ("NM_Shibuya_Black_S-3", "NMHN80233CSML"),   # exact description, '-' in S-3, _REG twin ignored
        ("NM_Shibuya_NavyBlue_S-3", "NMHN802358FSML"),
        ("Shibuya Black S 3", "NMHN80233CSML"),
        ("NM_Backbay_Black_20", "NMH80353CS"),
    ]:
        result = catalog.resolve(text)
        assert result.ok and result.sku == sku, (text, result)


def test_two_different_skus_with_the_same_words_stay_ambiguous():
    catalog = _catalog([("NMA1", "NM_Cairo_Blue_20"), ("NMB2", "NM_Cairo_Blue_20")])
    assert catalog.resolve("NM_Cairo_Blue_20").status == "ambiguous"


# ---------------------------------------------------------------------------
# Gmail PDF prints: attachments, customers, non-orders
# ---------------------------------------------------------------------------

GMAIL_PDF_TEXT = """12/4/26, 2:56 PM Mail - PO Nexus 27th Nov.
Pl process the attached PO on top priority.
Po Nexus 27th nov.xlsx
11K
6 attachments
image001.png
45K
Mob 12
5th floor
"""


def test_attachment_names_are_read_from_a_pdf_printed_email():
    assert extract_attachment_refs_from_text(GMAIL_PDF_TEXT) == ["Po Nexus 27th nov.xlsx", "image001.png"]


def test_pdf_printed_email_is_linked_to_its_excel_despite_browser_rename():
    email = ExtractedDocument(
        path=Path("mail.pdf"), file_type="pdf", text="",
        metadata={"relative_path": "mail.pdf",
                  "referenced_attachments": extract_attachment_refs_from_text(GMAIL_PDF_TEXT)},
    )
    sheet = ExtractedDocument(path=Path("Po Nexus 27th nov (1).xlsx"), file_type="xlsx", text="",
                              metadata={"relative_path": "Po Nexus 27th nov (1).xlsx"})
    link = link_attachments([email, sheet])[0]
    assert [d.path.name for d in link.attached] == ["Po Nexus 27th nov (1).xlsx"]
    assert link.missing == []


def test_party_found_in_email_text_matches_typos_and_stays_unique():
    names = {n: n for n in [
        "Rajendra Luggage World", "Rajendra Traders", "SHIVAM BAG HOUSE", "Harris",
        "Luggage World (Palladium Ahmedabad)", "Bag House",
    ]}
    find = lambda text: parties.find_party_in_text(text, names)  # noqa: E731
    assert find("To Rajendra Luggagge World Bangalore.") == "Rajendra Luggage World"
    assert find("Please bill Harris Chandigarh") == "Harris"
    assert find("PO from Rajendra") is None            # Luggage World and Traders both fit one word: ambiguous
    assert find("send to the bag house in delhi") is None  # generic words are no customer
    assert find("nothing relevant here") is None


def test_party_list_is_cached_and_aliases_count(tmp_path):
    path = tmp_path / "pl.json"
    assert parties.save_party_list(["B Co", "A Co", "A Co", " "], path) == path
    assert parties.load_party_list(path) == ["A Co", "B Co"]
    assert parties.save_party_list([], path) is None
    assert parties.load_party_list(tmp_path / "missing.json") == []


def _unit_docs(name, text, file_type="pdf", tables=()):
    return [_document(text, list(tables), name, file_type)]


def test_ledger_paperwork_and_stock_transfers_are_not_orders():
    ledger = _unit_docs("New Ledger Requisition_Shivam.pdf",
                        "Please open its ledger. GST Certificate and 2 Cancelled Cheque enclosed.")
    verdict = classify_non_order(ledger, has_order_lines=False, has_real_gt=False)
    assert verdict and verdict.category == "not_an_order"

    transfer = _unit_docs("po for palladium stock transfer 01-12-26.pdf", "Please process the po.")
    verdict = classify_non_order(transfer, has_order_lines=True, has_real_gt=False)
    assert verdict and verdict.category == "stock_transfer"

    sto_sheet = _unit_docs(
        "po.xlsx", "x", "xlsx",
        [_table([["H1", "E1", "A", "B", "Allocated", "NMX", "d", "1"]],
                ["STO No", "Ext.STO No", "Origin Site", "Destination Site", "Line Status",
                 "SKU Code", "Sku Desc.", "Transfer Qty"])],
    )
    assert classify_non_order(sto_sheet, has_order_lines=True, has_real_gt=False).category == "stock_transfer"


def test_real_orders_are_never_classified_as_non_orders():
    mentions = _unit_docs("mail.eml", "New ledger needed. Also send 20 pcs Nile Blk @ 1550.", "eml")
    assert classify_non_order(mentions, has_order_lines=False, has_real_gt=False) is None
    with_lines = _unit_docs("ledger.pdf", "ledger creation", "pdf")
    assert classify_non_order(with_lines, has_order_lines=True, has_real_gt=False) is None
    gt_order = _unit_docs("GT Order Created GT161026A2R stock transfer.pdf", "x")
    assert classify_non_order(gt_order, has_order_lines=True, has_real_gt=True) is None


def test_finalize_files_uses_the_folder_of_a_not_order_verdict(tmp_path):
    import dataclasses

    settings = dataclasses.replace(
        main_module.get_settings(), processed_dir=tmp_path / "processed", failed_dir=tmp_path / "failed"
    )
    scan = tmp_path / "scan"
    scan.mkdir()
    (scan / "ledger.pdf").write_text("x", encoding="utf-8")
    main_module._finalize_files(
        settings, scan, [{"relative_path": "ledger.pdf", "status": "parsed"}], {"ledger.pdf": False}, "run_1",
        hints={"ledger.pdf": "The email lists attachment(s) that were not supplied: a.pdf."},
        reasons={"ledger.pdf": ("not_an_order", "Customer paperwork, nothing ordered.")},
    )
    error = (tmp_path / "failed" / "not_an_order" / "run_1" / "ledger.pdf.error.txt").read_text("utf-8")
    assert "paperwork" in error and "not supplied" not in error


# ---------------------------------------------------------------------------
# Python's own mistakes are not held against Gemini
# ---------------------------------------------------------------------------


def test_python_order_that_does_not_add_up_is_not_a_second_opinion(tmp_path, monkeypatch):
    from test_cross_check import _gemini_that_disagrees, _run

    monkeypatch.setattr(gemini_extractor, "extract_orders", _gemini_that_disagrees)
    monkeypatch.setattr(main_module, "_self_consistent", lambda validation: False)
    _, report = _run(tmp_path, monkeypatch)

    assert report["gemini"]["units_clashed"] == []
    assert len(report["gemini"]["units_python_discarded"]) == 2
    assert all(
        [o["extractor"] for o in u["orders_filled_from"]] == ["gemini"] for u in report["units"]
    )


def test_self_consistent_looks_only_at_the_totals_checks():
    class V:
        def __init__(self, **checks):
            self.checks = checks

    assert main_module._self_consistent(V(line_totals_reconcile=True, source_totals_reconcile=True))
    assert not main_module._self_consistent(V(source_quantity_reconcile=False))
    assert main_module._self_consistent(V(customer_identified=False, skus_in_master_list=False))


# ---------------------------------------------------------------------------
# Gemini: quota errors, circuit breaker
# ---------------------------------------------------------------------------


class _FakeGenai:
    def __init__(self, error: str):
        self.calls: list[str] = []
        outer = self

        class Models:
            def generate_content(self, model, contents, config):
                outer.calls.append(model)
                raise RuntimeError(error)

        class Client:
            def __init__(self, **_):
                self.models = Models()

        self.Client = Client
        self.types = types.SimpleNamespace(
            HttpOptions=lambda **kw: kw,
            GenerateContentConfig=lambda **kw: kw,
            ThinkingConfig=lambda **kw: kw,
            Part=types.SimpleNamespace(from_bytes=lambda **kw: kw),
        )


def _install_fake_genai(monkeypatch, error):
    import google

    fake = _FakeGenai(error)
    module = types.ModuleType("google.genai")
    module.Client = fake.Client
    module.types = fake.types
    monkeypatch.setitem(sys.modules, "google.genai", module)
    monkeypatch.setitem(sys.modules, "google.genai.types", fake.types)
    monkeypatch.setattr(google, "genai", module, raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "test")
    monkeypatch.setattr(gemini_extractor.time, "sleep", lambda s: None)
    return fake


def _doc():
    return ExtractedDocument(path=Path("a.eml"), file_type="eml", text="x", metadata={})


def test_quota_error_is_not_retried_on_the_same_model(monkeypatch):
    fake = _install_fake_genai(monkeypatch, "429 RESOURCE_EXHAUSTED. You exceeded your current quota")
    with pytest.raises(gemini_extractor.GeminiUnavailable):
        gemini_extractor.call_gemini([_doc()], raw_dir=None)
    assert len(fake.calls) == 3  # one call per model, no retries


def test_overload_error_is_still_retried(monkeypatch):
    fake = _install_fake_genai(monkeypatch, "503 UNAVAILABLE. high demand")
    with pytest.raises(gemini_extractor.GeminiUnavailable):
        gemini_extractor.call_gemini([_doc()], raw_dir=None)
    assert len(fake.calls) == 9  # 3 models x (1 try + 2 retries)


def test_circuit_breaker_stops_calling_gemini_after_repeated_failures(monkeypatch):
    fake = _install_fake_genai(monkeypatch, "503 UNAVAILABLE")
    gemini_extractor.reset_circuit()
    try:
        for _ in range(gemini_extractor.FAILURE_LIMIT):
            with pytest.raises(gemini_extractor.GeminiUnavailable):
                gemini_extractor.extract_orders([_doc()], raw_dir=None)
        calls_before = len(fake.calls)
        assert gemini_extractor.circuit_open()
        with pytest.raises(gemini_extractor.GeminiUnavailable, match="skipped"):
            gemini_extractor.extract_orders([_doc()], raw_dir=None)
        assert len(fake.calls) == calls_before  # no further network calls
    finally:
        gemini_extractor.reset_circuit()
    assert not gemini_extractor.circuit_open()


def test_missing_api_key_does_not_trip_the_breaker(monkeypatch):
    monkeypatch.setattr(gemini_extractor, "api_key_slots", lambda: [])
    gemini_extractor.reset_circuit()
    for _ in range(gemini_extractor.FAILURE_LIMIT + 1):
        with pytest.raises(gemini_extractor.GeminiUnavailable, match="not set"):
            gemini_extractor.extract_orders([_doc()], raw_dir=None)
    assert not gemini_extractor.circuit_open()


def test_gemini_customer_code_reaches_the_order():
    result = gemini_extractor.GResult(orders=[gemini_extractor.GOrder(
        customer="Sri Globus Marketing",
        gts=[gemini_extractor.GGT(gt_number="GT271126A4R", customer_code="1000558",
                                  lines=[gemini_extractor.GLine(sku="NMB1", quantity=1, unit_price=10)])])])
    order = gemini_extractor.to_reconciled_orders(result, [])[0]
    assert order.gt_orders[0].customer_code == "1000558"


# ---------------------------------------------------------------------------
# Form: missing delivery address, customer code
# ---------------------------------------------------------------------------


class _Box:
    def __init__(self, value="", readonly=False):
        self.value, self._readonly, self.typed = value, readonly, None

    def attr(self, name):
        return "" if (name == "readonly" and self._readonly) else None

    def click(self):
        pass

    def input(self, text, clear=False):
        self.typed = text
        self.value = text


class _Block:
    def __init__(self, textareas=(), code_box=None):
        self._textareas, self._code = list(textareas), code_box

    def eles(self, selector, timeout=0):
        return self._textareas if selector == "css:textarea" else []

    def ele(self, selector, timeout=0):
        if selector.startswith('css:input[placeholder^="e.g."]'):
            return self._code
        return None


class _Ctx:
    def __init__(self, blocks):
        self._blocks = blocks

    def eles(self, selector, timeout=0):
        return self._blocks if selector == "css:.shipment-block" else []


class _Field:
    """A form input: value, readonly, and js that behaves like the real page."""

    def __init__(self, value="", readonly=False, on_lookup=None):
        self.value, self._readonly, self.on_lookup = value, readonly, on_lookup
        self.typed = None

    def attr(self, name):
        return "" if name == "readonly" and self._readonly else None

    def click(self):
        pass

    def input(self, text, clear=False):
        self.typed = self.value = text

    def run_js(self, script, *args):
        if "vcLookupForInput" in script and self.on_lookup:
            self.on_lookup()  # the form fills the ship-to from the customer code
        elif args:
            self.value = args[0]


class _FormBlock:
    def __init__(self, address="", contact="Ravi", number="9876543210", code=None, on_code=None):
        self.fields = {"deliveryAddress": _Field(address), "contact": _Field(contact, True),
                       "number": _Field(number, True)}
        self.code = _Field(code or "", on_lookup=(lambda: on_code(self)) if on_code else None)

    def ele(self, selector, timeout=0):
        if selector.startswith("css:[data-field="):
            return self.fields.get(selector.split('"')[1])
        if "customerCode" in selector or "placeholder" in selector:
            return self.code
        return None


class _FormCtx:
    def __init__(self, blocks, last_address=""):
        self._blocks, self.last_address = blocks, last_address

    def eles(self, selector, timeout=0):
        return self._blocks if selector == "css:.shipment-block" else []

    def run_js(self, script, *args):
        return self.last_address if "lastAddress" in script else None


def test_missing_fields_are_read_from_the_real_inputs_not_the_last_used_address_box():
    # the party's read-only "Last Used Address" box has text, the delivery address is empty:
    # the old check counted any text area, so the form refused the preview ("deliveryAddress is missing")
    ctx = _FormCtx([_FormBlock(), _FormBlock(address="12 Main Road"), _FormBlock(contact="", number="")],
                   last_address="Old party address")
    assert form_filler._missing_shipment_fields(ctx, 3) == {
        0: ["deliveryAddress"], 2: ["deliveryAddress", "contact", "number"],
    }
    assert form_filler._shipments_without_address(ctx, 3) == [0, 2]
    assert form_filler._missing_shipment_fields(_FormCtx([_Block([])]), 1) == {}  # no boxes: not blocked


LABELS = ["new order 1", "new order 2", "new order 3"]


def test_missing_address_is_taken_from_the_party_s_last_used_address():
    ctx = _FormCtx([_FormBlock(), _FormBlock(address="12 Main Road"), _FormBlock()], last_address="Shop 4, Mall Road, Chennai 600017")
    missing = form_filler._missing_shipment_fields(ctx, 3)
    notes = form_filler._fill_missing_from_form(ctx, missing, [{}, {}, {}], LABELS)
    blocks = ctx._blocks
    assert blocks[0].fields["deliveryAddress"].value == "Shop 4, Mall Road, Chennai 600017"
    assert blocks[1].fields["deliveryAddress"].value == "12 Main Road"  # an order address is never replaced
    assert blocks[2].fields["deliveryAddress"].value == "Shop 4, Mall Road, Chennai 600017"
    assert len(notes) == 2 and "last used address" in notes[0] and "Check it in the preview" in notes[0]
    assert form_filler._missing_shipment_fields(ctx, 3) == {}


def test_missing_address_and_phone_come_from_the_vinculum_customer_code():
    def lookup(block):  # what vcApply_ does: ship-to and phone from the customer record
        block.fields["deliveryAddress"].value = "Vinculum ship-to, Hyderabad 500060"
        block.fields["number"].value = "9885155503"

    block = _FormBlock(number="", on_code=lookup)
    ctx = _FormCtx([block], last_address="")
    missing = form_filler._missing_shipment_fields(ctx, 1)
    assert missing == {0: ["deliveryAddress", "number"]}
    notes = form_filler._fill_missing_from_form(ctx, missing, [{"customer_code": "1000558"}], LABELS)
    assert block.code.typed == "1000558"  # the code from the order was typed into the box
    assert form_filler._missing_shipment_fields(ctx, 1) == {}
    assert "1000558" in notes[0] and "delivery address" in notes[0]


def test_nothing_is_invented_when_the_form_has_nothing_either():
    ctx = _FormCtx([_FormBlock(contact="")], last_address="")
    missing = form_filler._missing_shipment_fields(ctx, 1)
    assert form_filler._fill_missing_from_form(ctx, missing, [{}], LABELS) == []  # no code, no last address
    still = form_filler._missing_shipment_fields(ctx, 1)
    assert still == {0: ["deliveryAddress", "contact"]}
    assert form_filler._describe_missing(still, LABELS) == "new order 1: delivery address, contact person"


class _Item:
    def __init__(self, text):
        self.text = text


class _Dropdown:
    def __init__(self, *texts):
        self.items = [_Item(t) for t in texts]

    def eles(self, css, timeout=0):
        return self.items


def test_sku_picker_takes_the_exact_code_not_a_longer_set_code():
    single, pair = "NMH2409346HS", "NMH2409346HSM"
    for texts in ([pair, single], [f"{pair} - NM_Oslo_Black_Gold_20-26", f"{single} - NM_Oslo_Black_Gold_20"]):
        menu = _Dropdown(*texts)
        assert form_filler._pick_sku(menu, "css:x", single, timeout=0.2).text.startswith(single + " ") or \
            form_filler._pick_sku(menu, "css:x", single, timeout=0.2).text == single
    menu = _Dropdown(f"{pair} - set", f"{single} - bag")
    assert form_filler._pick_sku(menu, "css:x", single, nth=1, timeout=0.2).text.startswith(pair)  # a retry tries the next
    assert form_filler._pick_sku(_Dropdown("x NMH11 y"), "css:x", "NMH11", timeout=0.2).text == "x NMH11 y"  # last resort
    assert form_filler._pick_sku(_Dropdown("OTHER"), "css:x", single, timeout=0.2) is None


def test_customer_code_is_entered_only_into_an_empty_editable_box():
    empty, filled, readonly = _Box(""), _Box("999"), _Box("", readonly=True)
    gt = {"customer_code": "1000558"}
    for box in (empty, filled, readonly):
        form_filler._fill_shipment(_Block([_Box("addr")], code_box=box), {**gt, "delivery_address": "a"})
    assert empty.typed == "1000558"
    assert filled.typed is None and readonly.typed is None


def test_fill_forms_files_a_missing_address_as_missing_information(tmp_path, monkeypatch):
    import dataclasses

    def fake_fill_orders(paths, **_):
        return [form_filler.FillResult(str(p), False, 1, error="Delivery address is missing for new order 1",
                                       category="missing_information") for p in paths]

    monkeypatch.setattr(form_filler, "fill_orders", fake_fill_orders)
    settings = dataclasses.replace(main_module.get_settings(), form_dir=tmp_path / "form")
    record = {"unit": "a.eml", "customer": "X", "gt_numbers": ["N/A"], "output_file": "C:/o/a.json",
              "validation": {"requires_manual_review": False}}
    failures = main_module._fill_forms([record], fill_review=False, settings=settings)
    assert [(f[1]) for f in failures] == ["missing_information"]
    assert "missing_information" in main_module.FAILURE_REASONS
    assert {"not_an_order", "stock_transfer"} <= set(main_module.FAILURE_REASONS)


# ---------------------------------------------------------------------------
# corrupt files, console encoding
# ---------------------------------------------------------------------------


def test_corrupt_pdf_is_filed_as_parse_error_with_the_real_cause(tmp_path, monkeypatch):
    import json

    from test_batch import _run

    source = tmp_path / "in"
    source.mkdir()
    (source / "broken.pdf").write_bytes(b"%PDF-1.4 this is not really a pdf")
    monkeypatch.setattr(gemini_extractor, "extract_orders", lambda *a, **k: [])
    _, report = _run(tmp_path, monkeypatch, ["--input", str(source), "--no-gemini"])
    record = report["files"][0]
    assert record["status"] == "failed"
    assert "could not be read" in record["error"]


def test_console_prints_survive_characters_the_terminal_cannot_show(tmp_path, monkeypatch, capsys):
    import io

    from test_batch import _run

    source = tmp_path / "in2"
    source.mkdir()
    (source / "caf\u00e9 \U0001f4dd order.txt").write_text("nothing", encoding="utf-8")
    narrow = io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="strict")
    monkeypatch.setattr(sys, "stdout", narrow)
    _run(tmp_path, monkeypatch, ["--input", str(source), "--no-gemini"])  # must not raise UnicodeEncodeError


def test_rounding_difference_in_a_unit_price_is_not_a_clash():
    from types import SimpleNamespace as NS

    from processing.cross_check import find_clashes

    def order(unit, qty, total):
        line = NS(sku="NMX1", quantity=qty, unit_price=unit, total_cost_price=total)
        return NS(customer="C", gt_orders=[NS(gt_number="GT161026A2R", order_lines=[line])])

    assert find_clashes([order(1079.28, 1, 1079.28)], [order(1079.0, 1, 1079.0)]) == []   # one piece: < 1 rupee
    assert find_clashes([order(1000.0, 65, 65000.0)], [order(1000.4, 65, 65026.0)])        # 65 pieces: real drift
