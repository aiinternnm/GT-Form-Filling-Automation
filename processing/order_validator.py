"""Business validation for reconciled orders."""

from __future__ import annotations

from config.settings import STATUS_VALUES, Settings, get_settings
from processing.models import OrderLine, ReconciledOrder, ValidationResult
from processing.utils import is_real_gt, is_sku_code

ACTIONABLE_STATUSES = {"Confirmed", "Allocated", "Auto-approved"}
NON_ACTIONABLE_STATUSES = {"Pending approval", "Rejected", "On hold", "Unknown"}


class OrderValidator:
    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()

    def validate(self, order: ReconciledOrder) -> ValidationResult:
        lines = [line for gt_order in order.gt_orders for line in gt_order.order_lines]
        errors: list[str] = []
        warnings: list[str] = []
        checks: dict[str, bool] = {}

        checks["has_order_lines"] = bool(lines)
        if not lines:
            errors.append("Order contains no order lines.")

        checks["customer_identified"] = (
            bool(order.customer) and order.customer != "Unknown Customer"
        )
        if not checks["customer_identified"]:
            errors.append("Customer/party name could not be identified.")

        # A GT number is NOT required: for a new order request the form creates it after
        # the human approves the preview. It is only recorded here for information.
        gt_numbers = [gt_order.gt_number for gt_order in order.gt_orders]
        real_gts = [gt for gt in gt_numbers if is_real_gt(gt)]
        checks["has_gt_number"] = bool(gt_numbers) and len(real_gts) == len(gt_numbers)
        is_new_request = not real_gts
        checks["new_order_request"] = is_new_request

        checks["all_skus_present"] = all(bool(line.sku.strip()) for line in lines) if lines else False
        if not checks["all_skus_present"]:
            errors.append("One or more order lines are missing an SKU.")

        checks["all_skus_look_like_codes"] = all(
            is_sku_code(line.sku) for line in lines if line.sku
        ) if lines else False
        if lines and not checks["all_skus_look_like_codes"]:
            errors.append(
                "One or more final SKU values look like descriptions rather than GT SKU codes."
            )

        # SKU master list (masterlist_products_skus.xlsx): every code must exist in it.
        sku_log = order.reconciliation.get("sku_resolution") or []
        if sku_log:
            bad = [item for item in sku_log if item.get("status") not in {"verified", "resolved"}]
            checks["skus_in_master_list"] = not bad
            for item in bad:
                cands = ", ".join(c["sku"] for c in (item.get("candidates") or [])[:4])
                errors.append(
                    f"SKU '{item.get('input')}' could not be matched to the master list "
                    f"({item.get('status')}: {item.get('reason')})"
                    + (f"; candidates: {cands}" if cands else "")
                    + "."
                )
            for item in sku_log:
                if item.get("status") == "resolved":
                    warnings.append(
                        f"SKU '{item.get('input')}' mapped to {item.get('sku')} "
                        f"({item.get('description')}) via the master list - please confirm."
                    )
        for missing in order.reconciliation.get("missing_attachments") or []:
            warnings.append(f"Email lists attachment '{missing}' but it was not supplied.")

        checks["quantities_positive"] = all(
            line.quantity is not None and line.quantity > 0 for line in lines
        ) if lines else False
        if not checks["quantities_positive"]:
            errors.append("One or more order lines have an invalid or non-positive quantity.")

        checks["prices_present"] = all(
            line.unit_price is not None and line.total_cost_price is not None
            for line in lines
        ) if lines else False
        if not checks["prices_present"]:
            errors.append("One or more order lines are missing a unit price or total price.")

        checks["line_totals_reconcile"] = all(
            _line_total_matches(line, self.settings) for line in lines
        ) if lines else False
        if not checks["line_totals_reconcile"]:
            errors.append("One or more line totals do not equal Quantity x Unit Price.")

        gt_totals_ok = all(
            _amounts_match(
                gt_order.total_price,
                sum(line.total_cost_price or 0 for line in gt_order.order_lines),
                self.settings,
            )
            for gt_order in order.gt_orders
        )
        order_totals_ok = _amounts_match(
            order.total_order_value,
            sum(gt_order.total_price for gt_order in order.gt_orders),
            self.settings,
        )
        checks["gt_totals_reconcile"] = gt_totals_ok and order_totals_ok
        if not checks["gt_totals_reconcile"]:
            errors.append("GT or order totals do not reconcile with line totals.")

        source_total_ok = True
        if order.source_total_value is not None:
            source_total_ok = _amounts_match(
                order.total_order_value, order.source_total_value, self.settings
            )
            if not source_total_ok:
                errors.append(
                    "Calculated order total does not match the final source order total."
                )
        else:
            warnings.append(
                "The final source record did not state a total order value; "
                "the total was calculated from line items."
            )
        checks["source_totals_reconcile"] = source_total_ok

        source_quantity_ok = True
        if order.source_total_quantity is not None:
            source_quantity_ok = _quantity_match(
                order.total_quantity, order.source_total_quantity, self.settings
            )
            if not source_quantity_ok:
                errors.append(
                    "Calculated total quantity does not match the final source quantity."
                )
        checks["source_quantity_reconcile"] = source_quantity_ok

        checks["status_supported"] = order.order_status in STATUS_VALUES
        if not checks["status_supported"]:
            errors.append("Order status is not one of the supported status values.")

        # A new request has no system status yet ("Unknown"/"Pending approval" mean nothing
        # for it); only an explicit Rejected / On hold still blocks it.
        blocking_statuses = (
            {"Rejected", "On hold"} if is_new_request else NON_ACTIONABLE_STATUSES
        )
        checks["status_actionable"] = (
            order.order_status not in blocking_statuses
            if is_new_request
            else order.order_status in ACTIONABLE_STATUSES
        )
        status_blocks = order.order_status in blocking_statuses
        if status_blocks:
            warnings.append(
                f"Order status '{order.order_status}' is not actionable without further evidence."
            )

        conflicts = order.reconciliation.get("conflicts", [])
        unresolved = [conflict for conflict in conflicts if not conflict.get("resolved", False)]
        checks["conflicts_resolved"] = not unresolved
        for conflict in unresolved:
            errors.append(
                f"Unresolved conflict: {conflict.get('field')} "
                f"(SKU: {conflict.get('sku', 'n/a')})."
            )

        for conflict in conflicts:
            if conflict.get("resolved") and conflict.get("field") == "quantity":
                warnings.append(
                    f"Quantity for {conflict.get('sku')} changed between documents; "
                    "final authoritative value was used."
                )

        unfulfilled = order.reconciliation.get("unfulfilled_requested_lines", [])
        for item in unfulfilled:
            warnings.append(
                f"Requested SKU {item.get('description') or item.get('sku')} "
                f"(qty {item.get('quantity')}) is absent from the final record."
            )

        for line in lines:
            _add_rounding_warning(line, warnings, self.settings)

        requires_review = bool(
            errors
            or status_blocks
            or unresolved
            or order.requires_manual_review_hint
        )

        return ValidationResult(
            quantity_verified=checks["quantities_positive"] and source_quantity_ok,
            price_calculated=checks["prices_present"] and checks["line_totals_reconcile"],
            total_verified=(
                checks["gt_totals_reconcile"]
                and source_total_ok
                and source_quantity_ok
            ),
            requires_manual_review=requires_review,
            errors=errors,
            warnings=warnings,
            checks=checks,
            source_total=order.source_total_value,
            computed_total=order.total_order_value,
        )


def _line_total_matches(line: OrderLine, settings: Settings) -> bool:
    if line.unit_price is None or line.total_cost_price is None or line.quantity is None:
        return False
    expected = line.quantity * line.unit_price
    return _amounts_match(line.total_cost_price, expected, settings)


def _amounts_match(left: float | None, right: float | None, settings: Settings) -> bool:
    if left is None or right is None:
        return False
    difference = abs(left - right)
    if difference <= settings.amount_abs_tolerance:
        return True
    denominator = max(abs(left), abs(right), 1e-9)
    return (difference / denominator) <= settings.amount_pct_tolerance


def _quantity_match(left: float | None, right: float | None, settings: Settings) -> bool:
    if left is None or right is None:
        return False
    return abs(left - right) <= settings.quantity_tolerance


def _add_rounding_warning(
    line: OrderLine, warnings: list[str], settings: Settings
) -> None:
    if line.csp is None or line.discount_percent is None or line.total_cost_price is None:
        return
    if line.quantity is None:
        return
    effective = line.csp * (1 - line.discount_percent / 100.0)
    expected_total = effective * line.quantity
    if not _amounts_match(line.total_cost_price, expected_total, settings):
        return
    difference = abs(line.total_cost_price - expected_total)
    if difference > 0.009:
        warnings.append(
            f"Line {line.sku} uses the source-stated total "
            f"{line.total_cost_price} (CSP x discount gives {round(expected_total, 2)}; "
            f"rounding difference {round(difference, 2)})."
        )
