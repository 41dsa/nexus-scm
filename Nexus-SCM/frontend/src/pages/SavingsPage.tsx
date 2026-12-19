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

type SavingsRow = components["schemas"]["SavingsRow"];
type SavingsPage = components["schemas"]["SavingsRowPage"];
type BaseBrief = components["schemas"]["SavingsBaselineBrief"];

interface QueryFailure {
  ok: false;
  status: number;
  problem?: Problem;
}
interface QuerySuccess {
  ok: true;
  page: SavingsPage;
  status: number;
}

const STATE_LABELS: Record<string, { label: string; color: string }> = {
  confirmed: { label: "已确认", color: "success" },
  reversed: { label: "已冲销", color: "default" },
  reversal: { label: "冲销单", color: "warning" },
};

function stateLabel(value?: string): { label: string; color: string } {
  if (!value) return { label: "—", color: "default" };
  return STATE_LABELS[value] ?? { label: value, color: "default" };
}

function amountText(value?: string, currency?: string): string {
  if (value === undefined) return "—";
  return currency ? `${value} ${currency}` : value;
}

export function SavingsPage() {
  const api = useApi();
  const session = useSession();
  const [messageApi, contextHolder] = message.useMessage();
  const canBaseline = hasPermission(session.permissions, "savings.baseline");
  const canAllocate = hasPermission(session.permissions, "savings.allocate");
  const canReverse = hasPermission(session.permissions, "savings.reverse");

  const [draftPeriod, setDraftPeriod] = useState("");
  const [draftVoucher, setDraftVoucher] = useState<string | undefined>(undefined);
  const [draftValue, setDraftValue] = useState<string | undefined>(undefined);
  const [applied, setApplied] = useState<{
    period: string;
    voucherId?: string;
    valueId?: string;
  }>({ period: "" });
  const [cursors, setCursors] = useState<(string | undefined)[]>([undefined]);
  const [cursorIndex, setCursorIndex] = useState(0);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [busy, setBusy] = useState(false);

  const [baselineOpen, setBaselineOpen] = useState(false);
  const [baseCohort, setBaseCohort] = useState("");
  const [basePeriod, setBasePeriod] = useState("2026-12-01");
  const [baseVolume, setBaseVolume] = useState("");
  const [baseRate, setBaseRate] = useState("");
  const [baseCurrency, setBaseCurrency] = useState("CNY");
  const [baseError, setBaseError] = useState<string | null>(null);

  const [allocateOpen, setAllocateOpen] = useState(false);
  const [allocVoucher, setAllocVoucher] = useState<string | undefined>(undefined);
  const [allocValue, setAllocValue] = useState<string | undefined>(undefined);
  const [allocAmount, setAllocAmount] = useState("");
  const [allocCurrency, setAllocCurrency] = useState("CNY");
  const [allocError, setAllocError] = useState<string | null>(null);

  const [reverseOpen, setReverseOpen] = useState(false);
  const [reverseReason, setReverseReason] = useState("");
  const [reverseError, setReverseError] = useState<string | null>(null);

  const currentCursor = cursors[cursorIndex];
  const query = useQuery({
    queryKey: listQueryKey({
      resource: "savings",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: applied,
      cursor: currentCursor ?? null,
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && session.status === "authenticated"),
    queryFn: async (): Promise<QuerySuccess | QueryFailure> => {
      const result = await api.get("/savings", {
        query: {
          period: applied.period || undefined,
          voucher_id: applied.voucherId,
          value_id: applied.valueId,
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
  const baselines = useMemo(() => pageData?.baselines ?? [], [pageData]);
  const vouchers = useMemo(() => pageData?.vouchers ?? [], [pageData]);
  const valueEvents = useMemo(() => pageData?.value_events ?? [], [pageData]);
  const summary = pageData?.summary ?? null;
  const selected = useMemo(
    () => (selectedId ? rows.find((row) => row.id === selectedId) ?? null : null),
    [rows, selectedId],
  );

  const refreshFirstPage = async () => {
    setCursors([undefined]);
    setCursorIndex(0);
    await query.refetch();
  };

  const openBaseline = () => {
    setBaseCohort("");
    setBasePeriod("2026-12-01");
    setBaseVolume("");
    setBaseRate("");
    setBaseCurrency("CNY");
    setBaseError(null);
    setBaselineOpen(true);
  };

  const handleBaseline = async () => {
    if (!pageData?.snapshot_id) {
      setBaseError("当前没有可用封存快照，无法冻结基线");
      return;
    }
    if (!baseCohort.trim() || !basePeriod) {
      setBaseError("请填写可比组与会计期");
      return;
    }
    setBusy(true);
    setBaseError(null);
    try {
      const result = await api.post("/savings/baseline", {
        body: {
          snapshot_id: pageData.snapshot_id,
          cohort: baseCohort.trim(),
          period: basePeriod,
          volume: baseVolume.trim(),
          rate: baseRate.trim(),
          currency: baseCurrency,
        } as components["schemas"]["SavingsBaselineInput"],
        idempotencyKey: createIntentKey(),
      });
      if (result.error || !result.data) {
        setBaseError(result.error?.message ?? `冻结失败（${result.status}）`);
        return;
      }
      setBaselineOpen(false);
      await refreshFirstPage();
      messageApi.success("费用基线已冻结（业务量、币种、会计期与快照）");
    } catch (error) {
      setBaseError(error instanceof Error ? error.message : "冻结失败，请稍后重试");
    } finally {
      setBusy(false);
    }
  };

  const openAllocate = () => {
    setAllocVoucher(undefined);
    setAllocValue(undefined);
    setAllocAmount("");
    setAllocCurrency("CNY");
    setAllocError(null);
    setAllocateOpen(true);
  };

  const handleAllocate = async () => {
    if (!allocVoucher || !allocValue || !allocAmount.trim()) {
      setAllocError("请选择凭证行、价值事件并填写分摊金额");
      return;
    }
    setBusy(true);
    setAllocError(null);
    try {
      const result = await api.post("/savings/allocate", {
        body: {
          voucher_id: allocVoucher,
          value_id: allocValue,
          amount: allocAmount.trim(),
          currency: allocCurrency,
        } as components["schemas"]["SavingsAllocateInput"],
        idempotencyKey: createIntentKey(),
      });
      if (result.error || !result.data) {
        setAllocError(result.error?.message ?? `分摊失败（${result.status}）`);
        return;
      }
      setAllocateOpen(false);
      await refreshFirstPage();
      messageApi.success("复核分摊已确认；登记人与复核人已分离，负差额如实保留");
    } catch (error) {
      setAllocError(error instanceof Error ? error.message : "分摊失败，请稍后重试");
    } finally {
      setBusy(false);
    }
  };

  const openReverse = () => {
    setReverseReason("");
    setReverseError(null);
    setReverseOpen(true);
  };

  const handleReverse = async () => {
    if (!selected) return;
    if (!reverseReason.trim()) {
      setReverseError("请填写冲销原因");
      return;
    }
    setBusy(true);
    setReverseError(null);
    try {
      const result = await api.post("/savings/reverse", {
        body: {
          share_id: selected.id,
          reason: reverseReason.trim(),
        } as components["schemas"]["SavingsReverseInput"],
        idempotencyKey: createIntentKey(),
      });
      if (result.error || !result.data) {
        setReverseError(result.error?.message ?? `冲销失败（${result.status}）`);
        return;
      }
      setReverseOpen(false);
      await query.refetch();
      messageApi.success("已生成关联原分摊的冲销记录，凭证余额已恢复");
    } catch (error) {
      setReverseError(error instanceof Error ? error.message : "冲销失败，请稍后重试");
    } finally {
      setBusy(false);
    }
  };

  const columns: ColumnsType<SavingsRow> = useMemo(
    () => [
      {
        title: "凭证行",
        key: "voucher",
        width: 170,
        render: (_: unknown, row) => (
          <div>
            <div>
              {row.voucher_ref_no ?? "—"}#{row.voucher_seq ?? "—"}
            </div>
            <div className="indicator-hint">
              {row.period ?? "—"} · {row.voucher_item ?? "—"}
            </div>
          </div>
        ),
      },
      {
        title: "价值事件",
        key: "value",
        width: 200,
        render: (_: unknown, row) => (
          <div>
            <div>{row.conclusion ?? "—"}</div>
            <div className="indicator-hint">
              {row.cohort ? `可比组 ${row.cohort}` : "无基线"} · {row.kind ?? "—"}
            </div>
          </div>
        ),
      },
      {
        title: "分摊金额",
        key: "share_amount",
        width: 110,
        align: "right",
        render: (_: unknown, row) => amountText(row.share_amount, row.currency),
      },
      {
        title: "凭证金额 / 已分 / 余额",
        key: "voucher_amount",
        width: 185,
        align: "right",
        render: (_: unknown, row) => (
          <div>
            <div>
              {row.amount} / {row.used} / {row.balance} {row.currency}
            </div>
          </div>
        ),
      },
      {
        title: "净差额",
        key: "net",
        width: 105,
        align: "right",
        render: (_: unknown, row) => {
          const numeric = Number(row.net);
          return (
            <span style={{ color: Number.isFinite(numeric) && numeric < 0 ? "#B42336" : undefined }}>
              {amountText(row.net, row.currency)}
            </span>
          );
        },
      },
      {
        title: "状态",
        key: "state",
        width: 90,
        render: (_: unknown, row) => {
          const style = stateLabel(row.state);
          return (
            <Tag color={style.color} aria-label={`分摊状态：${style.label}`}>
              {style.label}
            </Tag>
          );
        },
      },
      {
        title: "复核人 / 时间",
        key: "reviewer",
        width: 150,
        render: (_: unknown, row) => (
          <div>
            <div>{row.reviewer_id ? `${row.reviewer_id.slice(0, 8)}…` : "—"}</div>
            <div className="indicator-hint">
              {row.created_at ? <DateTimeText value={row.created_at} /> : "—"}
            </div>
          </div>
        ),
      },
    ],
    [],
  );

  const baselineColumns: ColumnsType<BaseBrief> = useMemo(
    () => [
      { title: "可比组", dataIndex: "cohort", key: "cohort", width: 160 },
      { title: "会计期", dataIndex: "period", key: "period", width: 120 },
      {
        title: "业务量 / 费率",
        key: "volume_rate",
        width: 150,
        render: (_: unknown, row) => `${row.volume} / ${row.rate} ${row.currency}`,
      },
      {
        title: "锁定快照",
        dataIndex: "snapshot_id",
        key: "snapshot_id",
        width: 160,
        render: (value?: string) => (value ? `${value.slice(0, 8)}…` : "—"),
      },
    ],
    [],
  );

  const negativeSelected = selected ? Number(selected.net) < 0 : false;

  return (
    <>
      {contextHolder}
      <PageHeader
        objectName="成本收益"
        objectCode="SAVINGS"
        title="成本收益"
        subtitle="按财务凭证补录直接收益：冻结费用基线、独立复核分摊（累计不超过凭证可分摊净额）、保留负差额、全额冲销关联原分摊并恢复余额。"
        dataTime={pageData?.as_of ? new Date(pageData.as_of).toLocaleString("zh-CN") : "待核验"}
        scope={session.orgId ? orgLabel(session.orgId) : "当前授权组织"}
        snapshot={pageData?.snapshot_id ? `${pageData.snapshot_id.slice(0, 8)}…` : "未发布"}
        actions={
          <>
            {canBaseline ? <Button onClick={openBaseline}>费用基线</Button> : null}
            {canAllocate ? (
              <Button type="primary" onClick={openAllocate}>
                复核分摊
              </Button>
            ) : null}
          </>
        }
      />

      <FilterBar
        ariaLabel="成本收益筛选"
        onSubmit={() => {
          setApplied({
            period: draftPeriod,
            voucherId: draftVoucher,
            valueId: draftValue,
          });
          setCursors([undefined]);
          setCursorIndex(0);
        }}
        onReset={() => {
          setDraftPeriod("");
          setDraftVoucher(undefined);
          setDraftValue(undefined);
          setApplied({ period: "" });
          setCursors([undefined]);
          setCursorIndex(0);
        }}
      >
        <FilterField label="会计期" htmlFor="savings-period">
          <Input
            id="savings-period"
            type="date"
            aria-label="会计期"
            value={draftPeriod}
            onChange={(event) => setDraftPeriod(event.target.value)}
            style={{ minWidth: 160 }}
          />
        </FilterField>
        <FilterField label="凭证行" htmlFor="savings-voucher">
          <Select
            id="savings-voucher"
            aria-label="凭证行筛选"
            allowClear
            value={draftVoucher}
            onChange={(value) => setDraftVoucher(value)}
            placeholder="全部凭证行"
            style={{ minWidth: 230 }}
            options={vouchers.map((voucher) => ({
              value: voucher.id,
              label: `${voucher.ref_no}#${voucher.seq} ${voucher.item}`,
            }))}
          />
        </FilterField>
        <FilterField label="价值事件" htmlFor="savings-value">
          <Select
            id="savings-value"
            aria-label="价值事件筛选"
            allowClear
            value={draftValue}
            onChange={(value) => setDraftValue(value)}
            placeholder="全部价值事件"
            style={{ minWidth: 230 }}
            options={valueEvents.map((event) => ({
              value: event.id,
              label: `${event.net} ${event.currency} · ${event.conclusion}`,
            }))}
          />
        </FilterField>
      </FilterBar>

      {query.isLoading ? <LoadingState label="正在加载成本收益" /> : null}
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
            title={summary?.note ?? "分摊累计不得超过凭证可分摊净额；负差额保留实际负数。"}
            description="登记人与复核人必须为不同自然人；仅直接节省价值事件可分摊；已确认分摊只能通过全额冲销更正，原凭证与原复核人保留。"
          />
          <div className="ns-grid" aria-label="成本收益汇总">
            <MetricCard title="分摊记录">
              <span className="ns-metric-value">{summary?.share_count ?? 0}</span>
            </MetricCard>
            <MetricCard title="已确认">
              <span className="ns-metric-value">{summary?.confirmed_count ?? 0}</span>
            </MetricCard>
            <MetricCard title="已冲销 / 冲销单">
              <span className="ns-metric-value">
                {summary?.reversed_count ?? 0} / {summary?.reversal_count ?? 0}
              </span>
            </MetricCard>
            <MetricCard title="负差额条目">
              <span className="ns-metric-value">{summary?.negative_net_count ?? 0}</span>
            </MetricCard>
          </div>

          <section className="ns-card order-group-card" aria-label="费用基线列表">
            <h2>费用基线（冻结业务量、币种、会计期与快照）</h2>
            <Table<BaseBrief>
              rowKey="id"
              size="small"
              pagination={false}
              scroll={{ x: 640 }}
              columns={baselineColumns}
              dataSource={baselines}
              aria-label="费用基线表"
              locale={{ emptyText: "暂无费用基线，请先点击“费用基线”录入" }}
            />
          </section>

          {rows.length === 0 ? (
            <EmptyState
              title="当前条件下无分摊记录"
              description="可调整会计期或凭证筛选，或点击“复核分摊”录入直接收益分摊。"
              onClear={() => {
                setDraftPeriod("");
                setDraftVoucher(undefined);
                setDraftValue(undefined);
                setApplied({ period: "" });
                setCursors([undefined]);
                setCursorIndex(0);
              }}
            />
          ) : (
            <DataTable<SavingsRow>
              ariaLabel="成本收益列表"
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
              rowAriaLabel={(row) => `查看分摊记录 ${row.ref_no ?? row.id}`}
              mobileFields={[
                {
                  key: "voucher",
                  label: "凭证行",
                  render: (row) => `${row.voucher_ref_no ?? "—"}#${row.voucher_seq ?? "—"}`,
                },
                {
                  key: "conclusion",
                  label: "价值事件",
                  render: (row) => row.conclusion ?? "—",
                },
                {
                  key: "share_amount",
                  label: "分摊 / 净差额",
                  render: (row) =>
                    `${amountText(row.share_amount, row.currency)} / ${amountText(row.net, row.currency)}`,
                },
                {
                  key: "state",
                  label: "状态",
                  render: (row) => stateLabel(row.state).label,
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
        title={selected ? `分摊记录 ${selected.ref_no ?? selected.id}` : "成本收益详情"}
        ariaLabel="成本收益详情"
        footer={
          selected && canReverse && selected.state === "confirmed" ? (
            <div className="policy-drawer-actions">
              <Button danger onClick={openReverse}>
                全额冲销
              </Button>
            </div>
          ) : null
        }
      >
        {selected ? (
          <div className="ns-detail-stack">
            {selected.state === "reversed" ? (
              <Alert
                type="warning"
                showIcon
                title="已冲销：原分摊保留，凭证余额已恢复"
                description="冲销记录关联原分摊，不修改原凭证与原复核人；已确认项如需更正，请使用新凭证重新登记并复核。"
              />
            ) : null}
            {selected.state === "reversal" ? (
              <Alert
                type="info"
                showIcon
                title="冲销记录"
                description={`本记录为原分摊 ${selected.reversal_id ? `${selected.reversal_id.slice(0, 8)}…` : ""} 的全额冲销单，原分摊及历史仍保留。`}
              />
            ) : null}
            {negativeSelected ? (
              <Alert
                type="error"
                showIcon
                title="负差额：保留实际负数"
                description="价值事件净额（毛节省 - 干预成本 - 剩余损失 - 重叠扣减）为负，已如实显示，不截断为零，也不与估算收益叠加。"
              />
            ) : null}
            <Descriptions column={1} bordered size="small">
              <Descriptions.Item label="分摊状态">
                {stateLabel(selected.state).label}
              </Descriptions.Item>
              <Descriptions.Item label="凭证行">
                {selected.voucher_ref_no}#{selected.voucher_seq} · {selected.voucher_item} · 会计期{" "}
                {selected.period}
              </Descriptions.Item>
              <Descriptions.Item label="凭证金额 / 已分 / 余额">
                {selected.amount} / {selected.used} / {selected.balance} {selected.currency}
              </Descriptions.Item>
              <Descriptions.Item label="本次分摊金额">
                {amountText(selected.share_amount, selected.currency)}
              </Descriptions.Item>
              <Descriptions.Item label="复核请求号">
                {selected.ref_no ?? "—"}
              </Descriptions.Item>
              <Descriptions.Item label="价值事件">
                {selected.conclusion ?? "—"}（{selected.kind ?? "—"}）
              </Descriptions.Item>
              <Descriptions.Item label="可比组 / 基线">
                {selected.cohort ?? "无基线"} · {selected.baseline_id ? `${selected.baseline_id.slice(0, 8)}…` : "—"}
              </Descriptions.Item>
              <Descriptions.Item label="毛节省 / 干预成本 / 剩余损失 / 重叠扣减">
                {selected.gross} / {selected.cost} / {selected.residual} / {selected.overlap}{" "}
                {selected.currency}
              </Descriptions.Item>
              <Descriptions.Item label="净差额">
                <span style={{ color: negativeSelected ? "#B42336" : undefined, fontWeight: 600 }}>
                  {amountText(selected.net, selected.currency)}
                </span>
              </Descriptions.Item>
              <Descriptions.Item label="登记人 / 复核人">
                {selected.author_id ? `${selected.author_id.slice(0, 8)}…` : "—"} /{" "}
                {selected.reviewer_id ? `${selected.reviewer_id.slice(0, 8)}…` : "—"}（独立复核）
              </Descriptions.Item>
              {selected.reversal_id ? (
                <Descriptions.Item label="冲销原分摊">
                  {selected.reversal_id.slice(0, 8)}…
                </Descriptions.Item>
              ) : null}
              <Descriptions.Item label="确认时间">
                {selected.created_at ? <DateTimeText value={selected.created_at} /> : "—"}
              </Descriptions.Item>
              <Descriptions.Item label="内容摘要">
                <code className="ns-digest">{selected.digest}</code>
              </Descriptions.Item>
            </Descriptions>
          </div>
        ) : null}
      </DetailDrawer>

      <Modal
        open={baselineOpen}
        title="费用基线"
        onCancel={() => setBaselineOpen(false)}
        onOk={() => void handleBaseline()}
        okText="冻结基线"
        cancelText="取消"
        confirmLoading={busy}
        destroyOnHidden
      >
        <div className="policy-form">
          {baseError ? <Alert type="error" showIcon title="冻结失败" description={baseError} /> : null}
          <Alert
            type="info"
            showIcon
            title="基线一旦冻结不可静默覆盖"
            description="冻结业务量、币种、会计期与业务快照；同一期间、可比组、币种与快照下同值重试返回原基线，异值修改被拒绝。"
          />
          <div className="policy-form-grid">
            <label htmlFor="base-cohort">可比组</label>
            <Input
              id="base-cohort"
              aria-label="基线可比组"
              value={baseCohort}
              onChange={(event) => setBaseCohort(event.target.value)}
              placeholder="如 异常分析"
            />
            <label htmlFor="base-period">会计期</label>
            <Input
              id="base-period"
              type="date"
              aria-label="基线会计期"
              value={basePeriod}
              onChange={(event) => setBasePeriod(event.target.value)}
            />
            <label htmlFor="base-volume">业务量</label>
            <Input
              id="base-volume"
              aria-label="基线业务量"
              value={baseVolume}
              onChange={(event) => setBaseVolume(event.target.value)}
              placeholder="如 100"
            />
            <label htmlFor="base-rate">费率</label>
            <Input
              id="base-rate"
              aria-label="基线费率"
              value={baseRate}
              onChange={(event) => setBaseRate(event.target.value)}
              placeholder="如 50"
            />
            <label htmlFor="base-currency">币种</label>
            <Select
              id="base-currency"
              aria-label="基线币种"
              value={baseCurrency}
              onChange={(value) => setBaseCurrency(value)}
              options={["CNY", "USD", "EUR"].map((code) => ({ value: code, label: code }))}
            />
          </div>
        </div>
      </Modal>

      <Modal
        open={allocateOpen}
        title="复核分摊"
        onCancel={() => setAllocateOpen(false)}
        onOk={() => void handleAllocate()}
        okText="确认分摊"
        cancelText="取消"
        confirmLoading={busy}
        width={620}
        destroyOnHidden
      >
        <div className="policy-form">
          {allocError ? <Alert type="error" showIcon title="分摊失败" description={allocError} /> : null}
          <Alert
            type="warning"
            showIcon
            title="独立复核与凭证上限"
            description="复核人不能是收益登记人；分摊金额累计不得超过凭证可分摊净额；仅直接节省价值事件可分摊，负差额仍如实保留。"
          />
          <div className="policy-form-grid">
            <label htmlFor="alloc-voucher">凭证行</label>
            <Select
              id="alloc-voucher"
              aria-label="分摊凭证"
              value={allocVoucher}
              onChange={(value) => {
                setAllocVoucher(value);
                const picked = vouchers.find((voucher) => voucher.id === value);
                if (picked) setAllocCurrency(picked.currency ?? "CNY");
              }}
              placeholder="选择凭证行"
              options={vouchers.map((voucher) => ({
                value: voucher.id,
                label: `${voucher.ref_no}#${voucher.seq} ${voucher.item} · 余额 ${voucher.balance} ${voucher.currency}`,
                disabled: Number(voucher.balance) <= 0,
              }))}
            />
            <label htmlFor="alloc-value">价值事件</label>
            <Select
              id="alloc-value"
              aria-label="价值事件"
              value={allocValue}
              onChange={(value) => setAllocValue(value)}
              placeholder="选择直接节省价值事件"
              options={valueEvents.map((event) => ({
                value: event.id,
                label: `${event.conclusion} · 净额 ${event.net} ${event.currency}`,
              }))}
            />
            <label htmlFor="alloc-amount">分摊金额</label>
            <Input
              id="alloc-amount"
              aria-label="分摊金额"
              value={allocAmount}
              onChange={(event) => setAllocAmount(event.target.value)}
              placeholder="不超过凭证可分摊净额"
            />
            <label htmlFor="alloc-currency">币种</label>
            <Select
              id="alloc-currency"
              aria-label="分摊币种"
              value={allocCurrency}
              onChange={(value) => setAllocCurrency(value)}
              options={["CNY", "USD", "EUR"].map((code) => ({ value: code, label: code }))}
            />
          </div>
        </div>
      </Modal>

      <Modal
        open={reverseOpen}
        title="全额冲销分摊"
        onCancel={() => setReverseOpen(false)}
        onOk={() => void handleReverse()}
        okText="确认冲销"
        okButtonProps={{ danger: true }}
        cancelText="取消"
        confirmLoading={busy}
        destroyOnHidden
      >
        <div className="policy-form">
          {reverseError ? <Alert type="error" showIcon title="冲销失败" description={reverseError} /> : null}
          <Alert
            type="warning"
            showIcon
            title="冲销影响"
            description="冲销将生成关联原分摊的逆向记录并恢复凭证余额；原分摊、原凭证与原复核人保留，不可再次冲销。"
          />
          <div className="policy-form-grid">
            <label htmlFor="reverse-reason">冲销原因</label>
            <Input.TextArea
              id="reverse-reason"
              aria-label="冲销原因"
              rows={3}
              value={reverseReason}
              onChange={(event) => setReverseReason(event.target.value)}
              placeholder="请填写更正原因与新凭证计划"
            />
          </div>
        </div>
      </Modal>
    </>
  );
}
