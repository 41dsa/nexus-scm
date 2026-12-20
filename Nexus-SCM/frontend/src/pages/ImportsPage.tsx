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

type ImportRow = components["schemas"]["ImportsRow"];
type ImportPageData = components["schemas"]["ImportsRowPage"];
type ImportMapping = components["schemas"]["ImportMapping"];
type ImportDiffRow = components["schemas"]["ImportRow"];
type ImportProblem = components["schemas"]["ImportProblem"];
type ImportConnector = components["schemas"]["ImportConnectorBrief"];
type ImportFile = components["schemas"]["ImportFileBrief"];

interface QueryFailure {
  ok: false;
  status: number;
  problem?: Problem;
}
interface QuerySuccess {
  ok: true;
  page: ImportPageData;
  status: number;
}

const STATE_LABELS: Record<string, { label: string; color: string }> = {
  pending_preview: { label: "待预览", color: "default" },
  validated: { label: "已校验（待提交）", color: "blue" },
  committed: { label: "已提交", color: "success" },
  reconciled: { label: "已对账", color: "success" },
  rejected: { label: "已拒绝", color: "error" },
};

const CATEGORY_LABELS: Record<string, { label: string; color: string }> = {
  added: { label: "新增", color: "success" },
  updated: { label: "更新", color: "blue" },
  conflict: { label: "冲突", color: "warning" },
  rejected: { label: "拒绝", color: "error" },
};

function stateInfo(value?: string): { label: string; color: string } {
  if (!value) return { label: "—", color: "default" };
  return STATE_LABELS[value] ?? { label: value, color: "default" };
}

function categoryInfo(value?: string): { label: string; color: string } {
  if (!value) return { label: "—", color: "default" };
  return CATEGORY_LABELS[value] ?? { label: value, color: "default" };
}

export function ImportsPage() {
  const api = useApi();
  const session = useSession();
  const [messageApi, contextHolder] = message.useMessage();
  const canPreview = hasPermission(session.permissions, "imports.preview");
  const canCommit = hasPermission(session.permissions, "imports.commit");

  const [draftState, setDraftState] = useState<string | undefined>(undefined);
  const [appliedState, setAppliedState] = useState<string | undefined>(undefined);
  const [refreshSeq, setRefreshSeq] = useState(0);
  const [cursors, setCursors] = useState<(string | undefined)[]>([undefined]);
  const [cursorIndex, setCursorIndex] = useState(0);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);

  const [previewOpen, setPreviewOpen] = useState(false);
  const [previewConnector, setPreviewConnector] = useState<string | undefined>(undefined);
  const [previewTemplate, setPreviewTemplate] = useState("stock_adjust");
  const [previewFile, setPreviewFile] = useState<string | undefined>(undefined);
  const [previewError, setPreviewError] = useState<string | null>(null);

  const currentCursor = cursors[cursorIndex];
  const query = useQuery({
    queryKey: listQueryKey({
      resource: "imports",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: { state: appliedState ?? "", refresh: refreshSeq },
      cursor: currentCursor ?? null,
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && session.status === "authenticated"),
    queryFn: async (): Promise<QuerySuccess | QueryFailure> => {
      const result = await api.get("/imports", {
        query: {
          state: appliedState,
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
  const connectors = useMemo(() => pageData?.connectors ?? [], [pageData]);
  const files = useMemo(() => pageData?.files ?? [], [pageData]);
  const selected = useMemo(
    () => (selectedId ? rows.find((row) => row.id === selectedId) ?? null : null),
    [rows, selectedId],
  );

  const resetCursors = () => {
    setCursors([undefined]);
    setCursorIndex(0);
  };

  const waitJob = async (jobId: string) => {
    const job = await api.get("/jobs/{job_id}", { path: { job_id: jobId } });
    if (!job.data) {
      return { ok: false as const, message: job.error?.message ?? `任务状态查询失败（${job.status}）` };
    }
    const data = job.data as unknown as {
      state: string;
      result_ids?: string[];
      error?: { message?: string };
    };
    if (data.state === "failed") {
      return { ok: false as const, message: data.error?.message ?? "任务执行失败" };
    }
    return { ok: true as const, batchId: data.result_ids?.[0] ?? null };
  };

  const openPreview = () => {
    setPreviewConnector(connectors[0]?.id);
    setPreviewTemplate("stock_adjust");
    setPreviewFile(undefined);
    setPreviewError(null);
    setPreviewOpen(true);
  };

  const handlePreview = async () => {
    if (!previewConnector) {
      setPreviewError("请选择来源连接器");
      return;
    }
    if (!previewFile) {
      setPreviewError("请选择待导入文件");
      return;
    }
    setBusy(true);
    setPreviewError(null);
    try {
      const result = await api.post("/imports/preview", {
        body: {
          file_id: previewFile,
          connector_id: previewConnector,
          template: previewTemplate,
        } as components["schemas"]["ImportsPreviewInput"],
        idempotencyKey: createIntentKey(),
      });
      if (result.error || !result.data) {
        setPreviewError(result.error?.message ?? `预检失败（${result.status}）`);
        return;
      }
      const job = await waitJob(result.data.job_id);
      if (!job.ok) {
        setPreviewError(job.message);
        return;
      }
      setPreviewOpen(false);
      setAppliedState(undefined);
      resetCursors();
      if (job.batchId) setSelectedId(job.batchId);
      setRefreshSeq((value) => value + 1);
      setDrawerOpen(true);
      await query.refetch();
      messageApi.success("预检完成：已显示来源列映射与逐行新增/更新/冲突/拒绝差异");
    } catch (error) {
      setPreviewError(error instanceof Error ? error.message : "预检失败，请稍后重试");
    } finally {
      setBusy(false);
    }
  };

  const handleCommit = async () => {
    if (!selected) return;
    if (!selected.snapshot_id) {
      setActionError("批次缺少快照信息，请重新预检");
      return;
    }
    setBusy(true);
    setActionError(null);
    try {
      const result = await api.post("/imports/commit", {
        body: {
          id: selected.id,
          expected_version: selected.row_ver,
          digest: selected.digest,
          snapshot_id: selected.snapshot_id,
        } as components["schemas"]["ImportsCommitInput"],
        idempotencyKey: createIntentKey(),
      });
      if (result.error || !result.data) {
        setActionError(result.error?.message ?? `提交失败（${result.status}）`);
        return;
      }
      const job = await waitJob(result.data.job_id);
      if (!job.ok) {
        setActionError(job.message);
        return;
      }
      setRefreshSeq((value) => value + 1);
      await query.refetch();
      messageApi.success("导入已提交：目标修订号复核通过，写入库存并追加 raw_event 变更记录");
    } catch (error) {
      setActionError(error instanceof Error ? error.message : "提交失败，请稍后重试");
    } finally {
      setBusy(false);
    }
  };

  const columns: ColumnsType<ImportRow> = useMemo(
    () => [
      {
        title: "批次 / 模板",
        key: "batch",
        width: 190,
        render: (_: unknown, row) => (
          <div>
            <div>#{row.id.slice(-8)}</div>
            <div className="indicator-hint">
              {row.template ?? "—"} · {row.connector_source_key ?? "—"}
            </div>
          </div>
        ),
      },
      {
        title: "状态",
        key: "state",
        width: 130,
        render: (_: unknown, row) => {
          const info = stateInfo(row.state);
          return (
            <Tag color={info.color} aria-label={`批次状态：${info.label}`}>
              {info.label}
            </Tag>
          );
        },
      },
      {
        title: "行数（期望 / 已写）",
        key: "rows",
        width: 130,
        render: (_: unknown, row) => `${row.expected} / ${row.actual}`,
      },
      {
        title: "差异（新增/更新/冲突/拒绝）",
        key: "counts",
        width: 195,
        render: (_: unknown, row) =>
          `${row.counts?.added ?? 0} / ${row.counts?.updated ?? 0} / ${
            row.counts?.conflict ?? 0
          } / ${row.counts?.rejected ?? 0}`,
      },
      {
        title: "文件摘要 / 预览摘要",
        key: "digest",
        width: 180,
        render: (_: unknown, row) => (
          <div>
            <div>{row.checksum.slice(0, 12)}…</div>
            <div className="indicator-hint">{row.digest ? `${row.digest.slice(0, 12)}…` : "—"}</div>
          </div>
        ),
      },
      {
        title: "创建 / 提交",
        key: "times",
        width: 160,
        render: (_: unknown, row) => (
          <div>
            <div>{row.created_at ? <DateTimeText value={row.created_at} /> : "—"}</div>
            <div className="indicator-hint">
              {row.committed_at ? <DateTimeText value={row.committed_at} /> : "未提交"}
            </div>
          </div>
        ),
      },
    ],
    [],
  );

  const mappingColumns: ColumnsType<ImportMapping> = useMemo(
    () => [
      { title: "来源列", dataIndex: "source_column", key: "source_column", width: 180 },
      {
        title: "→ 目标字段",
        dataIndex: "target_field",
        key: "target_field",
        width: 180,
        render: (value: string) => <code>{value}</code>,
      },
      {
        title: "必填",
        dataIndex: "required",
        key: "required",
        width: 80,
        render: (value: boolean) => (value ? <Tag color="red">必填</Tag> : <Tag>可选</Tag>),
      },
    ],
    [],
  );

  const diffColumns: ColumnsType<ImportDiffRow> = useMemo(
    () => [
      { title: "行号", dataIndex: "row_no", key: "row_no", width: 60 },
      {
        title: "业务键",
        dataIndex: "business_key",
        key: "business_key",
        width: 210,
      },
      {
        title: "差异",
        key: "category",
        width: 78,
        render: (_: unknown, row) => {
          const info = categoryInfo(row.category);
          return <Tag color={info.color}>{info.label}</Tag>;
        },
      },
      {
        title: "数量（良品/冻结/占用）",
        key: "qty",
        width: 150,
        render: (_: unknown, row) =>
          `${row.good ?? "—"} / ${row.blocked ?? "—"} / ${row.reserved ?? "—"} ${row.unit ?? ""}`,
      },
      {
        title: "修订号（预览/目标）",
        key: "rev",
        width: 135,
        render: (_: unknown, row) =>
          `${row.expected_rev ?? "—"} / ${row.target_rev ?? "—"}`,
      },
      {
        title: "变更前后 / 原因",
        key: "detail",
        width: 280,
        render: (_: unknown, row) => (
          <div>
            {row.before && row.after ? (
              <div className="indicator-hint">
                前 {JSON.stringify(row.before)} → 后 {JSON.stringify(row.after)}
              </div>
            ) : null}
            <div>{row.reason ?? (row.errors ?? []).join("；") ?? "—"}</div>
          </div>
        ),
      },
    ],
    [],
  );

  const problemColumns: ColumnsType<ImportProblem> = useMemo(
    () => [
      { title: "业务键", dataIndex: "business_key", key: "business_key", width: 210 },
      { title: "原始引用", dataIndex: "original_ref", key: "original_ref", width: 100 },
      { title: "隔离原因", dataIndex: "result", key: "result" },
    ],
    [],
  );

  return (
    <>
      {contextHolder}
      <PageHeader
        objectName="数据接入"
        objectCode="IMPORTS"
        title="数据接入"
        subtitle="支持文件和来源批次：识别模板列映射、逐行预校验重复/外键/单位错误，区分新增、更新、冲突与拒绝；相同文件摘要返回原批次；提交前重新验证目标修订号，库存已变必须刷新；错误文件整批拒绝零写入。"
        dataTime={pageData?.as_of ? new Date(pageData.as_of).toLocaleString("zh-CN") : "待核验"}
        scope={session.orgId ? orgLabel(session.orgId) : "当前授权组织"}
        snapshot={pageData?.snapshot_id ? `${pageData.snapshot_id.slice(0, 8)}…` : "未发布"}
        actions={
          canPreview ? (
            <Button type="primary" onClick={openPreview}>
              预检导入
            </Button>
          ) : null
        }
      />

      <FilterBar
        ariaLabel="数据接入筛选"
        onSubmit={() => {
          setAppliedState(draftState);
          resetCursors();
          setRefreshSeq((value) => value + 1);
        }}
        onReset={() => {
          setDraftState(undefined);
          setAppliedState(undefined);
          resetCursors();
          setRefreshSeq((value) => value + 1);
        }}
      >
        <FilterField label="批次状态" htmlFor="imports-state">
          <Select
            id="imports-state"
            aria-label="批次状态筛选"
            allowClear
            value={draftState}
            onChange={(value) => setDraftState(value)}
            placeholder="全部状态"
            style={{ minWidth: 190 }}
            options={Object.entries(STATE_LABELS).map(([value, info]) => ({
              value,
              label: info.label,
            }))}
          />
        </FilterField>
      </FilterBar>

      {query.isLoading ? <LoadingState label="正在加载数据接入" /> : null}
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
          <div className="ns-grid" aria-label="数据接入汇总">
            <MetricCard title="批次总数 / 已校验">
              <span className="ns-metric-value">
                {summary?.batch_count ?? rows.length} / {summary?.validated_count ?? 0}
              </span>
            </MetricCard>
            <MetricCard title="已提交 / 已拒绝">
              <span className="ns-metric-value">
                {summary?.committed_count ?? 0} / {summary?.rejected_count ?? 0}
              </span>
            </MetricCard>
            <MetricCard title="导入行数">
              <span className="ns-metric-value">{summary?.total_rows ?? 0}</span>
            </MetricCard>
            <MetricCard title="冲突行 / 拒绝行">
              <span className="ns-metric-value">
                {summary?.conflict_rows ?? 0} / {summary?.rejected_rows ?? 0}
              </span>
            </MetricCard>
          </div>

          <Alert
            type="info"
            showIcon
            className="indicator-na-alert"
            title="数据接入口径"
            description="整批校验：重复业务键、未知单位、外键失效、负数或冻结+占用超良品均拒绝且整批不得过账；预览摘要与目标修订号在提交时重新复核，预览后库存发生变化将要求刷新后重新预览；相同文件摘要再次预检返回原批次且不重复写入；通过后写入库存并追加 raw_event 变更记录。"
          />

          {rows.length === 0 ? (
            <EmptyState
              title="当前条件下无导入批次"
              description="点击“预检导入”选择连接器、模板与文件开始校验。"
              onClear={() => {
                setDraftState(undefined);
                setAppliedState(undefined);
                resetCursors();
                setRefreshSeq((value) => value + 1);
              }}
            />
          ) : (
            <DataTable<ImportRow>
              ariaLabel="导入批次列表"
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
                setActionError(null);
              }}
              rowAriaLabel={(row) => `查看导入批次 ${row.id}`}
              mobileFields={[
                {
                  key: "batch",
                  label: "批次 / 模板",
                  render: (row) => `#${row.id.slice(-8)} · ${row.template ?? "—"}`,
                },
                {
                  key: "state",
                  label: "状态",
                  render: (row) => stateInfo(row.state).label,
                },
                {
                  key: "rows",
                  label: "行数（期望/已写）",
                  render: (row) => `${row.expected} / ${row.actual}`,
                },
                {
                  key: "counts",
                  label: "差异（增/改/冲/拒）",
                  render: (row) =>
                    `${row.counts?.added ?? 0}/${row.counts?.updated ?? 0}/${
                      row.counts?.conflict ?? 0
                    }/${row.counts?.rejected ?? 0}`,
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
        width={840}
        title={selected ? `导入批次 ${selected.id}` : "导入批次详情"}
        ariaLabel="导入批次详情"
        footer={
          selected && canCommit && selected.state === "validated" ? (
            <div className="policy-drawer-actions">
              <Button type="primary" loading={busy} onClick={() => void handleCommit()}>
                确认提交导入
              </Button>
            </div>
          ) : null
        }
      >
        {selected ? (
          <div className="ns-detail-stack">
            {selected.state === "rejected" ? (
              <Alert
                type="error"
                showIcon
                title="整批拒绝：存在拒绝行，错误文件零写入，不得过账"
                description={`共拒绝 ${selected.counts?.rejected ?? 0} 行：重复行、未知单位、外键失效或非法数值必须先纠正后重新上传。`}
              />
            ) : null}
            {selected.state === "validated" ? (
              <Alert
                type="info"
                showIcon
                title="预检完成：提交前将重新验证全部目标修订号与快照"
                description="若预览后目标库存已变化，提交将返回 409 并要求刷新后重新预览，零写入。"
              />
            ) : null}
            {selected.state === "committed" || selected.state === "reconciled" ? (
              <Alert
                type="success"
                showIcon
                title={`已提交并对账：期望 ${selected.expected} 行 / 已写 ${selected.actual} 行`}
                description="库存已按差异更新或新增，gov.raw_event 已追加逐行变更记录；同文件再次预检将返回本批次而不重复写入。"
              />
            ) : null}
            {(selected.counts?.conflict ?? 0) > 0 ? (
              <Alert
                type="warning"
                showIcon
                title="存在冲突行：目标修订号不匹配或缺失"
                description="冲突行已进入隔离问题队列并列出差异；请刷新目标数据后重新上传/预览，整批不得在冲突状态下过账。"
              />
            ) : null}
            {actionError ? (
              <Alert type="error" showIcon title="操作失败" description={actionError} />
            ) : null}

            <Descriptions column={1} bordered size="small">
              <Descriptions.Item label="批次 / 版本">
                {selected.id} · v{selected.row_ver}
              </Descriptions.Item>
              <Descriptions.Item label="状态">
                {stateInfo(selected.state).label}
                {selected.reconciled ? " · 对账一致" : ""}
              </Descriptions.Item>
              <Descriptions.Item label="模板 / 连接器">
                {selected.template ?? "—"} · {selected.connector_source_key ?? "—"}（
                {selected.connector_id}）
              </Descriptions.Item>
              <Descriptions.Item label="文件 / 摘要">
                {selected.file_id ?? "—"} · {selected.checksum}
              </Descriptions.Item>
              <Descriptions.Item label="快照 / 预览摘要">
                {selected.snapshot_id ?? "—"} · {selected.digest || "—"}
              </Descriptions.Item>
              <Descriptions.Item label="行数（期望 / 已写）">
                {selected.expected} / {selected.actual}
              </Descriptions.Item>
              <Descriptions.Item label="差异统计">
                新增 {selected.counts?.added ?? 0} · 更新 {selected.counts?.updated ?? 0} · 冲突{" "}
                {selected.counts?.conflict ?? 0} · 拒绝 {selected.counts?.rejected ?? 0}
              </Descriptions.Item>
              <Descriptions.Item label="预览 / 提交">
                {selected.previewed_at ? <DateTimeText value={selected.previewed_at} /> : "—"} /{" "}
                {selected.committed_at ? <DateTimeText value={selected.committed_at} /> : "未提交"}
              </Descriptions.Item>
            </Descriptions>

            <section className="ns-card order-group-card" aria-label="模板字段映射">
              <h2>模板字段映射（来源列 → 目标字段）</h2>
              <Table<ImportMapping>
                rowKey={(row) => `${row.source_column}-${row.target_field}`}
                size="small"
                pagination={false}
                scroll={{ x: 440 }}
                columns={mappingColumns}
                dataSource={selected.mappings ?? []}
                aria-label="字段映射表"
              />
              {(selected.unmapped_source_columns ?? []).length > 0 ? (
                <Alert
                  type="info"
                  showIcon
                  style={{ marginTop: 8 }}
                  title={`未映射来源列：${(selected.unmapped_source_columns ?? []).join("、")}`}
                  description="未识别列不参与导入，仅保留在预览差异中供核对。"
                />
              ) : null}
            </section>

            <section className="ns-card order-group-card" aria-label="导入差异">
              <h2>导入差异（新增 / 更新 / 冲突 / 拒绝）</h2>
              <Table<ImportDiffRow>
                rowKey={(row) => `${row.row_no}-${row.business_key}`}
                size="small"
                pagination={false}
                scroll={{ x: 900 }}
                columns={diffColumns}
                dataSource={selected.rows ?? []}
                aria-label="导入差异表"
                locale={{ emptyText: "无差异行" }}
              />
            </section>

            <section className="ns-card order-group-card" aria-label="隔离问题队列">
              <h2>隔离问题队列（冲突/拒绝行）</h2>
              <Table<ImportProblem>
                rowKey="id"
                size="small"
                pagination={false}
                scroll={{ x: 520 }}
                columns={problemColumns}
                dataSource={selected.problems ?? []}
                aria-label="隔离问题表"
                locale={{ emptyText: "无冲突或拒绝问题" }}
              />
            </section>
          </div>
        ) : null}
      </DetailDrawer>

      <Modal
        open={previewOpen}
        title="预检导入"
        onCancel={() => setPreviewOpen(false)}
        onOk={() => void handlePreview()}
        okText="开始预检"
        cancelText="取消"
        confirmLoading={busy}
        destroyOnHidden
      >
        <div className="policy-form">
          {previewError ? (
            <Alert type="error" showIcon title="预检失败" description={previewError} />
          ) : null}
          <Alert
            type="info"
            showIcon
            title="先校验预览，再确认提交"
            description="识别模板字段映射并逐行校验重复、外键、单位与目标修订号；相同文件摘要返回原批次，不重复写入；提交时重新验证目标修订号与快照。"
          />
          <div className="policy-form-grid">
            <label htmlFor="import-connector">来源连接器</label>
            <Select
              id="import-connector"
              aria-label="来源连接器"
              value={previewConnector}
              onChange={(value) => setPreviewConnector(value)}
              placeholder="选择连接器"
              options={connectors.map((connector: ImportConnector) => ({
                value: connector.id,
                label: `${connector.source_key} · ${connector.scope_key}`,
              }))}
            />
            <label htmlFor="import-template">导入模板</label>
            <Select
              id="import-template"
              aria-label="导入模板"
              value={previewTemplate}
              onChange={(value) => setPreviewTemplate(value)}
              options={[{ value: "stock_adjust", label: "库存调整单 stock_adjust" }]}
            />
            <label htmlFor="import-file">导入文件</label>
            <Select
              id="import-file"
              aria-label="导入文件"
              showSearch
              optionFilterProp="label"
              value={previewFile}
              onChange={(value) => setPreviewFile(value)}
              placeholder="选择已登记 CSV 文件"
              options={files.map((file: ImportFile) => ({
                value: file.id,
                label: `${file.classification} · ${file.id.slice(-8)} · ${file.digest.slice(0, 8)}`,
              }))}
            />
          </div>
          {files.length === 0 ? (
            <Input
              aria-label="文件编号"
              value={previewFile ?? ""}
              onChange={(event) => setPreviewFile(event.target.value)}
              placeholder="输入文件 UUID"
            />
          ) : null}
        </div>
      </Modal>
    </>
  );
}
