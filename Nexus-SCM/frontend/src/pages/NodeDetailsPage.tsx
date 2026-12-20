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

type NodePage = components["schemas"]["NodesRowPage"];
type NodeRow = components["schemas"]["NodesRow"] & { id: string };
type NodeSite = components["schemas"]["NodeSiteOption"];
type NodeInbound = components["schemas"]["NodeInboundPlan"];
type NodeBatch = components["schemas"]["NodeReceiptBatch"];
type NodeMilestone = components["schemas"]["NodeMilestone"];
type NodeShortage = components["schemas"]["NodeShortageDetail"];
type NodeWorkOrder = components["schemas"]["NodeWorkOrder"];
type NodeGapPoint = components["schemas"]["NodeGapPoint"];

interface QueryFailure {
  ok: false;
  status: number;
  problem?: Problem;
}
interface QuerySuccess {
  ok: true;
  page: NodePage;
  status: number;
}

const INSPECTION_LABELS: Record<string, { label: string; color: string }> = {
  released: { label: "已放行", color: "success" },
  partial_released: { label: "部分放行", color: "orange" },
  pending: { label: "待检/未放行", color: "warning" },
  rejected: { label: "拒收", color: "red" },
};

export function NodeDetailsPage() {
  const api = useApi();
  const session = useSession();
  const [draftSite, setDraftSite] = useState<string | undefined>(undefined);
  const [draftShift, setDraftShift] = useState("DAY");
  const [applied, setApplied] = useState<{ siteId?: string; shift: string }>({
    siteId: undefined,
    shift: "DAY",
  });
  const [selectedMaterial, setSelectedMaterial] = useState<NodeRow | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);

  const query = useQuery({
    queryKey: listQueryKey({
      resource: "nodes",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: applied,
      cursor: null,
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && session.status === "authenticated"),
    queryFn: async (): Promise<QuerySuccess | QueryFailure> => {
      const result = await api.get("/nodes", {
        query: {
          site_id: applied.siteId,
          shift: applied.shift,
          limit: 100,
        },
      });
      if (result.error || !result.data) {
        return { ok: false, status: result.status, problem: result.error };
      }
      return { ok: true, page: result.data, status: result.status };
    },
  });

  const pageData = query.data?.ok ? query.data.page : null;
  const summary = pageData?.summary ?? null;
  const sites = useMemo(() => pageData?.sites ?? [], [pageData]);
  const items = useMemo<NodeRow[]>(
    () => (pageData?.items ?? []).map((item) => ({ ...item, id: item.id })),
    [pageData],
  );
  const inboundPlans = pageData?.inbound_plans ?? [];
  const batches = pageData?.batches ?? [];
  const milestones = pageData?.milestones ?? [];
  const shortageDetails = useMemo(() => pageData?.shortage_details ?? [], [pageData]);
  const currentShortage = useMemo<NodeShortage | null>(() => {
    if (!selectedMaterial) return null;
    return shortageDetails.find((detail) => detail.material_id === selectedMaterial.material_id) ?? null;
  }, [shortageDetails, selectedMaterial]);

  const itemColumns: ColumnsType<NodeRow> = useMemo(
    () => [
      {
        title: "物料 / 批次",
        key: "material",
        width: 190,
        render: (_: unknown, row) => (
          <div>
            <div>{row.material_code}</div>
            <div className="indicator-hint">
              {row.material_uom} · 批次数 {row.lot_count ?? 0}（{(row.lots ?? []).slice(0, 2).join("、") || "—"}）
            </div>
          </div>
        ),
      },
      {
        title: "现存（良品/冻结/占用）",
        key: "stock",
        width: 190,
        render: (_: unknown, row) =>
          `良品 ${row.stock_good ?? "0"} · 冻结 ${row.stock_blocked ?? "0"} · 占用 ${row.stock_reserved ?? "0"}`,
      },
      {
        title: "自由库存 / 需求",
        key: "free",
        width: 160,
        render: (_: unknown, row) => `${row.free_qty ?? "0"} / ${row.demand_qty ?? "0"}`,
      },
      {
        title: "当班入库 / 短缺",
        key: "inout",
        width: 170,
        render: (_: unknown, row) => (
          <div>
            <div>入库 {row.inbound}</div>
            <Tag color={Number(row.shortage) > 0 ? "red" : "success"}>短缺 {row.shortage}</Tag>
          </div>
        ),
      },
      {
        title: "关联工单 / 批次",
        key: "links",
        width: 130,
        render: (_: unknown, row) => `${row.work_order_count ?? 0} / ${row.batch_count ?? 0}`,
      },
    ],
    [],
  );

  const inboundColumns: ColumnsType<NodeInbound> = useMemo(
    () => [
      { title: "采购单 / 分段", key: "po", width: 190, render: (_: unknown, row) => `${row.doc_no} #${row.seq}` },
      { title: "物料", dataIndex: "material_code", key: "material_code", width: 130 },
      { title: "数量", dataIndex: "qty", key: "qty", width: 90 },
      {
        title: "交付窗口（当地归日）",
        key: "window",
        width: 300,
        render: (_: unknown, row) => (
          <span>
            <DateTimeText value={row.from_at} /> ~ <DateTimeText value={row.end_at} /> · 当地日期{" "}
            {row.local_date} · 班次 {row.shift}
          </span>
        ),
      },
    ],
    [],
  );

  const batchColumns: ColumnsType<NodeBatch> = useMemo(
    () => [
      {
        title: "入库批次",
        key: "batch",
        width: 190,
        render: (_: unknown, row) => (
          <div>
            <div>{row.external}</div>
            <div className="indicator-hint">{row.source_kind}</div>
          </div>
        ),
      },
      {
        title: "数量（放行/拒收）",
        key: "qty",
        width: 150,
        render: (_: unknown, row) => `${row.qty}（${row.released}/${row.rejected}）`,
      },
      {
        title: "到货（当地日期）",
        key: "received",
        width: 210,
        render: (_: unknown, row) => (
          <div>
            <div>
              <DateTimeText value={row.received_at} />
            </div>
            <div className="indicator-hint">当地归日 {row.local_date}</div>
          </div>
        ),
      },
      {
        title: "检验状态 / 放行时间",
        key: "inspection",
        width: 220,
        render: (_: unknown, row) => {
          const info = INSPECTION_LABELS[row.inspection_state] ?? {
            label: row.inspection_state,
            color: "default",
          };
          return (
            <div>
              <Tag color={info.color}>{info.label}</Tag>
              <div className="indicator-hint">
                {row.released_at ? <DateTimeText value={row.released_at} /> : row.note ?? "未放行"}
              </div>
            </div>
          );
        },
      },
    ],
    [],
  );

  const milestoneColumns: ColumnsType<NodeMilestone> = useMemo(
    () => [
      { title: "运单 / 位置", key: "loc", width: 190, render: (_: unknown, row) => `${row.shipment_ref ?? "—"} · ${row.location}` },
      {
        title: "发生时刻（UTC 保存）",
        key: "occurred",
        width: 190,
        render: (_: unknown, row) => <DateTimeText value={row.occurred_at} />,
      },
      {
        title: "源时区 / 源当地日期",
        key: "source",
        width: 210,
        render: (_: unknown, row) => `${row.source_zone} · ${row.source_local_date}`,
      },
      {
        title: "节点当地日期 / 时刻",
        key: "local",
        width: 230,
        render: (_: unknown, row) => (
          <div>
            <div>
              {row.local_date}（{row.local_zone}）
            </div>
            <div className="indicator-hint">
              <DateTimeText value={row.local_datetime} />
              {row.cross_midnight ? (
                <Tag color="orange" style={{ marginLeft: 6 }}>
                  跨午夜归日
                </Tag>
              ) : null}
            </div>
          </div>
        ),
      },
    ],
    [],
  );

  const workOrderColumns: ColumnsType<NodeWorkOrder> = useMemo(
    () => [
      { title: "工单", dataIndex: "work_no", key: "work_no", width: 150 },
      { title: "数量", dataIndex: "qty", key: "qty", width: 90 },
      {
        title: "承诺时间（当地日期）",
        key: "due",
        width: 220,
        render: (_: unknown, row) => (
          <span>
            <DateTimeText value={row.due_at} /> · 当地 {row.local_due_date}
          </span>
        ),
      },
      {
        title: "冻结",
        key: "frozen",
        width: 90,
        render: (_: unknown, row) => (row.frozen ? "是" : "否"),
      },
    ],
    [],
  );

  const gapColumns: ColumnsType<NodeGapPoint> = useMemo(
    () => [
      { title: "时点", key: "at", width: 180, render: (_: unknown, row) => <DateTimeText value={row.at} /> },
      { title: "工单", dataIndex: "work_no", key: "work_no", width: 130 },
      { title: "累计需求", dataIndex: "cum_demand", key: "cum", width: 100 },
      { title: "现有供给", dataIndex: "supply", key: "supply", width: 100 },
      {
        title: "缺口",
        key: "gap",
        width: 100,
        render: (_: unknown, row) => (
          <Tag color={Number(row.gap) > 0 ? "red" : "success"}>{row.gap}</Tag>
        ),
      },
    ],
    [],
  );

  return (
    <>
      <PageHeader
        objectName="节点详情"
        objectCode="NODES"
        title="节点详情"
        subtitle="聚合单个节点物料、批次、当班入库计划、短缺物料关联工单与缺口时点；按节点时区与本地日历显示班次和当地日期，里程碑同时保留源时区与当地日期；跨午夜到货按工厂当地日期归日，未放行批次不提前释放库存。"
        dataTime={pageData?.as_of ? new Date(pageData.as_of).toLocaleString("zh-CN") : "待核验"}
        scope={session.orgId ? orgLabel(session.orgId) : "当前授权组织"}
        snapshot={pageData?.snapshot_id ? `${pageData.snapshot_id.slice(0, 8)}…` : "未发布"}
      />

      <FilterBar
        ariaLabel="节点详情筛选"
        onSubmit={() => {
          setApplied({ siteId: draftSite, shift: draftShift });
        }}
        onReset={() => {
          setDraftSite(sites[0]?.id);
          setDraftShift("DAY");
          setApplied({ siteId: sites[0]?.id, shift: "DAY" });
        }}
      >
        <FilterField label="节点" htmlFor="node-site">
          <Select
            id="node-site"
            aria-label="节点"
            showSearch
            optionFilterProp="label"
            allowClear
            value={draftSite}
            onChange={(value) => setDraftSite(value)}
            placeholder="默认首个节点"
            style={{ minWidth: 220 }}
            options={sites.map((site: NodeSite) => ({
              value: site.id,
              label: `${site.code} · ${site.kind} · ${site.zone}`,
            }))}
          />
        </FilterField>
        <FilterField label="班次" htmlFor="node-shift">
          <Select
            id="node-shift"
            aria-label="班次"
            value={draftShift}
            onChange={(value) => setDraftShift(value)}
            style={{ minWidth: 130 }}
            options={[
              { value: "DAY", label: "白班 DAY" },
              { value: "NIGHT", label: "夜班 NIGHT" },
            ]}
          />
        </FilterField>
      </FilterBar>

      {query.isLoading ? <LoadingState label="正在加载节点详情" /> : null}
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
          <div className="ns-grid" aria-label="节点详情汇总">
            <MetricCard title="当班入库计划量">
              <span className="ns-metric-value">{summary.inbound_shift_qty}</span>
            </MetricCard>
            <MetricCard title="短缺物料 / 短缺总量">
              <span className="ns-metric-value">
                {summary.shortage_material_count} / {summary.shortage_total}
              </span>
            </MetricCard>
            <MetricCard title="待检未放行 / 已放行批次">
              <span className="ns-metric-value">
                {summary.pending_inspection_batches} / {summary.released_batches}
              </span>
            </MetricCard>
            <MetricCard title="物料数">
              <span className="ns-metric-value">{summary.material_count}</span>
            </MetricCard>
          </div>

          <Alert
            type="info"
            showIcon
            className="indicator-na-alert"
            title={`节点 ${summary.site_code} · ${summary.zone} · 当地 ${summary.local_date} ${summary.local_time.slice(11, 16)} · 班次 ${summary.shift}（${summary.shift_start.slice(0, 16)} ~ ${summary.shift_end.slice(0, 16)} UTC）`}
            description={summary.note}
          />

          <section aria-label="节点物料列表">
            <h2 style={{ fontSize: 16 }}>节点物料与短缺（点击查看关联工单与缺口时点）</h2>
            {items.length === 0 ? (
              <EmptyState title="当前节点暂无物料库存或计划" description="请切换节点或班次。" />
            ) : (
              <DataTable<NodeRow>
                ariaLabel="节点物料列表"
                columns={itemColumns}
                rows={items}
                total={items.length}
                page={1}
                pageSize={30}
                onPageChange={() => undefined}
                loading={query.isFetching}
                onRowActivate={(row) => {
                  setSelectedMaterial(row);
                  setDrawerOpen(true);
                }}
                rowAriaLabel={(row) => `查看物料 ${row.material_code}`}
                mobileFields={[
                  {
                    key: "material",
                    label: "物料",
                    render: (row) => `${row.material_code} · ${row.material_uom}`,
                  },
                  {
                    key: "stock",
                    label: "自由库存 / 需求",
                    render: (row) => `${row.free_qty ?? "0"} / ${row.demand_qty ?? "0"}`,
                  },
                  {
                    key: "inout",
                    label: "当班入库 / 短缺",
                    render: (row) => `${row.inbound} / ${row.shortage}`,
                  },
                ]}
              />
            )}
          </section>

          <section className="ns-card order-group-card" aria-label="当班入库计划">
            <h2>当班入库计划（仅匹配当前班次有效交付分段）</h2>
            <Table<NodeInbound>
              rowKey="id"
              size="small"
              pagination={false}
              scroll={{ x: 760 }}
              columns={inboundColumns}
              dataSource={inboundPlans}
              aria-label="当班入库计划表"
              locale={{ emptyText: "当前班次无有效入库计划" }}
            />
          </section>

          <section className="ns-card order-group-card" aria-label="入库批次">
            <h2>入库批次追踪（检验状态与放行时间；未放行不提前释放库存）</h2>
            <Table<NodeBatch>
              rowKey="id"
              size="small"
              pagination={false}
              scroll={{ x: 800 }}
              columns={batchColumns}
              dataSource={batches}
              aria-label="入库批次表"
              locale={{ emptyText: "当前节点无入库批次" }}
            />
          </section>

          <section className="ns-card order-group-card" aria-label="节点里程碑">
            <h2>节点里程碑（源时区与节点当地日期并存，跨午夜按工厂当地日期归日）</h2>
            <Table<NodeMilestone>
              rowKey="id"
              size="small"
              pagination={false}
              scroll={{ x: 840 }}
              columns={milestoneColumns}
              dataSource={milestones}
              aria-label="节点里程碑表"
              locale={{ emptyText: "当前节点无相关运输里程碑" }}
            />
          </section>
        </>
      ) : null}

      <DetailDrawer
        open={drawerOpen}
        onClose={() => setDrawerOpen(false)}
        width={720}
        title={selectedMaterial ? `节点物料 ${selectedMaterial.material_code}` : "节点物料"}
        ariaLabel="节点物料详情"
      >
        {selectedMaterial ? (
          <div className="ns-detail-stack">
            <Descriptions column={1} bordered size="small">
              <Descriptions.Item label="节点 / 时区 / 班次">
                {selectedMaterial.site_code ?? summary?.site_code} · {selectedMaterial.zone} ·{" "}
                {selectedMaterial.shift}
              </Descriptions.Item>
              <Descriptions.Item label="现存与自由库存">
                良品 {selectedMaterial.stock_good ?? "0"} / 冻结 {selectedMaterial.stock_blocked ?? "0"} / 占用{" "}
                {selectedMaterial.stock_reserved ?? "0"} · 自由 {selectedMaterial.free_qty ?? "0"}
              </Descriptions.Item>
              <Descriptions.Item label="需求 / 短缺 / 当班入库">
                {selectedMaterial.demand_qty ?? "0"} / {selectedMaterial.shortage} / {selectedMaterial.inbound}
              </Descriptions.Item>
              <Descriptions.Item label="批次">{selectedMaterial.lots?.join("、") || selectedMaterial.lot}</Descriptions.Item>
              <Descriptions.Item label="内容摘要">
                <code className="ns-digest">{selectedMaterial.digest}</code>
              </Descriptions.Item>
            </Descriptions>
            {currentShortage ? (
              <>
                {currentShortage.gap_at ? (
                  <Alert
                    type="warning"
                    showIcon
                    title={`缺口时点：${currentShortage.gap_at}`}
                    description={`累计需求 ${currentShortage.demand_qty}，当前自由库存 ${currentShortage.free_qty}，缺口 ${currentShortage.shortage_qty}；关联工单 ${currentShortage.work_orders.length} 个。`}
                  />
                ) : (
                  <Alert
                    type="success"
                    showIcon
                    title="当前无缺口"
                    description={`需求 ${currentShortage.demand_qty} 可由自由库存 ${currentShortage.free_qty} 覆盖。`}
                  />
                )}
                <section aria-label="关联工单">
                  <h3>关联工单（{currentShortage.work_orders.length}）</h3>
                  <Table<NodeWorkOrder>
                    rowKey="id"
                    size="small"
                    pagination={false}
                    scroll={{ x: 620 }}
                    columns={workOrderColumns}
                    dataSource={currentShortage.work_orders}
                    aria-label="关联工单表"
                    locale={{ emptyText: "无关联工单" }}
                  />
                </section>
                <section aria-label="缺口时点">
                  <h3>缺口时点（累计需求与现有供给）</h3>
                  <Table<NodeGapPoint>
                    rowKey="at"
                    size="small"
                    pagination={false}
                    scroll={{ x: 600 }}
                    columns={gapColumns}
                    dataSource={currentShortage.gap_points}
                    aria-label="缺口时点表"
                    locale={{ emptyText: "无缺口时点" }}
                  />
                </section>
              </>
            ) : (
              <Alert type="info" showIcon title="该物料无关联工单或短缺记录" />
            )}
          </div>
        ) : null}
      </DetailDrawer>
    </>
  );
}
