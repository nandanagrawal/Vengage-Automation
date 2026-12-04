"""Filterable invoice-line report with Excel download.

Filters: customer(s) → service(s) → month range. One row per invoice line item
(app-generated invoices only, amounts excl. GST); a second sheet lists the
matching invoices with GST and GST-inclusive totals.
"""
from __future__ import annotations

import io
import re
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from openpyxl import Workbook
from openpyxl.styles import Font
from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.core.config import settings
from app.db.session import get_db
from app.models.generated_invoice import GeneratedInvoice, GeneratedInvoiceLineItem
from app.models.user import User

router = APIRouter()

_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
PREVIEW_LIMIT = 500
_LI = GeneratedInvoiceLineItem


def _check_month(m: str | None) -> None:
    if m is not None and not _MONTH_RE.match(m):
        raise HTTPException(status_code=422, detail="Months must be YYYY-MM.")


def _platform(q):
    return q.filter(
        GeneratedInvoice.source == "platform",
        GeneratedInvoice.period_month >= settings.ANALYTICS_START_MONTH,
    )


class CustomerOption(BaseModel):
    id: int
    name: str


class ReportOptions(BaseModel):
    customers: list[CustomerOption]
    services: list[str]
    months: list[str]


@router.get("/reports/options", response_model=ReportOptions)
def report_options(
    customer_id: list[int] | None = Query(None),
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
):
    """Filter choices. `services` narrows to the selected customers' invoiced items."""
    cust_rows = _platform(
        db.query(GeneratedInvoice.customer_id, func.max(GeneratedInvoice.customer_name))
        .filter(GeneratedInvoice.customer_id.isnot(None))
    ).group_by(GeneratedInvoice.customer_id).all()
    customers = sorted(
        (CustomerOption(id=r[0], name=r[1] or f"Customer {r[0]}") for r in cust_rows),
        key=lambda c: c.name.lower(),
    )

    sq = _platform(
        db.query(_LI.product_name).join(GeneratedInvoice, GeneratedInvoice.id == _LI.generated_invoice_id)
    )
    if customer_id:
        sq = sq.filter(GeneratedInvoice.customer_id.in_(customer_id))
    services = [r[0] for r in sq.distinct().order_by(_LI.product_name).all()]

    months = [r[0] for r in _platform(db.query(GeneratedInvoice.period_month)).distinct()
              .order_by(GeneratedInvoice.period_month.desc()).all()]
    return ReportOptions(customers=customers, services=services, months=months)


def _line_rows(db, customer_ids, services, month_from, month_to, limit=None):
    q = _platform(
        db.query(
            GeneratedInvoice.period_month, GeneratedInvoice.customer_name, GeneratedInvoice.invoice_number,
            GeneratedInvoice.center_group_name, _LI.product_name, _LI.description,
            _LI.quantity, _LI.rate, _LI.amount,
        ).join(_LI, _LI.generated_invoice_id == GeneratedInvoice.id)
    )
    q = _apply_filters(q, customer_ids, services, month_from, month_to)
    q = q.order_by(
        GeneratedInvoice.period_month.desc(), GeneratedInvoice.customer_name,
        GeneratedInvoice.id, _LI.id,
    )
    return q.limit(limit).all() if limit else q.all()


def _apply_filters(q, customer_ids, services, month_from, month_to):
    if customer_ids:
        q = q.filter(GeneratedInvoice.customer_id.in_(customer_ids))
    if services:
        q = q.filter(_LI.product_name.in_(services))
    if month_from:
        q = q.filter(GeneratedInvoice.period_month >= month_from)
    if month_to:
        q = q.filter(GeneratedInvoice.period_month <= month_to)
    return q


class ReportLine(BaseModel):
    month: str
    customer: str
    invoice_number: str | None
    centre_group: str
    service: str
    description: str | None
    quantity: float
    rate: float
    amount: float


class ReportPreview(BaseModel):
    lines: list[ReportLine]
    total_lines: int
    total_amount: float       # excl. GST, across ALL matching lines
    truncated: bool


@router.get("/reports/preview", response_model=ReportPreview)
def report_preview(
    customer_id: list[int] | None = Query(None),
    service: list[str] | None = Query(None),
    month_from: str | None = None,
    month_to: str | None = None,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
):
    _check_month(month_from)
    _check_month(month_to)
    agg = _apply_filters(
        _platform(db.query(func.count(_LI.id), func.coalesce(func.sum(_LI.amount), 0))
                  .join(GeneratedInvoice, GeneratedInvoice.id == _LI.generated_invoice_id)),
        customer_id, service, month_from, month_to,
    ).one()
    rows = _line_rows(db, customer_id, service, month_from, month_to, limit=PREVIEW_LIMIT)
    return ReportPreview(
        lines=[ReportLine(
            month=r[0], customer=r[1] or "", invoice_number=r[2], centre_group=r[3], service=r[4],
            description=r[5], quantity=float(r[6]), rate=float(r[7]), amount=float(r[8]),
        ) for r in rows],
        total_lines=int(agg[0]), total_amount=round(float(agg[1]), 2), truncated=int(agg[0]) > PREVIEW_LIMIT,
    )


class ChartPoint(BaseModel):
    name: str
    revenue: float          # excl. GST (sum of line amounts)
    quantity: float


class ReportCharts(BaseModel):
    by_month: list[ChartPoint]      # oldest → newest
    by_customer: list[ChartPoint]   # highest first
    by_service: list[ChartPoint]    # highest first


@router.get("/reports/charts", response_model=ReportCharts)
def report_charts(
    customer_id: list[int] | None = Query(None),
    service: list[str] | None = Query(None),
    month_from: str | None = None,
    month_to: str | None = None,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
):
    """Aggregates over ALL lines matching the filters (same basis as the download)."""
    _check_month(month_from)
    _check_month(month_to)

    def group(col, order_desc_revenue: bool):
        rev = func.coalesce(func.sum(_LI.amount), 0)
        q = _apply_filters(
            _platform(db.query(col, rev, func.coalesce(func.sum(_LI.quantity), 0))
                      .join(GeneratedInvoice, GeneratedInvoice.id == _LI.generated_invoice_id)),
            customer_id, service, month_from, month_to,
        ).group_by(col)
        q = q.order_by(rev.desc()) if order_desc_revenue else q.order_by(col)
        return [ChartPoint(name=r[0] or "Unknown", revenue=round(float(r[1]), 2), quantity=round(float(r[2]), 2))
                for r in q.all()]

    return ReportCharts(
        by_month=group(GeneratedInvoice.period_month, False),
        by_customer=group(GeneratedInvoice.customer_name, True),
        by_service=group(_LI.product_name, True),
    )


def _safe(v):
    """Stop spreadsheet formula injection from text that starts with = + - @."""
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + v
    return v


@router.get("/reports/download")
def report_download(
    customer_id: list[int] | None = Query(None),
    service: list[str] | None = Query(None),
    month_from: str | None = None,
    month_to: str | None = None,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
):
    _check_month(month_from)
    _check_month(month_to)
    lines = _line_rows(db, customer_id, service, month_from, month_to)

    wb = Workbook()
    ws = wb.active
    ws.title = "Line items"
    # Same column order as the on-screen preview; extra detail columns go last.
    head = ["Customer", "Month", "Invoice #", "Service", "Quantity", "Rate", "Amount (excl. GST)",
            "Centre group", "Description"]
    ws.append(head)
    for r in lines:
        month, customer, number, group, name, description, qty, rate, amount = r
        ws.append([_safe(customer), month, _safe(number), _safe(name),
                   float(qty), float(rate), float(amount), _safe(group), _safe(description)])
    ws.append([])
    ws.append(["Total", None, None, None, None, None, round(sum(float(r[8]) for r in lines), 2)])

    # Invoice-level sheet: only invoices that have at least one matching line.
    inv_q = _platform(db.query(
        GeneratedInvoice.period_month, GeneratedInvoice.customer_name, GeneratedInvoice.invoice_number,
        GeneratedInvoice.center_group_name, GeneratedInvoice.subtotal, GeneratedInvoice.gst_amount,
        GeneratedInvoice.total_amount,
    ))
    if customer_id:
        inv_q = inv_q.filter(GeneratedInvoice.customer_id.in_(customer_id))
    if month_from:
        inv_q = inv_q.filter(GeneratedInvoice.period_month >= month_from)
    if month_to:
        inv_q = inv_q.filter(GeneratedInvoice.period_month <= month_to)
    if service:
        inv_q = inv_q.filter(
            db.query(_LI.id).filter(_LI.generated_invoice_id == GeneratedInvoice.id,
                                    _LI.product_name.in_(service)).exists()
        )
    ws2 = wb.create_sheet("Invoices")
    ws2.append(["Customer", "Month", "Invoice #", "Centre group", "Subtotal (excl. GST)", "GST", "Total (incl. GST)"])
    for r in inv_q.order_by(GeneratedInvoice.period_month.desc(), GeneratedInvoice.customer_name,
                            GeneratedInvoice.id).all():
        ws2.append([_safe(r[1]), r[0], _safe(r[2]), _safe(r[3]),
                    float(r[4] or 0), float(r[5] or 0), float(r[6] or 0)])
    if service:
        ws2.append([])
        ws2.append(["Note: invoice amounts are whole-invoice totals, not limited to the selected services."])

    for sheet in (ws, ws2):
        for c in sheet[1]:
            c.font = Font(bold=True)
        for col in sheet.columns:
            width = max((len(str(c.value)) for c in col if c.value is not None), default=8)
            sheet.column_dimensions[col[0].column_letter].width = min(max(width + 2, 10), 60)
        sheet.freeze_panes = "A2"
    for row in ws.iter_rows(min_row=2, min_col=5, max_col=7):
        for c in row:
            c.number_format = "#,##0.00"

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    suffix = (month_from or "all") + ("_" + month_to if month_to and month_to != month_from else "")
    name = f"revenue-report-{suffix}-{date.today().isoformat()}.xlsx"
    return StreamingResponse(
        buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )
