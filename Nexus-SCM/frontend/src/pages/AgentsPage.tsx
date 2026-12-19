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

type AgentRow = components["schemas"]["AgentsRow"];
type AgentPage = components["schemas"]["AgentsRowPage"];
type RecentRun = NonNullable<AgentRow["recent_runs"]>[number];

interface QueryFailure {
  ok: false;
  status: number;
  problem?: Problem;
}
interface QuerySuccess {
  ok: true;
  page: AgentPage;
  status: number;
}

const STATE_LABELS: Record<string, { label: string; color: string }> = {
  active: { label: "运行中", color: "success" },
  paused: { label: "已停用", color: "warning" },
};

const OUTCOME_LABELS: Record<string, { label: string; color: string }> = {
  ok: { label: "成功", color: "success" },
  running: { label: "执行中", color: "blue" },
  degraded: { label: "降级", color: "warning" },
  failed: { label: "失败", color: "error" },
  blocked: { label: "已阻断", color: "error" },
  budget_exceeded: { label: "费用熔断", color: "error" },
  token_limit: { label: "令牌超限", color: "error" },
  timeout: { label: "超时", color: "error" },
  tool_error: { label: "工具失败", color: "error" },
  step_limit: { label: "步骤超限", color: "warning" },
};

function formatRate(value?: string): string {
  if (value === undefined) return "—";
  const numeric = Number(value);
  if (!Number.isFinite(numeric)) return value;
  return `${(numeric * 100).toFixed(2)}%`;
}

function outcomeLabel(value: string): { label: string; color: string } {
  return OUTCOME_LABELS[value] ?? { label: value, color: "default" };
}

function orgText(orgId?: string): string {
  if (!orgId) return "—";
  const label = orgLabel(orgId);
  return label || `${orgId.slice(0, 8)}…`;
}

export function AgentsPage() {
  const api = useApi();
  const session = useSession();
  const [messageApi, contextHolder] = message.useMessage();
  const canRun = hasPermission(session.permissions, "agents.run");
  const canPause = hasPermission(session.permissions, "agents.pause");

  const [draftKeyword, setDraftKeyword] = useState("");
  const [draftState, setDraftState] = useState<string | undefined>(undefined);
  const [applied, setApplied] = useState<{ keyword: string; state?: string }>({ keyword: "" });
  const [cursors, setCursors] = useState<(string | undefined)[]>([undefined]);
  const [cursorIndex, setCursorIndex] = useState(0);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [pauseOpen, setPauseOpen] = useState(false);
  const [pauseReason, setPauseReason] = useState("");
  const [pauseError, setPauseError] = useState<string | null>(null);

  const currentCursor = cursors[cursorIndex];
  const query = useQuery({
    queryKey: listQueryKey({
      resource: "agents",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: applied,
      cursor: currentCursor ?? null,
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && session.status === "authenticated"),
    queryFn: async (): Promise<QuerySuccess | QueryFailure> => {
      const result = await api.get("/agents", {
        query: {
          keyword: applied.keyword.trim() || undefined,
          state: applied.state,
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
  const selected = useMemo(
    () => (selectedId ? rows.find((row) => row.id === selectedId) ?? null : null),
    [rows, selectedId],
  );
  const costRedacted = useMemo(
    () => Boolean(pageData?.redacted?.some((field) => field === "cost" || field === "budget")),
    [pageData],
  );
  const counts = useMemo(() => {
    const active = rows.filter((row) => row.state === "active").length;
    const paused = rows.filter((row) => row.state === "paused").length;
    const success = rows.reduce((sum, row) => sum + (row.success_count ?? 0), 0);
    const failed = rows.reduce((sum, row) => sum + (row.failed_count ?? 0), 0);
    const cost = rows.reduce((sum, row) => sum + Number(row.total_cost ?? 0), 0);
    return { active, paused, success, failed, cost };
  }, [rows]);

  const handleRun = async () => {
    if (!selected) return;
    if (!pageData?.snapshot_id) {
      messageApi.warning("当前没有可用的封存快照，无法启动手动运行");
      return;
    }
    setBusy(true);
    try {
      const result = await api.post("/agents/run", {
        body: {
          id: selected.id,
          expected_version: selected.row_ver,
          snapshot_id: pageData.snapshot_id,
        },
        idempotencyKey: createIntentKey(),
      });
      if (result.error || !result.data) {
        messageApi.error(result.error?.message ?? `运行失败（${result.status}）`);
        return;
      }
      await query.refetch();
      messageApi.success("已提交手动运行，仅处理授权范围内的只读对象");
    } catch (error) {
      messageApi.error(error instanceof Error ? error.message : "运行失败，请稍后重试");
    } finally {
      setBusy(false);
    }
  };

  const openPauseModal = () => {
    setPauseReason("");
    setPauseError(null);
    setPauseOpen(true);
  };

  const handlePause = async () => {
    if (!selected) return;
    if (!pauseReason.trim()) {
      setPauseError("请填写停用原因");
      return;
    }
    setBusy(true);
    setPauseError(null);
    try {
      const result = await api.post("/agents/pause", {
        body: {
          id: selected.id,
          expected_version: selected.row_ver,
          reason: pauseReason.trim(),
        },
        idempotencyKey: createIntentKey(),
      });
      if (result.error || !result.data) {
        setPauseError(result.error?.message ?? `停用失败（${result.status}）`);
        return;
      }
      setPauseOpen(false);
      await query.refetch();
      messageApi.success("智能体已停用：不再启动新任务，已发动作保留对账");
    } catch (error) {
      setPauseError(error instanceof Error ? error.message : "停用失败，请稍后重试");
    } finally {
      setBusy(false);
    }
  };

  const columns: ColumnsType<AgentRow> = useMemo(
    () => [
      {
        title: "智能体 / 职责",
        key: "name",
        width: 205,
        render: (_: unknown, row) => (
          <div>
            <div>{row.name}</div>
            <div className="indicator-hint">{row.responsibility || "职责待补充"}</div>
          </div>
        ),
      },
      {
        title: "责任组织",
        dataIndex: "org_id",
        key: "org_id",
        width: 110,
        render: (value?: string) => orgText(value),
      },
      {
        title: "状态",
        key: "state",
        width: 90,
        render: (_: unknown, row) => {
          const style = STATE_LABELS[row.state] ?? { label: row.state, color: "default" };
          return (
            <Tag color={style.color} aria-label={`智能体状态：${style.label}`}>
              {style.label}
            </Tag>
          );
        },
      },
      {
        title: "允许工具",
        key: "tools",
        width: 170,
        render: (_: unknown, row) => (
          <div className="agent-tool-tags">
            {(row.allowed_tools ?? []).map((tool) => (
              <Tag key={tool}>{tool}</Tag>
            ))}
          </div>
        ),
      },
      {
        title: "成功 / 失败 / 失败率",
        key: "runs",
        width: 155,
        render: (_: unknown, row) => (
          <div>
            <div>
              {row.success_count ?? 0} / {row.failed_count ?? 0} / {formatRate(row.failure_rate)}
            </div>
            <div className="indicator-hint">共 {row.run_count ?? 0} 次运行</div>
          </div>
        ),
      },
      {
        title: "调用费用",
        key: "cost",
        width: 110,
        render: (_: unknown, row) =>
          costRedacted
            ? "已脱敏"
            : row.total_cost !== undefined
              ? `${row.total_cost} ${row.currency ?? ""}`.trim()
              : "—",
      },
      {
        title: "最近成功时间",
        key: "last_success_at",
        width: 150,
        render: (_: unknown, row) =>
          row.last_success_at ? <DateTimeText value={row.last_success_at} /> : "暂无成功记录",
      },
    ],
    [costRedacted],
  );

  const runColumns: ColumnsType<RecentRun> = useMemo(
    () => [
      {
        title: "运行号",
        dataIndex: "id",
        key: "id",
        width: 120,
        render: (value: string) => `${value.slice(0, 8)}…`,
      },
      {
        title: "结果",
        dataIndex: "outcome",
        key: "outcome",
        width: 110,
        render: (value: string) => {
          const style = outcomeLabel(value);
          return <Tag color={style.color}>{style.label}</Tag>;
        },
      },
      { title: "模型", dataIndex: "model", key: "model", width: 140 },
      {
        title: "费用 / 令牌",
        key: "usage",
        width: 150,
        render: (_: unknown, row) => (
          <span>
            {costRedacted || row.cost === undefined
              ? "费用已脱敏"
              : `${row.cost} ${row.currency ?? ""}`}
            {" · "}
            {row.tokens} 令牌
          </span>
        ),
      },
      {
        title: "时间",
        dataIndex: "created_at",
        key: "created_at",
        width: 180,
        render: (value: string) => <DateTimeText value={value} />,
      },
    ],
    [costRedacted],
  );

  return (
    <>
      {contextHolder}
      <PageHeader
        objectName="智能体管理"
        objectCode="AGENTS"
        title="智能体管理"
        subtitle="区分智能体职责、责任组织与运行状态；支持手动运行、停用、失败趋势与调用费用核对。停用后定时任务不再启动，已发动作保留对账。"
        dataTime={pageData?.as_of ? new Date(pageData.as_of).toLocaleString("zh-CN") : "待核验"}
        scope={session.orgId ? orgLabel(session.orgId) : "当前授权组织"}
        snapshot={pageData?.snapshot_id ? `${pageData.snapshot_id.slice(0, 8)}…` : "未发布"}
      />

      <FilterBar
        ariaLabel="智能体筛选"
        onSubmit={() => {
          setApplied({ keyword: draftKeyword.trim(), state: draftState });
          setCursors([undefined]);
          setCursorIndex(0);
        }}
        onReset={() => {
          setDraftKeyword("");
          setDraftState(undefined);
          setApplied({ keyword: "" });
          setCursors([undefined]);
          setCursorIndex(0);
        }}
      >
        <FilterField label="关键字" htmlFor="agent-keyword">
          <Input
            id="agent-keyword"
            aria-label="智能体关键字"
            value={draftKeyword}
            onChange={(event) => setDraftKeyword(event.target.value)}
            placeholder="名称或职责"
            allowClear
            style={{ minWidth: 200 }}
          />
        </FilterField>
        <FilterField label="运行状态" htmlFor="agent-state">
          <Select
            id="agent-state"
            aria-label="智能体运行状态"
            allowClear
            value={draftState}
            onChange={(value) => setDraftState(value)}
            style={{ minWidth: 150 }}
            options={Object.entries(STATE_LABELS).map(([value, style]) => ({
              value,
              label: style.label,
            }))}
          />
        </FilterField>
      </FilterBar>

      {query.isLoading ? <LoadingState label="正在加载智能体目录" /> : null}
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
          {costRedacted ? (
            <Alert
              type="info"
              showIcon
              className="indicator-na-alert"
              title="费用字段已脱敏"
              description="当前身份无费用/预算字段权限，调用费用与预算不显示。"
            />
          ) : null}
          <div className="ns-grid" aria-label="智能体管理汇总">
            <MetricCard title="智能体总数">
              <span className="ns-metric-value">{rows.length}</span>
            </MetricCard>
            <MetricCard title="运行中 / 已停用">
              <span className="ns-metric-value">
                {counts.active} / {counts.paused}
              </span>
            </MetricCard>
            <MetricCard title="成功 / 失败运行">
              <span className="ns-metric-value">
                {counts.success} / {counts.failed}
              </span>
            </MetricCard>
            <MetricCard title="累计调用费用">
              <span className="ns-metric-value">
                {costRedacted ? "已脱敏" : `${counts.cost.toFixed(2)} CNY`}
              </span>
            </MetricCard>
          </div>

          {rows.length === 0 ? (
            <EmptyState
              title="当前条件下无智能体"
              description="请调整关键字或运行状态筛选后重试。"
              onClear={() => {
                setDraftKeyword("");
                setDraftState(undefined);
                setApplied({ keyword: "" });
                setCursors([undefined]);
                setCursorIndex(0);
              }}
            />
          ) : (
            <DataTable<AgentRow>
              ariaLabel="智能体目录"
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
              rowAriaLabel={(row) => `查看智能体 ${row.name}`}
              mobileFields={[
                { key: "name", label: "智能体", render: (row) => row.name },
                { key: "org", label: "责任组织", render: (row) => orgText(row.org_id) },
                {
                  key: "state",
                  label: "状态",
                  render: (row) => STATE_LABELS[row.state]?.label ?? row.state,
                },
                {
                  key: "runs",
                  label: "运行",
                  render: (row) =>
                    `成功 ${row.success_count ?? 0} / 失败 ${row.failed_count ?? 0} / 失败率 ${formatRate(row.failure_rate)}`,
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
        width={680}
        title={selected ? `智能体 ${selected.name}` : "智能体详情"}
        ariaLabel="智能体详情"
        footer={
          selected ? (
            <div className="policy-drawer-actions">
              {canRun && selected.state === "active" ? (
                <Button
                  type="primary"
                  loading={busy}
                  disabled={!pageData?.snapshot_id}
                  onClick={() => void handleRun()}
                >
                  手动运行
                </Button>
              ) : null}
              {canPause && selected.state === "active" ? (
                <Button danger onClick={openPauseModal}>
                  停用智能体
                </Button>
              ) : null}
            </div>
          ) : null
        }
      >
        {selected ? (
          <div className="ns-detail-stack">
            {selected.state === "paused" ? (
              <Alert
                type="warning"
                showIcon
                title="智能体已停用"
                description={`${selected.pause_reason ?? "已人工停用"}。停用后不再启动新的手动或定时任务；在途运行与已发动作保留对账。`}
              />
            ) : null}
            <Descriptions column={1} bordered size="small">
              <Descriptions.Item label="名称 / 版本">
                {selected.name} · rev{selected.rev}
              </Descriptions.Item>
              <Descriptions.Item label="职责">
                {selected.responsibility || "职责待补充"}
              </Descriptions.Item>
              <Descriptions.Item label="责任组织">{orgText(selected.org_id)}</Descriptions.Item>
              <Descriptions.Item label="服务身份">
                {selected.identity_id ? `${selected.identity_id.slice(0, 8)}…` : "—"}
              </Descriptions.Item>
              <Descriptions.Item label="运行状态">
                {STATE_LABELS[selected.state]?.label ?? selected.state}
              </Descriptions.Item>
              <Descriptions.Item label="允许职责 / 工具">
                <div className="agent-tool-tags">
                  {(selected.allowed_tools ?? []).map((tool) => (
                    <Tag key={tool}>{tool}</Tag>
                  ))}
                </div>
              </Descriptions.Item>
              <Descriptions.Item label="费用上限 / 累计费用">
                {costRedacted
                  ? "已脱敏（无费用字段权限）"
                  : `${selected.budget ?? "—"} / ${selected.total_cost ?? "0"} ${
                      selected.currency ?? ""
                    }`.trim()}
              </Descriptions.Item>
              <Descriptions.Item label="运行统计">
                共 {selected.run_count ?? 0} 次 · 成功 {selected.success_count ?? 0} 次 · 失败{" "}
                {selected.failed_count ?? 0} 次 · 失败率 {formatRate(selected.failure_rate)}
              </Descriptions.Item>
              <Descriptions.Item label="最近运行">
                {selected.last_run_id ? `${selected.last_run_id.slice(0, 8)}…` : "暂无运行"}
              </Descriptions.Item>
              <Descriptions.Item label="最近成功时间">
                {selected.last_success_at ? (
                  <DateTimeText value={selected.last_success_at} />
                ) : (
                  "暂无成功记录"
                )}
              </Descriptions.Item>
              {selected.paused_at ? (
                <Descriptions.Item label="停用时间">
                  <DateTimeText value={selected.paused_at} />
                </Descriptions.Item>
              ) : null}
              {selected.pause_reason ? (
                <Descriptions.Item label="停用原因">{selected.pause_reason}</Descriptions.Item>
              ) : null}
              <Descriptions.Item label="内容摘要">
                <code className="ns-digest">{selected.digest}</code>
              </Descriptions.Item>
            </Descriptions>

            <section aria-label="失败趋势与运行记录" className="indicator-detail-section">
              <h3>失败趋势与运行记录</h3>
              <p className="indicator-hint">
                成功数 {selected.success_count ?? 0} · 失败数 {selected.failed_count ?? 0} · 失败率{" "}
                {formatRate(selected.failure_rate)} · 累计令牌 {selected.total_tokens ?? 0}
              </p>
              {selected.recent_runs && selected.recent_runs.length > 0 ? (
                <Table<RecentRun>
                  rowKey="id"
                  size="small"
                  pagination={false}
                  scroll={{ x: 700 }}
                  columns={runColumns}
                  dataSource={selected.recent_runs}
                  aria-label="最近运行记录表"
                />
              ) : (
                <p className="indicator-hint">该智能体尚无运行记录。手动运行仅调用授权只读工具。</p>
              )}
            </section>
          </div>
        ) : null}
      </DetailDrawer>

      <Modal
        open={pauseOpen}
        title="停用智能体"
        onCancel={() => setPauseOpen(false)}
        onOk={() => void handlePause()}
        okText="确认停用"
        okButtonProps={{ danger: true }}
        cancelText="取消"
        confirmLoading={busy}
        destroyOnHidden
      >
        <div className="policy-form">
          {pauseError ? <Alert type="error" showIcon title="停用失败" description={pauseError} /> : null}
          <Alert
            type="warning"
            showIcon
            title="停用影响"
            description="停用后不再启动新的手动或定时任务；执行中的运行与已发动作不会被删除，回执继续保留对账。"
          />
          <div className="policy-form-grid">
            <label htmlFor="agent-pause-reason">停用原因</label>
            <Input.TextArea
              id="agent-pause-reason"
              aria-label="停用原因"
              rows={3}
              value={pauseReason}
              onChange={(event) => setPauseReason(event.target.value)}
              placeholder="请填写停用原因与复核说明"
            />
          </div>
        </div>
      </Modal>
    </>
  );
}
