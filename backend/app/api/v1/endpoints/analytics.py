"""Revenue analytics over app-generated invoices.

Revenue = GeneratedInvoice.total_amount (GST-inclusive, matches QBO TotalAmt).
Only source='platform' rows with a billing period count. Product-level revenue
comes from line items, which are pre-GST (subtotal), so product figures sum to
the invoice subtotal; GST is reported separately so totals reconcile.
Grouping is by billing month (`period_month`, the month the invoice bills),
not by when the invoice was generated.
"""
from __future__ import annotations

import re
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.core.config import settings
from app.db.session import get_db
from app.models.customer import Customer
from app.models.generated_invoice import GeneratedInvoice, GeneratedInvoiceLineItem
from app.models.user import User

router = APIRouter()

_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


def _f(v: Decimal | float | None) -> float:
    return round(float(v or 0), 2)


def _check_month(month: str | None) -> None:
    if month is not None and not _MONTH_RE.match(month):
        raise HTTPException(status_code=422, detail="month must be YYYY-MM.")


def _base(db: Session, *cols):
    return db.query(*cols).filter(
        GeneratedInvoice.source == "platform",
        GeneratedInvoice.period_month >= settings.ANALYTICS_START_MONTH,
    )


def _prev_month(month: str) -> str:
    y, m = int(month[:4]), int(month[5:])
    return f"{y - 1}-12" if m == 1 else f"{y}-{m - 1:02d}"


def _latest_month(db: Session) -> str | None:
    return _base(db, func.max(GeneratedInvoice.period_month)).scalar()


class Totals(BaseModel):
    revenue: float          # GST-inclusive
    subtotal: float
    gst: float
    invoices: int


def _totals(db: Session, month: str) -> Totals:
    r = _base(
        db,
        func.coalesce(func.sum(GeneratedInvoice.total_amount), 0),
        func.coalesce(func.sum(GeneratedInvoice.subtotal), 0),
        func.coalesce(func.sum(GeneratedInvoice.gst_amount), 0),
        func.count(GeneratedInvoice.id),
    ).filter(GeneratedInvoice.period_month == month).one()
    return Totals(revenue=_f(r[0]), subtotal=_f(r[1]), gst=_f(r[2]), invoices=int(r[3]))


class TopCustomer(BaseModel):
    customer_id: int | None
    name: str
    revenue: float


class Summary(BaseModel):
    month: str | None
    available_months: list[str]
    current: Totals
    previous: Totals
    change_pct: float | None
    avg_invoice: float
    customers_billed: int
    top_customer: TopCustomer | None


@router.get("/analytics/summary", response_model=Summary)
def summary(
    month: str | None = Query(None, description="YYYY-MM billing month; defaults to the latest with data"),
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
):
    _check_month(month)
    months = [
        m for (m,) in _base(db, GeneratedInvoice.period_month)
        .distinct().order_by(GeneratedInvoice.period_month.desc()).all()
    ]
    month = month or (months[0] if months else None)
    empty = Totals(revenue=0, subtotal=0, gst=0, invoices=0)
    if month is None:
        return Summary(month=None, available_months=[], current=empty, previous=empty,
                       change_pct=None, avg_invoice=0, customers_billed=0, top_customer=None)
    cur, prev = _totals(db, month), _totals(db, _prev_month(month))
    cust_key = func.coalesce(GeneratedInvoice.customer_id, -1)
    billed = _base(db, func.count(func.distinct(cust_key))).filter(
        GeneratedInvoice.period_month == month).scalar() or 0
    top = _base(
        db, GeneratedInvoice.customer_id,
        func.max(GeneratedInvoice.customer_name),
        func.sum(GeneratedInvoice.total_amount).label("rev"),
    ).filter(GeneratedInvoice.period_month == month).group_by(
        GeneratedInvoice.customer_id).order_by(func.sum(GeneratedInvoice.total_amount).desc()).first()
    return Summary(
        month=month, available_months=months, current=cur, previous=prev,
        change_pct=round((cur.revenue - prev.revenue) / prev.revenue * 100, 1) if prev.revenue else None,
        avg_invoice=round(cur.revenue / cur.invoices, 2) if cur.invoices else 0,
        customers_billed=int(billed),
        top_customer=TopCustomer(customer_id=top[0], name=top[1] or "Unknown", revenue=_f(top[2])) if top else None,
    )


class MonthPoint(BaseModel):
    month: str
    revenue: float
    subtotal: float
    gst: float
    invoices: int


def _trend_query(db: Session, months: int, customer_id: int | None = None):
    q = _base(
        db, GeneratedInvoice.period_month,
        func.sum(GeneratedInvoice.total_amount), func.sum(GeneratedInvoice.subtotal),
        func.sum(GeneratedInvoice.gst_amount), func.count(GeneratedInvoice.id),
    )
    if customer_id is not None:
        q = q.filter(GeneratedInvoice.customer_id == customer_id)
    rows = q.group_by(GeneratedInvoice.period_month).order_by(
        GeneratedInvoice.period_month.desc()).limit(months).all()
    return [MonthPoint(month=r[0], revenue=_f(r[1]), subtotal=_f(r[2]), gst=_f(r[3]), invoices=int(r[4]))
            for r in reversed(rows)]


@router.get("/analytics/trend", response_model=list[MonthPoint])
def trend(
    months: int = Query(12, ge=1, le=60),
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
):
    return _trend_query(db, months)


class RevenueRow(BaseModel):
    key: str
    id: int | None = None
    name: str
    revenue: float          # customer rows: GST-inclusive; product rows: pre-GST
    quantity: float | None = None
    invoices: int | None = None


def _month_filter(q, month: str | None):
    return q.filter(GeneratedInvoice.period_month == month) if month else q


@router.get("/analytics/by-customer", response_model=list[RevenueRow])
def by_customer(
    month: str | None = None,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
):
    _check_month(month)
    month = month or _latest_month(db)
    if month is None:
        return []
    rows = _base(
        db, GeneratedInvoice.customer_id, func.max(GeneratedInvoice.customer_name),
        func.sum(GeneratedInvoice.total_amount), func.count(GeneratedInvoice.id),
    ).filter(GeneratedInvoice.period_month == month).group_by(
        GeneratedInvoice.customer_id).order_by(func.sum(GeneratedInvoice.total_amount).desc()).all()
    return [RevenueRow(key=str(r[0]), id=r[0], name=r[1] or "Unknown", revenue=_f(r[2]), invoices=int(r[3]))
            for r in rows]


def _product_rows(db: Session, month: str, customer_id: int | None = None) -> list[RevenueRow]:
    q = (
        db.query(
            GeneratedInvoiceLineItem.product_name,
            func.sum(GeneratedInvoiceLineItem.amount),
            func.sum(GeneratedInvoiceLineItem.quantity),
        )
        .join(GeneratedInvoice, GeneratedInvoice.id == GeneratedInvoiceLineItem.generated_invoice_id)
        .filter(GeneratedInvoice.source == "platform", GeneratedInvoice.period_month == month,
                GeneratedInvoice.period_month >= settings.ANALYTICS_START_MONTH)
    )
    if customer_id is not None:
        q = q.filter(GeneratedInvoice.customer_id == customer_id)
    rows = q.group_by(GeneratedInvoiceLineItem.product_name).order_by(
        func.sum(GeneratedInvoiceLineItem.amount).desc()).all()
    return [RevenueRow(key=r[0], name=r[0], revenue=_f(r[1]), quantity=_f(r[2])) for r in rows]


@router.get("/analytics/by-product", response_model=list[RevenueRow])
def by_product(
    month: str | None = None,
    customer_id: int | None = None,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
):
    """Revenue per product/service from invoice line items (pre-GST)."""
    _check_month(month)
    month = month or _latest_month(db)
    return _product_rows(db, month, customer_id) if month else []


class ProductDetail(BaseModel):
    name: str
    trend: list[RevenueRow]       # key = YYYY-MM
    customers: list[RevenueRow]   # for the selected month


@router.get("/analytics/products/detail", response_model=ProductDetail)
def product_detail(
    name: str,
    month: str | None = None,
    months: int = Query(12, ge=1, le=60),
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
):
    _check_month(month)
    month = month or _latest_month(db)
    li = GeneratedInvoiceLineItem
    joined = (
        db.query(GeneratedInvoice.period_month, func.sum(li.amount), func.sum(li.quantity))
        .join(GeneratedInvoice, GeneratedInvoice.id == li.generated_invoice_id)
        .filter(GeneratedInvoice.source == "platform",
                GeneratedInvoice.period_month >= settings.ANALYTICS_START_MONTH,
                li.product_name == name)
        .group_by(GeneratedInvoice.period_month)
        .order_by(GeneratedInvoice.period_month.desc()).limit(months).all()
    )
    trend_rows = [RevenueRow(key=r[0], name=r[0], revenue=_f(r[1]), quantity=_f(r[2])) for r in reversed(joined)]
    cust_rows = []
    if month:
        cust_rows = [
            RevenueRow(key=str(r[0]), id=r[0], name=r[1] or "Unknown", revenue=_f(r[2]), quantity=_f(r[3]))
            for r in (
                db.query(GeneratedInvoice.customer_id, func.max(GeneratedInvoice.customer_name),
                         func.sum(li.amount), func.sum(li.quantity))
                .join(GeneratedInvoice, GeneratedInvoice.id == li.generated_invoice_id)
                .filter(GeneratedInvoice.source == "platform", GeneratedInvoice.period_month == month,
                        GeneratedInvoice.period_month >= settings.ANALYTICS_START_MONTH,
                        li.product_name == name)
                .group_by(GeneratedInvoice.customer_id)
                .order_by(func.sum(li.amount).desc()).all()
            )
        ]
    return ProductDetail(name=name, trend=trend_rows, customers=cust_rows)


class InvoiceBrief(BaseModel):
    id: int
    invoice_number: str | None
    group: str
    period_month: str | None
    total: float


class CustomerDetail(BaseModel):
    customer_id: int
    name: str
    month: str | None
    trend: list[MonthPoint]
    products: list[RevenueRow]
    centers: list[RevenueRow]
    invoices: list[InvoiceBrief]


@router.get("/analytics/customers/{customer_id}", response_model=CustomerDetail)
def customer_detail(
    customer_id: int,
    month: str | None = None,
    months: int = Query(12, ge=1, le=60),
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
):
    _check_month(month)
    cust = db.query(Customer).filter(Customer.id == customer_id).first()
    if cust is None:
        raise HTTPException(status_code=404, detail="Customer not found.")
    month = month or _latest_month(db)
    products = _product_rows(db, month, customer_id) if month else []
    centers: list[RevenueRow] = []
    invoices: list[InvoiceBrief] = []
    if month:
        # Revenue per centre group (a group = the centres sharing one invoice).
        rows = (
            _base(db, GeneratedInvoice.center_group_name, func.sum(GeneratedInvoice.total_amount),
                  func.count(GeneratedInvoice.id))
            .filter(GeneratedInvoice.period_month == month, GeneratedInvoice.customer_id == customer_id)
            .group_by(GeneratedInvoice.center_group_name)
            .order_by(func.sum(GeneratedInvoice.total_amount).desc()).all()
        )
        centers = [RevenueRow(key=r[0], name=r[0], revenue=_f(r[1]), invoices=int(r[2])) for r in rows]
        invoices = [
            InvoiceBrief(id=i.id, invoice_number=i.invoice_number, group=i.center_group_name,
                         period_month=i.period_month, total=_f(i.total_amount))
            for i in _base(db, GeneratedInvoice)
            .filter(GeneratedInvoice.period_month == month, GeneratedInvoice.customer_id == customer_id)
            .order_by(GeneratedInvoice.id.desc()).all()
        ]
    return CustomerDetail(
        customer_id=customer_id, name=cust.display_name, month=month,
        trend=_trend_query(db, months, customer_id=customer_id),
        products=products, centers=centers, invoices=invoices,
    )


@router.get("/analytics/by-category", response_model=list[RevenueRow])
def by_category(
    month: str | None = None,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
):
    _check_month(month)
    month = month or _latest_month(db)
    if month is None:
        return []
    rows = (
        _base(db, Customer.category, func.sum(GeneratedInvoice.total_amount), func.count(GeneratedInvoice.id))
        .outerjoin(Customer, Customer.id == GeneratedInvoice.customer_id)
        .filter(GeneratedInvoice.period_month == month)
        .group_by(Customer.category).all()
    )
    out = []
    for cat, rev, n in rows:
        label = getattr(cat, "value", cat) or "unknown"
        out.append(RevenueRow(key=str(label), name=str(label).title(), revenue=_f(rev), invoices=int(n)))
    return sorted(out, key=lambda r: -r.revenue)
