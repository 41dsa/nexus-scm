import { useMemo, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, Button, Input, Select, Table, Tag, message } from "antd";
import type { ColumnsType } from "antd/es/table";
import { useApi, useSession } from "../auth/SessionContext";
import { orgLabel } from "../app/orgLabels";
import { hasPermission } from "../app/permissions";
import { listQueryKey } from "../app/queryKeys";
import { createIntentKey } from "../api/client";
import type { Problem } from "../api/client";
import type { components } from "../api/contract";
import { PageHeader } from "../shared/PageHeader";
import { FilterBar, FilterField } from "../shared/FilterBar";
import { DataTable } from "../shared/DataTable";
import { DetailDrawer } from "../shared/DetailDrawer";
import { DateTimeText, MetricCard } from "../shared/Metric";
import { EmptyState, ErrorState, LoadingState } from "../shared/States";

type DashboardPageData = components["schemas"]["DashboardRowPage"];
type TrendBucket = components["schemas"]["DashboardTrendBucket"];
type RiskEvent = components["schemas"]["DashboardRiskEvent"];
type ExposureLine = components["schemas"]["DashboardExposureLine"];
type RegionBucket = components["schemas"]["DashboardRegionBucket"];
type TrendRow = TrendBucket & { id: string };

interface QueryFailure {
  ok: false;
  status: number;
  problem?: Problem;
}
interface QuerySuccess {
  ok: true;
  page: DashboardPageData;
  status: number;
}

const LEVEL_LABELS: Record<number, string> = {
  1: "低危",
  2: "中危",
  3: "高危",
  4: "严重",
};

const PERIOD_LABELS: Record<string, string> = {
  "7d": "近 7 天",
  "30d": "近 30 天",
};

export function DashboardPage() {
  const api = useApi();
  const session = useSession();
  const queryClient = useQueryClient();
  const [messageApi, contextHolder] = message.useMessage();
  const canRefresh = hasPermission(session.permissions, "dashboard.refresh");
  const [draftPeriod, setDraftPeriod] = useState("7d");
  const [draftCurrency, setDraftCurrency] = useState("CNY");
  const [applied, setApplied] = useState({ period: "7d", currency: "CNY" });
  const [refreshBusy, setRefreshBusy] = useState(false);
  const [severeOpen, setSevereOpen] = useState(false);

  const query = useQuery({
    queryKey: listQueryKey({
      resource: "dashboard",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: applied,
      cursor: null,
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && session.status === "authenticated"),
    queryFn: async (): Promise<QuerySuccess | QueryFailure> => {
      const result = await api.get("/dashboard", {
        query: { period: applied.period, currency: applied.currency },
      });
      if (result.error || !result.data) {
        return { ok: false, status: result.status, problem: result.error };
      }
      return { ok: true, page: result.data, status: result.status };
    },
  });

  const pageData = query.data?.ok ? query.data.page : null;
  const summary = pageData?.summary ?? null;
  const trends = useMemo<TrendRow[]>(
    () => (pageData?.trends ?? []).map((bucket) => ({ ...bucket, id: bucket.period })),
    [pageData],
  );
  const severeEvents = pageData?.severe_risk_events ?? [];
  const regions = pageData?.regions ?? [];
  const levelDistribution = pageData?.level_distribution ?? [];
  const exposureLines = pageData?.exposure_lines ?? [];
  const trendLast = trends.length > 0 ? trends[trends.length - 1] : null;

  const handleRefresh = async () => {
    if (!pageData?.snapshot_id || !summary?.business_day) {
      messageApi.error("缺少可重算的锁定快照");
      return;
    }
    setRefreshBusy(true);
    try {
      const result = await api.post("/dashboard/refresh", {
        body: { snapshot_id: pageData.snapshot_id, period: summary.business_day },
        idempotencyKey: createIntentKey(),
      });
      if (result.error || !result.data) {
        messageApi.error(result.error?.message ?? `重算失败（${result.status}）`);
        return;
      }
      const job = await api.get("/jobs/{job_id}", { path: { job_id: result.data.job_id } });
      const data = job.data as unknown as { state?: string; error?: { message?: string } } | undefined;
      if (!data) {
        messageApi.error(job.error?.message ?? "任务状态查询失败");
        return;
      }
      if (data.state === "failed") {
        messageApi.error(data.error?.message ?? "看板重算失败");
        return;
      }
      await queryClient.invalidateQueries({ queryKey: ["list", "dashboard"] });
      await query.refetch();
      messageApi.success("看板已按同一快照重算，各卡片共享快照号");
    } catch (error) {
      messageApi.error(error instanceof Error ? error.message : "重算失败，请稍后重试");
    } finally {
      setRefreshBusy(false);
    }
  };

  const trendColumns: ColumnsType<TrendRow> = useMemo(
    () => [
      { title: "业务日", dataIndex: "period", key: "period", width: 130 },
      { title: "新增事件", dataIndex: "opened", key: "opened", width: 110, align: "right" },
      { title: "关闭事件", dataIndex: "closed", key: "closed", width: 110, align: "right" },
      { title: "期末活跃存量", dataIndex: "active", key: "active", width: 130, align: "right" },
    ],
    [],
  );

  const regionColumns: ColumnsType<RegionBucket> = useMemo(
    () => [
      { title: "组织 / 地域", dataIndex: "region", key: "region", width: 160 },
      { title: "活动事件", dataIndex: "active_events", key: "active_events", width: 110, align: "right" },
      { title: "严重事件", dataIndex: "severe_events", key: "severe_events", width: 110, align: "right" },
      {
        title: "集团敞口",
        key: "exposure",
        width: 160,
        align: "right",
        render: (_: unknown, row) => `${row.exposure} ${row.currency}`,
      },
    ],
    [],
  );

  const exposureColumns: ColumnsType<ExposureLine> = useMemo(
    () => [
      { title: "销售订单", dataIndex: "order_no", key: "order_no", width: 180 },
      {
        title: "未交 / 风险 / 计入数量",
        key: "qty",
        width: 190,
        render: (_: unknown, row) => `${row.open_qty} / ${row.risk_qty} / ${row.covered_qty}`,
      },
      {
        title: "净单价 / 敞口",
        key: "amount",
        width: 170,
        align: "right",
        render: (_: unknown, row) => `${row.unit_price} → ${row.exposure} ${row.currency}`,
      },
      { title: "影响条数", dataIndex: "impact_count", key: "impact_count", width: 100, align: "right" },
      {
        title: "关联风险数（并集去重）",
        key: "risks",
        width: 160,
        render: (_: unknown, row) => `${row.risk_ids.length} 个风险`,
      },
    ],
    [],
  );

  const severeColumns: ColumnsType<RiskEvent> = useMemo(
    () => [
      { title: "事件指纹", dataIndex: "fingerprint", key: "fingerprint", width: 190 },
      {
        title: "等级",
        key: "level",
        width: 90,
        render: (_: unknown, row) => <Tag color="red">{LEVEL_LABELS[row.level] ?? row.level}</Tag>,
      },
      { title: "状态", dataIndex: "state", key: "state", width: 90 },
      {
        title: "检出于",
        dataIndex: "detected_at",
        key: "detected_at",
        width: 170,
        render: (value: string) => <DateTimeText value={value} />,
      },
      { title: "组织", key: "org", width: 150, render: (_: unknown, row) => row.org_id.slice(0, 8) },
    ],
    [],
  );

  return (
    <>
      {contextHolder}
      <PageHeader
        objectName="管理驾驶舱"
        objectCode="DASHBOARD"
        title="管理驾驶舱"
        subtitle="在同一锁定快照下汇总风险趋势、等级与地域分布、OTIF、活动/严重事件、受影响订单行和集团敞口；历史流量与当前存量分别标注；同一未交订单行被多个风险引用时按数量并集仅计一次；严重风险卡片可下钻到去重事件明细。"
        dataTime={pageData?.as_of ? new Date(pageData.as_of).toLocaleString("zh-CN") : "待核验"}
        scope={session.orgId ? orgLabel(session.orgId) : "当前授权组织"}
        snapshot={pageData?.snapshot_id ? `${pageData.snapshot_id.slice(0, 8)}…` : "未发布"}
        actions={
          canRefresh ? (
            <Button type="primary" loading={refreshBusy} onClick={() => void handleRefresh()}>
              重算看板
            </Button>
          ) : null
        }
      />

      <FilterBar
        ariaLabel="管理驾驶舱筛选"
        onSubmit={() => {
          setApplied({ period: draftPeriod, currency: draftCurrency.trim().toUpperCase() });
        }}
        onReset={() => {
          setDraftPeriod("7d");
          setDraftCurrency("CNY");
          setApplied({ period: "7d", currency: "CNY" });
        }}
      >
        <FilterField label="趋势窗口" htmlFor="dashboard-period">
          <Select
            id="dashboard-period"
            aria-label="趋势窗口"
            value={draftPeriod}
            onChange={(value) => setDraftPeriod(value)}
            style={{ minWidth: 150 }}
            options={[
              { value: "7d", label: "近 7 天" },
              { value: "30d", label: "近 30 天" },
            ]}
          />
        </FilterField>
        <FilterField label="汇总币种" htmlFor="dashboard-currency">
          <Input
            id="dashboard-currency"
            aria-label="汇总币种"
            value={draftCurrency}
            onChange={(event) => setDraftCurrency(event.target.value)}
            style={{ width: 110 }}
            maxLength={3}
          />
        </FilterField>
      </FilterBar>

      {query.isLoading ? <LoadingState label="正在加载管理驾驶舱" /> : null}
      {query.data && !query.data.ok ? (
        <ErrorState
          status={query.data.status}
          problem={query.data.problem}
          onRetry={() => void query.refetch()}
          onLogin={() => window.location.reload()}
        />
      ) : null}
      {pageData && summary ? (
        <>
          <div className="ns-grid" aria-label="管理驾驶舱卡片">
            <MetricCard title="OTIF（到期订单全部行按时齐套）">
              <span className="ns-metric-value">{summary.otif}</span>
            </MetricCard>
            <MetricCard title="活动风险事件">
              <span className="ns-metric-value">{summary.active_events}</span>
            </MetricCard>
            <MetricCard title="严重风险（点击下钻去重事件）">
              <Button
                type="link"
                style={{ padding: 0, fontSize: 24, fontWeight: 700 }}
                aria-label={`查看严重风险事件 ${summary.severe_events}`}
                onClick={() => setSevereOpen(true)}
              >
                {summary.severe_events}
              </Button>
            </MetricCard>
            <MetricCard title={`集团敞口（${summary.currency}）`}>
              <span className="ns-metric-value">{summary.group_exposure}</span>
            </MetricCard>
            <MetricCard title="受影响订单行（并集去重）">
              <span className="ns-metric-value">{summary.exposure_line_count}</span>
            </MetricCard>
          </div>

          <Alert
            type="info"
            showIcon
            className="indicator-na-alert"
            title={`统一快照与业务日：${summary.business_day} · 快照 ${summary.snapshot_id ?? pageData.snapshot_id ?? "—"} · ${summary.period_days} 天窗口 · ${summary.currency}`}
            description={summary.note}
          />

          <section aria-label="风险趋势">
            <h2 style={{ fontSize: 16 }}>
              风险趋势（{PERIOD_LABELS[applied.period] ?? `近 ${summary.period_days} 天`} · 期末活跃{" "}
              {trendLast?.active ?? summary.active_events}）
            </h2>
            {trends.length === 0 ? (
              <EmptyState title="暂无趋势分桶" description="请调整趋势窗口或币种。" />
            ) : (
              <DataTable<TrendRow>
                ariaLabel="趋势分桶表"
                columns={trendColumns}
                rows={trends}
                total={trends.length}
                page={1}
                pageSize={30}
                onPageChange={() => undefined}
                loading={query.isFetching}
                rowAriaLabel={(row) => `查看趋势分桶 ${row.period}`}
                mobileFields={[
                  { key: "period", label: "业务日", render: (row) => row.period },
                  {
                    key: "flow",
                    label: "历史流量（新增 / 关闭）",
                    render: (row) => `${row.opened} / ${row.closed}`,
                  },
                  {
                    key: "stock",
                    label: "期末存量",
                    render: (row) => String(row.active),
                  },
                ]}
              />
            )}
          </section>

          <section className="ns-card order-group-card" aria-label="等级与地理分布">
            <h2>等级分布与组织地域分布</h2>
            <div aria-label="等级分布" style={{ marginBottom: 12 }}>
              {levelDistribution.map((bucket) => (
                <Tag
                  key={bucket.level}
                  color={bucket.level >= 4 ? "red" : bucket.level === 3 ? "orange" : "blue"}
                  style={{ marginBottom: 6 }}
                >
                  {LEVEL_LABELS[bucket.level] ?? `等级 ${bucket.level}`}：{bucket.active_events} 个活动事件
                </Tag>
              ))}
            </div>
            <Table<RegionBucket>
              rowKey="org_id"
              size="small"
              pagination={false}
              scroll={{ x: 560 }}
              columns={regionColumns}
              dataSource={regions}
              aria-label="地域分布表"
            />
          </section>

          <section className="ns-card order-group-card" aria-label="集团敞口订单行">
            <h2>集团敞口订单行（同一订单行按风险数量并集仅计一次）</h2>
            <Table<ExposureLine>
              rowKey="line_id"
              size="small"
              pagination={false}
              scroll={{ x: 860 }}
              columns={exposureColumns}
              dataSource={exposureLines}
              aria-label="集团敞口订单行表"
              locale={{ emptyText: "当前快照与币种下无风险敞口订单行" }}
            />
          </section>
        </>
      ) : null}

      <DetailDrawer
        open={severeOpen}
        onClose={() => setSevereOpen(false)}
        width={720}
        title="严重风险事件明细"
        ariaLabel="严重风险事件明细"
      >
        <div className="ns-detail-stack">
          <Alert
            type="error"
            showIcon
            title={`严重风险卡片计数 ${summary?.severe_events ?? 0} 与下钻事件去重数 ${severeEvents.length} 一致`}
            description="下钻使用与卡片相同的锁定快照、未关闭条件与事件去重口径。"
          />
          <Table<RiskEvent>
            rowKey="id"
            size="small"
            pagination={false}
            scroll={{ x: 700 }}
            columns={severeColumns}
            dataSource={severeEvents}
            aria-label="严重风险事件表"
            locale={{ emptyText: "当前快照下无严重风险事件" }}
          />
        </div>
      </DetailDrawer>
    </>
  );
}
