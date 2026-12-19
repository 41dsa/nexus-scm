import type { ReactNode } from "react";

export const UNKNOWN_TEXT = "待核验";

function isKnownNumber(value: number | string | null | undefined): value is number {
  if (value === null || value === undefined || value === "") return false;
  if (typeof value === "number") return Number.isFinite(value);
  const parsed = Number(value);
  return Number.isFinite(parsed);
}

export function formatNumber(value: number, maximumFractionDigits = 2): string {
  return new Intl.NumberFormat("zh-CN", { maximumFractionDigits }).format(value);
}

export function MetricValue({
  value,
  unit,
  currency,
  kind = "number",
  align = "right",
}: {
  value: number | string | null | undefined;
  unit?: string;
  currency?: string;
  kind?: "number" | "quantity" | "money";
  align?: "left" | "right";
}) {
  const known = isKnownNumber(value);
  const numeric = known ? Number(value) : NaN;
  if (!known) {
    return (
      <span className="ns-metric ns-num ns-metric-unknown" data-unknown="true" style={{ textAlign: align }}>
        {UNKNOWN_TEXT}
      </span>
    );
  }
  return (
    <span className="ns-metric ns-num" data-value={numeric} style={{ textAlign: align }}>
      {kind === "money"
        ? `${formatNumber(numeric)} ${currency ?? ""}`.trim()
        : kind === "quantity"
          ? `${formatNumber(numeric)} ${unit ?? ""}`.trim()
          : formatNumber(numeric)}
    </span>
  );
}

export function DateTimeText({
  value,
  timeZone = "Asia/Shanghai",
  fallback = UNKNOWN_TEXT,
}: {
  value: string | Date | null | undefined;
  timeZone?: string;
  fallback?: string;
}) {
  if (!value) return <span className="ns-num ns-metric-unknown">{fallback}</span>;
  const date = value instanceof Date ? value : new Date(value);
  if (Number.isNaN(date.getTime())) return <span className="ns-num ns-metric-unknown">{fallback}</span>;
  const formatted = new Intl.DateTimeFormat("zh-CN", {
    timeZone,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  })
    .format(date)
    .replace(/\//g, "-");
  return (
    <span className="ns-datetime">
      {formatted}（{timeZone}）
    </span>
  );
}

export function MetricCard({
  title,
  children,
  hint,
}: {
  title: string;
  children: ReactNode;
  hint?: string;
}) {
  return (
    <section className="ns-card ns-metric-card" aria-label={title}>
      <div className="ns-metric-label">{title}</div>
      <div className="ns-metric-value">{children}</div>
      {hint ? <div className="ns-metric-hint">{hint}</div> : null}
    </section>
  );
}
