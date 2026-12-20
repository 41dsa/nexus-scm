import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Alert, Descriptions, Input, Select, Table } from "antd";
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
import { MetricCard } from "../shared/Metric";
import { EmptyState, ErrorState, LoadingState } from "../shared/States";

type ReturnRow = components["schemas"]["ReturnsRow"];
type ReturnPageData = components["schemas"]["ReturnsRowPage"];
type ReturnCashflow = components["schemas"]["ReturnCashflow"];
type ReturnScenario = components["schemas"]["ReturnScenario"];

interface QueryFailure {
  ok: false;
  status: number;
  problem?: Problem;
}
interface QuerySuccess {
  ok: true;
  page: ReturnPageData;
  status: number;
}

function roiText(row: ReturnRow): string {
  if (row.roi === undefined) return "不适用";
  return `${row.roi}%`;
}

function paybackText(row: { payback_months?: string; payback_applicable?: boolean }): string {
  if (row.payback_months === undefined) return "不适用";
  return `${row.payback_months} 个月`;
}

export function ReturnsPage() {
  const api = useApi();
  const session = useSession();
  const [draftPeriod, setDraftPeriod] = useState("");
  const [draftCurrency, setDraftCurrency] = useState("CNY");
  const [draftRealization, setDraftRealization] = useState("");
  const [draftOneTime, setDraftOneTime] = useState("");
  const [draftRecurring, setDraftRecurring] = useState("");
  const [applied, setApplied] = useState<{
    period: string;
    currency: string;
    realization: string;
    scenarioOneTime: string;
    scenarioRecurring: string;
  }>({
    period: "",
    currency: "CNY",
    realization: "",
    scenarioOneTime: "",
    scenarioRecurring: "",
  });
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);

  const query = useQuery({
    queryKey: listQueryKey({
      resource: "returns",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: applied,
      cursor: null,
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && session.status === "authenticated"),
    queryFn: async (): Promise<QuerySuccess | QueryFailure> => {
      const result = await api.get("/returns", {
        query: {
          period: applied.period || undefined,
          currency: applied.currency || "CNY",
          realization: applied.realization.trim() || undefined,
          scenario_one_time: applied.scenarioOneTime.trim() || undefined,
          scenario_recurring: applied.scenarioRecurring.trim() || undefined,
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

  const columns: ColumnsType<ReturnRow> = useMemo(
    () => [
      {
        title: "项目 / 期间",
        key: "project",
        width: 170,
        render: (_: unknown, row) => (
          <div>
            <div>{row.project_name ?? row.project}</div>
            <div className="indicator-hint">
              {(row.periods ?? []).length > 0 ? (row.periods ?? []).join("、") : row.period}
            </div>
          </div>
        ),
      },
      {
        title: "总投入（一次性 / 持续）",
        key: "investment",
        width: 170,
        align: "right",
        render: (_: unknown, row) => (
          <div>
            <div>
              {row.investment} {row.currency}
            </div>
            <div className="indicator-hint">
              {row.one_time_cost} / {row.recurring_cost}
            </div>
          </div>
        ),
      },
      {
        title: "确认直接节省",
        key: "realized",
        width: 135,
        align: "right",
        render: (_: unknown, row) => {
          const numeric = Number(row.realized_actual ?? row.realized);
          return (
            <div>
              <span style={{ color: Number.isFinite(numeric) && numeric < 0 ? "#B42336" : undefined }}>
                {row.realized_actual ?? row.realized} {row.currency}
              </span>
              <div className="indicator-hint">{row.direct_benefit_count ?? 0} 笔确认</div>
            </div>
          );
        },
      },
      {
        title: "实际 ROI",
        key: "roi",
        width: 115,
        align: "right",
        render: (_: unknown, row) => {
          const numeric = row.roi !== undefined ? Number(row.roi) : undefined;
          return (
            <div>
              <span
                style={{
                  color: numeric !== undefined && numeric < 0 ? "#B42336" : undefined,
                  fontWeight: 600,
                }}
              >
                {roiText(row)}
              </span>
              {row.missing_rate ? <div className="indicator-hint">缺汇率，未完整计算</div> : null}
              {!row.roi_applicable && !row.missing_rate ? (
                <div className="indicator-hint">投入为零不适用</div>
              ) : null}
            </div>
          );
        },
      },
      {
        title: "回收期",
        key: "payback",
        width: 125,
        render: (_: unknown, row) => (
          <div>
            <div>{paybackText(row)}</div>
            <div className="indicator-hint">
              {row.payback_applicable ? "首次覆盖投入月份" : row.payback_note}
            </div>
          </div>
        ),
      },
      {
        title: "估算避免损失（独立）",
        key: "estimated",
        width: 150,
        align: "right",
        render: (_: unknown, row) => (
          <div>
            <div>
              {row.estimated_avoided_loss} {row.currency}
            </div>
            <div className="indicator-hint">不进入确认 ROI</div>
          </div>
        ),
      },
      {
        title: "情景试算",
        key: "scenario",
        width: 160,
        render: (_: unknown, row) => {
          const scenario = row.scenario;
          if (!scenario) return "—";
          return (
            <div>
              <div>
                投入 {scenario.investment} · 兑现 {scenario.realized}
              </div>
              <div className="indicator-hint">
                ROI {scenario.roi !== undefined ? `${scenario.roi}%` : "不适用"} · 回收期{" "}
                {scenario.payback_months !== undefined
                  ? `${scenario.payback_months} 个月`
                  : "不适用"}
              </div>
            </div>
          );
        },
      },
    ],
    [],
  );

  const cashflowColumns: ColumnsType<ReturnCashflow> = useMemo(
    () => [
      { title: "月份", dataIndex: "period", key: "period", width: 130 },
      {
        title: "当月净现金流",
        dataIndex: "net_cashflow",
        key: "net_cashflow",
        width: 150,
        align: "right",
      },
      {
        title: "累计净现金流（初始投资记负）",
        dataIndex: "cumulative",
        key: "cumulative",
        width: 220,
        align: "right",
      },
    ],
    [],
  );


  const scenarioRows = useMemo(() => {
    if (!selected?.scenario) return [];
    const s: ReturnScenario = selected.scenario;
    return [
      {
        key: "investment",
        label: "投入合计（一次性 / 持续）",
        actual: `${selected.investment}（${selected.one_time_cost} / ${selected.recurring_cost}）`,
        scenario: `${s.investment}（${s.one_time_cost} / ${s.recurring_cost}）`,
      },
      {
        key: "realized",
        label: "确认直接节省（兑现率）",
        actual: `${selected.realized_actual ?? selected.realized}`,
        scenario: `${s.realized}（兑现率 ${s.realization}）`,
      },
      {
        key: "roi",
        label: "ROI",
        actual: selected.roi !== undefined ? `${selected.roi}%` : selected.roi_note ?? "不适用",
        scenario: s.roi !== undefined ? `${s.roi}%` : s.roi_note ?? "不适用",
      },
      {
        key: "payback",
        label: "回收期",
        actual: selected.payback_months !== undefined ? `${selected.payback_months} 个月` : selected.payback_note ?? "不适用",
        scenario:
          s.payback_months !== undefined ? `${s.payback_months} 个月` : s.payback_note ?? "不适用",
      },
    ];
  }, [selected]);

  const summaryRoi =
    summary?.roi_applicable && summary.roi !== undefined ? `${summary.roi}%` : "不适用";

  return (
    <>
      <PageHeader
        objectName="ROI分析"
        objectCode="RETURNS"
        title="ROI分析"
        subtitle="按期汇总一次性与经常性投入；确认直接节省净额进入实际 ROI，估算避免损失独立展示；回收期按逐月净现金流首次覆盖投入月份测算；兑现率与情景投入仅作隔离试算；投入为零 ROI 不适用，非正净流入不显示虚假回收期。"
        dataTime={pageData?.as_of ? new Date(pageData.as_of).toLocaleString("zh-CN") : "待核验"}
        scope={session.orgId ? orgLabel(session.orgId) : "当前授权组织"}
        snapshot={pageData?.snapshot_id ? `${pageData.snapshot_id.slice(0, 8)}…` : "未发布"}
      />

      <FilterBar
        ariaLabel="ROI分析筛选"
        onSubmit={() => {
          setApplied({
            period: draftPeriod,
            currency: draftCurrency || "CNY",
            realization: draftRealization.trim(),
            scenarioOneTime: draftOneTime.trim(),
            scenarioRecurring: draftRecurring.trim(),
          });
          setSelectedId(null);
        }}
        onReset={() => {
          setDraftPeriod("");
          setDraftCurrency("CNY");
          setDraftRealization("");
          setDraftOneTime("");
          setDraftRecurring("");
          setApplied({
            period: "",
            currency: "CNY",
            realization: "",
            scenarioOneTime: "",
            scenarioRecurring: "",
          });
          setSelectedId(null);
        }}
      >
        <FilterField label="会计期" htmlFor="returns-period">
          <Input
            id="returns-period"
            type="date"
            aria-label="会计期"
            value={draftPeriod}
            onChange={(event) => setDraftPeriod(event.target.value)}
            style={{ minWidth: 160 }}
          />
        </FilterField>
        <FilterField label="报告币种" htmlFor="returns-currency">
          <Select
            id="returns-currency"
            aria-label="报告币种"
            value={draftCurrency}
            onChange={(value) => setDraftCurrency(value)}
            style={{ minWidth: 120 }}
            options={["CNY", "USD", "EUR"].map((code) => ({ value: code, label: code }))}
          />
        </FilterField>
        <FilterField label="兑现率（0~1）" htmlFor="returns-realization">
          <Input
            id="returns-realization"
            aria-label="兑现率"
            value={draftRealization}
            onChange={(event) => setDraftRealization(event.target.value)}
            placeholder="如 0.8"
            style={{ minWidth: 130 }}
          />
        </FilterField>
        <FilterField label="情景一次性费用" htmlFor="returns-scenario-one">
          <Input
            id="returns-scenario-one"
            aria-label="情景一次性费用"
            value={draftOneTime}
            onChange={(event) => setDraftOneTime(event.target.value)}
            placeholder="不填按实际"
            style={{ minWidth: 140 }}
          />
        </FilterField>
        <FilterField label="情景持续成本" htmlFor="returns-scenario-rec">
          <Input
            id="returns-scenario-rec"
            aria-label="情景持续成本"
            value={draftRecurring}
            onChange={(event) => setDraftRecurring(event.target.value)}
            placeholder="不填按实际"
            style={{ minWidth: 140 }}
          />
        </FilterField>
      </FilterBar>

      {query.isLoading ? <LoadingState label="正在加载 ROI 分析" /> : null}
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
          <div className="ns-grid" aria-label="ROI分析汇总">
            <MetricCard title="项目数 / 报告币种">
              <span className="ns-metric-value">
                {summary?.project_count ?? rows.length} / {summary?.currency ?? "CNY"}
              </span>
            </MetricCard>
            <MetricCard title="投入合计 / 确认直接节省">
              <span className="ns-metric-value">
                {summary?.total_investment ?? "0"} / {summary?.total_realized ?? "0"}
              </span>
            </MetricCard>
            <MetricCard title="组合 ROI">
              <span className="ns-metric-value">{summaryRoi}</span>
            </MetricCard>
            <MetricCard title="估算避免损失（独立）">
              <span className="ns-metric-value">
                {summary?.total_estimated_avoided_loss ?? "0"}
              </span>
            </MetricCard>
          </div>

          <Alert
            type="info"
            showIcon
            className="indicator-na-alert"
            title="ROI 口径与边界"
            description={
              summary?.note ??
              "确认直接节省进入 ROI；估算避免损失独立展示不进入 ROI；投入为零 ROI 不适用；非正净流入不显示虚假回收期；情景试算不改变真实台账。"
            }
          />
          {summary && !summary.roi_applicable ? (
            <Alert
              type="warning"
              showIcon
              className="indicator-na-alert"
              title="组合 ROI 不适用或存在不完整数据"
              description={summary.roi_note}
            />
          ) : null}

          {rows.length === 0 ? (
            <EmptyState
              title="当前条件下无 ROI 项目"
              description="可调整会计期或报告币种后重试。"
              onClear={() => {
                setDraftPeriod("");
                setDraftCurrency("CNY");
                setDraftRealization("");
                setDraftOneTime("");
                setDraftRecurring("");
                setApplied({
                  period: "",
                  currency: "CNY",
                  realization: "",
                  scenarioOneTime: "",
                  scenarioRecurring: "",
                });
              }}
            />
          ) : (
            <DataTable<ReturnRow>
              ariaLabel="ROI项目列表"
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
              rowAriaLabel={(row) => `查看项目回报 ${row.project_name ?? row.project}`}
              mobileFields={[
                {
                  key: "project",
                  label: "项目",
                  render: (row) => row.project_name ?? row.project,
                },
                {
                  key: "investment",
                  label: "投入",
                  render: (row) => `${row.investment} ${row.currency}`,
                },
                {
                  key: "realized",
                  label: "确认直接节省",
                  render: (row) => `${row.realized_actual ?? row.realized} ${row.currency}`,
                },
                {
                  key: "roi",
                  label: "ROI / 回收期",
                  render: (row) => `${roiText(row)} / ${paybackText(row)}`,
                },
              ]}
            />
          )}
        </>
      ) : null}

      <DetailDrawer
        open={drawerOpen}
        onClose={() => setDrawerOpen(false)}
        width={780}
        title={selected ? `项目回报 ${selected.project_name ?? selected.project}` : "项目回报详情"}
        ariaLabel="项目回报详情"
      >
        {selected ? (
          <div className="ns-detail-stack">
            {selected.missing_rate ? (
              <Alert
                type="warning"
                showIcon
                title="缺少授权汇率：未给出完整 ROI 与回收期"
                description={`缺少 ${(selected.missing_rate_currencies ?? []).join("、")} 到 ${selected.currency} 的快照汇率，不按 1:1 折算。`}
              />
            ) : null}
            {!selected.roi_applicable && !selected.missing_rate ? (
              <Alert
                type="info"
                showIcon
                title="ROI 不适用"
                description={selected.roi_note}
              />
            ) : null}
            {!selected.payback_applicable ? (
              <Alert
                type="info"
                showIcon
                title="回收期不适用：不显示虚假回收期"
                description={selected.payback_note}
              />
            ) : null}
            <Descriptions column={1} bordered size="small">
              <Descriptions.Item label="项目 / 版本">
                {selected.project_name ?? selected.project} · v{selected.row_ver}
              </Descriptions.Item>
              <Descriptions.Item label="期间">
                {(selected.periods ?? []).join("、") || selected.period}
              </Descriptions.Item>
              <Descriptions.Item label="报告币种 / 汇率日">
                {selected.currency} / {selected.fx_rate_day ?? "—"}
              </Descriptions.Item>
              <Descriptions.Item label="总投入（一次性 / 持续）">
                {selected.investment} {selected.currency}（{selected.one_time_cost} /{" "}
                {selected.recurring_cost}）
              </Descriptions.Item>
              <Descriptions.Item label="确认直接节省">
                {selected.realized_actual ?? selected.realized} {selected.currency}（
                {selected.direct_benefit_count ?? 0} 笔，负值保留）
              </Descriptions.Item>
              <Descriptions.Item label="净收益 / ROI">
                {selected.net_income ?? "—"} {selected.currency} ·{" "}
                {selected.roi !== undefined ? `${selected.roi}%` : "不适用"}
                {selected.roi_note ? `（${selected.roi_note}）` : ""}
              </Descriptions.Item>
              <Descriptions.Item label="回收期">
                {selected.payback_months !== undefined
                  ? `${selected.payback_months} 个月（${selected.payback_note}）`
                  : `不适用（${selected.payback_note}）`}
              </Descriptions.Item>
              <Descriptions.Item label="估算避免损失（独立，不进入 ROI）">
                {selected.estimated_avoided_loss} {selected.currency}（
                {selected.estimated_benefit_count ?? 0} 笔）
              </Descriptions.Item>
              <Descriptions.Item label="内容摘要">
                <code className="ns-digest">{selected.digest}</code>
              </Descriptions.Item>
            </Descriptions>

            <section className="ns-card order-group-card" aria-label="情景试算">
              <h2>情景试算（隔离假设：不改变真实收益台账与项目投入）</h2>
              <Alert
                type="info"
                showIcon
                title="实际台账与假设试算隔离"
                description={selected.scenario?.note ?? "情景试算不写库，不改变实际字段"}
              />
              <Table<{ key: string; label: string; actual: string; scenario: string }>
                rowKey="key"
                size="small"
                pagination={false}
                scroll={{ x: 560 }}
                columns={[
                  { title: "项目", dataIndex: "label", key: "label", width: 180 },
                  { title: "实际值（台账）", dataIndex: "actual", key: "actual", width: 180 },
                  {
                    title: "情景试算（假设）",
                    dataIndex: "scenario",
                    key: "scenario",
                  },
                ]}
                dataSource={scenarioRows}
                aria-label="情景试算对比表"
              />
            </section>

            <section className="ns-card order-group-card" aria-label="逐月净现金流">
              <h2>逐月净现金流（实际月末，初始投资记负）</h2>
              <Table<ReturnCashflow>
                rowKey="period"
                size="small"
                pagination={false}
                scroll={{ x: 520 }}
                columns={cashflowColumns}
                dataSource={selected.monthly_cashflows ?? []}
                aria-label="逐月净现金流表"
                locale={{ emptyText: "无逐月净现金流数据，不测算回收期" }}
              />
            </section>
          </div>
        ) : null}
      </DetailDrawer>
    </>
  );
}
