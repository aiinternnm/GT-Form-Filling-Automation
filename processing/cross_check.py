"""Gemini vs Python cross-check: do the two extractors agree about an order?

Both extractors read the same file. When both produce an order and they disagree on
what was ordered (SKUs, quantities, prices), nobody should trust either, so the file
goes to inbox/failed/ with the differences written into its .error.txt.

Only order-defining facts are compared; spelling differences in names/addresses are
not a clash. If Python found nothing in the file (typical for plain request emails,
which are not in the GT-system format) it has no opinion and nothing clashes.
"""

from __future__ import annotations

from typing import Any

from processing.utils import is_real_gt, normalize_gt, normalize_key

QUANTITY_TOLERANCE = 0.0001
UNIT_PRICE_TOLERANCE = 0.05
LINE_TOTAL_TOLERANCE = 1.0
MAX_DIFFERENCES = 20


def _gt_set(order: Any) -> frozenset[str]:
    return frozenset(
        normalize_gt(gt.gt_number) for gt in order.gt_orders if is_real_gt(gt.gt_number)
    )


def _lines(order: Any) -> dict[tuple[str, str], dict[str, float | None]]:
    """(GT or '', SKU) -> quantity / unit price / line total, summed over repeated lines."""
    out: dict[tuple[str, str], dict[str, float | None]] = {}
    for gt in order.gt_orders:
        gt_key = normalize_gt(gt.gt_number) if is_real_gt(gt.gt_number) else ""
        for line in gt.order_lines:
            slot = out.setdefault(
                (gt_key, (line.sku or "").strip().upper()),
                {"quantity": 0.0, "unit_price": line.unit_price, "total": 0.0},
            )
            slot["quantity"] = (slot["quantity"] or 0.0) + (line.quantity or 0.0)
            slot["total"] = (slot["total"] or 0.0) + (line.total_cost_price or 0.0)
            if slot["unit_price"] is None:
                slot["unit_price"] = line.unit_price
    return out


def _pair_orders(
    gemini: list[Any], python: list[Any]
) -> tuple[list[tuple[Any, Any]], list[Any], list[Any]]:
    """Match orders by their real GT numbers, else by customer, else one-to-one."""
    pairs: list[tuple[Any, Any]] = []
    free_py = list(python)
    free_gm: list[Any] = []
    for g_order in gemini:
        key = _gt_set(g_order)
        match = None
        if key:
            match = next((p for p in free_py if _gt_set(p) == key), None)
        else:
            match = next(
                (
                    p
                    for p in free_py
                    if not _gt_set(p) and normalize_key(p.customer) == normalize_key(g_order.customer)
                ),
                None,
            )
        if match is None:
            free_gm.append(g_order)
        else:
            free_py.remove(match)
            pairs.append((g_order, match))
    # a lone leftover on each side without any GT number is the same order
    if len(free_gm) == 1 and len(free_py) == 1 and not _gt_set(free_gm[0]) and not _gt_set(free_py[0]):
        pairs.append((free_gm.pop(), free_py.pop()))
    return pairs, free_gm, free_py


def _num(value: float | None) -> str:
    if value is None:
        return "-"
    return str(int(value)) if float(value).is_integer() else f"{value:g}"


def _label(order: Any) -> str:
    gts = sorted(_gt_set(order))
    return f"{order.customer} ({', '.join(gts)})" if gts else str(order.customer)


def find_clashes(gemini_orders: list[Any], python_orders: list[Any]) -> list[str]:
    """Human-readable differences between the two extractors; [] when they agree.

    Returns [] too when either side produced nothing (no opinion to clash with).
    """
    if not gemini_orders or not python_orders:
        return []
    pairs, only_gemini, only_python = _pair_orders(gemini_orders, python_orders)
    diffs: list[str] = []
    for order in only_gemini:
        diffs.append(f"Only Gemini found the order {_label(order)}; Python did not.")
    for order in only_python:
        diffs.append(f"Only Python found the order {_label(order)}; Gemini did not.")

    for g_order, p_order in pairs:
        g_lines, p_lines = _lines(g_order), _lines(p_order)
        label = _label(g_order)
        for key in sorted(set(g_lines) | set(p_lines)):
            where = f"{label} / {key[1]}" + (f" [{key[0]}]" if key[0] else "")
            if key not in p_lines:
                diffs.append(f"{where}: only Gemini has this SKU (qty {_num(g_lines[key]['quantity'])}).")
                continue
            if key not in g_lines:
                diffs.append(f"{where}: only Python has this SKU (qty {_num(p_lines[key]['quantity'])}).")
                continue
            g, p = g_lines[key], p_lines[key]
            if abs((g["quantity"] or 0) - (p["quantity"] or 0)) > QUANTITY_TOLERANCE:
                diffs.append(
                    f"{where}: quantity Gemini {_num(g['quantity'])} vs Python {_num(p['quantity'])}."
                )
            # A rounded line value (1,079) against the exact price (1,079.28) differs by
            # under a rupee in total: allow that much per line, spread over the quantity.
            quantity = max(g["quantity"] or 0.0, p["quantity"] or 0.0, 1.0)
            price_tolerance = max(UNIT_PRICE_TOLERANCE, LINE_TOTAL_TOLERANCE / quantity)
            if (
                g["unit_price"] is not None
                and p["unit_price"] is not None
                and abs(g["unit_price"] - p["unit_price"]) > price_tolerance
            ):
                diffs.append(
                    f"{where}: unit price Gemini {_num(g['unit_price'])} vs Python {_num(p['unit_price'])}."
                )
            if abs((g["total"] or 0) - (p["total"] or 0)) > LINE_TOTAL_TOLERANCE:
                diffs.append(
                    f"{where}: line total Gemini {_num(g['total'])} vs Python {_num(p['total'])}."
                )
    if len(diffs) > MAX_DIFFERENCES:
        extra = len(diffs) - MAX_DIFFERENCES
        diffs = diffs[:MAX_DIFFERENCES] + [f"... and {extra} more difference(s)."]
    return diffs
