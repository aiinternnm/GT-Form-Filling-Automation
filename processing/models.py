"""Internal data structures and validated output models."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from config.settings import STATUS_VALUES


# ---------------------------------------------------------------------------
# Extraction layer
# ---------------------------------------------------------------------------


@dataclass
class ExtractedTable:
    rows: list[list[str]]
    source_reference: str
    headers: list[str] = field(default_factory=list)
    context: str = ""
    sheet_name: str | None = None

    @property
    def all_rows(self) -> list[list[str]]:
        if self.headers:
            return [self.headers, *self.rows]
        return self.rows


@dataclass
class EmailMessage:
    index: int
    sender: str
    recipients: list[str]
    cc: list[str]
    timestamp: datetime | None
    subject: str
    body: str
    tables: list[ExtractedTable]
    source_reference: str
    images: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class ExtractedDocument:
    path: Path
    file_type: str
    text: str
    tables: list[ExtractedTable] = field(default_factory=list)
    messages: list[EmailMessage] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    images: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    source_id: str = ""


# ---------------------------------------------------------------------------
# Evidence / candidate layer
# ---------------------------------------------------------------------------


@dataclass
class LineCandidate:
    sku: str
    description: str
    quantity: float | None
    mrp: float | None
    csp: float | None
    discount_percent: float | None
    value: float | None
    unit_price: float | None
    line_status: str | None
    gt_number: str | None
    order_number: str | None
    evidence_type: str
    source_reference: str
    timestamp: datetime | None
    authority: int
    sku_is_code: bool = True
    raw: dict[str, str] = field(default_factory=dict)


@dataclass
class Snapshot:
    document_source_id: str
    document_kind: str
    party: str | None
    gt_numbers: list[str]
    status: str
    lines: list[LineCandidate]
    timestamp: datetime | None
    authority: int
    source_reference: str
    instructions: list[dict[str, str]] = field(default_factory=list)
    total_quantity: float | None = None
    total_value: float | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    sequence: int = 0


@dataclass
class ReconciledOrder:
    order_id: str
    customer: str
    channel: str
    currency: str
    snapshots: list[Snapshot]
    final_snapshots: list[Snapshot]
    gt_orders: list["GTOrder"]
    total_quantity: float
    total_order_value: float
    order_status: str
    reconciliation: dict[str, Any]
    source_files: list[dict[str, Any]]
    source_total_quantity: float | None = None
    source_total_value: float | None = None
    requires_manual_review_hint: bool = False
    notes: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Output models
# ---------------------------------------------------------------------------


class OrderLine(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    sku: str = Field(alias="SKU")
    quantity: float = Field(alias="Quantity")
    unit_price: float | None = Field(default=None, alias="Unit_Price")
    total_cost_price: float | None = Field(default=None, alias="Total_Cost_Price")
    line_status: str = Field(default="Unknown", alias="Line_Status")
    gt_number: str | None = Field(default=None, alias="GT_Number")
    sku_description: str | None = Field(default=None, alias="SKU_Description")
    mrp: float | None = Field(default=None, alias="MRP")
    csp: float | None = Field(default=None, alias="CSP")
    discount_percent: float | None = Field(default=None, alias="Discount_Percent")
    source_reference: str | None = Field(default=None, alias="Source_Reference")
    order_number: str | None = Field(default=None, alias="Order_Number")

    @field_validator("line_status", mode="before")
    @classmethod
    def _normalise_status(cls, value: Any) -> str:
        if not value:
            return "Unknown"
        return str(value) if str(value) in STATUS_VALUES else str(value)


class GTOrder(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    gt_number: str
    order_lines: list[OrderLine]
    total_quantity: float
    total_price: float
    status: str = "Unknown"
    order_numbers: list[str] = Field(default_factory=list)
    source_references: list[str] = Field(default_factory=list)
    delivery_address: str | None = None
    contact_person: str | None = None
    contact_number: str | None = None
    delivery_date: str | None = None  # ISO yyyy-mm-dd
    customer_code: str | None = None  # Vinculum customer code, when the system email states it


class ValidationResult(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    quantity_verified: bool
    price_calculated: bool
    total_verified: bool
    requires_manual_review: bool
    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    checks: dict[str, bool] = Field(default_factory=dict)
    source_total: float | None = None
    computed_total: float | None = None


class OrderOutput(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    order_id: str
    customer: str
    channel: str = "GT"
    total_quantity: float
    total_order_value: float
    currency: str = "INR"
    order_status: str = "Unknown"
    gt_orders: list[GTOrder]
    validation: ValidationResult
    source_files: list[dict[str, Any]] = Field(default_factory=list)
    reconciliation: dict[str, Any] = Field(default_factory=dict)
    output_file: str | None = None
    source_summary: dict[str, Any] = Field(default_factory=dict)
    generated_at: str | None = None
    schema_version: str = "1.0.0"
