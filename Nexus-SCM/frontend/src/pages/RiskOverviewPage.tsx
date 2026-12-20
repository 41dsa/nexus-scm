import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Alert, Button, Descriptions, Input, Select, Table, Tag } from "antd";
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

type TrendRow = components["schemas"]["RiskTrendsRow"];
type TrendPage = components["schemas"]["RiskTrendsRowPage"];
type DailyTotal = components["schemas"]["RiskTrendDailyTotal"];
type Drill = components["schemas"]["RiskTrendDrill"];
type DrillEvent = components["schemas"]["RiskDrillEvent"];
type DailyRow = DailyTotal & { id: string };

interface QueryFailure {
  ok: false;
  status: number;
  problem?: Problem;
}
interface QuerySuccess {
  ok: true;
  page: TrendPage;
  status: number;
}

const LEVEL_LABELS: Record<number, { label: string; color: string }> = {
  1: { label: "低危", color: "default" },
  2: { label: "中危", color: "blue" },
  3: { label: "高危", color: "orange" },
  4: { label: "严重", color: "red" },
};

const METRIC_LABELS: Record<string, string> = {
  opened: "新增",
  closed: "关闭",
  reopened: "重开",
  active: "期末活跃",
};

const DRILL_METRICS = ["opened", "closed", "reopened", "active"] as const;

function levelInfo(level?: number): { label: string; color: string } {
  return LEVEL_LABELS[level ?? 0] ?? { label: "—", color: "default" };
}

export function RiskOverviewPage() {
  const api = useApi();
  const session = useSession();
  const [draftFrom, setDraftFrom] = useState("");
  const [draftTo, setDraftTo] = useState("");
  const [draftLevel, setDraftLevel] = useState<number | undefined>(undefined);
  const [applied, setApplied] = useState<{
    fromDate: string;
    toDate: string;
    level?: number;
  }>({ fromDate: "", toDate: "" });
  const [drill, setDrill] = useState<{ period: string; metric: string } | null>(null);

  const query = useQuery({
    queryKey: listQueryKey({
      resource: "risk-trends",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: applied,
      cursor: null,
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && session.status === "authenticated"),
    queryFn: async (): Promise<QuerySuccess | QueryFailure> => {
      const result = await api.get("/risk-trends", {
        query: {
          from_at: applied.fromDate ? `${applied.fromDate}T00:00:00+00:00` : undefined,
          to_at: applied.toDate ? `${applied.toDate}T23:59:59+00:00` : undefined,
          level: applied.level,
          limit: 100,
        },
      });
      if (result.error || !result.data) {
        return { ok: false, status: result.status, problem: result.error };
      }
      return { ok: true, page: result.data, status: result.status };
    },
  });

  const drillQuery = useQuery({
    queryKey: listQueryKey({
      resource: "risk-trends-drill",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: { applied, drill },
      cursor: null,
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && session.status === "authenticated" && drill),
    queryFn: async (): Promise<Drill | null> => {
      if (!drill) return null;
      const result = await api.get("/risk-trends", {
        query: {
          from_at: applied.fromDate ? `${applied.fromDate}T00:00:00+00:00` : undefined,
          to_at: applied.toDate ? `${applied.toDate}T23:59:59+00:00` : undefined,
          level: applied.level,
          limit: 100,
          drill_period: drill.period,
          drill_metric: drill.metric as "opened" | "closed" | "reopened" | "active",
        },
      });
      return result.data?.drill ?? null;
    },
  });

  const pageData = query.data?.ok ? query.data.page : null;
  const rows = useMemo(() => pageData?.items ?? [], [pageData]);
  const summary = pageData?.summary ?? null;
  const dailyTotals = useMemo<DailyRow[]>(
    () => (summary?.daily_totals ?? []).map((entry) => ({ ...entry, id: entry.period })),
    [summary],
  );

  const chart = useMemo(() => {
    if (dailyTotals.length === 0) return null;
    const width = 860;
    const height = 250;
    const padding = 46;
    const maxValue = Math.max(
      1,
      ...dailyTotals.map((entry) =>
        Math.max(entry.total_opened, entry.total_closed, entry.total_reopened, entry.total_active),
      ),
    );
    const step =
      dailyTotals.length > 1 ? (width - padding * 2) / (dailyTotals.length - 1) : 0;
    const point = (index: number, value: number) => ({
      x: padding + step * index,
      y: height - padding - (value / maxValue) * (height - padding * 2),
    });
    const series = (key: "total_active" | "total_opened" | "total_closed" | "total_reopened") =>
      dailyTotals
        .map((entry, index) => {
          const p = point(index, entry[key]);
          return `${p.x},${p.y}`;
        })
        .join(" ");
    return { width, height, padding, maxValue, step, point, series };
  }, [dailyTotals]);

  const dailyColumns: ColumnsType<DailyRow> = useMemo(
    () => [
      { title: "日期", dataIndex: "period", key: "period", width: 120 },
      { title: "新增", dataIndex: "total_opened", key: "total_opened", width: 84, align: "right" },
      { title: "关闭", dataIndex: "total_closed", key: "total_closed", width: 84, align: "right" },
      { title: "重开", dataIndex: "total_reopened", key: "total_reopened", width: 84, align: "right" },
      {
        title: "期末活跃",
        dataIndex: "total_active",
        key: "total_active",
        width: 96,
        align: "right",
      },
      {
        title: "下钻事件集（同一时窗同一指标）",
        key: "drill",
        width: 300,
        render: (_: unknown, row) => (
          <span onClick={(event) => event.stopPropagation()}>
            {DRILL_METRICS.map((metric) => (
              <Button
                key={metric}
                size="small"
                aria-label={`查看 ${row.period} ${METRIC_LABELS[metric]} 事件集`}
                style={{ marginRight: 6 }}
                onClick={() => setDrill({ period: row.period, metric })}
              >
                {METRIC_LABELS[metric]}
              </Button>
            ))}
          </span>
        ),
      },
    ],
    [],
  );

  const levelColumns: ColumnsType<TrendRow> = useMemo(
    () => [
      { title: "日期", dataIndex: "period", key: "period", width: 120 },
      {
        title: "等级",
        key: "level",
        width: 90,
        render: (_: unknown, row) => {
          const info = levelInfo(row.level);
          return <Tag color={info.color}>{info.label}</Tag>;
        },
      },
      { title: "新增", dataIndex: "opened", key: "opened", width: 84, align: "right" },
      { title: "关闭", dataIndex: "closed", key: "closed", width: 84, align: "right" },
      { title: "重开", dataIndex: "reopened", key: "reopened", width: 84, align: "right" },
      { title: "期末活跃", dataIndex: "active", key: "active", width: 96, align: "right" },
    ],
    [],
  );

  const drillEventColumns: ColumnsType<DrillEvent> = useMemo(
    () => [
      {
        title: "事件指纹 / 编号",
        key: "fingerprint",
        width: 220,
        render: (_: unknown, row) => (
          <div>
            <div>{row.fingerprint}</div>
            <div className="indicator-hint">#{row.id.slice(0, 8)}</div>
          </div>
        ),
      },
      {
        title: "等级",
        key: "level",
        width: 86,
        render: (_: unknown, row) => {
          const info = levelInfo(row.level);
          return <Tag color={info.color}>{info.label}</Tag>;
        },
      },
      { title: "状态", dataIndex: "state", key: "state", width: 86 },
      {
        title: "首次检测",
        dataIndex: "detected_at",
        key: "detected_at",
        width: 160,
        render: (value: string) => <DateTimeText value={value} />,
      },
      {
        title: "关闭 / 重开",
        key: "events",
        width: 180,
        render: (_: unknown, row) => (
          <div>
            {row.closed_at ? (
              <div>
                关闭 <DateTimeText value={row.closed_at} />
              </div>
            ) : null}
            {row.reopened_at ? (
              <div>
                重开 <DateTimeText value={row.reopened_at} />
              </div>
            ) : null}
            {!row.closed_at && !row.reopened_at ? "—" : null}
          </div>
        ),
      },
      {
        title: "结论",
        dataIndex: "conclusion",
        key: "conclusion",
        render: (value?: string) => value ?? "—",
      },
    ],
    [],
  );

  const drillData = drillQuery.data ?? null;
  const drillTitle = useMemo(() => {
    if (!drill) return "事件集";
    return `事件集 ${drill.period} ${METRIC_LABELS[drill.metric] ?? drill.metric}`;
  }, [drill]);

  return (
    <>
      <PageHeader
        objectName="风险总览"
        objectCode="RISK-TRENDS"
        title="风险总览"
        subtitle="按日统计新增（按首次触发时间计数）、关闭、重开与期末活跃；区分风险存量与本期新增；同日关闭再重开重开单列且期末只计一个活跃事件；各等级互斥且活跃之和等于期末活跃；点击趋势点按同一时窗同一指标下钻事件集。"
        dataTime={pageData?.as_of ? new Date(pageData.as_of).toLocaleString("zh-CN") : "待核验"}
        scope={session.orgId ? orgLabel(session.orgId) : "当前授权组织"}
        snapshot={pageData?.snapshot_id ? `${pageData.snapshot_id.slice(0, 8)}…` : "未发布"}
      />

      <FilterBar
        ariaLabel="风险总览筛选"
        onSubmit={() => {
          setApplied({ fromDate: draftFrom, toDate: draftTo, level: draftLevel });
          setDrill(null);
        }}
        onReset={() => {
          setDraftFrom("");
          setDraftTo("");
          setDraftLevel(undefined);
          setApplied({ fromDate: "", toDate: "" });
          setDrill(null);
        }}
      >
        <FilterField label="起始日期" htmlFor="risk-trend-from">
          <Input
            id="risk-trend-from"
            type="date"
            aria-label="起始日期"
            value={draftFrom}
            onChange={(event) => setDraftFrom(event.target.value)}
            style={{ minWidth: 160 }}
          />
        </FilterField>
        <FilterField label="截止日期" htmlFor="risk-trend-to">
          <Input
            id="risk-trend-to"
            type="date"
            aria-label="截止日期"
            value={draftTo}
            onChange={(event) => setDraftTo(event.target.value)}
            style={{ minWidth: 160 }}
          />
        </FilterField>
        <FilterField label="风险分级" htmlFor="risk-trend-level">
          <Select
            id="risk-trend-level"
            aria-label="风险分级"
            allowClear
            value={draftLevel}
            onChange={(value) => setDraftLevel(value)}
            placeholder="全部分级"
            style={{ minWidth: 130 }}
            options={Object.entries(LEVEL_LABELS).map(([value, info]) => ({
              value: Number(value),
              label: info.label,
            }))}
          />
        </FilterField>
      </FilterBar>

      {query.isLoading ? <LoadingState label="正在加载风险总览" /> : null}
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
          <div className="ns-grid" aria-label="风险总览汇总">
            <MetricCard title="期末活跃（最新一日）">
              <span className="ns-metric-value">{summary?.latest_active ?? 0}</span>
            </MetricCard>
            <MetricCard title="时窗新增（按首次触发）">
              <span className="ns-metric-value">{summary?.total_opened ?? 0}</span>
            </MetricCard>
            <MetricCard title="时窗关闭">
              <span className="ns-metric-value">{summary?.total_closed ?? 0}</span>
            </MetricCard>
            <MetricCard title="重开事件（单列）">
              <span className="ns-metric-value">{summary?.total_reopened ?? 0}</span>
            </MetricCard>
          </div>

          <Alert
            type="info"
            showIcon
            className="indicator-na-alert"
            title="风险总量口径"
            description={summary?.note ?? "前期产生且仍未关闭的风险进入存量但不算本期新增。"}
          />
          {summary ? (
            <Alert
              type={summary.level_sums_match ? "success" : "warning"}
              showIcon
              className="indicator-na-alert"
              title={
                summary.level_sums_match
                  ? "各等级互斥且活跃之和等于期末活跃"
                  : "各等级活跃之和与期末活跃不一致"
              }
              description={`时窗 ${summary.window_from} ～ ${summary.window_to}，共 ${summary.days} 天；时窗新增 ${summary.total_opened}，关闭 ${summary.total_closed}，重开 ${summary.total_reopened}，最新活跃 ${summary.latest_active}。`}
            />
          ) : null}

          <section className="ns-card order-group-card" aria-label="风险趋势图">
            <h2>风险趋势（点击活跃趋势点打开同一时窗同一指标事件集）</h2>
            {chart && dailyTotals.length > 0 ? (
              <div className="tracking-map-wrap">
                <svg
                  viewBox={`0 0 ${chart.width} ${chart.height}`}
                  className="tracking-map"
                  role="img"
                  aria-label="风险趋势折线图"
                >
                  <rect
                    x="0"
                    y="0"
                    width={chart.width}
                    height={chart.height}
                    rx="12"
                    fill="#F4F7F8"
                  />
                  <polyline
                    points={chart.series("total_opened")}
                    fill="none"
                    stroke="#2563EB"
                    strokeWidth="1.5"
                    opacity="0.6"
                  />
                  <polyline
                    points={chart.series("total_closed")}
                    fill="none"
                    stroke="#059669"
                    strokeWidth="1.5"
                    opacity="0.6"
                  />
                  <polyline
                    points={chart.series("total_reopened")}
                    fill="none"
                    stroke="#D97706"
                    strokeWidth="1.5"
                    opacity="0.6"
                  />
                  <polyline
                    points={chart.series("total_active")}
                    fill="none"
                    stroke="#0F3D3E"
                    strokeWidth="2.5"
                  />
                  {dailyTotals.map((entry, index) => {
                    const p = chart.point(index, entry.total_active);
                    return (
                      <g
                        key={entry.period}
                        role="button"
                        tabIndex={0}
                        aria-label={`查看 ${entry.period} 期末活跃 趋势点`}
                        style={{ cursor: "pointer" }}
                        onClick={() => setDrill({ period: entry.period, metric: "active" })}
                        onKeyDown={(event) => {
                          if (event.key === "Enter" || event.key === " ") {
                            event.preventDefault();
                            setDrill({ period: entry.period, metric: "active" });
                          }
                        }}
                      >
                        <circle cx={p.x} cy={p.y} r="4.5" fill="#0F3D3E" stroke="#fff" strokeWidth="1" />
                        <title>
                          {entry.period}：新增 {entry.total_opened} · 关闭 {entry.total_closed} ·
                          重开 {entry.total_reopened} · 期末活跃 {entry.total_active}
                        </title>
                      </g>
                    );
                  })}
                </svg>
              </div>
            ) : (
              <EmptyState title="当前时窗无趋势数据" description="调整起止日期或风险分级后重试。" />
            )}
            <div className="tracking-legend" aria-label="趋势图图例">
              <span><strong>图例：</strong></span>
              <span>期末活跃（深色实线，可点击趋势点）</span>
              <span>新增（蓝）</span>
              <span>关闭（绿）</span>
              <span>重开（橙）</span>
            </div>
          </section>

          <section aria-label="每日趋势汇总">
            <h2 style={{ fontSize: 16 }}>每日趋势（各等级合计；点击按钮下钻事件集）</h2>
            {dailyTotals.length === 0 ? (
              <EmptyState title="当前时窗无每日统计" description="请调整筛选条件。" />
            ) : (
              <DataTable<DailyRow>
                ariaLabel="每日风险趋势列表"
                columns={dailyColumns}
                rows={dailyTotals}
                total={dailyTotals.length}
                page={1}
                pageSize={30}
                onPageChange={() => undefined}
                loading={query.isFetching}
                onRowActivate={(row) => setDrill({ period: row.period, metric: "active" })}
                rowAriaLabel={(row) => `查看趋势 ${row.period}`}
                mobileFields={[
                  { key: "period", label: "日期", render: (row) => row.period },
                  {
                    key: "counts",
                    label: "新增 / 关闭 / 重开 / 活跃",
                    render: (row) =>
                      `${row.total_opened} / ${row.total_closed} / ${row.total_reopened} / ${row.total_active}`,
                  },
                ]}
              />
            )}
          </section>

          <section aria-label="分级互斥统计">
            <h2 style={{ fontSize: 16 }}>风险分级明细（各等级互斥，活跃之和等于期末活跃）</h2>
            {rows.length === 0 ? (
              <EmptyState title="当前时窗无分级统计" description="请调整筛选条件。" />
            ) : (
              <Table<TrendRow>
                rowKey="id"
                size="small"
                pagination={false}
                scroll={{ x: 680 }}
                columns={levelColumns}
                dataSource={rows}
                aria-label="风险分级明细表"
              />
            )}
          </section>
        </>
      ) : null}

      <DetailDrawer
        open={drill !== null}
        onClose={() => setDrill(null)}
        width={760}
        title={drillTitle}
        ariaLabel="趋势事件集"
      >
        {drill ? (
          <div className="ns-detail-stack">
            <Alert
              type="info"
              showIcon
              title={`同一时窗同一指标事件集：${METRIC_LABELS[drill.metric] ?? drill.metric} · ${drill.period}`}
              description={
                drillData
                  ? `时窗 ${drillData.window_from} ～ ${drillData.window_to}${
                      drillData.level ? ` · 等级 ${levelInfo(drillData.level).label}` : ""
                    } · 事件数 ${drillData.event_count}`
                  : "正在加载下钻事件集"
              }
            />
            {drillQuery.isLoading ? <LoadingState label="正在加载事件集" /> : null}
            {drillQuery.isError ? (
              <Alert type="error" showIcon title="加载事件集失败" description="请重试" />
            ) : null}
            {drillData ? (
              <>
                <Descriptions column={2} bordered size="small">
                  <Descriptions.Item label="日期">{drillData.period}</Descriptions.Item>
                  <Descriptions.Item label="指标">
                    {METRIC_LABELS[drillData.metric] ?? drillData.metric}
                  </Descriptions.Item>
                  <Descriptions.Item label="时窗起点">{drillData.window_from}</Descriptions.Item>
                  <Descriptions.Item label="时窗终点">{drillData.window_to}</Descriptions.Item>
                  <Descriptions.Item label="等级">
                    {drillData.level ? levelInfo(drillData.level).label : "全部分级"}
                  </Descriptions.Item>
                  <Descriptions.Item label="事件数">{drillData.event_count}</Descriptions.Item>
                </Descriptions>
                <Table<DrillEvent>
                  rowKey="id"
                  size="small"
                  pagination={false}
                  scroll={{ x: 820 }}
                  columns={drillEventColumns}
                  dataSource={drillData.events}
                  aria-label="下钻事件表"
                  locale={{ emptyText: "该时窗与指标下无事件" }}
                />
              </>
            ) : null}
          </div>
        ) : null}
      </DetailDrawer>
    </>
  );
}
