import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useNavigate } from "react-router";
import { Alert, Button, Checkbox, Descriptions, Input, Modal, Select, Table, Tag, message } from "antd";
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

type RiskRow = components["schemas"]["RisksRow"];
type RiskPage = components["schemas"]["RisksRowPage"];

interface QueryFailure {
  ok: false;
  status: number;
  problem?: Problem;
}
interface QuerySuccess {
  ok: true;
  page: RiskPage;
  status: number;
}

interface AssignFailure {
  id: string;
  code?: string;
  reason?: string;
  current_version?: number;
}

interface AssignJobResult {
  job_id: string;
  state: string;
  progress?: number;
  result_ids: string[];
  failures: AssignFailure[];
  file_id?: string;
  error?: { code?: string; message?: string };
}

const STATE_LABELS: Record<string, { label: string; color: string }> = {
  open: { label: "待处理", color: "warning" },
  active: { label: "处理中", color: "blue" },
  closed: { label: "已关闭", color: "default" },
};

const LEVEL_LABELS: Record<number, { label: string; color: string }> = {
  1: { label: "低危", color: "default" },
  2: { label: "中危", color: "blue" },
  3: { label: "高危", color: "orange" },
  4: { label: "严重", color: "red" },
};

const SORT_OPTIONS = [
  { value: "level_due", label: "等级优先（高→低），再按截止日" },
  { value: "due_asc", label: "截止日升序" },
  { value: "detected_desc", label: "检测时间最新优先" },
  { value: "detected_asc", label: "检测时间最早优先" },
];

function riskState(value?: string): { label: string; color: string } {
  if (!value) return { label: "—", color: "default" };
  return STATE_LABELS[value] ?? { label: value, color: "default" };
}

function levelLabel(value?: number): { label: string; color: string } {
  return LEVEL_LABELS[value ?? 0] ?? { label: "—", color: "default" };
}

export function RisksPage() {
  const api = useApi();
  const session = useSession();
  const navigate = useNavigate();
  const [messageApi, contextHolder] = message.useMessage();
  const canAssign = hasPermission(session.permissions, "risks.assign");
  const canExport = hasPermission(session.permissions, "risks.export");

  const [draftKeyword, setDraftKeyword] = useState("");
  const [draftState, setDraftState] = useState<string | undefined>(undefined);
  const [draftLevel, setDraftLevel] = useState<number | undefined>(undefined);
  const [draftOwner, setDraftOwner] = useState<string | undefined>(undefined);
  const [draftSort, setDraftSort] = useState("level_due");
  const [applied, setApplied] = useState<{
    keyword: string;
    state?: string;
    level?: number;
    ownerId?: string;
    sort: string;
  }>({ keyword: "", sort: "level_due" });
  const [cursors, setCursors] = useState<(string | undefined)[]>([undefined]);
  const [cursorIndex, setCursorIndex] = useState(0);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [selectedTargets, setSelectedTargets] = useState<Record<string, number>>({});
  const [assignOpen, setAssignOpen] = useState(false);
  const [assignOwner, setAssignOwner] = useState<string | undefined>(undefined);
  const [assignReason, setAssignReason] = useState("");
  const [assignError, setAssignError] = useState<string | null>(null);
  const [assignResult, setAssignResult] = useState<AssignJobResult | null>(null);
  const [exportJobId, setExportJobId] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const currentCursor = cursors[cursorIndex];
  const query = useQuery({
    queryKey: listQueryKey({
      resource: "risks",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: applied,
      cursor: currentCursor ?? null,
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && session.status === "authenticated"),
    queryFn: async (): Promise<QuerySuccess | QueryFailure> => {
      const result = await api.get("/risks", {
        query: {
          keyword: applied.keyword.trim() || undefined,
          state: applied.state,
          level: applied.level,
          owner_id: applied.ownerId,
          sort: applied.sort,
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
  const owners = useMemo(() => pageData?.owners ?? [], [pageData]);
  const selected = useMemo(
    () => (selectedId ? rows.find((row) => row.id === selectedId) ?? null : null),
    [rows, selectedId],
  );
  const selectedCount = Object.keys(selectedTargets).length;
  const counts = useMemo(() => {
    const open = rows.filter((row) => row.state === "open").length;
    const active = rows.filter((row) => row.state === "active").length;
    const closed = rows.filter((row) => row.state === "closed").length;
    return { open, active, closed };
  }, [rows]);

  const resetCursors = () => {
    setCursors([undefined]);
    setCursorIndex(0);
  };

  const toggleRow = (row: RiskRow, checked: boolean) => {
    setSelectedTargets((previous) => {
      const next = { ...previous };
      if (checked) next[row.id] = row.row_ver;
      else delete next[row.id];
      return next;
    });
  };

  const openAssignModal = () => {
    setAssignOwner(undefined);
    setAssignReason("");
    setAssignError(null);
    setAssignOpen(true);
  };

  const handleAssign = async () => {
    if (!assignOwner) {
      setAssignError("请选择负责人");
      return;
    }
    if (!assignReason.trim()) {
      setAssignError("请填写指派原因");
      return;
    }
    const targets = Object.entries(selectedTargets).map(([id, expected_version]) => ({
      id,
      expected_version,
    }));
    if (targets.length === 0) {
      setAssignError("请先勾选要指派的事件");
      return;
    }
    setBusy(true);
    setAssignError(null);
    try {
      const result = await api.post("/risks/assign", {
        body: {
          targets,
          owner_id: assignOwner,
          reason: assignReason.trim(),
        },
        idempotencyKey: createIntentKey(),
      });
      if (result.error || !result.data) {
        setAssignError(result.error?.message ?? `指派失败（${result.status}）`);
        return;
      }
      setAssignOpen(false);
      setSelectedTargets({});
      const job = await api.get("/jobs/{job_id}", {
        path: { job_id: result.data.job_id },
      });
      if (job.data) {
        setAssignResult(job.data as unknown as AssignJobResult);
      } else {
        messageApi.warning(`指派任务 ${result.data.job_id} 已提交，请到任务页查看逐条结果`);
      }
      await query.refetch();
    } catch (error) {
      setAssignError(error instanceof Error ? error.message : "指派失败，请稍后重试");
    } finally {
      setBusy(false);
    }
  };

  const handleExport = async () => {
    if (!pageData?.snapshot_id) {
      messageApi.warning("当前没有可用封存快照，无法导出");
      return;
    }
    setBusy(true);
    try {
      const result = await api.post("/risks/export", {
        body: {
          snapshot_id: pageData.snapshot_id,
          filters: {
            keyword: applied.keyword.trim() || undefined,
            state: applied.state,
            level: applied.level,
            owner_id: applied.ownerId,
            sort: applied.sort,
          },
        },
        idempotencyKey: createIntentKey(),
      });
      if (result.error || !result.data) {
        messageApi.error(result.error?.message ?? `导出失败（${result.status}）`);
        return;
      }
      setExportJobId(result.data.job_id);
      messageApi.success("导出任务已提交，包含全量授权命中行与快照时间");
    } catch (error) {
      messageApi.error(error instanceof Error ? error.message : "导出失败，请稍后重试");
    } finally {
      setBusy(false);
    }
  };

  const columns: ColumnsType<RiskRow> = useMemo(
    () => [
      {
        title: "选择",
        key: "select",
        width: 48,
        render: (_: unknown, row) => (
          <span
            onClick={(event) => event.stopPropagation()}
            onKeyDown={(event) => event.stopPropagation()}
          >
            <Checkbox
              aria-label={`选择事件 ${row.fingerprint}`}
              checked={Object.prototype.hasOwnProperty.call(selectedTargets, row.id)}
              onChange={(event) => toggleRow(row, event.target.checked)}
            />
          </span>
        ),
      },
      {
        title: "事件号 / 指纹",
        key: "fingerprint",
        width: 205,
        render: (_: unknown, row) => (
          <div>
            <div>{row.fingerprint}</div>
            <div className="indicator-hint">#{row.id.slice(-8)}</div>
          </div>
        ),
      },
      {
        title: "等级",
        key: "level",
        width: 78,
        render: (_: unknown, row) => {
          const level = levelLabel(row.level);
          return <Tag color={level.color}>{level.label}</Tag>;
        },
      },
      {
        title: "状态",
        key: "state",
        width: 86,
        render: (_: unknown, row) => {
          const state = riskState(row.state);
          return (
            <Tag color={state.color} aria-label={`事件状态：${state.label}`}>
              {state.label}
            </Tag>
          );
        },
      },
      {
        title: "负责人",
        key: "owner",
        width: 112,
        render: (_: unknown, row) =>
          row.owner_key ?? (row.owner_id ? `${row.owner_id.slice(0, 8)}…` : "未指派"),
      },
      {
        title: "检测时间",
        dataIndex: "detected_at",
        key: "detected_at",
        width: 150,
        render: (value: string) => <DateTimeText value={value} />,
      },
      {
        title: "截止时间",
        dataIndex: "due_at",
        key: "due_at",
        width: 150,
        render: (value: string) => <DateTimeText value={value} />,
      },
      {
        title: "任务",
        key: "task",
        width: 90,
        render: (_: unknown, row) => (
          <div>
            <div>
              {row.open_task_count ?? 0} / {row.task_count ?? 0}
            </div>
            <div className="indicator-hint">{row.latest_task_state ?? "无任务"}</div>
          </div>
        ),
      },
      {
        title: "结论",
        dataIndex: "conclusion",
        key: "conclusion",
        width: 150,
        render: (value?: string) => value || "—",
      },
    ],
    [selectedTargets],
  );

  const failureColumns: ColumnsType<AssignFailure> = useMemo(
    () => [
      {
        title: "事件",
        dataIndex: "id",
        key: "id",
        width: 150,
        render: (value: string) => `${value.slice(0, 8)}…`,
      },
      { title: "原因码", dataIndex: "code", key: "code", width: 150 },
      { title: "拒绝原因", dataIndex: "reason", key: "reason" },
    ],
    [],
  );

  return (
    <>
      {contextHolder}
      <PageHeader
        objectName="事件中心"
        objectCode="RISKS"
        title="事件中心"
        subtitle="按等级、阶段、负责人与关键字定位风险事件；按等级与截止日稳定排序分页；批量指派逐条校验对象权限、版本与状态，已关闭或冲突事件仅跳过并列出原因。"
        dataTime={pageData?.as_of ? new Date(pageData.as_of).toLocaleString("zh-CN") : "待核验"}
        scope={session.orgId ? orgLabel(session.orgId) : "当前授权组织"}
        snapshot={pageData?.snapshot_id ? `${pageData.snapshot_id.slice(0, 8)}…` : "未发布"}
        actions={
          <>
            {canExport ? (
              <Button loading={busy} onClick={() => void handleExport()}>
                导出查询结果
              </Button>
            ) : null}
            {canAssign ? (
              <Button
                type="primary"
                disabled={selectedCount === 0}
                onClick={openAssignModal}
              >
                批量指派{selectedCount > 0 ? `（${selectedCount}）` : ""}
              </Button>
            ) : null}
          </>
        }
      />

      {exportJobId ? (
        <Alert
          type="success"
          showIcon
          className="indicator-na-alert"
          title={`导出任务已提交：${exportJobId}`}
          description="导出文件包含当前授权组织全量命中行、快照编号与快照时间、过滤条件及行数。"
          action={
            <Button size="small" onClick={() => navigate(`/jobs/${exportJobId}`)}>
              查看导出任务
            </Button>
          }
        />
      ) : null}

      <FilterBar
        ariaLabel="事件中心筛选"
        onSubmit={() => {
          setApplied({
            keyword: draftKeyword.trim(),
            state: draftState,
            level: draftLevel,
            ownerId: draftOwner,
            sort: draftSort,
          });
          setSelectedTargets({});
          resetCursors();
        }}
        onReset={() => {
          setDraftKeyword("");
          setDraftState(undefined);
          setDraftLevel(undefined);
          setDraftOwner(undefined);
          setDraftSort("level_due");
          setApplied({ keyword: "", sort: "level_due" });
          setSelectedTargets({});
          resetCursors();
        }}
      >
        <FilterField label="关键字" htmlFor="risk-keyword">
          <Input
            id="risk-keyword"
            aria-label="事件关键字"
            value={draftKeyword}
            onChange={(event) => setDraftKeyword(event.target.value)}
            placeholder="事件指纹、结论或负责人"
            allowClear
            style={{ minWidth: 190 }}
          />
        </FilterField>
        <FilterField label="状态" htmlFor="risk-state">
          <Select
            id="risk-state"
            aria-label="事件状态"
            allowClear
            value={draftState}
            onChange={(value) => setDraftState(value)}
            style={{ minWidth: 130 }}
            options={Object.entries(STATE_LABELS).map(([value, style]) => ({
              value,
              label: style.label,
            }))}
          />
        </FilterField>
        <FilterField label="等级" htmlFor="risk-level">
          <Select
            id="risk-level"
            aria-label="事件等级"
            allowClear
            value={draftLevel}
            onChange={(value) => setDraftLevel(value)}
            style={{ minWidth: 120 }}
            options={Object.entries(LEVEL_LABELS).map(([value, style]) => ({
              value: Number(value),
              label: style.label,
            }))}
          />
        </FilterField>
        <FilterField label="负责人" htmlFor="risk-owner">
          <Select
            id="risk-owner"
            aria-label="事件负责人"
            allowClear
            value={draftOwner}
            onChange={(value) => setDraftOwner(value)}
            placeholder="全部负责人"
            style={{ minWidth: 170 }}
            options={owners.map((owner) => ({
              value: owner.id,
              label: owner.identity_key,
            }))}
          />
        </FilterField>
        <FilterField label="排序" htmlFor="risk-sort">
          <Select
            id="risk-sort"
            aria-label="事件排序"
            value={draftSort}
            onChange={(value) => setDraftSort(value)}
            style={{ minWidth: 230 }}
            options={SORT_OPTIONS}
          />
        </FilterField>
      </FilterBar>

      {query.isLoading ? <LoadingState label="正在加载事件中心" /> : null}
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
          <div className="ns-grid" aria-label="事件中心汇总">
            <MetricCard title="当前命中事件">
              <span className="ns-metric-value">{rows.length}</span>
            </MetricCard>
            <MetricCard title="待处理">
              <span className="ns-metric-value">{counts.open}</span>
            </MetricCard>
            <MetricCard title="处理中">
              <span className="ns-metric-value">{counts.active}</span>
            </MetricCard>
            <MetricCard title="已关闭 / 已选">
              <span className="ns-metric-value">
                {counts.closed} / {selectedCount}
              </span>
            </MetricCard>
          </div>

          {selectedCount > 0 ? (
            <div className="ns-card order-currency-strip" role="status" aria-label="批量选择提示">
              <strong>已选择 {selectedCount} 条事件</strong>
              <Button size="small" onClick={() => setSelectedTargets({})}>
                清除选择
              </Button>
              <span className="indicator-hint">
                指派时将逐条校验对象权限、当前状态与版本；已关闭或冲突条目仅跳过并列出原因。
              </span>
            </div>
          ) : null}

          {rows.length === 0 ? (
            <EmptyState
              title="当前条件下无风险事件"
              description="可调整关键字、等级、负责人、状态或排序条件后重试。"
              onClear={() => {
                setDraftKeyword("");
                setDraftState(undefined);
                setDraftLevel(undefined);
                setDraftOwner(undefined);
                setDraftSort("level_due");
                setApplied({ keyword: "", sort: "level_due" });
                setSelectedTargets({});
                resetCursors();
              }}
            />
          ) : (
            <DataTable<RiskRow>
              ariaLabel="风险事件列表"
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
              rowAriaLabel={(row) => `查看风险事件 ${row.fingerprint}`}
              mobileFields={[
                {
                  key: "fingerprint",
                  label: "事件",
                  render: (row) => `${row.fingerprint}（#${row.id.slice(-8)}）`,
                },
                {
                  key: "level_state",
                  label: "等级 / 状态",
                  render: (row) =>
                    `${levelLabel(row.level).label} / ${riskState(row.state).label}`,
                },
                {
                  key: "owner",
                  label: "负责人",
                  render: (row) => row.owner_key ?? "未指派",
                },
                { key: "due_at", label: "截止时间", render: (row) => <DateTimeText value={row.due_at} /> },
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
        title={selected ? `风险事件 ${selected.fingerprint}` : "风险事件详情"}
        ariaLabel="风险事件详情"
      >
        {selected ? (
          <div className="ns-detail-stack">
            <Descriptions column={1} bordered size="small">
              <Descriptions.Item label="事件号">{selected.id}</Descriptions.Item>
              <Descriptions.Item label="指纹">{selected.fingerprint}</Descriptions.Item>
              <Descriptions.Item label="等级">
                {levelLabel(selected.level).label}（{selected.level}）
              </Descriptions.Item>
              <Descriptions.Item label="状态">{riskState(selected.state).label}</Descriptions.Item>
              <Descriptions.Item label="责任组织">
                {selected.org_id ? orgLabel(selected.org_id) || selected.org_id : "—"}
              </Descriptions.Item>
              <Descriptions.Item label="负责人">
                {selected.owner_key ?? (selected.owner_id ? selected.owner_id : "未指派")}
              </Descriptions.Item>
              <Descriptions.Item label="首次检测">
                <DateTimeText value={selected.detected_at} />
              </Descriptions.Item>
              <Descriptions.Item label="响应截止">
                <DateTimeText value={selected.due_at} />
              </Descriptions.Item>
              <Descriptions.Item label="首次认领">
                {selected.claimed_at ? <DateTimeText value={selected.claimed_at} /> : "未认领"}
              </Descriptions.Item>
              <Descriptions.Item label="关闭时间">
                {selected.closed_at ? <DateTimeText value={selected.closed_at} /> : "未关闭"}
              </Descriptions.Item>
              <Descriptions.Item label="协同任务">
                {selected.open_task_count ?? 0} 个进行中 / 共 {selected.task_count ?? 0} 个
                {selected.latest_task_state ? ` · 最近 ${selected.latest_task_state}` : ""}
              </Descriptions.Item>
              <Descriptions.Item label="结案结论">
                {selected.conclusion ?? "—"}
              </Descriptions.Item>
              <Descriptions.Item label="内容摘要">
                <code className="ns-digest">{selected.digest}</code>
              </Descriptions.Item>
            </Descriptions>
            {selected.state === "closed" ? (
              <Alert
                type="info"
                showIcon
                title="事件已关闭"
                description="关闭事件保留历史与结论；批量指派时会跳过该条并列出原因。"
              />
            ) : null}
          </div>
        ) : null}
      </DetailDrawer>

      <Modal
        open={assignOpen}
        title="批量指派"
        onCancel={() => setAssignOpen(false)}
        onOk={() => void handleAssign()}
        okText="确认指派"
        cancelText="取消"
        confirmLoading={busy}
        destroyOnHidden
      >
        <div className="policy-form">
          {assignError ? <Alert type="error" showIcon title="指派失败" description={assignError} /> : null}
          <Alert
            type="info"
            showIcon
            title={`将逐条校验 ${selectedCount} 条选中事件`}
            description="已关闭、不属于当前组织、版本已变化或重复选中的事件只跳过该条并在结果中列出原因，其余事件继续指派。"
          />
          <div className="policy-form-grid">
            <label htmlFor="risk-assign-owner">负责人</label>
            <Select
              id="risk-assign-owner"
              aria-label="指派负责人"
              value={assignOwner}
              onChange={(value) => setAssignOwner(value)}
              placeholder="选择当前组织有效人员"
              options={owners.map((owner) => ({
                value: owner.id,
                label: owner.identity_key,
              }))}
            />
            <label htmlFor="risk-assign-reason">指派原因</label>
            <Input.TextArea
              id="risk-assign-reason"
              aria-label="指派原因"
              rows={3}
              value={assignReason}
              onChange={(event) => setAssignReason(event.target.value)}
              placeholder="请填写指派依据"
            />
          </div>
        </div>
      </Modal>

      <Modal
        open={assignResult !== null}
        title="批量指派结果"
        onCancel={() => setAssignResult(null)}
        footer={
          <Button type="primary" onClick={() => setAssignResult(null)}>
            关闭
          </Button>
        }
        destroyOnHidden
      >
        {assignResult ? (
          <div className="policy-form">
            <Alert
              type={
                assignResult.state === "succeeded"
                  ? "success"
                  : assignResult.state === "partial"
                    ? "warning"
                    : "error"
              }
              showIcon
              title={`任务状态：${
                assignResult.state === "succeeded"
                  ? "全部成功"
                  : assignResult.state === "partial"
                    ? "部分成功"
                    : "全部失败"
              }`}
              description={`成功 ${assignResult.result_ids.length} 条，跳过/拒绝 ${assignResult.failures.length} 条。`}
            />
            {assignResult.result_ids.length > 0 ? (
              <div>
                <strong>已成功指派：</strong>
                {assignResult.result_ids.map((id) => `${id.slice(0, 8)}…`).join("、")}
              </div>
            ) : null}
            {assignResult.failures.length > 0 ? (
              <Table<AssignFailure>
                rowKey={(row) => `${row.id}-${row.code ?? ""}-${row.reason ?? ""}`}
                size="small"
                pagination={false}
                scroll={{ x: 560 }}
                columns={failureColumns}
                dataSource={assignResult.failures}
                aria-label="批量指派跳过原因表"
              />
            ) : null}
          </div>
        ) : null}
      </Modal>
    </>
  );
}
