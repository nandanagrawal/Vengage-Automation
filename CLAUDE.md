# Vengage Invoice Automation — Project Knowledge (for Claude)

> **Maintenance rule:** After every feature, bug fix, migration, config change or new gotcha, update this file in the same task (relevant section + a line in [Change log](#change-log)). Keep it accurate over exhaustive. If a section here contradicts the code, fix the section.
>
> Operator-facing walkthrough (UI flow, roles, monthly checklist) lives in [APPLICATION_GUIDE.md](APPLICATION_GUIDE.md). This file is the developer/architecture view; don't duplicate the guide, link to its sections.

## 1. What the app does

Monthly "RAW Data-Imaging" spreadsheet (one row per centre, one column per metric) → draft invoices in **QuickBooks Online (QBO)**, one per customer (or per group of centres), priced from per-customer configuration. Also attaches per-centre files from Google Drive. The app creates invoices in QBO; it does not email them.

Flow: QBO sync (customers, products) → configure customers (centres, services/pricing, groupings, payment terms) → upload sheet → validate (incl. Drive check) → enter Input quantities → preview → generate.

## 2. Stack & layout

| Part | Tech | Path |
|---|---|---|
| Backend | FastAPI, SQLAlchemy 2, Alembic, Pydantic v2, PostgreSQL (psycopg2), httpx, python-jose, pyotp, openpyxl/xlrd, Google API client | [backend/](backend/) |
| Frontend | Next.js 16.2 (App Router, **non-standard — read `node_modules/next/dist/docs/` before writing Next code**, see [frontend/AGENTS.md](frontend/AGENTS.md)), React 19, Tailwind 4, TypeScript, `xlsx` | [frontend/](frontend/) |
| Deploy | [deploy.sh](deploy.sh): git pull → pip install → `alembic upgrade head` → `npm run build` → copy `.next` to `/var/www/...` → pm2 (backend uvicorn :8000, frontend `npm start`) | server |

Backend structure (`backend/app/`):
- `main.py` — app, CORS, security-header middleware; mounts `api_router` at `/api/v1` and QBO OAuth also at legacy `/api/auth` (Intuit redirect URI `…/api/auth/callback`).
- `api/v1/endpoints/` — one file per resource: analytics, reports, auth, auth_qbo, centers, customer_types, customers, dashboard, health, invoice_uploads, invoices, product_and_services, service_codes, sheet_columns, sync, webhooks. `api/deps.py` has auth/role deps and `get_qbo_client`.
- `models/` — SQLAlchemy models (below). `schemas/` — Pydantic. `core/config.py` — `Settings` from `.env`.
- `services/`:
  - [invoice_generation.py](backend/app/services/invoice_generation.py) (largest, ~1.3k lines) — sheet parsing (`parse_spreadsheet`, sheet `RAW Data-Imaging`), line-item building (Flat/Slab/Fixed/Input), QBO payload, `generate_invoices_from_parsed`, `_create_and_send`, Drive attachment (`_attach_center_files`), `build_line_item_preview`.
  - [invoice_validation.py](backend/app/services/invoice_validation.py) — `validate_file`, `revalidate`, `build_preview`.
  - [qbo_client.py](backend/app/services/qbo_client.py), [qbo_sync.py](backend/app/services/qbo_sync.py), [qbo_tokens.py](backend/app/services/qbo_tokens.py) — QBO API, sync, token file/refresh.
  - [gdrive_client.py](backend/app/services/gdrive_client.py) — Drive service-account file lookup/download.
  - `auth_service.py`, `two_factor_service.py`, `totp_crypto.py`, `customer_service.py`.
- `migrations/versions/` — Alembic, currently 0001–0023 (latest: `0023_invoice_analytics_fields`). **Schema changes go through Alembic**, never `create_all` outside tests.
- `scripts/` — one-off ops scripts (import Excel/pricing matrix, backfills, `reset_qbo_from_local.py`, `set_center_drive_filenames.py`, `migrate_slab_customers.py`, `export_*`, `create_product_and_service.py`). Most default to **dry-run**; pass the apply flag explicitly.
- `tests/` — pytest, SQLite temp DB, `FakeQBO` fixture (see `conftest.py`). Run: `cd backend && pytest`.

Frontend (`frontend/`): pages under `app/(main)/` — dashboard, customers (+ `[id]`, `[id]/edit`), import (monthly flow, biggest page), invoices, product-mapping, settings; `app/(auth)/login`. API client in [frontend/lib/api.ts](frontend/lib/api.ts); auth helpers `lib/auth.ts`, `lib/useAuth.ts`; guards in `app/components/` (`AuthGuard`, `QboGuard`).

## 3. Domain model (key tables)

- **User** (role admin/supervisor, mandatory TOTP 2FA, backup codes, trusted devices). First user via `POST /auth/register/first`.
- **Customer** — synced from QBO (no owner → only admins can edit) or local; `category` Direct | Partner; status/approval; payment terms (default 15 days); mail-attachment flag.
- **Center** — belongs to a customer; **name is globally unique**; has `drive_file_names` (Drive files to attach).
- **ProductAndService** — synced from QBO (deleting in QBO removes it and customer mappings on next sync).
- **CustomerProductAndService** (+ `…Slab` rows) — per-customer pricing: type Flat | Slab | Fixed | Input, rate, `sheet_column` supplying quantity (Flat/Slab), `position` (line order), and for **Partner** customers scoped to exactly one centre.
- **SheetColumn** — catalog of valid sheet column names (admin-managed).
- **InvoiceUpload**, **GeneratedInvoice** (+ `GeneratedInvoiceCenter`, `GeneratedInvoiceLineItem`; unique `quickbooks_invoice_id`, `sent_at`, `source` platform|quickbooks). Money fields: `total_amount` = **GST-inclusive, equals QBO TotalAmt** (`subtotal` + `gst_amount`, GST = 10% of subtotal, taken from QBO's response when it differs); `invoice_date`/`period_month` = billing date (last day of previous month, the QBO TxnDate) — analytics groups by this, never by `created_at`; `customer_name` snapshot. Line-item `amount`s are pre-GST. **Generated invoices are never deleted** (delete endpoint/UI removed); **Invoice** (manual invoices), **InvoiceEmailActivity** (webhook-fed), **ServiceCode** (legacy, no effect on pricing), **CustomerType**.

## 4. Behaviour rules worth remembering

(Full list: [APPLICATION_GUIDE.md §14](APPLICATION_GUIDE.md).)
- Ungrouped centres of a customer share **one** invoice per run; one-centre groupings give separate invoices.
- Zero quantity or zero rate ⇒ no line; all-zero customer ⇒ no invoice.
- Sheet column names must match the catalog exactly; wrong tab name silently falls back to first tab.
- Input quantities are re-entered each run (never remembered).
- Drive attachment check needs **both** customer mail-attachment on **and** centre file name set. Recent commit added retry logic for attachments and round-off logic for invoices.
- Edits never push back to QBO; generated invoices can't be deleted from the app.
- Tax code on lines from `QBO_LINE_TAX_CODE` (`NON` sandbox; `BAS Excluded` for Australian QBO).

## 5. Analytics

- Backend [analytics.py](backend/app/api/v1/endpoints/analytics.py): `/analytics/summary|trend|by-customer|by-product|by-category|customers/{id}|products/detail`. Counts only `source='platform'` rows with a `period_month`; revenue = `total_amount` (incl. GST); product revenue = line items (pre-GST, so it sums to subtotal). Month defaults to the latest with data; invalid month → 422. Any logged-in user (admin or supervisor).
- Frontend [analytics/page.tsx](frontend/app/(main)/analytics/page.tsx) with **Recharts** (added dependency); drilldown is component state (overview → customer/product), not URL. Sidebar item "Analytics".
- Customer detail page (`customers/[id]`) embeds [CustomerRevenuePanel.tsx](frontend/app/components/CustomerRevenuePanel.tsx): monthly revenue **excl. GST** (bar, click a month) + products/services donut & table for the month, from `/analytics/customers/{id}`. Shared chart helpers in `frontend/lib/analyticsFormat.ts`. Analytics page fonts were enlarged (tables/labels text-sm, chart ticks 13px).
- Webhook-only invoices (`source='quickbooks'`) are excluded and have no line items. Historical import from QBO is a planned separate script (not built).
- Tests: [test_analytics.py](backend/tests/test_analytics.py).

- **Start month:** `settings.ANALYTICS_START_MONTH` (env, default `2026-09`) hides invoices billed earlier from Analytics, Report and the customer revenue panel — services were renamed and older invoices carry the old names. Data is kept in the DB; Dashboard and Import history are not filtered. Any new revenue query must apply it.

## 6. Report (xlsx export)

- Backend [reports.py](backend/app/api/v1/endpoints/reports.py): `GET /reports/options` (customers with invoices; services narrowed by `customer_id`; months), `/reports/preview` (JSON, first 500 lines + totals over all matches), `/reports/charts` (revenue+qty by month/customer/service over ALL matching lines, excl. GST), `/reports/download` (openpyxl xlsx: sheet "Line items" = one row per invoice line, excl. GST; sheet "Invoices" = whole-invoice subtotal/GST/total). Filters: repeated `customer_id`, repeated `service` (product_name), `month_from`/`month_to` (YYYY-MM billing months); empty = all. Only `source='platform'` invoices. Text cells starting `= + - @` are prefixed with `'` (formula-injection guard). Any logged-in user.
- Frontend [report/page.tsx](frontend/app/(main)/report/page.tsx): 3 steps (customers → services, narrowed by customers → month range), live preview + 3 Recharts graphs (by month, service donut, customer bar) fed by `/reports/charts`, download via `apiDownload` (auth header + blob). Sidebar item "Report". Preview column order: Customer, Month, Invoice, Service, Qty, Rate, Amount (the xlsx uses the same order in "Line items", then Centre group and Description; "Invoices" sheet also starts Customer, Month). "Download chart" exports all 3 graphs as an A4 PDF via `frontend/lib/chartExport.ts` + `lib/pdf.ts` (SVG → canvas → one JPEG per page, no dependency, text not selectable; cards are tagged `data-chart-title`; HTML legends are redrawn from `data-chart-legend`).
- Tests: [test_reports.py](backend/tests/test_reports.py).

## 7. Config & running locally

Env in `backend/.env` (template: [backend/.env.example](backend/.env.example)): `DATABASE_URL`, `JWT_SECRET` (≥32 chars), `ALLOWED_ORIGINS`, `QBO_ENVIRONMENT`, `QBO_CLIENT_ID/SECRET`, `QBO_REDIRECT_URI`, `QBO_REALM_ID`, `QBO_INVOICE_TEMPLATE_ID`, `QBO_LINE_TAX_CODE`, `TOKEN_FILE_PATH` (default repo-root `tokens.json`), `FRONTEND_URL`, `INTUIT_WEBHOOK_VERIFIER_TOKEN`, `GOOGLE_SERVICE_ACCOUNT_KEY_PATH` (service-account JSON, gitignored). Never commit secrets, `tokens.json`, `.dump` files.

```
cd backend && conda activate myenv && pip install -r requirements.txt && alembic upgrade head
uvicorn app.main:app --reload --port 8000     # backend
cd frontend && npm run dev                     # frontend :3000
cd backend && pytest                           # tests
```
DB dump: `pg_dump -h localhost -U postgres -d vengage -F c -f prod_vengage_$(date +%Y%m%d_%H%M%S).dump`.
Local docker containers (mysql/rabbit/redis/rasa etc.) in the dev machine belong to other projects, not this app.

## 8. Open items / known data gaps

(From [run_command.md](run_command.md) notes — verify before relying on them.) Missing QBO customers/centres for some Vengage centres (e.g. VNG-IMG-17-G, 41-g, 61-A..C, 63-A..F, 64); Strategic Care centres VNG-IMG-A/H unmapped; internal e-referral column absent from raw sheet.

## Change log

Newest first. One line per change: date — what/why — files.

- 2026-12-04 — Report xlsx column order now matches the preview (Customer, Month, Invoice #, Service, Qty, Rate, Amount). Not committed. — files: endpoints/reports.py, tests/test_reports.py

- 2026-12-04 — Analytics/Report/customer revenue start at billing month 2026-09 (`ANALYTICS_START_MONTH`) so only renamed service names show. Not committed. — files: core/config.py, endpoints/analytics.py, endpoints/reports.py, .env.example, tests/test_analytics.py

- 2026-12-04 — Report chart download is now an A4 PDF instead of PNG. Not browser-tested. Not committed. — files: lib/chartExport.ts, lib/pdf.ts, report/page.tsx

- 2026-12-04 — Report: reordered preview columns (Customer first); added "Download charts (.png)"; replaced the donut's built-in legend with an HTML one (it clipped the donut). Not browser-tested. Not committed. — files: report/page.tsx, lib/chartExport.ts

- 2026-11-26 — Report filters UI cleanup: count shown as a badge ("All customers" / "N selected"), underlined links replaced by "Select all"/"Clear" buttons + "None ticked = all" hint; ticked items sort to the top. Not committed. — files: report/page.tsx

- 2026-11-24 — Report page: added graphs (month bar, service donut, customer bar) + `/reports/charts` endpoint & test. Not committed. — files: endpoints/reports.py, tests/test_reports.py, report/page.tsx, lib/api.ts

- 2026-11-24 — **Report page** (sidebar "Report"): customer → services → month-range filters, preview, Excel download; new reports endpoints + tests. Not committed. — files: endpoints/reports.py, router.py, tests/test_reports.py, frontend report page, Sidebar, lib/api.ts

- 2026-11-24 — Customer page revenue graphs (excl. GST + products/services) via new CustomerRevenuePanel; larger fonts on Analytics page; added lib/analyticsFormat.ts. Not committed. — files: frontend/app/components/CustomerRevenuePanel.tsx, customers/[id]/page.tsx, analytics/page.tsx, lib/analyticsFormat.ts

- 2026-11-18 — **Analytics feature + invoice storage.** Migration 0023 adds subtotal/gst_amount/invoice_date/period_month/customer_name to `generated_invoices`; `total_amount` is now GST-inclusive (backfilled). Generation stores them (and prefers QBO's TotalAmt). Removed `DELETE /generated-invoices/{id}` and both delete buttons in import/page.tsx. New analytics API + `/analytics` page (Recharts) + sidebar item; docs updated. Pre-existing: 11 failing tests (test_customers, test_service_codes, 2 in test_invoice_generation) fail identically without these changes. Not committed (user: don't commit unless asked). — files: models/generated_invoice.py, services/invoice_generation.py, endpoints/analytics.py, endpoints/invoice_uploads.py, migrations/0023, frontend analytics page, Sidebar, lib/api.ts, import/page.tsx

- 2026-11-18 — Created this file (initial project knowledge snapshot from code review). Pre-existing uncommitted work at that time: config.py tweak, new scripts (create_product_and_service, export_customer_service_matrix, migrate_slab_customers, reset_qbo_from_local, set_center_drive_filenames), APPLICATION_GUIDE.md edits.
