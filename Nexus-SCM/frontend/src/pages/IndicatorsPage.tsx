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

type IndicatorRow = components["schemas"]["IndicatorsRow"];
type IndicatorPage = components["schemas"]["IndicatorsRowPage"];
type TrendPoint = components["schemas"]["IndicatorsTrendPoint"];
type DenominatorDetail = NonNullable<IndicatorRow["denominator_details"]>[number];

interface QueryFailure {
  ok: false;
  status: number;
  problem?: Problem;
}
interface QuerySuccess {
  ok: true;
  page: IndicatorPage;
  status: number;
}

const STATUS_LABELS: Record<string, { label: string; color: string }> = {
  on_time: { label: "按期足量", color: "success" },
  late: { label: "逾期签收", color: "warning" },
  partial: { label: "部分签收", color: "orange" },
  unsigned: { label: "未签收", color: "error" },
};

function metricLabel(code: string): string {
  if (code === "OTIF") return "OTIF 按期足量交付率";
  return code;
}

function monthLabel(period: string): string {
  // period 为 YYYY-MM-DD，展示为 YYYY-MM
  return period.length >= 7 ? period.slice(0, 7) : period;
}

function signedPoints(value?: string): string {
  if (value === undefined) return "不适用";
  const numeric = Number(value);
  if (!Number.isFinite(numeric)) return value;
  return `${numeric > 0 ? "+" : ""}${numeric.toFixed(2)} 个百分点`;
}

function displayValue(row: IndicatorRow): string {
  if (row.applicable === false || row.result === undefined) return "不适用";
  const unit = row.unit === "%" ? "%" : row.unit ? ` ${row.unit}` : "";
  return `${row.result}${unit}`;
}

function TrendChart({ points }: { points: TrendPoint[] }) {
  return (
    <section className="ns-card indicator-trend-card" aria-label="月度 OTIF 趋势">
      <div className="indicator-section-head">
        <h2>月度 OTIF 趋势（%）</h2>
        <span className="indicator-hint">目标 96.00%；无到期订单的月份明确显示“不适用”，不按满分展示</span>
      </div>
      <div className="indicator-trend" role="list" aria-label="月度 OTIF 趋势数据">
        {points.map((point) => {
          const applicable = point.applicable && point.result !== undefined;
          const value = applicable ? Number(point.result) : 0;
          const height = applicable ? Math.max(0, Math.min(100, value)) : 0;
          return (
            <div
              key={point.period}
              role="listitem"
              className="indicator-trend-item"
              aria-label={`${monthLabel(point.period)} OTIF ${applicable ? `${point.result}%` : "不适用"}`}
            >
              <div className="indicator-trend-value">{applicable ? `${point.result}%` : "不适用"}</div>
              <div className="indicator-trend-plot">
                <div className="indicator-trend-target" aria-hidden="true" />
                {applicable ? (
                  <div
                    className="indicator-trend-bar"
                    style={{ height: `${height}%` }}
                    data-value={point.result}
                  />
                ) : (
                  <div className="indicator-trend-bar-na">—</div>
                )}
              </div>
              <div className="indicator-trend-period">{monthLabel(point.period)}</div>
              <div className="indicator-trend-sub">
                {point.applicable
                  ? `${point.numerator} / ${point.denominator} 单`
                  : "无到期订单"}
              </div>
            </div>
          );
        })}
      </div>
    </section>
  );
}

function DetailList({ details }: { details: DenominatorDetail[] }) {
  const columns: ColumnsType<DenominatorDetail> = useMemo(
    () => [
      {
        title: "订单号",
        dataIndex: "order_no",
        key: "order_no",
        width: 150,
      },
      {
        title: "客户",
        dataIndex: "customer",
        key: "customer",
        width: 100,
      },
      {
        title: "承诺交期",
        dataIndex: "due_at",
        key: "due_at",
        width: 190,
        render: (value: string) => <DateTimeText value={value} />,
      },
      {
        title: "状态",
        dataIndex: "status",
        key: "status",
        width: 110,
        render: (value: string) => {
          const style = STATUS_LABELS[value] ?? { label: value, color: "default" };
          return (
            <Tag color={style.color} aria-label={`订单状态：${style.label}`}>
              {style.label}
            </Tag>
          );
        },
      },
      {
        title: "已签 / 订购",
        key: "progress",
        width: 120,
        render: (_: unknown, row) => `${row.signed_qty} / ${row.order_qty}`,
      },
      {
        title: "缺口",
        dataIndex: "missing_qty",
        key: "missing_qty",
        width: 80,
        align: "right",
      },
    ],
    [],
  );
  return (
    <Table<DenominatorDetail>
      rowKey="order_id"
      size="small"
      columns={columns}
      dataSource={details}
      pagination={false}
      scroll={{ x: 760 }}
      aria-label="分母订单明细"
    />
  );
}

export function IndicatorsPage() {
  const api = useApi();
  const session = useSession();
  const [draftPeriod, setDraftPeriod] = useState("");
  const [draftMetric, setDraftMetric] = useState<string>("OTIF");
  const [applied, setApplied] = useState<{ period: string; metric: string }>({
    period: "",
    metric: "OTIF",
  });
  const [compareId, setCompareId] = useState<string | undefined>(undefined);
  const [cursors, setCursors] = useState<(string | undefined)[]>([undefined]);
  const [cursorIndex, setCursorIndex] = useState(0);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);

  const currentCursor = cursors[cursorIndex];
  const query = useQuery({
    queryKey: listQueryKey({
      resource: "indicators",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: {
        period: applied.period,
        metric: applied.metric,
        compareId: compareId ?? null,
      },
      cursor: currentCursor ?? null,
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && session.status === "authenticated"),
    queryFn: async (): Promise<QuerySuccess | QueryFailure> => {
      const result = await api.get("/indicators", {
        query: {
          metric_code: applied.metric || undefined,
          period: applied.period ? `${applied.period}-01` : undefined,
          compare_id: compareId,
          history_months: 6,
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
  const trend = useMemo(() => pageData?.trend ?? [], [pageData]);
  const otif = useMemo(() => rows.find((row) => row.metric_code === "OTIF"), [rows]);
  const selected = selectedId ? rows.find((row) => row.id === selectedId) ?? null : null;
  const trendSelectedPeriod = otif?.period ?? null;
  const compareOptions = useMemo(
    () =>
      trend
        .filter((point) => point.period !== trendSelectedPeriod)
        .map((point) => ({
          value: point.id,
          label: `${monthLabel(point.period)}（${point.applicable ? `${point.result}%` : "不适用"}）`,
        })),
    [trend, trendSelectedPeriod],
  );

  const otifApplicable = otif?.applicable === true && otif.result !== undefined;

  const columns: ColumnsType<IndicatorRow> = useMemo(
    () => [
      {
        title: "指标",
        key: "metric_code",
        width: 190,
        render: (_: unknown, row) => (
          <div>
            <div>{metricLabel(row.metric_code)}</div>
            {row.applicable === false ? (
              <Tag color="default" aria-label="指标不适用">
                不适用
              </Tag>
            ) : null}
          </div>
        ),
      },
      {
        title: "业务期",
        dataIndex: "period",
        key: "period",
        width: 110,
        render: (value?: string) => (value ? monthLabel(value) : "—"),
      },
      {
        title: "本期",
        key: "result",
        width: 110,
        align: "right",
        render: (_: unknown, row) => displayValue(row),
      },
      {
        title: "目标",
        key: "target",
        width: 100,
        align: "right",
        render: (_: unknown, row) => (row.target ? `≥ ${row.target}%` : "—"),
      },
      {
        title: "目标偏差",
        key: "deviation",
        width: 150,
        align: "right",
        render: (_: unknown, row) => signedPoints(row.deviation_pp),
      },
      {
        title: "计算口径",
        dataIndex: "formula",
        key: "formula",
        width: 300,
        render: (value: string) => <span title={value}>{value}</span>,
      },
      {
        title: "分子 / 分母",
        key: "ratio",
        width: 120,
        align: "right",
        render: (_: unknown, row) => `${row.numerator} / ${row.denominator ?? "—"}`,
      },
    ],
    [],
  );

  return (
    <>
      <PageHeader
        objectName="指标分析"
        objectCode="INDICATORS"
        title="指标分析"
        subtitle="按授权组织展示 OTIF 口径、签收来源、到期范围、排除条件、目标偏差、跨期对比与分母明细；无到期订单时显示不适用，不得报满分。"
        dataTime={pageData?.as_of ? new Date(pageData.as_of).toLocaleString("zh-CN") : "待核验"}
        scope={session.orgId ? orgLabel(session.orgId) : "当前授权组织"}
        snapshot={pageData?.snapshot_id ? `${pageData.snapshot_id.slice(0, 8)}…` : "实时（未指定快照）"}
      />

      <FilterBar
        ariaLabel="指标分析筛选"
        onSubmit={() => {
          setApplied({ period: draftPeriod.trim(), metric: draftMetric || "OTIF" });
          setCompareId(undefined);
          setCursors([undefined]);
          setCursorIndex(0);
        }}
        onReset={() => {
          setDraftPeriod("");
          setDraftMetric("OTIF");
          setApplied({ period: "", metric: "OTIF" });
          setCompareId(undefined);
          setCursors([undefined]);
          setCursorIndex(0);
        }}
      >
        <FilterField label="业务期（月）" htmlFor="indicator-period">
          <Input
            id="indicator-period"
            type="month"
            aria-label="业务期"
            value={draftPeriod}
            onChange={(event) => setDraftPeriod(event.target.value)}
            placeholder="YYYY-MM，如 2026-12"
            allowClear
            style={{ minWidth: 190 }}
          />
        </FilterField>
        <FilterField label="指标" htmlFor="indicator-metric">
          <Select
            id="indicator-metric"
            aria-label="指标"
            value={draftMetric}
            onChange={(value) => setDraftMetric(value)}
            style={{ minWidth: 190 }}
            options={[
              { value: "OTIF", label: "OTIF 按期足量交付率" },
              { value: "ALL", label: "全部指标" },
            ]}
          />
        </FilterField>
      </FilterBar>

      {query.isLoading ? <LoadingState label="正在加载指标分析" /> : null}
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
          {otif && otif.applicable === false ? (
            <Alert
              type="info"
              showIcon
              className="indicator-na-alert"
              title="OTIF 不适用"
              description={otif.applicability_note ?? "所选业务期没有到期订单，OTIF 显示不适用，不得按满分展示。"}
            />
          ) : null}
          <div className="ns-grid" aria-label="指标分析汇总">
            <MetricCard title="OTIF 本期">
              {otifApplicable && otif?.result !== undefined ? (
                <span className="ns-metric-value">{otif.result}%</span>
              ) : (
                <span className="ns-metric-value indicator-na-value">不适用</span>
              )}
            </MetricCard>
            <MetricCard title="目标 / 偏差">
              <div className="indicator-card-stack">
                <span className="ns-metric-value">≥ {otif?.target ?? "96.00"}%</span>
                <span className="indicator-card-note">
                  {otifApplicable ? `偏差 ${signedPoints(otif?.deviation_pp)}` : "无到期订单，不计算偏差"}
                </span>
              </div>
            </MetricCard>
            <MetricCard title="按期 / 到期订单">
              <span className="ns-metric-value">
                {otif ? `${otif.numerator} / ${otif.denominator ?? "0"}` : "0 / 0"} 单
              </span>
            </MetricCard>
            <MetricCard title="业务期">
              <span className="ns-metric-value">
                {otif?.period ? monthLabel(otif.period) : monthLabel(applied.period || "—")}
              </span>
            </MetricCard>
          </div>

          {trend.length > 0 ? (
            <div className="indicator-trend-wrap">
              <TrendChart points={trend} />
              <div className="ns-card indicator-compare-panel">
                <div className="indicator-section-head">
                  <h2>跨期对比</h2>
                </div>
                <label htmlFor="indicator-compare">对比基期</label>
                <Select
                  id="indicator-compare"
                  aria-label="对比基期"
                  allowClear
                  value={compareId}
                  onChange={(value) => setCompareId(value)}
                  placeholder="选择要对比的历史业务期"
                  style={{ minWidth: 240 }}
                  options={compareOptions}
                />
                <p className="indicator-hint">
                  选择趋势中的历史业务期后，在本期指标详情中展示实际值、基期值、百分点差与口径可比性。
                </p>
              </div>
            </div>
          ) : null}

          {rows.length === 0 ? (
            <EmptyState
              title="当前条件下无指标记录"
              description="请调整业务期或指标筛选后重试。"
              onClear={() => {
                setDraftPeriod("");
                setDraftMetric("OTIF");
                setApplied({ period: "", metric: "OTIF" });
                setCompareId(undefined);
                setCursors([undefined]);
                setCursorIndex(0);
              }}
            />
          ) : (
            <DataTable<IndicatorRow>
              ariaLabel="指标分析列表"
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
              rowAriaLabel={(row) => `查看指标 ${metricLabel(row.metric_code)} ${row.period ?? ""}`}
              mobileFields={[
                { key: "metric_code", label: "指标", render: (row) => metricLabel(row.metric_code) },
                { key: "result", label: "本期", render: (row) => displayValue(row) },
                { key: "target", label: "目标", render: (row) => (row.target ? `≥ ${row.target}%` : "—") },
                { key: "deviation", label: "偏差", render: (row) => signedPoints(row.deviation_pp) },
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
        width={680}
        title={selected ? `指标详情 ${metricLabel(selected.metric_code)}` : "指标详情"}
        ariaLabel="指标详情"
      >
        {selected ? (
          <div className="ns-detail-stack">
            {selected.applicable === false ? (
              <Alert
                type="warning"
                showIcon
                title="指标不适用"
                description={
                  selected.applicability_note ??
                  "所选业务期没有到期订单，OTIF 显示不适用，不得按满分展示。"
                }
              />
            ) : null}
            <Descriptions column={1} bordered size="small">
              <Descriptions.Item label="指标">{metricLabel(selected.metric_code)}</Descriptions.Item>
              <Descriptions.Item label="业务期">{selected.period ?? "—"}</Descriptions.Item>
              <Descriptions.Item label="本期实际值">{displayValue(selected)}</Descriptions.Item>
              <Descriptions.Item label="目标">{selected.target ? `≥ ${selected.target}%` : "—"}</Descriptions.Item>
              <Descriptions.Item label="目标偏差">{signedPoints(selected.deviation_pp)}</Descriptions.Item>
              <Descriptions.Item label="分子 / 分母">
                {selected.numerator} / {selected.denominator ?? "—"}
              </Descriptions.Item>
              <Descriptions.Item label="口径版本">
                {selected.definition_version ?? "—"}
                {selected.definition_effective_from ? `（${selected.definition_effective_from} 生效）` : ""}
              </Descriptions.Item>
              <Descriptions.Item label="适用性说明">
                {selected.applicability_note ?? "按当前口径计算"}
              </Descriptions.Item>
              <Descriptions.Item label="内容摘要">
                <code className="ns-digest">{selected.digest}</code>
              </Descriptions.Item>
            </Descriptions>

            <section aria-label="计算口径与依据" className="indicator-detail-section">
              <h3>计算口径与依据</h3>
              <p>{selected.formula}</p>
              {selected.basis ? (
                <Descriptions column={1} bordered size="small">
                  {selected.basis.sign_source ? (
                    <Descriptions.Item label="签收来源">{selected.basis.sign_source}</Descriptions.Item>
                  ) : null}
                  {selected.basis.due_scope ? (
                    <Descriptions.Item label="到期范围">{selected.basis.due_scope}</Descriptions.Item>
                  ) : null}
                  {selected.basis.timezone ? (
                    <Descriptions.Item label="业务时区">{selected.basis.timezone}</Descriptions.Item>
                  ) : null}
                  {selected.basis.source ? (
                    <Descriptions.Item label="来源">{selected.basis.source}</Descriptions.Item>
                  ) : null}
                  {selected.basis.snapshot_id ? (
                    <Descriptions.Item label="快照">{selected.basis.snapshot_id}</Descriptions.Item>
                  ) : null}
                  {selected.basis.dimensions ? (
                    <Descriptions.Item label="维度">{selected.basis.dimensions}</Descriptions.Item>
                  ) : null}
                </Descriptions>
              ) : null}
              {selected.basis?.exclusions?.length ? (
                <div className="indicator-exclusions">
                  <h4>排除条件与边界</h4>
                  <ul>
                    {selected.basis.exclusions.map((item) => (
                      <li key={item}>{item}</li>
                    ))}
                  </ul>
                </div>
              ) : null}
            </section>

            {selected.comparison ? (
              <section aria-label="跨期对比" className="indicator-detail-section">
                <h3>跨期对比</h3>
                {selected.comparison.comparable ? (
                  <Tag color="success">同口径可比</Tag>
                ) : (
                  <Tag color="warning">口径不可比</Tag>
                )}
                {selected.comparison.reason ? (
                  <Alert
                    type={selected.comparison.comparable ? "info" : "warning"}
                    showIcon
                    title={selected.comparison.comparable ? "比较说明" : "口径不可比"}
                    description={selected.comparison.reason}
                  />
                ) : null}
                <Descriptions column={1} bordered size="small">
                  <Descriptions.Item label="基期业务期">
                    {selected.comparison.base_period}
                  </Descriptions.Item>
                  <Descriptions.Item label="基期指标">
                    {selected.comparison.base_metric_code}
                  </Descriptions.Item>
                  <Descriptions.Item label="基期实际值">
                    {selected.comparison.base_result !== undefined
                      ? `${selected.comparison.base_result}%`
                      : "不适用"}
                  </Descriptions.Item>
                  <Descriptions.Item label="跨期差值">
                    {selected.comparison.difference_pp !== undefined
                      ? signedPoints(selected.comparison.difference_pp)
                      : "不可计算"}
                  </Descriptions.Item>
                  <Descriptions.Item label="基期口径">
                    {selected.comparison.base_definition_version}（
                    {selected.comparison.base_effective_from} 生效）
                  </Descriptions.Item>
                  <Descriptions.Item label="本期口径">
                    {selected.comparison.current_definition_version}（
                    {selected.comparison.current_effective_from} 生效）
                  </Descriptions.Item>
                  {selected.comparison.change_date ? (
                    <Descriptions.Item label="口径变动日期">
                      {selected.comparison.change_date}
                    </Descriptions.Item>
                  ) : null}
                </Descriptions>
              </section>
            ) : null}

            <section aria-label="分母明细" className="indicator-detail-section">
              <h3>分母明细（含到期未签收订单）</h3>
              {selected.denominator_details && selected.denominator_details.length > 0 ? (
                <>
                  <p className="indicator-hint">
                    共 {selected.detail_total ?? selected.denominator_details.length} 单；
                    未签收、部分签收与逾期订单均保留在分母中。
                    {selected.detail_truncated ? "明细分页仅展示前 100 单。" : ""}
                  </p>
                  <DetailList details={selected.denominator_details} />
                </>
              ) : (
                <p className="indicator-hint">
                  {selected.applicable === false
                    ? "该业务期无到期订单，无分母明细。"
                    : "该指标来自已存储观察，未提供订单级分母明细。"}
                </p>
              )}
            </section>
          </div>
        ) : null}
      </DetailDrawer>
    </>
  );
}
