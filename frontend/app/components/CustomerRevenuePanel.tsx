"use client";

import { useEffect, useState } from "react";
import {
  Bar, BarChart, CartesianGrid, Cell, Legend, Pie, PieChart, ResponsiveContainer, Tooltip, XAxis, YAxis,
} from "recharts";
import { apiGet, type AnalyticsCustomerDetail, type AnalyticsRow } from "@/lib/api";
import { CHART_COLORS, money, money2, monthLabel } from "@/lib/analyticsFormat";

function topN(rows: AnalyticsRow[], n: number): AnalyticsRow[] {
  if (rows.length <= n) return rows;
  const rest = rows.slice(n).reduce((a, r) => a + r.revenue, 0);
  return [...rows.slice(0, n), { key: "__other", id: null, name: "Other", revenue: Math.round(rest * 100) / 100, quantity: null, invoices: null }];
}

/** Revenue graphs for one customer, excluding GST: monthly trend + products/services split. */
export default function CustomerRevenuePanel({ customerId }: { customerId: number }) {
  const [month, setMonth] = useState<string>("");
  const [data, setData] = useState<AnalyticsCustomerDetail | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    apiGet<AnalyticsCustomerDetail>(`/analytics/customers/${customerId}${month ? `?month=${month}` : ""}`)
      .then((d) => {
        if (cancelled) return;
        setData(d);
        setError(null);
        // Default to the customer's own latest billed month.
        if (!month && d.trend.length) setMonth(d.trend[d.trend.length - 1].month);
      })
      .catch((e) => !cancelled && setError(e instanceof Error ? e.message : "Failed to load revenue"));
    return () => { cancelled = true; };
  }, [customerId, month]);

  const shell = (children: React.ReactNode) => (
    <div className="rounded-xl border border-gray-200 p-5" style={{ background: "var(--surface-2)" }}>{children}</div>
  );

  if (error) return shell(<p className="text-sm text-red-600">{error}</p>);
  if (!data) return shell(<p className="text-sm text-gray-400">Loading revenue…</p>);
  if (!data.trend.length) {
    return shell(
      <>
        <p className="text-xs font-bold uppercase tracking-widest text-gray-400 mb-2">Revenue (excl. GST)</p>
        <p className="text-sm text-gray-400">No invoices generated for this customer yet.</p>
      </>,
    );
  }

  const products = topN(data.products, 8);
  const monthSubtotal = data.trend.find((t) => t.month === month)?.subtotal ?? 0;

  return shell(
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <p className="text-xs font-bold uppercase tracking-widest text-gray-400">Revenue (excl. GST)</p>
        <select
          value={month} onChange={(e) => setMonth(e.target.value)}
          className="rounded-lg border px-3 py-1.5 text-sm"
          style={{ background: "var(--surface-2)", borderColor: "var(--border)", color: "var(--text-1)" }}
        >
          {[...data.trend].reverse().map((t) => <option key={t.month} value={t.month}>{monthLabel(t.month)}</option>)}
        </select>
      </div>

      <div>
        <p className="text-sm font-semibold text-gray-700 mb-1">Monthly revenue — click a bar to see that month&apos;s services</p>
        <ResponsiveContainer width="100%" height={240}>
          <BarChart
            data={data.trend} margin={{ top: 8, right: 12, left: 8, bottom: 0 }} style={{ cursor: "pointer" }}
            onClick={(s) => { if (s?.activeLabel != null) setMonth(String(s.activeLabel)); }}
          >
            <CartesianGrid strokeDasharray="3 3" stroke="var(--border)" />
            <XAxis dataKey="month" tickFormatter={monthLabel} tick={{ fontSize: 13 }} />
            <YAxis tickFormatter={(v) => money(Number(v))} tick={{ fontSize: 13 }} width={80} />
            <Tooltip formatter={(v) => money2(Number(v))} labelFormatter={(l) => monthLabel(String(l))} />
            <Bar dataKey="subtotal" name="Revenue excl. GST" radius={[4, 4, 0, 0]}>
              {data.trend.map((t) => <Cell key={t.month} fill={t.month === month ? "#4f46e5" : "#a5b4fc"} />)}
            </Bar>
          </BarChart>
        </ResponsiveContainer>
      </div>

      <div>
        <p className="text-sm font-semibold text-gray-700 mb-1">
          Products &amp; services · {monthLabel(month)} — {money2(monthSubtotal)} excl. GST
        </p>
        {products.length === 0 ? (
          <p className="text-sm text-gray-400 py-6 text-center">No line items for this month.</p>
        ) : (
          <div className="grid md:grid-cols-2 gap-4 items-center">
            <ResponsiveContainer width="100%" height={280}>
              <PieChart>
                <Pie data={products} dataKey="revenue" nameKey="name" innerRadius={55} outerRadius={100} paddingAngle={1}>
                  {products.map((_, i) => <Cell key={i} fill={CHART_COLORS[i % CHART_COLORS.length]} />)}
                </Pie>
                <Tooltip formatter={(v) => money2(Number(v))} />
                <Legend wrapperStyle={{ fontSize: 13 }} />
              </PieChart>
            </ResponsiveContainer>
            <div className="max-h-72 overflow-auto rounded-lg border" style={{ borderColor: "var(--border)" }}>
              <table className="w-full text-sm">
                <thead>
                  <tr className="text-left uppercase tracking-wide text-xs text-gray-400">
                    <th className="px-3 py-2">Product / service</th>
                    <th className="px-3 py-2 text-right">Qty</th>
                    <th className="px-3 py-2 text-right">Revenue</th>
                  </tr>
                </thead>
                <tbody>
                  {data.products.map((p) => (
                    <tr key={p.key} className="border-t" style={{ borderColor: "var(--border)" }}>
                      <td className="px-3 py-1.5 text-gray-800">{p.name}</td>
                      <td className="px-3 py-1.5 text-right">{p.quantity?.toLocaleString("en-AU")}</td>
                      <td className="px-3 py-1.5 text-right font-medium">{money2(p.revenue)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        )}
      </div>
    </div>,
  );
}
