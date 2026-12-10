"""The accuracy scoreboard's own logic (scoring and the pipeline outcome), without running anything."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("scoreboard", ROOT / "accuracy" / "scoreboard.py")
sb = importlib.util.module_from_spec(spec)
sys.modules["scoreboard"] = sb
spec.loader.exec_module(sb)


def order(customer="Lakeshore", qty=33, value=212967.0, lines=16, cancelled=False):
    return {"customer": customer, "qty": qty, "value": value, "lines": lines, "skus": [], "cancelled": cancelled}


CASE = {"name": "c", "expected": {"orders": [{"customer_contains": ["lakeshore"], "qty": 33, "value": 212967, "lines": 16}]}}
CANCELLED = {"name": "g", "expected": {**CASE["expected"], "cancelled": True}}
NONE = {"name": "n", "expected": {"no_order": True}}


def test_a_right_order_scores_ok_and_a_wrong_quantity_does_not():
    assert sb.score_extractor(CASE, {"orders": [order()]}, "python")["ok"]
    bad = sb.score_extractor(CASE, {"orders": [order(qty=260)]}, "python")
    assert not bad["ok"] and any(name.endswith("qty") and not ok for name, ok, _ in bad["checks"])


def test_rupee_rounding_is_not_a_difference_but_real_money_is():
    assert sb.score_extractor(CASE, {"orders": [order(value=212969.2)]}, "gemini")["ok"]
    assert not sb.score_extractor(CASE, {"orders": [order(value=212000.0)]}, "gemini")["ok"]


def test_an_extra_or_missing_order_is_a_failure():
    assert not sb.score_extractor(CASE, {"orders": [order(), order("Other")]}, "python")["ok"]
    assert not sb.score_extractor(CASE, {"orders": []}, "python")["ok"]
    assert sb.score_extractor(NONE, {"orders": []}, "python")["ok"]
    assert not sb.score_extractor(NONE, {"orders": [order()]}, "python")["ok"]


def test_a_cancellation_must_be_spotted():
    assert sb.score_extractor(CANCELLED, {"orders": [order()], "cancelled": "treating this order as cancelled"}, "python")["ok"]
    assert not sb.score_extractor(CANCELLED, {"orders": [order()], "cancelled": None}, "python")["ok"]
    assert sb.score_extractor(CANCELLED, {"orders": [order(cancelled=True)]}, "gemini")["ok"]


def test_pipeline_outcomes():
    right, wrong = {"orders": [order()]}, {"orders": [order(qty=260)]}
    nothing = {"orders": []}
    assert sb.pipeline_outcome(CASE, right, right)[0] == "correct"
    assert sb.pipeline_outcome(CASE, nothing, right)[0] == "correct"  # Gemini alone, and it is right
    assert sb.pipeline_outcome(CASE, wrong, right)[0] == "held"  # they disagree: a person decides
    assert sb.pipeline_outcome(CASE, nothing, nothing)[0] == "not automated"
    assert sb.pipeline_outcome(CASE, wrong, wrong)[0] == "SILENTLY WRONG"  # both agree on a wrong answer
    assert sb.pipeline_outcome(CANCELLED, {"orders": [order()], "cancelled": "x"}, right)[0] == "correct"
    assert sb.pipeline_outcome(CANCELLED, right, right)[0] == "SILENTLY WRONG"
    assert sb.pipeline_outcome(NONE, nothing, nothing)[0] == "correct"
    assert sb.pipeline_outcome(NONE, right, nothing)[0] == "SILENTLY WRONG"


def test_the_shipped_cases_are_complete():
    cases = sb.load_cases()
    assert cases, "accuracy/cases.json has no cases"
    for case in cases:
        assert case["files"] and case["expected"]
        for order_ in case["expected"].get("orders", []):
            assert {"customer_contains", "qty", "value", "lines"} <= set(order_)
