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

type JourneyRow = components["schemas"]["JourneysRow"];
type JourneyPage = components["schemas"]["JourneysRowPage"];
type JourneyTimelineEvent = components["schemas"]["JourneyTimelineEvent"];
type JourneyEtaRevision = components["schemas"]["JourneyEtaRevision"];
type JourneyTask = components["schemas"]["JourneyTask"];
type JourneyNotice = components["schemas"]["JourneyNotice"];
type JourneyShipmentBrief = components["schemas"]["JourneyShipmentBrief"];

interface QueryFailure {
  ok: false;
  status: number;
  problem?: Problem;
}
interface QuerySuccess {
  ok: true;
  page: JourneyPage;
  status: number;
}

const ARRIVAL_LABELS: Record<string, { label: string; color: string }> = {
  in_transit: { label: "在途", color: "blue" },
  signed: { label: "已签收", color: "success" },
};

const RECONCILE_LABELS: Record<string, { label: string; color: string }> = {
  not_due: { label: "无需对账", color: "default" },
  pending: { label: "待到货对账", color: "warning" },
  completed: { label: "对账完成", color: "success" },
};

function arrivalInfo(value?: string): { label: string; color: string } {
  if (!value) return { label: "—", color: "default" };
  return ARRIVAL_LABELS[value] ?? { label: value, color: "default" };
}

function reconcileInfo(value?: string): { label: string; color: string } {
  if (!value) return { label: "—", color: "default" };
  return RECONCILE_LABELS[value] ?? { label: value, color: "default" };
}

function toIso(value: string): string | undefined {
  if (!value) return undefined;
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? undefined : parsed.toISOString();
}

export function JourneysPage() {
  const api = useApi();
  const session = useSession();
  const [messageApi, contextHolder] = message.useMessage();
  const canContact = hasPermission(session.permissions, "journeys.contact");

  const [draftShipment, setDraftShipment] = useState<string | undefined>(undefined);
  const [draftFrom, setDraftFrom] = useState("");
  const [draftTo, setDraftTo] = useState("");
  const [applied, setApplied] = useState<{
    shipmentId?: string;
    fromAt?: string;
    toAt?: string;
  }>({});
  const [cursors, setCursors] = useState<(string | undefined)[]>([undefined]);
  const [cursorIndex, setCursorIndex] = useState(0);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [busy, setBusy] = useState(false);

  const [contactOpen, setContactOpen] = useState(false);
  const [contactChannel, setContactChannel] = useState("phone");
  const [contactMessage, setContactMessage] = useState("");
  const [contactError, setContactError] = useState<string | null>(null);

  const currentCursor = cursors[cursorIndex];
  const query = useQuery({
    queryKey: listQueryKey({
      resource: "journeys",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: applied,
      cursor: currentCursor ?? null,
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && session.status === "authenticated"),
    queryFn: async (): Promise<QuerySuccess | QueryFailure> => {
      const result = await api.get("/journeys", {
        query: {
          shipment_id: applied.shipmentId,
          from_at: applied.fromAt,
          to_at: applied.toAt,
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
  const shipments = useMemo(() => pageData?.shipments ?? [], [pageData]);
  const summary = pageData?.summary ?? null;
  const selected = useMemo(
    () => (selectedId ? rows.find((row) => row.id === selectedId) ?? null : null),
    [rows, selectedId],
  );

  const resetCursors = () => {
    setCursors([undefined]);
    setCursorIndex(0);
  };

  const openContact = () => {
    setContactChannel("phone");
    setContactMessage("");
    setContactError(null);
    setContactOpen(true);
  };

  const handleContact = async () => {
    if (!selected) return;
    if (!contactChannel) {
      setContactError("请选择联系渠道");
      return;
    }
    if (!contactMessage.trim()) {
      setContactError("请填写核验内容（将写入带运单号的核验任务）");
      return;
    }
    setBusy(true);
    setContactError(null);
    try {
      const result = await api.post("/journeys/contact", {
        body: {
          id: selected.id,
          expected_version: selected.row_ver,
          channel: contactChannel,
          message: contactMessage.trim(),
        } as components["schemas"]["JourneysContactInput"],
        idempotencyKey: createIntentKey(),
      });
      if (result.error || !result.data) {
        setContactError(result.error?.message ?? `联系承运人失败（${result.status}）`);
        return;
      }
      const job = await api.get("/jobs/{job_id}", { path: { job_id: result.data.job_id } });
      if (!job.data) {
        setContactError(job.error?.message ?? `任务状态查询失败（${job.status}）`);
        return;
      }
      const jobState = (job.data as unknown as { state: string }).state;
      if (jobState === "failed") {
        setContactError("核验任务创建失败，请稍后重试");
        return;
      }
      setContactOpen(false);
      await query.refetch();
      messageApi.success("已创建带运单号的承运人核验任务并登记通知（未自动发送外部指令）");
    } catch (error) {
      setContactError(error instanceof Error ? error.message : "联系承运人失败，请稍后重试");
    } finally {
      setBusy(false);
    }
  };

  const columns: ColumnsType<JourneyRow> = useMemo(
    () => [
      {
        title: "运单 / 运段",
        key: "shipment",
        width: 165,
        render: (_: unknown, row) => (
          <div>
            <div>
              {row.shipment_ref_no}#{row.seq}
            </div>
            <div className="indicator-hint">
              {row.carrier} · {row.mode}
            </div>
          </div>
        ),
      },
      {
        title: "路线 / 最新事件",
        key: "route",
        width: 165,
        render: (_: unknown, row) => (
          <div>
            <div>
              {row.origin_code} → {row.target_code}
            </div>
            <div className="indicator-hint">
              {row.location} · {row.occurred_at ? <DateTimeText value={row.occurred_at} /> : "—"}
            </div>
          </div>
        ),
      },
      {
        title: "原计划 / 前次预测 → 当前 ETA",
        key: "eta",
        width: 190,
        render: (_: unknown, row) => (
          <div>
            <div>
              计划 <DateTimeText value={row.planned_at} />
            </div>
            <div className="indicator-hint">
              前次 {row.previous_eta ? <DateTimeText value={row.previous_eta} /> : "—"} → 当前{" "}
              {row.eta ? <DateTimeText value={row.eta} /> : "—"}
            </div>
          </div>
        ),
      },
      {
        title: "状态 / 预测",
        key: "state",
        width: 155,
        render: (_: unknown, row) => {
          const arrival = arrivalInfo(row.arrival_state);
          const reconcile = reconcileInfo(row.reconciliation_state);
          return (
            <span>
              <Tag color={arrival.color}>{arrival.label}</Tag>
              {row.prediction_frozen ? <Tag color="default">预测已冻结</Tag> : null}
              {row.reconciliation_state !== "not_due" ? (
                <Tag color={reconcile.color}>{reconcile.label}</Tag>
              ) : null}
            </span>
          );
        },
      },
      {
        title: "任务 / 通知",
        key: "tasks",
        width: 105,
        render: (_: unknown, row) =>
          `${row.contact_tasks?.length ?? 0} / ${row.notices?.length ?? 0}`,
      },
      {
        title: "时间线",
        key: "timeline",
        width: 85,
        render: (_: unknown, row) => `${row.timeline?.length ?? 0} 条`,
      },
    ],
    [],
  );

  const timelineColumns: ColumnsType<JourneyTimelineEvent> = useMemo(
    () => [
      { title: "序号", dataIndex: "seq", key: "seq", width: 64 },
      { title: "定位", dataIndex: "location", key: "location", width: 150 },
      {
        title: "发生时间",
        dataIndex: "occurred_at",
        key: "occurred_at",
        width: 170,
        render: (value: string) => <DateTimeText value={value} />,
      },
      {
        title: "接收时间",
        dataIndex: "received_at",
        key: "received_at",
        width: 170,
        render: (value: string) => <DateTimeText value={value} />,
      },
      { title: "时区", dataIndex: "zone", key: "zone", width: 110 },
    ],
    [],
  );

  const etaColumns: ColumnsType<JourneyEtaRevision> = useMemo(
    () => [
      {
        title: "修订时间",
        dataIndex: "recorded_at",
        key: "recorded_at",
        width: 170,
        render: (value: string) => <DateTimeText value={value} />,
      },
      {
        title: "前次预测",
        dataIndex: "previous_eta",
        key: "previous_eta",
        width: 170,
        render: (value?: string) => (value ? <DateTimeText value={value} /> : "—"),
      },
      {
        title: "新预测",
        dataIndex: "eta",
        key: "eta",
        width: 170,
        render: (value: string) => <DateTimeText value={value} />,
      },
      { title: "更新来源", dataIndex: "source", key: "source" },
    ],
    [],
  );

  const taskColumns: ColumnsType<JourneyTask> = useMemo(
    () => [
      {
        title: "类型",
        dataIndex: "kind",
        key: "kind",
        width: 100,
        render: (value: string) =>
          value === "reconcile" ? <Tag color="warning">到货对账</Tag> : <Tag color="blue">承运人核验</Tag>,
      },
      { title: "状态", dataIndex: "state", key: "state", width: 80 },
      {
        title: "截止",
        dataIndex: "due_at",
        key: "due_at",
        width: 165,
        render: (value: string) => <DateTimeText value={value} />,
      },
      { title: "任务说明", dataIndex: "reason", key: "reason" },
    ],
    [],
  );

  const noticeColumns: ColumnsType<JourneyNotice> = useMemo(
    () => [
      { title: "渠道", dataIndex: "channel", key: "channel", width: 90 },
      { title: "阶段", dataIndex: "stage", key: "stage", width: 160 },
      { title: "去重键", dataIndex: "dedup", key: "dedup", width: 200 },
      {
        title: "时间",
        dataIndex: "created_at",
        key: "created_at",
        width: 165,
        render: (value: string) => <DateTimeText value={value} />,
      },
    ],
    [],
  );

  return (
    <>
      {contextHolder}
      <PageHeader
        objectName="运输详情"
        objectCode="JOURNEYS"
        title="运输详情"
        subtitle="按实际发生时间重建运输时间线；保留原计划、前次预测与 ETA 更新来源；实际签收后停止预测刷新并触发到货对账；联系承运人创建带运单号的核验任务；晚到位置消息只补历史，不回退签收状态。"
        dataTime={pageData?.as_of ? new Date(pageData.as_of).toLocaleString("zh-CN") : "待核验"}
        scope={session.orgId ? orgLabel(session.orgId) : "当前授权组织"}
        snapshot={pageData?.snapshot_id ? `${pageData.snapshot_id.slice(0, 8)}…` : "未发布"}
      />

      <FilterBar
        ariaLabel="运输详情筛选"
        onSubmit={() => {
          setApplied({
            shipmentId: draftShipment,
            fromAt: toIso(draftFrom),
            toAt: toIso(draftTo),
          });
          resetCursors();
        }}
        onReset={() => {
          setDraftShipment(undefined);
          setDraftFrom("");
          setDraftTo("");
          setApplied({});
          resetCursors();
        }}
      >
        <FilterField label="运单" htmlFor="journey-shipment">
          <Select
            id="journey-shipment"
            aria-label="运单筛选"
            allowClear
            value={draftShipment}
            onChange={(value) => setDraftShipment(value)}
            placeholder="全部运单"
            style={{ minWidth: 220 }}
            options={shipments.map((shipment: JourneyShipmentBrief) => ({
              value: shipment.id,
              label: `${shipment.ref_no} · ${shipment.carrier}`,
            }))}
          />
        </FilterField>
        <FilterField label="活动窗口起" htmlFor="journey-from">
          <Input
            id="journey-from"
            type="datetime-local"
            aria-label="活动窗口起"
            value={draftFrom}
            onChange={(event) => setDraftFrom(event.target.value)}
            style={{ minWidth: 190 }}
          />
        </FilterField>
        <FilterField label="活动窗口止" htmlFor="journey-to">
          <Input
            id="journey-to"
            type="datetime-local"
            aria-label="活动窗口止"
            value={draftTo}
            onChange={(event) => setDraftTo(event.target.value)}
            style={{ minWidth: 190 }}
          />
        </FilterField>
      </FilterBar>

      {query.isLoading ? <LoadingState label="正在加载运输详情" /> : null}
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
          <div className="ns-grid" aria-label="运输详情汇总">
            <MetricCard title="运段 / 在途 / 已签收">
              <span className="ns-metric-value">
                {summary?.journey_count ?? rows.length} / {summary?.in_transit_count ?? 0} /{" "}
                {summary?.signed_count ?? 0}
              </span>
            </MetricCard>
            <MetricCard title="ETA 已修订运段">
              <span className="ns-metric-value">{summary?.eta_updated_count ?? 0}</span>
            </MetricCard>
            <MetricCard title="待到货对账">
              <span className="ns-metric-value">{summary?.reconcile_pending_count ?? 0}</span>
            </MetricCard>
            <MetricCard title="承运人核验任务">
              <span className="ns-metric-value">{summary?.contact_task_count ?? 0}</span>
            </MetricCard>
          </div>

          <Alert
            type="info"
            showIcon
            className="indicator-na-alert"
            title="运输详情口径"
            description="时间线按实际发生时间（occurred_at）排序；ETA 每次修订保留前次预测与来源；实际签收后预测冻结，晚到位置只补历史证据，不回退签收状态；联系承运人只登记核验任务与站内通知，不自动发送外部真实指令。"
          />

          {rows.length === 0 ? (
            <EmptyState
              title="当前条件下无运输旅程"
              description="可调整运单或活动窗口后重试。"
              onClear={() => {
                setDraftShipment(undefined);
                setDraftFrom("");
                setDraftTo("");
                setApplied({});
                resetCursors();
              }}
            />
          ) : (
            <DataTable<JourneyRow>
              ariaLabel="运输详情列表"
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
              rowAriaLabel={(row) => `查看运单旅程 ${row.shipment_ref_no} 第${row.seq}段`}
              mobileFields={[
                {
                  key: "shipment",
                  label: "运单 / 路线",
                  render: (row) =>
                    `${row.shipment_ref_no}#${row.seq} · ${row.origin_code}→${row.target_code}`,
                },
                {
                  key: "eta",
                  label: "当前 ETA",
                  render: (row) => (row.eta ? <DateTimeText value={row.eta} /> : "—"),
                },
                {
                  key: "state",
                  label: "状态",
                  render: (row) =>
                    `${arrivalInfo(row.arrival_state).label}${
                      row.prediction_frozen ? " / 预测已冻结" : ""
                    }`,
                },
                {
                  key: "tasks",
                  label: "任务 / 通知",
                  render: (row) =>
                    `${row.contact_tasks?.length ?? 0} / ${row.notices?.length ?? 0}`,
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
        width={820}
        title={
          selected
            ? `运单旅程 ${selected.shipment_ref_no} 第${selected.seq}段`
            : "运单旅程详情"
        }
        ariaLabel="运单旅程详情"
        footer={
          selected && canContact ? (
            <div className="policy-drawer-actions">
              <Button type="primary" onClick={openContact}>
                联系承运人
              </Button>
            </div>
          ) : null
        }
      >
        {selected ? (
          <div className="ns-detail-stack">
            {selected.arrival_state === "signed" ? (
              <Alert
                type="success"
                showIcon
                title="实际签收后已停止预测刷新并触发到货对账"
                description={`实际到达 ${selected.actual_at ? new Date(selected.actual_at).toLocaleString("zh-CN") : "—"}；预测已冻结，晚到位置消息只补时间线历史，不回退签收状态。`}
              />
            ) : null}
            {(selected.eta_history?.length ?? 0) > 0 ? (
              <Alert
                type="info"
                showIcon
                title={`ETA 已修订 ${selected.eta_history?.length ?? 0} 次：保留原计划、前次预测与更新来源`}
                description={`原计划 ${
                  selected.planned_at ? new Date(selected.planned_at).toLocaleString("zh-CN") : "—"
                }；前次预测 ${
                  selected.previous_eta
                    ? new Date(selected.previous_eta).toLocaleString("zh-CN")
                    : "—"
                }；当前预测 ${
                  selected.eta ? new Date(selected.eta).toLocaleString("zh-CN") : "—"
                }；更新来源 ${selected.eta_update_source ?? "—"}`}
              />
            ) : null}
            <Descriptions column={2} bordered size="small">
              <Descriptions.Item label="运单 / 运段">
                {selected.shipment_ref_no}#{selected.seq}
              </Descriptions.Item>
              <Descriptions.Item label="承运商 / 方式">
                {selected.carrier} · {selected.mode}
              </Descriptions.Item>
              <Descriptions.Item label="路线">
                {selected.origin_code} → {selected.target_code}
              </Descriptions.Item>
              <Descriptions.Item label="当前/最新事件">
                {selected.location} ·{" "}
                {selected.occurred_at ? <DateTimeText value={selected.occurred_at} /> : "—"}
              </Descriptions.Item>
              <Descriptions.Item label="原计划">
                <DateTimeText value={selected.planned_at} />
              </Descriptions.Item>
              <Descriptions.Item label="前次预测">
                {selected.previous_eta ? <DateTimeText value={selected.previous_eta} /> : "—"}
              </Descriptions.Item>
              <Descriptions.Item label="当前 ETA">
                {selected.eta ? <DateTimeText value={selected.eta} /> : "—"}
              </Descriptions.Item>
              <Descriptions.Item label="ETA 更新来源 / 时间">
                {selected.eta_update_source ?? "—"} ·{" "}
                {selected.eta_updated_at ? <DateTimeText value={selected.eta_updated_at} /> : "—"}
              </Descriptions.Item>
              <Descriptions.Item label="到达状态">
                {arrivalInfo(selected.arrival_state).label}
                {selected.prediction_frozen ? " · 预测已冻结" : ""}
              </Descriptions.Item>
              <Descriptions.Item label="实际到达">
                {selected.actual_at ? <DateTimeText value={selected.actual_at} /> : "未签收"}
              </Descriptions.Item>
              <Descriptions.Item label="到货对账状态">
                {reconcileInfo(selected.reconciliation_state).label}
              </Descriptions.Item>
              <Descriptions.Item label="对账触发时间">
                {selected.reconcile_requested_at ? (
                  <DateTimeText value={selected.reconcile_requested_at} />
                ) : (
                  "—"
                )}
              </Descriptions.Item>
              <Descriptions.Item label="内容摘要" span={2}>
                <code className="ns-digest">{selected.digest}</code>
              </Descriptions.Item>
            </Descriptions>

            <section className="ns-card order-group-card" aria-label="ETA 修订历史">
              <h2>ETA 修订历史（原计划、前次预测与更新来源）</h2>
              <Table<JourneyEtaRevision>
                rowKey={(row) => `${row.recorded_at}-${row.eta}`}
                size="small"
                pagination={false}
                scroll={{ x: 640 }}
                columns={etaColumns}
                dataSource={selected.eta_history ?? []}
                aria-label="ETA 修订历史表"
                locale={{ emptyText: "尚无 ETA 修订" }}
              />
            </section>

            <section className="ns-card order-group-card" aria-label="运输时间线">
              <h2>运输时间线（按实际发生时间排序）</h2>
              <Table<JourneyTimelineEvent>
                rowKey={(row) => row.id}
                size="small"
                pagination={false}
                scroll={{ x: 660 }}
                columns={timelineColumns}
                dataSource={selected.timeline ?? []}
                aria-label="运输时间线表"
                locale={{ emptyText: "暂无里程碑事件" }}
              />
            </section>

            <section className="ns-card order-group-card" aria-label="核验与对账任务">
              <h2>承运人核验 / 到货对账任务</h2>
              <Table<JourneyTask>
                rowKey={(row) => row.id}
                size="small"
                pagination={false}
                scroll={{ x: 680 }}
                columns={taskColumns}
                dataSource={selected.contact_tasks ?? []}
                aria-label="核验与对账任务表"
                locale={{ emptyText: "暂无核验或对账任务" }}
              />
            </section>

            <section className="ns-card order-group-card" aria-label="通知记录">
              <h2>通知记录（站内记录，不自动发送外部指令）</h2>
              <Table<JourneyNotice>
                rowKey={(row) => row.id}
                size="small"
                pagination={false}
                scroll={{ x: 640 }}
                columns={noticeColumns}
                dataSource={selected.notices ?? []}
                aria-label="通知记录表"
                locale={{ emptyText: "暂无通知记录" }}
              />
            </section>
          </div>
        ) : null}
      </DetailDrawer>

      <Modal
        open={contactOpen}
        title="联系承运人"
        onCancel={() => setContactOpen(false)}
        onOk={() => void handleContact()}
        okText="创建核验任务"
        cancelText="取消"
        confirmLoading={busy}
        destroyOnHidden
      >
        <div className="policy-form">
          {contactError ? (
            <Alert type="error" showIcon title="创建失败" description={contactError} />
          ) : null}
          <Alert
            type="info"
            showIcon
            title="创建带运单号的承运人核验任务"
            description="核验任务将写入风险任务并登记通知记录，包含运单号、运段与联系内容；系统仅登记任务与站内通知，不自动向外部承运人发送真实业务指令。"
          />
          <div className="policy-form-grid">
            <label htmlFor="journey-channel">联系渠道</label>
            <Select
              id="journey-channel"
              aria-label="联系渠道"
              value={contactChannel}
              onChange={(value) => setContactChannel(value)}
              options={[
                { value: "phone", label: "电话" },
                { value: "email", label: "邮件" },
                { value: "enterprise", label: "企业平台" },
                { value: "portal", label: "承运商门户" },
              ]}
            />
            <label htmlFor="journey-message">核验内容</label>
            <Input.TextArea
              id="journey-message"
              aria-label="核验内容"
              rows={3}
              value={contactMessage}
              onChange={(event) => setContactMessage(event.target.value)}
              placeholder="请填写需承运人核实的交期或位置问题"
            />
          </div>
        </div>
      </Modal>
    </>
  );
}
