"""Tests for RAW Data-Imaging upload and invoice generation flow."""

import csv
import io
from datetime import date, timedelta
from decimal import Decimal

import pytest

from app.models.center import Center
from app.models.customer import Customer, CustomerCategory, CustomerStatus
from app.models.customer_product_and_service import (
    CustomerProductAndService,
    CustomerProductAndServiceSlab,
    PricingType,
)
from app.models.invoice import Invoice
from app.models.product_and_service import ProductAndService
from app.models.service_code import ServiceCode
from app.models.sheet_column import SheetColumn
from app.models.user import UserRole
from app.services import gdrive_client
from app.services.invoice_generation import (
    GenerationResult,
    generate_invoices,
    parse_csv,
    parse_spreadsheet,
    parse_xlsx,
)
from tests.conftest import FakeQBO, make_user


# ── CSV / XLSX helpers ────────────────────────────────────────────────────────

def _make_raw_csv(
    centers: list[tuple[str, dict]],
    col_names: list[str],
) -> bytes:
    """Create a RAW Data-Imaging style CSV.

    Headers: S.No., Center Name, Center Prefix, <col_names...>
    centers: [(center_name, {col_name: value})]
    Col 0 = center_name (used for DB matching), Col 2 = center_name (description prefix).
    """
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["S.No.", "Center Name", "Center Prefix"] + col_names)
    for name, metrics in centers:
        row = [name, "X", name] + [metrics.get(c, 0) for c in col_names]
        w.writerow(row)
    return buf.getvalue().encode()


def _make_raw_xlsx(
    centers: list[tuple[str, dict]],
    col_names: list[str],
    sheet_name: str = "RAW Data-Imaging",
) -> bytes:
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = sheet_name
    ws.append(["S.No.", "Center Name", "Center Prefix"] + col_names)
    for name, metrics in centers:
        ws.append([name, "X", name] + [metrics.get(c, 0) for c in col_names])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ── DB helpers ────────────────────────────────────────────────────────────────

def _make_service_code(db, code: str) -> ServiceCode:
    sc = ServiceCode(code=code, status=True)
    db.add(sc)
    db.commit()
    db.refresh(sc)
    return sc


def _make_customer(
    db, display_name: str, qbo_id: str | None = None, email: str | None = None,
    payment_terms_days: int | None = None, add_attachment_in_mail: bool = False,
    category: CustomerCategory = CustomerCategory.direct,
) -> Customer:
    c = Customer(
        display_name=display_name,
        status=CustomerStatus.approved,
        qbo_id=qbo_id,
        primary_email=email,
        ship_same_as_billing=True,
        add_attachment_in_mail=add_attachment_in_mail,
        category=category,
        **({"payment_terms_days": payment_terms_days} if payment_terms_days is not None else {}),
    )
    db.add(c)
    db.commit()
    db.refresh(c)
    return c


def _make_center(db, company_id: int, name: str, drive_file_names: str | None = None) -> Center:
    c = Center(company_id=company_id, name=name, drive_file_names=drive_file_names)
    db.add(c)
    db.commit()
    db.refresh(c)
    return c


def _make_product(db, name: str, qbo_id: str) -> ProductAndService:
    ps = ProductAndService(qbo_id=qbo_id, name=name, active=True)
    db.add(ps)
    db.commit()
    db.refresh(ps)
    return ps


def _get_or_create_sheet_column(db, name: str) -> SheetColumn:
    """Find-or-create a SheetColumn by exact name — the curated catalog
    CustomerProductAndService.sheet_column_id points into."""
    col = db.query(SheetColumn).filter(SheetColumn.name == name).first()
    if not col:
        col = SheetColumn(name=name)
        db.add(col)
        db.commit()
        db.refresh(col)
    return col


def _link_service(
    db, customer, ps, sc, rate: float,
    column: str | bool | None = None, description: str | None = None, center: Center | None = None,
) -> CustomerProductAndService:
    # `sc` (ServiceCode) is accepted for call-site compatibility but no longer
    # linked — service_code_id was dropped from CustomerProductAndService.
    #
    # `column`: quantity now resolves solely via this row's own sheet_column_id
    # (moved off the old top-level ProductColumnMapping), so this helper sets
    # one up too — defaulting to the product's own name (the
    # product-name-equals-column-header convention nearly every test here
    # uses). Pass an explicit name when the CSV column differs from the
    # product name, or `column=False` to leave the row unmapped. The same
    # product can now be linked more than once for one customer as long as
    # each occurrence uses a different column.
    #
    # `center`: pass a Center to scope this row to it (Partner-style); leave
    # unset for a customer-wide row (Direct-style, the default).
    sheet_column_id = None
    if column is not False:
        sheet_column_id = _get_or_create_sheet_column(db, column or ps.name).id
    cps = CustomerProductAndService(
        customer_id=customer.id,
        product_and_service_id=ps.id,
        center_id=center.id if center else None,
        pricing_type=PricingType.flat,
        rate=Decimal(str(rate)),
        sheet_column_id=sheet_column_id,
        description=description,
    )
    db.add(cps)
    db.commit()
    db.refresh(cps)
    return cps


def _link_fixed_service(
    db, customer, ps, quantity: float, rate: float, description: str | None = None,
    center: Center | None = None,
) -> CustomerProductAndService:
    """A fixed-pricing row: reads no sheet column, bills quantity x rate."""
    cps = CustomerProductAndService(
        customer_id=customer.id,
        product_and_service_id=ps.id,
        center_id=center.id if center else None,
        pricing_type=PricingType.fixed,
        quantity=Decimal(str(quantity)),
        rate=Decimal(str(rate)),
        description=description,
    )
    db.add(cps)
    db.commit()
    db.refresh(cps)
    return cps


def _link_input_service(
    db, customer, ps, rate: float, description: str | None = None, center: Center | None = None,
) -> CustomerProductAndService:
    """An input-pricing row: reads no sheet column, stores no quantity — the
    quantity is supplied at generation time via input_quantities."""
    cps = CustomerProductAndService(
        customer_id=customer.id,
        product_and_service_id=ps.id,
        center_id=center.id if center else None,
        pricing_type=PricingType.input,
        rate=Decimal(str(rate)),
        description=description,
    )
    db.add(cps)
    db.commit()
    db.refresh(cps)
    return cps


def _link_slab_service(
    db, customer, ps, tiers: list[tuple[int, int | None, float]],
    column: str | None = None, description: str | None = None, center: Center | None = None,
) -> CustomerProductAndService:
    """tiers: list of (range_start, range_end_or_None, rate).

    `column`: optional sheet column to map this row to. Unlike `_link_service`
    this defaults to leaving the row unmapped — every existing caller sets its
    own column explicitly.
    """
    sheet_column_id = _get_or_create_sheet_column(db, column).id if column else None
    cps = CustomerProductAndService(
        customer_id=customer.id,
        product_and_service_id=ps.id,
        center_id=center.id if center else None,
        pricing_type=PricingType.slab,
        sheet_column_id=sheet_column_id,
        description=description,
    )
    cps.slabs = [
        CustomerProductAndServiceSlab(range_start=start, range_end=end, rate=Decimal(str(rate)))
        for start, end, rate in tiers
    ]
    db.add(cps)
    db.commit()
    db.refresh(cps)
    return cps


def _make_grouping(db, company_id: int, centers: list[Center], title: str = "") -> Invoice:
    inv = Invoice(company_id=company_id, title=title or None)
    inv.centers = centers
    db.add(inv)
    db.commit()
    db.refresh(inv)
    return inv


# ── Parsing tests ─────────────────────────────────────────────────────────────

def test_parse_csv_basic():
    content = _make_raw_csv(
        [("ac", {"Gardening": 5, "Cleaning": 3}),
         ("acc", {"Gardening": 2, "Cleaning": 1})],
        ["Gardening", "Cleaning"],
    )
    pf = parse_csv(content)
    assert set(pf.rows.keys()) == {"ac", "acc"}
    assert pf.rows["ac"]["gardening"] == Decimal("5")
    assert pf.rows["ac"]["cleaning"] == Decimal("3")
    assert pf.rows["acc"]["gardening"] == Decimal("2")
    assert pf.metric_columns == ["Gardening", "Cleaning"]


def test_parse_csv_empty_quantity_treated_as_zero():
    content = _make_raw_csv(
        [("ac", {"Gardening": ""}), ("acc", {"Gardening": 0})],
        ["Gardening"],
    )
    pf = parse_csv(content)
    assert pf.rows["ac"]["gardening"] == Decimal("0")
    assert pf.rows["acc"]["gardening"] == Decimal("0")


def test_parse_csv_non_numeric_quantity_becomes_zero():
    content = _make_raw_csv([("ac", {"Gardening": "abc"})], ["Gardening"])
    pf = parse_csv(content)
    assert pf.rows["ac"]["gardening"] == Decimal("0")


def test_parse_csv_duplicate_center_prefix_rows_summed():
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["S.No.", "Center Name", "Center Prefix", "Gardening"])
    w.writerow(["ac", "X", "ac", "3"])
    w.writerow(["ac", "X", "ac", "2"])  # duplicate col-0 name → accumulated
    content = buf.getvalue().encode()
    pf = parse_csv(content)
    assert pf.rows["ac"]["gardening"] == Decimal("5")


def test_parse_csv_col2_first_token_stored_as_description_prefix():
    """Col 2's first comma-token is stored in center_prefixes for use in descriptions."""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["S.No.", "Center Name", "Center Prefix", "Confirmed Appointment (4)"])
    w.writerow(["PAR", "X", "PAR, SMI-ALL", "440"])
    pf = parse_csv(buf.getvalue().encode())
    assert "par" in pf.rows  # col 0 is the matching key
    assert pf.center_prefixes.get("par") == "PAR"  # first token of col 2


def test_parse_xlsx_basic():
    content = _make_raw_xlsx(
        [("ac", {"Gardening": 5}), ("ad", {"Gardening": 2})],
        ["Gardening"],
    )
    pf = parse_xlsx(content)
    assert pf.rows["ac"]["gardening"] == Decimal("5")
    assert pf.rows["ad"]["gardening"] == Decimal("2")


def test_parse_spreadsheet_dispatches_by_extension():
    csv_bytes = _make_raw_csv([("x", {"G": 1})], ["G"])
    pf = parse_spreadsheet("data.csv", csv_bytes)
    assert "x" in pf.rows

    xlsx_bytes = _make_raw_xlsx([("y", {"G": 2})], ["G"])
    pf2 = parse_spreadsheet("data.xlsx", xlsx_bytes)
    assert "y" in pf2.rows


def test_parse_spreadsheet_rejects_unknown_extension():
    with pytest.raises(ValueError, match="Unsupported file type"):
        parse_spreadsheet("data.txt", b"")


def test_parse_csv_empty_file_raises():
    with pytest.raises(ValueError, match="empty"):
        parse_csv(b"")


# ── Generation tests ──────────────────────────────────────────────────────────

def test_no_matching_centers_returns_errors(db_session):
    qbo = FakeQBO()
    csv_bytes = _make_raw_csv([("unknown", {"Gardening": 5})], ["Gardening"])
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)
    assert result.centers_matched == 0
    assert result.centers_skipped == 1
    assert result.invoices_created == 0
    assert any("not found" in e for e in result.errors)


def test_customer_without_qbo_id_skipped(db_session):
    sc = _make_service_code(db_session, "SC-A")
    customer = _make_customer(db_session, "No QBO", qbo_id=None)
    _make_center(db_session, customer.id, "alpha")
    ps = _make_product(db_session, "Gardening", "qbo-g1")
    _link_service(db_session, customer, ps, sc, 10.0)

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv([("alpha", {"Gardening": 3})], ["Gardening"])
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)

    assert result.invoices_created == 0
    assert any("no QBO ID" in e for e in result.errors)


def test_rate_from_customer_service_not_product(db_session):
    """Rate must come from CustomerProductAndService.rate."""
    sc = _make_service_code(db_session, "SC-B")
    customer = _make_customer(db_session, "Rate Co", qbo_id="qbo-c1", email="a@b.com")
    ctr = _make_center(db_session, customer.id, "beta")
    ps = _make_product(db_session, "Gardening", "qbo-g2")
    _link_service(db_session, customer, ps, sc, 7.50)

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv([("beta", {"Gardening": 4})], ["Gardening"])
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)

    assert result.invoices_created == 1
    inv = qbo.invoices[0]
    line = inv["Line"][0]
    assert line["SalesItemLineDetail"]["UnitPrice"] == 7.50
    assert line["SalesItemLineDetail"]["Qty"] == 4.0
    assert line["Amount"] == 30.0


def test_zero_rate_skips_line_item(db_session):
    sc = _make_service_code(db_session, "SC-C")
    customer = _make_customer(db_session, "Zero Rate Co", qbo_id="qbo-c4", email="z@z.com")
    _make_center(db_session, customer.id, "delta")
    ps = _make_product(db_session, "Gardening", "qbo-g5")
    cps = CustomerProductAndService(
        customer_id=customer.id,
        product_and_service_id=ps.id,
        pricing_type=PricingType.flat,
        rate=Decimal("0"),
    )
    db_session.add(cps)
    db_session.commit()

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv([("delta", {"Gardening": 5})], ["Gardening"])
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)

    assert result.invoices_created == 0


def test_center_matching_is_case_insensitive(db_session):
    sc = _make_service_code(db_session, "SC-D")
    customer = _make_customer(db_session, "Case Co", qbo_id="qbo-case", email="case@case.com")
    _make_center(db_session, customer.id, "Alpha")  # stored as "Alpha"
    ps = _make_product(db_session, "Gardening", "qbo-g6")
    _link_service(db_session, customer, ps, sc, 5.0)

    qbo = FakeQBO()
    # "alpha" (lowercase) in file should match center "Alpha"
    csv_bytes = _make_raw_csv([("alpha", {"Gardening": 3})], ["Gardening"])
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)

    assert result.centers_matched == 1
    assert result.invoices_created == 1


def test_product_column_fallback_matching(db_session):
    """Dynamic column mapping match is case-insensitive."""
    sc = _make_service_code(db_session, "SC-E")
    customer = _make_customer(db_session, "Upper Co", qbo_id="qbo-upper", email="u@u.com")
    _make_center(db_session, customer.id, "epsilon")
    ps = _make_product(db_session, "Gardening", "qbo-g7")
    _link_service(db_session, customer, ps, sc, 10.0)

    qbo = FakeQBO()
    # Mapped column is "Gardening"; file header is the same text — case-insensitive match.
    csv_bytes = _make_raw_csv([("epsilon", {"Gardening": 2})], ["Gardening"])
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)

    assert result.invoices_created == 1


def test_grouped_centers_one_invoice_per_center_line_items(db_session):
    """Grouped centers → one invoice with separate line items per center (NOT summed)."""
    sc = _make_service_code(db_session, "SC-F")
    customer = _make_customer(db_session, "Grouped Co", qbo_id="qbo-grp", email="g@g.com")
    ctr_ac = _make_center(db_session, customer.id, "ac")
    ctr_acc = _make_center(db_session, customer.id, "acc")
    _make_grouping(db_session, customer.id, [ctr_ac, ctr_acc])
    ps = _make_product(db_session, "Gardening", "qbo-g8")
    _link_service(db_session, customer, ps, sc, 2.0)

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv(
        [("ac", {"Gardening": 5}), ("acc", {"Gardening": 3})],
        ["Gardening"],
    )
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)

    assert result.invoices_created == 1
    lines = qbo.invoices[0]["Line"]
    assert len(lines) == 2  # one line per center
    qtys = sorted(l["SalesItemLineDetail"]["Qty"] for l in lines)
    assert qtys == [3.0, 5.0]  # NOT summed
    assert sum(l["Amount"] for l in lines) == pytest.approx(16.0)  # total = (5+3)*2


def test_standalone_center_individual_invoice(db_session):
    sc = _make_service_code(db_session, "SC-G")
    customer = _make_customer(db_session, "Standalone Co", qbo_id="qbo-sa", email="s@s.com")
    _make_center(db_session, customer.id, "ad")
    ps = _make_product(db_session, "Gardening", "qbo-g9")
    _link_service(db_session, customer, ps, sc, 3.0)

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv([("ad", {"Gardening": 2})], ["Gardening"])
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)

    assert result.invoices_created == 1
    line = qbo.invoices[0]["Line"][0]
    assert line["SalesItemLineDetail"]["Qty"] == 2.0
    assert line["Amount"] == 6.0


def test_mixed_grouped_and_standalone(db_session):
    """ac+acc grouped → 1 invoice; ad standalone → 1 invoice."""
    sc = _make_service_code(db_session, "SC-H")
    customer = _make_customer(db_session, "Mixed Co", qbo_id="qbo-mix", email="m@m.com")
    ctr_ac = _make_center(db_session, customer.id, "ac2")
    ctr_acc = _make_center(db_session, customer.id, "acc2")
    ctr_ad = _make_center(db_session, customer.id, "ad2")
    _make_grouping(db_session, customer.id, [ctr_ac, ctr_acc])
    ps = _make_product(db_session, "Gardening", "qbo-g10")
    _link_service(db_session, customer, ps, sc, 1.0)

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv(
        [("ac2", {"Gardening": 5}), ("acc2", {"Gardening": 3}), ("ad2", {"Gardening": 2})],
        ["Gardening"],
    )
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)

    assert result.invoices_created == 2
    # One invoice has 2 per-center line items (grouped), the other has 1 (standalone)
    line_counts = sorted(len(inv["Line"]) for inv in qbo.invoices)
    assert line_counts == [1, 2]


def test_product_with_no_column_mapping_skips_line_item(db_session):
    """Product's mapped column isn't present in this file → line item skipped."""
    sc = _make_service_code(db_session, "SC-I")
    customer = _make_customer(db_session, "No Match Co", qbo_id="qbo-nm", email="nm@nm.com")
    _make_center(db_session, customer.id, "eta")
    ps = _make_product(db_session, "Plumbing", "qbo-p1")
    _link_service(db_session, customer, ps, sc, 20.0)  # mapped to "Plumbing" by default

    qbo = FakeQBO()
    # CSV has "Gardening" column only — no "Plumbing" column present
    csv_bytes = _make_raw_csv([("eta", {"Gardening": 5})], ["Gardening"])
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)

    assert result.invoices_created == 0
    assert any("no line items" in e for e in result.errors)


def test_zero_quantity_creates_invoice(db_session):
    """0-quantity items are included (matching invoice data behaviour)."""
    sc = _make_service_code(db_session, "SC-L")
    customer = _make_customer(db_session, "Zero Qty Co", qbo_id="qbo-zq", email="zq@zq.com")
    _make_center(db_session, customer.id, "iota")
    ps = _make_product(db_session, "Gardening", "qbo-g13")
    _link_service(db_session, customer, ps, sc, 10.0)

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv([("iota", {"Gardening": 0})], ["Gardening"])
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)

    assert result.invoices_created == 1
    line = qbo.invoices[0]["Line"][0]
    assert line["SalesItemLineDetail"]["Qty"] == 0.0
    assert line["Amount"] == 0.0


def test_invoice_created_as_draft(db_session):
    sc = _make_service_code(db_session, "SC-K")
    customer = _make_customer(db_session, "Send Co", qbo_id="qbo-send", email="send@send.com")
    _make_center(db_session, customer.id, "theta")
    ps = _make_product(db_session, "Gardening", "qbo-g12")
    _link_service(db_session, customer, ps, sc, 5.0)

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv([("theta", {"Gardening": 1})], ["Gardening"])
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)

    assert result.invoices_created == 1
    detail = result.invoice_details[0]
    assert detail.sent is False
    assert detail.sent_at is None
    assert detail.send_status == "pending"
    assert qbo.invoices[0]["EmailStatus"] == "NotSet"


def test_multiple_products_per_customer(db_session):
    """Customer with two products → two line items per center."""
    sc = _make_service_code(db_session, "SC-M")
    customer = _make_customer(db_session, "Multi PS Co", qbo_id="qbo-mps", email="mps@mps.com")
    _make_center(db_session, customer.id, "kappa")
    ps1 = _make_product(db_session, "Gardening", "qbo-g14")
    ps2 = _make_product(db_session, "Cleaning", "qbo-c14")
    _link_service(db_session, customer, ps1, sc, 2.0)
    _link_service(db_session, customer, ps2, sc, 3.0)

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv([("kappa", {"Gardening": 4, "Cleaning": 6})], ["Gardening", "Cleaning"])
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)

    assert result.invoices_created == 1
    lines = qbo.invoices[0]["Line"]
    assert len(lines) == 2
    amounts = sorted(l["Amount"] for l in lines)
    assert amounts == [8.0, 18.0]


def test_skipped_center_does_not_block_others(db_session):
    sc = _make_service_code(db_session, "SC-N")
    customer = _make_customer(db_session, "Mixed Skip Co", qbo_id="qbo-ms", email="ms@ms.com")
    _make_center(db_session, customer.id, "lambda")
    ps = _make_product(db_session, "Gardening", "qbo-g15")
    _link_service(db_session, customer, ps, sc, 4.0)

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv(
        [("lambda", {"Gardening": 3}), ("nonexistent", {"Gardening": 5})],
        ["Gardening"],
    )
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)

    assert result.centers_matched == 1
    assert result.centers_skipped == 1
    assert result.invoices_created == 1


def test_amount_calculation(db_session):
    sc = _make_service_code(db_session, "SC-O")
    customer = _make_customer(db_session, "Calc Co", qbo_id="qbo-calc", email="c@c.com")
    _make_center(db_session, customer.id, "mu")
    ps = _make_product(db_session, "Gardening", "qbo-g16")
    _link_service(db_session, customer, ps, sc, 1.50)

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv([("mu", {"Gardening": 7})], ["Gardening"])
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)

    assert result.invoices_created == 1
    assert qbo.invoices[0]["Line"][0]["Amount"] == pytest.approx(10.50)


def test_amount_rounds_half_cent_up_like_qbo(db_session):
    """339 x 0.025 = 8.475 exactly; QBO expects 8.48. A float product
    (8.4749999…) rounded to 8.47 and QBO rejected it with error 6070."""
    sc = _make_service_code(db_session, "SC-H")
    customer = _make_customer(db_session, "Half Co", qbo_id="qbo-half", email="h@h.com")
    _make_center(db_session, customer.id, "mcmi")
    ps = _make_product(db_session, "Call Forwards", "qbo-cf")
    _link_service(db_session, customer, ps, sc, 0.025)

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv([("mcmi", {"Call Forwards": 339})], ["Call Forwards"])
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)

    assert result.invoices_created == 1
    assert qbo.invoices[0]["Line"][0]["Amount"] == 8.48


def test_invoice_description_format(db_session):
    """Line item description: "{Center Name} for {Mon} {YY}", e.g. "PAR for Aug 26".

    _make_raw_csv always puts "X" in column 1 (Center Name) — that's what
    ends up in the description, per the same col-1-over-col-0 preference the
    rest of invoice generation already uses (center_col1_name fallback)."""
    sc = _make_service_code(db_session, "SC-DESC")
    customer = _make_customer(db_session, "Desc Co", qbo_id="qbo-desc", email="d@d.com")
    _make_center(db_session, customer.id, "PAR")
    ps = _make_product(db_session, "Gardening", "qbo-gdesc")
    _link_service(db_session, customer, ps, sc, 5.0)

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv([("PAR", {"Gardening": 1})], ["Gardening"])
    generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)

    today = date.today()
    first_of_current = today.replace(day=1)
    last_month_last_day = first_of_current - timedelta(days=1)
    month_label = last_month_last_day.strftime("%b %y")
    line = qbo.invoices[0]["Line"][0]
    assert line["Description"] == f"X for {month_label}"


def test_invoice_dates_and_memo(db_session):
    """TxnDate = last day of month, DueDate = TxnDate + 15, Memo = MMMYY Invoice."""
    import calendar
    from datetime import timedelta

    sc = _make_service_code(db_session, "SC-DATE")
    customer = _make_customer(db_session, "Date Co", qbo_id="qbo-date", email="dt@dt.com")
    _make_center(db_session, customer.id, "datectr")
    ps = _make_product(db_session, "Gardening", "qbo-gdate")
    _link_service(db_session, customer, ps, sc, 1.0)

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv([("datectr", {"Gardening": 1})], ["Gardening"])
    generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)

    today = date.today()
    last_day = calendar.monthrange(today.year, today.month)[1]
    expected_txn = date(today.year, today.month, last_day).isoformat()
    expected_due = (date(today.year, today.month, last_day) + timedelta(days=15)).isoformat()
    expected_memo = today.strftime("%b%y").upper() + " Invoice"

    payload = qbo.invoices[0]
    assert payload["TxnDate"] == expected_txn
    assert payload["DueDate"] == expected_due
    assert payload["CustomerMemo"]["value"] == expected_memo


def test_product_column_map_confirmed_appointment(db_session):
    """Olivia AI Bookings dynamically mapped to 'Confirmed Appointment (4)' column."""
    sc = _make_service_code(db_session, "B0001")
    customer = _make_customer(db_session, "Imaging Co", qbo_id="qbo-img", email="img@img.com")
    _make_center(db_session, customer.id, "PAR")
    ps = _make_product(db_session, "Olivia AI Bookings for Imaging workflow", "qbo-olivia")
    _link_service(db_session, customer, ps, sc, 0.10, column="Confirmed Appointment (4)")

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv(
        [("PAR", {"Confirmed Appointment (4)": 440})],
        ["Confirmed Appointment (4)"],
    )
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)

    assert result.invoices_created == 1
    line = qbo.invoices[0]["Line"][0]
    assert line["SalesItemLineDetail"]["Qty"] == 440.0
    assert line["Amount"] == pytest.approx(44.0)


def test_slab_pricing_distributes_quantity_across_tiers(db_session):
    """A slab-priced service splits the metric total across its tiers, one
    line item per tier, each at that tier's own rate, with the range in the
    Description."""
    customer = _make_customer(db_session, "Slab Imaging Co", qbo_id="qbo-slab", email="slab@slab.com")
    _make_center(db_session, customer.id, "PAR")
    ps = _make_product(db_session, "Olivia AI Bookings for Imaging Workflow", "qbo-olivia-slab")
    _link_slab_service(
        db_session, customer, ps,
        [(1, 1000, 5.0), (1001, 2500, 4.0), (2501, None, 3.0)],
        column="Confirmed Appointment (4)",
    )

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv(
        [("PAR", {"Confirmed Appointment (4)": 2755})],
        ["Confirmed Appointment (4)"],
    )
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)

    assert result.invoices_created == 1
    lines = qbo.invoices[0]["Line"]
    assert len(lines) == 3

    by_qty = {round(l["SalesItemLineDetail"]["Qty"]): l for l in lines}
    assert set(by_qty) == {1000, 1500, 255}

    tier1 = by_qty[1000]
    assert tier1["SalesItemLineDetail"]["UnitPrice"] == 5.0
    assert tier1["Amount"] == pytest.approx(5000.0)
    assert "1-1000" in tier1["Description"]

    tier2 = by_qty[1500]
    assert tier2["SalesItemLineDetail"]["UnitPrice"] == 4.0
    assert "1001-2500" in tier2["Description"]

    tier3 = by_qty[255]
    assert tier3["SalesItemLineDetail"]["UnitPrice"] == 3.0
    assert "2501+" in tier3["Description"]


def test_slab_pricing_below_first_tier_skips_all_line_items(db_session):
    """Total below the lowest tier's start → every tier gets qty=0 and is dropped."""
    customer = _make_customer(db_session, "Low Slab Co", qbo_id="qbo-lowslab", email="low@low.com")
    _make_center(db_session, customer.id, "PAR")
    ps = _make_product(db_session, "Olivia AI Bookings for Imaging Workflow", "qbo-olivia-low")
    _link_slab_service(
        db_session, customer, ps, [(1001, 2500, 4.0), (2501, None, 3.0)],
        column="Confirmed Appointment (4)",
    )

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv(
        [("PAR", {"Confirmed Appointment (4)": 500})],
        ["Confirmed Appointment (4)"],
    )
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)

    assert result.invoices_created == 0


def test_flat_and_slab_services_coexist_on_same_customer(db_session):
    """A customer can have one flat-priced product and one slab-priced product."""
    sc = _make_service_code(db_session, "B0099")
    customer = _make_customer(db_session, "Mixed Pricing Co", qbo_id="qbo-mixed", email="mixed@mixed.com")
    _make_center(db_session, customer.id, "PAR")
    flat_ps = _make_product(db_session, "Gardening", "qbo-flat-1")
    slab_ps = _make_product(db_session, "Olivia AI Bookings for Imaging Workflow", "qbo-slab-1")
    _link_service(db_session, customer, flat_ps, sc, 2.0)
    _link_slab_service(
        db_session, customer, slab_ps, [(1, 1000, 5.0), (1001, None, 3.0)],
        column="Confirmed Appointment (4)",
    )

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv(
        [("PAR", {"Gardening": 10, "Confirmed Appointment (4)": 1200})],
        ["Gardening", "Confirmed Appointment (4)"],
    )
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)

    assert result.invoices_created == 1
    lines = qbo.invoices[0]["Line"]
    assert len(lines) == 3  # 1 flat + 2 slab tiers
    amounts = sorted(l["Amount"] for l in lines)
    assert amounts == pytest.approx([20.0, 600.0, 5000.0])


# ── Dynamic (admin-configured) column mapping ─────────────────────────────────

def test_dynamic_column_mapping_ignores_other_columns_with_similar_names(db_session):
    """Quantity comes only from the exact mapped column — other columns that
    might look related (old BH/OOH minutes columns) are ignored entirely."""
    sc = _make_service_code(db_session, "B0003")
    customer = _make_customer(db_session, "Dynamic Co", qbo_id="qbo-dyn", email="dyn@dyn.com")
    _make_center(db_session, customer.id, "PAR")
    ps = _make_product(db_session, "Call Forwarding - Telephony Charges", "qbo-dyn1")
    _link_service(db_session, customer, ps, sc, 2.0, column="Call Forwarding Total (17)")

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv(
        [("PAR", {
            "Voice call forwarding BH (mins) (9)": 140,
            "Voice call forwarding OOH (mins) (10)": 57,
            "Call Forwarding Total (17)": 30,
        })],
        ["Voice call forwarding BH (mins) (9)", "Voice call forwarding OOH (mins) (10)", "Call Forwarding Total (17)"],
    )
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)

    assert result.invoices_created == 1
    line = qbo.invoices[0]["Line"][0]
    assert line["SalesItemLineDetail"]["Qty"] == 30.0  # not 197 (140+57) — no summing anymore
    assert line["Amount"] == pytest.approx(60.0)


def test_dynamic_column_mapping_missing_column_skips_line_item(db_session):
    """If the mapped column isn't in this file, skip — never guess 0 or match
    a different column."""
    sc = _make_service_code(db_session, "B0004")
    customer = _make_customer(db_session, "Dynamic Missing Co", qbo_id="qbo-dynm", email="dynm@dynm.com")
    _make_center(db_session, customer.id, "PAR")
    ps = _make_product(db_session, "Gardening", "qbo-dynm1")
    _link_service(db_session, customer, ps, sc, 5.0, column="Gardening Total (20)")

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv([("PAR", {"Some Other Column": 10})], ["Some Other Column"])
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)

    assert result.invoices_created == 0


def test_unmapped_product_produces_no_line_item(db_session):
    """A customer-service row with no sheet_column_id set at all is skipped —
    quantity resolution is dynamic-mapping-only, no name-based fallback of any kind."""
    sc = _make_service_code(db_session, "B0005")
    customer = _make_customer(db_session, "No Dynamic Co", qbo_id="qbo-nodyn", email="nodyn@nodyn.com")
    _make_center(db_session, customer.id, "PAR")
    ps = _make_product(db_session, "Olivia AI Bookings for Imaging workflow", "qbo-nodyn1")
    _link_service(db_session, customer, ps, sc, 0.10, column=False)  # deliberately unmapped

    qbo = FakeQBO()
    # Column name matches the product name exactly — would have matched under
    # the old name-based fallback, but there is no such fallback anymore.
    csv_bytes = _make_raw_csv(
        [("PAR", {"Olivia AI Bookings for Imaging workflow": 440})],
        ["Olivia AI Bookings for Imaging workflow"],
    )
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)

    assert result.invoices_created == 0


# ── Same product mapped twice / per-row description ───────────────────────────

def test_same_product_mapped_twice_with_different_columns_produces_two_line_items(db_session):
    """The same product can now be linked twice for one customer as long as
    each occurrence reads its quantity from a different sheet column — each
    is its own independent line item."""
    sc = _make_service_code(db_session, "B0006")
    customer = _make_customer(db_session, "Double Mapped Co", qbo_id="qbo-double", email="double@double.com")
    _make_center(db_session, customer.id, "PAR")
    ps = _make_product(db_session, "Olivia AI - Provisional bookings for Imaging workflow B0001", "qbo-double1")
    _link_service(db_session, customer, ps, sc, 5.0, column="Provisional Appointment (5)")
    _link_service(db_session, customer, ps, sc, 7.0, column="Confirmed Appointment (4)")

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv(
        [("PAR", {"Provisional Appointment (5)": 10, "Confirmed Appointment (4)": 20})],
        ["Provisional Appointment (5)", "Confirmed Appointment (4)"],
    )
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)

    assert result.invoices_created == 1
    lines = qbo.invoices[0]["Line"]
    assert len(lines) == 2
    by_qty = {l["SalesItemLineDetail"]["Qty"]: l for l in lines}
    assert by_qty[10.0]["Amount"] == pytest.approx(50.0)
    assert by_qty[20.0]["Amount"] == pytest.approx(140.0)


def test_description_prefixes_flat_line_item(db_session):
    """A customer-service row's own description is combined with the auto
    "{Center} for {Mon YY}" text, not a replacement for it."""
    sc = _make_service_code(db_session, "B0007")
    customer = _make_customer(db_session, "Described Flat Co", qbo_id="qbo-descflat", email="df@df.com")
    _make_center(db_session, customer.id, "PAR")
    ps = _make_product(db_session, "Gardening", "qbo-descflat1")
    _link_service(db_session, customer, ps, sc, 2.0, description="Provisional bookings")

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv([("PAR", {"Gardening": 10})], ["Gardening"])
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)

    today = date.today()
    first_of_current = today.replace(day=1)
    month_label = (first_of_current - timedelta(days=1)).strftime("%b %y")

    assert result.invoices_created == 1
    desc = qbo.invoices[0]["Line"][0]["Description"]
    assert desc == f"Provisional bookings – X for {month_label}"


def test_description_prefixes_slab_line_item(db_session):
    sc = _make_service_code(db_session, "B0008")
    customer = _make_customer(db_session, "Described Slab Co", qbo_id="qbo-descslab", email="ds@ds.com")
    _make_center(db_session, customer.id, "PAR")
    ps = _make_product(db_session, "Olivia AI Bookings for Imaging Workflow", "qbo-descslab1")
    _link_slab_service(
        db_session, customer, ps, [(1, 1000, 5.0)],
        column="Confirmed Appointment (4)", description="Imaging bookings",
    )

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv([("PAR", {"Confirmed Appointment (4)": 500})], ["Confirmed Appointment (4)"])
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)

    today = date.today()
    first_of_current = today.replace(day=1)
    month_label = (first_of_current - timedelta(days=1)).strftime("%b %y")

    assert result.invoices_created == 1
    desc = qbo.invoices[0]["Line"][0]["Description"]
    assert desc == f"Imaging bookings – X – 1-1000 Booking for {month_label}"


def test_no_description_leaves_output_unchanged(db_session):
    """Regression guard: a row with no description produces exactly today's
    "{Center} for {Mon YY}" text, with no leading separator."""
    sc = _make_service_code(db_session, "B0009")
    customer = _make_customer(db_session, "Plain Co", qbo_id="qbo-plain", email="plain@plain.com")
    _make_center(db_session, customer.id, "PAR")
    ps = _make_product(db_session, "Gardening", "qbo-plain1")
    _link_service(db_session, customer, ps, sc, 2.0)  # description=None

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv([("PAR", {"Gardening": 10})], ["Gardening"])
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)

    today = date.today()
    first_of_current = today.replace(day=1)
    month_label = (first_of_current - timedelta(days=1)).strftime("%b %y")

    assert result.invoices_created == 1
    desc = qbo.invoices[0]["Line"][0]["Description"]
    assert desc == f"X for {month_label}"


# ── Fixed pricing ─────────────────────────────────────────────────────────────

def _last_month_label() -> str:
    return (date.today().replace(day=1) - timedelta(days=1)).strftime("%b %y")


def test_fixed_service_adds_line_without_any_sheet_column(db_session):
    """A fixed row bills its own quantity x rate — nothing to do with the sheet."""
    sc = _make_service_code(db_session, "B0010")
    customer = _make_customer(db_session, "Fixed Co", qbo_id="qbo-fixed", email="fx@fx.com")
    _make_center(db_session, customer.id, "PAR")
    gardening = _make_product(db_session, "Gardening", "qbo-fixed-g")
    fee = _make_product(db_session, "E-Referral Portal Monthly Subscription Fees B0003", "qbo-fixed-fee")
    _link_service(db_session, customer, gardening, sc, 2.0)
    _link_fixed_service(db_session, customer, fee, quantity=3, rate=150.0, description="Portal subscription")

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv([("PAR", {"Gardening": 10})], ["Gardening"])
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)

    assert result.invoices_created == 1
    lines = qbo.invoices[0]["Line"]
    assert len(lines) == 2
    fixed = next(l for l in lines if l["SalesItemLineDetail"]["ItemRef"]["value"] == "qbo-fixed-fee")
    assert fixed["SalesItemLineDetail"]["Qty"] == 3.0
    assert fixed["SalesItemLineDetail"]["UnitPrice"] == 150.0
    assert fixed["Amount"] == pytest.approx(450.0)
    assert fixed["Description"] == f"Portal subscription for {_last_month_label()}"


def test_fixed_service_description_falls_back_to_product_name(db_session):
    customer = _make_customer(db_session, "Fixed NoDesc Co", qbo_id="qbo-fxnd", email="fxnd@fx.com")
    _make_center(db_session, customer.id, "PAR")
    fee = _make_product(db_session, "Software Development Charges B0005", "qbo-fxnd-fee")
    _link_fixed_service(db_session, customer, fee, quantity=1, rate=500.0)

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv([("PAR", {"Unrelated": 1})], ["Unrelated"])
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)

    assert result.invoices_created == 1
    assert qbo.invoices[0]["Line"][0]["Description"] == (
        f"Software Development Charges B0005 for {_last_month_label()}"
    )


def test_fixed_only_customer_is_still_invoiced(db_session):
    """No metric line at all — the fixed line alone is enough for an invoice."""
    customer = _make_customer(db_session, "Fixed Only Co", qbo_id="qbo-fxonly", email="fo@fx.com")
    _make_center(db_session, customer.id, "PAR")
    fee = _make_product(db_session, "Consulting services B0006", "qbo-fxonly-fee")
    _link_fixed_service(db_session, customer, fee, quantity=2, rate=100.0, description="Preread")

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv([("PAR", {"Unrelated": 1})], ["Unrelated"])
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)

    assert result.invoices_created == 1
    assert len(qbo.invoices[0]["Line"]) == 1


def test_fixed_service_billed_once_across_a_customers_invoices(db_session):
    """A grouped invoice + a standalone one -> two invoices, but the fixed
    charge is billed once, on the first."""
    sc = _make_service_code(db_session, "B0011")
    customer = _make_customer(db_session, "Two Invoice Fixed Co", qbo_id="qbo-fx2", email="fx2@fx.com")
    ctr_a = _make_center(db_session, customer.id, "PARA")
    ctr_b = _make_center(db_session, customer.id, "PARB")
    _make_center(db_session, customer.id, "ARGX")
    _make_grouping(db_session, customer.id, [ctr_a, ctr_b])
    gardening = _make_product(db_session, "Gardening", "qbo-fx2-g")
    fee = _make_product(db_session, "Implementation Charges B0004", "qbo-fx2-fee")
    _link_service(db_session, customer, gardening, sc, 2.0)
    _link_fixed_service(db_session, customer, fee, quantity=1, rate=999.0)

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv(
        [("PARA", {"Gardening": 5}), ("PARB", {"Gardening": 3}), ("ARGX", {"Gardening": 7})],
        ["Gardening"],
    )
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)

    assert result.invoices_created == 2
    has_fixed = [
        any(l["SalesItemLineDetail"]["ItemRef"]["value"] == "qbo-fx2-fee" for l in inv["Line"])
        for inv in qbo.invoices
    ]
    assert has_fixed == [True, False]


def test_fixed_service_lands_on_the_first_invoice_that_is_actually_created(db_session):
    """If the first invoice fails in QBO, the fixed charge moves to the next one."""
    sc = _make_service_code(db_session, "B0012")
    customer = _make_customer(db_session, "Retry Fixed Co", qbo_id="qbo-fxr", email="fxr@fx.com")
    ctr_a = _make_center(db_session, customer.id, "PARA")
    ctr_b = _make_center(db_session, customer.id, "PARB")
    _make_center(db_session, customer.id, "ARGX")
    _make_grouping(db_session, customer.id, [ctr_a, ctr_b])
    gardening = _make_product(db_session, "Gardening", "qbo-fxr-g")
    fee = _make_product(db_session, "Implementation Charges B0004", "qbo-fxr-fee")
    _link_service(db_session, customer, gardening, sc, 2.0)
    _link_fixed_service(db_session, customer, fee, quantity=1, rate=999.0)

    class FailFirstQBO(FakeQBO):
        def __init__(self) -> None:
            super().__init__()
            self._calls = 0

        def create_invoice(self, access_token, realm_id, payload):
            self._calls += 1
            if self._calls == 1:
                raise RuntimeError("QBO hiccup")
            return super().create_invoice(access_token, realm_id, payload)

    qbo = FailFirstQBO()
    csv_bytes = _make_raw_csv(
        [("PARA", {"Gardening": 5}), ("PARB", {"Gardening": 3}), ("ARGX", {"Gardening": 7})],
        ["Gardening"],
    )
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)

    assert result.invoices_failed == 1
    assert result.invoices_created == 1
    fixed_lines = [
        l for inv in qbo.invoices for l in inv["Line"]
        if l["SalesItemLineDetail"]["ItemRef"]["value"] == "qbo-fxr-fee"
    ]
    assert len(fixed_lines) == 1


def test_preview_shows_fixed_line_once_per_customer(db_session):
    from app.schemas.invoice_validation import RevalidateRequest, ValidatedRow
    from app.services.invoice_generation import build_line_item_preview

    sc = _make_service_code(db_session, "B0013")
    customer = _make_customer(db_session, "Preview Fixed Co", qbo_id="qbo-pfx", email="pfx@fx.com")
    ctr_a = _make_center(db_session, customer.id, "PARA")
    ctr_b = _make_center(db_session, customer.id, "PARB")
    _make_center(db_session, customer.id, "ARGX")
    _make_grouping(db_session, customer.id, [ctr_a, ctr_b])
    gardening = _make_product(db_session, "Gardening", "qbo-pfx-g")
    fee = _make_product(db_session, "Implementation Charges B0004", "qbo-pfx-fee")
    _link_service(db_session, customer, gardening, sc, 2.0)
    _link_fixed_service(db_session, customer, fee, quantity=2, rate=50.0, description="Go-live")

    def _row(i, cid):
        return ValidatedRow(row_index=i, center_id=cid, center_name="X", center_prefix=cid,
                            metrics={"Gardening": 5}, matched=True)

    body = RevalidateRequest(
        metric_columns=["Gardening"],
        rows=[_row(0, "PARA"), _row(1, "PARB"), _row(2, "ARGX")],
    )
    preview = build_line_item_preview(body, db_session)

    assert len(preview["invoices"]) == 2
    per_invoice = [
        [l for l in inv["line_items"] if l["description"] == f"Go-live for {_last_month_label()}"]
        for inv in preview["invoices"]
    ]
    assert [len(x) for x in per_invoice] == [1, 0]
    assert per_invoice[0][0]["quantity"] == 2.0
    assert per_invoice[0][0]["amount"] == pytest.approx(100.0)


# ── Partner customers (centre-scoped services) ─────────────────────────────────

def test_partner_centre_scoped_flat_row_only_applies_to_its_own_centre(db_session):
    """A centre-scoped service only produces a line for its own centre, even
    when grouped with a sibling centre on the same invoice."""
    sc = _make_service_code(db_session, "B0014")
    customer = _make_customer(
        db_session, "Partner Co", qbo_id="qbo-partner1", email="p1@p1.com",
        category=CustomerCategory.partner,
    )
    ctr_a = _make_center(db_session, customer.id, "PARA")
    ctr_b = _make_center(db_session, customer.id, "PARB")
    _make_grouping(db_session, customer.id, [ctr_a, ctr_b])
    ps = _make_product(db_session, "Gardening", "qbo-partner1-g")
    _link_service(db_session, customer, ps, sc, 5.0, center=ctr_a)  # only centre A

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv([("PARA", {"Gardening": 3}), ("PARB", {"Gardening": 7})], ["Gardening"])
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)

    assert result.invoices_created == 1
    lines = qbo.invoices[0]["Line"]
    assert len(lines) == 1
    assert lines[0]["SalesItemLineDetail"]["Qty"] == 3.0


def test_partner_same_product_different_centres_priced_independently(db_session):
    sc = _make_service_code(db_session, "B0015")
    customer = _make_customer(
        db_session, "Partner Two Co", qbo_id="qbo-partner2", email="p2@p2.com",
        category=CustomerCategory.partner,
    )
    ctr_a = _make_center(db_session, customer.id, "PARA")
    ctr_b = _make_center(db_session, customer.id, "PARB")
    _make_grouping(db_session, customer.id, [ctr_a, ctr_b])
    ps = _make_product(db_session, "Gardening", "qbo-partner2-g")
    _link_service(db_session, customer, ps, sc, 5.0, center=ctr_a)
    _link_service(db_session, customer, ps, sc, 9.0, center=ctr_b)

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv([("PARA", {"Gardening": 3}), ("PARB", {"Gardening": 3})], ["Gardening"])
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)

    assert result.invoices_created == 1
    lines = qbo.invoices[0]["Line"]
    assert len(lines) == 2
    amounts = sorted(l["Amount"] for l in lines)
    assert amounts == pytest.approx([15.0, 27.0])


def test_partner_centre_scoped_fixed_bills_once_on_its_own_centres_invoice(db_session):
    """A centre-scoped fixed row only appears on the invoice that actually
    contains its own centre — not on a sibling invoice for other centres.

    All of a customer's *ungrouped* centres land on one shared invoice (see
    the other Fixed-pricing tests), so — same as them — this needs an
    explicit grouping to get two separate invoices to compare."""
    sc = _make_service_code(db_session, "B0016")
    customer = _make_customer(
        db_session, "Partner Fixed Co", qbo_id="qbo-partner3", email="p3@p3.com",
        category=CustomerCategory.partner,
    )
    ctr_a = _make_center(db_session, customer.id, "PARA")
    ctr_b = _make_center(db_session, customer.id, "PARB")
    ctr_c = _make_center(db_session, customer.id, "PARC")
    _make_grouping(db_session, customer.id, [ctr_a, ctr_b])  # PARA+PARB share one invoice; PARC is standalone
    gardening = _make_product(db_session, "Gardening", "qbo-partner3-g")
    fee = _make_product(db_session, "Implementation Charges B0004", "qbo-partner3-fee")
    _link_service(db_session, customer, gardening, sc, 2.0, center=ctr_a)
    _link_service(db_session, customer, gardening, sc, 2.0, center=ctr_b)
    _link_service(db_session, customer, gardening, sc, 2.0, center=ctr_c)
    _link_fixed_service(db_session, customer, fee, quantity=1, rate=999.0, center=ctr_a)

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv(
        [("PARA", {"Gardening": 5}), ("PARB", {"Gardening": 7}), ("PARC", {"Gardening": 3})],
        ["Gardening"],
    )
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)

    assert result.invoices_created == 2
    has_fixed = [
        any(l["SalesItemLineDetail"]["ItemRef"]["value"] == "qbo-partner3-fee" for l in inv["Line"])
        for inv in qbo.invoices
    ]
    assert has_fixed.count(True) == 1


# ── Input pricing (quantity typed in at Validate time) ─────────────────────────

def test_input_service_uses_supplied_quantity(db_session):
    sc = _make_service_code(db_session, "B0017")
    customer = _make_customer(db_session, "Input Co", qbo_id="qbo-input1", email="i1@i1.com")
    _make_center(db_session, customer.id, "PAR")
    gardening = _make_product(db_session, "Gardening", "qbo-input1-g")
    consulting = _make_product(db_session, "Consulting services B0006", "qbo-input1-c")
    _link_service(db_session, customer, gardening, sc, 2.0)
    input_cps = _link_input_service(db_session, customer, consulting, rate=150.0, description="Preread")

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv([("PAR", {"Gardening": 5})], ["Gardening"])
    result = generate_invoices(
        db_session, qbo, "tok", "realm", "f.csv", csv_bytes,
        input_quantities={input_cps.id: Decimal("3")},
    )

    assert result.invoices_created == 1
    lines = qbo.invoices[0]["Line"]
    assert len(lines) == 2
    input_line = next(l for l in lines if l["SalesItemLineDetail"]["ItemRef"]["value"] == "qbo-input1-c")
    assert input_line["SalesItemLineDetail"]["Qty"] == 3.0
    assert input_line["SalesItemLineDetail"]["UnitPrice"] == 150.0
    assert input_line["Amount"] == pytest.approx(450.0)
    assert input_line["Description"] == f"Preread for {_last_month_label()}"


def test_input_service_with_no_supplied_quantity_produces_no_line(db_session):
    """No input_quantities entry (or a non-positive one) — skipped, same as
    an unmapped flat/slab column, never guessed."""
    sc = _make_service_code(db_session, "B0018")
    customer = _make_customer(db_session, "Input No Qty Co", qbo_id="qbo-input2", email="i2@i2.com")
    _make_center(db_session, customer.id, "PAR")
    gardening = _make_product(db_session, "Gardening", "qbo-input2-g")
    consulting = _make_product(db_session, "Consulting services B0006", "qbo-input2-c")
    _link_service(db_session, customer, gardening, sc, 2.0)
    _link_input_service(db_session, customer, consulting, rate=150.0)

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv([("PAR", {"Gardening": 5})], ["Gardening"])
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)

    assert result.invoices_created == 1
    assert len(qbo.invoices[0]["Line"]) == 1  # only Gardening


def test_validation_reports_input_requirement_until_satisfied(db_session):
    from app.schemas.invoice_validation import InputQuantityEntry, RevalidateRequest, ValidatedRow
    from app.services.invoice_validation import revalidate

    sc = _make_service_code(db_session, "B0019")
    customer = _make_customer(db_session, "Input Req Co", qbo_id="qbo-input3", email="i3@i3.com")
    _make_center(db_session, customer.id, "PAR")
    gardening = _make_product(db_session, "Gardening", "qbo-input3-g")
    consulting = _make_product(db_session, "Consulting services B0006", "qbo-input3-c")
    _link_service(db_session, customer, gardening, sc, 2.0)
    input_cps = _link_input_service(db_session, customer, consulting, rate=150.0)

    rows = [ValidatedRow(row_index=0, center_id="PAR", center_name="X", center_prefix="PAR", metrics={"Gardening": 5}, matched=True)]

    unsatisfied = revalidate(RevalidateRequest(metric_columns=["Gardening"], rows=rows), db_session)
    assert unsatisfied.has_errors is False
    assert len(unsatisfied.input_requirements) == 1
    assert unsatisfied.input_requirements[0].customer_product_and_service_id == input_cps.id

    satisfied = revalidate(
        RevalidateRequest(
            metric_columns=["Gardening"], rows=rows,
            input_quantities=[InputQuantityEntry(customer_product_and_service_id=input_cps.id, quantity=Decimal("2"))],
        ),
        db_session,
    )
    assert satisfied.input_requirements == []


# ── Drive attachment ───────────────────────────────────────────────────────────

def test_match_exact_filenames_requires_exact_name_including_extension(monkeypatch):
    """Exact, case-insensitive match — a same-stem file with a different
    extension does not count, unlike the old fuzzy stem-based matcher."""
    files = [
        {"id": "1", "name": "PAR.xlsx", "mimeType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"},
        {"id": "2", "name": "PAR.pdf", "mimeType": "application/pdf"},
    ]
    monkeypatch.setattr(gdrive_client, "list_folder_files", lambda folder_id: files)

    matched = gdrive_client.match_exact_filenames("folder-id", ["par.xlsx"])

    assert set(matched.keys()) == {"par.xlsx"}
    assert matched["par.xlsx"]["id"] == "1"


def _fake_drive_folder(monkeypatch, files_by_exact_name: dict[str, dict]):
    """files_by_exact_name: {filename_lower: {"id": ..., "name": ..., "mimeType": ...}}
    — exact filename match, mirroring gdrive_client.match_exact_filenames."""
    monkeypatch.setattr(gdrive_client, "extract_folder_id", lambda url: "fake-folder-id")
    monkeypatch.setattr(
        gdrive_client, "match_exact_filenames",
        lambda folder_id, wanted: {
            k: v for k, v in files_by_exact_name.items() if k in {w.strip().lower() for w in wanted}
        },
    )
    monkeypatch.setattr(
        gdrive_client, "download_file",
        lambda file_id, mime_type: (b"fake xlsx bytes", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
    )


def test_drive_attachment_matched_center(db_session, monkeypatch):
    sc = _make_service_code(db_session, "SC-DRV1")
    customer = _make_customer(db_session, "Drive Co", qbo_id="qbo-drive1", email="d1@d1.com", add_attachment_in_mail=True)
    _make_center(db_session, customer.id, "PAR", drive_file_names="PAR.xlsx")
    ps = _make_product(db_session, "Gardening", "qbo-drive-g1")
    _link_service(db_session, customer, ps, sc, 5.0)
    _fake_drive_folder(monkeypatch, {"par.xlsx": {"id": "file-1", "name": "PAR.xlsx", "mimeType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}})

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv([("PAR", {"Gardening": 3})], ["Gardening"])
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes, drive_folder_url="https://drive.google.com/drive/folders/anything")

    assert result.invoices_created == 1
    assert len(qbo.attachments) == 1
    att = qbo.attachments[0]
    assert att["filename"] == "PAR.xlsx"
    assert att["invoice_id"] == qbo.invoices[0]["Id"]


def test_drive_attachment_multiple_filenames_for_one_center(db_session, monkeypatch):
    """A centre can list more than one Drive file name, comma-separated —
    every configured one that's found gets attached."""
    sc = _make_service_code(db_session, "SC-DRV6")
    customer = _make_customer(db_session, "Multi File Co", qbo_id="qbo-drive6", email="d6@d6.com", add_attachment_in_mail=True)
    _make_center(db_session, customer.id, "PAR", drive_file_names="PAR.xlsx, PAR-Extra.xls")
    ps = _make_product(db_session, "Gardening", "qbo-drive-g6")
    _link_service(db_session, customer, ps, sc, 5.0)
    _fake_drive_folder(monkeypatch, {
        "par.xlsx": {"id": "file-1", "name": "PAR.xlsx", "mimeType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"},
        "par-extra.xls": {"id": "file-2", "name": "PAR-Extra.xls", "mimeType": "application/vnd.ms-excel"},
    })

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv([("PAR", {"Gardening": 3})], ["Gardening"])
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes, drive_folder_url="https://drive.google.com/drive/folders/anything")

    assert result.invoices_created == 1
    assert len(qbo.attachments) == 2
    assert {a["filename"] for a in qbo.attachments} == {"PAR.xlsx", "PAR-Extra.xls"}


def test_drive_attachment_no_match_warns_but_invoice_still_created(db_session, monkeypatch):
    sc = _make_service_code(db_session, "SC-DRV2")
    customer = _make_customer(db_session, "Drive No Match Co", qbo_id="qbo-drive2", email="d2@d2.com", add_attachment_in_mail=True)
    _make_center(db_session, customer.id, "PAR", drive_file_names="PAR.xlsx")
    ps = _make_product(db_session, "Gardening", "qbo-drive-g2")
    _link_service(db_session, customer, ps, sc, 5.0)
    _fake_drive_folder(monkeypatch, {})  # folder has no file named "PAR.xlsx"

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv([("PAR", {"Gardening": 3})], ["Gardening"])
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes, drive_folder_url="https://drive.google.com/drive/folders/anything")

    assert result.invoices_created == 1
    assert len(qbo.attachments) == 0
    assert any("not found" in e for e in result.errors)


def test_drive_attachment_grouped_invoice_attaches_every_matched_center(db_session, monkeypatch):
    sc = _make_service_code(db_session, "SC-DRV3")
    customer = _make_customer(db_session, "Drive Grouped Co", qbo_id="qbo-drive3", email="d3@d3.com", add_attachment_in_mail=True)
    ctr_a = _make_center(db_session, customer.id, "grp-a", drive_file_names="GRP-A.xlsx")
    ctr_b = _make_center(db_session, customer.id, "grp-b", drive_file_names="GRP-B.xlsx")
    _make_grouping(db_session, customer.id, [ctr_a, ctr_b])
    ps = _make_product(db_session, "Gardening", "qbo-drive-g3")
    _link_service(db_session, customer, ps, sc, 2.0)
    _fake_drive_folder(monkeypatch, {
        "grp-a.xlsx": {"id": "file-a", "name": "GRP-A.xlsx", "mimeType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"},
        "grp-b.xlsx": {"id": "file-b", "name": "GRP-B.xlsx", "mimeType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"},
    })

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv([("grp-a", {"Gardening": 5}), ("grp-b", {"Gardening": 3})], ["Gardening"])
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes, drive_folder_url="https://drive.google.com/drive/folders/anything")

    assert result.invoices_created == 1
    assert len(qbo.attachments) == 2
    filenames = {a["filename"] for a in qbo.attachments}
    assert filenames == {"GRP-A.xlsx", "GRP-B.xlsx"}
    assert all(a["invoice_id"] == qbo.invoices[0]["Id"] for a in qbo.attachments)


def test_drive_attachment_shared_filename_across_centers_attached_once(db_session, monkeypatch):
    """Two centres on the same invoice configured with the exact same Drive
    file name get it attached once, not once per centre."""
    sc = _make_service_code(db_session, "SC-DRV8")
    customer = _make_customer(db_session, "Shared File Co", qbo_id="qbo-drive8", email="d8@d8.com", add_attachment_in_mail=True)
    ctr_a = _make_center(db_session, customer.id, "shr-a", drive_file_names="SHARED.xlsx")
    ctr_b = _make_center(db_session, customer.id, "shr-b", drive_file_names="SHARED.xlsx")
    _make_grouping(db_session, customer.id, [ctr_a, ctr_b])
    ps = _make_product(db_session, "Gardening", "qbo-drive-g8")
    _link_service(db_session, customer, ps, sc, 2.0)
    _fake_drive_folder(monkeypatch, {
        "shared.xlsx": {"id": "file-shared", "name": "SHARED.xlsx", "mimeType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"},
    })

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv([("shr-a", {"Gardening": 5}), ("shr-b", {"Gardening": 3})], ["Gardening"])
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes, drive_folder_url="https://drive.google.com/drive/folders/anything")

    assert result.invoices_created == 1
    assert len(qbo.attachments) == 1
    assert qbo.attachments[0]["filename"] == "SHARED.xlsx"


def test_no_drive_folder_url_skips_attachment_entirely(db_session, monkeypatch):
    """Without drive_folder_url, gdrive_client is never touched at all."""
    monkeypatch.setattr(
        gdrive_client, "extract_folder_id",
        lambda url: (_ for _ in ()).throw(AssertionError("should not be called")),
    )
    sc = _make_service_code(db_session, "SC-DRV4")
    customer = _make_customer(db_session, "No Drive Co", qbo_id="qbo-drive4", email="d4@d4.com")
    _make_center(db_session, customer.id, "PAR")
    ps = _make_product(db_session, "Gardening", "qbo-drive-g4")
    _link_service(db_session, customer, ps, sc, 5.0)

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv([("PAR", {"Gardening": 3})], ["Gardening"])
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)

    assert result.invoices_created == 1
    assert len(qbo.attachments) == 0


def test_drive_attachment_skipped_when_customer_opted_out(db_session, monkeypatch):
    """Mail attachment off suppresses Drive lookup entirely for that
    customer, even when a centre still has a Drive file name configured —
    both add_attachment_in_mail AND the centre's file name must be set."""
    sc = _make_service_code(db_session, "SC-DRV5")
    customer = _make_customer(db_session, "Opted Out Co", qbo_id="qbo-drive5", email="d5@d5.com", add_attachment_in_mail=False)
    _make_center(db_session, customer.id, "PAR", drive_file_names="PAR.xlsx")
    ps = _make_product(db_session, "Gardening", "qbo-drive-g5")
    _link_service(db_session, customer, ps, sc, 5.0)
    _fake_drive_folder(monkeypatch, {"par.xlsx": {"id": "file-1", "name": "PAR.xlsx", "mimeType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}})

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv([("PAR", {"Gardening": 3})], ["Gardening"])
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes, drive_folder_url="https://drive.google.com/drive/folders/anything")

    assert result.invoices_created == 1
    assert len(qbo.attachments) == 0
    assert not any("Drive" in e for e in result.errors)  # not required, so no warning either


def test_center_without_drive_file_name_never_checked(db_session, monkeypatch):
    """A centre with no Drive file name configured is skipped entirely — no
    attachment is attempted and no warning is raised, even though the
    folder has files sitting in it and the customer opted into attachments."""
    sc = _make_service_code(db_session, "SC-DRV7")
    customer = _make_customer(db_session, "No Filename Co", qbo_id="qbo-drive7", email="d7@d7.com", add_attachment_in_mail=True)
    _make_center(db_session, customer.id, "PAR")
    ps = _make_product(db_session, "Gardening", "qbo-drive-g7")
    _link_service(db_session, customer, ps, sc, 5.0)
    _fake_drive_folder(monkeypatch, {"unrelated.xlsx": {"id": "file-1", "name": "unrelated.xlsx", "mimeType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}})

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv([("PAR", {"Gardening": 3})], ["Gardening"])
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes, drive_folder_url="https://drive.google.com/drive/folders/anything")

    assert result.invoices_created == 1
    assert len(qbo.attachments) == 0
    assert not any("Drive" in e for e in result.errors)


# ── Blocking Drive-attachment check at Validate time ───────────────────────────

def test_validate_blocks_when_attachment_required_and_missing(db_session, monkeypatch):
    from app.schemas.invoice_validation import RevalidateRequest, ValidatedRow
    from app.services.invoice_validation import revalidate

    sc = _make_service_code(db_session, "SC-PF1")
    customer = _make_customer(db_session, "Pre-flight Co", qbo_id="qbo-pf1", email="pf1@pf1.com", add_attachment_in_mail=True)
    _make_center(db_session, customer.id, "PAR", drive_file_names="PAR.xlsx")
    ps = _make_product(db_session, "Gardening", "qbo-pf1-g")
    _link_service(db_session, customer, ps, sc, 5.0)
    _fake_drive_folder(monkeypatch, {})  # no files at all

    rows = [ValidatedRow(row_index=0, center_id="PAR", center_name="X", center_prefix="PAR", metrics={}, matched=True)]
    body = RevalidateRequest(metric_columns=["Gardening"], rows=rows, drive_folder_url="https://drive.google.com/drive/folders/anything")
    res = revalidate(body, db_session)

    assert res.has_errors is True
    errs = next(ce.errors for ce in res.customer_errors if ce.customer_display_name == "Pre-flight Co")
    assert any("PAR.xlsx" in e for e in errs)


def test_validate_no_error_when_attachment_not_required(db_session, monkeypatch):
    from app.schemas.invoice_validation import RevalidateRequest, ValidatedRow
    from app.services.invoice_validation import revalidate

    sc = _make_service_code(db_session, "SC-PF2")
    # add_attachment_in_mail=True on purpose — the centre having no Drive
    # file name configured is enough on its own to skip the check, even
    # with the flag on (both must be true for the check to apply at all).
    customer = _make_customer(db_session, "No Opt-in Co", qbo_id="qbo-pf2", email="pf2@pf2.com", add_attachment_in_mail=True)
    _make_center(db_session, customer.id, "PAR")
    ps = _make_product(db_session, "Gardening", "qbo-pf2-g")
    _link_service(db_session, customer, ps, sc, 5.0)
    _fake_drive_folder(monkeypatch, {})  # no files at all — doesn't matter, not required

    rows = [ValidatedRow(row_index=0, center_id="PAR", center_name="X", center_prefix="PAR", metrics={}, matched=True)]
    body = RevalidateRequest(metric_columns=["Gardening"], rows=rows, drive_folder_url="https://drive.google.com/drive/folders/anything")
    res = revalidate(body, db_session)

    assert res.has_errors is False


def test_validate_no_error_when_attachment_matched(db_session, monkeypatch):
    from app.schemas.invoice_validation import RevalidateRequest, ValidatedRow
    from app.services.invoice_validation import revalidate

    sc = _make_service_code(db_session, "SC-PF3")
    customer = _make_customer(db_session, "Matched Co", qbo_id="qbo-pf3", email="pf3@pf3.com", add_attachment_in_mail=True)
    _make_center(db_session, customer.id, "PAR", drive_file_names="PAR.xlsx")
    ps = _make_product(db_session, "Gardening", "qbo-pf3-g")
    _link_service(db_session, customer, ps, sc, 5.0)
    _fake_drive_folder(monkeypatch, {"par.xlsx": {"id": "file-1", "name": "PAR.xlsx", "mimeType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}})

    rows = [ValidatedRow(row_index=0, center_id="PAR", center_name="X", center_prefix="PAR", metrics={}, matched=True)]
    body = RevalidateRequest(metric_columns=["Gardening"], rows=rows, drive_folder_url="https://drive.google.com/drive/folders/anything")
    res = revalidate(body, db_session)

    assert res.has_errors is False


def test_validate_no_error_when_mail_attachment_off_even_with_centre_filename(db_session, monkeypatch):
    """Mail attachment off suppresses the check entirely, even though the
    centre has a Drive file name configured and the folder has no match for
    it — the flag being off is enough on its own to skip the check."""
    from app.schemas.invoice_validation import RevalidateRequest, ValidatedRow
    from app.services.invoice_validation import revalidate

    sc = _make_service_code(db_session, "SC-PF5")
    customer = _make_customer(db_session, "Flag Off Co", qbo_id="qbo-pf5", email="pf5@pf5.com", add_attachment_in_mail=False)
    _make_center(db_session, customer.id, "PAR", drive_file_names="PAR.xlsx")
    ps = _make_product(db_session, "Gardening", "qbo-pf5-g")
    _link_service(db_session, customer, ps, sc, 5.0)
    _fake_drive_folder(monkeypatch, {})  # no files at all — doesn't matter, flag is off

    rows = [ValidatedRow(row_index=0, center_id="PAR", center_name="X", center_prefix="PAR", metrics={}, matched=True)]
    body = RevalidateRequest(metric_columns=["Gardening"], rows=rows, drive_folder_url="https://drive.google.com/drive/folders/anything")
    res = revalidate(body, db_session)

    assert res.has_errors is False


def test_validate_blocks_when_attachment_required_and_no_folder_link(db_session):
    from app.schemas.invoice_validation import RevalidateRequest, ValidatedRow
    from app.services.invoice_validation import revalidate

    sc = _make_service_code(db_session, "SC-PF4")
    customer = _make_customer(db_session, "No Link Co", qbo_id="qbo-pf4", email="pf4@pf4.com", add_attachment_in_mail=True)
    _make_center(db_session, customer.id, "PAR", drive_file_names="PAR.xlsx")
    ps = _make_product(db_session, "Gardening", "qbo-pf4-g")
    _link_service(db_session, customer, ps, sc, 5.0)

    rows = [ValidatedRow(row_index=0, center_id="PAR", center_name="X", center_prefix="PAR", metrics={}, matched=True)]
    body = RevalidateRequest(metric_columns=["Gardening"], rows=rows, drive_folder_url=None)
    res = revalidate(body, db_session)

    assert res.has_errors is True
    errs = next(ce.errors for ce in res.customer_errors if ce.customer_display_name == "No Link Co")
    assert any("no Drive folder link" in e for e in errs)


# ── Per-customer payment terms (invoice due date) ─────────────────────────────

def test_customer_default_payment_terms_is_15_days(db_session):
    sc = _make_service_code(db_session, "SC-TERMS1")
    customer = _make_customer(db_session, "Default Terms Co", qbo_id="qbo-terms1", email="t1@t1.com")
    assert customer.payment_terms_days == 15
    _make_center(db_session, customer.id, "PAR")
    ps = _make_product(db_session, "Gardening", "qbo-terms-g1")
    _link_service(db_session, customer, ps, sc, 5.0)

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv([("PAR", {"Gardening": 1})], ["Gardening"])
    generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)

    payload = qbo.invoices[0]
    expected_due = (date.fromisoformat(payload["TxnDate"]) + timedelta(days=15)).isoformat()
    assert payload["DueDate"] == expected_due


def test_customer_custom_payment_terms_used_in_qbo_due_date(db_session):
    sc = _make_service_code(db_session, "SC-TERMS2")
    customer = _make_customer(db_session, "Net 45 Co", qbo_id="qbo-terms2", email="t2@t2.com", payment_terms_days=45)
    _make_center(db_session, customer.id, "PAR")
    ps = _make_product(db_session, "Gardening", "qbo-terms-g2")
    _link_service(db_session, customer, ps, sc, 5.0)

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv([("PAR", {"Gardening": 1})], ["Gardening"])
    generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)

    payload = qbo.invoices[0]
    expected_due = (date.fromisoformat(payload["TxnDate"]) + timedelta(days=45)).isoformat()
    assert payload["DueDate"] == expected_due


def test_different_customers_get_their_own_due_date_in_same_run(db_session):
    sc = _make_service_code(db_session, "SC-TERMS3")
    fast_customer = _make_customer(db_session, "Net 7 Co", qbo_id="qbo-terms3a", email="t3a@t3a.com", payment_terms_days=7)
    slow_customer = _make_customer(db_session, "Net 60 Co", qbo_id="qbo-terms3b", email="t3b@t3b.com", payment_terms_days=60)
    _make_center(db_session, fast_customer.id, "fastctr")
    _make_center(db_session, slow_customer.id, "slowctr")
    ps1 = _make_product(db_session, "Gardening", "qbo-terms-g3a")
    ps2 = _make_product(db_session, "Cleaning", "qbo-terms-g3b")
    _link_service(db_session, fast_customer, ps1, sc, 5.0)
    _link_service(db_session, slow_customer, ps2, sc, 5.0)

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv(
        [("fastctr", {"Gardening": 1, "Cleaning": 0}), ("slowctr", {"Gardening": 0, "Cleaning": 1})],
        ["Gardening", "Cleaning"],
    )
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)

    assert result.invoices_created == 2
    by_customer_ref = {inv["CustomerRef"]["value"]: inv for inv in qbo.invoices}
    fast_inv = by_customer_ref["qbo-terms3a"]
    slow_inv = by_customer_ref["qbo-terms3b"]
    assert fast_inv["DueDate"] == (date.fromisoformat(fast_inv["TxnDate"]) + timedelta(days=7)).isoformat()
    assert slow_inv["DueDate"] == (date.fromisoformat(slow_inv["TxnDate"]) + timedelta(days=60)).isoformat()


# ── Endpoint tests ────────────────────────────────────────────────────────────

def test_upload_endpoint_rejects_bad_extension(admin_client):
    r = admin_client.post(
        "/api/v1/invoice-uploads",
        files={"file": ("data.pdf", b"fake", "application/pdf")},
    )
    assert r.status_code == 422


def test_upload_endpoint_accessible_by_supervisor(supervisor_client):
    # Supervisors are now allowed to import files; QBO not connected → 503
    csv_bytes = _make_raw_csv([("x", {"Gardening": 1})], ["Gardening"])
    r = supervisor_client.post(
        "/api/v1/invoice-uploads",
        files={"file": ("data.csv", csv_bytes, "text/csv")},
    )
    assert r.status_code == 503  # QBO not connected, not 401/403


def test_upload_endpoint_csv_no_qbo(admin_client):
    csv_bytes = _make_raw_csv([("x", {"Gardening": 1})], ["Gardening"])
    r = admin_client.post(
        "/api/v1/invoice-uploads",
        files={"file": ("data.csv", csv_bytes, "text/csv")},
    )
    assert r.status_code == 503


# ── DB persistence tests ──────────────────────────────────────────────────────

def test_db_records_persisted_when_upload_id_provided(db_session):
    from app.models.generated_invoice import GeneratedInvoice, GeneratedInvoiceCenter, GeneratedInvoiceLineItem
    from app.models.invoice_upload import InvoiceUpload

    user = make_user(db_session, "admin@db.com", UserRole.admin)
    upload = InvoiceUpload(file_name="test.csv", uploaded_by_id=user.id, status="processing")
    db_session.add(upload)
    db_session.commit()
    db_session.refresh(upload)

    sc = _make_service_code(db_session, "SC-P")
    customer = _make_customer(db_session, "Persist Co", qbo_id="qbo-persist", email="p@p.com")
    _make_center(db_session, customer.id, "persist_center")
    ps = _make_product(db_session, "Gardening", "qbo-gp1")
    _link_service(db_session, customer, ps, sc, 10.0)

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv([("persist_center", {"Gardening": 3})], ["Gardening"])
    result = generate_invoices(
        db_session, qbo, "tok", "realm", "test.csv", csv_bytes,
        invoice_upload_id=upload.id,
    )
    db_session.commit()

    assert result.invoices_created == 1

    gen_inv = db_session.query(GeneratedInvoice).filter(GeneratedInvoice.invoice_upload_id == upload.id).first()
    assert gen_inv is not None
    assert gen_inv.send_status == "pending"
    assert gen_inv.invoice_number.startswith("INV-")
    # 3 × 10.00 = 30.00 subtotal + 10% GST = 33.00 (GST-inclusive, matches QBO)
    assert gen_inv.subtotal == Decimal("30.00")
    assert gen_inv.gst_amount == Decimal("3.00")
    assert gen_inv.total_amount == Decimal("33.00")
    assert gen_inv.invoice_date is not None
    assert gen_inv.period_month == gen_inv.invoice_date.strftime("%Y-%m")
    assert gen_inv.customer_name == "Persist Co"

    centers = db_session.query(GeneratedInvoiceCenter).filter(
        GeneratedInvoiceCenter.generated_invoice_id == gen_inv.id
    ).all()
    assert len(centers) == 1
    assert centers[0].center_name == "persist_center"

    line_items = db_session.query(GeneratedInvoiceLineItem).filter(
        GeneratedInvoiceLineItem.generated_invoice_id == gen_inv.id
    ).all()
    assert len(line_items) == 1
    assert line_items[0].product_name == "Gardening"
    assert line_items[0].quantity == Decimal("3")
    assert line_items[0].amount == Decimal("30.00")
    assert line_items[0].description is not None


def test_no_db_records_without_upload_id(db_session):
    from app.models.generated_invoice import GeneratedInvoice

    sc = _make_service_code(db_session, "SC-R")
    customer = _make_customer(db_session, "NoPersist Co", qbo_id="qbo-np", email="np@np.com")
    _make_center(db_session, customer.id, "np_center")
    ps = _make_product(db_session, "Gardening", "qbo-gnp")
    _link_service(db_session, customer, ps, sc, 5.0)

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv([("np_center", {"Gardening": 1})], ["Gardening"])
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)

    assert result.invoices_created == 1
    assert db_session.query(GeneratedInvoice).count() == 0


def test_get_upload_detail_404(admin_client):
    r = admin_client.get("/api/v1/invoice-uploads/99999")
    assert r.status_code == 404


def test_get_upload_detail_endpoint(admin_client, db_session, admin_user):
    from app.models.generated_invoice import GeneratedInvoice
    from app.models.invoice_upload import InvoiceUpload

    upload = InvoiceUpload(
        file_name="detail_test.csv",
        uploaded_by_id=admin_user.id,
        status="completed",
        total_invoices=1,
        success_count=1,
        failed_count=0,
    )
    db_session.add(upload)
    db_session.commit()
    db_session.refresh(upload)

    customer = _make_customer(db_session, "Detail Co", qbo_id="qbo-det")
    gen_inv = GeneratedInvoice(
        invoice_upload_id=upload.id,
        customer_id=customer.id,
        center_group_name="center_a (standalone)",
        total_amount=Decimal("50.00"),
        send_status="sent",
        invoice_number="INV-001",
        quickbooks_invoice_id="qbo-123",
    )
    db_session.add(gen_inv)
    db_session.commit()

    r = admin_client.get(f"/api/v1/invoice-uploads/{upload.id}")
    assert r.status_code == 200
    data = r.json()
    assert data["id"] == upload.id
    assert data["file_name"] == "detail_test.csv"
    assert data["status"] == "completed"
    gi = data["generated_invoices"][0]
    assert gi["invoice_number"] == "INV-001"
    assert gi["send_status"] == "sent"
    assert gi["customer_name"] == "Detail Co"


def test_get_upload_list_endpoint(admin_client, db_session, admin_user):
    from app.models.invoice_upload import InvoiceUpload

    for i in range(3):
        db_session.add(InvoiceUpload(
            file_name=f"file_{i}.csv",
            uploaded_by_id=admin_user.id,
            status="completed",
            total_invoices=i,
            success_count=i,
            failed_count=0,
        ))
    db_session.commit()

    r = admin_client.get("/api/v1/invoice-uploads")
    assert r.status_code == 200
    data = r.json()
    assert len(data) == 3
    assert data[0]["file_name"] == "file_2.csv"
    assert data[0]["total_invoices"] == 2


def test_line_order_follows_service_position_across_centres(db_session):
    """Invoice lines follow the customer's row order (position), product by
    product across all centres on the invoice — not row creation order."""
    sc = _make_service_code(db_session, "SC-ORD")
    customer = _make_customer(db_session, "Order Co", qbo_id="qbo-ord", email="o@o.com")
    ctr_a = _make_center(db_session, customer.id, "ord-a")
    ctr_b = _make_center(db_session, customer.id, "ord-b")
    _make_grouping(db_session, customer.id, [ctr_a, ctr_b])
    ps_first = _make_product(db_session, "Gardening", "qbo-ord-g")
    ps_second = _make_product(db_session, "Cleaning", "qbo-ord-c")
    # Created Gardening-first, but positioned Cleaning-first.
    g = _link_service(db_session, customer, ps_first, sc, 2.0)
    c = _link_service(db_session, customer, ps_second, sc, 3.0)
    g.position, c.position = 1, 0
    db_session.commit()

    qbo = FakeQBO()
    csv_bytes = _make_raw_csv(
        [("ord-a", {"Gardening": 1, "Cleaning": 1}), ("ord-b", {"Gardening": 1, "Cleaning": 1})],
        ["Gardening", "Cleaning"],
    )
    generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes)

    item_ids = [l["SalesItemLineDetail"]["ItemRef"]["value"] for l in qbo.invoices[0]["Line"]]
    assert item_ids == ["qbo-ord-c", "qbo-ord-c", "qbo-ord-g", "qbo-ord-g"]


def test_customer_services_saved_in_request_order(admin_client, db_session):
    """PATCHing customer_services stores positions from the list order, and the
    API returns rows in that order."""
    customer = _make_customer(db_session, "Saved Order Co", qbo_id="qbo-so", email="s@s.com")
    p1 = _make_product(db_session, "Gardening", "qbo-so-g")
    p2 = _make_product(db_session, "Cleaning", "qbo-so-c")
    col = _get_or_create_sheet_column(db_session, "Gardening").id

    def svc(pid):
        return {"product_and_service_id": pid, "sheet_column_id": col, "pricing_type": "flat", "rate": "1"}

    r = admin_client.patch(f"/api/v1/customers/{customer.id}", json={"customer_services": [svc(p2.id), svc(p1.id)]})
    assert r.status_code == 200, r.text
    assert [s["product_and_service_id"] for s in r.json()["customer_services"]] == [p2.id, p1.id]

    r = admin_client.patch(f"/api/v1/customers/{customer.id}", json={"customer_services": [svc(p1.id), svc(p2.id)]})
    assert [s["product_and_service_id"] for s in r.json()["customer_services"]] == [p1.id, p2.id]


def _make_upload(db):
    from app.models.invoice_upload import InvoiceUpload
    up = InvoiceUpload(file_name="f.csv", status="processing")
    db.add(up)
    db.commit()
    db.refresh(up)
    return up


def test_webhook_row_inserted_first_is_taken_over_not_duplicated(db_session):
    """QBO's "invoice created" webhook can save its row before the upload flow
    does. The upload must take that row over — one record per QBO invoice."""
    from app.db.session import SessionLocal
    from app.models.generated_invoice import GeneratedInvoice

    class RacingQBO(FakeQBO):
        def create_invoice(self, access_token, realm_id, payload):
            obj = super().create_invoice(access_token, realm_id, payload)
            other = SessionLocal()  # the webhook's own request/session
            other.add(GeneratedInvoice(
                source="quickbooks", quickbooks_invoice_id=obj["Id"], invoice_number=obj["DocNumber"],
                center_group_name="Race Co", total_amount=Decimal("0"), send_status="sent",
            ))
            other.commit()
            other.close()
            return obj

    sc = _make_service_code(db_session, "SC-RACE")
    customer = _make_customer(db_session, "Race Co", qbo_id="qbo-race", email="r@r.com")
    _make_center(db_session, customer.id, "race-a")
    ps = _make_product(db_session, "Gardening", "qbo-race-g")
    _link_service(db_session, customer, ps, sc, 2.0)
    upload = _make_upload(db_session)

    qbo = RacingQBO()
    csv_bytes = _make_raw_csv([("race-a", {"Gardening": 5})], ["Gardening"])
    result = generate_invoices(db_session, qbo, "tok", "realm", "f.csv", csv_bytes, invoice_upload_id=upload.id)

    assert result.invoices_created == 1, result.errors
    rows = db_session.query(GeneratedInvoice).filter(
        GeneratedInvoice.quickbooks_invoice_id == qbo.invoices[0]["Id"]
    ).all()
    assert len(rows) == 1
    row = rows[0]
    assert row.invoice_upload_id == upload.id
    assert row.source == "platform"
    assert row.center_group_name != "Race Co"  # the upload's group label, not the webhook's
    assert row.send_status == "sent"  # status the webhook was tracking is kept
    assert len(row.line_items) == 1


def test_webhook_after_upload_updates_existing_row(client, db_session, fake_qbo, monkeypatch):
    """A webhook arriving after the upload saved its row updates it in place."""
    from types import SimpleNamespace
    from app.api.v1.endpoints import webhooks
    from app.models.generated_invoice import GeneratedInvoice
    from tests.conftest import webhook_post

    monkeypatch.setattr(webhooks, "get_valid_tokens_sync", lambda: SimpleNamespace(access_token="t", realm_id="r"))

    db_session.add(GeneratedInvoice(
        source="platform", quickbooks_invoice_id="777", invoice_number="INV-777",
        center_group_name="Upload Co (standalone)", total_amount=Decimal("10"), send_status="pending",
    ))
    db_session.commit()
    fake_qbo.get_invoice = lambda *a: {
        "Id": "777", "DocNumber": "INV-777", "EmailStatus": "EmailSent",
        "CustomerRef": {"value": "x", "name": "Upload Co"}, "TotalAmt": 10,
    }

    r = webhook_post(client, {"eventNotifications": [{"dataChangeEvent": {"entities": [
        {"name": "Invoice", "operation": "Emailed", "id": "777"}]}}]})
    assert r.status_code == 200, r.text

    db_session.expire_all()
    rows = db_session.query(GeneratedInvoice).filter(GeneratedInvoice.quickbooks_invoice_id == "777").all()
    assert len(rows) == 1
    assert rows[0].send_status == "sent"
    assert rows[0].center_group_name == "Upload Co (standalone)"
