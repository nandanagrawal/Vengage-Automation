"""Analytics endpoints + removal of generated-invoice delete."""
from decimal import Decimal

from app.models.customer import Customer, CustomerCategory
from app.models.generated_invoice import GeneratedInvoice, GeneratedInvoiceLineItem


def _customer(db, name, category=CustomerCategory.direct):
    c = Customer(display_name=name, category=category)
    db.add(c)
    db.commit()
    return c


def _invoice(db, cust, month, subtotal, source="platform", lines=(), group="Centre A", qbo_id=None):
    sub = Decimal(str(subtotal))
    gst = (sub * Decimal("0.10")).quantize(Decimal("0.01"))
    inv = GeneratedInvoice(
        customer_id=cust.id, customer_name=cust.display_name, source=source,
        center_group_name=group, subtotal=sub, gst_amount=gst, total_amount=sub + gst,
        period_month=month, quickbooks_invoice_id=qbo_id,
    )
    db.add(inv)
    db.flush()
    for name, qty, amount in lines:
        db.add(GeneratedInvoiceLineItem(
            generated_invoice_id=inv.id, product_name=name,
            quantity=Decimal(str(qty)), rate=Decimal("1"), amount=Decimal(str(amount)),
        ))
    db.commit()
    return inv


def _seed(db):
    a = _customer(db, "Alpha")
    b = _customer(db, "Beta", CustomerCategory.partner)
    _invoice(db, a, "2026-09", 100, lines=[("Booking", 10, 100)])
    _invoice(db, a, "2026-10", 200, lines=[("Booking", 20, 150), ("SMS", 5, 50)], group="Centre A")
    _invoice(db, b, "2026-10", 100, lines=[("Booking", 10, 100)], group="Centre B")
    # webhook-only row must be ignored
    _invoice(db, b, "2026-10", 9999, source="quickbooks")
    return a, b


def test_summary_is_gst_inclusive_and_defaults_to_latest(admin_client, db_session):
    _seed(db_session)
    r = admin_client.get("/api/v1/analytics/summary")
    assert r.status_code == 200
    d = r.json()
    assert d["month"] == "2026-10"
    assert d["current"]["subtotal"] == 300.0
    assert d["current"]["gst"] == 30.0
    assert d["current"]["revenue"] == 330.0
    assert d["current"]["invoices"] == 2
    assert d["previous"]["revenue"] == 110.0
    assert d["change_pct"] == 200.0
    assert d["customers_billed"] == 2
    assert d["top_customer"]["name"] == "Alpha"
    assert d["available_months"] == ["2026-10", "2026-09"]


def test_summary_empty(admin_client):
    d = admin_client.get("/api/v1/analytics/summary").json()
    assert d["month"] is None and d["current"]["revenue"] == 0


def test_invalid_month_rejected(admin_client):
    assert admin_client.get("/api/v1/analytics/summary?month=2026-13").status_code == 422


def test_trend_and_by_customer(admin_client, db_session):
    _seed(db_session)
    t = admin_client.get("/api/v1/analytics/trend").json()
    assert [p["month"] for p in t] == ["2026-09", "2026-10"]
    assert t[1]["revenue"] == 330.0
    rows = admin_client.get("/api/v1/analytics/by-customer?month=2026-10").json()
    assert [(r["name"], r["revenue"]) for r in rows] == [("Alpha", 220.0), ("Beta", 110.0)]


def test_by_product_and_detail(admin_client, db_session):
    _seed(db_session)
    rows = admin_client.get("/api/v1/analytics/by-product?month=2026-10").json()
    assert {r["name"]: r["revenue"] for r in rows} == {"Booking": 250.0, "SMS": 50.0}
    d = admin_client.get("/api/v1/analytics/products/detail?name=Booking&month=2026-10").json()
    assert [p["key"] for p in d["trend"]] == ["2026-09", "2026-10"]
    assert [(c["name"], c["revenue"]) for c in d["customers"]] == [("Alpha", 150.0), ("Beta", 100.0)]


def test_customer_detail_and_category(admin_client, db_session):
    a, _ = _seed(db_session)
    d = admin_client.get(f"/api/v1/analytics/customers/{a.id}?month=2026-10").json()
    assert d["name"] == "Alpha"
    assert [p["month"] for p in d["trend"]] == ["2026-09", "2026-10"]
    assert {p["name"] for p in d["products"]} == {"Booking", "SMS"}
    assert d["invoices"][0]["total"] == 220.0
    assert admin_client.get("/api/v1/analytics/customers/9999").status_code == 404
    cats = admin_client.get("/api/v1/analytics/by-category?month=2026-10").json()
    assert {c["key"]: c["revenue"] for c in cats} == {"direct": 220.0, "partner": 110.0}


def test_supervisor_can_view(supervisor_client, db_session):
    _seed(db_session)
    assert supervisor_client.get("/api/v1/analytics/summary").status_code == 200


def test_requires_auth(client):
    assert client.get("/api/v1/analytics/summary").status_code in (401, 403)


def test_generated_invoice_delete_removed(admin_client, db_session):
    a, _ = _seed(db_session)
    inv = db_session.query(GeneratedInvoice).first()
    r = admin_client.delete(f"/api/v1/generated-invoices/{inv.id}")
    assert r.status_code in (404, 405)
    assert db_session.query(GeneratedInvoice).count() == 4


def test_months_before_start_are_hidden(admin_client, db_session):
    a, _ = _seed(db_session)
    _invoice(db_session, a, "2026-08", 500, lines=[("Old name", 1, 500)])
    assert "2026-08" not in admin_client.get("/api/v1/analytics/summary").json()["available_months"]
    assert [p["month"] for p in admin_client.get("/api/v1/analytics/trend").json()] == ["2026-09", "2026-10"]
    assert admin_client.get("/api/v1/analytics/by-product?month=2026-08").json() == []
    assert admin_client.get("/api/v1/analytics/by-customer?month=2026-08").json() == []
    detail = admin_client.get("/api/v1/analytics/products/detail?name=Old%20name&month=2026-08").json()
    assert detail["trend"] == [] and detail["customers"] == []
    assert "Old name" not in admin_client.get("/api/v1/reports/options").json()["services"]
    assert admin_client.get("/api/v1/reports/preview?month_to=2026-08").json()["total_lines"] == 0
