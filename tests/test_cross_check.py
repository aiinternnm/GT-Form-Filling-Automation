"""Gemini vs Python disagreement -> the file goes to failed/ and is not filled."""

from __future__ import annotations

import dataclasses

import main as main_module
from processing import gemini_extractor
from processing.cross_check import find_clashes
from processing.models import GTOrder, OrderLine, ReconciledOrder
from processing.order_extractor import OrderExtractor
from processing.order_reconciler import OrderReconciler
from test_batch import _run


def _order(lines, gt="GT161026A2R", customer="Sri Globus"):
    """lines: [(sku, qty, unit_price)]"""
    order_lines = [
        OrderLine(SKU=s, Quantity=q, Unit_Price=p, Total_Cost_Price=q * p, GT_Number=gt)
        for s, q, p in lines
    ]
    g = GTOrder(gt_number=gt, order_lines=order_lines,
                total_quantity=sum(q for _, q, _ in lines),
                total_price=sum(q * p for _, q, p in lines))
    return ReconciledOrder(
        order_id="x", customer=customer, channel="GT", currency="INR", snapshots=[],
        final_snapshots=[], gt_orders=[g], total_quantity=g.total_quantity,
        total_order_value=g.total_price, order_status="Allocated", reconciliation={},
        source_files=[],
    )


# ---- find_clashes ---------------------------------------------------------------------


def test_identical_orders_do_not_clash():
    a = _order([("NMH1", 10, 100.0), ("NMH2", 5, 200.0)])
    b = _order([("NMH2", 5, 200.0), ("NMH1", 10, 100.0)], customer="SRI GLOBUS MARKETING")
    assert find_clashes([a], [b]) == []


def test_python_with_no_orders_has_no_opinion():
    assert find_clashes([_order([("NMH1", 1, 1.0)])], []) == []
    assert find_clashes([], [_order([("NMH1", 1, 1.0)])]) == []


def test_quantity_difference_is_a_clash_and_names_both_values():
    diffs = find_clashes([_order([("NMH1", 10, 100.0)])], [_order([("NMH1", 12, 100.0)])])
    assert any("quantity Gemini 10 vs Python 12" in d and "NMH1" in d for d in diffs)


def test_price_and_total_differences_clash_but_tiny_rounding_does_not():
    diffs = find_clashes([_order([("NMH1", 2, 100.0)])], [_order([("NMH1", 2, 105.0)])])
    assert any("unit price" in d for d in diffs) and any("line total" in d for d in diffs)
    assert find_clashes([_order([("NMH1", 2, 100.0)])], [_order([("NMH1", 2, 100.02)])]) == []


def test_sku_present_on_one_side_only_clashes():
    diffs = find_clashes(
        [_order([("NMH1", 1, 10.0), ("NMH2", 1, 10.0)])], [_order([("NMH1", 1, 10.0)])]
    )
    assert any("only Gemini has this SKU" in d and "NMH2" in d for d in diffs)


def test_order_found_by_one_extractor_only_clashes():
    diffs = find_clashes(
        [_order([("NMH1", 1, 10.0)], gt="GT161026A2R")],
        [_order([("NMH1", 1, 10.0)], gt="GT161026A9Z")],
    )
    assert any("Only Gemini found" in d for d in diffs)
    assert any("Only Python found" in d for d in diffs)


def test_orders_without_gt_are_paired_and_compared():
    g = _order([("NMH1", 31, 2300.0)], gt="N/A", customer="Amicus")
    p = _order([("NMH1", 30, 2300.0)], gt="N/A", customer="Amicus")
    assert any("quantity" in d for d in find_clashes([g], [p]))
    assert find_clashes([g], [_order([("NMH1", 31, 2300.0)], gt="N/A", customer="Amicus")]) == []


def test_difference_list_is_capped():
    g = _order([(f"NMH{i}", 1, 10.0) for i in range(40)])
    p = _order([(f"NMH{i}", 2, 10.0) for i in range(40)])
    diffs = find_clashes([g], [p])
    assert len(diffs) <= 21 and "more difference" in diffs[-1]


# ---- Gemini order groups without lines are not orders ----------------------------------


def test_gemini_group_without_lines_is_dropped():
    result = gemini_extractor.GResult(
        orders=[
            gemini_extractor.GOrder(
                customer="Crossword",
                gts=[gemini_extractor.GGT(gt_number="N/A", lines=[])],
            )
        ]
    )
    assert gemini_extractor.to_reconciled_orders(result, []) == []


# ---- end to end through main ---------------------------------------------------------


def _gemini_that_disagrees(documents, *, run_id="run", raw_dir=None):
    """Same as the Python extractor, except every quantity is one higher."""
    extractor = OrderExtractor()
    snapshots = [s for d in documents for s in extractor.extract(d)]
    orders = OrderReconciler().reconcile(snapshots, documents)
    for order in orders:
        for gt in order.gt_orders:
            for line in gt.order_lines:
                line.quantity += 1
    return orders


def test_clashing_file_is_not_used_and_gets_a_reason(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(gemini_extractor, "extract_orders", _gemini_that_disagrees)

    code, report = _run(tmp_path, monkeypatch)

    assert report["gemini"]["units_clashed"] and len(report["gemini"]["units_clashed"]) == 2
    assert all(
        any("quantity Gemini" in d for d in diffs)
        for diffs in report["gemini"]["clashes"].values()
    )
    # nothing from a clashing file is written for filling, and no Python fallback either
    assert list((tmp_path / "gemini_orders").glob("*.json")) == []
    assert all(not u["orders_filled_from"] for u in report["units"])
    assert any(e["stage"] == "gemini_python_clash" for e in report["errors"])
    out = capsys.readouterr().out
    assert "DISAGREE" in out and "inbox/failed" in out


def test_finalize_writes_the_clash_into_the_error_file(tmp_path):
    settings = dataclasses.replace(
        main_module.get_settings(),
        processed_dir=tmp_path / "processed",
        failed_dir=tmp_path / "failed",
    )
    scan = tmp_path / "scan"
    scan.mkdir()
    (scan / "mail.mhtml").write_text("x", encoding="utf-8")
    main_module._finalize_files(
        settings, scan, [{"relative_path": "mail.mhtml", "status": "parsed"}],
        {"mail.mhtml": False}, "run_1",
        reasons={"mail.mhtml": "Gemini and Python disagree about this file:\n  - qty 10 vs 12"},
    )
    err = (tmp_path / "failed" / "gemini_python_clash" / "run_1" / "mail.mhtml.error.txt").read_text("utf-8")
    assert "disagree" in err and "qty 10 vs 12" in err
    assert not (tmp_path / "processed").exists() or not any((tmp_path / "processed").rglob("*.mhtml"))


def test_agreeing_extractors_still_produce_orders(tmp_path, monkeypatch):
    from test_batch import _fake_gemini

    monkeypatch.setattr(gemini_extractor, "extract_orders", _fake_gemini())
    code, report = _run(tmp_path, monkeypatch)
    assert code == 0 and report["gemini"]["units_clashed"] == []
    assert sum(len(u["orders_filled_from"]) for u in report["units"]) == 2
