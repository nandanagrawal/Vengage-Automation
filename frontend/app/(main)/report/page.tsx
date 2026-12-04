"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import {
  Bar, BarChart, CartesianGrid, Cell, Pie, PieChart, ResponsiveContainer, Tooltip, XAxis, YAxis,
} from "recharts";
import { apiDownload, apiGet, type ReportChartPoint, type ReportCharts, type ReportOptions, type ReportPreview } from "@/lib/api";
import { CHART_COLORS, money, money2, monthLabel } from "@/lib/analyticsFormat";
import { downloadChartsPdf, type ExportChart } from "@/lib/chartExport";

const box = { background: "var(--surface-2)", borderColor: "var(--border)" } as const;

function MultiPick<T extends string | number>({
  title, step, items, selected, onChange, emptyText,
}: {
  title: string; step: number; items: { value: T; label: string }[]; selected: T[];
  onChange: (v: T[]) => void; emptyText: string;
}) {
  const [q, setQ] = useState("");
  const shown = items
    .filter((i) => i.label.toLowerCase().includes(q.toLowerCase()))
    .sort((a, b) => Number(selected.includes(b.value)) - Number(selected.includes(a.value)));
  const toggle = (v: T) => onChange(selected.includes(v) ? selected.filter((x) => x !== v) : [...selected, v]);
  return (
    <div className="rounded-2xl border p-5 flex flex-col" style={box}>
      <div className="flex items-center justify-between mb-2">
        <h3 className="text-base font-semibold" style={{ color: "var(--text-1)" }}>{step}. {title}</h3>
        <span
          className="text-xs font-medium rounded-full px-2.5 py-0.5 whitespace-nowrap"
          style={selected.length
            ? { background: "var(--primary)", color: "#fff" }
            : { background: "var(--border)", color: "var(--text-2)" }}
        >
          {selected.length ? `${selected.length} selected` : `All ${title.toLowerCase()}`}
        </span>
      </div>
      <input
        value={q} onChange={(e) => setQ(e.target.value)} placeholder={`Search ${title.toLowerCase()}…`}
        className="rounded-lg border px-3 py-1.5 text-sm mb-2" style={{ background: "var(--surface-2)", borderColor: "var(--border)", color: "var(--text-1)" }}
      />
      <div className="flex items-center gap-2 mb-2">
        <button
          type="button" disabled={shown.length === 0}
          onClick={() => onChange(Array.from(new Set([...selected, ...shown.map((i) => i.value)])))}
          className="rounded-md border px-2.5 py-1 text-xs font-medium disabled:opacity-40"
          style={{ borderColor: "var(--border)", color: "var(--text-2)" }}
        >
          {q ? "Select matching" : "Select all"}
        </button>
        <button
          type="button" disabled={selected.length === 0} onClick={() => onChange([])}
          className="rounded-md border px-2.5 py-1 text-xs font-medium disabled:opacity-40"
          style={{ borderColor: "var(--border)", color: "var(--text-2)" }}
        >
          Clear
        </button>
        <span className="ml-auto text-xs" style={{ color: "var(--text-4)" }}>None ticked = all</span>
      </div>
      <div className="max-h-64 overflow-auto rounded-lg border" style={{ borderColor: "var(--border)" }}>
        {shown.length === 0 ? (
          <p className="text-sm p-3" style={{ color: "var(--text-4)" }}>{emptyText}</p>
        ) : shown.map((i) => (
          <label key={String(i.value)} className="flex items-center gap-2 px-3 py-1.5 text-sm cursor-pointer hover:bg-black/5" style={{ color: "var(--text-1)" }}>
            <input type="checkbox" checked={selected.includes(i.value)} onChange={() => toggle(i.value)} />
            <span className="truncate">{i.label}</span>
          </label>
        ))}
      </div>
    </div>
  );
}

function topN(rows: ReportChartPoint[], n: number): ReportChartPoint[] {
  if (rows.length <= n) return rows;
  const rest = rows.slice(n);
  return [...rows.slice(0, n), {
    name: "Other", revenue: Math.round(rest.reduce((a, r) => a + r.revenue, 0) * 100) / 100,
    quantity: rest.reduce((a, r) => a + r.quantity, 0),
  }];
}

function ChartCard({ title, children, legend }: { title: string; children: React.ReactNode; legend?: ExportChart["legend"] }) {
  return (
    <div className="rounded-2xl border p-5" style={box}>
      <h3 className="text-base font-semibold mb-3" style={{ color: "var(--text-1)" }}>{title}</h3>
      <div data-chart-title={title} data-chart-legend={JSON.stringify(legend ?? [])}>{children}</div>
      {legend && (
        <ul className="mt-3 grid sm:grid-cols-2 gap-x-4 gap-y-1">
          {legend.map((l) => (
            <li key={l.label} className="flex items-center gap-2 text-sm" style={{ color: "var(--text-2)" }}>
              <span className="w-2.5 h-2.5 rounded-sm shrink-0" style={{ background: l.color }} />
              <span className="truncate" title={l.label}>{l.label}</span>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

function NoData() {
  return <p className="text-base py-10 text-center" style={{ color: "var(--text-4)" }}>No data for these filters.</p>;
}

function ReportGraphs({ charts }: { charts: ReportCharts }) {
  const customers = topN(charts.by_customer, 10);
  const services = topN(charts.by_service, 8);
  return (
    <div className="grid lg:grid-cols-2 gap-5">
      <ChartCard title="Revenue by month (excl. GST)">
        {charts.by_month.length === 0 ? <NoData /> : (
          <ResponsiveContainer width="100%" height={280}>
            <BarChart data={charts.by_month} margin={{ top: 8, right: 12, left: 8, bottom: 0 }}>
              <CartesianGrid strokeDasharray="3 3" stroke="var(--border)" />
              <XAxis dataKey="name" tickFormatter={monthLabel} tick={{ fontSize: 13 }} />
              <YAxis tickFormatter={(v) => money(Number(v))} tick={{ fontSize: 13 }} width={80} />
              <Tooltip formatter={(v) => money2(Number(v))} labelFormatter={(l) => monthLabel(String(l))} />
              <Bar dataKey="revenue" name="Revenue" fill="#4f46e5" radius={[4, 4, 0, 0]} />
            </BarChart>
          </ResponsiveContainer>
        )}
      </ChartCard>

      <ChartCard
        title="Revenue by service (excl. GST)"
        legend={services.map((r, i) => ({ label: r.name, color: CHART_COLORS[i % CHART_COLORS.length] }))}
      >
        {services.length === 0 ? <NoData /> : (
          <ResponsiveContainer width="100%" height={280}>
            <PieChart>
              <Pie data={services} dataKey="revenue" nameKey="name" innerRadius={60} outerRadius={105} paddingAngle={1}>
                {services.map((_, i) => <Cell key={i} fill={CHART_COLORS[i % CHART_COLORS.length]} />)}
              </Pie>
              <Tooltip formatter={(v) => money2(Number(v))} />
            </PieChart>
          </ResponsiveContainer>
        )}
      </ChartCard>

      <div className="lg:col-span-2">
        <ChartCard title="Revenue by customer (excl. GST)">
          {customers.length === 0 ? <NoData /> : (
            <ResponsiveContainer width="100%" height={Math.max(220, customers.length * 36)}>
              <BarChart data={customers} layout="vertical" margin={{ top: 4, right: 16, left: 8, bottom: 0 }}>
                <CartesianGrid strokeDasharray="3 3" stroke="var(--border)" horizontal={false} />
                <XAxis type="number" tickFormatter={(v) => money(Number(v))} tick={{ fontSize: 13 }} />
                <YAxis type="category" dataKey="name" width={200} tick={{ fontSize: 13 }} />
                <Tooltip formatter={(v) => money2(Number(v))} />
                <Bar dataKey="revenue" name="Revenue" fill="#10b981" radius={[0, 4, 4, 0]} />
              </BarChart>
            </ResponsiveContainer>
          )}
        </ChartCard>
      </div>
    </div>
  );
}

export default function ReportPage() {
  const [options, setOptions] = useState<ReportOptions | null>(null);
  const [customerIds, setCustomerIds] = useState<number[]>([]);
  const [services, setServices] = useState<string[]>([]);
  const [monthFrom, setMonthFrom] = useState("");
  const [monthTo, setMonthTo] = useState("");
  const [preview, setPreview] = useState<ReportPreview | null>(null);
  const [charts, setCharts] = useState<ReportCharts | null>(null);
  const [downloading, setDownloading] = useState(false);
  const [savingCharts, setSavingCharts] = useState(false);
  const graphsRef = useRef<HTMLDivElement>(null);
  const [error, setError] = useState<string | null>(null);

  // Customer choice narrows the service list.
  useEffect(() => {
    const qs = new URLSearchParams();
    customerIds.forEach((id) => qs.append("customer_id", String(id)));
    apiGet<ReportOptions>(`/reports/options?${qs}`)
      .then((o) => { setOptions(o); setError(null); })
      .catch((e) => setError(e instanceof Error ? e.message : "Failed to load filters"));
  }, [customerIds]);

  // Services chosen before a customer change that no longer apply are ignored.
  const activeServices = useMemo(
    () => services.filter((s) => options?.services.includes(s)),
    [services, options],
  );

  const query = useMemo(() => {
    const qs = new URLSearchParams();
    customerIds.forEach((id) => qs.append("customer_id", String(id)));
    activeServices.forEach((s) => qs.append("service", s));
    if (monthFrom) qs.set("month_from", monthFrom);
    if (monthTo) qs.set("month_to", monthTo);
    return qs.toString();
  }, [customerIds, activeServices, monthFrom, monthTo]);

  useEffect(() => {
    let cancelled = false;
    apiGet<ReportPreview>(`/reports/preview?${query}`)
      .then((p) => { if (!cancelled) { setPreview(p); setError(null); } })
      .catch((e) => !cancelled && setError(e instanceof Error ? e.message : "Failed to load preview"));
    return () => { cancelled = true; };
  }, [query]);

  useEffect(() => {
    let cancelled = false;
    apiGet<ReportCharts>(`/reports/charts?${query}`)
      .then((c) => { if (!cancelled) setCharts(c); })
      .catch((e) => !cancelled && setError(e instanceof Error ? e.message : "Failed to load charts"));
    return () => { cancelled = true; };
  }, [query]);

  const monthsAsc = useMemo(() => [...(options?.months ?? [])].reverse(), [options]);
  const rangeInvalid = !!monthFrom && !!monthTo && monthFrom > monthTo;

  const download = async () => {
    setDownloading(true);
    try {
      await apiDownload(`/reports/download?${query}`, "revenue-report.xlsx");
    } catch (e) {
      setError(e instanceof Error ? e.message : "Download failed");
    } finally {
      setDownloading(false);
    }
  };

  const downloadCharts = async () => {
    setSavingCharts(true);
    try {
      const nodes = Array.from(graphsRef.current?.querySelectorAll<HTMLElement>("[data-chart-title]") ?? []);
      const names = options?.customers.filter((c) => customerIds.includes(c.id)).map((c) => c.name) ?? [];
      const pick = (list: string[], all: string) =>
        list.length === 0 ? all : list.length <= 3 ? list.join(", ") : `${list.length} selected`;
      const subtitle = [
        pick(names, "All customers"),
        pick(activeServices, "All services"),
        `${monthFrom ? monthLabel(monthFrom) : "Earliest"} to ${monthTo ? monthLabel(monthTo) : "Latest"}`,
      ].join("  |  ");
      await downloadChartsPdf(
        nodes.map((el) => ({ el, title: el.dataset.chartTitle ?? "", legend: JSON.parse(el.dataset.chartLegend ?? "[]") })),
        subtitle,
        "revenue-charts.pdf",
      );
      setError(null);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Chart download failed");
    } finally {
      setSavingCharts(false);
    }
  };

  const monthSelect = (value: string, set: (v: string) => void, placeholder: string) => (
    <select
      value={value} onChange={(e) => set(e.target.value)}
      className="rounded-lg border px-3 py-2 text-base w-full" style={{ background: "var(--surface-2)", borderColor: "var(--border)", color: "var(--text-1)" }}
    >
      <option value="">{placeholder}</option>
      {monthsAsc.map((m) => <option key={m} value={m}>{monthLabel(m)}</option>)}
    </select>
  );

  return (
    <div className="space-y-5 p-6">
      <div>
        <h1 className="text-2xl font-bold" style={{ color: "var(--text-1)" }}>Report</h1>
        <p className="text-sm mt-0.5" style={{ color: "var(--text-3)" }}>
          Pick customers, then services, then months (leave a filter empty for all). Download one row per invoice line as Excel.
          Amounts are excl. GST; the Invoices sheet adds GST and totals.
        </p>
      </div>
      {error && <p className="text-sm text-red-600">{error}</p>}

      <div className="grid lg:grid-cols-3 gap-5">
        <MultiPick
          step={1} title="Customers" selected={customerIds} onChange={setCustomerIds}
          items={(options?.customers ?? []).map((c) => ({ value: c.id, label: c.name }))}
          emptyText="No billed customers yet."
        />
        <MultiPick
          step={2} title="Services" selected={activeServices} onChange={setServices}
          items={(options?.services ?? []).map((s) => ({ value: s, label: s }))}
          emptyText="No services for the selected customers."
        />
        <div className="rounded-2xl border p-5 space-y-3" style={box}>
          <h3 className="text-base font-semibold" style={{ color: "var(--text-1)" }}>3. Months</h3>
          <div>
            <p className="text-sm mb-1" style={{ color: "var(--text-3)" }}>From</p>
            {monthSelect(monthFrom, setMonthFrom, "Earliest")}
          </div>
          <div>
            <p className="text-sm mb-1" style={{ color: "var(--text-3)" }}>To</p>
            {monthSelect(monthTo, setMonthTo, "Latest")}
          </div>
          <p className="text-xs" style={{ color: "var(--text-4)" }}>Months are billing months (the month an invoice bills).</p>
          {rangeInvalid && <p className="text-sm text-red-600">“From” is after “To” — no rows will match.</p>}
          <button
            type="button" onClick={() => void downloadCharts()}
            disabled={savingCharts || !charts?.by_month.length}
            className="btn btn-primary w-full justify-center disabled:opacity-50"
          >
            {savingCharts ? "Preparing…" : "Download chart"}
          </button>
        </div>
      </div>

      <div ref={graphsRef}>{charts && <ReportGraphs charts={charts} />}</div>

      <div className="rounded-2xl border p-5" style={box}>
        <div className="flex flex-wrap items-center justify-between gap-3 mb-3">
          <div>
            <h3 className="text-base font-semibold" style={{ color: "var(--text-1)" }}>Preview</h3>
            <p className="text-sm" style={{ color: "var(--text-3)" }}>
              {preview ? `${preview.total_lines.toLocaleString("en-AU")} lines · ${money2(preview.total_amount)} excl. GST` : "Loading…"}
              {preview?.truncated && ` · showing the first ${preview.lines.length}; the download has all rows`}
            </p>
          </div>
          <button
            type="button" onClick={() => void download()} disabled={downloading || !preview?.total_lines}
            className="btn btn-primary disabled:opacity-50"
          >
            {downloading ? "Preparing…" : "Download Excel (.xlsx)"}
          </button>
        </div>
        {preview && preview.lines.length > 0 ? (
          <div className="max-h-[28rem] overflow-auto rounded-lg border" style={{ borderColor: "var(--border)" }}>
            <table className="w-full text-sm">
              <thead className="sticky top-0" style={{ background: "var(--surface-2)" }}>
                <tr className="text-left uppercase tracking-wide text-xs" style={{ color: "var(--text-4)" }}>
                  {["Customer", "Month", "Invoice #", "Service", "Qty", "Rate", "Amount"].map((h, i) => (
                    <th key={h} className={`px-3 py-2 ${i >= 4 ? "text-right" : ""}`}>{h}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {preview.lines.map((l, i) => (
                  <tr key={i} className="border-t" style={{ borderColor: "var(--border)" }}>
                    <td className="px-3 py-1.5">{l.customer}</td>
                    <td className="px-3 py-1.5 whitespace-nowrap">{monthLabel(l.month)}</td>
                    <td className="px-3 py-1.5 font-mono text-xs">{l.invoice_number ?? "—"}</td>
                    <td className="px-3 py-1.5">{l.service}</td>
                    <td className="px-3 py-1.5 text-right">{l.quantity.toLocaleString("en-AU")}</td>
                    <td className="px-3 py-1.5 text-right">{money2(l.rate)}</td>
                    <td className="px-3 py-1.5 text-right font-medium">{money2(l.amount)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : preview ? (
          <p className="text-base py-8 text-center" style={{ color: "var(--text-4)" }}>No invoice lines match these filters.</p>
        ) : null}
      </div>
    </div>
  );
}
