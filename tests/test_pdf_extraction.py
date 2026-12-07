from __future__ import annotations

from conftest import SAMPLE_PDF
from config.settings import get_settings
from processing.order_extractor import OrderExtractor
from processing.pdf_parser import parse_pdf


def test_pdf_is_parsed_into_one_system_gt_snapshot():
    document = parse_pdf(SAMPLE_PDF, get_settings())
    snapshots = OrderExtractor().extract(document)
    assert len(snapshots) == 1

    snapshot = snapshots[0]
    assert snapshot.document_kind == "system_gt_creation"
    assert snapshot.party == "VIP Travel (Parel)"
    assert snapshot.gt_numbers == ["GT011126A3"]
    assert snapshot.status == "Auto-approved"
    assert snapshot.total_quantity == 4
    assert snapshot.total_value == 8448
    assert len(snapshot.lines) == 2

    first = snapshot.lines[0]
    assert first.sku == "NMHPP0858FM"
    assert first.quantity == 2
    assert first.mrp == 15995
    assert first.csp == 3499
    assert first.discount_percent == 35
    assert first.value == 4549
