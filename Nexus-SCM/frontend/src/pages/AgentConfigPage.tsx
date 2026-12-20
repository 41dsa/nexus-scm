import { useMemo, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, Button, Input, Modal, Select, Table, Tag, message } from "antd";
import type { ColumnsType } from "antd/es/table";
import { useApi, useSession } from "../auth/SessionContext";
import { orgLabel } from "../app/orgLabels";
import { hasPermission } from "../app/permissions";
import { listQueryKey } from "../app/queryKeys";
import { createIntentKey } from "../api/client";
import type { Problem } from "../api/client";
import type { components } from "../api/contract";
import { PageHeader } from "../shared/PageHeader";
import { DataTable } from "../shared/DataTable";
import { DateTimeText, MetricCard } from "../shared/Metric";
import { EmptyState, ErrorState, LoadingState } from "../shared/States";

type ConfigRow = components["schemas"]["AgentConfigRow"];
type ConfigPage = components["schemas"]["AgentConfigRowPage"];
type ConfigVersion = components["schemas"]["AgentConfigVersion"];
type EvaluationBrief = components["schemas"]["AgentEvaluationBrief"];
type IdentityBrief = components["schemas"]["AgentIdentityBrief"];

interface QueryFailure {
  ok: false;
  status: number;
  problem?: Problem;
}
interface QuerySuccess {
  ok: true;
  page: ConfigPage;
  status: number;
}

const TOOL_OPTIONS = [
  "inventory_overview",
  "task_overview",
  "policy_overview",
  "risk_overview",
  "root_cause_evidence",
  "benefit_overview",
  "shipment_overview",
  "carrier_eta_overview",
];

const STATE_LABELS: Record<string, { label: string; color: string }> = {
  draft: { label: "草稿", color: "blue" },
  published: { label: "已发布", color: "success" },
  superseded: { label: "已替代", color: "default" },
  rolled_back: { label: "已回退", color: "orange" },
};

function stateInfo(state?: string): { label: string; color: string } {
  return STATE_LABELS[state ?? ""] ?? { label: state ?? "—", color: "default" };
}

interface EditorProps {
  selected: ConfigRow;
  identities: IdentityBrief[];
  evaluations: EvaluationBrief[];
  canSave: boolean;
  canPublish: boolean;
  canRollback: boolean;
  onRefresh: () => Promise<void>;
  notify: (text: string) => void;
}

function ConfigEditor({
  selected,
  identities,
  evaluations,
  canSave,
  canPublish,
  canRollback,
  onRefresh,
  notify,
}: EditorProps) {
  const api = useApi();
  const [tools, setTools] = useState<string[]>(selected.tools ?? []);
  const [zone, setZone] = useState(selected.zone ?? "Asia/Shanghai");
  const [schedule, setSchedule] = useState(selected.schedule ?? "0 6 * * *");
  const [budget, setBudget] = useState(selected.budget ?? "1");
  const [currency, setCurrency] = useState(selected.currency ?? "CNY");
  const [identityId, setIdentityId] = useState<string | undefined>(selected.identity_id);
  const [maxOutputs, setMaxOutputs] = useState(String(selected.max_outputs ?? 10));
  const [timeoutSeconds, setTimeoutSeconds] = useState(String(selected.timeout_seconds ?? 30));
  const [saveError, setSaveError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [publishOpen, setPublishOpen] = useState(false);
  const [evaluationId, setEvaluationId] = useState<string | undefined>(undefined);
  const [publishError, setPublishError] = useState<string | null>(null);
  const [rollbackOpen, setRollbackOpen] = useState(false);
  const [rollbackRev, setRollbackRev] = useState<number | null>(null);
  const [rollbackReason, setRollbackReason] = useState("");
  const [rollbackError, setRollbackError] = useState<string | null>(null);

  const selectedIdentity = useMemo(
    () => identities.find((identity) => identity.id === identityId),
    [identities, identityId],
  );

  const handleSave = async () => {
    setSaveError(null);
    if (tools.length === 0) {
      setSaveError("请至少选择一个工具");
      return;
    }
    const maxOutputsValue = Number(maxOutputs);
    const timeoutValue = Number(timeoutSeconds);
    if (!Number.isInteger(maxOutputsValue) || maxOutputsValue < 1) {
      setSaveError("输出上限须为正整数");
      return;
    }
    if (!Number.isInteger(timeoutValue) || timeoutValue < 1) {
      setSaveError("超时秒数须为正整数");
      return;
    }
    setBusy(true);
    try {
      const result = await api.post("/agent-config/save", {
        body: {
          id: selected.id,
          expected_version: selected.row_ver,
          tools,
          zone: zone.trim(),
          schedule: schedule.trim(),
          budget: budget.trim(),
          currency: currency.trim().toUpperCase(),
          identity_id: identityId ?? "",
          max_outputs: maxOutputsValue,
          timeout_seconds: timeoutValue,
        },
        idempotencyKey: createIntentKey(),
      });
      if (result.error || !result.data) {
        setSaveError(result.error?.message ?? `保存失败（${result.status}）`);
        return;
      }
      await onRefresh();
      notify("配置草稿已保存，已预览下一次触发时间");
    } catch (error) {
      setSaveError(error instanceof Error ? error.message : "保存失败，请稍后重试");
    } finally {
      setBusy(false);
    }
  };

  const openPublish = () => {
    setEvaluationId(undefined);
    setPublishError(null);
    setPublishOpen(true);
  };

  const handlePublish = async () => {
    if (!evaluationId) {
      setPublishError("请选择已通过的评测记录");
      return;
    }
    setBusy(true);
    setPublishError(null);
    try {
      const result = await api.post("/agent-config/publish", {
        body: {
          id: selected.id,
          expected_version: selected.row_ver,
          evaluation_id: evaluationId,
        },
        idempotencyKey: createIntentKey(),
      });
      if (result.error || !result.data) {
        setPublishError(result.error?.message ?? `发布失败（${result.status}）`);
        return;
      }
      setPublishOpen(false);
      await onRefresh();
      notify("配置已发布，新运行将绑定审批后的配置");
    } catch (error) {
      setPublishError(error instanceof Error ? error.message : "发布失败，请稍后重试");
    } finally {
      setBusy(false);
    }
  };

  const openRollback = (rev: number) => {
    setRollbackRev(rev);
    setRollbackReason("");
    setRollbackError(null);
    setRollbackOpen(true);
  };

  const handleRollback = async () => {
    if (rollbackRev === null) return;
    if (!rollbackReason.trim()) {
      setRollbackError("请填写回退原因");
      return;
    }
    setBusy(true);
    setRollbackError(null);
    try {
      const result = await api.post("/agent-config/rollback", {
        body: {
          id: selected.id,
          expected_version: selected.row_ver,
          rev: rollbackRev,
          reason: rollbackReason.trim(),
        },
        idempotencyKey: createIntentKey(),
      });
      if (result.error || !result.data) {
        setRollbackError(result.error?.message ?? `回退失败（${result.status}）`);
        return;
      }
      setRollbackOpen(false);
      await onRefresh();
      notify("已回退配置，在途运行保留原配置记录");
    } catch (error) {
      setRollbackError(error instanceof Error ? error.message : "回退失败，请稍后重试");
    } finally {
      setBusy(false);
    }
  };

  const historyColumns: ColumnsType<ConfigVersion> = useMemo(
    () => [
      { title: "版本", key: "rev", width: 80, render: (_: unknown, row) => `v${row.rev}` },
      {
        title: "状态",
        key: "state",
        width: 100,
        render: (_: unknown, row) => {
          const info = stateInfo(row.state);
          return <Tag color={info.color}>{info.label}</Tag>;
        },
      },
      {
        title: "工具",
        key: "tools",
        width: 200,
        render: (_: unknown, row) => row.tools.join("、"),
      },
      {
        title: "时区 / 周期",
        key: "trigger",
        width: 160,
        render: (_: unknown, row) => `${row.zone} · ${row.schedule}`,
      },
      {
        title: "成本 / 输出 / 超时",
        key: "limits",
        width: 160,
        render: (_: unknown, row) =>
          `${row.budget} ${row.currency} · ${row.max_outputs} 条 · ${row.timeout_seconds}s`,
      },
      {
        title: "评测 / 发布时间",
        key: "published",
        width: 210,
        render: (_: unknown, row) => (
          <div>
            <div className="ns-digest">{row.digest.slice(0, 22)}…</div>
            <div className="indicator-hint">
              {row.published_at ? <DateTimeText value={row.published_at} /> : "未发布"}
            </div>
          </div>
        ),
      },
      {
        title: "操作",
        key: "action",
        width: 130,
        render: (_: unknown, row) =>
          canRollback && row.state !== "draft" ? (
            <Button
              size="small"
              aria-label={`回退到版本 ${row.rev}`}
              onClick={() => openRollback(row.rev)}
            >
              回退到此版本
            </Button>
          ) : (
            "—"
          ),
      },
    ],
    [canRollback],
  );

  return (
    <>
      <section className="ns-card order-group-card" aria-label="配置编辑">
        <h2>
          配置编辑：{selected.name ?? selected.agent_id}（当前 v{selected.rev} ·{" "}
          {stateInfo(selected.state).label}）
        </h2>
        {saveError ? (
          <Alert type="error" showIcon title="保存失败" description={saveError} />
        ) : null}
        <Alert
          type="info"
          showIcon
          title={`下次触发预览：${selected.next_trigger_at ?? "无法计算"}`}
          description={`时区 ${selected.zone} · 周期 ${selected.schedule} · 已发布版本 v${
            selected.published_rev ?? selected.rev
          }；保存草稿后按新时区与周期重新计算下一次触发时间。`}
        />
        {selected.rollback_reason ? (
          <Alert
            type="warning"
            showIcon
            title={`最近回退原因：${selected.rollback_reason}`}
            description="在途任务保留原配置记录与运行摘要，不静默改写。"
          />
        ) : null}
        <div className="policy-form-grid" aria-label="智能体配置表单">
          <label htmlFor="agent-config-tools">工具清单（不得超过服务身份授权）</label>
          <Select
            id="agent-config-tools"
            aria-label="工具清单"
            mode="multiple"
            value={tools}
            onChange={(value) => setTools(value)}
            options={TOOL_OPTIONS.map((tool) => ({ value: tool, label: tool }))}
          />
          <label htmlFor="agent-config-identity">服务身份</label>
          <Select
            id="agent-config-identity"
            aria-label="服务身份"
            showSearch
            optionFilterProp="label"
            value={identityId}
            onChange={(value) => setIdentityId(value)}
            options={identities.map((identity) => ({
              value: identity.id,
              label: `${identity.identity_key} · ${identity.role_code} · 可用工具：${
                identity.allowed_tools.join("、") || "无"
              }`,
            }))}
          />
          <label>服务身份授权工具范围</label>
          <div>
            {selectedIdentity ? (
              selectedIdentity.allowed_tools.length > 0 ? (
                selectedIdentity.allowed_tools.map((tool) => (
                  <Tag key={tool} color="geekblue">
                    {tool}
                  </Tag>
                ))
              ) : (
                <Tag color="warning">无可用工具</Tag>
              )
            ) : (
              <span className="indicator-hint">身份不在当前组织有效授权名单内</span>
            )}
          </div>
          <label htmlFor="agent-config-zone">时区</label>
          <Input
            id="agent-config-zone"
            aria-label="时区"
            value={zone}
            onChange={(event) => setZone(event.target.value)}
            placeholder="Asia/Shanghai"
          />
          <label htmlFor="agent-config-schedule">触发周期（5 段 Cron）</label>
          <Input
            id="agent-config-schedule"
            aria-label="触发周期"
            value={schedule}
            onChange={(event) => setSchedule(event.target.value)}
            placeholder="30 8 * * 1-5"
          />
          <label htmlFor="agent-config-budget">成本上限</label>
          <Input
            id="agent-config-budget"
            aria-label="成本上限"
            value={budget}
            onChange={(event) => setBudget(event.target.value)}
            placeholder="2.5"
          />
          <label htmlFor="agent-config-currency">币种</label>
          <Input
            id="agent-config-currency"
            aria-label="币种"
            value={currency}
            onChange={(event) => setCurrency(event.target.value)}
            placeholder="CNY"
          />
          <label htmlFor="agent-config-max-outputs">输出条数上限</label>
          <Input
            id="agent-config-max-outputs"
            aria-label="输出条数上限"
            value={maxOutputs}
            onChange={(event) => setMaxOutputs(event.target.value)}
          />
          <label htmlFor="agent-config-timeout">超时（秒）</label>
          <Input
            id="agent-config-timeout"
            aria-label="超时（秒）"
            value={timeoutSeconds}
            onChange={(event) => setTimeoutSeconds(event.target.value)}
          />
        </div>
        <div style={{ display: "flex", gap: 8, flexWrap: "wrap", marginTop: 12 }}>
          {canSave ? (
            <Button type="primary" loading={busy} onClick={() => void handleSave()}>
              保存草稿
            </Button>
          ) : null}
          {canPublish ? (
            <Button loading={busy} disabled={selected.state !== "draft"} onClick={openPublish}>
              发布配置
            </Button>
          ) : null}
        </div>
      </section>

      <section className="ns-card order-group-card" aria-label="配置版本历史">
        <h2>配置版本历史（发布审批记录与回退）</h2>
        <Table<ConfigVersion>
          rowKey="rev"
          size="small"
          pagination={false}
          scroll={{ x: 980 }}
          columns={historyColumns}
          dataSource={selected.history ?? []}
          aria-label="配置版本历史表"
          locale={{ emptyText: "暂无版本历史" }}
        />
      </section>

      <Modal
        open={publishOpen}
        title="发布配置"
        onCancel={() => setPublishOpen(false)}
        onOk={() => void handlePublish()}
        okText="确认发布"
        cancelText="取消"
        confirmLoading={busy}
        destroyOnHidden
      >
        <div className="policy-form">
          {publishError ? (
            <Alert type="error" showIcon title="发布失败" description={publishError} />
          ) : null}
          <Alert
            type="info"
            showIcon
            title="发布须引用同组织已通过评测记录"
            description="发布后新运行绑定该配置摘要；服务身份权限不足或评测未通过时拒绝发布并说明原因。"
          />
          <div className="policy-form-grid">
            <label htmlFor="agent-config-evaluation">评测记录</label>
            <Select
              id="agent-config-evaluation"
              aria-label="评测记录"
              showSearch
              optionFilterProp="label"
              value={evaluationId}
              onChange={(value) => setEvaluationId(value)}
              placeholder="选择评测记录"
              options={evaluations.map((evaluation) => ({
                value: evaluation.id,
                label: `${evaluation.model} · ${evaluation.test_set} · ${
                  evaluation.passed ? "通过" : "未通过"
                } · ${evaluation.id.slice(-4)}`,
              }))}
            />
          </div>
        </div>
      </Modal>

      <Modal
        open={rollbackOpen}
        title="回退配置"
        onCancel={() => setRollbackOpen(false)}
        onOk={() => void handleRollback()}
        okText="确认回退"
        cancelText="取消"
        confirmLoading={busy}
        destroyOnHidden
      >
        <div className="policy-form">
          {rollbackError ? (
            <Alert type="error" showIcon title="回退失败" description={rollbackError} />
          ) : null}
          <Alert
            type="warning"
            showIcon
            title={`回退到版本 v${rollbackRev ?? "—"}`}
            description="回退只切换当前发布配置；历史版本保留，在途任务继续保留原配置记录与其运行摘要。"
          />
          <div className="policy-form-grid">
            <label htmlFor="agent-config-rollback-reason">回退原因</label>
            <Input
              id="agent-config-rollback-reason"
              aria-label="回退原因"
              value={rollbackReason}
              onChange={(event) => setRollbackReason(event.target.value)}
              placeholder="说明回退依据"
            />
          </div>
        </div>
      </Modal>
    </>
  );
}

export function AgentConfigPage() {
  const api = useApi();
  const session = useSession();
  const queryClient = useQueryClient();
  const [messageApi, contextHolder] = message.useMessage();
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const canSave = hasPermission(session.permissions, "agent-config.save");
  const canPublish = hasPermission(session.permissions, "agent-config.publish");
  const canRollback = hasPermission(session.permissions, "agent-config.rollback");

  const query = useQuery({
    queryKey: listQueryKey({
      resource: "agent-config",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: null,
      cursor: null,
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && session.status === "authenticated"),
    queryFn: async (): Promise<QuerySuccess | QueryFailure> => {
      const result = await api.get("/agent-config", { query: { limit: 100 } });
      if (result.error || !result.data) {
        return { ok: false, status: result.status, problem: result.error };
      }
      return { ok: true, page: result.data, status: result.status };
    },
  });

  const pageData = query.data?.ok ? query.data.page : null;
  const items = useMemo(() => pageData?.items ?? [], [pageData]);
  const evaluations = useMemo(() => pageData?.evaluations ?? [], [pageData]);
  const identities = useMemo(() => pageData?.identities ?? [], [pageData]);
  const selected = useMemo(
    () => items.find((item) => item.id === selectedId) ?? items[0] ?? null,
    [items, selectedId],
  );

  const refresh = async (nextSelected?: string | null) => {
    await queryClient.invalidateQueries({ queryKey: ["list", "agent-config"] });
    await query.refetch();
    if (nextSelected) setSelectedId(nextSelected);
  };

  const listColumns: ColumnsType<ConfigRow> = useMemo(
    () => [
      {
        title: "智能体",
        key: "name",
        width: 200,
        render: (_: unknown, row) => (
          <div>
            <div>{row.name ?? row.agent_id.slice(0, 8)}</div>
            <div className="indicator-hint">{row.identity_key ?? row.identity_id}</div>
          </div>
        ),
      },
      {
        title: "当前配置版本",
        key: "rev",
        width: 140,
        render: (_: unknown, row) => {
          const info = stateInfo(row.state);
          return (
            <div>
              <div>v{row.rev}</div>
              <Tag color={info.color}>{info.label}</Tag>
            </div>
          );
        },
      },
      {
        title: "工具清单",
        key: "tools",
        width: 220,
        render: (_: unknown, row) => (
          <div>
            {(row.tools ?? []).map((tool) => (
              <Tag key={tool} color="geekblue">
                {tool}
              </Tag>
            ))}
          </div>
        ),
      },
      {
        title: "时区 / 周期",
        key: "trigger",
        width: 180,
        render: (_: unknown, row) => (
          <div>
            <div>{row.zone}</div>
            <div className="indicator-hint">{row.schedule}</div>
          </div>
        ),
      },
      {
        title: "成本上限",
        key: "budget",
        width: 130,
        render: (_: unknown, row) => `${row.budget} ${row.currency}`,
      },
      {
        title: "下次触发预览",
        dataIndex: "next_trigger_at",
        key: "next_trigger_at",
        width: 180,
        render: (value?: string) => (value ? <DateTimeText value={value} /> : "—"),
      },
    ],
    [],
  );

  return (
    <>
      {contextHolder}
      <PageHeader
        objectName="智能体配置"
        objectCode="AGENT-CONFIG"
        title="智能体配置"
        subtitle="配置工具白名单、服务身份、时区与触发周期、输出/成本上限和超时；工具权限不得超过服务身份，缺项将拒绝保存与发布并列出缺少项；保存后预览下一次触发时间；发布须引用已通过评测的评测记录，新运行绑定审批后的配置；回退配置保留全部版本与在途运行原配置记录。"
        dataTime={pageData?.as_of ? new Date(pageData.as_of).toLocaleString("zh-CN") : "待核验"}
        scope={session.orgId ? orgLabel(session.orgId) : "当前授权组织"}
        snapshot="配置实时版本"
      />

      {query.isLoading ? <LoadingState label="正在加载智能体配置" /> : null}
      {query.data && !query.data.ok ? (
        <ErrorState
          status={query.data.status}
          problem={query.data.problem}
          onRetry={() => void query.refetch()}
          onLogin={() => window.location.reload()}
        />
      ) : null}
      {pageData ? (
        <>
          <div className="ns-grid" aria-label="智能体配置汇总">
            <MetricCard title="授权组织智能体">
              <span className="ns-metric-value">{items.length}</span>
            </MetricCard>
            <MetricCard title="已发布版本 / 草稿">
              <span className="ns-metric-value">
                {items.filter((item) => item.state === "published").length} /{" "}
                {items.filter((item) => item.state === "draft").length}
              </span>
            </MetricCard>
            <MetricCard title="可用评测记录">
              <span className="ns-metric-value">{evaluations.length}</span>
            </MetricCard>
            <MetricCard title="具备授权的服务身份">
              <span className="ns-metric-value">{identities.length}</span>
            </MetricCard>
          </div>

          <section aria-label="智能体配置列表">
            <h2 style={{ fontSize: 16 }}>智能体列表（点击选择配置对象）</h2>
            {items.length === 0 ? (
              <EmptyState title="当前组织暂无智能体" description="请先在智能体管理创建智能体。" />
            ) : (
              <DataTable<ConfigRow>
                ariaLabel="智能体配置列表"
                columns={listColumns}
                rows={items}
                total={items.length}
                page={1}
                pageSize={30}
                onPageChange={() => undefined}
                loading={query.isFetching}
                onRowActivate={(row) => setSelectedId(row.id)}
                rowAriaLabel={(row) => `配置 ${row.name ?? row.agent_id.slice(0, 8)}`}
                mobileFields={[
                  {
                    key: "name",
                    label: "智能体",
                    render: (row) => row.name ?? row.agent_id.slice(0, 8),
                  },
                  {
                    key: "rev",
                    label: "当前配置",
                    render: (row) => `v${row.rev} · ${stateInfo(row.state).label}`,
                  },
                  {
                    key: "tools",
                    label: "工具",
                    render: (row) => (row.tools ?? []).join("、"),
                  },
                  {
                    key: "trigger",
                    label: "时区 / 周期",
                    render: (row) => `${row.zone} · ${row.schedule}`,
                  },
                ]}
              />
            )}
          </section>

          {selected ? (
            <ConfigEditor
              key={`${selected.id}:${selected.row_ver}`}
              selected={selected}
              identities={identities}
              evaluations={evaluations}
              canSave={canSave}
              canPublish={canPublish}
              canRollback={canRollback}
              onRefresh={() => refresh(selected.id)}
              notify={(text) => messageApi.success(text)}
            />
          ) : null}
        </>
      ) : null}
    </>
  );
}
