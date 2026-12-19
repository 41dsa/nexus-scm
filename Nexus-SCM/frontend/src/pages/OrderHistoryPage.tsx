import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Alert, Descriptions, Select, Table, Tag } from "antd";
import type { ColumnsType } from "antd/es/table";
import { useApi, useSession } from "../auth/SessionContext";
import { orgLabel } from "../app/orgLabels";
import { listQueryKey } from "../app/queryKeys";
import type { Problem } from "../api/client";
import type { components } from "../api/contract";
import { PageHeader } from "../shared/PageHeader";
import { FilterBar, FilterField } from "../shared/FilterBar";
import { DataTable } from "../shared/DataTable";
import { DetailDrawer } from "../shared/DetailDrawer";
import { DateTimeText, MetricCard } from "../shared/Metric";
import { EmptyState, ErrorState, LoadingState } from "../shared/States";

type OrderHistoryRow = components["schemas"]["OrderHistoryRow"];
type OrderHistoryPageData = components["schemas"]["OrderHistoryRowPage"];
type PodBatch = components["schemas"]["OrderHistoryPodBatch"];
type WorkOrderDependency = components["schemas"]["OrderHistoryWorkOrder"];
type Milestone = components["schemas"]["OrderHistoryMilestone"];

interface QueryFailure {
  ok: false;
  status: number;
  problem?: Problem;
}
interface QuerySuccess {
  ok: true;
  page: OrderHistoryPageData;
  status: number;
}

const STATE_LABELS: Record<string, { label: string; color: string }> = {
  open: { label: "待交付", color: "default" },
  partial: { label: "部分签收", color: "warning" },
  completed: { label: "签收完成", color: "success" },
  cancelled: { label: "已取消", color: "default" },
};

function fulfillmentLabel(value?: string): { label: string; color: string } {
  if (!value) return { label: "—", color: "default" };
  return STATE_LABELS[value] ?? { label: value, color: "default" };
}

export function OrderHistoryPage() {
  const api = useApi();
  const session = useSession();
  const [draftOrderNo, setDraftOrderNo] = useState<string | undefined>(undefined);
  const [appliedOrderNo, setAppliedOrderNo] = useState<string | undefined>(undefined);
  const [cursors, setCursors] = useState<(string | undefined)[]>([undefined]);
  const [cursorIndex, setCursorIndex] = useState(0);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);

  const currentCursor = cursors[cursorIndex];
  const query = useQuery({
    queryKey: listQueryKey({
      resource: "order-history",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: { orderNo: appliedOrderNo ?? "" },
      cursor: currentCursor ?? null,
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && session.status === "authenticated"),
    queryFn: async (): Promise<QuerySuccess | QueryFailure> => {
      const result = await api.get("/order-history", {
        query: {
          order_no: appliedOrderNo || undefined,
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
  const orders = useMemo(() => pageData?.orders ?? [], [pageData]);
  const summary = pageData?.summary ?? null;
  const selected = useMemo(
    () => (selectedId ? rows.find((row) => row.id === selectedId) ?? null : null),
    [rows, selectedId],
  );

  const resetCursors = () => {
    setCursors([undefined]);
    setCursorIndex(0);
  };

  const columns: ColumnsType<OrderHistoryRow> = useMemo(
    () => [
      {
        title: "订单行",
        key: "order_line",
        width: 155,
        render: (_: unknown, row) => (
          <div>
            <div>
              {row.order_no}#{row.line_seq}
            </div>
            <div className="indicator-hint">{row.customer}</div>
          </div>
        ),
      },
      {
        title: "物料",
        key: "material",
        width: 100,
        render: (_: unknown, row) => (
          <div>
            <div>{row.material_code ?? "—"}</div>
            <div className="indicator-hint">
              {row.material_family ?? "—"} · {row.material_uom ?? "—"}
            </div>
          </div>
        ),
      },
      {
        title: "承诺交期",
        dataIndex: "due_at",
        key: "due_at",
        width: 140,
        render: (value: string) => <DateTimeText value={value} />,
      },
      {
        title: "交付 / 有效签收 / 未签收",
        key: "qty",
        width: 145,
        align: "right",
        render: (_: unknown, row) => (
          <div>
            <div>
              {row.qty} / {row.signed_qty} / {row.open_qty}
            </div>
            <div className="indicator-hint">原始 / 累计有效 / 余量</div>
          </div>
        ),
      },
      {
        title: "取消",
        dataIndex: "cancelled",
        key: "cancelled",
        width: 58,
        align: "right",
        render: (value?: string) => (
          <span style={{ color: value && Number(value) > 0 ? "#B42336" : undefined }}>
            {value ?? "0"}
          </span>
        ),
      },
      {
        title: "履约状态",
        key: "state",
        width: 86,
        render: (_: unknown, row) => {
          const style = fulfillmentLabel(row.fulfillment_state);
          return (
            <Tag color={style.color} aria-label={`履约状态：${style.label}`}>
              {style.label}
            </Tag>
          );
        },
      },
      {
        title: "齐套",
        key: "kit",
        width: 128,
        render: (_: unknown, row) =>
          row.kit_complete ? (
            <Tag color="success">已齐套</Tag>
          ) : Number(row.open_qty) > 0 ? (
            <Tag color="warning">未齐套（余量计风险）</Tag>
          ) : (
            <Tag>未齐套</Tag>
          ),
      },
      {
        title: "工单",
        key: "work",
        width: 58,
        render: (_: unknown, row) =>
          row.work_orders && row.work_orders.length > 0 ? `${row.work_orders.length} 个` : "—",
      },
      {
        title: "签收批次",
        key: "pods",
        width: 72,
        render: (_: unknown, row) => `${row.pod_batches?.length ?? 0} 批`,
      },
    ],
    [],
  );

  const milestoneColumns: ColumnsType<Milestone> = useMemo(
    () => [
      { title: "里程碑", dataIndex: "label", key: "label", width: 130 },
      {
        title: "时间",
        dataIndex: "at",
        key: "at",
        width: 170,
        render: (value?: string | null) => (value ? <DateTimeText value={value} /> : "—"),
      },
      {
        title: "状态",
        dataIndex: "state",
        key: "state",
        width: 80,
        render: (value: string) =>
          value === "done" ? <Tag color="success">已达成</Tag> : <Tag>待达成</Tag>,
      },
      { title: "说明", dataIndex: "detail", key: "detail" },
    ],
    [],
  );

  const workColumns: ColumnsType<WorkOrderDependency> = useMemo(
    () => [
      { title: "工单号", dataIndex: "work_no", key: "work_no", width: 120 },
      {
        title: "工单物料",
        key: "material",
        width: 150,
        render: (_: unknown, row) =>
          `${row.work_material_code ?? "—"} · ${row.work_material_family ?? "—"}（${row.work_material_uom ?? "—"}）`,
      },
      {
        title: "节点",
        key: "site",
        width: 130,
        render: (_: unknown, row) => `${row.site_code} · ${row.site_kind}`,
      },
      {
        title: "工单量 / 本行分配",
        key: "qty",
        width: 130,
        align: "right",
        render: (_: unknown, row) => `${row.work_qty} / ${row.peg_qty}`,
      },
      {
        title: "需求时间",
        dataIndex: "need_at",
        key: "need_at",
        width: 165,
        render: (value: string) => <DateTimeText value={value} />,
      },
      {
        title: "完工计划",
        dataIndex: "work_due_at",
        key: "work_due_at",
        width: 165,
        render: (value: string) => <DateTimeText value={value} />,
      },
      {
        title: "班次 / 优先级 / 冻结",
        key: "plan",
        width: 130,
        render: (_: unknown, row) => `${row.shift} / ${row.priority} / ${row.frozen ? "是" : "否"}`,
      },
    ],
    [],
  );

  const podColumns: ColumnsType<PodBatch> = useMemo(
    () => [
      { title: "批次", dataIndex: "external", key: "external", width: 150 },
      { title: "签收数量", dataIndex: "qty", key: "qty", width: 90, align: "right" },
      {
        title: "有效计入",
        dataIndex: "accepted_qty",
        key: "accepted_qty",
        width: 90,
        align: "right",
      },
      {
        title: "累计有效",
        dataIndex: "cumulative_effective",
        key: "cumulative_effective",
        width: 90,
        align: "right",
      },
      {
        title: "签收时间",
        dataIndex: "signed_at",
        key: "signed_at",
        width: 165,
        render: (value: string) => <DateTimeText value={value} />,
      },
      {
        title: "说明",
        key: "note",
        width: 210,
        render: (_: unknown, row) => (
          <span>
            {row.effective === false ? <Tag>未计入</Tag> : null}
            {row.note}
          </span>
        ),
      },
    ],
    [],
  );

  const partialOrOpenWithSigned =
    selected && Number(selected.signed_qty) > 0 && Number(selected.open_qty) > 0;
  const hasCancellation = selected ? Number(selected.cancelled) > 0 : false;
  const hasOverReceived = selected ? Number(selected.over_received_qty) > 0 : false;

  return (
    <>
      <PageHeader
        objectName="订单详情"
        objectCode="ORDER-HISTORY"
        title="订单详情"
        subtitle="按订单行查看原承诺、里程碑、生产工单与物料需求时间以及分批签收；部分签收仅减少未交量，未签收余量仍计入履约风险且不标记齐套；逾期后取消保留原承诺与原履约考核依据。"
        dataTime={pageData?.as_of ? new Date(pageData.as_of).toLocaleString("zh-CN") : "待核验"}
        scope={session.orgId ? orgLabel(session.orgId) : "当前授权组织"}
        snapshot={pageData?.snapshot_id ? `${pageData.snapshot_id.slice(0, 8)}…` : "未发布"}
      />

      <FilterBar
        ariaLabel="订单详情筛选"
        onSubmit={() => {
          setAppliedOrderNo(draftOrderNo);
          resetCursors();
        }}
        onReset={() => {
          setDraftOrderNo(undefined);
          setAppliedOrderNo(undefined);
          resetCursors();
        }}
      >
        <FilterField label="订单号" htmlFor="order-history-order">
          <Select
            id="order-history-order"
            aria-label="订单号筛选"
            allowClear
            showSearch
            optionFilterProp="label"
            value={draftOrderNo}
            onChange={(value) => setDraftOrderNo(value)}
            placeholder="全部订单"
            style={{ minWidth: 260 }}
            options={orders.map((order) => ({
              value: order.order_no,
              label: `${order.order_no} · ${order.customer}`,
            }))}
          />
        </FilterField>
      </FilterBar>

      {query.isLoading ? <LoadingState label="正在加载订单履历" /> : null}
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
          <div className="ns-grid" aria-label="订单详情汇总">
            <MetricCard title="订单行 / 订单数">
              <span className="ns-metric-value">
                {summary?.line_count ?? rows.length} / {summary?.order_count ?? 0}
              </span>
            </MetricCard>
            <MetricCard title="部分签收">
              <span className="ns-metric-value">{summary?.partial_count ?? 0}</span>
            </MetricCard>
            <MetricCard title="未齐套行 / 余量计入风险">
              <span className="ns-metric-value">
                {summary?.kit_incomplete_count ?? 0} / {summary?.risk_included_line_count ?? 0}
              </span>
            </MetricCard>
            <MetricCard title="签收完成 / 已取消行">
              <span className="ns-metric-value">
                {summary?.completed_count ?? 0} / {summary?.cancelled_count ?? 0}
              </span>
            </MetricCard>
          </div>

          {rows.length === 0 ? (
            <EmptyState
              title="当前条件下无订单行"
              description="可切换订单号或清除筛选查看全部订单行。"
              onClear={() => {
                setDraftOrderNo(undefined);
                setAppliedOrderNo(undefined);
                resetCursors();
              }}
            />
          ) : (
            <DataTable<OrderHistoryRow>
              ariaLabel="订单履历列表"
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
              rowAriaLabel={(row) => `查看订单行 ${row.order_no}#${row.line_seq}`}
              mobileFields={[
                {
                  key: "order",
                  label: "订单行",
                  render: (row) => `${row.order_no}#${row.line_seq} · ${row.customer}`,
                },
                {
                  key: "material",
                  label: "物料",
                  render: (row) => row.material_code ?? "—",
                },
                {
                  key: "due",
                  label: "承诺交期",
                  render: (row) => <DateTimeText value={row.due_at} />,
                },
                {
                  key: "qty",
                  label: "交付 / 签收 / 未签收",
                  render: (row) => `${row.qty} / ${row.signed_qty} / ${row.open_qty}`,
                },
                {
                  key: "state",
                  label: "履约 / 齐套",
                  render: (row) =>
                    `${fulfillmentLabel(row.fulfillment_state).label} / ${
                      row.kit_complete ? "已齐套" : "未齐套"
                    }`,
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
          selected ? `订单行 ${selected.order_no}#${selected.line_seq}` : "订单行履历详情"
        }
        ariaLabel="订单行履历详情"
      >
        {selected ? (
          <div className="ns-detail-stack">
            {partialOrOpenWithSigned ? (
              <Alert
                type="warning"
                showIcon
                title="部分签收仅减少未交量：余量仍计入履约风险，不标记齐套"
                description={`原始交付 ${selected.qty}，累计有效签收 ${selected.signed_qty}，未签收余量 ${selected.open_qty}；未签收余量继续计入履约风险，订单行保持“部分签收”而非签收完成。`}
              />
            ) : null}
            {hasCancellation ? (
              <Alert
                type="info"
                showIcon
                title="取消保留原承诺与履约考核依据"
                description={`已取消 ${selected.cancelled}；原承诺交期 ${new Date(selected.due_at).toLocaleString("zh-CN")} 与原始交付量 ${selected.qty} 保留，逾期后取消不移除原履约考核依据。`}
              />
            ) : null}
            {hasOverReceived ? (
              <Alert
                type="error"
                showIcon
                title="超出交付数量的签收批次待复核"
                description={`累计有效签收量按交付数量封顶 ${selected.deliverable_qty}；原始签收合计 ${selected.raw_signed_qty}，超出 ${selected.over_received_qty} 未计入有效签收。`}
              />
            ) : null}

            <Descriptions column={2} bordered size="small">
              <Descriptions.Item label="订单号 / 行">
                {selected.order_no}#{selected.line_seq}
              </Descriptions.Item>
              <Descriptions.Item label="客户">{selected.customer}</Descriptions.Item>
              <Descriptions.Item label="物料">
                {selected.material_code ?? "—"} · {selected.material_family ?? "—"}（
                {selected.material_uom ?? "—"}）
              </Descriptions.Item>
              <Descriptions.Item label="履约状态">
                {fulfillmentLabel(selected.fulfillment_state).label}
              </Descriptions.Item>
              <Descriptions.Item label="原承诺交期">
                <DateTimeText value={selected.due_at} />
                <Tag style={{ marginLeft: 8 }}>承诺保留</Tag>
              </Descriptions.Item>
              <Descriptions.Item label="齐套">
                {selected.kit_complete ? "已齐套" : "未齐套"}
              </Descriptions.Item>
              <Descriptions.Item label="原始交付量">{selected.qty}</Descriptions.Item>
              <Descriptions.Item label="取消量">{selected.cancelled}</Descriptions.Item>
              <Descriptions.Item label="累计有效签收">
                {selected.signed_qty}（原始签收 {selected.raw_signed_qty}）
              </Descriptions.Item>
              <Descriptions.Item label="未签收余量（计入履约风险）">
                {selected.open_qty}
              </Descriptions.Item>
              <Descriptions.Item label="有效交付量">{selected.deliverable_qty}</Descriptions.Item>
              <Descriptions.Item label="超出交付量">
                {selected.over_received_qty}
              </Descriptions.Item>
              <Descriptions.Item label="最新有效签收时间">
                {selected.signed_at ? <DateTimeText value={selected.signed_at} /> : "尚无"}
              </Descriptions.Item>
              <Descriptions.Item label="内容摘要">
                <code className="ns-digest">{selected.digest}</code>
              </Descriptions.Item>
            </Descriptions>

            <section className="ns-card order-group-card" aria-label="订单里程碑">
              <h2>承诺里程碑</h2>
              <Table<Milestone>
                rowKey="key"
                size="small"
                pagination={false}
                scroll={{ x: 640 }}
                columns={milestoneColumns}
                dataSource={selected.milestones ?? []}
                aria-label="订单里程碑表"
              />
            </section>

            <section className="ns-card order-group-card" aria-label="生产依赖">
              <h2>生产依赖（工单、物料与需求时间）</h2>
              <Table<WorkOrderDependency>
                rowKey={(row) => row.peg_id}
                size="small"
                pagination={false}
                scroll={{ x: 900 }}
                columns={workColumns}
                dataSource={selected.work_orders ?? []}
                aria-label="生产依赖表"
                locale={{ emptyText: "当前快照内无工单分配" }}
              />
            </section>

            <section className="ns-card order-group-card" aria-label="分批签收">
              <h2>分批签收核对（累计有效签收不超过交付数量）</h2>
              <Table<PodBatch>
                rowKey="id"
                size="small"
                pagination={false}
                scroll={{ x: 760 }}
                columns={podColumns}
                dataSource={selected.pod_batches ?? []}
                aria-label="分批签收表"
                locale={{ emptyText: "尚无签收批次" }}
              />
            </section>
          </div>
        ) : null}
      </DetailDrawer>
    </>
  );
}
