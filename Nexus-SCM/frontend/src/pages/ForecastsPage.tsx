import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Alert, Button, Descriptions, Input, Modal, Select, Table, Tag, message } from "antd";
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

type ForecastRow = components["schemas"]["ForecastsRow"];
type ForecastPage = components["schemas"]["ForecastsRowPage"];
type BacktestSummary = components["schemas"]["ForecastsBacktestSummary"];
type MaterialBrief = components["schemas"]["ForecastsMaterialBrief"];
type SiteBrief = components["schemas"]["ForecastsSiteBrief"];

interface QueryFailure {
  ok: false;
  status: number;
  problem?: Problem;
}
interface QuerySuccess {
  ok: true;
  page: ForecastPage;
  status: number;
}

const METHOD_LABELS: Record<string, { label: string; color: string }> = {
  actual: { label: "实际值", color: "default" },
  baseline: { label: "基准预测", color: "blue" },
  scenario: { label: "情景预测", color: "purple" },
  manual: { label: "人工修订", color: "gold" },
};

function methodInfo(method?: string): { label: string; color: string } {
  if (!method) return { label: "—", color: "default" };
  return METHOD_LABELS[method] ?? { label: method, color: "default" };
}

function percentText(value?: string): string {
  if (value === undefined) return "—";
  const numeric = Number(value);
  if (!Number.isFinite(numeric)) return value;
  return `${(numeric * 100).toFixed(2)}%`;
}

function backtestWapeText(entry: BacktestSummary): string {
  if (entry.note === "not_applicable" || entry.wape === undefined) {
    return "不适用（实际总量为零）";
  }
  return percentText(entry.wape);
}

export function ForecastsPage() {
  const api = useApi();
  const session = useSession();
  const [messageApi, contextHolder] = message.useMessage();
  const canPredict = hasPermission(session.permissions, "forecasts.predict");
  const canAdjust = hasPermission(session.permissions, "forecasts.adjust");
  const canBacktest = hasPermission(session.permissions, "forecasts.backtest");

  const [draftMethod, setDraftMethod] = useState<string | undefined>(undefined);
  const [draftMaterial, setDraftMaterial] = useState<string | undefined>(undefined);
  const [draftSite, setDraftSite] = useState<string | undefined>(undefined);
  const [draftPeriod, setDraftPeriod] = useState("");
  const [applied, setApplied] = useState<{
    method?: string;
    materialId?: string;
    siteId?: string;
    period: string;
  }>({ period: "" });
  const [cursors, setCursors] = useState<(string | undefined)[]>([undefined]);
  const [cursorIndex, setCursorIndex] = useState(0);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [busy, setBusy] = useState(false);

  const [predictOpen, setPredictOpen] = useState(false);
  const [predictMaterial, setPredictMaterial] = useState<string | undefined>(undefined);
  const [predictSite, setPredictSite] = useState<string | undefined>(undefined);
  const [predictHistory, setPredictHistory] = useState("10");
  const [predictGrowth, setPredictGrowth] = useState("10");
  const [predictError, setPredictError] = useState<string | null>(null);

  const [backtestOpen, setBacktestOpen] = useState(false);
  const [backtestModel, setBacktestModel] = useState("baseline");
  const [backtestCutoff, setBacktestCutoff] = useState("2026-12-20");
  const [backtestError, setBacktestError] = useState<string | null>(null);

  const [adjustOpen, setAdjustOpen] = useState(false);
  const [adjustQty, setAdjustQty] = useState("");
  const [adjustReason, setAdjustReason] = useState("");
  const [adjustError, setAdjustError] = useState<string | null>(null);

  const currentCursor = cursors[cursorIndex];
  const query = useQuery({
    queryKey: listQueryKey({
      resource: "forecasts",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: applied,
      cursor: currentCursor ?? null,
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && session.status === "authenticated"),
    queryFn: async (): Promise<QuerySuccess | QueryFailure> => {
      const result = await api.get("/forecasts", {
        query: {
          method: applied.method,
          material_id: applied.materialId,
          site_id: applied.siteId,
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
  const materials = useMemo(() => pageData?.materials ?? [], [pageData]);
  const sites = useMemo(() => pageData?.sites ?? [], [pageData]);
  const summary = pageData?.summary ?? null;
  const backtests = useMemo(() => pageData?.backtests ?? [], [pageData]);
  const selected = useMemo(
    () => (selectedId ? rows.find((row) => row.id === selectedId) ?? null : null),
    [rows, selectedId],
  );

  const resetCursors = () => {
    setCursors([undefined]);
    setCursorIndex(0);
  };

  const refreshFirstPage = async () => {
    setCursors([undefined]);
    setCursorIndex(0);
    await query.refetch();
  };

  const waitJob = async (jobId: string) => {
    const job = await api.get("/jobs/{job_id}", { path: { job_id: jobId } });
    if (!job.data) {
      return { ok: false as const, message: job.error?.message ?? `任务状态查询失败（${job.status}）` };
    }
    const data = job.data as unknown as {
      state: string;
      error?: { code?: string; message?: string };
    };
    if (data.state === "failed") {
      return {
        ok: false as const,
        message: data.error?.message ?? "任务执行失败，请稍后重试",
      };
    }
    return { ok: true as const, message: "" };
  };

  const openPredict = () => {
    setPredictMaterial(materials.find((m) => m.code === "MCU-3201")?.id ?? materials[0]?.id);
    setPredictSite(sites.find((s) => s.code === "WH-SUZHOU")?.id ?? sites[0]?.id);
    setPredictHistory("10");
    setPredictGrowth("10");
    setPredictError(null);
    setPredictOpen(true);
  };

  const handlePredict = async () => {
    if (!pageData?.snapshot_id) {
      setPredictError("当前没有可用封存快照，无法生成预测");
      return;
    }
    if (!predictMaterial || !predictSite) {
      setPredictError("请选择物料与履约节点");
      return;
    }
    const historyDays = Number(predictHistory);
    if (!Number.isInteger(historyDays) || historyDays < 1) {
      setPredictError("历史需求窗口须为正整数天数");
      return;
    }
    setBusy(true);
    setPredictError(null);
    try {
      const result = await api.post("/forecasts/predict", {
        body: {
          snapshot_id: pageData.snapshot_id,
          material_id: predictMaterial,
          site_id: predictSite,
          history_days: historyDays,
          growth: predictGrowth.trim(),
        } as components["schemas"]["ForecastsPredictInput"],
        idempotencyKey: createIntentKey(),
      });
      if (result.error || !result.data) {
        setPredictError(result.error?.message ?? `预测失败（${result.status}）`);
        return;
      }
      const job = await waitJob(result.data.job_id);
      if (!job.ok) {
        setPredictError(job.message);
        return;
      }
      setPredictOpen(false);
      await refreshFirstPage();
      messageApi.success("需求预测已生成：基准量与情景量同时保留，异常订单已标记并排除");
    } catch (error) {
      setPredictError(error instanceof Error ? error.message : "预测失败，请稍后重试");
    } finally {
      setBusy(false);
    }
  };

  const openBacktest = () => {
    setBacktestModel("baseline");
    setBacktestCutoff(pageData?.as_of ? pageData.as_of.slice(0, 10) : "2026-12-20");
    setBacktestError(null);
    setBacktestOpen(true);
  };

  const handleBacktest = async () => {
    if (!pageData?.snapshot_id) {
      setBacktestError("当前没有可用封存快照，无法回测");
      return;
    }
    if (!backtestCutoff) {
      setBacktestError("请选择回测截止日");
      return;
    }
    setBusy(true);
    setBacktestError(null);
    try {
      const result = await api.post("/forecasts/backtest", {
        body: {
          snapshot_id: pageData.snapshot_id,
          model: backtestModel,
          cutoff: backtestCutoff,
        } as components["schemas"]["ForecastsBacktestInput"],
        idempotencyKey: createIntentKey(),
      });
      if (result.error || !result.data) {
        setBacktestError(result.error?.message ?? `回测失败（${result.status}）`);
        return;
      }
      const job = await waitJob(result.data.job_id);
      if (!job.ok) {
        setBacktestError(job.message);
        return;
      }
      setBacktestOpen(false);
      await refreshFirstPage();
      messageApi.success("回测已完成：按后续实际量计算加权绝对误差，不使用未来样本");
    } catch (error) {
      setBacktestError(error instanceof Error ? error.message : "回测失败，请稍后重试");
    } finally {
      setBusy(false);
    }
  };

  const openAdjust = () => {
    if (!selected) return;
    setAdjustQty(selected.qty ?? "");
    setAdjustReason("");
    setAdjustError(null);
    setAdjustOpen(true);
  };

  const handleAdjust = async () => {
    if (!selected) return;
    if (!adjustReason.trim()) {
      setAdjustError("请填写修订理由（将保存修改人与理由）");
      return;
    }
    setBusy(true);
    setAdjustError(null);
    try {
      const result = await api.post("/forecasts/adjust", {
        body: {
          id: selected.id,
          expected_version: selected.row_ver,
          qty: adjustQty.trim(),
          reason: adjustReason.trim(),
        } as components["schemas"]["ForecastsAdjustInput"],
        idempotencyKey: createIntentKey(),
      });
      if (result.error || !result.data) {
        setAdjustError(result.error?.message ?? `修订失败（${result.status}）`);
        return;
      }
      setAdjustOpen(false);
      await query.refetch();
      messageApi.success("人工修订已保存：基准与情景量继续保留，修改人、理由与时间已留痕");
    } catch (error) {
      setAdjustError(error instanceof Error ? error.message : "修订失败，请稍后重试");
    } finally {
      setBusy(false);
    }
  };

  const columns: ColumnsType<ForecastRow> = useMemo(
    () => [
      {
        title: "期间 / 截止",
        key: "period",
        width: 128,
        render: (_: unknown, row) => (
          <div>
            <div>{row.period}</div>
            <div className="indicator-hint">截止 {row.cutoff ?? "—"}</div>
          </div>
        ),
      },
      {
        title: "方法 / 标记",
        key: "method",
        width: 160,
        render: (_: unknown, row) => {
          const info = methodInfo(row.method);
          return (
            <span>
              <Tag color={info.color}>{info.label}</Tag>
              {row.abnormal ? <Tag color="red">异常订单</Tag> : null}
            </span>
          );
        },
      },
      {
        title: "物料 / 节点",
        key: "material",
        width: 135,
        render: (_: unknown, row) => (
          <div>
            <div>{row.material_code ?? "—"}</div>
            <div className="indicator-hint">
              {row.site_code ?? "—"} · {row.material_family ?? "—"}
            </div>
          </div>
        ),
      },
      {
        title: "数量",
        dataIndex: "qty",
        key: "qty",
        width: 110,
        align: "right",
      },
      {
        title: "回测误差率",
        key: "error_rate",
        width: 130,
        align: "right",
        render: (_: unknown, row) => {
          if (row.error_rate !== undefined) return percentText(row.error_rate);
          if (row.error_note && row.error_note.includes("不适用")) return "不适用";
          return "—";
        },
      },
      {
        title: "理由 / 修订留痕",
        key: "trace",
        width: 285,
        render: (_: unknown, row) => (
          <div>
            {row.method === "manual" && row.adjusted_by ? (
              <div className="indicator-hint">
                修订人 {row.adjusted_by.slice(0, 8)}… ·{" "}
                {row.adjusted_at ? <DateTimeText value={row.adjusted_at} /> : "—"}
              </div>
            ) : null}
            <div>{row.reason ?? "—"}</div>
          </div>
        ),
      },
    ],
    [],
  );

  const backtestColumns: ColumnsType<BacktestSummary> = useMemo(
    () => [
      {
        title: "模型",
        dataIndex: "model",
        key: "model",
        width: 110,
        render: (value: string) => methodInfo(value).label,
      },
      { title: "回测截止日", dataIndex: "cutoff", key: "cutoff", width: 120 },
      {
        title: "WAPE",
        key: "wape",
        width: 190,
        render: (_: unknown, row) => (
          <strong>WAPE {backtestWapeText(row)}</strong>
        ),
      },
      {
        title: "绝对误差和 / 实际合计",
        key: "totals",
        width: 170,
        render: (_: unknown, row) => `${row.abs_error_total} / ${row.actual_total}`,
      },
      { title: "样本数", dataIndex: "sample_count", key: "sample_count", width: 80 },
      {
        title: "回测时间",
        dataIndex: "backtested_at",
        key: "backtested_at",
        width: 165,
        render: (value?: string) => (value ? <DateTimeText value={value} /> : "—"),
      },
    ],
    [],
  );

  const errorRateLabel = selected
    ? selected.error_rate !== undefined
      ? percentText(selected.error_rate)
      : selected.error_note?.includes("不适用")
        ? "不适用（实际总量为零）"
        : "—"
    : "—";

  return (
    <>
      {contextHolder}
      <PageHeader
        objectName="需求预测"
        objectCode="FORECASTS"
        title="需求预测"
        subtitle="冻结训练截止日并标记异常订单；同时保留基准预测与情景预测；人工修订单列保存修改人与理由；按后续实际量回测 WAPE 且不使用未来样本；新品无样本时提示类比或人工录入，不输出虚假精度。"
        dataTime={pageData?.as_of ? new Date(pageData.as_of).toLocaleString("zh-CN") : "待核验"}
        scope={session.orgId ? orgLabel(session.orgId) : "当前授权组织"}
        snapshot={pageData?.snapshot_id ? `${pageData.snapshot_id.slice(0, 8)}…` : "未发布"}
        actions={
          <>
            {canBacktest ? <Button onClick={openBacktest}>回测</Button> : null}
            {canPredict ? (
              <Button type="primary" onClick={openPredict}>
                需求预测
              </Button>
            ) : null}
          </>
        }
      />

      <FilterBar
        ariaLabel="需求预测筛选"
        onSubmit={() => {
          setApplied({
            method: draftMethod,
            materialId: draftMaterial,
            siteId: draftSite,
            period: draftPeriod,
          });
          resetCursors();
        }}
        onReset={() => {
          setDraftMethod(undefined);
          setDraftMaterial(undefined);
          setDraftSite(undefined);
          setDraftPeriod("");
          setApplied({ period: "" });
          resetCursors();
        }}
      >
        <FilterField label="方法" htmlFor="forecast-method">
          <Select
            id="forecast-method"
            aria-label="预测方法筛选"
            allowClear
            value={draftMethod}
            onChange={(value) => setDraftMethod(value)}
            placeholder="全部方法"
            style={{ minWidth: 150 }}
            options={Object.entries(METHOD_LABELS).map(([value, info]) => ({
              value,
              label: info.label,
            }))}
          />
        </FilterField>
        <FilterField label="物料" htmlFor="forecast-material-filter">
          <Select
            id="forecast-material-filter"
            aria-label="物料筛选"
            allowClear
            showSearch
            optionFilterProp="label"
            value={draftMaterial}
            onChange={(value) => setDraftMaterial(value)}
            placeholder="全部物料"
            style={{ minWidth: 190 }}
            options={materials.map((material: MaterialBrief) => ({
              value: material.id,
              label: `${material.code} · ${material.family}`,
            }))}
          />
        </FilterField>
        <FilterField label="履约节点" htmlFor="forecast-site-filter">
          <Select
            id="forecast-site-filter"
            aria-label="履约节点筛选"
            allowClear
            value={draftSite}
            onChange={(value) => setDraftSite(value)}
            placeholder="全部节点"
            style={{ minWidth: 160 }}
            options={sites.map((site: SiteBrief) => ({
              value: site.id,
              label: `${site.code} · ${site.kind}`,
            }))}
          />
        </FilterField>
        <FilterField label="预测期间" htmlFor="forecast-period">
          <Input
            id="forecast-period"
            type="date"
            aria-label="预测期间"
            value={draftPeriod}
            onChange={(event) => setDraftPeriod(event.target.value)}
            style={{ minWidth: 160 }}
          />
        </FilterField>
      </FilterBar>

      {query.isLoading ? <LoadingState label="正在加载需求预测" /> : null}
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
          <div className="ns-grid" aria-label="需求预测汇总">
            <MetricCard title="记录总数 / 实际值">
              <span className="ns-metric-value">
                {summary?.row_count ?? rows.length} / {summary?.actual_count ?? 0}
              </span>
            </MetricCard>
            <MetricCard title="基准预测 / 情景预测">
              <span className="ns-metric-value">
                {summary?.baseline_count ?? 0} / {summary?.scenario_count ?? 0}
              </span>
            </MetricCard>
            <MetricCard title="人工修订 / 异常订单">
              <span className="ns-metric-value">
                {summary?.manual_count ?? 0} / {summary?.anomaly_count ?? 0}
              </span>
            </MetricCard>
            <MetricCard title="最近回测 WAPE">
              <span className="ns-metric-value">
                {backtests[0] ? backtestWapeText(backtests[0]) : "尚未回测"}
              </span>
            </MetricCard>
          </div>

          <Alert
            type="info"
            showIcon
            className="indicator-na-alert"
            title="预测口径"
            description="WAPE = Σ绝对误差 ÷ Σ实际量；实际总量为零标为不适用。回测只使用训练截止日与预测期均不晚于回测截止日的样本，不使用未来样本；异常订单保留实际值并标记，但排除出基准移动平均训练样本。"
          />

          {backtests.length > 0 ? (
            <section className="ns-card order-group-card" aria-label="最近回测结果">
              <h2>最近回测结果（加权绝对误差 WAPE）</h2>
              <Table<BacktestSummary>
                rowKey={(row) => `${row.model}-${row.cutoff}-${row.snapshot_id}`}
                size="small"
                pagination={false}
                scroll={{ x: 820 }}
                columns={backtestColumns}
                dataSource={backtests}
                aria-label="回测汇总表"
              />
            </section>
          ) : null}

          {rows.length === 0 ? (
            <EmptyState
              title="当前条件下无需求预测记录"
              description="可调整方法、物料、节点或期间筛选，或点击“需求预测”生成基准与情景预测。"
              onClear={() => {
                setDraftMethod(undefined);
                setDraftMaterial(undefined);
                setDraftSite(undefined);
                setDraftPeriod("");
                setApplied({ period: "" });
                resetCursors();
              }}
            />
          ) : (
            <DataTable<ForecastRow>
              ariaLabel="需求预测列表"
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
              rowAriaLabel={(row) =>
                `查看预测 ${row.method} ${row.period} ${row.material_code ?? ""} ${row.site_code ?? ""}`
              }
              mobileFields={[
                {
                  key: "period",
                  label: "期间 / 方法",
                  render: (row) => `${row.period} · ${methodInfo(row.method).label}`,
                },
                {
                  key: "material",
                  label: "物料 / 节点",
                  render: (row) => `${row.material_code ?? "—"} · ${row.site_code ?? "—"}`,
                },
                {
                  key: "qty",
                  label: "数量",
                  render: (row) => `${row.qty}${row.abnormal ? "（异常订单）" : ""}`,
                },
                {
                  key: "reason",
                  label: "理由",
                  render: (row) => row.reason ?? "—",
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
        width={640}
        title={
          selected
            ? `预测记录 ${methodInfo(selected.method).label} ${selected.period}`
            : "预测记录详情"
        }
        ariaLabel="预测记录详情"
        footer={
          selected && canAdjust && selected.method !== "actual" ? (
            <div className="policy-drawer-actions">
              <Button type="primary" onClick={openAdjust}>
                人工修订
              </Button>
            </div>
          ) : null
        }
      >
        {selected ? (
          <div className="ns-detail-stack">
            {selected.abnormal ? (
              <Alert
                type="warning"
                showIcon
                title="异常订单：保留实际值并排除出基准训练样本"
                description="异常订单已标记 abnormal=true，实际值仍完整保留用于回测对照，但不参与基准移动平均计算。"
              />
            ) : null}
            <Descriptions column={1} bordered size="small">
              <Descriptions.Item label="方法">
                {methodInfo(selected.method).label}（{selected.method}）
              </Descriptions.Item>
              <Descriptions.Item label="期间 / 训练截止日">
                {selected.period} / {selected.cutoff ?? "—"}
              </Descriptions.Item>
              <Descriptions.Item label="物料 / 履约节点">
                {selected.material_code} · {selected.material_family}（{selected.material_uom}） /{" "}
                {selected.site_code} · {selected.site_kind}
              </Descriptions.Item>
              <Descriptions.Item label="数量">{selected.qty}</Descriptions.Item>
              <Descriptions.Item label="回测误差率">{errorRateLabel}</Descriptions.Item>
              {selected.error_note ? (
                <Descriptions.Item label="误差说明">{selected.error_note}</Descriptions.Item>
              ) : null}
              <Descriptions.Item label="理由">{selected.reason ?? "—"}</Descriptions.Item>
              <Descriptions.Item label="人工修订人">
                {selected.adjusted_by ? selected.adjusted_by : "—"}
              </Descriptions.Item>
              <Descriptions.Item label="修订时间">
                {selected.adjusted_at ? <DateTimeText value={selected.adjusted_at} /> : "—"}
              </Descriptions.Item>
              <Descriptions.Item label="业务快照">
                {selected.snapshot_id}
              </Descriptions.Item>
              <Descriptions.Item label="内容摘要">
                <code className="ns-digest">{selected.digest}</code>
              </Descriptions.Item>
            </Descriptions>
          </div>
        ) : null}
      </DetailDrawer>

      <Modal
        open={predictOpen}
        title="需求预测"
        onCancel={() => setPredictOpen(false)}
        onOk={() => void handlePredict()}
        okText="生成预测"
        cancelText="取消"
        confirmLoading={busy}
        width={620}
        destroyOnHidden
      >
        <div className="policy-form">
          {predictError ? (
            <Alert type="error" showIcon title="预测失败" description={predictError} />
          ) : null}
          <Alert
            type="info"
            showIcon
            title="冻结训练截止日、保留基准量与情景量"
            description="仅使用快照训练截止日及历史窗口内实际量；异常订单自动标记并排除；新品无历史样本时提示选择相似物料类比或人工录入，不输出虚假精度。"
          />
          <div className="policy-form-grid">
            <label htmlFor="predict-material">物料</label>
            <Select
              id="predict-material"
              aria-label="预测物料"
              value={predictMaterial}
              onChange={(value) => setPredictMaterial(value)}
              options={materials.map((material: MaterialBrief) => ({
                value: material.id,
                label: `${material.code} · ${material.family}`,
              }))}
            />
            <label htmlFor="predict-site">履约节点</label>
            <Select
              id="predict-site"
              aria-label="预测履约节点"
              value={predictSite}
              onChange={(value) => setPredictSite(value)}
              options={sites.map((site: SiteBrief) => ({
                value: site.id,
                label: `${site.code} · ${site.kind}`,
              }))}
            />
            <label htmlFor="predict-history">历史需求窗口（天）</label>
            <Input
              id="predict-history"
              aria-label="历史需求窗口"
              value={predictHistory}
              onChange={(event) => setPredictHistory(event.target.value)}
            />
            <label htmlFor="predict-growth">需求增幅（%）</label>
            <Input
              id="predict-growth"
              aria-label="需求增幅"
              value={predictGrowth}
              onChange={(event) => setPredictGrowth(event.target.value)}
              placeholder="如 10 表示情景量 = 基准量 × 1.10"
            />
          </div>
        </div>
      </Modal>

      <Modal
        open={backtestOpen}
        title="回测"
        onCancel={() => setBacktestOpen(false)}
        onOk={() => void handleBacktest()}
        okText="提交回测"
        cancelText="取消"
        confirmLoading={busy}
        destroyOnHidden
      >
        <div className="policy-form">
          {backtestError ? (
            <Alert type="error" showIcon title="回测失败" description={backtestError} />
          ) : null}
          <Alert
            type="info"
            showIcon
            title="按后续实际量回测，不使用未来样本"
            description="只使用训练截止日与预测期均不晚于回测截止日的预测/实际样本，计算 WAPE = Σ|预测−实际| ÷ Σ实际；实际总量为零标为不适用。"
          />
          <div className="policy-form-grid">
            <label htmlFor="backtest-model">模型</label>
            <Select
              id="backtest-model"
              aria-label="回测模型"
              value={backtestModel}
              onChange={(value) => setBacktestModel(value)}
              options={[
                { value: "baseline", label: "基准预测" },
                { value: "scenario", label: "情景预测" },
                { value: "manual", label: "人工修订" },
              ]}
            />
            <label htmlFor="backtest-cutoff">回测截止日</label>
            <Input
              id="backtest-cutoff"
              type="date"
              aria-label="回测截止日"
              value={backtestCutoff}
              onChange={(event) => setBacktestCutoff(event.target.value)}
            />
          </div>
        </div>
      </Modal>

      <Modal
        open={adjustOpen}
        title="人工修订预测"
        onCancel={() => setAdjustOpen(false)}
        onOk={() => void handleAdjust()}
        okText="保存修订"
        cancelText="取消"
        confirmLoading={busy}
        destroyOnHidden
      >
        <div className="policy-form">
          {adjustError ? (
            <Alert type="error" showIcon title="修订失败" description={adjustError} />
          ) : null}
          <Alert
            type="info"
            showIcon
            title="保留基准预测与情景预测，单独保存人工修订"
            description="修订将写入人工修订行（manual），不覆盖基准量与情景量；修改人、理由与时间持久留存，并对版本冲突返回 409。"
          />
          <div className="policy-form-grid">
            <label htmlFor="adjust-qty">修订数量</label>
            <Input
              id="adjust-qty"
              aria-label="修订数量"
              value={adjustQty}
              onChange={(event) => setAdjustQty(event.target.value)}
            />
            <label htmlFor="adjust-reason">修订理由</label>
            <Input.TextArea
              id="adjust-reason"
              aria-label="修订理由"
              rows={3}
              value={adjustReason}
              onChange={(event) => setAdjustReason(event.target.value)}
              placeholder="请填写人工修订依据"
            />
          </div>
        </div>
      </Modal>
    </>
  );
}
