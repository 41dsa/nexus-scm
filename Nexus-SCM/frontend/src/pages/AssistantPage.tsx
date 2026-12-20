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
import { DateTimeText, MetricCard } from "../shared/Metric";
import { EmptyState, ErrorState, LoadingState } from "../shared/States";

type AssistantRow = components["schemas"]["AssistantRow"];
type AssistantPageData = components["schemas"]["AssistantRowPage"];
type AssistantCitation = components["schemas"]["AssistantCitation"];
type AssistantToolCall = components["schemas"]["AssistantToolCall"];
type AssistantThreadBrief = components["schemas"]["AssistantThreadBrief"];
type AssistantMaterialBrief = components["schemas"]["AssistantMaterialBrief"];
type AssistantSiteBrief = components["schemas"]["AssistantSiteBrief"];
type AssistantRawLink = components["schemas"]["AssistantRawLink"];

interface QueryFailure {
  ok: false;
  status: number;
  problem?: Problem;
}
interface QuerySuccess {
  ok: true;
  page: AssistantPageData;
  status: number;
}

const OUTCOME_LABELS: Record<string, { label: string; color: string }> = {
  ok: { label: "已完成", color: "success" },
  partial: { label: "部分完成（见缺失说明）", color: "warning" },
  degraded: { label: "已降级（模型不可用）", color: "orange" },
  blocked: { label: "已阻断", color: "error" },
};

function outcomeInfo(value?: string): { label: string; color: string } {
  if (!value) return { label: "—", color: "default" };
  return OUTCOME_LABELS[value] ?? { label: value, color: "default" };
}

export function AssistantPage() {
  const api = useApi();
  const session = useSession();
  const navigate = useNavigate();
  const [messageApi, contextHolder] = message.useMessage();
  const canAsk = hasPermission(session.permissions, "assistant.ask");
  const canBrief = hasPermission(session.permissions, "assistant.brief");

  const [appliedThread, setAppliedThread] = useState<string | undefined>(undefined);
  const [refreshSeq, setRefreshSeq] = useState(0);
  const [activeThread, setActiveThread] = useState<string | undefined>(undefined);
  const [contextMaterial, setContextMaterial] = useState<string | undefined>(undefined);
  const [contextSite, setContextSite] = useState<string | undefined>(undefined);
  const [question, setQuestion] = useState("");
  const [selectedRunId, setSelectedRunId] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [askError, setAskError] = useState<string | null>(null);

  const [briefOpen, setBriefOpen] = useState(false);
  const [briefPeriod, setBriefPeriod] = useState("2026-12-01");
  const [briefError, setBriefError] = useState<string | null>(null);

  const query = useQuery({
    queryKey: listQueryKey({
      resource: "assistant",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: { threadId: appliedThread ?? "", refresh: refreshSeq },
      cursor: null,
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && session.status === "authenticated"),
    queryFn: async (): Promise<QuerySuccess | QueryFailure> => {
      const result = await api.get("/assistant", {
        query: {
          thread_id: appliedThread,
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
  const threads = useMemo(() => pageData?.threads ?? [], [pageData]);
  const materials = useMemo(() => pageData?.materials ?? [], [pageData]);
  const sites = useMemo(() => pageData?.sites ?? [], [pageData]);
  const summary = pageData?.summary ?? null;
  const selected = useMemo(() => {
    if (selectedRunId) {
      const found = rows.find((row) => row.id === selectedRunId);
      if (found) return found;
    }
    return rows[0] ?? null;
  }, [rows, selectedRunId]);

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
      return { ok: false as const, message: data.error?.message ?? "AI 任务执行失败" };
    }
    return { ok: true as const, runId: data.result_ids?.[0] ?? null };
  };

  const handleAsk = async () => {
    if (!pageData?.snapshot_id) {
      setAskError("当前没有可用封存快照，无法提问");
      return;
    }
    if (!question.trim()) {
      setAskError("请输入问题");
      return;
    }
    setBusy(true);
    setAskError(null);
    try {
      const context: Record<string, string> = {};
      if (contextMaterial) context.material_id = contextMaterial;
      if (contextSite) context.site_id = contextSite;
      const result = await api.post("/assistant/ask", {
        body: {
          question: question.trim(),
          snapshot_id: pageData.snapshot_id,
          ...(activeThread ? { thread_id: activeThread } : {}),
          ...(Object.keys(context).length > 0 ? { context } : {}),
        } as components["schemas"]["AssistantAskInput"],
        idempotencyKey: createIntentKey(),
      });
      if (result.error || !result.data) {
        setAskError(result.error?.message ?? `提问失败（${result.status}）`);
        return;
      }
      const job = await waitJob(result.data.job_id);
      if (!job.ok) {
        setAskError(job.message);
        return;
      }
      if (!activeThread && appliedThread) {
        setAppliedThread(undefined);
      }
      setQuestion("");
      if (job.runId) setSelectedRunId(job.runId);
      setRefreshSeq((value) => value + 1);
      await query.refetch();
      messageApi.success("已按当前授权范围与上下文生成回答（仅调用授权工具，未执行写操作）");
    } catch (error) {
      setAskError(error instanceof Error ? error.message : "提问失败，请稍后重试");
    } finally {
      setBusy(false);
    }
  };

  const openBrief = () => {
    setBriefPeriod("2026-12-01");
    setBriefError(null);
    setBriefOpen(true);
  };

  const handleBrief = async () => {
    if (!pageData?.snapshot_id) {
      setBriefError("当前没有可用封存快照，无法生成简报");
      return;
    }
    if (!briefPeriod) {
      setBriefError("请选择业务统计期");
      return;
    }
    setBusy(true);
    setBriefError(null);
    try {
      const result = await api.post("/assistant/brief", {
        body: {
          snapshot_id: pageData.snapshot_id,
          period: briefPeriod,
        } as components["schemas"]["AssistantBriefInput"],
        idempotencyKey: createIntentKey(),
      });
      if (result.error || !result.data) {
        setBriefError(result.error?.message ?? `简报生成失败（${result.status}）`);
        return;
      }
      const job = await waitJob(result.data.job_id);
      if (!job.ok) {
        setBriefError(job.message);
        return;
      }
      setBriefOpen(false);
      setAppliedThread(undefined);
      setActiveThread(undefined);
      if (job.runId) setSelectedRunId(job.runId);
      setRefreshSeq((value) => value + 1);
      await query.refetch();
      messageApi.success("运营简报已生成审批前草稿（附证据与引用，未发布、未发送）");
    } catch (error) {
      setBriefError(error instanceof Error ? error.message : "简报生成失败，请稍后重试");
    } finally {
      setBusy(false);
    }
  };

  const continueThread = (row: AssistantRow) => {
    setActiveThread(row.thread_id);
    setAppliedThread(row.thread_id);
    setContextMaterial(row.context?.material_id);
    setContextSite(row.context?.site_id);
    setRefreshSeq((value) => value + 1);
    setAskError(null);
  };

  const startNewThread = () => {
    setActiveThread(undefined);
    setAppliedThread(undefined);
    setContextMaterial(undefined);
    setContextSite(undefined);
    setSelectedRunId(null);
    setRefreshSeq((value) => value + 1);
    setAskError(null);
  };

  const downloadAnswer = (row: AssistantRow) => {
    const lines = [
      `问题：${row.question ?? ""}`,
      `回答：`,
      row.answer ?? "",
      "",
      `组织与上下文：${row.context?.org_code ?? ""} ${row.context?.org_id ?? ""}；物料 ${
        row.context?.material_code ?? "全部"
      }；仓库 ${row.context?.site_code ?? "全部"}`,
      `授权范围：当前组织 ${row.context?.org_code ?? ""}（仅授权工具与审核有效知识）`,
      `数据时点：${row.created_at ?? ""}；快照：${row.snapshot_id ?? "未记录"}`,
      `结果状态：${outcomeInfo(row.outcome).label}${row.draft ? "；审批前草稿（未发布）" : ""}`,
      "",
      `事实：${(row.facts ?? []).join("；") || "无"}`,
      `假设：${(row.hypotheses ?? []).join("；") || "无"}`,
      `证据冲突：${(row.conflicts ?? []).join("；") || "无"}`,
      `越权指令阻断：${(row.blocked_instructions ?? []).join("；") || "无"}`,
      `缺失说明：${(row.missing_inputs ?? []).join("；") || "无"}`,
      `假设与口径说明：${row.assumptions_text ?? "无"}`,
      "",
      "引用来源：",
      ...((row.citations ?? []).length > 0
        ? (row.citations ?? []).map(
            (citation) =>
              `- ${citation.locator} | 来源时间 ${citation.source_at} | ${
                citation.invalid ? "已失效" : "有效"
              } | ${citation.fragment}`,
          )
        : ["- 无授权知识引用；仅使用授权业务工具结果"]),
      "",
      "原始明细入口：",
      ...(row.raw_detail_links ?? []).map((link) => `- ${link.label}：${link.path}`),
    ];
    const blob = new Blob([lines.join("\n")], { type: "text/plain;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = `assistant-answer-${row.run_id ?? row.id}.txt`;
    anchor.click();
    URL.revokeObjectURL(url);
  };

  const historyColumns: ColumnsType<AssistantRow> = useMemo(
    () => [
      {
        title: "问题",
        dataIndex: "question",
        key: "question",
        width: 260,
        render: (value?: string) => value || "—",
      },
      {
        title: "结果",
        key: "outcome",
        width: 150,
        render: (_: unknown, row) => {
          const info = outcomeInfo(row.outcome);
          return (
            <span>
              <Tag color={info.color}>{info.label}</Tag>
              {row.draft ? <Tag color="gold">审批前草稿</Tag> : null}
            </span>
          );
        },
      },
      {
        title: "冲突 / 阻断",
        key: "issues",
        width: 110,
        render: (_: unknown, row) =>
          `${row.conflicts?.length ?? 0} / ${row.blocked_instructions?.length ?? 0}`,
      },
      {
        title: "上下文",
        key: "context",
        width: 150,
        render: (_: unknown, row) =>
          `${row.context?.site_code ?? "全部仓库"} · ${row.context?.material_code ?? "全部物料"}`,
      },
      {
        title: "时间",
        dataIndex: "created_at",
        key: "created_at",
        width: 170,
        render: (value?: string) => (value ? <DateTimeText value={value} /> : "—"),
      },
    ],
    [],
  );

  const citationColumns: ColumnsType<AssistantCitation> = useMemo(
    () => [
      {
        title: "来源标识",
        dataIndex: "source_key",
        key: "source_key",
        width: 150,
        render: (value?: string) => value ?? "—",
      },
      {
        title: "引用定位",
        dataIndex: "locator",
        key: "locator",
        width: 230,
        render: (value: string) => <code>{value}</code>,
      },
      { title: "证据片段", dataIndex: "fragment", key: "fragment" },
      {
        title: "来源时间",
        dataIndex: "source_at",
        key: "source_at",
        width: 160,
        render: (value: string) => <DateTimeText value={value} />,
      },
      {
        title: "状态",
        dataIndex: "invalid",
        key: "invalid",
        width: 90,
        render: (value: boolean) => (value ? <Tag color="red">已失效</Tag> : <Tag color="success">有效</Tag>),
      },
    ],
    [],
  );

  const toolColumns: ColumnsType<AssistantToolCall> = useMemo(
    () => [
      { title: "步骤", dataIndex: "step", key: "step", width: 60 },
      { title: "工具", dataIndex: "tool", key: "tool", width: 180 },
      {
        title: "结果",
        dataIndex: "outcome",
        key: "outcome",
        width: 160,
        render: (value: string) =>
          value === "ok" ? <Tag color="success">成功</Tag> : <Tag color="warning">{value}</Tag>,
      },
      { title: "请求键", dataIndex: "request_key", key: "request_key", width: 170 },
      { title: "参数摘要", dataIndex: "args_hash", key: "args_hash" },
    ],
    [],
  );

  const selectedOutcome = selected ? outcomeInfo(selected.outcome) : null;

  return (
    <>
      {contextHolder}
      <PageHeader
        objectName="AI助手"
        objectCode="ASSISTANT"
        title="AI助手"
        subtitle="受控问答与运营简报草稿：仅经授权工具取证与审核有效知识检索；事实、假设、证据冲突、越权指令阻断与缺失说明分列；上下文显式更新后重新鉴权；下载回答保留来源与授权范围。"
        dataTime={pageData?.as_of ? new Date(pageData.as_of).toLocaleString("zh-CN") : "待核验"}
        scope={session.orgId ? orgLabel(session.orgId) : "当前授权组织"}
        snapshot={pageData?.snapshot_id ? `${pageData.snapshot_id.slice(0, 8)}…` : "未发布"}
        actions={
          canBrief ? (
            <Button type="primary" onClick={openBrief}>
              生成运营简报
            </Button>
          ) : null
        }
      />

      <FilterBar
        ariaLabel="AI助手筛选"
        onSubmit={() => setAppliedThread(activeThread)}
        onReset={() => {
          setAppliedThread(undefined);
          setActiveThread(undefined);
          setSelectedRunId(null);
        }}
      >
        <FilterField label="会话" htmlFor="assistant-thread-filter">
          <Select
            id="assistant-thread-filter"
            aria-label="会话筛选"
            allowClear
            value={appliedThread}
            onChange={(value) => {
              setAppliedThread(value);
              setActiveThread(value);
            }}
            placeholder="全部会话"
            style={{ minWidth: 280 }}
            options={threads.map((thread: AssistantThreadBrief) => ({
              value: thread.thread_id,
              label: `${thread.latest_question ?? thread.thread_id.slice(0, 8)}（${thread.run_count}）`,
            }))}
          />
        </FilterField>
      </FilterBar>

      {query.isLoading ? <LoadingState label="正在加载 AI 助手记录" /> : null}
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
          <div className="ns-grid" aria-label="AI助手汇总">
            <MetricCard title="运行记录">
              <span className="ns-metric-value">{summary?.run_count ?? rows.length}</span>
            </MetricCard>
            <MetricCard title="完成 / 部分完成">
              <span className="ns-metric-value">
                {summary?.ok_count ?? 0} / {summary?.partial_count ?? 0}
              </span>
            </MetricCard>
            <MetricCard title="证据冲突 / 越权阻断">
              <span className="ns-metric-value">
                {summary?.conflict_count ?? 0} / {summary?.blocked_instruction_count ?? 0}
              </span>
            </MetricCard>
            <MetricCard title="审批前草稿 / 降级">
              <span className="ns-metric-value">
                {summary?.draft_count ?? 0} / {summary?.degraded_count ?? 0}
              </span>
            </MetricCard>
          </div>

          <section className="ns-card order-group-card" aria-label="AI助手提问">
            <h2>提问与上下文（切换物料/仓库将显式更新上下文并重新鉴权）</h2>
            {activeThread ? (
              <div className="order-currency-strip" role="status" aria-label="当前会话提示">
                <strong>继续会话 {activeThread.slice(0, 8)}…</strong>
                <Button size="small" onClick={startNewThread}>
                  开始新会话
                </Button>
                <span className="indicator-hint">
                  修改下方物料或仓库后将显式更新上下文；旧对话引用不能绕过权限。
                </span>
              </div>
            ) : null}
            {askError ? (
              <Alert type="error" showIcon title="提问失败" description={askError} />
            ) : null}
            <div className="policy-form-grid">
              <label htmlFor="assistant-material">上下文物料</label>
              <Select
                id="assistant-material"
                aria-label="上下文物料"
                allowClear
                showSearch
                optionFilterProp="label"
                value={contextMaterial}
                onChange={(value) => setContextMaterial(value)}
                placeholder="不指定物料"
                options={materials.map((material: AssistantMaterialBrief) => ({
                  value: material.id,
                  label: `${material.code} · ${material.family}`,
                }))}
              />
              <label htmlFor="assistant-site">上下文仓库</label>
              <Select
                id="assistant-site"
                aria-label="上下文仓库"
                allowClear
                showSearch
                optionFilterProp="label"
                value={contextSite}
                onChange={(value) => setContextSite(value)}
                placeholder="不指定仓库"
                options={sites.map((site: AssistantSiteBrief) => ({
                  value: site.id,
                  label: `${site.code} · ${site.kind}`,
                }))}
              />
            </div>
            <div style={{ marginTop: 10 }}>
              <Input.TextArea
                id="assistant-question"
                aria-label="提问内容"
                rows={2}
                value={question}
                onChange={(event) => setQuestion(event.target.value)}
                placeholder="例如：查询 MCU-3201 当前库存 / 分析缺料根因 / 查看当前风险"
              />
              <div style={{ marginTop: 10 }}>
                <Button
                  type="primary"
                  loading={busy}
                  disabled={!canAsk}
                  onClick={() => void handleAsk()}
                >
                  提问
                </Button>
              </div>
            </div>
          </section>

          {selected ? (
            <section className="ns-card order-group-card" aria-label="AI助手回答详情">
              <div className="order-currency-strip">
                <strong>回答详情：{selected.question}</strong>
                <Tag color={selectedOutcome?.color}>{selectedOutcome?.label}</Tag>
                {selected.draft ? <Tag color="gold">审批前草稿</Tag> : null}
                {selected.context_changed ? <Tag color="blue">上下文已更新</Tag> : null}
                <span className="indicator-hint">
                  {selected.context?.org_code ?? "—"} ·{" "}
                  {selected.context?.site_code ?? "全部仓库"} ·{" "}
                  {selected.context?.material_code ?? "全部物料"} · {selected.model}
                </span>
                <Button size="small" onClick={() => downloadAnswer(selected)}>
                  下载回答
                </Button>
                <Button size="small" onClick={() => continueThread(selected)}>
                  继续此会话
                </Button>
              </div>

              {selected.draft ? (
                <Alert
                  type="info"
                  showIcon
                  title="审批前草稿（未发布）"
                  description="本回答为运营简报审批前草稿；发布、发信、下单和调拨须另行确认审批，系统未自动执行任何写操作。"
                />
              ) : null}
              {selected.degraded ? (
                <Alert
                  type="warning"
                  showIcon
                  title="模型不可用，已降级保留原始明细入口"
                  description="未生成模型回答；请通过原始业务页面手工查询与处置，系统未执行任何写操作。"
                />
              ) : null}
              {selected.blocked_instructions && selected.blocked_instructions.length > 0 ? (
                <Alert
                  type="error"
                  showIcon
                  title="越权/注入操作指令已阻断（未执行）"
                  description={selected.blocked_instructions.join("；")}
                />
              ) : null}
              {selected.conflicts && selected.conflicts.length > 0 ? (
                <Alert
                  type="warning"
                  showIcon
                  title="证据冲突：列出差异，未作确定结论"
                  description={selected.conflicts.join("；")}
                />
              ) : null}
              {selected.missing_inputs && selected.missing_inputs.length > 0 ? (
                <Alert
                  type="warning"
                  showIcon
                  title="工具不可用或数据缺失：已保留原始明细入口"
                  description={selected.missing_inputs.join("；")}
                />
              ) : null}

              <div className="assistant-answer" aria-label="回答正文">
                {selected.answer ?? "（无回答）"}
              </div>

              <Descriptions column={1} bordered size="small">
                <Descriptions.Item label="问题">{selected.question}</Descriptions.Item>
                <Descriptions.Item label="会话 / 轮次">
                  {selected.thread_id} · 第 {selected.seq} 轮
                </Descriptions.Item>
                <Descriptions.Item label="组织">
                  {selected.context?.org_code ?? "—"}（{selected.context?.org_id ?? "—"}）
                </Descriptions.Item>
                <Descriptions.Item label="上下文物料 / 仓库">
                  {selected.context?.material_code ?? "全部"} /{" "}
                  {selected.context?.site_code ?? "全部"}
                </Descriptions.Item>
                <Descriptions.Item label="上下文是否显式更新">
                  {selected.context_changed
                    ? `是（原仓库 ${selected.context?.previous_site_code ?? "—"}）`
                    : "否"}
                </Descriptions.Item>
                <Descriptions.Item label="数据时点 / 模型">
                  <DateTimeText value={selected.created_at ?? ""} /> · {selected.model}
                </Descriptions.Item>
                <Descriptions.Item label="假设与口径说明">
                  {selected.assumptions_text ?? "—"}
                </Descriptions.Item>
                <Descriptions.Item label="原始明细入口">
                  {(selected.raw_detail_links ?? []).length > 0
                    ? (selected.raw_detail_links ?? []).map((link: AssistantRawLink) => (
                        <Button
                          key={link.path}
                          type="link"
                          size="small"
                          onClick={() => navigate(link.path)}
                        >
                          {link.label} {link.path}
                        </Button>
                      ))
                    : "—"}
                </Descriptions.Item>
              </Descriptions>

              <div className="assistant-sections">
                <div>
                  <h3>已确认事实</h3>
                  <ul>
                    {(selected.facts ?? []).length > 0 ? (
                      (selected.facts ?? []).map((fact, index) => <li key={index}>{fact}</li>)
                    ) : (
                      <li>暂无</li>
                    )}
                  </ul>
                </div>
                <div>
                  <h3>推断 / 假设（需人工核实）</h3>
                  <ul>
                    {(selected.hypotheses ?? []).length > 0 ? (
                      (selected.hypotheses ?? []).map((hypothesis, index) => (
                        <li key={index}>{hypothesis}</li>
                      ))
                    ) : (
                      <li>暂无</li>
                    )}
                  </ul>
                </div>
              </div>

              <h3>证据引用（按组织授权复核，撤回/过期标失效）</h3>
              <Table<AssistantCitation>
                rowKey="id"
                size="small"
                pagination={false}
                scroll={{ x: 720 }}
                columns={citationColumns}
                dataSource={selected.citations ?? []}
                aria-label="证据引用表"
                locale={{ emptyText: "无授权知识引用；仅使用授权业务工具结果" }}
              />

              <h3>工具调用记录</h3>
              <Table<AssistantToolCall>
                rowKey="request_key"
                size="small"
                pagination={false}
                scroll={{ x: 720 }}
                columns={toolColumns}
                dataSource={selected.tool_calls ?? []}
                aria-label="工具调用记录表"
                locale={{ emptyText: "本次未调用业务工具（未执行任何写操作）" }}
              />
            </section>
          ) : null}

          <section aria-label="AI助手历史记录">
            <h2 style={{ fontSize: 16 }}>历史问答与简报</h2>
            {rows.length === 0 ? (
              <EmptyState
                title="尚无 AI 助手记录"
                description="请在上方选择上下文并提出问题，或点击“生成运营简报”创建审批前草稿。"
                onClear={startNewThread}
              />
            ) : (
              <DataTable<AssistantRow>
                ariaLabel="AI助手历史列表"
                columns={historyColumns}
                rows={rows}
                total={rows.length}
                page={1}
                pageSize={30}
                onPageChange={() => undefined}
                loading={query.isFetching}
                onRowActivate={(row) => setSelectedRunId(row.id)}
                rowAriaLabel={(row) => `查看回答记录 ${row.question ?? row.id}`}
                mobileFields={[
                  {
                    key: "question",
                    label: "问题",
                    render: (row) => row.question ?? "—",
                  },
                  {
                    key: "outcome",
                    label: "结果",
                    render: (row) =>
                      `${outcomeInfo(row.outcome).label}${row.draft ? " · 审批前草稿" : ""}`,
                  },
                  {
                    key: "context",
                    label: "上下文",
                    render: (row) =>
                      `${row.context?.site_code ?? "全部仓库"} · ${
                        row.context?.material_code ?? "全部物料"
                      }`,
                  },
                ]}
              />
            )}
          </section>
        </>
      ) : null}

      <Modal
        open={briefOpen}
        title="生成运营简报"
        onCancel={() => setBriefOpen(false)}
        onOk={() => void handleBrief()}
        okText="生成简报"
        cancelText="取消"
        confirmLoading={busy}
        destroyOnHidden
      >
        <div className="policy-form">
          {briefError ? (
            <Alert type="error" showIcon title="生成失败" description={briefError} />
          ) : null}
          <Alert
            type="info"
            showIcon
            title="仅生成审批前草稿，附证据与引用"
            description="按当前授权组织与封存快照生成；发布、发信、下单和调拨须另行确认审批，系统不自动发送外部指令或写入业务数据。"
          />
          <div className="policy-form-grid">
            <label htmlFor="assistant-brief-period">业务统计期</label>
            <Input
              id="assistant-brief-period"
              type="date"
              aria-label="简报业务统计期"
              value={briefPeriod}
              onChange={(event) => setBriefPeriod(event.target.value)}
            />
          </div>
        </div>
      </Modal>
    </>
  );
}
