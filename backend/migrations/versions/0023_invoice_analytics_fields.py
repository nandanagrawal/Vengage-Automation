"""Analytics fields on generated_invoices: GST-inclusive total, subtotal, GST,
billing date / month and a customer-name snapshot.

Until now `total_amount` held the pre-GST line total. It now holds the
GST-inclusive total (= the QBO invoice's TotalAmt). Existing platform rows are
backfilled: subtotal = old total_amount, gst = 10% of it (the rule the
generator used for TotalTax), total_amount = subtotal + gst. The billing date
is the last day of the month before created_at (the generator's TxnDate rule).
Rows created by the QBO webhook alone (source='quickbooks') already hold
QBO's TotalAmt and are left untouched.

Revision ID: 0023
Revises: 0022
Create Date: 2026-11-18
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0023"
down_revision = "0022"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("generated_invoices", sa.Column("subtotal", sa.Numeric(18, 4), nullable=True))
    op.add_column("generated_invoices", sa.Column("gst_amount", sa.Numeric(18, 4), nullable=True))
    op.add_column("generated_invoices", sa.Column("invoice_date", sa.Date(), nullable=True))
    op.add_column("generated_invoices", sa.Column("period_month", sa.String(7), nullable=True))
    op.add_column("generated_invoices", sa.Column("customer_name", sa.String(500), nullable=True))
    op.create_index("ix_generated_invoices_period_month", "generated_invoices", ["period_month"])

    op.execute(
        """
        UPDATE generated_invoices g
        SET subtotal = g.total_amount,
            gst_amount = ROUND(g.total_amount * 0.10, 2),
            total_amount = g.total_amount + ROUND(g.total_amount * 0.10, 2),
            invoice_date = (date_trunc('month', g.created_at)::date - 1),
            period_month = to_char(date_trunc('month', g.created_at)::date - 1, 'YYYY-MM'),
            customer_name = (SELECT c.display_name FROM customers c WHERE c.id = g.customer_id)
        WHERE g.source = 'platform' AND g.subtotal IS NULL
        """
    )


def downgrade() -> None:
    # Restore the pre-GST meaning of total_amount for backfilled/new platform rows.
    op.execute(
        "UPDATE generated_invoices SET total_amount = subtotal WHERE source = 'platform' AND subtotal IS NOT NULL"
    )
    op.drop_index("ix_generated_invoices_period_month", table_name="generated_invoices")
    for col in ("customer_name", "period_month", "invoice_date", "gst_amount", "subtotal"):
        op.drop_column("generated_invoices", col)
