"""Reading email attachments and naming the customer: regressions found on 2026-12-07.

* the Kempscorner Excel has its header on row 2 and heads the quantity column with the
  store name, so no line was read
* Crossword's purchase-order PDFs print their items as text rows, not as a table
* an order email that mentions "ledger requisition" in passing was filed as paperwork
* a staff member who forwards the email was taken for the customer, and the recognised
  party overwrote the one a system email states
* Gemini's wording of the customer ("Rajendra Luggagge World Bangalore") is snapped to the
  exact form party
* a customer code typed up front is "still being checked": wait and click Preview again
"""

from __future__ import annotations

import inspect
from pathlib import Path
from types import SimpleNamespace as NS

import main as main_module
from automation import form_filler
from processing import parties
from processing.models import EmailMessage, ExtractedDocument, ExtractedTable
from processing.non_orders import classify_non_order
from processing.order_extractor import OrderExtractor, analyse_table
from processing.order_reconciler import OrderReconciler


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


# ---- Excel with the header on row 2 and a store-named quantity column ----------------

KEMPS_HEADERS = [
    "SKU CODE", "SKU DES", "Color", "MRP", "CSP", "Crossword Discount",
    "Per Unit Billing Prices", "Kempscorner",
]


def _kemps_rows(total="6"):
    rows = [["", "", "", "", "", "", "", total], KEMPS_HEADERS]
    for sku, qty in (("NMB8015104ZM", "3"), ("NMB80153CM", "3"), ("NMHP801578ZM", "")):
        rows.append([sku, f"NM_{sku}", "Red", "4998", "2499", "0.4", "1499.4", qty])
    return rows


def test_header_row_below_a_stray_cell_and_store_named_quantity_column():
    table = _table(_kemps_rows())
    analysis = analyse_table(table)
    assert analysis is not None
    assert analysis.mapping["quantity"] == 7 and analysis.mapping["unit_price"] == 6
    assert analysis.inferred is False  # 3 + 3 equals the 6 written above the header
    snapshots = OrderExtractor().extract(_document("PO", [table], "kemps.xlsx", "xlsx"))
    assert [(l.sku, l.quantity, l.unit_price) for l in snapshots[0].lines] == [
        ("NMB8015104ZM", 3, 1499.4),
        ("NMB80153CM", 3, 1499.4),
    ]
    assert "columns_inferred" not in snapshots[0].metadata


def test_quantity_column_guess_stays_flagged_when_the_stated_total_disagrees():
    analysis = analyse_table(_table(_kemps_rows(total="99")))
    assert analysis is not None and analysis.inferred is True


def test_review_reasons_are_kept_so_the_failed_file_says_why(tmp_path):
    table = _table(_kemps_rows(total="99"))  # quantity column only guessed
    snapshots = OrderExtractor().extract(_document("PO", [table], "kemps.xlsx", "xlsx"))
    order = OrderReconciler().reconcile(snapshots, [])[0]
    reasons = order.reconciliation["review_reasons"]
    assert any("guessed" in reason for reason in reasons)
    assert any("customer could not be identified" in reason for reason in reasons)
    import json

    path = tmp_path / "o.json"
    path.write_text(json.dumps({"reconciliation": {"review_reasons": reasons}}), encoding="utf-8")
    text = main_module._review_reason_text({"output_file": str(path)})
    assert "guessed" in text and text.endswith(".")
    assert main_module._review_reason_text({"output_file": str(tmp_path / "missing.json")}) == ""


def test_review_held_python_fallback_order_is_filed_as_gemini_unavailable(tmp_path):
    import json

    path = tmp_path / "o.json"
    path.write_text(json.dumps({"reconciliation": {"review_reasons": ["lines were guessed"]}}), encoding="utf-8")
    base = {
        "customer": "X", "unit": "u", "output_file": str(path), "gt_numbers": [],
        "validation": {"requires_manual_review": True, "errors": []},
    }
    fallback = {**base, "extractor": "python-fallback"}
    plain = {**base, "extractor": "python"}
    settings = NS(form_dir=tmp_path)
    failures = main_module._fill_forms([fallback, plain], fill_review=False, settings=settings)
    assert [category for _, category, _ in failures] == ["gemini_unavailable", "needs_manual_review"]
    assert "lines were guessed" in failures[0][2]
    assert "gemini_unavailable" in main_module.FAILURE_REASONS


# ---- purchase order PDF whose items are text rows ---------------------------------------

PO_TEXT = """PURCHASE ORDER Po No :MS-26-POR-8341
Sl No ISBN/Code Title Author Publisher Qty Curr Price Disc% Value
1 8904334028216 NM_1304_Paris_Orange_20_NMH130461IS 3 RS. 2250.00 45.00 3712.50
2 9105831914593 NM_Black_Hogwarts_Backpack_NMHPH80153CM 3 RS. 3798.00 45.00 6266.70
Page : 1
PURCHASE ORDER Po No :MS-26-POR-8341
Sl No ISBN/Code Title Author Publisher Qty Curr Price Disc% Value
3 9105831914609 NM_Lumos_Black_Backpack_NMHPL80153CM 3 RS. 1899.00 45.00 3133.35
9 Value 13112.55
Net Value 13112.55
"""


def test_purchase_order_rows_printed_as_text_are_read_with_their_totals():
    snapshots = OrderExtractor().extract(_document(PO_TEXT, [], "po.pdf", "pdf"))
    assert [(l.sku, l.quantity, l.value) for l in snapshots[0].lines] == [
        ("NMH130461IS", 3, 3712.5),
        ("NMHPH80153CM", 3, 6266.7),
        ("NMHPL80153CM", 3, 3133.35),
    ]
    assert (snapshots[0].total_quantity, snapshots[0].total_value) == (9, 13112.55)
    order = OrderReconciler().reconcile(snapshots, [])[0]
    assert order.total_quantity == 9 and order.total_order_value == 13112.55


def test_text_rows_without_a_header_line_are_ignored():
    lines = PO_TEXT.splitlines()
    body = "\n".join([lines[0], lines[2]])  # an item row but no column header line
    assert OrderExtractor().extract(_document(body, [], "po.pdf", "pdf")) == []


def test_several_documents_with_lines_and_no_gt_give_no_python_opinion():
    def snap(name):
        table = _table([["NMH80353CS", "5", "1550", "7750"]], ["SKU", "Qty", "Rate", "Value"])
        return OrderExtractor().extract(_document("x", [table], name, "xlsx"))

    one = main_module.Unit("u", [], [], snap("a.xlsx"))
    two = main_module.Unit("u", [], [], snap("a.xlsx") + snap("b.xlsx"))
    order = OrderReconciler().reconcile(one.snapshots, [])[0]
    assert main_module._split_is_ambiguous(one, order) is None
    assert "2 documents" in main_module._split_is_ambiguous(two, order)


# ---- non-order detection must not fire on a passing mention -----------------------------


def test_an_order_that_mentions_a_ledger_requisition_is_not_paperwork():
    order_email = [_document(
        "Once I share the ledger requisition and payment confirmation, please get it initiated.",
        [], "Fwd Confirmed B2B order of Amicus_Purchase Confirmation - Salzburg 44L Cabin Bags.mhtml", "mhtml",
    )]
    assert classify_non_order(order_email, has_order_lines=False, has_real_gt=False) is None
    stock_mention = [_document("this is not a stock transfer, it is a sale", [], "Re order.eml", "eml")]
    assert classify_non_order(stock_mention, has_order_lines=False, has_real_gt=False) is None


# ---- customer recognition ----------------------------------------------------------------


def test_employees_named_in_the_email_are_not_taken_for_the_customer():
    text = (
        "From: Ramakanth Chakravartula <ramakanth@nashermiles.com>\n"
        "Pl process the PO of Crossword Bookstores Pvt Ltd.\nRamakanth Chakravartula\nRegional Sales Manager"
    )
    names = {n: n for n in ["Ramakanth Chakravartula", "CROSSWORD BOOKSTORES PRIVATE LIMITED"]}
    assert parties.find_party_in_text(text, names) is None  # two parties fit equally well
    assert parties.staff_names(text) == {"ramakanth chakravartula", "ramakanth"}
    assert (
        parties.find_party_in_text(text, names, exclude=parties.staff_names(text))
        == "CROSSWORD BOOKSTORES PRIVATE LIMITED"
    )


def test_gemini_customer_wording_is_snapped_to_the_exact_form_party(tmp_path, monkeypatch):
    path = tmp_path / "pl.json"
    parties.save_party_list(["Rajendra Luggage World", "Goa Luggage World", "Harris"], path)
    monkeypatch.setattr(parties, "PARTY_LIST_PATH", path)
    assert parties.snap_to_form_party("Rajendra Luggagge World Bangalore", path) == "Rajendra Luggage World"
    assert parties.snap_to_form_party("Rajendra Luggage World", path) is None  # already exact
    assert parties.snap_to_form_party("Nexus", path) is None  # not a party: untouched
    assert parties.snap_to_form_party("Luggage World", path) is None  # fits two parties

    order = NS(customer="Rajendra Luggagge World Bangalore", reconciliation={}, gt_orders=[])
    main_module._annotate_order(order, main_module.Unit("u", [], [], []))
    assert order.customer == "Rajendra Luggage World"
    assert order.reconciliation["customer_as_written"] == "Rajendra Luggagge World Bangalore"


def test_alias_names_are_left_for_the_alias_to_resolve(tmp_path, monkeypatch):
    path = tmp_path / "pl.json"
    parties.save_party_list(["Amicus Technologies Mumbai"], path)
    aliases = tmp_path / "a.json"
    aliases.write_text('{"Amicus Technology Pvt Ltd": "Test Party Name"}', encoding="utf-8")
    monkeypatch.setattr(form_filler, "PARTY_ALIASES_PATH", aliases)
    assert parties.snap_to_form_party("Amicus Technology Pvt Ltd", path) is None


# ---- one sheet per store (2026-12-08: "Saravana T Nagar" / "Saravana Padi") -------------------

STORES = [
    "THE LEGEND NEW SARAVANA STORES (T Nagar)",
    "The Legend New Saravana Stores Bramandamaai (PADI)",
    "The Legend New Saravana Stores Bramandamaai (Park Road)",
    "Ramakanth Chakravartula",
    "PVS EXPRESS",
    "AMIT ENTERPRISES",
    "Priority Logistics pvt Ltd",
    "CROSSWORD BOOKSTORES PRIVATE LIMITED",
    "Harris",
]


def test_store_shorthand_in_a_file_name_points_to_exactly_one_party():
    names = {n: n for n in STORES}
    assert parties.find_party_partial("Saravana T Nagar PO 13th NOv", names) == STORES[0]
    assert parties.find_party_partial("Saravana Padi PO 13th Nov", names) == STORES[1]
    assert parties.find_party_partial("Saravana Park Road", names) == STORES[2]
    # not enough to choose: three stores fit "Saravana", and the subject names two stores
    assert parties.find_party_partial("Saravana", names) is None
    assert parties.find_party_partial("Urgent - Saravana T Nagar and Padi PO Dated 13th Nov", names) is None
    # one word of a two-word party, or office words, never identify a customer
    assert parties.find_party_partial("Express Avenue Chennai Order", names) is None
    assert parties.find_party_partial("PO Nexus 27th Nov Top Priority", names) is None
    assert parties.find_party_partial("Crossword Kemps Corner", names) == STORES[7]


def test_unnamed_sender_address_does_not_make_the_signature_a_customer():
    text = (
        "From: <ramakanth@nashermiles.com>\nPl process the attached PO\n"
        "Ramakanth Chakravartula\nRegional Sales Manager - South"
    )
    names = {n: n for n in STORES}
    assert parties.find_party_in_text(text, names) == "Ramakanth Chakravartula"  # the old bug
    assert parties.find_party_in_text(text, names, exclude=parties.staff_names(text)) is None
    # a business that merely shares a staff word is still recognised
    assert "ramakanth" in parties.staff_names("x <ramakanth@nashermiles.com>")
    amit = {"AMIT ENTERPRISES": "AMIT ENTERPRISES"}
    assert parties.find_party_in_text("order for amit enterprises", amit, exclude={"amit"}) == "AMIT ENTERPRISES"


def test_gemini_customer_wording_with_a_store_snaps_to_that_store(tmp_path, monkeypatch):
    path = tmp_path / "pl.json"
    parties.save_party_list(STORES, path)
    monkeypatch.setattr(parties, "PARTY_LIST_PATH", path)
    assert parties.snap_to_form_party("Saravana T Nagar", path) == STORES[0]
    assert parties.snap_to_form_party("Saravana Padi", path) == STORES[1]
    assert parties.snap_to_form_party("Saravana", path) is None  # three stores: left as written
    assert parties.snap_to_form_party("Nexus", path) is None


def _gt(number, qty, value):
    from processing.models import GTOrder, OrderLine

    line = OrderLine(SKU="NMH80263CS", Quantity=qty, Unit_Price=value / qty, Total_Cost_Price=value)
    return GTOrder(gt_number=number, order_lines=[line], total_quantity=qty, total_price=value)


def test_a_gemini_order_that_merged_two_stores_is_split_by_python_s_sheet_parties(tmp_path, monkeypatch):
    path = tmp_path / "pl.json"
    parties.save_party_list(STORES, path)
    monkeypatch.setattr(parties, "PARTY_LIST_PATH", path)
    unit = main_module.Unit("u", [], [], [])
    unit.python_orders = [
        NS(customer=STORES[1], total_quantity=30, total_order_value=92187.6),
        NS(customer=STORES[0], total_quantity=46, total_order_value=108088.72),
    ]
    merged = NS(
        customer="Saravana", reconciliation={}, order_id="x",
        gt_orders=[_gt("N/A", 30, 92187.6), _gt("N/A", 46, 108088.72)],
        total_quantity=76, total_order_value=200276.32,
    )
    import dataclasses

    # ReconciledOrder is a dataclass; use a lightweight stand-in that supports replace()
    from processing.models import ReconciledOrder

    order = ReconciledOrder(
        order_id="x", customer="Saravana", channel="GT", currency="INR", snapshots=[],
        final_snapshots=[], gt_orders=merged.gt_orders, total_quantity=76,
        total_order_value=200276.32, order_status="Unknown", reconciliation={},
        source_files=[],
    )
    result = main_module._split_by_python_parties([order], unit)
    assert [(o.customer, o.total_quantity) for o in result] == [(STORES[1], 30), (STORES[0], 46)]
    assert all("split by store" in o.reconciliation["customer_source"] for o in result)

    # an order for a known party, or numbers that match nothing, is never touched
    known = dataclasses.replace(order, customer=STORES[0])
    assert main_module._split_by_python_parties([known], unit) == [known]
    unit.python_orders[0].total_quantity = 31
    assert main_module._split_by_python_parties([order], unit) == [order]


def test_each_sheet_takes_its_party_from_its_own_file_name():
    def sheet(name):
        table = _table([["NMH80353CS", "5", "1550", "7750"]], ["SKU", "Qty", "Rate", "Value"])
        return _document("x", [table], name, "xlsx")

    padi, nagar = sheet("Saravana Padi PO 13th Nov.xlsx"), sheet("Saravana T Nagar PO 13th NOv.xlsx")
    unit = main_module.Unit("u", [], [padi, nagar], [])
    names = {n: n for n in STORES}
    from unittest import mock

    with mock.patch.object(parties, "known_names", return_value=names):
        assert main_module._document_party_hint(unit, padi) == STORES[1]
        assert main_module._document_party_hint(unit, nagar) == STORES[0]
        # both sheets named differently: two parties, so not "one or several orders?"
        snaps = OrderExtractor().extract(padi) + OrderExtractor().extract(nagar)
        snaps[0].party, snaps[1].party = STORES[1], STORES[0]
        unit.snapshots = snaps
        order = OrderReconciler().reconcile(snaps[:1], [])[0]
        assert main_module._split_is_ambiguous(unit, order) is None
        snaps[1].party = STORES[1]  # the same party twice: still ambiguous
        assert "2 documents" in main_module._split_is_ambiguous(unit, order)


def test_gemini_delivery_groups_of_different_stores_become_separate_orders():
    from processing import gemini_extractor as gx

    def group(customer, qty):
        return gx.GGT(
            gt_number="N/A", customer=customer,
            lines=[gx.GLine(sku="NMH80263CS", quantity=qty, unit_price=100, total_price=100 * qty)],
        )

    result = gx.GResult(orders=[gx.GOrder(customer="Saravana", gts=[
        group("Saravana Padi", 3), group("Saravana T Nagar", 5), group(None, 1),
    ])])
    orders = gx.to_reconciled_orders(result, [])
    assert sorted((o.customer, o.total_quantity) for o in orders) == [
        ("Saravana", 1), ("Saravana Padi", 3), ("Saravana T Nagar", 5),
    ]
    assert len({o.order_id for o in orders}) == 3
    assert "ONE SHEET PER STORE" in gx.PROMPT


# ---- form -----------------------------------------------------------------------------------


def test_still_being_checked_triggers_the_wait_and_retry_in_the_filler():
    source = inspect.getsource(form_filler._fill_in_tab)
    assert 'checking = any("still being checked"' in source
    assert "if not is_open and (code or checking)" in source
