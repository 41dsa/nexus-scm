import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Alert, Button, Descriptions, Input, Modal, message } from "antd";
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

type EfficiencyRow = components["schemas"]["EfficiencyRow"];
type EfficiencyPage = components["schemas"]["EfficiencyRowPage"];

interface QueryFailure {
  ok: false;
  status: number;
  problem?: Problem;
}
interface QuerySuccess {
  ok: true;
  page: EfficiencyPage;
  status: number;
}

function hoursText(value?: string): string {
  if (value === undefined) return "—";
  return `${value} 小时`;
}

function minutesText(value?: string): string {
  if (value === undefined) return "—";
  return `${value} 分钟`;
}

export function EfficiencyPage() {
  const api = useApi();
  const session = useSession();
  const [messageApi, contextHolder] = message.useMessage();
  const canCompare = hasPermission(session.permissions, "efficiency.compare");

  const [draftCohort, setDraftCohort] = useState("");
  const [draftPeriod, setDraftPeriod] = useState("");
  const [applied, setApplied] = useState({ cohort: "", period: "" });
  const [cursors, setCursors] = useState<(string | undefined)[]>([undefined]);
  const [cursorIndex, setCursorIndex] = useState(0);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);

  const [compareOpen, setCompareOpen] = useState(false);
  const [compareCohort, setCompareCohort] = useState("");
  const [compareBaselinePeriod, setCompareBaselinePeriod] = useState("2026-09-01");
  const [comparePeriod, setComparePeriod] = useState("2026-12-01");
  const [compareTrend, setCompareTrend] = useState("0");
  const [compareError, setCompareError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const currentCursor = cursors[cursorIndex];
  const query = useQuery({
    queryKey: listQueryKey({
      resource: "efficiency",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: applied,
      cursor: currentCursor ?? null,
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && session.status === "authenticated"),
    queryFn: async (): Promise<QuerySuccess | QueryFailure> => {
      const result = await api.get("/efficiency", {
        query: {
          cohort: applied.cohort.trim() || undefined,
          period: applied.period || undefined,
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

  const openCompareModal = () => {
    setCompareCohort(applied.cohort || "");
    setCompareBaselinePeriod("2026-09-01");
    setComparePeriod("2026-12-01");
    setCompareTrend("0");
    setCompareError(null);
    setCompareOpen(true);
  };

  const handleCompare = async () => {
    if (!pageData?.snapshot_id) {
      setCompareError("当前没有可用封存快照，无法执行工时对比");
      return;
    }
    if (!compareCohort.trim()) {
      setCompareError("请填写可比任务组");
      return;
    }
    if (!compareBaselinePeriod || !comparePeriod) {
      setCompareError("请填写基准期与观察期");
      return;
    }
    setBusy(true);
    setCompareError(null);
    try {
      const result = await api.post("/efficiency/compare", {
        body: {
          snapshot_id: pageData.snapshot_id,
          cohort: compareCohort.trim(),
          baseline_period: compareBaselinePeriod,
          period: comparePeriod,
          trend: compareTrend.trim() || "0",
        } as components["schemas"]["EfficiencyCompareInput"],
        idempotencyKey: createIntentKey(),
      });
      if (result.error || !result.data) {
        setCompareError(result.error?.message ?? `对比失败（${result.status}）`);
        return;
      }
      setCompareOpen(false);
      setCursors([undefined]);
      setCursorIndex(0);
      await query.refetch();
      messageApi.success("工时对比已完成：已按共同趋势修正并折算释放工时（不折算现金）");
    } catch (error) {
      setCompareError(error instanceof Error ? error.message : "对比失败，请稍后重试");
    } finally {
      setBusy(false);
    }
  };

  const columns: ColumnsType<EfficiencyRow> = useMemo(
    () => [
      {
        title: "可比任务组",
        dataIndex: "cohort",
        key: "cohort",
        width: 140,
      },
      {
        title: "基准期 → 观察期",
        key: "periods",
        width: 190,
        render: (_: unknown, row) => (
          <span>
            {row.baseline_period ?? "—"} → {row.period ?? "—"}
          </span>
        ),
      },
      {
        title: "单位人工分钟（基准 → 实际）",
        key: "minutes",
        width: 210,
        render: (_: unknown, row) => (
          <div>
            <div>
              {minutesText(row.baseline_minutes)} → {minutesText(row.actual_minutes)}
            </div>
            <div className="indicator-hint">
              等待时长另记：基准{" "}
              {row.baseline_wait_minutes !== undefined
                ? `${row.baseline_wait_minutes} 分`
                : "未记录"}{" "}
              / 实际{" "}
              {row.actual_wait_minutes !== undefined
                ? `${row.actual_wait_minutes} 分`
                : "未记录"}
            </div>
          </div>
        ),
      },
      {
        title: "完成量",
        dataIndex: "volume",
        key: "volume",
        width: 90,
        align: "right",
      },
      {
        title: "共同趋势修正",
        dataIndex: "trend",
        key: "trend",
        width: 110,
        align: "right",
        render: (value?: string) => minutesText(value),
      },
      {
        title: "调整前工时",
        dataIndex: "unadjusted_hours",
        key: "unadjusted_hours",
        width: 130,
        align: "right",
        render: (value?: string) => hoursText(value),
      },
      {
        title: "调整后释放工时",
        dataIndex: "adjusted_hours",
        key: "adjusted_hours",
        width: 150,
        align: "right",
        render: (value?: string) => {
          const numeric = Number(value);
          return (
            <span style={{ color: Number.isFinite(numeric) && numeric < 0 ? "#B42336" : undefined }}>
              {hoursText(value)}
            </span>
          );
        },
      },
    ],
    [],
  );

  const selectedAdjusted = selected ? Number(selected.adjusted_hours) : 0;

  return (
    <>
      {contextHolder}
      <PageHeader
        objectName="效率分析"
        objectCode="EFFICIENCY"
        title="效率分析"
        subtitle="按相同任务类型与难度锁定可比任务组；人工时间与等待时间分开，应用对照组共同趋势修正后，以单位分钟差 × 完成量 ÷ 60 折算年度释放工时。"
        dataTime={pageData?.as_of ? new Date(pageData.as_of).toLocaleString("zh-CN") : "待核验"}
        scope={session.orgId ? orgLabel(session.orgId) : "当前授权组织"}
        snapshot={pageData?.snapshot_id ? `${pageData.snapshot_id.slice(0, 8)}…` : "未发布"}
        actions={
          canCompare ? (
            <Button type="primary" onClick={openCompareModal}>
              工时对比
            </Button>
          ) : null
        }
      />

      <FilterBar
        ariaLabel="效率分析筛选"
        onSubmit={() => {
          setApplied({ cohort: draftCohort.trim(), period: draftPeriod });
          setCursors([undefined]);
          setCursorIndex(0);
        }}
        onReset={() => {
          setDraftCohort("");
          setDraftPeriod("");
          setApplied({ cohort: "", period: "" });
          setCursors([undefined]);
          setCursorIndex(0);
        }}
      >
        <FilterField label="可比任务组" htmlFor="efficiency-cohort">
          <Input
            id="efficiency-cohort"
            aria-label="可比任务组"
            value={draftCohort}
            onChange={(event) => setDraftCohort(event.target.value)}
            placeholder="如 异常分析"
            allowClear
            style={{ minWidth: 190 }}
          />
        </FilterField>
        <FilterField label="观察期" htmlFor="efficiency-period">
          <Input
            id="efficiency-period"
            type="date"
            aria-label="观察期"
            value={draftPeriod}
            onChange={(event) => setDraftPeriod(event.target.value)}
            style={{ minWidth: 160 }}
          />
        </FilterField>
      </FilterBar>

      {query.isLoading ? <LoadingState label="正在加载效率分析" /> : null}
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
          <Alert
            type="info"
            showIcon
            className="indicator-na-alert"
            title={summary?.note ?? "释放工时仅计入人工产能，不直接折算现金收益。"}
            description="等待审批时长单列，不计入人工工时节省。"
          />
          <div className="ns-grid" aria-label="效率分析汇总">
            <MetricCard title="调整后净释放工时">
              <span className="ns-metric-value">{hoursText(summary?.total_adjusted_hours ?? "0")}</span>
            </MetricCard>
            <MetricCard title="调整前差异工时">
              <span className="ns-metric-value">{hoursText(summary?.total_unadjusted_hours ?? "0")}</span>
            </MetricCard>
            <MetricCard title="可比任务完成量">
              <span className="ns-metric-value">{summary?.total_volume ?? "0"}</span>
            </MetricCard>
            <MetricCard title="对比条目 / 负改善">
              <span className="ns-metric-value">
                {summary?.row_count ?? 0} / {summary?.negative_rows ?? 0}
              </span>
            </MetricCard>
          </div>

          {rows.length === 0 ? (
            <EmptyState
              title="当前条件下无效率对比结果"
              description="可调整可比任务组或观察期筛选，或点击工时对比录入新的比较。"
              onClear={() => {
                setDraftCohort("");
                setDraftPeriod("");
                setApplied({ cohort: "", period: "" });
                setCursors([undefined]);
                setCursorIndex(0);
              }}
            />
          ) : (
            <DataTable<EfficiencyRow>
              ariaLabel="效率分析列表"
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
              rowAriaLabel={(row) => `查看效率对比 ${row.cohort}`}
              mobileFields={[
                { key: "cohort", label: "可比任务组", render: (row) => row.cohort },
                {
                  key: "minutes",
                  label: "单位人工分钟",
                  render: (row) => `${row.baseline_minutes} → ${row.actual_minutes}`,
                },
                { key: "volume", label: "完成量", render: (row) => row.volume ?? "—" },
                {
                  key: "adjusted_hours",
                  label: "调整后释放工时",
                  render: (row) => hoursText(row.adjusted_hours),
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
        width={660}
        title={selected ? `效率对比 ${selected.cohort}` : "效率对比详情"}
        ariaLabel="效率对比详情"
      >
        {selected ? (
          <div className="ns-detail-stack">
            {selectedAdjusted < 0 ? (
              <Alert
                type="error"
                showIcon
                title="负改善：释放工时为负，已如实保留"
                description="实际单位人工耗时高于基线（扣除共同趋势后仍为负），释放工时按负值保留，不截断为零，也不折算现金。"
              />
            ) : selectedAdjusted === 0 ? (
              <Alert
                type="info"
                showIcon
                title="单位人工耗时与共同趋势相抵，不产生节省工时"
                description="即使任务量下降，只要单位人工耗时不变，调整后单位改善为 0，释放工时为 0。"
              />
            ) : null}
            <Alert
              type="info"
              showIcon
              title="仅展示人工产能释放，不折算现金收益"
              description="等待时间单独列示、不计入人工工时节省；释放工时仅在同类任务人工耗时改善且扣除对照趋势后展示。"
            />
            <Descriptions column={1} bordered size="small">
              <Descriptions.Item label="可比任务组">{selected.cohort}</Descriptions.Item>
              <Descriptions.Item label="基准期 → 观察期">
                {selected.baseline_period ?? "—"} → {selected.period ?? "—"}
              </Descriptions.Item>
              <Descriptions.Item label="基准单位人工分钟">
                {minutesText(selected.baseline_minutes)}
              </Descriptions.Item>
              <Descriptions.Item label="实际单位人工分钟">
                {minutesText(selected.actual_minutes)}
              </Descriptions.Item>
              <Descriptions.Item label="等待时间（基准 / 实际，另记）">
                基准{" "}
                {selected.baseline_wait_minutes !== undefined
                  ? minutesText(selected.baseline_wait_minutes)
                  : "未记录"}{" "}
                / 实际{" "}
                {selected.actual_wait_minutes !== undefined
                  ? minutesText(selected.actual_wait_minutes)
                  : "未记录"}
              </Descriptions.Item>
              <Descriptions.Item label="基准任务量 / 观察期完成量">
                {selected.baseline_volume ?? "—"} / {selected.volume ?? "—"}
              </Descriptions.Item>
              <Descriptions.Item label="共同趋势修正">
                {minutesText(selected.trend)}
              </Descriptions.Item>
              <Descriptions.Item label="调整后单位改善">
                {minutesText(selected.adjusted_minutes)}
              </Descriptions.Item>
              <Descriptions.Item label="调整前工时">
                {hoursText(selected.unadjusted_hours)}
              </Descriptions.Item>
              <Descriptions.Item label="调整后释放工时">
                {hoursText(selected.adjusted_hours)}
              </Descriptions.Item>
              <Descriptions.Item label="计算公式">
                <code className="ns-digest">{selected.formula}</code>
              </Descriptions.Item>
              <Descriptions.Item label="等待时间是否计入">
                {selected.wait_included ? "是" : "否（单独列示）"}
              </Descriptions.Item>
              <Descriptions.Item label="现金折算">
                {selected.cash_conversion ? "是" : "否（仅人工产能释放）"}
              </Descriptions.Item>
              <Descriptions.Item label="释放工时台账">
                {selected.benefit_id
                  ? `已登记价值事件 ${selected.benefit_id.slice(0, 8)}…`
                  : "零或负改善不登记非负工时台账"}
              </Descriptions.Item>
              <Descriptions.Item label="内容摘要">
                <code className="ns-digest">{selected.digest}</code>
              </Descriptions.Item>
              <Descriptions.Item label="生成时间">
                {selected.created_at ? <DateTimeText value={selected.created_at} /> : "—"}
              </Descriptions.Item>
            </Descriptions>
          </div>
        ) : null}
      </DetailDrawer>

      <Modal
        open={compareOpen}
        title="工时对比"
        onCancel={() => setCompareOpen(false)}
        onOk={() => void handleCompare()}
        okText="确认对比"
        cancelText="取消"
        confirmLoading={busy}
        destroyOnHidden
      >
        <div className="policy-form">
          {compareError ? (
            <Alert type="error" showIcon title="对比失败" description={compareError} />
          ) : null}
          <Alert
            type="info"
            showIcon
            title="可比口径"
            description="仅比较相同任务类型、难度与时间窗口的分组；基准与观察期人工分钟均取自同快照，等待时间不纳入节省。"
          />
          <div className="policy-form-grid">
            <label htmlFor="efficiency-compare-cohort">可比任务组</label>
            <Input
              id="efficiency-compare-cohort"
              aria-label="可比任务组"
              value={compareCohort}
              onChange={(event) => setCompareCohort(event.target.value)}
              placeholder="如 异常分析"
            />
            <label htmlFor="efficiency-compare-baseline">基准期</label>
            <Input
              id="efficiency-compare-baseline"
              type="date"
              aria-label="基准期"
              value={compareBaselinePeriod}
              onChange={(event) => setCompareBaselinePeriod(event.target.value)}
            />
            <label htmlFor="efficiency-compare-period">观察期</label>
            <Input
              id="efficiency-compare-period"
              type="date"
              aria-label="观察期"
              value={comparePeriod}
              onChange={(event) => setComparePeriod(event.target.value)}
            />
            <label htmlFor="efficiency-compare-trend">共同趋势修正（分钟）</label>
            <Input
              id="efficiency-compare-trend"
              aria-label="共同趋势修正"
              value={compareTrend}
              onChange={(event) => setCompareTrend(event.target.value)}
              placeholder="对照组同期单位人工分钟改善"
            />
          </div>
        </div>
      </Modal>
    </>
  );
}
