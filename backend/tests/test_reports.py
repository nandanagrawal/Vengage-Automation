"""Report endpoints: filters + xlsx download."""
import io
from decimal import Decimal

from openpyxl import load_workbook

from app.models.customer import Customer
from app.models.generated_invoice import GeneratedInvoice, GeneratedInvoiceLineItem


def _seed(db):
    a, b = Customer(display_name="Alpha"), Customer(display_name="=Beta")
    db.add_all([a, b])
    db.commit()
    for cust, month, lines in [
        (a, "2026-09", [("Booking", 10, 100)]),
        (a, "2026-10", [("Booking", 20, 150), ("SMS", 5, 50)]),
        (b, "2026-10", [("Booking", 10, 100)]),
    ]:
        sub = Decimal(sum(l[2] for l in lines))
        inv = GeneratedInvoice(
            customer_id=cust.id, customer_name=cust.display_name, source="platform",
            center_group_name="G", subtotal=sub, gst_amount=sub / 10, total_amount=sub * Decimal("1.1"),
            period_month=month, invoice_number=f"INV-{month}",
        )
        db.add(inv)
        db.flush()
        for n, q, amt in lines:
            db.add(GeneratedInvoiceLineItem(generated_invoice_id=inv.id, product_name=n,
                                            quantity=Decimal(q), rate=Decimal(1), amount=Decimal(amt)))
    db.commit()
    return a, b


def test_options_narrow_services_by_customer(admin_client, db_session):
    a, b = _seed(db_session)
    o = admin_client.get("/api/v1/reports/options").json()
    assert [c["name"] for c in o["customers"]] == ["=Beta", "Alpha"] or len(o["customers"]) == 2
    assert o["months"] == ["2026-10", "2026-09"]
    assert o["services"] == ["Booking", "SMS"]
    assert admin_client.get(f"/api/v1/reports/options?customer_id={b.id}").json()["services"] == ["Booking"]


def test_preview_filters(admin_client, db_session):
    a, _ = _seed(db_session)
    d = admin_client.get(f"/api/v1/reports/preview?customer_id={a.id}&service=SMS").json()
    assert d["total_lines"] == 1 and d["total_amount"] == 50.0
    d = admin_client.get("/api/v1/reports/preview?month_from=2026-10&month_to=2026-10").json()
    assert d["total_lines"] == 3 and d["total_amount"] == 300.0
    d = admin_client.get("/api/v1/reports/preview").json()
    assert d["total_lines"] == 4 and not d["truncated"]
    assert admin_client.get("/api/v1/reports/preview?month_from=2026-13").status_code == 422


def test_download_xlsx_and_formula_escape(admin_client, db_session):
    a, b = _seed(db_session)
    r = admin_client.get(f"/api/v1/reports/download?customer_id={b.id}")
    assert r.status_code == 200
    assert "spreadsheetml" in r.headers["content-type"]
    wb = load_workbook(io.BytesIO(r.content))
    ws = wb["Line items"]
    assert [c.value for c in ws[1]][:7] == ["Customer", "Month", "Invoice #", "Service", "Quantity", "Rate", "Amount (excl. GST)"]
    assert ws["B2"].value == "2026-10"
    assert ws["A2"].value == "'=Beta"          # formula-looking name neutralised
    assert ws["G2"].value == 100.0
    inv = wb["Invoices"]
    assert inv["G2"].value == 110.0 and inv["F2"].value == 10.0


def test_requires_auth(client):
    assert client.get("/api/v1/reports/options").status_code in (401, 403)


def test_charts_aggregate_all_matches(admin_client, db_session):
    a, _ = _seed(db_session)
    d = admin_client.get("/api/v1/reports/charts").json()
    assert [(p["name"], p["revenue"]) for p in d["by_month"]] == [("2026-09", 100.0), ("2026-10", 300.0)]
    assert {p["name"]: p["revenue"] for p in d["by_service"]} == {"Booking": 350.0, "SMS": 50.0}
    assert d["by_customer"][0]["name"] == "Alpha" and d["by_customer"][0]["revenue"] == 300.0
    d = admin_client.get(f"/api/v1/reports/charts?customer_id={a.id}&service=SMS").json()
    assert d["by_service"] == [{"name": "SMS", "revenue": 50.0, "quantity": 5.0}]
    assert admin_client.get("/api/v1/reports/charts?month_to=bad").status_code == 422
