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

type PoPage = components["schemas"]["PurchaseLinesRowPage"];
type PoRow = components["schemas"]["PurchaseLinesRow"];
type LotplanBrief = components["schemas"]["PurchaseLotplanBrief"];
type ReplyBrief = components["schemas"]["PurchaseReplyBrief"];
type TaskBrief = components["schemas"]["PurchaseTaskBrief"];

interface QFail {
  ok: false;
  status: number;
  problem?: Problem;
}
interface QOk {
  ok: true;
  page: PoPage;
  status: number;
}

const STATE_LABELS: Record<string, { label: string; color: string }> = {
  open: { label: "未交", color: "blue" },
  partial: { label: "部分到货", color: "orange" },
  closed: { label: "已收齐", color: "success" },
  cancelled: { label: "已撤销", color: "default" },
};

const REPLY_STATE_LABELS: Record<string, { label: string; color: string }> = {
  pending_verification: { label: "待交期核验", color: "orange" },
  verified: { label: "核验通过", color: "success" },
  historic: { label: "历史修订", color: "default" },
};

export function PurchaseLinesPage() {
  const api = useApi();
  const session = useSession();
  const queryClient = useQueryClient();
  const [messageApi, contextHolder] = message.useMessage();
  const canExpedite = hasPermission(session.permissions, "purchase-lines.expedite");
  const canReply = hasPermission(session.permissions, "purchase-lines.reply");

  const [draftDoc, setDraftDoc] = useState("");
  const [appliedDoc, setAppliedDoc] = useState("");
  const [selectedRow, setSelectedRow] = useState<PoRow | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [busy, setBusy] = useState(false);

  const [expOpen, setExpOpen] = useState(false);
  const [expChannel, setExpChannel] = useState("enterprise");
  const [expMessage, setExpMessage] = useState("请确认交期并回复");
  const [expError, setExpError] = useState<string | null>(null);

  const [replyOpen, setReplyOpen] = useState(false);
  const [rLotplan, setRLotplan] = useState<string | undefined>(undefined);
  const [rRev, setRRev] = useState("1");
  const [rQty, setRQty] = useState("");
  const [rDue, setRDue] = useState("2026-12-22T10:00:00+00:00");
  const [rEvidence, setREvidence] = useState<string | undefined>(undefined);
  const [replyError, setReplyError] = useState<string | null>(null);

  const query = useQuery({
    queryKey: listQueryKey({
      resource: "purchase-lines",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: { docNo: appliedDoc },
      cursor: null,
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && session.status === "authenticated"),
    queryFn: async (): Promise<QOk | QFail> => {
      const result = await api.get("/purchase-lines", {
        query: { doc_no: appliedDoc || undefined, limit: 100 },
      });
      if (result.error || !result.data) return { ok: false, status: result.status, problem: result.error };
      return { ok: true, page: result.data, status: result.status };
    },
  });

  const pageData = query.data?.ok ? query.data.page : null;
  const rows = useMemo(() => pageData?.items ?? [], [pageData]);
  const summary = pageData?.summary ?? null;
  const lotplans = useMemo(() => pageData?.lotplans ?? [], [pageData]);
  const replies = useMemo(() => pageData?.replies ?? [], [pageData]);
  const tasks = useMemo(() => pageData?.tasks ?? [], [pageData]);
  const files = useMemo(() => pageData?.files ?? [], [pageData]);
  const rowLotplans = useMemo(
    () => (selectedRow ? lotplans.filter((item) => item.po_id === selectedRow.id) : []),
    [lotplans, selectedRow],
  );
  const rowReplies = useMemo(
    () => (selectedRow ? replies.filter((item) => item.po_id === selectedRow.id) : []),
    [replies, selectedRow],
  );
  const rowTasks = useMemo(
    () => (selectedRow ? tasks.filter((item) => item.po_id === selectedRow.id) : []),
    [tasks, selectedRow],
  );

  const waitJob = async (jobId: string) => {
    const job = await api.get("/jobs/{job_id}", { path: { job_id: jobId } });
    const data = job.data as unknown as { state?: string; result_ids?: string[]; error?: { message?: string } } | undefined;
    if (!data) return { ok: false as const, message: job.error?.message ?? "任务状态查询失败" };
    if (data.state === "failed") return { ok: false as const, message: data.error?.message ?? "任务失败" };
    return { ok: true as const, resultIds: data.result_ids ?? [] };
  };

  const refresh = async (focusId?: string) => {
    await queryClient.invalidateQueries({ queryKey: ["list", "purchase-lines"] });
    const result = await query.refetch();
    if (focusId && result.data?.ok) {
      const updated = result.data.page.items.find((item) => item.id === focusId);
      if (updated) setSelectedRow(updated);
      else setDrawerOpen(false);
    }
  };

  const openExpedite = () => {
    setExpChannel("enterprise");
    setExpMessage("请确认交期并回复");
    setExpError(null);
    setExpOpen(true);
  };

  const submitExpedite = async () => {
    if (!selectedRow) return;
    if (!expChannel.trim() || !expMessage.trim()) {
      setExpError("请填写渠道与催交消息");
      return;
    }
    setBusy(true);
    setExpError(null);
    try {
      const result = await api.post("/purchase-lines/expedite", {
        body: {
          id: selectedRow.id,
          expected_version: selectedRow.row_ver,
          channel: expChannel.trim(),
          message: expMessage.trim(),
        },
        idempotencyKey: createIntentKey(),
      });
      if (result.error || !result.data) {
        setExpError(result.error?.message ?? `催交失败（${result.status}）`);
        return;
      }
      const job = await waitJob(result.data.job_id);
      if (!job.ok) {
        setExpError(job.message);
        return;
      }
      setExpOpen(false);
      await refresh(selectedRow.id);
      messageApi.success("催交任务已提交（重复催交将复用未结束任务）");
    } catch (error) {
      setExpError(error instanceof Error ? error.message : "催交失败，请稍后重试");
    } finally {
      setBusy(false);
    }
  };

  const openReply = () => {
    if (!selectedRow) return;
    setRLotplan(rowLotplans[0]?.id);
    setRRev(String((selectedRow.latest_rev ?? 0) + 1));
    setRQty(selectedRow.open_qty ?? "0");
    setRDue("2026-12-22T10:00:00+00:00");
    setREvidence(undefined);
    setReplyError(null);
    setReplyOpen(true);
  };

  const submitReply = async () => {
    if (!selectedRow) return;
    if (!rLotplan || !rRev.trim() || !rQty.trim() || !rDue.trim()) {
      setReplyError("请选择交付分段并填写修订号、数量与承诺交期");
      return;
    }
    if (!rEvidence) {
      setReplyError("请选择回复证据文件");
      return;
    }
    setBusy(true);
    setReplyError(null);
    try {
      const result = await api.post("/purchase-lines/reply", {
        body: {
          lotplan_id: rLotplan,
          rev: Number(rRev),
          qty: rQty.trim(),
          due_at: rDue.trim(),
          evidence_id: rEvidence,
        },
        idempotencyKey: createIntentKey(),
      });
      if (result.error || !result.data) {
        setReplyError(result.error?.message ?? `登记失败（${result.status}）`);
        return;
      }
      const state = result.data.state;
      setReplyOpen(false);
      await refresh(selectedRow.id);
      messageApi.success(
        state === "historic"
          ? "供应商回复已登记：旧修订只补历史，不覆盖最新承诺"
          : "供应商回复已登记并保存证据，已发起交期核验任务",
      );
    } catch (error) {
      setReplyError(error instanceof Error ? error.message : "登记失败，请稍后重试");
    } finally {
      setBusy(false);
    }
  };

  const lineColumns: ColumnsType<PoRow> = useMemo(
    () => [
      {
        title: "采购单 / 行",
        key: "doc",
        width: 190,
        render: (_: unknown, row) => (
          <div>
            <div>
              {row.doc_no} #{row.seq}
            </div>
            <div className="indicator-hint">{row.org_id?.slice(0, 8)}</div>
          </div>
        ),
      },
      {
        title: "供应商 / 物料",
        key: "party",
        width: 190,
        render: (_: unknown, row) => (
          <div>
            <div>{row.supplier_name ?? "—"}</div>
            <div className="indicator-hint">{row.material_code ?? "—"}</div>
          </div>
        ),
      },
      {
        title: "数量（采购 / 已收 / 取消 / 未交）",
        key: "qty",
        width: 220,
        render: (_: unknown, row) =>
          `${row.qty} / ${row.received_qty ?? "0"} / ${row.cancelled_qty ?? "0"} / ${row.open_qty} ${row.uom}`,
      },
      {
        title: "承诺交期",
        key: "due",
        width: 170,
        render: (_: unknown, row) => <DateTimeText value={row.due_at} />,
      },
      {
        title: "状态 / 承诺核验",
        key: "state",
        width: 150,
        render: (_: unknown, row) => {
          const info = STATE_LABELS[row.state ?? ""] ?? { label: row.state, color: "default" };
          return (
            <div>
              <Tag color={info.color}>{info.label}</Tag>
              {row.pending_verification ? <Tag color="orange">待交期核验</Tag> : null}
              {row.expedite_task_id ? <Tag color="blue">催交中</Tag> : null}
            </div>
          );
        },
      },
    ],
    [],
  );

  const replyColumns: ColumnsType<ReplyBrief> = useMemo(
    () => [
      { title: "修订", key: "rev", width: 80, render: (_: unknown, row) => `v${row.rev}` },
      { title: "数量", dataIndex: "qty", key: "qty", width: 90 },
      {
        title: "承诺交期",
        key: "due",
        width: 180,
        render: (_: unknown, row) => <DateTimeText value={row.due_at} />,
      },
      {
        title: "状态",
        key: "state",
        width: 130,
        render: (_: unknown, row) => {
          const info = REPLY_STATE_LABELS[row.state] ?? { label: row.state, color: "default" };
          return <Tag color={info.color}>{info.label}</Tag>;
        },
      },
      {
        title: "证据 / 接收时间",
        key: "evidence",
        render: (_: unknown, row) => (
          <div>
            <div>{row.evidence_id ? row.evidence_id.slice(-8) : "—"}</div>
            <div className="indicator-hint">
              <DateTimeText value={row.received_at} />
            </div>
          </div>
        ),
      },
    ],
    [],
  );

  const taskColumns: ColumnsType<TaskBrief> = useMemo(
    () => [
      {
        title: "任务",
        key: "task",
        width: 190,
        render: (_: unknown, row) => (
          <div>
            <div>{row.kind === "expedite" ? "催交任务" : "交期核验任务"}</div>
            <div className="indicator-hint">#{row.id.slice(0, 8)}</div>
          </div>
        ),
      },
      { title: "状态", dataIndex: "state", key: "state", width: 90 },
      {
        title: "回复时限",
        key: "due",
        width: 170,
        render: (_: unknown, row) => <DateTimeText value={row.due_at} />,
      },
      { title: "说明", dataIndex: "reason", key: "reason" },
    ],
    [],
  );

  const lotplanColumns: ColumnsType<LotplanBrief> = useMemo(
    () => [
      {
        title: "采购单 / 分段",
        key: "lp",
        width: 190,
        render: (_: unknown, row) => `${row.doc_no} #${row.po_seq} · 分段 ${row.seq}`,
      },
      { title: "计划量", dataIndex: "qty", key: "qty", width: 90 },
      {
        title: "最新承诺修订",
        key: "promise",
        width: 260,
        render: (_: unknown, row) =>
          row.latest_rev
            ? `v${row.latest_rev} · 数量 ${row.latest_qty} · ${row.latest_verified ? "已核验" : "待核验"}（共 ${row.revision_count} 版）`
            : "暂无回复",
      },
    ],
    [],
  );

  const fileOptions = files.map((file) => ({
    value: file.id,
    label: `${file.classification} · ${file.id.slice(-8)} · ${file.digest.slice(0, 8)}`,
  }));

  return (
    <>
      {contextHolder}
      <PageHeader
        objectName="采购订单"
        objectCode="PURCHASE-LINES"
        title="采购订单"
        subtitle="按采购行跟踪未交量（扣除已收与有效取消）、催交任务与供应商回复修订；重复催交复用未结束任务；已撤销行不再发催交并保留历史回复；录入回复保存证据并发起交期核验，旧修订只补历史不覆盖最新承诺。"
        dataTime={pageData?.as_of ? new Date(pageData.as_of).toLocaleString("zh-CN") : "待核验"}
        scope={session.orgId ? orgLabel(session.orgId) : "当前授权组织"}
        snapshot={pageData?.snapshot_id ? `${pageData.snapshot_id.slice(0, 8)}…` : "实时采购数据"}
      />

      <FilterBar
        ariaLabel="采购订单筛选"
        onSubmit={() => setAppliedDoc(draftDoc.trim())}
        onReset={() => {
          setDraftDoc("");
          setAppliedDoc("");
        }}
      >
        <FilterField label="采购单号" htmlFor="po-doc-filter">
          <Input
            id="po-doc-filter"
            aria-label="采购单号"
            value={draftDoc}
            onChange={(event) => setDraftDoc(event.target.value)}
            placeholder="按采购单号筛选"
            style={{ minWidth: 220 }}
          />
        </FilterField>
      </FilterBar>

      {query.isLoading ? <LoadingState label="正在加载采购订单" /> : null}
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
          <div className="ns-grid" aria-label="采购订单汇总">
            <MetricCard title="采购行 / 有效行">
              <span className="ns-metric-value">
                {summary.total_lines} / {summary.open_lines}
              </span>
            </MetricCard>
            <MetricCard title="未交总量">
              <span className="ns-metric-value">{summary.total_open_qty}</span>
            </MetricCard>
            <MetricCard title="已撤销行">
              <span className="ns-metric-value">{summary.cancelled_lines}</span>
            </MetricCard>
            <MetricCard title="待交期核验 / 进行中催交">
              <span className="ns-metric-value">
                {summary.pending_verification} / {summary.open_expedite_tasks}
              </span>
            </MetricCard>
          </div>

          <Alert type="info" showIcon className="indicator-na-alert" title="采购承诺与催交口径" description={summary.note} />

          <section aria-label="采购订单列表">
            <h2 style={{ fontSize: 16 }}>采购订单行（点击查看催交任务与供应商回复历史）</h2>
            {rows.length === 0 ? (
              <EmptyState title="当前筛选下无采购行" description="调整采购单号后重试。" />
            ) : (
              <DataTable<PoRow>
                ariaLabel="采购订单列表"
                columns={lineColumns}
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
                rowAriaLabel={(row) => `查看采购行 ${row.doc_no} #${row.seq}`}
                mobileFields={[
                  { key: "doc", label: "采购单", render: (row) => `${row.doc_no} #${row.seq}` },
                  { key: "qty", label: "未交数量", render: (row) => `${row.open_qty} ${row.uom}` },
                  { key: "state", label: "状态", render: (row) => STATE_LABELS[row.state ?? ""]?.label ?? row.state },
                ]}
              />
            )}
          </section>

          <section className="ns-card order-group-card" aria-label="交付分段与承诺">
            <h2>交付分段与最新承诺</h2>
            <Table<LotplanBrief>
              rowKey="id"
              size="small"
              pagination={false}
              scroll={{ x: 700 }}
              columns={lotplanColumns}
              dataSource={lotplans}
              aria-label="交付分段承诺表"
              locale={{ emptyText: "暂无交付分段" }}
            />
          </section>
        </>
      ) : null}

      <DetailDrawer
        open={drawerOpen}
        onClose={() => setDrawerOpen(false)}
        width={760}
        title={selectedRow ? `采购行 ${selectedRow.doc_no} #${selectedRow.seq}` : "采购行详情"}
        ariaLabel="采购行详情"
      >
        {selectedRow ? (
          <div className="ns-detail-stack">
            <Alert
              type={selectedRow.state === "cancelled" ? "warning" : "info"}
              showIcon
              title={
                selectedRow.state === "cancelled"
                  ? "已撤销：不再发催交，历史回复保留"
                  : `当前状态：${STATE_LABELS[selectedRow.state ?? ""]?.label ?? selectedRow.state}`
              }
              description={
                selectedRow.state === "cancelled"
                  ? "该采购行有效量已为 0，系统不提供催交操作，仅保留历史回复与证据。"
                  : "重复点击催交将复用未结束任务；回复修订保存证据并发起交期核验。"
              }
            />
            <Descriptions column={1} bordered size="small">
              <Descriptions.Item label="供应商 / 物料">
                {selectedRow.supplier_name} · {selectedRow.material_code}（{selectedRow.uom}）
              </Descriptions.Item>
              <Descriptions.Item label="数量（采购/已收/取消/未交）">
                {selectedRow.qty} / {selectedRow.received_qty ?? "0"} / {selectedRow.cancelled_qty ?? "0"} /{" "}
                {selectedRow.open_qty}
              </Descriptions.Item>
              <Descriptions.Item label="采购计划交期">
                <DateTimeText value={selectedRow.due_at} />
              </Descriptions.Item>
              <Descriptions.Item label="最新承诺修订">
                v{selectedRow.latest_rev ?? 0} · 数量 {selectedRow.latest_promise_qty ?? "—"} ·{" "}
                {selectedRow.latest_promised_at ? <DateTimeText value={selectedRow.latest_promised_at} /> : "暂无回复"}
              </Descriptions.Item>
              <Descriptions.Item label="内容摘要">
                <code className="ns-digest">{selectedRow.digest}</code>
              </Descriptions.Item>
            </Descriptions>
            <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
              {canExpedite && selectedRow.state !== "cancelled" && Number(selectedRow.open_qty) > 0 ? (
                <Button type="primary" onClick={openExpedite}>
                  催交
                </Button>
              ) : null}
              {canReply && selectedRow.state !== "cancelled" ? (
                <Button onClick={openReply}>登记回复</Button>
              ) : null}
            </div>
            <section aria-label="承诺回复历史">
              <h3>供应商回复与承诺修订历史（{rowReplies.length}）</h3>
              <Table<ReplyBrief>
                rowKey="id"
                size="small"
                pagination={false}
                scroll={{ x: 680 }}
                columns={replyColumns}
                dataSource={rowReplies}
                aria-label="承诺回复历史表"
                locale={{ emptyText: "暂无供应商回复" }}
              />
            </section>
            <section aria-label="催交与核验任务">
              <h3>催交与交期核验任务（{rowTasks.length}）</h3>
              <Table<TaskBrief>
                rowKey="id"
                size="small"
                pagination={false}
                scroll={{ x: 680 }}
                columns={taskColumns}
                dataSource={rowTasks}
                aria-label="催交任务表"
                locale={{ emptyText: "暂无催交或核验任务" }}
              />
            </section>
          </div>
        ) : null}
      </DetailDrawer>

      <Modal
        open={expOpen}
        title="催交"
        onCancel={() => setExpOpen(false)}
        onOk={() => void submitExpedite()}
        okText="提交催交"
        cancelText="取消"
        confirmLoading={busy}
        destroyOnHidden
      >
        <div className="policy-form">
          {expError ? <Alert type="error" showIcon title="催交失败" description={expError} /> : null}
          <Alert
            type="info"
            showIcon
            title="催交任务与通知"
            description="重复点击催交会复用该采购行未结束的催交任务，不重复创建任务与通知；已撤销行不提供催交。"
          />
          <div className="policy-form-grid">
            <label htmlFor="po-expedite-channel">渠道</label>
            <Input id="po-expedite-channel" aria-label="渠道" value={expChannel} onChange={(e) => setExpChannel(e.target.value)} />
            <label htmlFor="po-expedite-message">催交消息</label>
            <Input.TextArea
              id="po-expedite-message"
              aria-label="催交消息"
              rows={3}
              value={expMessage}
              onChange={(e) => setExpMessage(e.target.value)}
            />
          </div>
        </div>
      </Modal>

      <Modal
        open={replyOpen}
        title="登记回复"
        onCancel={() => setReplyOpen(false)}
        onOk={() => void submitReply()}
        okText="提交回复"
        cancelText="取消"
        confirmLoading={busy}
        destroyOnHidden
      >
        <div className="policy-form">
          {replyError ? <Alert type="error" showIcon title="登记失败" description={replyError} /> : null}
          <Alert
            type="info"
            showIcon
            title="供应商回复与交期核验"
            description="回复保存修订与证据；最新修订发起交期核验任务，旧修订只补历史且不覆盖最新承诺。"
          />
          <div className="policy-form-grid">
            <label htmlFor="po-reply-lotplan">交付分段</label>
            <Select
              id="po-reply-lotplan"
              aria-label="交付分段"
              value={rLotplan}
              onChange={(value) => setRLotplan(value)}
              options={rowLotplans.map((item) => ({
                value: item.id,
                label: `分段 #${item.seq} · 计划量 ${item.qty} · 最新 v${item.latest_rev ?? 0}`,
              }))}
            />
            <label htmlFor="po-reply-rev">修订号</label>
            <Input id="po-reply-rev" aria-label="修订号" value={rRev} onChange={(e) => setRRev(e.target.value)} />
            <label htmlFor="po-reply-qty">确认数量</label>
            <Input id="po-reply-qty" aria-label="确认数量" value={rQty} onChange={(e) => setRQty(e.target.value)} />
            <label htmlFor="po-reply-due">承诺交期（含时区）</label>
            <Input id="po-reply-due" aria-label="承诺交期" value={rDue} onChange={(e) => setRDue(e.target.value)} />
            <label htmlFor="po-reply-evidence">回复证据文件</label>
            <Select
              id="po-reply-evidence"
              aria-label="回复证据文件"
              showSearch
              optionFilterProp="label"
              value={rEvidence}
              onChange={(value) => setREvidence(value)}
              placeholder="选择证据文件"
              options={fileOptions}
            />
          </div>
        </div>
      </Modal>
    </>
  );
}
