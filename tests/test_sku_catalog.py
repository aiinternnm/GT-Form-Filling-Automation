"""SKU master-list resolution: wording -> Vinculum SKU, size rules and families."""

from __future__ import annotations

import pytest

from processing.models import GTOrder, OrderLine, ReconciledOrder
from processing.order_validator import OrderValidator
from processing.sku_catalog import (
    CatalogEntry,
    SkuCatalog,
    _entry_tokens,
    apply_catalog,
    detect_size,
)

ROWS = [
    # Salzburg Black & Orange: singles + the three families (+ a "_V" duplicate listing)
    ("NMHPP0216FS", "NM_Salzburg_Black_Orange_20"),
    ("NMHPP0216FM", "NM_Salzburg_Black_Orange_24"),
    ("NMHPP0216FL", "NM_Salzburg_Black_Orange_28"),
    ("NMHPP0216FSM", "NM_Salzburg_Black_Orange_20-24"),
    ("NMHPP0216FML", "NM_Salzburg_Black_Orange_24-28"),
    ("NMHPP0216FSML", "NM_Salzburg_Black_Orange_S3"),
    ("NMHPP0216FSML_V", "NM_Salzburg_Black_Orange_S3_V"),
    ("NMHPP021294FS", "NM_Salzburg_NavyBlue_Blue_20"),
    ("NMH80423CS", "NM_Nile_Black_20"),
    ("NMH804236JS", "NM_Nile_Grey_20"),
    ("NMH81158FS", "NM_Cairo_NavyBlue_Yellow_20"),
    ("NMH81168PS", "NM_Cairo_Purple_Blue_20"),
    ("NMH130431EM", "NM_1304_PARIS_DARK GREEN_24"),
    ("SP_1304_615_TH_M", "Paris_Dark_Green_Telescopic_Handle_24"),  # spare part
]


@pytest.fixture(scope="module")
def catalog() -> SkuCatalog:
    entries = []
    for sku, description in ROWS:
        tokens, core, size, virtual = _entry_tokens(description)
        entries.append(
            CatalogEntry(sku, description, size, tokens, core, virtual=virtual or sku.endswith("_V"))
        )
    return SkuCatalog(entries)


# ---- the user's size rules ------------------------------------------------------


@pytest.mark.parametrize(
    "wording, sku",
    [
        ("Salzburg 44L Cabin Bags (Black & Orange)", "NMHPP0216FS"),
        ("Salzburg 55cm (Cabin) - Blk-Org", "NMHPP0216FS"),
        ("Salzburg 20 inch Black Orange", "NMHPP0216FS"),
        ("Salzburg Small (S) Black & Orange", "NMHPP0216FS"),
        ("Salzburg 76L Black & Orange", "NMHPP0216FM"),
        ("Salzburg 65 cm Black Orange", "NMHPP0216FM"),
        ("Salzburg 24 inch Black Orange", "NMHPP0216FM"),
        ("Salzburg 108L Black Orange", "NMHPP0216FL"),
        ("Salzburg 75cm Black Orange", "NMHPP0216FL"),
        ("Salzburg 28 inch Black Orange", "NMHPP0216FL"),
    ],
)
def test_litre_cm_inch_and_letter_sizes_map_to_single_bag_sku(catalog, wording, sku):
    result = catalog.resolve(wording)
    assert result.status == "resolved"
    assert result.sku == sku


@pytest.mark.parametrize(
    "wording, sku, size",
    [
        ("Salzburg 20-24 Black Orange", "NMHPP0216FSM", "20-24"),
        ("Salzburg Set of 2 (55 cm / 65 cm) Black Orange", "NMHPP0216FSM", "20-24"),
        ("Salzburg 24-28 Black Orange", "NMHPP0216FML", "24-28"),
        ("Salzburg set of 2 44L/76L Black Orange", "NMHPP0216FSM", "20-24"),
        ("Salzburg S3 Black & Orange", "NMHPP0216FSML", "S3"),
        ("Salzburg set of 3 Black Orange", "NMHPP0216FSML", "S3"),
        ("Salzburg 20-24-28 Black Orange", "NMHPP0216FSML", "S3"),
    ],
)
def test_family_sets(catalog, wording, sku, size):
    result = catalog.resolve(wording)
    assert (result.status, result.sku, result.size) == ("resolved", sku, size)


def test_detect_size_labels():
    assert detect_size("44L")[0] == "20"
    assert detect_size("76 ltr")[0] == "24"
    assert detect_size("108 litre")[0] == "28"
    assert detect_size("nothing here")[0] is None


# ---- never guess ----------------------------------------------------------------


def test_missing_size_is_ambiguous_with_candidates(catalog):
    result = catalog.resolve("Salzburg Black Orange")
    assert result.status == "ambiguous"
    assert {"NMHPP0216FS", "NMHPP0216FM"} <= {c["sku"] for c in result.candidates}


def test_conflicting_sizes_are_ambiguous(catalog):
    assert catalog.resolve("Salzburg 44L 65cm Black Orange").status == "ambiguous"


def test_incomplete_colour_shared_by_two_skus_is_ambiguous(catalog):
    result = catalog.resolve("Cairo 55cm Blue")  # Purple&Blue and NavyBlue&Yellow both fit
    assert result.status == "ambiguous"
    assert {c["sku"] for c in result.candidates} == {"NMH81158FS", "NMH81168PS"}


def test_unknown_product_not_found(catalog):
    assert catalog.resolve("Unknownium 55cm Red").status == "not_found"


def test_abbreviated_colours_and_unique_partial_match(catalog):
    assert catalog.resolve("Nile 55cm Blk").sku == "NMH80423CS"
    assert catalog.resolve("Cairo 55cm Navy Blue").sku == "NMH81158FS"


def test_spare_parts_and_virtual_listings_do_not_win(catalog):
    assert catalog.resolve("Paris Dark Green 24 inch").sku == "NMH130431EM"
    assert catalog.resolve("Salzburg S3 Black Orange").sku == "NMHPP0216FSML"  # not the _V


def test_real_code_is_verified(catalog):
    assert catalog.resolve("NMHPP0216FS").status == "verified"
    assert catalog.resolve("NM_Salzburg_Black_Orange_20").sku == "NMHPP0216FS"


# ---- applied to an order ----------------------------------------------------------


def _order(*skus: str, description: str | None = None):
    lines = [
        OrderLine(SKU=sku, Quantity=2, Unit_Price=1750, Total_Cost_Price=3500,
                  SKU_Description=description, GT_Number="N/A")
        for sku in skus
    ]
    gt = GTOrder(gt_number="N/A", order_lines=lines, total_quantity=2 * len(lines),
                 total_price=3500 * len(lines))
    return ReconciledOrder(
        order_id="x", customer="Harris", channel="GT", currency="INR", snapshots=[],
        final_snapshots=[], gt_orders=[gt], total_quantity=gt.total_quantity,
        total_order_value=gt.total_price, order_status="Confirmed",
        reconciliation={}, source_files=[],
    )


def test_apply_catalog_maps_wording_and_flags_the_rest(catalog):
    order = _order("Nile 55cm Blk", "Cairo 55cm Blue", "NMH80423CS", "NMH99999XX")
    log = apply_catalog(order, catalog)
    skus = [line.sku for line in order.gt_orders[0].order_lines]
    assert skus[0] == "NMH80423CS"  # mapped from wording
    assert skus[1] == "Cairo 55cm Blue"  # ambiguous: left untouched
    assert skus[2] == "NMH80423CS"  # already a valid code
    assert [item["status"] for item in log] == ["resolved", "ambiguous", "verified", "unknown_code"]
    assert order.gt_orders[0].order_lines[0].sku_description == "NM_Nile_Black_20"


def test_validator_blocks_unmatched_skus_and_warns_on_mapped_ones(catalog):
    order = _order("Nile 55cm Blk", "Cairo 55cm Blue")
    apply_catalog(order, catalog)
    result = OrderValidator().validate(order)
    assert result.requires_manual_review
    assert result.checks["skus_in_master_list"] is False
    assert any("Cairo 55cm Blue" in e for e in result.errors)
    assert any("mapped to NMH80423CS" in w for w in result.warnings)

    clean = _order("Nile 55cm Blk")
    apply_catalog(clean, catalog)
    ok = OrderValidator().validate(clean)
    assert ok.checks["skus_in_master_list"] is True


def test_missing_attachments_become_validator_warnings(catalog):
    order = _order("NMH80423CS")
    order.reconciliation["missing_attachments"] = ["GT_Order_Template_v1 (30).xlsx"]
    result = OrderValidator().validate(order)
    assert any("GT_Order_Template_v1 (30).xlsx" in w for w in result.warnings)


def test_apply_catalog_without_master_list_is_a_noop(monkeypatch):
    import processing.sku_catalog as module

    monkeypatch.setattr(module, "get_catalog", lambda path=None: None)  # file missing/unreadable
    order = _order("Nile 55cm Blk")
    assert apply_catalog(order) == []
    assert order.gt_orders[0].order_lines[0].sku == "Nile 55cm Blk"  # untouched
    assert "sku_resolution" not in order.reconciliation


# ---- the real master list (only when the workbook is present) -----------------------


def test_real_masterlist_resolves_the_three_forwarded_emails():
    from processing.sku_catalog import MASTERLIST_PATH, get_catalog

    if not MASTERLIST_PATH.exists():
        pytest.skip("masterlist_products_skus.xlsx not present")
    real = get_catalog()
    assert real is not None
    assert real.resolve("Salzburg 55cm (Cabin) - Blk-Org").sku == "NMHPP0216FS"
    assert real.resolve("Nile 55cm Blk").sku == "NMH80423CS"
    assert real.resolve("Cairo 55cm Navy Blue").sku == "NMH81158FS"


# ---- "S2" pairs and bracketed remarks -----------------------------------------------------

EXTRA_ROWS = [
    ("NMH2409346HS", "NM_Oslo_Black_Gold_20"),
    ("NMH2409346HM", "NM_Oslo_Black_Gold_26"),
    ("NMH2409346HSM", "NM_Oslo_Black_Gold_20-26"),
    ("NMH240936JSM_", "NM_Oslo_Grey_20-26"),
    ("NMTB82123CM", "NM_PackingCube_Black_S4"),
]


@pytest.fixture(scope="module")
def pair_catalog() -> SkuCatalog:
    entries = []
    for sku, description in ROWS + EXTRA_ROWS:
        tokens, core, size, virtual = _entry_tokens(description)
        entries.append(CatalogEntry(sku, description, size, tokens, core, virtual=virtual))
    return SkuCatalog(entries)


@pytest.mark.parametrize(
    "wording,sku",
    [
        ("NM_Oslo_Black_Gold_S2", "NMH2409346HSM"),
        ("NM_Oslo_Grey_S2", "NMH240936JSM_"),
        ("Oslo Grey set of 2", "NMH240936JSM_"),
        ("NM_PackingCube_Black_S4 ( Free with Stockholm S-3)", "NMTB82123CM"),
    ],
)
def test_pairs_and_bracketed_remarks_resolve(pair_catalog, wording, sku):
    result = pair_catalog.resolve(wording)
    assert result.ok and result.sku == sku, result


def test_a_pair_is_ambiguous_when_the_product_has_two_two_size_sets(pair_catalog):
    # Salzburg Black Orange has 20-24 AND 24-28: "S2" does not say which
    result = pair_catalog.resolve("NM_Salzburg_Black_Orange_S2")
    assert result.status == "ambiguous"
