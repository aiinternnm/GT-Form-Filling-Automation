from __future__ import annotations

import json

from conftest import ROOT, SCHEMA_PATH
from main import main
from processing.json_generator import validate_payload


def _run_pipeline(tmp_path):
    result = main(
        [
            "--input",
            str(ROOT / "tests" / "fixtures"),
            "--orders",
            str(tmp_path / "orders"),
            "--reports",
            str(tmp_path / "reports"),
            "--logs",
            str(tmp_path / "logs"),
            "--log-level",
            "ERROR",
            "--no-fill",
            "--no-gemini",
            "--no-move",
        ]
    )
    assert result == 0
    return sorted((tmp_path / "orders").glob("*.json"))


def _load_by_customer(paths):
    payloads = {}
    for path in paths:
        payload = json.loads(path.read_text(encoding="utf-8"))
        validate_payload(payload, SCHEMA_PATH)
        payloads[payload["customer"]] = payload
    return payloads


def test_pipeline_generates_one_order_per_customer(tmp_path):
    paths = _run_pipeline(tmp_path)
    assert len(paths) == 2

    payloads = _load_by_customer(paths)
    assert set(payloads) == {"Sri Globus Marketing", "VIP Travel (Parel)"}


def test_mhtml_order_matches_final_allocation_record(tmp_path):
    orders = _load_by_customer(_run_pipeline(tmp_path))
    order = orders["Sri Globus Marketing"]

    assert order["total_quantity"] == 561
    assert order["total_order_value"] == 948750
    assert order["order_status"] == "Allocated"
    assert order["validation"]["requires_manual_review"] is False

    gt_orders = {gt["gt_number"]: gt for gt in order["gt_orders"]}
    assert set(gt_orders) == {"GT161026A2T", "GT161026A2R"}
    assert gt_orders["GT161026A2T"]["total_quantity"] == 513
    assert gt_orders["GT161026A2R"]["total_quantity"] == 48

    lines = {
        line["SKU"]: line
        for gt in order["gt_orders"]
        for line in gt["order_lines"]
    }
    assert lines["NMH80293CS"]["Quantity"] == 253
    assert lines["NMH802958FS"]["Quantity"] == 260
    assert lines["NMH80293CS_PRO"]["Quantity"] == 36
    assert lines["NMH802958FS_PRO"]["Quantity"] == 12
    assert lines["NMH80293CS"]["Unit_Price"] == 1550
    assert lines["NMH80293CS_PRO"]["Unit_Price"] == 3200
    assert lines["NMH80293CS"]["Total_Cost_Price"] == 392150
    assert lines["NMH802958FS_PRO"]["Total_Cost_Price"] == 38400

    reconciliation = order["reconciliation"]
    assert reconciliation["strategy"] == "final_system_allocation"
    assert reconciliation["final_sources"] == [
        "GT sample (Bhavya).mhtml#message-12"
    ]
    assert reconciliation["snapshots"][-1]["document_kind"] == "allocation_record"
    assert all(conflict["resolved"] for conflict in reconciliation["conflicts"])
    assert reconciliation["unfulfilled_requested_lines"][0]["sku"] == (
        "NM_Ginza Pro_Laptop_Teal_20"
    )


def test_pdf_order_uses_source_values(tmp_path):
    orders = _load_by_customer(_run_pipeline(tmp_path))
    order = orders["VIP Travel (Parel)"]

    assert order["total_quantity"] == 4
    assert order["total_order_value"] == 8448
    assert order["order_status"] == "Auto-approved"
    assert order["validation"]["requires_manual_review"] is False

    assert len(order["gt_orders"]) == 1
    gt_order = order["gt_orders"][0]
    assert gt_order["gt_number"] == "GT011126A3"
    assert gt_order["total_price"] == 8448

    lines = {line["SKU"]: line for line in gt_order["order_lines"]}
    assert lines["NMHPP0858FM"]["Unit_Price"] == 2274.5
    assert lines["NMHPP0858FM"]["Total_Cost_Price"] == 4549
    assert lines["NMHPP0858FS"]["Unit_Price"] == 1949.5
    assert lines["NMHPP0858FS"]["Total_Cost_Price"] == 3899
