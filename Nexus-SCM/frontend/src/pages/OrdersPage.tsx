import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Alert, Descriptions, Input, Select, Table, Tag } from "antd";
import type { ColumnsType } from "antd/es/table";
import { useApi, useSession } from "../auth/SessionContext";
import { orgLabel } from "../app/orgLabels";
import { listQueryKey } from "../app/queryKeys";
import type { Problem } from "../api/client";
import type { components } from "../api/contract";
import { PageHeader } from "../shared/PageHeader";
import { FilterBar, FilterField } from "../shared/FilterBar";
import { DataTable } from "../shared/DataTable";
import { DetailDrawer } from "../shared/DetailDrawer";
import { DateTimeText, MetricCard } from "../shared/Metric";
import { EmptyState, ErrorState, LoadingState } from "../shared/States";

type OrderRow = components["schemas"]["OrdersRow"];
type OrderPage = components["schemas"]["OrdersRowPage"];
type OrderGroup = components["schemas"]["OrdersGroup"];
type OrderImpact = NonNullable<OrderRow["impacts"]>[number];

interface QueryFailure {
  ok: false;
  status: number;
  problem?: Problem;
}
interface QuerySuccess {
  ok: true;
  page: OrderPage;
  status: number;
}

const STATE_LABELS: Record<string, { label: string; color: string }> = {
  open: { label: "未交", color: "blue" },
  partial: { label: "部分签收", color: "orange" },
  completed: { label: "已完成", color: "success" },
  cancelled: { label: "已取消", color: "default" },
};

const LEVEL_LABELS: Record<number, { label: string; color: string }> = {
  1: { label: "低危", color: "default" },
  2: { label: "中危", color: "blue" },
  3: { label: "高危", color: "orange" },
  4: { label: "严重", color: "red" },
};

function amountText(value?: string, currency?: string): string {
  if (value === undefined) return "—";
  return currency ? `${value} ${currency}` : value;
}

function currencyTotalsText(totals?: { currency: string; amount: string }[]): string {
  if (!totals || totals.length === 0) return "—";
  return totals.map((item) => `${item.amount} ${item.currency}`).join(" · ");
}

export function OrdersPage() {
  const api = useApi();
  const session = useSession();
  const [draftCustomer, setDraftCustomer] = useState("");
  const [draftOrderNo, setDraftOrderNo] = useState("");
  const [draftCurrency, setDraftCurrency] = useState<string | undefined>(undefined);
  const [draftReportCurrency, setDraftReportCurrency] = useState("CNY");
  const [draftRateDay, setDraftRateDay] = useState("");
  const [applied, setApplied] = useState({
    customer: "",
    orderNo: "",
    currency: undefined as string | undefined,
    reportCurrency: "CNY",
    rateDay: "",
  });
  const [cursors, setCursors] = useState<(string | undefined)[]>([undefined]);
  const [cursorIndex, setCursorIndex] = useState(0);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);

  const currentCursor = cursors[cursorIndex];
  const query = useQuery({
    queryKey: listQueryKey({
      resource: "orders",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: applied,
      cursor: currentCursor ?? null,
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && session.status === "authenticated"),
    queryFn: async (): Promise<QuerySuccess | QueryFailure> => {
      const result = await api.get("/orders", {
        query: {
          customer: applied.customer.trim() || undefined,
          order_no: applied.orderNo.trim() || undefined,
          currency: applied.currency,
          report_currency: applied.reportCurrency || "CNY",
          rate_day: applied.rateDay || undefined,
          cursor: currentCursor,
          limit: 30,
        },
      });
      if (result.error || !result.data) {
        return { ok: false, status: result.status, problem: result.error };
      }
      return { ok: true, page: result.data, status: result.status };
    },
  });

  const pageData = query.data?.ok ? query.data.page : null;
  const rows = useMemo(() => pageData?.items ?? [], [pageData]);
  const summary = pageData?.summary ?? null;
  const selected = useMemo(
    () => (selectedId ? rows.find((row) => row.id === selectedId) ?? null : null),
    [rows, selectedId],
  );
  const moneyRedacted = useMemo(
    () => Boolean(pageData?.redacted?.some((field) => field === "price" || field === "exposure")),
    [pageData],
  );
  const displaySummary = summary?.groups ?? [];

  const resetCursors = () => {
    setCursors([undefined]);
    setCursorIndex(0);
  };

  const columns: ColumnsType<OrderRow> = useMemo(
    () => [
      {
        title: "订单 / 客户",
        key: "order",
        width: 170,
        render: (_: unknown, row) => (
          <div>
            <div>{row.order_no}</div>
            <div className="indicator-hint">
              {row.customer ?? "—"} · 第 {row.line_seq ?? "—"} 行
            </div>
          </div>
        ),
      },
      {
        title: "承诺交期",
        dataIndex: "due_at",
        key: "due_at",
        width: 145,
        render: (value: string) => <DateTimeText value={value} />,
      },
      {
        title: "数量（订购 / 已签 / 未交 / 取消）",
        key: "quantities",
        width: 195,
        render: (_: unknown, row) => (
          <div>
            <div>
              {row.qty ?? "—"} / {row.signed_qty ?? "0"} / {row.open_qty} /{" "}
              {row.cancelled_qty ?? "0"}
            </div>
            <div className="indicator-hint">
              {STATE_LABELS[row.fulfillment_state ?? "open"]?.label ?? row.fulfillment_state}
            </div>
          </div>
        ),
      },
      {
        title: "风险数量 / 等级",
        key: "risk",
        width: 105,
        render: (_: unknown, row) => {
          const level = LEVEL_LABELS[row.risk_level ?? 0];
          return (
            <div>
              <div>{row.risk_qty ?? "0"}</div>
              {level ? <Tag color={level.color}>{level.label}</Tag> : <span>—</span>}
            </div>
          );
        },
      },
      {
        title: "净价 / 原币",
        key: "price",
        width: 110,
        render: (_: unknown, row) =>
          moneyRedacted
            ? "已脱敏"
            : row.pricing_state === "missing_price"
              ? "缺净价"
              : amountText(row.price, row.currency),
      },
      {
        title: "汇率 / 汇率日",
        key: "rate",
        width: 120,
        render: (_: unknown, row) => (
          <div>
            {row.exposure_missing_rate ? (
              <Tag color="error" aria-label="缺当日授权汇率">
                缺当日汇率
              </Tag>
            ) : (
              <span>{row.rate ?? (row.currency === row.report_currency ? "1" : "—")}</span>
            )}
            <div className="indicator-hint">{row.rate_day ?? "—"}</div>
          </div>
        ),
      },
      {
        title: "原币敞口 / 报告币种敞口",
        key: "exposure",
        width: 165,
        render: (_: unknown, row) => {
          if (moneyRedacted) return "已脱敏";
          if (row.pricing_state === "missing_price") return "缺净价，待核验";
          const original = amountText(row.exposure, row.currency);
          if (row.exposure_missing_rate) {
            return (
              <div>
                <div>{original}</div>
                <div className="indicator-hint">无法折算，保留原币</div>
              </div>
            );
          }
          return (
            <div>
              <div>{amountText(row.exposure_report, row.report_currency)}</div>
              <div className="indicator-hint">原币 {original}</div>
            </div>
          );
        },
      },
    ],
    [moneyRedacted],
  );

  const groupColumns: ColumnsType<OrderGroup> = useMemo(
    () => [
      { title: "客户", dataIndex: "customer", key: "customer", width: 170 },
      {
        title: "订单笔数（按订单头去重）",
        dataIndex: "order_count",
        key: "order_count",
        width: 190,
        align: "right",
      },
      {
        title: "订单行数",
        dataIndex: "line_count",
        key: "line_count",
        width: 100,
        align: "right",
      },
      {
        title: "原币敞口合计",
        key: "currency_totals",
        width: 220,
        render: (_: unknown, group) =>
          moneyRedacted ? "已脱敏" : currencyTotalsText(group.currency_totals),
      },
      {
        title: "报告币种合计",
        key: "total_report",
        width: 180,
        render: (_: unknown, group) => {
          if (moneyRedacted) return "已脱敏";
          if (group.total_complete && group.total_exposure_report !== undefined) {
            return amountText(group.total_exposure_report, summary?.report_currency);
          }
          return "无法合计";
        },
      },
    ],
    [moneyRedacted, summary?.report_currency],
  );

  return (
    <>
      <PageHeader
        objectName="订单履约"
        objectCode="ORDERS"
        title="订单履约"
        subtitle="订单笔数按订单头去重，汇总可拆到每行；风险敞口按去重风险数量与未交量较小值计价，部分取消只调整获批取消的未交部分；缺当日授权汇率保留原币且不给不完整合计。"
        dataTime={pageData?.as_of ? new Date(pageData.as_of).toLocaleString("zh-CN") : "待核验"}
        scope={session.orgId ? orgLabel(session.orgId) : "当前授权组织"}
        snapshot={pageData?.snapshot_id ? `${pageData.snapshot_id.slice(0, 8)}…` : "实时（未指定快照）"}
      />

      <FilterBar
        ariaLabel="订单履约筛选"
        onSubmit={() => {
          setApplied({
            customer: draftCustomer.trim(),
            orderNo: draftOrderNo.trim(),
            currency: draftCurrency,
            reportCurrency: draftReportCurrency || "CNY",
            rateDay: draftRateDay,
          });
          resetCursors();
        }}
        onReset={() => {
          setDraftCustomer("");
          setDraftOrderNo("");
          setDraftCurrency(undefined);
          setDraftReportCurrency("CNY");
          setDraftRateDay("");
          setApplied({
            customer: "",
            orderNo: "",
            currency: undefined,
            reportCurrency: "CNY",
            rateDay: "",
          });
          resetCursors();
        }}
      >
        <FilterField label="客户" htmlFor="order-customer">
          <Input
            id="order-customer"
            aria-label="客户"
            value={draftCustomer}
            onChange={(event) => setDraftCustomer(event.target.value)}
            placeholder="客户名称"
            allowClear
            style={{ minWidth: 170 }}
          />
        </FilterField>
        <FilterField label="订单号" htmlFor="order-no">
          <Input
            id="order-no"
            aria-label="订单号"
            value={draftOrderNo}
            onChange={(event) => setDraftOrderNo(event.target.value)}
            placeholder="销售订单号"
            allowClear
            style={{ minWidth: 170 }}
          />
        </FilterField>
        <FilterField label="原币" htmlFor="order-currency">
          <Select
            id="order-currency"
            aria-label="原币"
            allowClear
            value={draftCurrency}
            onChange={(value) => setDraftCurrency(value)}
            style={{ minWidth: 120 }}
            options={["CNY", "USD", "EUR", "JPY"].map((code) => ({ value: code, label: code }))}
          />
        </FilterField>
        <FilterField label="报告币种" htmlFor="order-report-currency">
          <Select
            id="order-report-currency"
            aria-label="报告币种"
            value={draftReportCurrency}
            onChange={(value) => setDraftReportCurrency(value)}
            style={{ minWidth: 120 }}
            options={["CNY", "USD", "EUR"].map((code) => ({ value: code, label: code }))}
          />
        </FilterField>
        <FilterField label="汇率日" htmlFor="order-rate-day">
          <Input
            id="order-rate-day"
            type="date"
            aria-label="汇率日"
            value={draftRateDay}
            onChange={(event) => setDraftRateDay(event.target.value)}
            style={{ minWidth: 160 }}
          />
        </FilterField>
      </FilterBar>

      {query.isLoading ? <LoadingState label="正在加载订单履约" /> : null}
      {query.data && !query.data.ok ? (
        <ErrorState
          status={query.data.status}
          problem={query.data.problem}
          onRetry={() => void query.refetch()}
          onLogin={() => window.location.reload()}
        />
      ) : null}
      {query.data && query.data.ok ? (
        <>
          {moneyRedacted ? (
            <Alert
              type="info"
              showIcon
              className="indicator-na-alert"
              title="金额字段已脱敏"
              description="当前身份无净价与金额字段权限，价格、敞口与合计不显示，也不提供排序或推断线索。"
            />
          ) : null}
          {summary && !summary.total_complete ? (
            <Alert
              type="warning"
              showIcon
              className="indicator-na-alert"
              title="当前筛选存在缺当日授权汇率或未定价行，无法给出报告币种合计"
              description={`报告币种 ${summary.report_currency} · 汇率日 ${summary.rate_day}；缺汇率行已保留原币金额并按币种列示，不按 1:1 折算。${
                summary.missing_rates
                  .map(
                    (entry) =>
                      `${entry.currency} 缺少 ${entry.rate_day} 对 ${entry.target} 当日授权汇率（${entry.line_count} 行${
                        entry.exposure !== undefined ? `，原币敞口 ${entry.exposure} ${entry.currency}` : ""
                      }）`,
                  )
                  .join("；") || ""
              }${summary.missing_prices > 0 ? `；缺净价 ${summary.missing_prices} 行待核验` : ""}`}
            />
          ) : null}

          <div className="ns-grid" aria-label="订单履约汇总">
            <MetricCard title="订单笔数（按订单头去重）">
              <div className="indicator-card-stack">
                <span className="ns-metric-value">{summary?.order_count ?? 0}</span>
                <span className="indicator-card-note">不按订单行累加</span>
              </div>
            </MetricCard>
            <MetricCard title="订单行 / 客户">
              <div className="indicator-card-stack">
                <span className="ns-metric-value">{summary?.line_count ?? 0}</span>
                <span className="indicator-card-note">{summary?.customer_count ?? 0} 个客户</span>
              </div>
            </MetricCard>
            <MetricCard title={`报告币种合计（${summary?.report_currency ?? "CNY"}）`}>
              <div className="indicator-card-stack">
                <span className="ns-metric-value">
                  {moneyRedacted
                    ? "已脱敏"
                    : summary?.total_complete && summary.total_exposure_report !== undefined
                      ? amountText(summary.total_exposure_report, summary.report_currency)
                      : "无法合计"}
                </span>
                <span className="indicator-card-note">
                  {moneyRedacted
                    ? "无金额字段权限"
                    : summary?.total_complete
                      ? "按逐行锁定汇率折算后汇总"
                      : "缺汇率/缺净价，保留原币列示"}
                </span>
              </div>
            </MetricCard>
            <MetricCard title="锁定汇率日">
              <div className="indicator-card-stack">
                <span className="ns-metric-value">{summary?.rate_day ?? "—"}</span>
                <span className="indicator-card-note">不使用非当日汇率替代</span>
              </div>
            </MetricCard>
          </div>

          {summary && !moneyRedacted && summary.currency_totals?.length ? (
            <div className="ns-card order-currency-strip" aria-label="原币敞口按币种列示">
              <strong>原币敞口：</strong>
              {summary.currency_totals.map((item) => (
                <Tag key={item.currency}>
                  {item.currency} {item.amount}
                </Tag>
              ))}
              {summary.missing_rates.map((item) => (
                <Tag key={`${item.currency}-${item.target}`} color="error">
                  {item.currency} 缺 {item.rate_day} 汇率
                </Tag>
              ))}
            </div>
          ) : null}

          {displaySummary.length > 0 ? (
            <section className="ns-card order-group-card" aria-label="客户订单组汇总">
              <h2>客户订单组（按订单头去重）</h2>
              <Table<OrderGroup>
                rowKey="customer"
                size="small"
                columns={groupColumns}
                dataSource={displaySummary}
                pagination={false}
                scroll={{ x: 760 }}
                aria-label="客户订单组汇总表"
              />
            </section>
          ) : null}

          {rows.length === 0 ? (
            <EmptyState
              title="当前条件下无订单行"
              description="请调整客户、订单号、币种或交期筛选后重试。"
              onClear={() => {
                setDraftCustomer("");
                setDraftOrderNo("");
                setDraftCurrency(undefined);
                setDraftReportCurrency("CNY");
                setDraftRateDay("");
                setApplied({
                  customer: "",
                  orderNo: "",
                  currency: undefined,
                  reportCurrency: "CNY",
                  rateDay: "",
                });
                resetCursors();
              }}
            />
          ) : (
            <DataTable<OrderRow>
              ariaLabel="订单履约列表"
              columns={columns}
              rows={rows}
              total={rows.length}
              page={1}
              pageSize={30}
              onPageChange={() => undefined}
              loading={query.isFetching}
              onRowActivate={(row) => {
                setSelectedId(row.id);
                setDrawerOpen(true);
              }}
              rowAriaLabel={(row) => `查看订单行 ${row.order_no} 第${row.line_seq ?? 1}行`}
              mobileFields={[
                {
                  key: "order",
                  label: "订单 / 客户",
                  render: (row) => `${row.order_no} · ${row.customer ?? "—"}`,
                },
                { key: "due_at", label: "承诺交期", render: (row) => <DateTimeText value={row.due_at} /> },
                {
                  key: "exposure",
                  label: "敞口",
                  render: (row) =>
                    moneyRedacted
                      ? "已脱敏"
                      : row.exposure_missing_rate
                        ? `${amountText(row.exposure, row.currency)}（缺当日汇率）`
                        : amountText(row.exposure_report, row.report_currency),
                },
                {
                  key: "fulfillment_state",
                  label: "履约状态",
                  render: (row) => STATE_LABELS[row.fulfillment_state ?? "open"]?.label ?? "未交",
                },
              ]}
              cursorPagination={{
                hasNext: Boolean(pageData?.next_cursor),
                hasPrev: cursorIndex > 0,
                onNext: () => {
                  if (!pageData?.next_cursor) return;
                  const next = [...cursors];
                  next[cursorIndex + 1] = pageData.next_cursor;
                  setCursors(next);
                  setCursorIndex(cursorIndex + 1);
                },
                onPrev: () => setCursorIndex(Math.max(0, cursorIndex - 1)),
                pageIndex: cursorIndex,
                summary: `第 ${cursorIndex + 1} 页 · 本页 ${rows.length} 条`,
              }}
            />
          )}
        </>
      ) : null}

      <DetailDrawer
        open={drawerOpen}
        onClose={() => setDrawerOpen(false)}
        width={720}
        title={selected ? `订单行 ${selected.order_no} 第${selected.line_seq ?? 1}行` : "订单履约详情"}
        ariaLabel="订单履约详情"
      >
        {selected ? (
          <div className="ns-detail-stack">
            {selected.exposure_missing_rate ? (
              <Alert
                type="warning"
                showIcon
                title="缺少当日授权汇率，保留原币"
                description={`该订单行原币为 ${selected.currency ?? "—"}，报告币种 ${selected.report_currency ?? "—"} 在 ${selected.rate_day ?? "—"} 无当日授权汇率；已保留原币敞口 ${selected.exposure ?? "—"}，不按 1:1 折算且不参与合计。`}
              />
            ) : null}
            {selected.pricing_state === "missing_price" ? (
              <Alert
                type="info"
                showIcon
                title="缺净单价，敞口待核验"
                description="订单行未提供净价与币种，不能计算风险敞口，也不作为零处理。"
              />
            ) : null}
            <Descriptions column={1} bordered size="small">
              <Descriptions.Item label="订单 / 客户">
                {selected.order_no} · {selected.customer ?? "—"}
              </Descriptions.Item>
              <Descriptions.Item label="订单行">
                {selected.line_id ?? selected.id} · 第 {selected.line_seq ?? "—"} 行
              </Descriptions.Item>
              <Descriptions.Item label="物料">{selected.material_id ?? "—"}</Descriptions.Item>
              <Descriptions.Item label="承诺交期">
                <DateTimeText value={selected.due_at} />
              </Descriptions.Item>
              <Descriptions.Item label="数量（订购 / 已签 / 未交 / 已取消）">
                {selected.qty ?? "—"} / {selected.signed_qty ?? "0"} / {selected.open_qty} /{" "}
                {selected.cancelled_qty ?? "0"}
              </Descriptions.Item>
              <Descriptions.Item label="履约状态">
                {STATE_LABELS[selected.fulfillment_state ?? "open"]?.label ?? "未交"}
              </Descriptions.Item>
              <Descriptions.Item label="定价状态">
                {selected.pricing_state === "missing_price" ? "缺净价待核验" : "已定价"}
              </Descriptions.Item>
              <Descriptions.Item label="净价 / 原币">
                {moneyRedacted
                  ? "已脱敏（无金额字段权限）"
                  : selected.pricing_state === "missing_price"
                    ? "缺净价"
                    : amountText(selected.price, selected.currency)}
              </Descriptions.Item>
              <Descriptions.Item label="汇率 / 汇率日">
                {selected.exposure_missing_rate
                  ? `缺 ${selected.rate_day ?? "—"} 当日授权汇率`
                  : `${selected.rate ?? "—"}（${selected.rate_day ?? "—"}）`}
              </Descriptions.Item>
              <Descriptions.Item label="原币敞口">
                {moneyRedacted
                  ? "已脱敏"
                  : selected.pricing_state === "missing_price"
                    ? "缺净价待核验"
                    : amountText(selected.exposure, selected.currency)}
              </Descriptions.Item>
              <Descriptions.Item label={`报告币种敞口（${selected.report_currency ?? "—"}）`}>
                {moneyRedacted
                  ? "已脱敏"
                  : selected.exposure_missing_rate
                    ? "无法折算（保留原币，不按 1:1 处理）"
                    : amountText(selected.exposure_report, selected.report_currency)}
              </Descriptions.Item>
              <Descriptions.Item label="风险数量 / 等级">
                {selected.risk_qty ?? "0"} ·{" "}
                {LEVEL_LABELS[selected.risk_level ?? 0]?.label ?? "无风险"}
              </Descriptions.Item>
              <Descriptions.Item label="内容摘要">
                <code className="ns-digest">{selected.digest}</code>
              </Descriptions.Item>
            </Descriptions>

            <section aria-label="风险敞口计算说明" className="indicator-detail-section">
              <h3>风险敞口计算说明</h3>
              <ul className="indicator-exclusions">
                <li>风险数量按订单行去重：同一风险的多条路径只取最大影响量，不重复相加。</li>
                <li>多风险合计后与未交量取较小值，风险数量不超过未履约数量。</li>
                <li>部分取消只调整获批取消的未交部分；已取消数量不进入未交量与风险敞口。</li>
                <li>原币敞口 = 风险数量 × 净单价；报告币种敞口按指定汇率日的当日授权汇率逐行折算。</li>
                <li>缺当日汇率时保留原币并标记无法折算，不按 1:1 转换，也不输出不完整合计。</li>
              </ul>
            </section>

            <section aria-label="风险影响明细" className="indicator-detail-section">
              <h3>风险影响明细</h3>
              {selected.impacts && selected.impacts.length > 0 ? (
                <Table<OrderImpact>
                  rowKey={(row) => `${row.risk_id}-${row.path_key}-${row.from_at}`}
                  size="small"
                  pagination={false}
                  scroll={{ x: 620 }}
                  dataSource={selected.impacts}
                  aria-label="风险影响明细表"
                  columns={[
                    { title: "风险", dataIndex: "risk_id", key: "risk_id", width: 130,
                      render: (value: string) => `${value.slice(0, 8)}…` },
                    { title: "等级", dataIndex: "level", key: "level", width: 80,
                      render: (value: number) => LEVEL_LABELS[value]?.label ?? value },
                    { title: "原因路径", dataIndex: "path_key", key: "path_key", width: 110 },
                    { title: "影响量", dataIndex: "qty", key: "qty", width: 90, align: "right" },
                    { title: "影响起", dataIndex: "from_at", key: "from_at", width: 160,
                      render: (value: string) => <DateTimeText value={value} /> },
                    { title: "影响止", dataIndex: "end_at", key: "end_at", width: 160,
                      render: (value: string) => <DateTimeText value={value} /> },
                  ]}
                />
              ) : (
                <p className="indicator-hint">该订单行当前快照下无风险影响明细。</p>
              )}
            </section>
          </div>
        ) : null}
      </DetailDrawer>
    </>
  );
}
