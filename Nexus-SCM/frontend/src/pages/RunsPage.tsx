import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useNavigate } from "react-router";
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

type RunRow = components["schemas"]["RunsRow"];
type RunPage = components["schemas"]["RunsRowPage"];
type RunToolCall = components["schemas"]["RunsToolCall"];
type RunCitation = components["schemas"]["RunsCitation"];
type RunAgentBrief = components["schemas"]["RunsAgentBrief"];

interface QueryFailure {
  ok: false;
  status: number;
  problem?: Problem;
}
interface QuerySuccess {
  ok: true;
  page: RunPage;
  status: number;
}

const OUTCOME_LABELS: Record<string, { label: string; color: string }> = {
  ok: { label: "成功", color: "success" },
  partial: { label: "部分完成", color: "warning" },
  degraded: { label: "已降级", color: "orange" },
  blocked: { label: "已阻断", color: "error" },
  replayed: { label: "已重放（只读）", color: "blue" },
  replay_failed: { label: "重放失败", color: "error" },
};

function outcomeInfo(value?: string): { label: string; color: string } {
  if (!value) return { label: "—", color: "default" };
  return OUTCOME_LABELS[value] ?? { label: value, color: "default" };
}

function durationText(value?: number): string {
  if (value === undefined) return "—";
  if (value < 1000) return `${value} ms`;
  return `${(value / 1000).toFixed(2)} s`;
}

export function RunsPage() {
  const api = useApi();
  const session = useSession();
  const navigate = useNavigate();
  const [messageApi, contextHolder] = message.useMessage();
  const canReplay = hasPermission(session.permissions, "runs.replay");
  const canExport = hasPermission(session.permissions, "runs.export");

  const [draftTrace, setDraftTrace] = useState("");
  const [draftOutcome, setDraftOutcome] = useState<string | undefined>(undefined);
  const [draftAgent, setDraftAgent] = useState<string | undefined>(undefined);
  const [applied, setApplied] = useState<{
    trace: string;
    outcome?: string;
    agentId?: string;
  }>({ trace: "" });
  const [refreshSeq, setRefreshSeq] = useState(0);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const [exportJobId, setExportJobId] = useState<string | null>(null);

  const [exportOpen, setExportOpen] = useState(false);
  const [exportReason, setExportReason] = useState("");
  const [exportError, setExportError] = useState<string | null>(null);

  const query = useQuery({
    queryKey: listQueryKey({
      resource: "runs",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: { ...applied, refresh: refreshSeq },
      cursor: null,
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && session.status === "authenticated"),
    queryFn: async (): Promise<QuerySuccess | QueryFailure> => {
      const result = await api.get("/runs", {
        query: {
          trace: applied.trace.trim() || undefined,
          outcome: applied.outcome,
          agent_id: applied.agentId,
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
  const agents = useMemo(() => pageData?.agents ?? [], [pageData]);
  const summary = pageData?.summary ?? null;
  const selected = useMemo(() => {
    if (selectedId) {
      const found = rows.find((row) => row.id === selectedId);
      if (found) return found;
    }
    return rows[0] ?? null;
  }, [rows, selectedId]);

  const waitJob = async (jobId: string) => {
    const job = await api.get("/jobs/{job_id}", { path: { job_id: jobId } });
    if (!job.data) {
      return { ok: false as const, message: job.error?.message ?? `任务状态查询失败（${job.status}）` };
    }
    const data = job.data as unknown as {
      state: string;
      result_ids?: string[];
      file_id?: string;
      error?: { message?: string };
    };
    if (data.state === "failed") {
      return { ok: false as const, message: data.error?.message ?? "任务执行失败" };
    }
    return {
      ok: true as const,
      runId: data.result_ids?.[0] ?? null,
      fileId: data.file_id ?? null,
    };
  };

  const replayStep = async (call: RunToolCall) => {
    if (!selected) return;
    setBusy(true);
    setActionError(null);
    try {
      const result = await api.post("/runs/replay", {
        body: {
          id: selected.id,
          expected_version: selected.row_ver,
          step: call.step,
        } as components["schemas"]["RunsReplayInput"],
        idempotencyKey: createIntentKey(),
      });
      if (result.error || !result.data) {
        setActionError(result.error?.message ?? `重放失败（${result.status}）`);
        return;
      }
      const job = await waitJob(result.data.job_id);
      if (!job.ok) {
        setActionError(job.message);
        return;
      }
      if (job.runId) setSelectedId(job.runId);
      setRefreshSeq((value) => value + 1);
      await query.refetch();
      messageApi.success("已生成关联原运行的只读重放记录，未重复触发已成功写入的动作");
    } catch (error) {
      setActionError(error instanceof Error ? error.message : "重放失败，请稍后重试");
    } finally {
      setBusy(false);
    }
  };

  const openExport = () => {
    setExportReason("");
    setExportError(null);
    setExportOpen(true);
  };

  const handleExport = async () => {
    if (!selected) return;
    if (!exportReason.trim()) {
      setExportError("请填写导出理由");
      return;
    }
    setBusy(true);
    setExportError(null);
    try {
      const result = await api.post("/runs/export", {
        body: {
          id: selected.id,
          expected_version: selected.row_ver,
          reason: exportReason.trim(),
        } as components["schemas"]["RunsExportInput"],
        idempotencyKey: createIntentKey(),
      });
      if (result.error || !result.data) {
        setExportError(result.error?.message ?? `导出失败（${result.status}）`);
        return;
      }
      const job = await waitJob(result.data.job_id);
      if (!job.ok) {
        setExportError(job.message);
        return;
      }
      setExportOpen(false);
      setExportJobId(result.data.job_id);
      messageApi.success("导出任务已提交：证据文件包含模型标识、人工修订与脱敏工具参数");
    } catch (error) {
      setExportError(error instanceof Error ? error.message : "导出失败，请稍后重试");
    } finally {
      setBusy(false);
    }
  };

  const columns: ColumnsType<RunRow> = useMemo(
    () => [
      {
        title: "运行 / 关联号",
        key: "run",
        width: 175,
        render: (_: unknown, row) => (
          <div>
            <div>#{row.id.slice(0, 8)}</div>
            <div className="indicator-hint">{row.trace ?? "无关联号"} · {row.model}</div>
          </div>
        ),
      },
      {
        title: "智能体 / 操作者",
        key: "agent",
        width: 120,
        render: (_: unknown, row) => (
          <div>
            <div>{row.agent_name ?? "—"}</div>
            <div className="indicator-hint">
              {row.actor_id ? `${row.actor_id.slice(0, 8)}…` : "—"}
            </div>
          </div>
        ),
      },
      {
        title: "结果",
        key: "outcome",
        width: 128,
        render: (_: unknown, row) => {
          const info = outcomeInfo(row.outcome);
          return (
            <span>
              <Tag color={info.color}>{info.label}</Tag>
              {row.replay_of ? <Tag color="blue">重放</Tag> : null}
            </span>
          );
        },
      },
      {
        title: "费用 / 令牌 / 耗时",
        key: "metrics",
        width: 150,
        render: (_: unknown, row) => (
          <div>
            <div>
              {row.cost} {row.currency} · {row.tokens} tokens
            </div>
            <div className="indicator-hint">{durationText(row.duration_ms)}</div>
          </div>
        ),
      },
      {
        title: "工具（错/写）",
        key: "tools",
        width: 112,
        render: (_: unknown, row) =>
          `${row.tool_count ?? 0}（${row.error_tool_call_count ?? 0}/${row.write_tool_call_count ?? 0}）`,
      },
      {
        title: "人工修订 / 重放关联",
        key: "manual",
        width: 160,
        render: (_: unknown, row) => (
          <div>
            <div>{row.manual_revision ?? "—"}</div>
            {row.replay_of ? (
              <div className="indicator-hint">
                原运行 #{row.replay_of.slice(0, 8)} 第 {row.replay_step} 步
              </div>
            ) : null}
          </div>
        ),
      },
      {
        title: "创建时间",
        dataIndex: "created_at",
        key: "created_at",
        width: 150,
        render: (value?: string) => (value ? <DateTimeText value={value} /> : "—"),
      },
    ],
    [],
  );

  const toolColumns: ColumnsType<RunToolCall> = [
      { title: "步骤", dataIndex: "step", key: "step", width: 56 },
      { title: "工具", dataIndex: "tool", key: "tool", width: 155 },
      {
        title: "类型",
        dataIndex: "is_write",
        key: "is_write",
        width: 84,
        render: (value: boolean) =>
          value ? <Tag color="red">写操作</Tag> : <Tag color="blue">只读</Tag>,
      },
      {
        title: "结果",
        dataIndex: "outcome",
        key: "outcome",
        width: 96,
        render: (value: string) =>
          value === "ok" ? <Tag color="success">成功</Tag> : <Tag color="warning">{value}</Tag>,
      },
      {
        title: "耗时",
        dataIndex: "duration_ms",
        key: "duration_ms",
        width: 84,
        render: (value: number) => durationText(value),
      },
      {
        title: "错误",
        dataIndex: "error_text",
        key: "error_text",
        width: 180,
        render: (value?: string) => value ?? "—",
      },
      {
        title: "脱敏工具参数 / 摘要",
        key: "params",
        width: 260,
        render: (_: unknown, row) => (
          <div>
            <details>
              <summary>展开工具参数（第{row.step}步）</summary>
              <pre className="assistant-answer" style={{ marginTop: 6, fontSize: 12 }}>
                {JSON.stringify(row.params ?? {}, null, 2)}
              </pre>
            </details>
            {(row.redacted_fields ?? []).length > 0 ? (
              <div className="indicator-hint">
                已脱敏字段：{(row.redacted_fields ?? []).join("、")}
              </div>
            ) : null}
            <div className="indicator-hint">
              请求键 {row.request_key} · 摘要 {row.args_hash.slice(0, 18)}…
            </div>
          </div>
        ),
      },
      {
        title: "操作",
        key: "action",
        width: 130,
        render: (_: unknown, row) => {
          if (row.is_write) return <Tag>禁止重放</Tag>;
          if ((row.redacted_fields ?? []).length > 0) return <Tag>含敏感参数</Tag>;
          if (!canReplay) return "—";
          return (
            <Button
              size="small"
              loading={busy}
              aria-label={`重放只读步骤 ${row.step}`}
              onClick={(event) => {
                event.stopPropagation();
                void replayStep(row);
              }}
            >
              重放只读步骤
            </Button>
          );
        },
      },
  ];

  const citationColumns: ColumnsType<RunCitation> = useMemo(
    () => [
      {
        title: "来源标识",
        dataIndex: "source_key",
        key: "source_key",
        width: 140,
        render: (value?: string) => value ?? "—",
      },
      {
        title: "引用定位",
        dataIndex: "locator",
        key: "locator",
        width: 210,
        render: (value: string) => <code>{value}</code>,
      },
      { title: "证据片段", dataIndex: "fragment", key: "fragment" },
      {
        title: "状态",
        dataIndex: "invalid",
        key: "invalid",
        width: 84,
        render: (value: boolean) =>
          value ? <Tag color="red">已失效</Tag> : <Tag color="success">有效</Tag>,
      },
    ],
    [],
  );

  const costSummary = useMemo(
    () =>
      (summary?.cost_totals ?? [])
        .map((entry) => `${entry.amount} ${entry.currency}`)
        .join(" / ") || "0",
    [summary],
  );

  return (
    <>
      {contextHolder}
      <PageHeader
        objectName="运行日志"
        objectCode="RUNS"
        title="运行日志"
        subtitle="按关联号追踪运行步骤耗时、费用与错误；展开工具参数按敏感字段脱敏；仅允许重放只读步骤，失败步骤重跑不会重复触发已成功写入的动作；导出运行证据包含模型标识与人工修订。"
        dataTime={pageData?.as_of ? new Date(pageData.as_of).toLocaleString("zh-CN") : "待核验"}
        scope={session.orgId ? orgLabel(session.orgId) : "当前授权组织"}
        snapshot={pageData?.snapshot_id ? `${pageData.snapshot_id.slice(0, 8)}…` : "未发布"}
      />

      <FilterBar
        ariaLabel="运行日志筛选"
        onSubmit={() => {
          setApplied({
            trace: draftTrace.trim(),
            outcome: draftOutcome,
            agentId: draftAgent,
          });
          setRefreshSeq((value) => value + 1);
          setSelectedId(null);
        }}
        onReset={() => {
          setDraftTrace("");
          setDraftOutcome(undefined);
          setDraftAgent(undefined);
          setApplied({ trace: "" });
          setRefreshSeq((value) => value + 1);
          setSelectedId(null);
        }}
      >
        <FilterField label="关联号" htmlFor="runs-trace">
          <Input
            id="runs-trace"
            aria-label="关联号筛选"
            value={draftTrace}
            onChange={(event) => setDraftTrace(event.target.value)}
            placeholder="例如 tr-p48-demo-001"
            allowClear
            style={{ minWidth: 220 }}
          />
        </FilterField>
        <FilterField label="结果" htmlFor="runs-outcome">
          <Select
            id="runs-outcome"
            aria-label="运行结果筛选"
            allowClear
            value={draftOutcome}
            onChange={(value) => setDraftOutcome(value)}
            placeholder="全部结果"
            style={{ minWidth: 150 }}
            options={Object.entries(OUTCOME_LABELS).map(([value, info]) => ({
              value,
              label: info.label,
            }))}
          />
        </FilterField>
        <FilterField label="智能体" htmlFor="runs-agent">
          <Select
            id="runs-agent"
            aria-label="智能体筛选"
            allowClear
            value={draftAgent}
            onChange={(value) => setDraftAgent(value)}
            placeholder="全部智能体"
            style={{ minWidth: 200 }}
            options={agents.map((agent: RunAgentBrief) => ({
              value: agent.id,
              label: agent.name,
            }))}
          />
        </FilterField>
      </FilterBar>

      {exportJobId ? (
        <Alert
          type="success"
          showIcon
          className="indicator-na-alert"
          title={`运行证据导出任务已提交：${exportJobId}`}
          description="导出文件包含模型标识、人工修订、步骤耗时、脱敏工具参数与引用。"
          action={
            <Button size="small" onClick={() => navigate(`/jobs/${exportJobId}`)}>
              查看导出任务
            </Button>
          }
        />
      ) : null}

      {query.isLoading ? <LoadingState label="正在加载运行日志" /> : null}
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
          <div className="ns-grid" aria-label="运行日志汇总">
            <MetricCard title="运行记录 / 成功">
              <span className="ns-metric-value">
                {summary?.run_count ?? rows.length} / {summary?.ok_count ?? 0}
              </span>
            </MetricCard>
            <MetricCard title="工具错误 / 写调用">
              <span className="ns-metric-value">
                {summary?.error_tool_calls ?? 0} / {summary?.write_tool_calls ?? 0}
              </span>
            </MetricCard>
            <MetricCard title="只读重放记录">
              <span className="ns-metric-value">{summary?.replayed_count ?? 0}</span>
            </MetricCard>
            <MetricCard title="总费用 / 令牌">
              <span className="ns-metric-value">
                {costSummary} / {summary?.total_tokens ?? 0}
              </span>
            </MetricCard>
          </div>

          <Alert
            type="info"
            showIcon
            className="indicator-na-alert"
            title="运行日志安全口径"
            description="工具参数中的金额、成本、预算、价格、价值、工时及 token/secret/password 等字段统一脱敏为 [REDACTED]；重放只执行所选只读步骤并生成关联原运行的新记录，写操作步骤与含敏感参数步骤禁止重放。"
          />

          {rows.length === 0 ? (
            <EmptyState
              title="当前条件下无运行记录"
              description="可调整关联号、结果或智能体筛选后重试。"
              onClear={() => {
                setDraftTrace("");
                setDraftOutcome(undefined);
                setDraftAgent(undefined);
                setApplied({ trace: "" });
                setRefreshSeq((value) => value + 1);
                setSelectedId(null);
              }}
            />
          ) : (
            <DataTable<RunRow>
              ariaLabel="运行日志列表"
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
              rowAriaLabel={(row) => `查看运行记录 ${row.id}`}
              mobileFields={[
                {
                  key: "run",
                  label: "运行 / 关联号",
                  render: (row) => `${row.id.slice(0, 8)} · ${row.trace ?? "无关联号"}`,
                },
                {
                  key: "outcome",
                  label: "结果",
                  render: (row) => outcomeInfo(row.outcome).label,
                },
                {
                  key: "tools",
                  label: "工具（错/写）",
                  render: (row) =>
                    `${row.tool_count ?? 0}（${row.error_tool_call_count ?? 0}/${row.write_tool_call_count ?? 0}）`,
                },
                {
                  key: "cost",
                  label: "费用 / 耗时",
                  render: (row) => `${row.cost} ${row.currency} · ${durationText(row.duration_ms)}`,
                },
              ]}
            />
          )}
        </>
      ) : null}

      <DetailDrawer
        open={drawerOpen}
        onClose={() => setDrawerOpen(false)}
        width={840}
        title={selected ? `运行记录 ${selected.id}` : "运行记录详情"}
        ariaLabel="运行记录详情"
        footer={
          selected && canExport ? (
            <div className="policy-drawer-actions">
              <Button onClick={openExport}>导出证据</Button>
            </div>
          ) : null
        }
      >
        {selected ? (
          <div className="ns-detail-stack">
            {selected.replay_of ? (
              <Alert
                type="info"
                showIcon
                title="只读重放记录：关联原运行的新记录"
                description={`原运行 ${selected.replay_of} 第 ${selected.replay_step} 步；仅执行所选只读步骤，未重复触发已成功写入的动作。`}
              />
            ) : null}
            {selected.write_tool_call_count && selected.write_tool_call_count > 0 ? (
              <Alert
                type="warning"
                showIcon
                title="含外部写入步骤：写操作禁止重放"
                description="重放只允许只读步骤；已成功写入的动作不会被重跑，避免重复副作用。"
              />
            ) : null}
            {selected.manual_revision ? (
              <Alert
                type="info"
                showIcon
                title="人工修订记录"
                description={`${selected.manual_revision}（修订人 ${
                  selected.revised_by ?? "—"
                }，${selected.revised_at ? new Date(selected.revised_at).toLocaleString("zh-CN") : "—"}）`}
              />
            ) : null}
            {actionError ? (
              <Alert type="error" showIcon title="操作失败" description={actionError} />
            ) : null}

            <Descriptions column={1} bordered size="small">
              <Descriptions.Item label="运行 / 版本">
                {selected.id} · v{selected.row_ver}
              </Descriptions.Item>
              <Descriptions.Item label="模型 / 关联号">
                {selected.model} · {selected.trace ?? "无关联号"}
              </Descriptions.Item>
              <Descriptions.Item label="智能体 / 操作者">
                {selected.agent_name ?? selected.agent_id} / {selected.actor_id}
              </Descriptions.Item>
              <Descriptions.Item label="组织 / 快照">
                {selected.org_id} / {selected.snapshot_id ?? "—"}
              </Descriptions.Item>
              <Descriptions.Item label="结果 / 费用 / 令牌 / 耗时">
                {outcomeInfo(selected.outcome).label} · {selected.cost} {selected.currency} ·{" "}
                {selected.tokens} tokens · {durationText(selected.duration_ms)}
              </Descriptions.Item>
              <Descriptions.Item label="开始 / 完成 / 创建">
                {selected.started_at ? <DateTimeText value={selected.started_at} /> : "—"} /{" "}
                {selected.finished_at ? <DateTimeText value={selected.finished_at} /> : "—"} /{" "}
                {selected.created_at ? <DateTimeText value={selected.created_at} /> : "—"}
              </Descriptions.Item>
              {selected.replay_of ? (
                <Descriptions.Item label="重放关联">
                  原运行 {selected.replay_of} 第 {selected.replay_step} 步
                </Descriptions.Item>
              ) : null}
              {selected.manual_revision ? (
                <Descriptions.Item label="人工修订 / 修订人 / 时间">
                  {selected.manual_revision} / {selected.revised_by ?? "—"} /{" "}
                  {selected.revised_at ? <DateTimeText value={selected.revised_at} /> : "—"}
                </Descriptions.Item>
              ) : null}
              {selected.answer ? (
                <Descriptions.Item label="回答摘要">{selected.answer}</Descriptions.Item>
              ) : null}
              <Descriptions.Item label="内容摘要">
                <code className="ns-digest">{selected.digest}</code>
              </Descriptions.Item>
            </Descriptions>

            <section className="ns-card order-group-card" aria-label="步骤记录">
              <h2>步骤记录（耗时、费用来源与脱敏参数）</h2>
              <Table<RunToolCall>
                rowKey={(row) => row.id}
                size="small"
                pagination={false}
                scroll={{ x: 980 }}
                columns={toolColumns}
                dataSource={selected.tool_calls ?? []}
                aria-label="步骤记录表"
                locale={{ emptyText: "本次运行未调用工具" }}
              />
            </section>

            <section className="ns-card order-group-card" aria-label="引用证据">
              <h2>引用证据</h2>
              <Table<RunCitation>
                rowKey={(row) => row.id}
                size="small"
                pagination={false}
                scroll={{ x: 760 }}
                columns={citationColumns}
                dataSource={selected.citations ?? []}
                aria-label="运行引用证据表"
                locale={{ emptyText: "本次运行无知识引用" }}
              />
            </section>
          </div>
        ) : null}
      </DetailDrawer>

      <Modal
        open={exportOpen}
        title="导出运行证据"
        onCancel={() => setExportOpen(false)}
        onOk={() => void handleExport()}
        okText="提交导出"
        cancelText="取消"
        confirmLoading={busy}
        destroyOnHidden
      >
        <div className="policy-form">
          {exportError ? (
            <Alert type="error" showIcon title="导出失败" description={exportError} />
          ) : null}
          <Alert
            type="info"
            showIcon
            title="导出内容包含模型标识与人工修订"
            description="导出运行元数据、人工修订、步骤耗时、脱敏后的工具参数与引用证据；导出行为记录审计。"
          />
          <div className="policy-form-grid">
            <label htmlFor="runs-export-reason">导出理由</label>
            <Input.TextArea
              id="runs-export-reason"
              aria-label="导出理由"
              rows={3}
              value={exportReason}
              onChange={(event) => setExportReason(event.target.value)}
              placeholder="请填写导出用途，如审计抽检"
            />
          </div>
        </div>
      </Modal>
    </>
  );
}
