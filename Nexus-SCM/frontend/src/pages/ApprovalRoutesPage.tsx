import { useMemo, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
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
import { DataTable } from "../shared/DataTable";
import { DetailDrawer } from "../shared/DetailDrawer";
import { DateTimeText, MetricCard } from "../shared/Metric";
import { EmptyState, ErrorState, LoadingState } from "../shared/States";

type RouteRow = components["schemas"]["ApprovalRoutesRow"];
type RoutePage = components["schemas"]["ApprovalRoutesRowPage"];
type Preview = components["schemas"]["ApprovalRoutePreview"];
type PreviewStep = components["schemas"]["ApprovalPreviewStep"];
type ApprovalBrief = components["schemas"]["ApprovalBrief"];
type DelegationBrief = components["schemas"]["DelegationBrief"];

interface QueryFailure {
  ok: false;
  status: number;
  problem?: Problem;
}
interface QuerySuccess {
  ok: true;
  page: RoutePage;
  status: number;
}

const DEFAULT_STEPS = JSON.stringify(
  [
    { step: 1, kind: "review", name: "finance_manager", next: [2] },
    { step: 2, kind: "end", name: "完成", next: [] },
  ],
  null,
  2,
);

const DECISION_LABELS: Record<string, { label: string; type: "success" | "warning" | "error" | "info" }> = {
  ready: { label: "可进入审批", type: "success" },
  escalated: { label: "进入升级队列（不自动放行）", type: "warning" },
  blocked_self_approval: { label: "本人自批已阻断", type: "warning" },
};

const STEP_KIND_LABELS: Record<string, string> = {
  review: "审批",
  tool: "工具",
  branch: "分支",
  end: "结束",
};

const APPROVAL_STATE_LABELS: Record<string, { label: string; color: string }> = {
  pending: { label: "待审批", color: "blue" },
  approved: { label: "已批准", color: "success" },
  rejected: { label: "已拒绝", color: "red" },
  void: { label: "已作废/改签", color: "default" },
};

const DELEGATION_STATE_LABELS: Record<string, { label: string; color: string }> = {
  active: { label: "有效期内", color: "success" },
  scheduled: { label: "未生效", color: "blue" },
  expired: { label: "已到期", color: "default" },
};

export function ApprovalRoutesPage() {
  const api = useApi();
  const session = useSession();
  const queryClient = useQueryClient();
  const [messageApi, contextHolder] = message.useMessage();
  const canConfigure = hasPermission(session.permissions, "approval-routes.configure");
  const canPreview = hasPermission(session.permissions, "approval-routes.preview");
  const canDelegate = hasPermission(session.permissions, "approval-routes.delegate");
  const canReroute = hasPermission(session.permissions, "approval-routes.reroute");

  const [selectedRoute, setSelectedRoute] = useState<RouteRow | null>(null);
  const [routeDrawerOpen, setRouteDrawerOpen] = useState(false);

  const [cfgLevel, setCfgLevel] = useState("2");
  const [cfgCurrency, setCfgCurrency] = useState("CNY");
  const [cfgMin, setCfgMin] = useState("0");
  const [cfgMax, setCfgMax] = useState("10000");
  const [cfgValidFrom, setCfgValidFrom] = useState("2026-12-20T00:00:00+00:00");
  const [cfgSteps, setCfgSteps] = useState(DEFAULT_STEPS);
  const [cfgError, setCfgError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [cfgSeq, setCfgSeq] = useState(0);

  const [pvSubject, setPvSubject] = useState<string | undefined>(undefined);
  const [pvAmount, setPvAmount] = useState("1000");
  const [pvCurrency, setPvCurrency] = useState("CNY");
  const [pvLevel, setPvLevel] = useState("2");
  const [preview, setPreview] = useState<Preview | null>(null);
  const [previewError, setPreviewError] = useState<string | null>(null);
  const [previewBusy, setPreviewBusy] = useState(false);

  const [delegateOpen, setDelegateOpen] = useState(false);
  const [dlGrant, setDlGrant] = useState<string | undefined>(undefined);
  const [dlDelegate, setDlDelegate] = useState<string | undefined>(undefined);
  const [dlFrom, setDlFrom] = useState("");
  const [dlTo, setDlTo] = useState("");
  const [dlError, setDlError] = useState<string | null>(null);

  const [rerouteOpen, setRerouteOpen] = useState(false);
  const [rrApproval, setRrApproval] = useState<ApprovalBrief | null>(null);
  const [rrRoute, setRrRoute] = useState<string | undefined>(undefined);
  const [rrReason, setRrReason] = useState("");
  const [rrError, setRrError] = useState<string | null>(null);

  const query = useQuery({
    queryKey: listQueryKey({
      resource: "approval-routes",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: { cfgSeq },
      cursor: null,
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && session.status === "authenticated"),
    queryFn: async (): Promise<QuerySuccess | QueryFailure> => {
      const result = await api.get("/approval-routes", { query: { limit: 100 } });
      if (result.error || !result.data) {
        return { ok: false, status: result.status, problem: result.error };
      }
      return { ok: true, page: result.data, status: result.status };
    },
  });

  const pageData = query.data?.ok ? query.data.page : null;
  const routes = useMemo(() => pageData?.items ?? [], [pageData]);
  const approvals = useMemo(() => pageData?.approvals ?? [], [pageData]);
  const delegations = useMemo(() => pageData?.delegations ?? [], [pageData]);
  const grants = useMemo(() => pageData?.grants ?? [], [pageData]);
  const persons = useMemo(() => pageData?.persons ?? [], [pageData]);
  const summary = pageData?.summary ?? null;

  const refresh = async () => {
    setCfgSeq((value) => value + 1);
    await queryClient.invalidateQueries({ queryKey: ["list", "approval-routes"] });
    await query.refetch();
  };

  const submitConfigure = async () => {
    setCfgError(null);
    let steps: unknown;
    try {
      steps = JSON.parse(cfgSteps);
    } catch {
      setCfgError("审批步骤须为合法 JSON 数组");
      return;
    }
    if (!Array.isArray(steps)) {
      setCfgError("审批步骤须为 JSON 数组");
      return;
    }
    setBusy(true);
    try {
      const result = await api.post("/approval-routes/configure", {
        body: {
          level: Number(cfgLevel),
          min_amt: cfgMin.trim(),
          ...(cfgMax.trim() ? { max_amt: cfgMax.trim() } : {}),
          currency: cfgCurrency.trim().toUpperCase(),
          steps: steps as never,
          valid_from: cfgValidFrom.trim(),
        },
        idempotencyKey: createIntentKey(),
      });
      if (result.error || !result.data) {
        setCfgError(result.error?.message ?? `保存失败（${result.status}）`);
        return;
      }
      await refresh();
      messageApi.success("审批路由已保存：区间端点无重叠无缺口");
    } catch (error) {
      setCfgError(error instanceof Error ? error.message : "保存失败，请稍后重试");
    } finally {
      setBusy(false);
    }
  };

  const submitPreview = async () => {
    setPreviewError(null);
    if (!pvSubject) {
      setPreviewError("请选择申请人");
      return;
    }
    setPreviewBusy(true);
    try {
      const result = await api.post("/approval-routes/preview", {
        body: {
          subject_id: pvSubject,
          amount: pvAmount.trim(),
          currency: pvCurrency.trim().toUpperCase(),
          level: Number(pvLevel),
        },
        idempotencyKey: createIntentKey(),
      });
      if (result.error || !result.data) {
        setPreview(null);
        setPreviewError(result.error?.message ?? `试算失败（${result.status}）`);
        return;
      }
      setPreview(result.data.preview ?? null);
    } catch (error) {
      setPreviewError(error instanceof Error ? error.message : "试算失败，请稍后重试");
    } finally {
      setPreviewBusy(false);
    }
  };

  const openDelegate = () => {
    setDlGrant(undefined);
    setDlDelegate(undefined);
    setDlFrom("");
    setDlTo("");
    setDlError(null);
    setDelegateOpen(true);
  };

  const submitDelegate = async () => {
    if (!dlGrant || !dlDelegate || !dlFrom.trim() || !dlTo.trim()) {
      setDlError("请选择角色授权、代理人并填写起止时间");
      return;
    }
    setBusy(true);
    setDlError(null);
    try {
      const result = await api.post("/approval-routes/delegate", {
        body: {
          grant_id: dlGrant,
          delegate_id: dlDelegate,
          valid_from: dlFrom.trim(),
          valid_to: dlTo.trim(),
        },
        idempotencyKey: createIntentKey(),
      });
      if (result.error || !result.data) {
        setDlError(result.error?.message ?? `授权失败（${result.status}）`);
        return;
      }
      setDelegateOpen(false);
      await refresh();
      messageApi.success("代理授权已保存：仅授权期内允许代审，到期不能代批");
    } catch (error) {
      setDlError(error instanceof Error ? error.message : "授权失败，请稍后重试");
    } finally {
      setBusy(false);
    }
  };

  const openReroute = (approval: ApprovalBrief) => {
    setRrApproval(approval);
    setRrRoute(undefined);
    setRrReason("");
    setRrError(null);
    setRerouteOpen(true);
  };

  const submitReroute = async () => {
    if (!rrApproval || !rrRoute) {
      setRrError("请选择改签目标路由");
      return;
    }
    if (!rrReason.trim()) {
      setRrError("请填写改签原因");
      return;
    }
    const target = routes.find((route) => route.id === rrRoute);
    if (!target) {
      setRrError("目标路由不存在，请刷新");
      return;
    }
    setBusy(true);
    setRrError(null);
    try {
      const result = await api.post("/approval-routes/reroute", {
        body: {
          id: target.id,
          expected_version: target.row_ver,
          approval_id: rrApproval.id,
          reason: rrReason.trim(),
        },
        idempotencyKey: createIntentKey(),
      });
      if (result.error || !result.data) {
        setRrError(result.error?.message ?? `改签失败（${result.status}）`);
        return;
      }
      setRerouteOpen(false);
      await refresh();
      messageApi.success("在途审批已改签：原链与重新授权记录已保留");
    } catch (error) {
      setRrError(error instanceof Error ? error.message : "改签失败，请稍后重试");
    } finally {
      setBusy(false);
    }
  };

  const routeColumns: ColumnsType<RouteRow> = useMemo(
    () => [
      {
        title: "组织 / 等级",
        key: "org",
        width: 150,
        render: (_: unknown, row) => (
          <div>
            <div>{row.org_code ?? "当前组织"}</div>
            <div className="indicator-hint">风险等级 {row.level}</div>
          </div>
        ),
      },
      {
        title: "金额区间 [下界, 上界)",
        key: "range",
        width: 190,
        render: (_: unknown, row) =>
          `[${row.min_amt}, ${row.max_amt ?? "∞"}) ${row.currency}`,
      },
      {
        title: "审批步骤",
        key: "steps",
        width: 220,
        render: (_: unknown, row) =>
          row.steps
            .map((step) => `${step.step}. ${step.name}（${STEP_KIND_LABELS[step.kind] ?? step.kind}）`)
            .join(" → "),
      },
      {
        title: "生效 / 状态",
        key: "valid",
        width: 185,
        render: (_: unknown, row) => (
          <div>
            <div>
              <DateTimeText value={row.valid_from} />
            </div>
            <Tag color={row.active ? "success" : "default"}>{row.active ? "生效中" : "未生效/已失效"}</Tag>
          </div>
        ),
      },
    ],
    [],
  );

  const chainColumns: ColumnsType<PreviewStep> = useMemo(
    () => [
      { title: "步骤", dataIndex: "step", key: "step", width: 70 },
      {
        title: "名称 / 类型",
        key: "name",
        width: 160,
        render: (_: unknown, row) => (
          <div>
            <div>{row.name}</div>
            <div className="indicator-hint">
              {STEP_KIND_LABELS[row.kind] ?? row.kind}
              {row.role_code ? ` · ${row.role_code}` : ""}
            </div>
          </div>
        ),
      },
      {
        title: "状态",
        key: "status",
        width: 110,
        render: (_: unknown, row) =>
          row.status === "escalated" ? (
            <Tag color="orange">升级队列</Tag>
          ) : (
            <Tag color="success">可审批</Tag>
          ),
      },
      {
        title: "审批人 / 代理",
        key: "assignees",
        render: (_: unknown, row) => (
          <div>
            {row.assignees.length === 0
              ? "无可用审批人（不自动放行）"
              : row.assignees.map((assignee) => (
                  <span key={assignee.person_id} style={{ marginRight: 8 }}>
                    {assignee.identity_key}
                    {assignee.via_delegate ? (
                      <Tag color="purple" style={{ marginLeft: 4 }}>
                        代理{assignee.valid_to ? `至 ${assignee.valid_to.slice(0, 16)}` : ""}
                      </Tag>
                    ) : null}
                  </span>
                ))}
            {row.note ? <div className="indicator-hint">{row.note}</div> : null}
          </div>
        ),
      },
    ],
    [],
  );

  const approvalColumns: ColumnsType<ApprovalBrief> = useMemo(
    () => [
      {
        title: "审批实例",
        key: "id",
        width: 150,
        render: (_: unknown, row) => (
          <div>
            <div>#{row.id.slice(0, 8)}</div>
            <div className="indicator-hint">路由 #{row.route_id.slice(0, 8)}</div>
          </div>
        ),
      },
      {
        title: "状态",
        key: "state",
        width: 120,
        render: (_: unknown, row) => {
          const info = APPROVAL_STATE_LABELS[row.state] ?? { label: row.state, color: "default" };
          return <Tag color={info.color}>{info.label}</Tag>;
        },
      },
      {
        title: "申请人 / 决策",
        key: "applicant",
        width: 190,
        render: (_: unknown, row) => (
          <div>
            <div>申请人 #{row.applicant_id.slice(0, 8)}</div>
            <div className="indicator-hint">
              决策 {String((row.chain as Record<string, unknown>).decision ?? "—")} · 重新授权{" "}
              {Array.isArray((row.chain as Record<string, unknown>).reauthorizations)
                ? ((row.chain as Record<string, unknown>).reauthorizations as unknown[]).length
                : 0}{" "}
              条
            </div>
          </div>
        ),
      },
      {
        title: "授权截止",
        key: "expires",
        width: 160,
        render: (_: unknown, row) => <DateTimeText value={row.expires_at} />,
      },
      {
        title: "操作",
        key: "action",
        width: 150,
        render: (_: unknown, row) =>
          canReroute && row.state === "pending" ? (
            <Button
              size="small"
              aria-label={`改签审批 ${row.id.slice(0, 8)}`}
              onClick={() => openReroute(row)}
            >
              在途改签
            </Button>
          ) : (
            "—"
          ),
      },
    ],
    [canReroute],
  );

  const delegationColumns: ColumnsType<DelegationBrief> = useMemo(
    () => [
      { title: "角色授权", key: "grant", width: 160, render: (_: unknown, row) => `#${row.grant_id.slice(0, 8)}` },
      { title: "代理人", key: "delegate", width: 150, render: (_: unknown, row) => row.delegate_key ?? row.delegate_id },
      {
        title: "授权期",
        key: "window",
        width: 260,
        render: (_: unknown, row) => (
          <span>
            <DateTimeText value={row.valid_from} /> ~ {row.valid_to ? <DateTimeText value={row.valid_to} /> : "长期"}
          </span>
        ),
      },
      {
        title: "状态",
        key: "state",
        width: 110,
        render: (_: unknown, row) => {
          const info = DELEGATION_STATE_LABELS[row.state] ?? { label: row.state, color: "default" };
          return <Tag color={info.color}>{info.label}</Tag>;
        },
      },
    ],
    [],
  );

  return (
    <>
      {contextHolder}
      <PageHeader
        objectName="审批流程"
        objectCode="APPROVAL-ROUTES"
        title="审批流程"
        subtitle="配置按组织、风险等级、币种和金额区间的审批路由，端点重叠或缺口阻止配置；试算按申请人有效组织、等级、币种与金额匹配路由并列出审批链、代理忽略项与升级队列；本人自批一律阻断；代理仅授权期内有效、到期不能代批；在途改签保留原链与重新授权记录。"
        dataTime={pageData?.as_of ? new Date(pageData.as_of).toLocaleString("zh-CN") : "待核验"}
        scope={session.orgId ? orgLabel(session.orgId) : "当前授权组织"}
        snapshot="路由与代理实时配置"
      />

      {query.isLoading ? <LoadingState label="正在加载审批流程" /> : null}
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
          <div className="ns-grid" aria-label="审批流程汇总">
            <MetricCard title="审批路由">
              <span className="ns-metric-value">{summary?.route_count ?? routes.length}</span>
            </MetricCard>
            <MetricCard title="审批实例">
              <span className="ns-metric-value">{summary?.approval_count ?? approvals.length}</span>
            </MetricCard>
            <MetricCard title="代理授权">
              <span className="ns-metric-value">{summary?.delegation_count ?? delegations.length}</span>
            </MetricCard>
            <MetricCard title="角色授权">
              <span className="ns-metric-value">{grants.length}</span>
            </MetricCard>
          </div>

          <Alert
            type="info"
            showIcon
            className="indicator-na-alert"
            title="审批路线与职责分离口径"
            description={
              summary?.note ??
              "金额区间按 [下界, 上界) 比较；本人自批一律阻断；代理到期不能代批；审批人不可用进入升级队列而不自动放行。"
            }
          />

          <section aria-label="审批路由列表">
            <h2 style={{ fontSize: 16 }}>审批路由（点击查看步骤与摘要）</h2>
            {routes.length === 0 ? (
              <EmptyState title="当前组织暂无审批路由" description="请在下方配置金额区间与审批步骤。" />
            ) : (
              <DataTable<RouteRow>
                ariaLabel="审批路由列表"
                columns={routeColumns}
                rows={routes}
                total={routes.length}
                page={1}
                pageSize={30}
                onPageChange={() => undefined}
                loading={query.isFetching}
                onRowActivate={(row) => {
                  setSelectedRoute(row);
                  setRouteDrawerOpen(true);
                }}
                rowAriaLabel={(row) =>
                  `查看审批路由 ${row.org_code ?? "ORG"}-L${row.level}-${row.currency}-${row.min_amt}`
                }
                mobileFields={[
                  {
                    key: "org",
                    label: "组织 / 等级",
                    render: (row) => `${row.org_code ?? "当前组织"} · 等级 ${row.level}`,
                  },
                  {
                    key: "range",
                    label: "金额区间",
                    render: (row) => `[${row.min_amt}, ${row.max_amt ?? "∞"}) ${row.currency}`,
                  },
                  {
                    key: "steps",
                    label: "步骤",
                    render: (row) => row.steps.map((step) => step.name).join(" → "),
                  },
                ]}
              />
            )}
          </section>

          {canConfigure ? (
            <section className="ns-card order-group-card" aria-label="配置审批路由">
              <h2>配置审批路由（金额区间端点检查）</h2>
              {cfgError ? <Alert type="error" showIcon title="配置失败" description={cfgError} /> : null}
              <div className="policy-form-grid">
                <label htmlFor="approval-level">风险等级</label>
                <Input id="approval-level" aria-label="风险等级" value={cfgLevel} onChange={(e) => setCfgLevel(e.target.value)} />
                <label htmlFor="approval-currency">币种</label>
                <Input id="approval-currency" aria-label="币种" value={cfgCurrency} onChange={(e) => setCfgCurrency(e.target.value)} />
                <label htmlFor="approval-min">金额下界（含）</label>
                <Input id="approval-min" aria-label="金额下界" value={cfgMin} onChange={(e) => setCfgMin(e.target.value)} />
                <label htmlFor="approval-max">金额上界（不含，留空表示无上界）</label>
                <Input id="approval-max" aria-label="金额上界" value={cfgMax} onChange={(e) => setCfgMax(e.target.value)} />
                <label htmlFor="approval-valid-from">生效时刻（含时区）</label>
                <Input
                  id="approval-valid-from"
                  aria-label="生效时刻"
                  value={cfgValidFrom}
                  onChange={(e) => setCfgValidFrom(e.target.value)}
                />
                <label htmlFor="approval-steps-json">审批步骤（JSON）</label>
                <Input.TextArea
                  id="approval-steps-json"
                  aria-label="审批步骤"
                  rows={6}
                  value={cfgSteps}
                  onChange={(e) => setCfgSteps(e.target.value)}
                />
              </div>
              <div style={{ marginTop: 12 }}>
                <Button type="primary" loading={busy} onClick={() => void submitConfigure()}>
                  保存路由
                </Button>
              </div>
            </section>
          ) : null}

          <section className="ns-card order-group-card" aria-label="路由试算">
            <h2>路由试算（匹配组织、等级、币种、金额与代理期限）</h2>
            {previewError ? <Alert type="error" showIcon title="试算被阻断" description={previewError} /> : null}
            <div className="policy-form-grid">
              <label htmlFor="approval-preview-subject">申请人</label>
              <Select
                id="approval-preview-subject"
                aria-label="申请人"
                showSearch
                optionFilterProp="label"
                value={pvSubject}
                onChange={(value) => setPvSubject(value)}
                placeholder="选择申请人"
                options={persons.map((person) => ({
                  value: person.id,
                  label: `${person.identity_key}（${person.state}）`,
                }))}
              />
              <label htmlFor="approval-preview-amount">申请金额</label>
              <Input id="approval-preview-amount" aria-label="申请金额" value={pvAmount} onChange={(e) => setPvAmount(e.target.value)} />
              <label htmlFor="approval-preview-currency">币种</label>
              <Input id="approval-preview-currency" aria-label="试算币种" value={pvCurrency} onChange={(e) => setPvCurrency(e.target.value)} />
              <label htmlFor="approval-preview-level">风险等级</label>
              <Input id="approval-preview-level" aria-label="试算风险等级" value={pvLevel} onChange={(e) => setPvLevel(e.target.value)} />
            </div>
            <div style={{ marginTop: 12 }}>
              {canPreview ? (
                <Button type="primary" loading={previewBusy} onClick={() => void submitPreview()}>
                  试算
                </Button>
              ) : null}
            </div>
            {preview ? (
              <div style={{ marginTop: 16 }} aria-label="试算结果">
                <Alert
                  type={DECISION_LABELS[preview.decision]?.type ?? "info"}
                  showIcon
                  title={`试算结论：${DECISION_LABELS[preview.decision]?.label ?? preview.decision}`}
                  description={`命中路由 ${preview.route_id.slice(0, 8)}（组织 ${preview.route_org_code || preview.route_org_id.slice(0, 8)} · 等级 ${preview.route_level}），金额 ${preview.amount} ${preview.currency}；${preview.note}`}
                />
                {preview.self_approval_blocked ? (
                  <Alert
                    type="warning"
                    showIcon
                    title="本人自批已阻断"
                    description="申请人与审批人相同时已从审批链排除，不会允许自批。"
                  />
                ) : null}
                {preview.escalations.length > 0 ? (
                  <Alert
                    type="warning"
                    showIcon
                    title="升级队列（不自动放行）"
                    description={preview.escalations
                      .map((item) => `步骤 ${item.step} ${item.name}：${item.reason}；${item.handling}`)
                      .join("；")}
                  />
                ) : null}
                {preview.ignored_delegations.length > 0 ? (
                  <Alert
                    type="info"
                    showIcon
                    title="已忽略的代理授权（到期/未生效/代理人不可用不能代批）"
                    description={preview.ignored_delegations
                      .map((item) => `${item.delegate_id.slice(0, 8)}：${item.reason}`)
                      .join("；")}
                  />
                ) : null}
                <Table<PreviewStep>
                  rowKey="step"
                  size="small"
                  pagination={false}
                  scroll={{ x: 720 }}
                  columns={chainColumns}
                  dataSource={preview.chain}
                  aria-label="试算审批链"
                />
              </div>
            ) : null}
          </section>

          <section className="ns-card order-group-card" aria-label="代理授权">
            <h2>代理授权（仅授权期内允许代审，到期不能代批）</h2>
            {canDelegate ? (
              <Button onClick={openDelegate} style={{ marginBottom: 12 }}>
                授权代理
              </Button>
            ) : null}
            <Table<DelegationBrief>
              rowKey="id"
              size="small"
              pagination={false}
              scroll={{ x: 760 }}
              columns={delegationColumns}
              dataSource={delegations}
              aria-label="代理授权列表"
              locale={{ emptyText: "暂无代理授权" }}
            />
          </section>

          <section className="ns-card order-group-card" aria-label="在途审批">
            <h2>审批实例（原链保留；待审批可改签）</h2>
            <Table<ApprovalBrief>
              rowKey="id"
              size="small"
              pagination={false}
              scroll={{ x: 840 }}
              columns={approvalColumns}
              dataSource={approvals}
              aria-label="审批实例列表"
              locale={{ emptyText: "暂无审批实例" }}
            />
          </section>
        </>
      ) : null}

      <DetailDrawer
        open={routeDrawerOpen}
        onClose={() => setRouteDrawerOpen(false)}
        width={640}
        title={
          selectedRoute
            ? `审批路由 ${selectedRoute.org_code ?? "组织"} · L${selectedRoute.level} · ${selectedRoute.min_amt}~${selectedRoute.max_amt ?? "∞"} ${selectedRoute.currency}`
            : "审批路由"
        }
        ariaLabel="审批路由详情"
      >
        {selectedRoute ? (
          <div className="ns-detail-stack">
            <Descriptions column={1} bordered size="small">
              <Descriptions.Item label="金额区间">
                [{selectedRoute.min_amt}, {selectedRoute.max_amt ?? "∞"}) {selectedRoute.currency}
              </Descriptions.Item>
              <Descriptions.Item label="生效时刻">
                <DateTimeText value={selectedRoute.valid_from} />
              </Descriptions.Item>
              <Descriptions.Item label="步骤">
                {selectedRoute.steps
                  .map((step) => `${step.step}. ${step.name}（${STEP_KIND_LABELS[step.kind] ?? step.kind}）`)
                  .join(" → ")}
              </Descriptions.Item>
              <Descriptions.Item label="内容摘要">
                <code className="ns-digest">{selectedRoute.digest}</code>
              </Descriptions.Item>
            </Descriptions>
          </div>
        ) : null}
      </DetailDrawer>

      <Modal
        open={delegateOpen}
        title="授权代理"
        onCancel={() => setDelegateOpen(false)}
        onOk={() => void submitDelegate()}
        okText="保存代理"
        cancelText="取消"
        confirmLoading={busy}
        destroyOnHidden
      >
        <div className="policy-form">
          {dlError ? <Alert type="error" showIcon title="授权失败" description={dlError} /> : null}
          <Alert
            type="info"
            showIcon
            title="仅授权期内允许代审"
            description="代理到期后自动不能代批，试算会忽略并列出原因；不能向授权本人设置代理。"
          />
          <div className="policy-form-grid">
            <label htmlFor="approval-delegate-grant">角色授权</label>
            <Select
              id="approval-delegate-grant"
              aria-label="角色授权"
              showSearch
              optionFilterProp="label"
              value={dlGrant}
              onChange={(value) => setDlGrant(value)}
              placeholder="选择角色授权"
              options={grants
                .filter((grant) => grant.active)
                .map((grant) => ({
                  value: grant.id,
                  label: `${grant.identity_key} · ${grant.role_code}`,
                }))}
            />
            <label htmlFor="approval-delegate-person">代理人</label>
            <Select
              id="approval-delegate-person"
              aria-label="代理人"
              showSearch
              optionFilterProp="label"
              value={dlDelegate}
              onChange={(value) => setDlDelegate(value)}
              placeholder="选择代理人"
              options={persons.map((person) => ({
                value: person.id,
                label: `${person.identity_key}（${person.state}）`,
              }))}
            />
            <label htmlFor="approval-delegate-from">起始时间（含时区）</label>
            <Input
              id="approval-delegate-from"
              aria-label="代理起始时间"
              value={dlFrom}
              onChange={(event) => setDlFrom(event.target.value)}
              placeholder="2026-12-20T00:00:00+00:00"
            />
            <label htmlFor="approval-delegate-to">截止时间（含时区）</label>
            <Input
              id="approval-delegate-to"
              aria-label="代理截止时间"
              value={dlTo}
              onChange={(event) => setDlTo(event.target.value)}
              placeholder="2026-12-23T00:00:00+00:00"
            />
          </div>
        </div>
      </Modal>

      <Modal
        open={rerouteOpen}
        title="在途改签"
        onCancel={() => setRerouteOpen(false)}
        onOk={() => void submitReroute()}
        okText="确认改签"
        cancelText="取消"
        confirmLoading={busy}
        destroyOnHidden
      >
        <div className="policy-form">
          {rrError ? <Alert type="error" showIcon title="改签失败" description={rrError} /> : null}
          <Alert
            type="warning"
            showIcon
            title={`改签审批 #${rrApproval?.id.slice(0, 8) ?? ""}`}
            description="原审批实例保留原链并置为作废；新建待审批实例绑定目标路由并保存原链及重新授权记录。"
          />
          <div className="policy-form-grid">
            <label htmlFor="approval-reroute-route">目标路由</label>
            <Select
              id="approval-reroute-route"
              aria-label="目标路由"
              showSearch
              optionFilterProp="label"
              value={rrRoute}
              onChange={(value) => setRrRoute(value)}
              placeholder="选择目标路由"
              options={routes.map((route) => ({
                value: route.id,
                label: `${route.org_code ?? "组织"} · L${route.level} · ${route.currency} [${route.min_amt}, ${route.max_amt ?? "∞"}) · v${route.row_ver}`,
              }))}
            />
            <label htmlFor="approval-reroute-reason">改签原因</label>
            <Input
              id="approval-reroute-reason"
              aria-label="改签原因"
              value={rrReason}
              onChange={(event) => setRrReason(event.target.value)}
              placeholder="说明改签依据"
            />
          </div>
        </div>
      </Modal>
    </>
  );
}
