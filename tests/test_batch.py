"""Batch mode: several pending files -> one independent unit, Gemini call and tab each."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

import main as main_module
from automation import form_filler
from conftest import ROOT
from processing import gemini_extractor
from processing.order_extractor import OrderExtractor
from processing.order_reconciler import OrderReconciler

FIXTURES = ROOT / "tests" / "fixtures"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _fake_gemini(fail_for_suffix: str | None = None, calls: list | None = None):
    """A stand-in for gemini_extractor.extract_orders that reuses the Python extractor."""

    def extract_orders(documents, *, run_id="run", raw_dir=None):
        if calls is not None:
            calls.append((run_id, [d.path.name for d in documents]))
        if fail_for_suffix and any(d.path.suffix.lower() == fail_for_suffix for d in documents):
            raise gemini_extractor.GeminiUnavailable("simulated outage")
        extractor = OrderExtractor()
        snapshots = [s for d in documents for s in extractor.extract(d)]
        return OrderReconciler().reconcile(snapshots, documents)

    return extract_orders


def _run(tmp_path, monkeypatch, extra_args=()):
    real = main_module.get_settings()
    isolated = dataclasses.replace(
        real,
        gemini_orders_dir=tmp_path / "gemini_orders",
        gemini_raw_dir=tmp_path / "gemini_raw",
        gemini_logs_dir=tmp_path / "gemini_logs",
        form_dir=tmp_path / "form",
        attachments_dir=tmp_path / "attachments",
    )
    monkeypatch.setattr(main_module, "get_settings", lambda: isolated)
    code = main_module.main(
        [
            "--input", str(FIXTURES),
            "--orders", str(tmp_path / "orders"),
            "--reports", str(tmp_path / "reports"),
            "--logs", str(tmp_path / "logs"),
            "--log-level", "ERROR",
            "--no-fill", "--no-move",
            *extra_args,
        ]
    )
    report = json.loads((tmp_path / "reports" / "processing_report.json").read_text("utf-8"))
    return code, report


# ---------------------------------------------------------------------------
# per-file processing
# ---------------------------------------------------------------------------


def test_each_file_gets_its_own_gemini_call_and_one_failure_is_isolated(
    tmp_path, monkeypatch, capsys
):
    calls: list = []
    monkeypatch.setattr(gemini_extractor, "extract_orders", _fake_gemini(".pdf", calls))

    code, report = _run(tmp_path, monkeypatch)

    assert code == 0
    assert report["run"]["mode"] == "per-file"
    assert report["run"]["units"] == 2
    # one Gemini call per file, each with only that file's document
    assert len(calls) == 2
    assert all(len(files) == 1 for _, files in calls)
    assert len({run_id for run_id, _ in calls}) == 2

    # the PDF's Gemini failure only affects the PDF
    assert len(report["gemini"]["units_failed"]) == 1
    assert report["gemini"]["units_failed"][0].lower().endswith(".pdf")
    by_label = {u["label"]: u for u in report["units"]}
    extractors = {
        label.lower().rsplit(".", 1)[-1]: [o["extractor"] for o in unit["orders_filled_from"]]
        for label, unit in by_label.items()
    }
    # Python is primary: with Gemini agreeing, Python's order is used and marked verified;
    # when Gemini is down, Python's order is used unverified.
    assert extractors["mhtml"] == ["python"]
    assert extractors["pdf"] == ["python-fallback"]
    verified = {
        label.lower().rsplit(".", 1)[-1]: [o["verified_by"] for o in unit["orders_filled_from"]]
        for label, unit in by_label.items()
    }
    assert verified["mhtml"] == ["gemini"] and verified["pdf"] == [None]
    # no Gemini JSON is written for a verification-only call
    assert list((tmp_path / "gemini_orders").glob("*.json")) == []

    out = capsys.readouterr().out
    assert "Gemini could not check/extract these file(s)" in out


def test_combine_flag_keeps_old_single_batch_behaviour(tmp_path, monkeypatch):
    calls: list = []
    monkeypatch.setattr(gemini_extractor, "extract_orders", _fake_gemini(None, calls))

    code, report = _run(tmp_path, monkeypatch, ["--combine"])

    assert code == 0
    assert report["run"]["mode"] == "combined"
    assert report["run"]["units"] == 1
    assert len(calls) == 1 and len(calls[0][1]) == 2  # both files in one call
    assert sum(len(u["orders_filled_from"]) for u in report["units"]) == 2


def test_python_incomplete_makes_gemini_the_primary_order(tmp_path, monkeypatch):
    monkeypatch.setattr(gemini_extractor, "extract_orders", _fake_gemini())
    monkeypatch.setattr(main_module, "_python_complete", lambda unit: False)

    code, report = _run(tmp_path, monkeypatch)

    assert code == 0
    assert len(report["gemini"]["units_gemini_primary"]) == 2
    assert report["gemini"]["units_python_primary"] == []
    assert all(
        [o["extractor"] for o in u["orders_filled_from"]] == ["gemini"]
        for u in report["units"]
    )
    assert len(list((tmp_path / "gemini_orders").glob("*.json"))) == 2


def test_verify_is_on_by_default_and_every_file_is_checked(tmp_path, monkeypatch):
    calls: list = []
    monkeypatch.delenv("GT_VERIFY_WITH_GEMINI", raising=False)
    monkeypatch.setattr(gemini_extractor, "extract_orders", _fake_gemini(None, calls))

    code, report = _run(tmp_path, monkeypatch)

    assert code == 0 and report["gemini"]["verify"] is True
    assert len(calls) == 2
    assert len(report["gemini"]["units_python_primary"]) == 2


@pytest.mark.parametrize("how", ["flag", "env"])
def test_fast_mode_skips_gemini_when_python_is_complete(tmp_path, monkeypatch, how):
    calls: list = []
    monkeypatch.setattr(gemini_extractor, "extract_orders", _fake_gemini(None, calls))
    extra: list[str] = []
    if how == "flag":
        extra = ["--no-verify"]
    else:
        monkeypatch.setenv("GT_VERIFY_WITH_GEMINI", "0")

    code, report = _run(tmp_path, monkeypatch, extra)

    assert code == 0 and calls == []  # Gemini was never called
    assert report["gemini"]["verify"] is False
    assert len(report["gemini"]["units_python_unverified"]) == 2
    assert all(
        [(o["extractor"], o["verified_by"]) for o in u["orders_filled_from"]] == [("python", None)]
        for u in report["units"]
    )


def test_fast_mode_still_calls_gemini_when_python_is_incomplete(tmp_path, monkeypatch):
    calls: list = []
    monkeypatch.setattr(gemini_extractor, "extract_orders", _fake_gemini(None, calls))
    monkeypatch.setattr(main_module, "_python_complete", lambda unit: False)

    _, report = _run(tmp_path, monkeypatch, ["--no-verify"])

    assert len(calls) == 2
    assert len(report["gemini"]["units_gemini_primary"]) == 2


def _unit(records, orders=None, missing=(), trusted=None):
    orders = list(orders if orders is not None else records)
    return main_module.Unit(
        label="u", files=[], documents=[], snapshots=[],
        python_records=list(records),
        python_orders=orders,
        python_trusted_orders=list(orders if trusted is None else trusted),
        missing_attachments=list(missing),
    )


def test_python_complete_rules():
    ok = {"output_file": "a.json", "validation": {"requires_manual_review": False}}
    review = {"output_file": "a.json", "validation": {"requires_manual_review": True}}
    unwritten = {"output_file": None, "validation": {"requires_manual_review": False}}
    assert main_module._python_complete(_unit([ok])) is True
    assert not main_module._python_complete(_unit([]))                       # Python found nothing
    assert not main_module._python_complete(_unit([review]))                 # needs review
    assert not main_module._python_complete(_unit([unwritten]))              # JSON not written
    assert not main_module._python_complete(_unit([ok], orders=[1, 2]))      # an order lost on the way
    assert not main_module._python_complete(_unit([ok], missing=["x.xlsx"])) # attachment missing
    assert not main_module._python_complete(_unit([ok], trusted=[]))        # totals do not add up


def test_verify_env_default(monkeypatch):
    monkeypatch.delenv("GT_VERIFY_WITH_GEMINI", raising=False)
    assert main_module._verify_default() is True
    for off in ("0", "false", "No", "OFF"):
        monkeypatch.setenv("GT_VERIFY_WITH_GEMINI", off)
        assert main_module._verify_default() is False
    monkeypatch.setenv("GT_VERIFY_WITH_GEMINI", "1")
    assert main_module._verify_default() is True


def test_all_gemini_calls_failing_falls_back_to_python_for_every_file(tmp_path, monkeypatch):
    def always_down(documents, *, run_id="run", raw_dir=None):
        raise gemini_extractor.GeminiUnavailable("no key")

    monkeypatch.setattr(gemini_extractor, "extract_orders", always_down)

    code, report = _run(tmp_path, monkeypatch)

    assert code == 0
    assert report["gemini"]["used"] is False
    assert all(
        o["extractor"] == "python-fallback"
        for u in report["units"]
        for o in u["orders_filled_from"]
    )
    assert sum(len(u["orders_filled_from"]) for u in report["units"]) == 2


# ---------------------------------------------------------------------------
# inbox filing is decided per file
# ---------------------------------------------------------------------------


def test_finalize_files_decides_per_file(tmp_path):
    scan = tmp_path / "scan"
    scan.mkdir()
    for name in ("good.pdf", "bad.pdf", "good_copy.pdf", "bad_copy.pdf", "weird.xyz"):
        (scan / name).write_text(name, encoding="utf-8")
    settings = dataclasses.replace(
        main_module.get_settings(),
        processed_dir=tmp_path / "processed",
        failed_dir=tmp_path / "failed",
    )
    file_records = [
        {"relative_path": "good.pdf", "status": "parsed"},
        {"relative_path": "bad.pdf", "status": "parsed"},
        {"relative_path": "good_copy.pdf", "status": "duplicate_skipped", "duplicate_of": "good.pdf"},
        {"relative_path": "bad_copy.pdf", "status": "duplicate_skipped", "duplicate_of": "bad.pdf"},
    ]

    main_module._finalize_files(
        settings, scan, file_records, {"good.pdf": True, "bad.pdf": False}, "run_x"
    )

    processed = {p.name for p in (tmp_path / "processed").rglob("*") if p.is_file()}
    failed = {p.name for p in (tmp_path / "failed").rglob("*") if p.is_file()}
    assert processed == {"good.pdf", "good_copy.pdf"}
    assert failed == {
        "bad.pdf", "bad.pdf.error.txt",
        "bad_copy.pdf", "bad_copy.pdf.error.txt",
        "weird.xyz", "weird.xyz.error.txt",
    }


# ---------------------------------------------------------------------------
# form filling queue
# ---------------------------------------------------------------------------


def _record(unit, gts, *, review=False, name=None):
    return {
        "unit": unit,
        "customer": f"Customer of {unit}",
        "gt_numbers": gts,
        "output_file": f"C:/orders/{name or unit}.json",
        "validation": {"requires_manual_review": review},
    }


def test_fill_forms_queues_one_tab_per_order_and_skips_duplicates_and_review(
    tmp_path, monkeypatch, capsys
):
    captured: dict = {}

    def fake_fill_orders(paths, **_):
        captured["paths"] = list(paths)
        return [
            form_filler.FillResult(str(p), True, 2, preview_open=True, tab_number=i)
            for i, p in enumerate(paths, start=1)
        ]

    monkeypatch.setattr(form_filler, "fill_orders", fake_fill_orders)
    settings = dataclasses.replace(main_module.get_settings(), form_dir=tmp_path / "form")
    records = [
        _record("a.pdf", ["GT161026A1"]),
        _record("b.pdf", ["gt161026a1"]),          # same GT set as a.pdf -> duplicate
        _record("c.pdf", ["GT161026A2"], review=True),  # needs review -> skipped
        _record("d.pdf", ["GT161026A3", "GT161026A4"]),
        _record("e.pdf", ["GT161026A4", "GT161026A5"]),  # partial overlap -> warned but filled
    ]

    main_module._fill_forms(records, fill_review=False, settings=settings)

    assert [Path(p).name for p in captured["paths"]] == ["a.pdf.json", "d.pdf.json", "e.pdf.json"]
    out = capsys.readouterr().out
    assert "Skipping duplicate" in out and "b.pdf" in out
    assert "needs manual review" in out and "c.pdf" in out
    assert "shares GT number(s) GT161026A4" in out
    assert out.count("WAITING for your Confirm/Cancel") == 3
    assert "3 tab(s) are waiting for your approval" in out

    log_lines = (tmp_path / "form" / "fill_log.jsonl").read_text("utf-8").splitlines()
    assert [json.loads(line)["tab"] for line in log_lines] == [1, 2, 3]
    assert json.loads(log_lines[0])["source"] == "a.pdf"


def test_fill_forms_includes_review_orders_with_flag(tmp_path, monkeypatch):
    captured: dict = {}
    monkeypatch.setattr(
        form_filler,
        "fill_orders",
        lambda paths, **_: captured.setdefault("paths", list(paths)) and [],
    )
    settings = dataclasses.replace(main_module.get_settings(), form_dir=tmp_path / "form")
    main_module._fill_forms([_record("c.pdf", ["GT2"], review=True)], fill_review=True, settings=settings)
    assert len(captured["paths"]) == 1


def test_fill_forms_survives_browser_failure(tmp_path, monkeypatch, capsys):
    def boom(paths, **_):
        raise RuntimeError("chrome missing")

    monkeypatch.setattr(form_filler, "fill_orders", boom)
    settings = dataclasses.replace(main_module.get_settings(), form_dir=tmp_path / "form")

    main_module._fill_forms([_record("a.pdf", ["GT1"])], fill_review=False, settings=settings)

    out = capsys.readouterr().out
    assert "chrome missing" in out and "fill_form.py --all" in out


# ---------------------------------------------------------------------------
# browser tab handling
# ---------------------------------------------------------------------------


class _Tab:
    def __init__(self, url):
        self.url = url


class _Browser:
    def __init__(self, tabs):
        self.tabs = tabs
        self.new_tab_calls = 0

    @property
    def tab_ids(self):
        return [str(i) for i in range(len(self.tabs))]

    @property
    def latest_tab(self):
        return self.tabs[0]

    def new_tab(self):
        self.new_tab_calls += 1
        tab = _Tab("about:blank")
        self.tabs.append(tab)
        return tab


def test_acquire_tab_reuses_only_a_lone_blank_tab():
    blank = _Tab("chrome://newtab/")
    browser = _Browser([blank])
    assert form_filler._acquire_tab(browser) is blank
    assert browser.new_tab_calls == 0


@pytest.mark.parametrize(
    "tabs",
    [
        [_Tab("https://script.google.com/a/macros/x/exec")],       # a form/preview from an earlier run
        [_Tab("about:blank"), _Tab("https://script.google.com/")],  # several tabs open
    ],
)
def test_acquire_tab_never_reuses_a_tab_that_may_hold_a_preview(tabs):
    browser = _Browser(list(tabs))
    before = list(browser.tabs)
    tab = form_filler._acquire_tab(browser)
    assert browser.new_tab_calls == 1
    assert tab not in before


def test_fill_orders_one_tab_per_order_and_failures_do_not_stop_the_rest(monkeypatch):
    browser = _Browser([_Tab("about:blank")])
    monkeypatch.setattr(form_filler, "_open_browser", lambda: browser)
    filled_tabs = []

    def fake_fill(tab, path, submit):
        filled_tabs.append(tab)
        tab.url = "https://script.google.com/a/macros/x/exec"  # a real fill navigates the tab
        if path.name == "two.json":
            return form_filler.FillResult(str(path), False, 1, error="SKU missing")
        return form_filler.FillResult(str(path), submit, 2, preview_open=True)

    monkeypatch.setattr(form_filler, "_fill_in_tab", fake_fill)

    results = form_filler.fill_orders([Path("one.json"), Path("two.json"), Path("three.json")])

    assert [r.tab_number for r in results] == [1, 2, 3]
    assert [bool(r.error) for r in results] == [False, True, False]
    assert len({id(t) for t in filled_tabs}) == 3      # three different tabs
    assert browser.new_tab_calls == 2                   # first order re-used the blank start tab


def test_fill_orders_with_nothing_does_not_open_a_browser(monkeypatch):
    monkeypatch.setattr(
        form_filler, "_open_browser", lambda: (_ for _ in ()).throw(AssertionError("opened"))
    )
    assert form_filler.fill_orders([]) == []


def test_default_workers_env(monkeypatch):
    monkeypatch.delenv("GT_GEMINI_WORKERS", raising=False)
    assert main_module._default_workers() == 3
    monkeypatch.setenv("GT_GEMINI_WORKERS", "5")
    assert main_module._default_workers() == 5
    monkeypatch.setenv("GT_GEMINI_WORKERS", "nonsense")
    assert main_module._default_workers() == 3
