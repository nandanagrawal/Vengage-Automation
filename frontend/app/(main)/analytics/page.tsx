"use client";

import { useEffect, useState } from "react";
import {
  Bar, BarChart, CartesianGrid, Cell, Legend, Line, LineChart, Pie, PieChart,
  ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis,
} from "recharts";
import {
  apiGet,
  type AnalyticsCustomerDetail, type AnalyticsMonthPoint, type AnalyticsProductDetail,
  type AnalyticsRow, type AnalyticsSummary,
} from "@/lib/api";
import { CHART_COLORS as COLORS, money, money2, monthLabel } from "@/lib/analyticsFormat";

type View = { type: "overview" } | { type: "customer"; id: number; name: string } | { type: "product"; name: string };

/** Keep the top N rows and fold the rest into "Other". */
function topN(rows: AnalyticsRow[], n: number): AnalyticsRow[] {
  if (rows.length <= n) return rows;
  const rest = rows.slice(n).reduce((a, r) => a + r.revenue, 0);
  return [...rows.slice(0, n), { key: "__other", id: null, name: "Other", revenue: Math.round(rest * 100) / 100, quantity: null, invoices: null }];
}

function downloadCsv(filename: string, header: string[], lines: (string | number)[][]) {
  const esc = (v: string | number) => `"${String(v).replace(/"/g, '""')}"`;
  const csv = [header, ...lines].map((r) => r.map(esc).join(",")).join("\n");
  const url = URL.createObjectURL(new Blob([csv], { type: "text/csv" }));
  const a = document.createElement("a");
  a.href = url; a.download = filename; a.click();
  URL.revokeObjectURL(url);
}

function Card({ title, action, children }: { title: string; action?: React.ReactNode; children: React.ReactNode }) {
  return (
    <div className="rounded-2xl border p-5" style={{ background: "var(--surface-2)", borderColor: "var(--border)" }}>
      <div className="flex items-center justify-between mb-3">
        <h3 className="text-base font-semibold" style={{ color: "var(--text-1)" }}>{title}</h3>
        {action}
      </div>
      {children}
    </div>
  );
}

function Kpi({ label, value, sub, tone }: { label: string; value: string; sub?: string; tone?: "up" | "down" }) {
  return (
    <div className="rounded-2xl border px-5 py-4" style={{ background: "var(--surface-2)", borderColor: "var(--border)" }}>
      <p className="text-xs uppercase tracking-wide" style={{ color: "var(--text-4)" }}>{label}</p>
      <p className="text-3xl font-bold mt-1 truncate" style={{ color: "var(--text-1)" }}>{value}</p>
      {sub && <p className="text-sm mt-0.5 truncate" style={{ color: tone === "up" ? "#059669" : tone === "down" ? "#dc2626" : "var(--text-3)" }}>{sub}</p>}
    </div>
  );
}

function CsvButton({ onClick }: { onClick: () => void }) {
  return <button type="button" onClick={onClick} className="text-sm underline underline-offset-2" style={{ color: "var(--primary)" }}>Export CSV</button>;
}

function Empty({ text = "No data for this period." }: { text?: string }) {
  return <p className="text-base py-10 text-center" style={{ color: "var(--text-4)" }}>{text}</p>;
}

function TrendChart({ data, selected, onMonth }: { data: AnalyticsMonthPoint[]; selected?: string; onMonth?: (m: string) => void }) {
  if (!data.length) return <Empty />;
  return (
    <ResponsiveContainer width="100%" height={260}>
      <LineChart
        data={data} margin={{ top: 8, right: 16, left: 8, bottom: 0 }}
        style={onMonth ? { cursor: "pointer" } : undefined}
        onClick={(s) => { if (onMonth && s?.activeLabel != null) onMonth(String(s.activeLabel)); }}
      >
        {selected && data.some((d) => d.month === selected) && (
          <ReferenceLine x={selected} stroke="#4f46e5" strokeOpacity={0.35} strokeWidth={14} />
        )}
        <CartesianGrid strokeDasharray="3 3" stroke="var(--border)" />
        <XAxis dataKey="month" tickFormatter={monthLabel} tick={{ fontSize: 13 }} />
        <YAxis tickFormatter={(v) => money(Number(v))} tick={{ fontSize: 13 }} width={80} />
        <Tooltip formatter={(v) => money2(Number(v))} labelFormatter={(l) => monthLabel(String(l))} />
        <Legend />
        <Line type="monotone" dataKey="revenue" name="Revenue (incl. GST)" stroke="#4f46e5" strokeWidth={2} dot activeDot={{ r: 7 }} />
        <Line type="monotone" dataKey="subtotal" name="Excl. GST" stroke="#10b981" strokeWidth={2} strokeDasharray="4 3" dot={false} />
      </LineChart>
    </ResponsiveContainer>
  );
}

function RankList({ title, rows, total, color, onPick }: { title: string; rows: AnalyticsRow[]; total: number; color: string; onPick: (r: AnalyticsRow) => void }) {
  const max = Math.max(...rows.map((r) => r.revenue), 1);
  return (
    <Card title={title}>
      {rows.length === 0 ? <Empty /> : (
        <ol className="space-y-2.5">
          {rows.map((r, i) => (
            <li key={r.key} className="cursor-pointer" onClick={() => onPick(r)}>
              <div className="flex items-baseline justify-between gap-3 text-sm">
                <span className="truncate font-medium" style={{ color: "var(--text-1)" }}>{i + 1}. {r.name}</span>
                <span className="shrink-0" style={{ color: "var(--text-2)" }}>
                  {money2(r.revenue)} <span style={{ color: "var(--text-4)" }}>· {total ? ((r.revenue / total) * 100).toFixed(1) : "0.0"}%</span>
                </span>
              </div>
              <div className="mt-1 h-1.5 rounded-full" style={{ background: "var(--border)" }}>
                <div className="h-1.5 rounded-full" style={{ width: `${Math.max((r.revenue / max) * 100, 2)}%`, background: color }} />
              </div>
            </li>
          ))}
        </ol>
      )}
    </Card>
  );
}

function RowsBar({ rows, onPick }: { rows: AnalyticsRow[]; onPick?: (r: AnalyticsRow) => void }) {
  if (!rows.length) return <Empty />;
  const data = topN(rows, 10);
  return (
    <ResponsiveContainer width="100%" height={Math.max(220, data.length * 34)}>
      <BarChart data={data} layout="vertical" margin={{ top: 4, right: 16, left: 8, bottom: 0 }}>
        <CartesianGrid strokeDasharray="3 3" stroke="var(--border)" horizontal={false} />
        <XAxis type="number" tickFormatter={(v) => money(Number(v))} tick={{ fontSize: 13 }} />
        <YAxis type="category" dataKey="name" width={180} tick={{ fontSize: 13 }} />
        <Tooltip formatter={(v) => money2(Number(v))} />
        <Bar
          dataKey="revenue" name="Revenue" fill="#4f46e5" radius={[0, 4, 4, 0]}
          cursor={onPick ? "pointer" : undefined}
          onClick={(_, i) => { const r = data[i]; if (onPick && r && r.key !== "__other") onPick(r); }}
        />
      </BarChart>
    </ResponsiveContainer>
  );
}

function RowsDonut({ rows, onPick }: { rows: AnalyticsRow[]; onPick?: (r: AnalyticsRow) => void }) {
  if (!rows.length) return <Empty />;
  const data = topN(rows, 8);
  return (
    <ResponsiveContainer width="100%" height={300}>
      <PieChart>
        <Pie
          data={data} dataKey="revenue" nameKey="name" innerRadius={60} outerRadius={105} paddingAngle={1}
          cursor={onPick ? "pointer" : undefined}
          onClick={(_, i) => { const r = data[i]; if (onPick && r && r.key !== "__other") onPick(r); }}
        >
          {data.map((_, i) => <Cell key={i} fill={COLORS[i % COLORS.length]} />)}
        </Pie>
        <Tooltip formatter={(v) => money2(Number(v))} />
        <Legend wrapperStyle={{ fontSize: 13 }} />
      </PieChart>
    </ResponsiveContainer>
  );
}

function RowsTable({ rows, showQty, onPick }: { rows: AnalyticsRow[]; showQty?: boolean; onPick?: (r: AnalyticsRow) => void }) {
  if (!rows.length) return null;
  return (
    <div className="mt-3 max-h-64 overflow-auto rounded-xl border" style={{ borderColor: "var(--border)" }}>
      <table className="w-full text-sm">
        <thead>
          <tr style={{ color: "var(--text-4)" }} className="text-left uppercase tracking-wide text-xs">
            <th className="px-3 py-2">Name</th>
            {showQty && <th className="px-3 py-2 text-right">Qty</th>}
            <th className="px-3 py-2 text-right">Revenue</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((r) => (
            <tr key={r.key} className="border-t" style={{ borderColor: "var(--border)", cursor: onPick ? "pointer" : undefined }} onClick={() => onPick?.(r)}>
              <td className="px-3 py-1.5" style={{ color: "var(--text-1)" }}>{r.name}</td>
              {showQty && <td className="px-3 py-1.5 text-right">{r.quantity?.toLocaleString("en-AU")}</td>}
              <td className="px-3 py-1.5 text-right font-medium">{money2(r.revenue)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export default function AnalyticsPage() {
  const [view, setView] = useState<View>({ type: "overview" });
  const [month, setMonth] = useState<string>("");
  const [summary, setSummary] = useState<AnalyticsSummary | null>(null);
  const [trend, setTrend] = useState<AnalyticsMonthPoint[]>([]);
  const [customers, setCustomers] = useState<AnalyticsRow[]>([]);
  const [products, setProducts] = useState<AnalyticsRow[]>([]);
  const [categories, setCategories] = useState<AnalyticsRow[]>([]);
  const [custDetail, setCustDetail] = useState<AnalyticsCustomerDetail | null>(null);
  const [prodDetail, setProdDetail] = useState<AnalyticsProductDetail | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  // Overview data — reloads when the month changes.
  useEffect(() => {
    let cancelled = false;
    const q = month ? `?month=${month}` : "";
    Promise.all([
      apiGet<AnalyticsSummary>(`/analytics/summary${q}`),
      apiGet<AnalyticsMonthPoint[]>("/analytics/trend?months=12"),
      apiGet<AnalyticsRow[]>(`/analytics/by-customer${q}`),
      apiGet<AnalyticsRow[]>(`/analytics/by-product${q}`),
      apiGet<AnalyticsRow[]>(`/analytics/by-category${q}`),
    ])
      .then(([s, t, c, p, k]) => {
        if (cancelled) return;
        setSummary(s); setTrend(t); setCustomers(c); setProducts(p); setCategories(k);
        if (!month && s.month) setMonth(s.month);
        setError(null);
      })
      .catch((e) => !cancelled && setError(e instanceof Error ? e.message : "Failed to load analytics"))
      .finally(() => !cancelled && setLoading(false));
    return () => { cancelled = true; };
  }, [month]);

  // Drilldown data.
  useEffect(() => {
    if (!month) return;
    if (view.type === "customer") {
      apiGet<AnalyticsCustomerDetail>(`/analytics/customers/${view.id}?month=${month}`).then(setCustDetail).catch((e) => setError(String(e)));
    } else if (view.type === "product") {
      apiGet<AnalyticsProductDetail>(`/analytics/products/detail?name=${encodeURIComponent(view.name)}&month=${month}`).then(setProdDetail).catch((e) => setError(String(e)));
    }
  }, [view, month]);

  const cur = summary?.current;

  const pickCustomer = (r: AnalyticsRow) => {
    if (r.id == null) return;
    setCustDetail(null);
    setView({ type: "customer", id: r.id, name: r.name });
  };
  const pickProduct = (r: AnalyticsRow) => {
    setProdDetail(null);
    setView({ type: "product", name: r.name });
  };

  const crumbs = (
    <div className="flex items-center gap-2 text-base">
      <button type="button" onClick={() => setView({ type: "overview" })} className={view.type === "overview" ? "font-semibold" : "underline"} style={{ color: "var(--text-1)" }}>Overview</button>
      {view.type !== "overview" && <><span style={{ color: "var(--text-4)" }}>/</span><span className="font-semibold" style={{ color: "var(--text-1)" }}>{view.name}</span></>}
    </div>
  );

  return (
    <div className="space-y-5 p-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-2xl font-bold" style={{ color: "var(--text-1)" }}>Analytics</h1>
          <p className="text-sm mt-0.5" style={{ color: "var(--text-3)" }}>
            Revenue from invoices generated in this app, by billing month. Totals include GST and match QuickBooks.
          </p>
        </div>
        <select
          value={month} onChange={(e) => setMonth(e.target.value)} disabled={!summary?.available_months.length}
          className="rounded-lg border px-3 py-1.5 text-base" style={{ background: "var(--surface-2)", borderColor: "var(--border)", color: "var(--text-1)" }}
        >
          {summary?.available_months.map((m) => <option key={m} value={m}>{monthLabel(m)}</option>)}
        </select>
      </div>

      {crumbs}
      {error && <p className="text-sm text-red-600">{error}</p>}
      {loading && !summary && <Empty text="Loading…" />}
      {summary && !summary.month && <Empty text="No invoices generated yet — analytics will appear after the first import." />}

      {summary?.month && view.type === "overview" && cur && (
        <>
          <div className="grid grid-cols-2 lg:grid-cols-5 gap-3">
            <Kpi label={`Revenue · ${monthLabel(summary.month)}`} value={money2(cur.revenue)}
              sub={summary.change_pct == null ? "No prior month" : `${summary.change_pct >= 0 ? "▲" : "▼"} ${Math.abs(summary.change_pct)}% vs last month`}
              tone={summary.change_pct == null ? undefined : summary.change_pct >= 0 ? "up" : "down"} />
            <Kpi label="Excl. GST" value={money2(cur.subtotal)} sub={`GST ${money2(cur.gst)}`} />
            <Kpi label="Invoices" value={String(cur.invoices)} sub={`${summary.customers_billed} customers billed`} />
            <Kpi label="Average invoice" value={money2(summary.avg_invoice)} />
            <Kpi label="Top customer" value={summary.top_customer?.name ?? "—"} sub={summary.top_customer ? money2(summary.top_customer.revenue) : undefined} />
          </div>

          <Card title="Revenue trend (last 12 months) — click a month to see its customers"><TrendChart data={trend} selected={month} onMonth={setMonth} /></Card>

          <div className="grid lg:grid-cols-2 gap-5">
            <RankList title={`Top 5 paying customers · ${monthLabel(summary.month)}`} rows={customers.slice(0, 5)}
              total={cur.revenue} color="#10b981" onPick={pickCustomer} />
            {customers.length > 5 ? (
              <RankList title={`Bottom 5 paying customers · ${monthLabel(summary.month)}`}
                rows={customers.slice(-5).reverse()} total={cur.revenue} color="#f59e0b" onPick={pickCustomer} />
            ) : (
              <Card title="Bottom paying customers"><Empty text="Bottom 5 appears once more than 5 customers are billed in the month." /></Card>
            )}
          </div>

          <div className="grid lg:grid-cols-2 gap-5">
            <Card title={`Revenue by customer · ${monthLabel(month)} — click a customer for its services`}
              action={<CsvButton onClick={() => downloadCsv(`revenue-by-customer-${month}.csv`, ["Customer", "Invoices", "Revenue (incl. GST)"], customers.map((r) => [r.name, r.invoices ?? 0, r.revenue]))} />}>
              <RowsBar rows={customers} onPick={pickCustomer} />
              <RowsTable rows={customers} onPick={pickCustomer} />
            </Card>
            <Card title="Revenue by product / service (excl. GST) — click to drill down"
              action={<CsvButton onClick={() => downloadCsv(`revenue-by-product-${month}.csv`, ["Product", "Quantity", "Revenue (excl. GST)"], products.map((r) => [r.name, r.quantity ?? 0, r.revenue]))} />}>
              <RowsDonut rows={products} onPick={pickProduct} />
              <RowsTable rows={products} showQty onPick={pickProduct} />
            </Card>
          </div>

          <Card title="Direct vs Partner customers"><RowsDonut rows={categories} /></Card>
        </>
      )}

      {view.type === "customer" && (
        custDetail ? (
          <>
            <Card title={`${custDetail.name} — monthly revenue (click a month to see its products)`}><TrendChart data={custDetail.trend} selected={month} onMonth={setMonth} /></Card>
            <div className="grid lg:grid-cols-2 gap-5">
              <Card title={`Products · ${monthLabel(custDetail.month ?? month)} (excl. GST) — click to drill down`}>
                <RowsDonut rows={custDetail.products} onPick={pickProduct} />
                <RowsTable rows={custDetail.products} showQty onPick={pickProduct} />
              </Card>
              <Card title="By centre group (incl. GST)">
                <RowsBar rows={custDetail.centers} />
                <RowsTable rows={custDetail.centers} />
              </Card>
            </div>
          </>
        ) : <Empty text="Loading…" />
      )}

      {view.type === "product" && (
        prodDetail ? (
          <div className="grid lg:grid-cols-2 gap-5">
            <Card title={`${prodDetail.name} — monthly revenue (excl. GST)`}>
              {prodDetail.trend.length ? (
                <ResponsiveContainer width="100%" height={260}>
                  <BarChart data={prodDetail.trend}>
                    <CartesianGrid strokeDasharray="3 3" stroke="var(--border)" />
                    <XAxis dataKey="key" tickFormatter={monthLabel} tick={{ fontSize: 13 }} />
                    <YAxis tickFormatter={(v) => money(Number(v))} tick={{ fontSize: 13 }} width={80} />
                    <Tooltip formatter={(v) => money2(Number(v))} labelFormatter={(l) => monthLabel(String(l))} />
                    <Bar dataKey="revenue" name="Revenue" fill="#4f46e5" radius={[4, 4, 0, 0]} />
                  </BarChart>
                </ResponsiveContainer>
              ) : <Empty />}
            </Card>
            <Card title={`Customers buying it · ${monthLabel(month)} — click to drill down`}>
              <RowsBar rows={prodDetail.customers} onPick={pickCustomer} />
              <RowsTable rows={prodDetail.customers} showQty onPick={pickCustomer} />
            </Card>
          </div>
        ) : <Empty text="Loading…" />
      )}
    </div>
  );
}
