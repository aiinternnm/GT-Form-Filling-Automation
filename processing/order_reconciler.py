"""Reconcile order evidence into per-GT final orders.

Authority ranking is combined with chronology and context:

1. A system allocation/confirmation record is the strongest evidence.
2. A system-generated GT creation/confirmation email is next.
3. Revised requests and original requests are weaker evidence.
4. Available-inventory quantities are informational and are never substituted
   for requested quantities.

The latest timestamp alone never decides the outcome.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from typing import Any, Iterable

from config.settings import AUTHORITY, Settings, get_settings
from processing.logging_setup import get_logger
from processing.models import (
    ExtractedDocument,
    GTOrder,
    LineCandidate,
    OrderLine,
    ReconciledOrder,
    Snapshot,
)
from processing.utils import (
    is_real_gt,
    normalize_description,
    normalize_key,
    normalize_whitespace,
    round_money,
    stable_hash,
)

logger = get_logger()

ACTIONABLE_STATUSES = {"Confirmed", "Allocated", "Auto-approved"}
NON_ACTIONABLE_STATUSES = {"Pending approval", "Rejected", "On hold", "Unknown"}
STATUS_PRIORITY = (
    "Rejected",
    "On hold",
    "Pending approval",
    "Allocated",
    "Confirmed",
    "Auto-approved",
    "Unknown",
)
AUTHORITY_RANKING = [
    "allocation_record",
    "system_gt_creation",
    "revised_request",
    "request",
    "instruction",
    "available_inventory",
]


class OrderReconciler:
    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()

    def reconcile(
        self,
        snapshots: list[Snapshot],
        documents: list[ExtractedDocument],
    ) -> list[ReconciledOrder]:
        documents_by_source = {document.source_id: document for document in documents}
        groups = self._group_snapshots(snapshots)
        orders: list[ReconciledOrder] = []
        for group in groups:
            if not group:
                continue
            order = self._reconcile_group(group, documents_by_source)
            if order is not None:
                orders.append(order)
        orders.sort(key=lambda item: (item.customer.lower(), item.order_id))
        return orders

    # ------------------------------------------------------------------
    # Grouping
    # ------------------------------------------------------------------

    def _group_snapshots(self, snapshots: list[Snapshot]) -> list[list[Snapshot]]:
        by_document: dict[str, list[Snapshot]] = defaultdict(list)
        for snapshot in snapshots:
            by_document[snapshot.document_source_id].append(snapshot)

        document_groups: list[list[Snapshot]] = []
        for document_snapshots in by_document.values():
            document_groups.extend(_split_document_by_party(document_snapshots))

        # Merge groups that share a GT number.
        merged = _union_by_gt(document_groups)

        # Attach GT-less groups to a single party group when unambiguous.
        merged = _attach_groupless_orders(merged)

        # A document containing only an instruction with no order identity is
        # not a customer order; keep it out of the output.
        return [
            group
            for group in merged
            if any(snapshot.lines or snapshot.gt_numbers for snapshot in group)
        ]

    # ------------------------------------------------------------------
    # Reconciliation
    # ------------------------------------------------------------------

    def _reconcile_group(
        self,
        snapshots: list[Snapshot],
        documents_by_source: dict[str, ExtractedDocument],
    ) -> ReconciledOrder | None:
        snapshots = sorted(
            snapshots,
            key=lambda item: (
                item.timestamp or datetime.min.replace(tzinfo=timezone.utc),
                item.authority,
                item.sequence,
            ),
        )
        all_gts = _all_gt_numbers(snapshots)
        final_snapshots: list[Snapshot] = []
        final_lines_by_gt: dict[str, list[LineCandidate]] = {}
        final_status_by_gt: dict[str, str] = {}
        tie_conflicts: list[dict[str, Any]] = []

        for gt in sorted(all_gts):
            allocation_candidates = [
                snapshot
                for snapshot in snapshots
                if snapshot.document_kind == "allocation_record"
                and _snapshot_covers_gt(snapshot, gt)
            ]
            system_candidates = [
                snapshot
                for snapshot in snapshots
                if snapshot.document_kind == "system_gt_creation"
                and _snapshot_covers_gt(snapshot, gt)
            ]
            candidates = allocation_candidates or system_candidates
            if not candidates:
                continue
            chosen = _latest(candidates)
            if not chosen:
                continue
            top_ties = [
                candidate
                for candidate in candidates
                if _sort_key(candidate) == _sort_key(chosen)
                and candidate.source_reference != chosen.source_reference
            ]
            if top_ties:
                tie_conflicts.append(
                    {
                        "field": "final_source",
                        "gt_number": gt,
                        "values": [
                            _source_value(candidate.source_reference, candidate.document_kind)
                            for candidate in [chosen, *top_ties]
                        ],
                        "resolved": False,
                        "resolution": "Multiple equally authoritative final records conflict",
                    }
                )
            lines = _lines_for_gt(chosen, gt)
            if not lines:
                continue
            for line in lines:
                line.gt_number = gt
            final_snapshots.append(chosen)
            final_lines_by_gt[gt] = lines
            if chosen.document_kind == "allocation_record":
                final_status_by_gt[gt] = _status_from_lines(lines)
            else:
                final_status_by_gt[gt] = chosen.status

        fallback_snapshot: Snapshot | None = None
        if not final_lines_by_gt:
            line_bearing = [snapshot for snapshot in snapshots if snapshot.lines]
            authoritative = [
                snapshot
                for snapshot in line_bearing
                if snapshot.authority >= AUTHORITY["system_gt_creation"]
            ]
            fallback_snapshot = _latest(authoritative or line_bearing)
            if fallback_snapshot is None:
                return None
            lines = list(fallback_snapshot.lines)
            gt = _fallback_gt(fallback_snapshot, snapshots)
            for line in lines:
                line.gt_number = gt
            final_lines_by_gt[gt] = lines
            final_status_by_gt[gt] = fallback_snapshot.status
            final_snapshots.append(fallback_snapshot)

        customer, party_candidates = _choose_customer(snapshots, final_snapshots)
        gt_orders: list[GTOrder] = []
        for gt in sorted(final_lines_by_gt):
            lines = final_lines_by_gt[gt]
            status = final_status_by_gt.get(gt, "Unknown")
            gt_order = self._build_gt_order(
                gt=gt,
                candidates=lines,
                default_status=status,
            )
            _attach_delivery_details(gt_order, snapshots)
            gt_orders.append(gt_order)

        if not gt_orders:
            return None

        total_quantity = round(sum(order.total_quantity for order in gt_orders), 4)
        total_order_value = round_money(sum(order.total_price for order in gt_orders)) or 0.0
        order_status = _overall_status([order.status for order in gt_orders])

        source_total_quantity, source_total_value = _source_totals(final_snapshots)

        reconciliation = self._build_reconciliation(
            snapshots=snapshots,
            final_snapshots=final_snapshots,
            final_lines_by_gt=final_lines_by_gt,
            gt_orders=gt_orders,
            statuses=[order.status for order in gt_orders],
            party_candidates=party_candidates,
            tie_conflicts=tie_conflicts,
        )

        unresolved = [
            conflict
            for conflict in reconciliation.get("conflicts", [])
            if not conflict.get("resolved", False)
        ]
        # A new request (no real GT number yet) has no system status: "Unknown" or
        # "Pending approval" mean nothing for it, only Rejected / On hold block.
        is_new_request = not any(is_real_gt(gt) for gt in final_lines_by_gt)
        blocking = {"Rejected", "On hold"} if is_new_request else NON_ACTIONABLE_STATUSES
        guessed = any(
            snapshot.metadata.get("columns_inferred") or snapshot.metadata.get("text_parsed")
            for snapshot in final_snapshots
        )
        review_hint = bool(
            order_status in blocking
            or customer == "Unknown Customer"
            or unresolved
            or guessed  # columns/lines were guessed: a human (or Gemini) must confirm them
            or (not is_new_request and any(order.status == "Unknown" for order in gt_orders))
        )

        review_reasons: list[str] = []
        if order_status in blocking:
            review_reasons.append(f"the order status is {order_status}")
        if customer == "Unknown Customer":
            review_reasons.append("the customer could not be identified")
        if unresolved:
            review_reasons.append("the sources disagree and the difference could not be settled")
        if guessed:
            review_reasons.append(
                "the order lines were read from free text or from guessed table columns, "
                "so they must be confirmed (Gemini or a person)"
            )
        if not is_new_request and any(order.status == "Unknown" for order in gt_orders):
            review_reasons.append("a GT number has no known status")
        reconciliation["review_reasons"] = review_reasons

        source_documents = _unique_documents(final_snapshots, documents_by_source)
        source_files = [_source_file_record(document) for document in source_documents]
        gts_for_id = sorted(final_lines_by_gt)
        order_id = stable_hash(
            f"{normalize_key(customer)}|{','.join(gts_for_id) or 'NOGT'}"
        )[:10]

        notes: list[str] = []
        if source_total_value is not None and abs(source_total_value - total_order_value) > 1:
            notes.append(
                "Calculated order value differs from the value stated in the final source; "
                "see validation warnings."
            )
        if fallback_snapshot is not None:
            notes.append(
                "No system-generated final GT/allocation record was found; the latest "
                "line-bearing request was used and manual review is required."
            )

        return ReconciledOrder(
            order_id=order_id,
            customer=customer,
            channel=self.settings.channel,
            currency=self.settings.currency,
            snapshots=snapshots,
            final_snapshots=final_snapshots,
            gt_orders=gt_orders,
            total_quantity=total_quantity,
            total_order_value=total_order_value,
            order_status=order_status,
            reconciliation=reconciliation,
            source_files=source_files,
            source_total_quantity=source_total_quantity,
            source_total_value=source_total_value,
            requires_manual_review_hint=review_hint,
            notes=notes,
        )

    def _build_gt_order(
        self,
        *,
        gt: str,
        candidates: list[LineCandidate],
        default_status: str,
    ) -> GTOrder:
        order_lines = [
            self._build_order_line(candidate, gt=gt, default_status=default_status)
            for candidate in candidates
        ]
        total_quantity = round(sum(line.quantity for line in order_lines), 4)
        total_price = round_money(sum(line.total_cost_price or 0 for line in order_lines)) or 0.0
        return GTOrder(
            gt_number=gt,
            order_lines=order_lines,
            total_quantity=total_quantity,
            total_price=total_price,
            status=default_status,
            order_numbers=sorted(
                {
                    candidate.order_number
                    for candidate in candidates
                    if candidate.order_number
                }
            ),
            source_references=sorted(
                {candidate.source_reference for candidate in candidates}
            ),
        )

    def _build_order_line(
        self,
        candidate: LineCandidate,
        *,
        gt: str,
        default_status: str,
    ) -> OrderLine:
        quantity = candidate.quantity
        unit_price, total_cost_price = _calculate_line_prices(candidate)
        line_status = candidate.line_status or default_status
        if line_status in {"Auto-approved"}:
            line_status = "Confirmed"
        if line_status == "Unknown" and default_status != "Unknown":
            line_status = default_status

        return OrderLine(
            SKU=candidate.sku,
            Quantity=quantity if quantity is not None else 0,
            Unit_Price=unit_price,
            Total_Cost_Price=total_cost_price,
            Line_Status=line_status,
            GT_Number=gt,
            SKU_Description=candidate.description or None,
            MRP=candidate.mrp,
            CSP=candidate.csp,
            Discount_Percent=candidate.discount_percent,
            Source_Reference=candidate.source_reference,
            Order_Number=candidate.order_number,
        )

    # ------------------------------------------------------------------
    # Reconciliation report
    # ------------------------------------------------------------------

    def _build_reconciliation(
        self,
        *,
        snapshots: list[Snapshot],
        final_snapshots: list[Snapshot],
        final_lines_by_gt: dict[str, list[LineCandidate]],
        gt_orders: list[GTOrder],
        statuses: list[str],
        party_candidates: list[str],
        tie_conflicts: list[dict[str, Any]],
    ) -> dict[str, Any]:
        final_refs = sorted({snapshot.source_reference for snapshot in final_snapshots})
        final_authority = max(
            (snapshot.authority for snapshot in final_snapshots), default=0
        )
        strategy = _strategy_name(final_snapshots)
        unique_finals = _unique_snapshots(final_snapshots)
        frozen = any(
            snapshot.document_kind in {"allocation_record", "system_gt_creation"}
            for snapshot in unique_finals
        )

        all_lines = [line for snapshot in snapshots for line in snapshot.lines]
        quantity_history = _build_line_history(all_lines, gt_orders)
        price_history = _build_price_history(all_lines, gt_orders)
        unfulfilled = _unfulfilled_requested_lines(all_lines, gt_orders)

        conflicts: list[dict[str, Any]] = list(tie_conflicts)
        for entry in quantity_history:
            values = {
                item["evidence_type"]: item["quantity"]
                for item in entry["values"]
                if item.get("quantity") is not None
                and item["evidence_type"]
                in {"requested", "gt_created", "allocated", "confirmed"}
            }
            distinct = {round(value, 4) for value in values.values()}
            if len(distinct) > 1:
                conflicts.append(
                    {
                        "field": "quantity",
                        "sku": entry["sku"],
                        "sku_description": entry["description"],
                        "values": entry["values"],
                        "resolved": frozen,
                        "resolution": (
                            "Final authoritative GT/allocation record supersedes earlier "
                            "requested and GT-created quantities"
                            if frozen
                            else "No authoritative final record; quantities disagree"
                        ),
                    }
                )

        if unfulfilled:
            conflicts.append(
                {
                    "field": "sku_presence",
                    "values": [
                        {
                            "sku": item["sku"],
                            "description": item["description"],
                            "quantity": item["quantity"],
                            "source": item["source_reference"],
                            "evidence_type": "requested",
                        }
                        for item in unfulfilled
                    ],
                    "resolved": frozen,
                    "resolution": (
                        "Requested SKU is not present in the final system GT/allocation record; "
                        "the final system record is treated as authoritative"
                        if frozen
                        else "Requested SKU has no final GT confirmation"
                    ),
                }
            )

        distinct_parties = {party for party in party_candidates if party}
        if len(distinct_parties) > 1:
            conflicts.append(
                {
                    "field": "customer",
                    "values": [
                        {"value": party, "source": "document evidence"}
                        for party in sorted(distinct_parties)
                    ],
                    "resolved": False,
                    "resolution": "Multiple party names were found for the same order",
                }
            )

        instructions = [
            {
                "type": instruction["type"],
                "matched_text": instruction["matched_text"],
                "timestamp": snapshot.timestamp.isoformat() if snapshot.timestamp else None,
                "source_reference": snapshot.source_reference,
                "document_kind": snapshot.document_kind,
            }
            for snapshot in snapshots
            for instruction in snapshot.instructions
        ]

        notes: list[str] = []
        if not unique_finals or all(
            snapshot.document_kind in {"request", "revised_request"}
            for snapshot in unique_finals
        ):
            notes.append("No system-generated GT/allocation record was used.")
        if any(order.status in NON_ACTIONABLE_STATUSES for order in gt_orders):
            notes.append(
                "Order status is not actionable based on the available evidence."
            )

        return {
            "strategy": strategy,
            "authority_ranking": AUTHORITY_RANKING,
            "final_authority": final_authority,
            "final_sources": final_refs,
            "status_summary": dict(Counter(statuses)),
            "snapshots": [_snapshot_summary(snapshot) for snapshot in snapshots],
            "instructions": instructions,
            "quantity_history": quantity_history,
            "price_history": price_history,
            "unfulfilled_requested_lines": unfulfilled,
            "conflicts": conflicts,
            "notes": notes,
        }


# ---------------------------------------------------------------------------
# Grouping helpers
# ---------------------------------------------------------------------------


def _snapshot_gt_set(snapshot: Snapshot) -> set[str]:
    result = set(snapshot.gt_numbers)
    result.update(line.gt_number for line in snapshot.lines if line.gt_number)
    return result


def _split_document_by_party(snapshots: list[Snapshot]) -> list[list[Snapshot]]:
    parties = {snapshot.party for snapshot in snapshots if snapshot.party}
    if len(parties) <= 1:
        return [snapshots]

    groups: dict[str, list[Snapshot]] = {}
    for snapshot in snapshots:
        party = snapshot.party
        if party:
            groups.setdefault(party, []).append(snapshot)

    # Attach evidence without a party to the party group whose GT set matches.
    remaining = [snapshot for snapshot in snapshots if not snapshot.party]
    for snapshot in remaining:
        gt_set = _snapshot_gt_set(snapshot)
        matches = [
            party
            for party, group in groups.items()
            if gt_set and any(gt_set & _snapshot_gt_set(item) for item in group)
        ]
        if len(matches) == 1:
            groups[matches[0]].append(snapshot)
        elif len(groups) == 1:
            next(iter(groups.values())).append(snapshot)
        else:
            groups.setdefault("Unknown Customer", []).append(snapshot)
    return list(groups.values())


def _union_by_gt(groups: list[list[Snapshot]]) -> list[list[Snapshot]]:
    parent = list(range(len(groups)))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(left: int, right: int) -> None:
        left_root, right_root = find(left), find(right)
        if left_root != right_root:
            parent[right_root] = left_root

    gt_sets = [set().union(*[_snapshot_gt_set(snapshot) for snapshot in group]) for group in groups]
    for left in range(len(groups)):
        for right in range(left + 1, len(groups)):
            if gt_sets[left] & gt_sets[right]:
                union(left, right)

    merged: dict[int, list[Snapshot]] = defaultdict(list)
    for index, group in enumerate(groups):
        merged[find(index)].extend(group)
    return list(merged.values())


def _attach_groupless_orders(groups: list[list[Snapshot]]) -> list[list[Snapshot]]:
    with_gt = [group for group in groups if _group_gts(group)]
    without_gt = [group for group in groups if not _group_gts(group)]
    if not without_gt:
        return groups

    result = list(with_gt)
    for group in without_gt:
        parties = {snapshot.party for snapshot in group if snapshot.party}
        matches = [
            candidate
            for candidate in with_gt
            if parties
            and parties
            & {snapshot.party for snapshot in candidate if snapshot.party}
        ]
        if len(matches) == 1:
            matches[0].extend(group)
        elif parties and not matches:
            result.append(group)
        elif not parties and len(with_gt) == 1:
            with_gt[0].extend(group)
        else:
            result.append(group)
    return result


def _group_gts(group: list[Snapshot]) -> set[str]:
    result: set[str] = set()
    for snapshot in group:
        result.update(_snapshot_gt_set(snapshot))
    return result


# ---------------------------------------------------------------------------
# Selection helpers
# ---------------------------------------------------------------------------


def _all_gt_numbers(snapshots: list[Snapshot]) -> set[str]:
    result: set[str] = set()
    for snapshot in snapshots:
        result.update(_snapshot_gt_set(snapshot))
    return result


def _snapshot_covers_gt(snapshot: Snapshot, gt: str) -> bool:
    if gt in snapshot.gt_numbers:
        return True
    return any(line.gt_number == gt for line in snapshot.lines)


def _lines_for_gt(snapshot: Snapshot, gt: str) -> list[LineCandidate]:
    direct = [line for line in snapshot.lines if line.gt_number == gt]
    if direct:
        return direct
    if gt in snapshot.gt_numbers and len(snapshot.gt_numbers) == 1:
        return list(snapshot.lines)
    return []


def _sort_key(snapshot: Snapshot) -> tuple[datetime, int, int]:
    return (
        snapshot.timestamp or datetime.min.replace(tzinfo=timezone.utc),
        snapshot.authority,
        snapshot.sequence,
    )


def _latest(candidates: list[Snapshot]) -> Snapshot | None:
    if not candidates:
        return None
    return max(candidates, key=_sort_key)


def _fallback_gt(snapshot: Snapshot, snapshots: list[Snapshot]) -> str:
    if snapshot.gt_numbers:
        return snapshot.gt_numbers[0]
    for candidate in reversed(snapshots):
        if candidate.gt_numbers:
            return candidate.gt_numbers[0]
    return "UNKNOWN"


def _status_from_lines(lines: Iterable[LineCandidate]) -> str:
    statuses = [line.line_status for line in lines if line.line_status]
    if not statuses:
        return "Unknown"
    unique = list(dict.fromkeys(statuses))
    if len(unique) == 1:
        return unique[0] or "Unknown"
    if "Rejected" in unique:
        return "Rejected"
    if "On hold" in unique:
        return "On hold"
    if "Pending approval" in unique:
        return "Pending approval"
    if "Allocated" in unique:
        return "Allocated"
    if "Confirmed" in unique:
        return "Confirmed"
    return unique[0] or "Unknown"


def _overall_status(statuses: list[str]) -> str:
    if not statuses:
        return "Unknown"
    unique = list(dict.fromkeys(statuses))
    if len(unique) == 1:
        return unique[0]
    for status in STATUS_PRIORITY:
        if status in unique:
            return status
    return unique[0]


def _choose_customer(
    snapshots: list[Snapshot], final_snapshots: list[Snapshot]
) -> tuple[str, list[str]]:
    candidates = [
        snapshot.party
        for snapshot in snapshots
        if snapshot.party and snapshot.party.lower() not in {"unknown", "unknown customer"}
    ]
    if not candidates:
        return "Unknown Customer", []

    final_parties = [
        snapshot.party for snapshot in final_snapshots if snapshot.party
    ]
    if final_parties:
        counts = Counter(final_parties)
        return counts.most_common(1)[0][0], candidates
    counts = Counter(candidates)
    return counts.most_common(1)[0][0], candidates


# ---------------------------------------------------------------------------
# Price calculations
# ---------------------------------------------------------------------------


def _calculate_line_prices(candidate: LineCandidate) -> tuple[float | None, float | None]:
    quantity = candidate.quantity
    if quantity is None or quantity <= 0:
        return None, None

    if candidate.value is not None:
        total = round_money(candidate.value)
        if total is None:
            return None, None
        unit = round_money(total / quantity)
        return unit, total

    if candidate.unit_price is not None:
        unit = round_money(candidate.unit_price)
        if unit is None:
            return None, None
        return unit, round_money(unit * quantity)

    if candidate.csp is not None:
        discount = candidate.discount_percent or 0.0
        effective = candidate.csp * (1 - discount / 100.0)
        return round_money(effective), round_money(effective * quantity)

    return None, None


# ---------------------------------------------------------------------------
# Reporting helpers
# ---------------------------------------------------------------------------


def _source_value(source_reference: str, kind: str) -> dict[str, Any]:
    return {
        "value": source_reference,
        "source": source_reference,
        "evidence_type": kind,
    }


def _snapshot_summary(snapshot: Snapshot) -> dict[str, Any]:
    return {
        "document_kind": snapshot.document_kind,
        "party": snapshot.party,
        "gt_numbers": snapshot.gt_numbers,
        "status": snapshot.status,
        "line_count": len(snapshot.lines),
        "total_quantity": snapshot.total_quantity,
        "total_value": snapshot.total_value,
        "authority": snapshot.authority,
        "timestamp": snapshot.timestamp.isoformat() if snapshot.timestamp else None,
        "source_reference": snapshot.source_reference,
        "instructions": snapshot.instructions,
        "notes": snapshot.notes,
    }


def _build_line_history(
    lines: list[LineCandidate], gt_orders: list[GTOrder]
) -> list[dict[str, Any]]:
    final_keys: list[tuple[str, str]] = []
    for order in gt_orders:
        for line in order.order_lines:
            key = normalize_description(line.sku_description) or normalize_description(line.sku)
            final_keys.append((key, line.sku))

    entries: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for key, sku in final_keys:
        if not key or key in seen_keys:
            continue
        seen_keys.add(key)
        matches = [
            line
            for line in lines
            if _line_matches_key(line, key, sku)
        ]
        if not matches:
            continue
        entries.append(
            {
                "sku": sku,
                "description": matches[0].description,
                "values": [
                    {
                        "quantity": line.quantity,
                        "evidence_type": line.evidence_type,
                        "line_status": line.line_status,
                        "gt_number": line.gt_number,
                        "source_reference": line.source_reference,
                        "timestamp": line.timestamp.isoformat() if line.timestamp else None,
                        "sku": line.sku,
                        "description": line.description,
                    }
                    for line in sorted(
                        matches,
                        key=lambda item: (
                            item.timestamp or datetime.min.replace(tzinfo=timezone.utc),
                            item.evidence_type,
                        ),
                    )
                ],
            }
        )
    return entries


def _build_price_history(
    lines: list[LineCandidate], gt_orders: list[GTOrder]
) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for order in gt_orders:
        for final_line in order.order_lines:
            key = normalize_description(final_line.sku_description) or normalize_description(
                final_line.sku
            )
            if not key or key in seen:
                continue
            seen.add(key)
            matches = [
                line for line in lines if _line_matches_key(line, key, final_line.sku)
            ]
            prices = [
                {
                    "csp": line.csp,
                    "unit_price": line.unit_price,
                    "value": line.value,
                    "discount_percent": line.discount_percent,
                    "evidence_type": line.evidence_type,
                    "gt_number": line.gt_number,
                    "source_reference": line.source_reference,
                }
                for line in matches
                if any(
                    value is not None
                    for value in (line.csp, line.unit_price, line.value)
                )
            ]
            if prices:
                entries.append(
                    {
                        "sku": final_line.sku,
                        "description": final_line.sku_description,
                        "values": prices,
                    }
                )
    return entries


def _line_matches_key(line: LineCandidate, key: str, sku: str) -> bool:
    description_key = normalize_description(line.description)
    sku_key = normalize_description(line.sku)
    return key in {description_key, sku_key} or normalize_key(line.sku) == normalize_key(sku)


def _unfulfilled_requested_lines(
    lines: list[LineCandidate], gt_orders: list[GTOrder]
) -> list[dict[str, Any]]:
    final_keys: set[str] = set()
    for order in gt_orders:
        for line in order.order_lines:
            final_keys.add(normalize_description(line.sku_description))
            final_keys.add(normalize_description(line.sku))
    final_keys.discard("")

    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for line in lines:
        if line.evidence_type not in {"requested", "revised"}:
            continue
        key = normalize_description(line.description) or normalize_description(line.sku)
        if not key or key in final_keys or key in seen:
            continue
        seen.add(key)
        result.append(
            {
                "sku": line.sku,
                "description": line.description,
                "quantity": line.quantity,
                "source_reference": line.source_reference,
                "timestamp": line.timestamp.isoformat() if line.timestamp else None,
            }
        )
    return result


def _strategy_name(final_snapshots: Iterable[Snapshot]) -> str:
    kinds = {snapshot.document_kind for snapshot in final_snapshots}
    if "allocation_record" in kinds:
        return "final_system_allocation"
    if "system_gt_creation" in kinds:
        return "system_gt_confirmation"
    if kinds & {"request", "revised_request"}:
        return "latest_request_only"
    return "unknown"


def _source_totals(final_snapshots: Iterable[Snapshot]) -> tuple[float | None, float | None]:
    snapshots = _unique_snapshots(list(final_snapshots))
    quantities = [
        snapshot.total_quantity
        for snapshot in snapshots
        if snapshot.total_quantity is not None
    ]
    values = [
        snapshot.total_value for snapshot in snapshots if snapshot.total_value is not None
    ]
    return (
        round(sum(quantities), 4) if quantities else None,
        round_money(sum(values)) if values else None,
    )


def _unique_snapshots(snapshots: list[Snapshot]) -> list[Snapshot]:
    seen: set[str] = set()
    result: list[Snapshot] = []
    for snapshot in snapshots:
        if snapshot.source_reference in seen:
            continue
        seen.add(snapshot.source_reference)
        result.append(snapshot)
    return result


def _unique_documents(
    snapshots: Iterable[Snapshot],
    documents_by_source: dict[str, ExtractedDocument],
) -> list[ExtractedDocument]:
    seen: set[str] = set()
    result: list[ExtractedDocument] = []
    for snapshot in snapshots:
        source_id = snapshot.document_source_id
        if source_id in seen:
            continue
        document = documents_by_source.get(source_id)
        if document is None:
            continue
        seen.add(source_id)
        result.append(document)
    return result


def _source_file_record(document: ExtractedDocument) -> dict[str, Any]:
    return {
        "file": document.metadata.get("relative_path", document.path.name),
        "filename": document.path.name,
        "sha256": document.source_id,
        "type": document.file_type,
        "message_count": len(document.messages),
        "table_count": len(document.tables),
    }


_CONTACT_RE = re.compile(r"^(?P<name>.*?)\s*\(?\s*(?P<number>\+?[\d][\d\s\-]{6,})\s*\)?\s*$")


def _iso_date(value: str | None) -> str | None:
    if not value:
        return None
    for fmt in ("%d-%b-%Y", "%d-%B-%Y", "%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(value.strip(), fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _attach_delivery_details(gt_order: GTOrder, snapshots: list[Snapshot]) -> None:
    """Copy delivery address / contact / date from the newest GT-creation evidence."""
    for snapshot in snapshots:  # the Vinculum customer code, when the system email states it
        code = normalize_whitespace(snapshot.metadata.get("customer_code"))
        if code and gt_order.gt_number in snapshot.gt_numbers:
            gt_order.customer_code = code
            break
    candidates = [
        s
        for s in snapshots
        if gt_order.gt_number in s.gt_numbers and s.metadata.get("delivery_address")
    ]
    if not candidates:
        return
    newest = max(candidates, key=lambda s: (s.timestamp or datetime.min.replace(tzinfo=timezone.utc), s.sequence))
    meta = newest.metadata
    gt_order.delivery_address = normalize_whitespace(meta.get("delivery_address")) or None
    gt_order.delivery_date = _iso_date(meta.get("delivery_date"))
    contact = normalize_whitespace(meta.get("contact"))
    if contact:
        match = _CONTACT_RE.match(contact)
        if match:
            gt_order.contact_person = match.group("name").strip(" ,-") or None
            gt_order.contact_number = re.sub(r"\D", "", match.group("number"))[-10:] or None
        else:
            gt_order.contact_person = contact
