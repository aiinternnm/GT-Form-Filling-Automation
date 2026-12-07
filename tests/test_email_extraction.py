from __future__ import annotations

from conftest import SAMPLE_MHTML
from config.settings import get_settings
from processing.email_parser import parse_email_file
from processing.order_extractor import OrderExtractor


def _mhtml_snapshots():
    document = parse_email_file(SAMPLE_MHTML, get_settings())
    return document, OrderExtractor().extract(document)


def test_mhtml_thread_is_split_into_messages():
    document, _ = _mhtml_snapshots()
    assert len(document.messages) == 12
    assert document.messages[0].sender
    assert "create gt" in document.messages[2].body.lower()


def test_mhtml_tables_contain_text_not_markup():
    document, _ = _mhtml_snapshots()
    allocation = document.messages[11].tables[0]
    assert allocation.headers[:4] == ["Order No", "ExternOrderNo", "SKU", "SKU Desc"]
    assert allocation.rows[0][2] == "NMH80293CS"
    assert allocation.rows[0][6] == "253"


def test_mhtml_evidence_snapshots():
    _, snapshots = _mhtml_snapshots()
    assert len(snapshots) == 9
    kinds = [snapshot.document_kind for snapshot in snapshots]
    assert kinds.count("request") == 2
    assert kinds.count("instruction") == 3
    assert kinds.count("system_gt_creation") == 2
    assert kinds.count("available_inventory") == 1
    assert kinds.count("allocation_record") == 1

    final = snapshots[-1]
    assert final.document_kind == "allocation_record"
    assert final.gt_numbers == ["GT161026A2T", "GT161026A2R"]
    assert final.total_quantity == 561
    assert len(final.lines) == 4


def test_allocation_confirmed_lines_are_marked_confirmed():
    _, snapshots = _mhtml_snapshots()
    final = snapshots[-1]
    pro_lines = [line for line in final.lines if line.gt_number == "GT161026A2R"]
    assert {line.evidence_type for line in pro_lines} == {"confirmed"}
