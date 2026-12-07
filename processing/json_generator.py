"""Build, schema-validate, and atomically write order JSON files."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from config.settings import Settings, get_settings
from processing.logging_setup import get_logger
from processing.models import OrderOutput, ReconciledOrder, ValidationResult
from processing.utils import clean_json, slugify

logger = get_logger()

try:
    import jsonschema
except ImportError:  # pragma: no cover
    jsonschema = None


class SchemaValidationError(ValueError):
    pass


def build_order_output(
    order: ReconciledOrder,
    validation: ValidationResult,
    settings: Settings | None = None,
) -> OrderOutput:
    settings = settings or get_settings()
    return OrderOutput(
        order_id=order.order_id,
        customer=order.customer,
        channel=order.channel,
        total_quantity=order.total_quantity,
        total_order_value=order.total_order_value,
        currency=order.currency,
        order_status=order.order_status,
        gt_orders=order.gt_orders,
        validation=validation,
        source_files=order.source_files,
        reconciliation=order.reconciliation,
        generated_at=datetime.now(tz=timezone.utc).isoformat(),
        schema_version=settings.schema_version,
    )


def order_payload(order_output: OrderOutput) -> dict[str, Any]:
    payload = order_output.model_dump(by_alias=True, exclude_none=False, mode="python")
    return clean_json(payload)


def validate_payload(payload: dict[str, Any], schema_path: Path) -> None:
    if jsonschema is None:
        raise SchemaValidationError("jsonschema is not installed; cannot validate output")
    if not schema_path.exists():
        raise SchemaValidationError(f"Schema not found: {schema_path}")
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    try:
        jsonschema.validate(instance=payload, schema=schema)
    except jsonschema.ValidationError as exc:
        location = "/".join(str(part) for part in exc.path)
        raise SchemaValidationError(
            f"Generated order failed schema validation at '{location or '<root>'}': "
            f"{exc.message}"
        ) from exc


def source_summary(order_output: OrderOutput) -> dict[str, Any]:
    """Human-readable description of which input files produced this order."""
    files = order_output.source_files or []
    return {
        "source_count": len(files),
        "sources": [
            {"filename": f.get("filename"), "type": f.get("type"), "path": f.get("file")}
            for f in files
        ],
        "gt_numbers": [gt.gt_number for gt in order_output.gt_orders],
    }


def output_filename(order_output: OrderOutput) -> str:
    """customer__GTs__sourcetype-sourcename__orderid.json"""
    customer_slug = slugify(order_output.customer, fallback="customer")
    gts = [g.gt_number for g in order_output.gt_orders] or ["no_gt"]
    gt_part = "-".join(slugify(g, fallback="no_gt") for g in gts[:3])
    if len(gts) > 3:
        gt_part += f"-plus{len(gts) - 3}"
    files = order_output.source_files or []
    if files:
        first = files[0]
        stem = Path(str(first.get("filename") or "source")).stem
        src_part = f"{slugify(first.get('type'), fallback='file')}-{slugify(stem, fallback='source')[:40].rstrip('_')}"
        if len(files) > 1:
            src_part += f"-plus{len(files) - 1}"
    else:
        src_part = "no_source"
    return f"{customer_slug}__{gt_part}__{src_part}__{order_output.order_id}.json"


def write_order_json(
    order_output: OrderOutput,
    settings: Settings | None = None,
    *,
    validate_schema: bool = True,
) -> Path:
    settings = settings or get_settings()
    settings.orders_dir.mkdir(parents=True, exist_ok=True)
    order_output.output_file = output_filename(order_output)
    order_output.source_summary = source_summary(order_output)
    payload = order_payload(order_output)
    if validate_schema:
        validate_payload(payload, settings.schema_path)

    target = settings.orders_dir / order_output.output_file
    temporary = target.with_suffix(target.suffix + ".tmp")
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    temporary.write_text(text + "\n", encoding="utf-8")
    os.replace(temporary, target)
    logger.info("Wrote order JSON: %s", target)
    return target
