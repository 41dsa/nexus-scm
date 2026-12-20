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
import { FilterBar, FilterField } from "../shared/FilterBar";
import { DataTable } from "../shared/DataTable";
import { DetailDrawer } from "../shared/DetailDrawer";
import { DateTimeText, MetricCard } from "../shared/Metric";
import { EmptyState, ErrorState, LoadingState } from "../shared/States";

type TransferPage = components["schemas"]["TransfersRowPage"];
type TransferRow = components["schemas"]["TransfersRow"];
type TransferEvent = components["schemas"]["TransferEventBrief"];

interface QFail {
  ok: false;
  status: number;
  problem?: Problem;
}
interface QOk {
  ok: true;
  page: TransferPage;
  status: number;
}

const STATE_LABELS: Record<string, { label: string; color: string }> = {
  draft: { label: "草稿/待占用", color: "default" },
  reserved: { label: "已占用", color: "blue" },
  in_transit: { label: "在途", color: "orange" },
  partially_received: { label: "部分签收", color: "gold" },
  completed: { label: "放行完成", color: "success" },
  cancelled: { label: "已取消", color: "default" },
};

type ActionKind = "reserve" | "dispatch" | "release" | "cancel" | "loss";
const ACTION_LABELS: Record<ActionKind, string> = {
  reserve: "申请占用",
  dispatch: "请求出库",
  release: "申请放行",
  cancel: "取消未发",
  loss: "差异报损",
};

export function TransfersPage() {
  const api = useApi();
  const session = useSession();
  const queryClient = useQueryClient();
  const [messageApi, contextHolder] = message.useMessage();
  const canPropose = hasPermission(session.permissions, "transfers.propose");
  const perms = {
    reserve: hasPermission(session.permissions, "transfers.reserve"),
    dispatch: hasPermission(session.permissions, "transfers.dispatch"),
    release: hasPermission(session.permissions, "transfers.release"),
    cancel: hasPermission(session.permissions, "transfers.cancel"),
    loss: hasPermission(session.permissions, "transfers.loss"),
  };

  const [draftRef, setDraftRef] = useState("");
  const [draftState, setDraftState] = useState<string | undefined>(undefined);
  const [applied, setApplied] = useState<{ refNo: string; state?: string }>({ refNo: "" });
  const [selectedRow, setSelectedRow] = useState<TransferRow | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [busy, setBusy] = useState(false);

  const [proposeOpen, setProposeOpen] = useState(false);
  const [pSnapshot, setPSnapshot] = useState<string | undefined>(undefined);
  const [pOrigin, setPOrigin] = useState<string | undefined>(undefined);
  const [pTarget, setPTarget] = useState<string | undefined>(undefined);
  const [pMaterial, setPMaterial] = useState<string | undefined>(undefined);
  const [pQty, setPQty] = useState("100");
  const [proposeError, setProposeError] = useState<string | null>(null);

  const [actionOpen, setActionOpen] = useState(false);
  const [actionKind, setActionKind] = useState<ActionKind>("reserve");
  const [aApproval, setAApproval] = useState("");
  const [aStock, setAStock] = useState<string | undefined>(undefined);
  const [aQty, setAQty] = useState("");
  const [aSeq, setASeq] = useState("1");
  const [aReason, setAReason] = useState("");
  const [aReceipt, setAReceipt] = useState("");
  const [aEvidence, setAEvidence] = useState<string | undefined>(undefined);
  const [actionError, setActionError] = useState<string | null>(null);

  const query = useQuery({
    queryKey: listQueryKey({
      resource: "transfers",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: applied,
      cursor: null,
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && session.status === "authenticated"),
    queryFn: async (): Promise<QOk | QFail> => {
      const result = await api.get("/transfers", {
        query: { ref_no: applied.refNo || undefined, state: applied.state, limit: 100 },
      });
      if (result.error || !result.data) return { ok: false, status: result.status, problem: result.error };
      return { ok: true, page: result.data, status: result.status };
    },
  });

  const pageData = query.data?.ok ? query.data.page : null;
  const rows = useMemo(() => pageData?.items ?? [], [pageData]);
  const summary = pageData?.summary ?? null;
  const events = useMemo(() => pageData?.events ?? [], [pageData]);
  const stocks = useMemo(() => pageData?.stocks ?? [], [pageData]);
  const snapshots = useMemo(() => pageData?.snapshots ?? [], [pageData]);
  const files = useMemo(() => pageData?.files ?? [], [pageData]);

  const originStocks = useMemo(
    () => stocks.filter((stock) => stock.site_id === pOrigin),
    [stocks, pOrigin],
  );
  const siteOptions = useMemo(() => {
    const map = new Map<string, string>();
    for (const stock of stocks) map.set(stock.site_id, stock.site_code ?? stock.site_id);
    return [...map.entries()].map(([value, label]) => ({ value, label }));
  }, [stocks]);
  const materialOptions = useMemo(() => {
    const map = new Map<string, string>();
    for (const stock of stocks) map.set(stock.material_id, stock.material_code ?? stock.material_id);
    return [...map.entries()].map(([value, label]) => ({ value, label }));
  }, [stocks]);

  const rowEvents = useMemo(
    () => (selectedRow ? events.filter((item) => item.move_id === selectedRow.id) : []),
    [events, selectedRow],
  );

  const waitJob = async (jobId: string) => {
    const job = await api.get("/jobs/{job_id}", { path: { job_id: jobId } });
    const data = job.data as unknown as { state?: string; error?: { message?: string } } | undefined;
    if (!data) return { ok: false as const, message: job.error?.message ?? "任务状态查询失败" };
    if (data.state === "failed") return { ok: false as const, message: data.error?.message ?? "任务失败" };
    return { ok: true as const };
  };

  const refresh = async (focusId?: string) => {
    await queryClient.invalidateQueries({ queryKey: ["list", "transfers"] });
    const result = await query.refetch();
    if (focusId && result.data?.ok) {
      const updated = result.data.page.items.find((item) => item.id === focusId);
      if (updated) setSelectedRow(updated);
      else setDrawerOpen(false);
    }
  };

  const openPropose = () => {
    setPSnapshot(snapshots[0]?.id);
    setPOrigin(undefined);
    setPTarget(undefined);
    setPMaterial(undefined);
    setPQty("100");
    setProposeError(null);
    setProposeOpen(true);
  };

  const submitPropose = async () => {
    setProposeError(null);
    if (!pSnapshot || !pOrigin || !pTarget || !pMaterial || !pQty.trim()) {
      setProposeError("请选择快照、来源仓、目标仓、物料并填写数量");
      return;
    }
    setBusy(true);
    try {
      const result = await api.post("/transfers/propose", {
        body: {
          snapshot_id: pSnapshot,
          origin_id: pOrigin,
          target_id: pTarget,
          material_id: pMaterial,
          qty: pQty.trim(),
        },
        idempotencyKey: createIntentKey(),
      });
      if (result.error || !result.data) {
        setProposeError(result.error?.message ?? `校验失败（${result.status}）`);
        return;
      }
      setProposeOpen(false);
      await refresh(result.data.id);
      messageApi.success("调拨建议已校验并生成草稿与待审批实例");
    } catch (error) {
      setProposeError(error instanceof Error ? error.message : "提交失败，请稍后重试");
    } finally {
      setBusy(false);
    }
  };

  const openAction = (kind: ActionKind) => {
    if (!selectedRow) return;
    setActionKind(kind);
    setAApproval(selectedRow.approval_id ?? "");
    const firstStock = stocks.find(
      (stock) => stock.site_id === selectedRow.origin_id && stock.free !== "0",
    );
    setAStock(firstStock?.id);
    setAQty(selectedRow.qty);
    setASeq("1");
    setAReason("");
    setAReceipt("");
    setAEvidence(undefined);
    setActionError(null);
    setActionOpen(true);
  };

  const submitAction = async () => {
    if (!selectedRow) return;
    if (!aApproval.trim() || !aQty.trim()) {
      setActionError("请填写审批实例编号与数量");
      return;
    }
    const seqValue = Number(aSeq);
    if (!Number.isInteger(seqValue) || seqValue < 1) {
      setActionError("序号须为正整数");
      return;
    }
    setBusy(true);
    setActionError(null);
    try {
      const base = {
        id: selectedRow.id,
        expected_version: selectedRow.row_ver,
        approval_id: aApproval.trim(),
        qty: aQty.trim(),
        seq: seqValue,
      };
      const path = `/transfers/${actionKind}`;
      let body: Record<string, unknown> = base;
      if (actionKind === "reserve") {
        if (!aStock) {
          setActionError("请选择来源库存批次");
          return;
        }
        body = { ...base, stock_id: aStock };
      } else if (actionKind === "release") {
        if (!aReceipt.trim() || !aEvidence) {
          setActionError("请填写收货行编号并选择检验放行证据文件");
          return;
        }
        body = { ...base, receipt_id: aReceipt.trim(), evidence_id: aEvidence };
      } else if (actionKind === "cancel") {
        if (!aReason.trim()) {
          setActionError("请填写取消原因");
          return;
        }
        body = { ...base, reason: aReason.trim() };
      } else if (actionKind === "loss") {
        if (!aEvidence) {
          setActionError("请选择报损凭证文件");
          return;
        }
        body = { ...base, evidence_id: aEvidence };
      }
      const result = await api.post(path as never, {
        body: body as never,
        idempotencyKey: createIntentKey(),
      });
      if (result.error || !result.data) {
        setActionError(result.error?.message ?? `${ACTION_LABELS[actionKind]}失败（${result.status}）`);
        return;
      }
      const accepted = result.data as unknown as { job_id?: string };
      if (accepted.job_id) {
        const job = await waitJob(accepted.job_id);
        if (!job.ok) {
          setActionError(job.message);
          return;
        }
      }
      setActionOpen(false);
      await refresh(selectedRow.id);
      messageApi.success(`${ACTION_LABELS[actionKind]}已登记，库存与调拨守恒已更新`);
    } catch (error) {
      setActionError(error instanceof Error ? error.message : "操作失败，请稍后重试");
    } finally {
      setBusy(false);
    }
  };

  const columns: ColumnsType<TransferRow> = useMemo(
    () => [
      {
        title: "调拨单 / 路线",
        key: "ref",
        width: 210,
        render: (_: unknown, row) => (
          <div>
            <div>{row.ref_no}</div>
            <div className="indicator-hint">
              {row.origin_code} → {row.target_code} · {row.material_code}
            </div>
          </div>
        ),
      },
      {
        title: "数量（申请 / 出库 / 实收）",
        key: "qty",
        width: 200,
        render: (_: unknown, row) => `${row.qty} / ${row.shipped} / ${row.received}`,
      },
      {
        title: "在途 / 放行 / 损耗 / 取消",
        key: "flow",
        width: 210,
        render: (_: unknown, row) =>
          `${row.in_transit} / ${row.released} / ${row.lost} / ${row.cancelled}`,
      },
      {
        title: "状态",
        key: "state",
        width: 130,
        render: (_: unknown, row) => {
          const info = STATE_LABELS[row.state ?? ""] ?? { label: row.state, color: "default" };
          return <Tag color={info.color}>{info.label}</Tag>;
        },
      },
    ],
    [],
  );

  const eventColumns: ColumnsType<TransferEvent> = useMemo(
    () => [
      { title: "类型", dataIndex: "kind", key: "kind", width: 110 },
      { title: "数量", dataIndex: "qty", key: "qty", width: 90 },
      { title: "外部键", dataIndex: "external_key", key: "external_key", width: 240 },
      {
        title: "发生时间",
        key: "occurred",
        width: 180,
        render: (_: unknown, row) => <DateTimeText value={row.occurred_at} />,
      },
    ],
    [],
  );

  const fileOptions = files.map((file: { id: string; classification: string; digest: string }) => ({
    value: file.id,
    label: `${file.classification} · ${file.id.slice(-8)} · ${file.digest.slice(0, 8)}`,
  }));

  return (
    <>
      {contextHolder}
      <PageHeader
        objectName="库存调拨"
        objectCode="TRANSFERS"
        title="库存调拨"
        subtitle="跨仓调拨建议校验来源安全余量、批次效期与审批路由；并发占用不超过可用量；出库释放占用并转入在途；部分放行仅已签收且放行数量进入目标可用；取消未发运数量释放占用；差异报损保留异常凭证；同仓申请拒绝、重复签收只入账一次。"
        dataTime={pageData?.as_of ? new Date(pageData.as_of).toLocaleString("zh-CN") : "待核验"}
        scope={session.orgId ? orgLabel(session.orgId) : "当前授权组织"}
        snapshot="实时调拨台账"
        actions={
          canPropose ? (
            <Button type="primary" onClick={openPropose}>
              发起调拨建议
            </Button>
          ) : null
        }
      />

      <FilterBar
        ariaLabel="库存调拨筛选"
        onSubmit={() => setApplied({ refNo: draftRef.trim(), state: draftState })}
        onReset={() => {
          setDraftRef("");
          setDraftState(undefined);
          setApplied({ refNo: "" });
        }}
      >
        <FilterField label="调拨单号" htmlFor="transfer-ref-filter">
          <Input
            id="transfer-ref-filter"
            aria-label="调拨单号"
            value={draftRef}
            onChange={(event) => setDraftRef(event.target.value)}
            placeholder="按调拨单号筛选"
            style={{ minWidth: 210 }}
          />
        </FilterField>
        <FilterField label="调拨状态" htmlFor="transfer-state-filter">
          <Select
            id="transfer-state-filter"
            aria-label="调拨状态"
            allowClear
            value={draftState}
            onChange={(value) => setDraftState(value)}
            placeholder="全部状态"
            style={{ minWidth: 170 }}
            options={Object.entries(STATE_LABELS).map(([value, info]) => ({
              value,
              label: info.label,
            }))}
          />
        </FilterField>
      </FilterBar>

      {query.isLoading ? <LoadingState label="正在加载库存调拨" /> : null}
      {query.data && !query.data.ok ? (
        <ErrorState
          status={query.data.status}
          problem={query.data.problem}
          onRetry={() => void query.refetch()}
          onLogin={() => window.location.reload()}
        />
      ) : null}
      {pageData && summary ? (
        <>
          <div className="ns-grid" aria-label="库存调拨汇总">
            <MetricCard title="调拨行 / 草稿待占用">
              <span className="ns-metric-value">
                {summary.total_moves} / {summary.draft}
              </span>
            </MetricCard>
            <MetricCard title="在途 / 部分签收">
              <span className="ns-metric-value">
                {summary.in_transit} / {summary.partially_received}
              </span>
            </MetricCard>
            <MetricCard title="在途数量 / 已签收">
              <span className="ns-metric-value">
                {summary.total_in_transit} / {summary.total_received}
              </span>
            </MetricCard>
            <MetricCard title="已放行 / 报损 / 取消">
              <span className="ns-metric-value">
                {summary.total_released} / {summary.total_lost} / {summary.total_cancelled}
              </span>
            </MetricCard>
          </div>
          <Alert
            type="info"
            showIcon
            className="indicator-na-alert"
            title="调拨守恒口径"
            description={summary.note}
          />
          <section aria-label="库存调拨列表">
            <h2 style={{ fontSize: 16 }}>库存调拨行（点击查看守恒明细并执行占用/出库/放行/取消/报损）</h2>
            {rows.length === 0 ? (
              <EmptyState title="当前筛选下无调拨行" description="可发起新的跨仓调拨建议。" />
            ) : (
              <DataTable<TransferRow>
                ariaLabel="库存调拨列表"
                columns={columns}
                rows={rows}
                total={rows.length}
                page={1}
                pageSize={30}
                onPageChange={() => undefined}
                loading={query.isFetching}
                onRowActivate={(row) => {
                  setSelectedRow(row);
                  setDrawerOpen(true);
                }}
                rowAriaLabel={(row) => `查看调拨 ${row.ref_no}`}
                mobileFields={[
                  { key: "ref", label: "调拨单", render: (row) => `${row.ref_no} · ${row.origin_code} → ${row.target_code}` },
                  { key: "qty", label: "申请 / 出库 / 实收", render: (row) => `${row.qty} / ${row.shipped} / ${row.received}` },
                  { key: "state", label: "状态", render: (row) => STATE_LABELS[row.state ?? ""]?.label ?? row.state },
                ]}
              />
            )}
          </section>
          <section className="ns-card order-group-card" aria-label="调拨事件流水">
            <h2>调拨事件流水（仓储确认与库存动作）</h2>
            <Table<TransferEvent>
              rowKey="id"
              size="small"
              pagination={false}
              scroll={{ x: 680 }}
              columns={eventColumns}
              dataSource={events}
              aria-label="调拨事件流水表"
              locale={{ emptyText: "暂无调拨事件" }}
            />
          </section>
        </>
      ) : null}

      <DetailDrawer
        open={drawerOpen}
        onClose={() => setDrawerOpen(false)}
        width={760}
        title={selectedRow ? `调拨 ${selectedRow.ref_no}` : "调拨详情"}
        ariaLabel="调拨详情"
      >
        {selectedRow ? (
          <div className="ns-detail-stack">
            <Alert
              type="info"
              showIcon
              title="调拨守恒：出库量 = 目标实收 + 未签收在途 + 已确认损耗 + 直接退回来源"
              description={selectedRow.last_note}
            />
            <Descriptions column={1} bordered size="small">
              <Descriptions.Item label="路线 / 物料">
                {selectedRow.origin_code} → {selectedRow.target_code} · {selectedRow.material_code}
              </Descriptions.Item>
              <Descriptions.Item label="数量（申请/出库/实收/放行）">
                {selectedRow.qty} / {selectedRow.shipped} / {selectedRow.received} / {selectedRow.released}
              </Descriptions.Item>
              <Descriptions.Item label="在途 / 损耗 / 退回 / 取消">
                {selectedRow.in_transit} / {selectedRow.lost} / {selectedRow.returned} / {selectedRow.cancelled}
              </Descriptions.Item>
              <Descriptions.Item label="状态 / 审批实例">
                {STATE_LABELS[selectedRow.state ?? ""]?.label ?? selectedRow.state} ·{" "}
                {selectedRow.approval_id ?? "—"}
              </Descriptions.Item>
              <Descriptions.Item label="内容摘要">
                <code className="ns-digest">{selectedRow.digest}</code>
              </Descriptions.Item>
            </Descriptions>
            <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
              {(["reserve", "dispatch", "release", "cancel", "loss"] as ActionKind[])
                .filter((kind) => perms[kind])
                .map((kind) => (
                  <Button
                    key={kind}
                    type={kind === "reserve" ? "primary" : "default"}
                    onClick={() => openAction(kind)}
                  >
                    {ACTION_LABELS[kind]}
                  </Button>
                ))}
            </div>
            <section aria-label="调拨事件">
              <h3>调拨事件（{rowEvents.length}）</h3>
              <Table<TransferEvent>
                rowKey="id"
                size="small"
                pagination={false}
                scroll={{ x: 640 }}
                columns={eventColumns}
                dataSource={rowEvents}
                aria-label="调拨事件表"
                locale={{ emptyText: "暂无调拨事件" }}
              />
            </section>
          </div>
        ) : null}
      </DetailDrawer>

      <Modal
        open={proposeOpen}
        title="发起调拨建议"
        onCancel={() => setProposeOpen(false)}
        onOk={() => void submitPropose()}
        okText="提交建议"
        cancelText="取消"
        confirmLoading={busy}
        destroyOnHidden
      >
        <div className="policy-form">
          {proposeError ? <Alert type="error" showIcon title="校验未通过" description={proposeError} /> : null}
          <Alert
            type="info"
            showIcon
            title="跨仓建议校验"
            description="同仓申请拒绝；来源可用安全余量不足、批次过效期或缺审批路由时阻断；通过后生成草稿与待审批实例。"
          />
          <div className="policy-form-grid">
            <label htmlFor="transfer-propose-snapshot">冻结快照</label>
            <Select
              id="transfer-propose-snapshot"
              aria-label="冻结快照"
              value={pSnapshot}
              onChange={(value) => setPSnapshot(value)}
              options={snapshots.map((snap) => ({
                value: snap.id,
                label: `${snap.id.slice(0, 8)} · ${new Date(snap.cutoff).toLocaleString("zh-CN")}`,
              }))}
            />
            <label htmlFor="transfer-propose-origin">来源仓</label>
            <Select
              id="transfer-propose-origin"
              aria-label="来源仓"
              value={pOrigin}
              onChange={(value) => setPOrigin(value)}
              options={siteOptions}
            />
            <label htmlFor="transfer-propose-target">目标仓</label>
            <Select
              id="transfer-propose-target"
              aria-label="目标仓"
              value={pTarget}
              onChange={(value) => setPTarget(value)}
              options={siteOptions}
            />
            <label htmlFor="transfer-propose-material">物料</label>
            <Select
              id="transfer-propose-material"
              aria-label="物料"
              value={pMaterial}
              onChange={(value) => setPMaterial(value)}
              options={materialOptions}
            />
            <label htmlFor="transfer-propose-qty">数量</label>
            <Input id="transfer-propose-qty" aria-label="调拨数量" value={pQty} onChange={(e) => setPQty(e.target.value)} />
          </div>
        </div>
      </Modal>

      <Modal
        open={actionOpen}
        title={ACTION_LABELS[actionKind]}
        onCancel={() => setActionOpen(false)}
        onOk={() => void submitAction()}
        okText={`提交${ACTION_LABELS[actionKind]}`}
        cancelText="取消"
        confirmLoading={busy}
        destroyOnHidden
      >
        <div className="policy-form">
          {actionError ? <Alert type="error" showIcon title="操作失败" description={actionError} /> : null}
          <Alert
            type="info"
            showIcon
            title="审批不代表执行，模拟动作按库存守恒记账"
            description="需提供已批准且未过期的审批实例；占用/出库/取消/报损/放行分别按 warehouse 回执动作校验，重复签收只入账一次。"
          />
          <div className="policy-form-grid">
            <label htmlFor="transfer-action-approval">审批实例</label>
            <Input id="transfer-action-approval" aria-label="审批实例" value={aApproval} onChange={(e) => setAApproval(e.target.value)} />
            {actionKind === "reserve" ? (
              <>
                <label htmlFor="transfer-action-stock">来源库存批次</label>
                <Select
                  id="transfer-action-stock"
                  aria-label="来源库存批次"
                  value={aStock}
                  onChange={(value) => setAStock(value)}
                  options={originStocks.map((stock) => ({
                    value: stock.id,
                    label: `${stock.material_code} · ${stock.lot} · 可用 ${stock.free}`,
                  }))}
                />
              </>
            ) : null}
            {actionKind === "release" ? (
              <>
                <label htmlFor="transfer-action-receipt">收货行编号</label>
                <Input id="transfer-action-receipt" aria-label="收货行编号" value={aReceipt} onChange={(e) => setAReceipt(e.target.value)} />
              </>
            ) : null}
            <label htmlFor="transfer-action-qty">数量</label>
            <Input id="transfer-action-qty" aria-label="动作数量" value={aQty} onChange={(e) => setAQty(e.target.value)} />
            <label htmlFor="transfer-action-seq">动作序号</label>
            <Input id="transfer-action-seq" aria-label="动作序号" value={aSeq} onChange={(e) => setASeq(e.target.value)} />
            {actionKind === "cancel" ? (
              <>
                <label htmlFor="transfer-action-reason">取消原因</label>
                <Input id="transfer-action-reason" aria-label="取消原因" value={aReason} onChange={(e) => setAReason(e.target.value)} />
              </>
            ) : null}
            {actionKind === "release" || actionKind === "loss" ? (
              <>
                <label htmlFor="transfer-action-evidence">检验/报损证据文件</label>
                <Select
                  id="transfer-action-evidence"
                  aria-label="证据文件"
                  showSearch
                  optionFilterProp="label"
                  value={aEvidence}
                  onChange={(value) => setAEvidence(value)}
                  options={fileOptions}
                />
              </>
            ) : null}
          </div>
        </div>
      </Modal>
    </>
  );
}
