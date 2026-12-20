import { useMemo, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, Button, Descriptions, Input, Modal, Table, Tag, message } from "antd";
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

type DelayRow = components["schemas"]["DelaysRow"];
type DelayPage = components["schemas"]["DelaysRowPage"];
type AffectedLine = components["schemas"]["DelayAffectedLine"];
type PurchaseLine = components["schemas"]["DelayPurchaseLine"];

interface QueryFailure {
  ok: false;
  status: number;
  problem?: Problem;
}
interface QuerySuccess {
  ok: true;
  page: DelayPage;
  status: number;
}

function basisLabel(row: DelayRow): string {
  if (row.predicted) return "预测（ETA）";
  if (row.arrival_basis === "actual") return "实际到达";
  return "数据缺失";
}

export function DelaysPage() {
  const api = useApi();
  const session = useSession();
  const queryClient = useQueryClient();
  const [messageApi, contextHolder] = message.useMessage();
  const canCorrect = hasPermission(session.permissions, "delays.correct");
  const [draftFrom, setDraftFrom] = useState("");
  const [draftTo, setDraftTo] = useState("");
  const [draftThreshold, setDraftThreshold] = useState("48");
  const [applied, setApplied] = useState({ fromDate: "", toDate: "", threshold: "48" });
  const [selectedRow, setSelectedRow] = useState<DelayRow | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [correctOpen, setCorrectOpen] = useState(false);
  const [correctSeq, setCorrectSeq] = useState("1");
  const [correctOccurred, setCorrectOccurred] = useState("");
  const [correctLocation, setCorrectLocation] = useState("");
  const [correctEvidence, setCorrectEvidence] = useState("");
  const [correctError, setCorrectError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const query = useQuery({
    queryKey: listQueryKey({
      resource: "delays",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: applied,
      cursor: null,
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && session.status === "authenticated"),
    queryFn: async (): Promise<QuerySuccess | QueryFailure> => {
      const result = await api.get("/delays", {
        query: {
          from_at: applied.fromDate ? `${applied.fromDate}T00:00:00+00:00` : undefined,
          to_at: applied.toDate ? `${applied.toDate}T23:59:59+00:00` : undefined,
          threshold_hours: applied.threshold,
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
  const rows = useMemo(() => pageData?.items ?? [], [pageData]);
  const summary = pageData?.summary ?? null;

  const columns: ColumnsType<DelayRow> = useMemo(
    () => [
      {
        title: "运单 / 承运商",
        key: "shipment",
        width: 180,
        render: (_: unknown, row) => (
          <div>
            <div>{row.ref_no}</div>
            <div className="indicator-hint">
              {row.carrier} · {row.mode}
            </div>
          </div>
        ),
      },
      {
        title: "线路",
        key: "route",
        width: 190,
        render: (_: unknown, row) => (
          <div>
            <div>
              {row.origin_code} → {row.target_code}
            </div>
            <div className="indicator-hint">
              计划 <DateTimeText value={row.planned_at} />
            </div>
          </div>
        ),
      },
      {
        title: "到达 / 依据",
        key: "arrival",
        width: 190,
        render: (_: unknown, row) => (
          <div>
            <div>
              {row.arrival_at ? <DateTimeText value={row.arrival_at} /> : "—"}
            </div>
            <Tag color={row.predicted ? "orange" : "success"}>{basisLabel(row)}</Tag>
          </div>
        ),
      },
      {
        title: "延误（小时）",
        key: "delay",
        width: 120,
        render: (_: unknown, row) => (
          <div>
            <strong>{row.delay_hours}</strong>
            <div className="indicator-hint">偏差 {row.deviation_hours}</div>
          </div>
        ),
      },
      { title: "主因（按主因只计一次）", dataIndex: "cause", key: "cause", width: 180 },
      {
        title: "受影响订单行",
        key: "lines",
        width: 130,
        render: (_: unknown, row) => `${row.line_ids?.length ?? 0} 行`,
      },
    ],
    [],
  );

  const affectedColumns: ColumnsType<AffectedLine> = useMemo(
    () => [
      { title: "销售订单", dataIndex: "order_no", key: "order_no", width: 170 },
      { title: "客户", dataIndex: "customer", key: "customer", width: 110 },
      {
        title: "物料",
        dataIndex: "material_id",
        key: "material_id",
        width: 130,
        render: (value?: string) => (value ? `${value.slice(0, 8)}…` : "—"),
      },
      { title: "未交量", dataIndex: "open_qty", key: "open_qty", width: 90 },
      {
        title: "承诺交期",
        dataIndex: "due_at",
        key: "due_at",
        width: 160,
        render: (value?: string) => (value ? <DateTimeText value={value} /> : "—"),
      },
    ],
    [],
  );

  const purchaseColumns: ColumnsType<PurchaseLine> = useMemo(
    () => [
      { title: "采购单", dataIndex: "doc_no", key: "doc_no", width: 170 },
      { title: "行号", dataIndex: "seq", key: "seq", width: 70 },
      { title: "单位", dataIndex: "uom", key: "uom", width: 70 },
      { title: "订购量", dataIndex: "qty", key: "qty", width: 90 },
      { title: "取消量", dataIndex: "cancelled", key: "cancelled", width: 90 },
      {
        title: "原交期",
        dataIndex: "due_at",
        key: "due_at",
        width: 160,
        render: (value: string) => <DateTimeText value={value} />,
      },
    ],
    [],
  );

  const openCorrect = (row: DelayRow) => {
    setCorrectSeq("1");
    setCorrectOccurred(row.actual_at ?? row.arrival_at ?? "");
    setCorrectLocation(row.target_code ?? "");
    setCorrectEvidence("");
    setCorrectError(null);
    setCorrectOpen(true);
  };

  const submitCorrect = async () => {
    if (!selectedRow) return;
    const seq = Number(correctSeq);
    if (!Number.isInteger(seq) || seq < 1) {
      setCorrectError("来源序号须为正整数");
      return;
    }
    if (!correctOccurred.trim() || !correctLocation.trim() || !correctEvidence.trim()) {
      setCorrectError("请填写发生时间、位置和证据文件编号");
      return;
    }
    setBusy(true);
    setCorrectError(null);
    try {
      const result = await api.post("/delays/correct", {
        body: {
          leg_id: selectedRow.leg_id,
          seq,
          occurred_at: correctOccurred.trim(),
          location: correctLocation.trim(),
          evidence_id: correctEvidence.trim(),
        },
        idempotencyKey: createIntentKey(),
      });
      if (result.error || !result.data) {
        setCorrectError(result.error?.message ?? `更正失败（${result.status}）`);
        return;
      }
      setCorrectOpen(false);
      await queryClient.invalidateQueries({ queryKey: ["list", "delays"] });
      const refreshed = await query.refetch();
      if (refreshed.data?.ok) {
        const updated = refreshed.data.page.items.find((item) => item.leg_id === selectedRow.leg_id);
        if (updated) setSelectedRow(updated);
        else setDrawerOpen(false);
      }
      messageApi.success("晚到消息已更正：运段偏差已重算并保存旧值");
    } catch (error) {
      setCorrectError(error instanceof Error ? error.message : "更正失败，请稍后重试");
    } finally {
      setBusy(false);
    }
  };

  return (
    <>
      {contextHolder}
      <PageHeader
        objectName="异常分析"
        objectCode="DELAYS"
        title="异常分析"
        subtitle="按统一时区计算到达偏差（实际到达减锁定计划，未到达用 ETA 并标预测）；按严格大于阈值筛选延误运段（恰好等于阈值不命中）；按线路聚类并按主因只统计一次；查看受影响采购行与销售订单；纠正晚到消息后重算相关运段偏差并保存旧值。"
        dataTime={pageData?.as_of ? new Date(pageData.as_of).toLocaleString("zh-CN") : "待核验"}
        scope={session.orgId ? orgLabel(session.orgId) : "当前授权组织"}
        snapshot={pageData?.snapshot_id ? `${pageData.snapshot_id.slice(0, 8)}…` : "未发布"}
      />

      <FilterBar
        ariaLabel="异常分析筛选"
        onSubmit={() => {
          if (!/^(0|[1-9][0-9]{0,15})(\.[0-9]{1,6})?$/.test(draftThreshold.trim())) {
            return;
          }
          setApplied({ fromDate: draftFrom, toDate: draftTo, threshold: draftThreshold.trim() });
        }}
        onReset={() => {
          setDraftFrom("");
          setDraftTo("");
          setDraftThreshold("48");
          setApplied({ fromDate: "", toDate: "", threshold: "48" });
        }}
      >
        <FilterField label="计划起始日期" htmlFor="delay-from">
          <Input
            id="delay-from"
            type="date"
            aria-label="计划起始日期"
            value={draftFrom}
            onChange={(event) => setDraftFrom(event.target.value)}
            style={{ minWidth: 160 }}
          />
        </FilterField>
        <FilterField label="计划截止日期" htmlFor="delay-to">
          <Input
            id="delay-to"
            type="date"
            aria-label="计划截止日期"
            value={draftTo}
            onChange={(event) => setDraftTo(event.target.value)}
            style={{ minWidth: 160 }}
          />
        </FilterField>
        <FilterField label="延误阈值（严格大于，小时）" htmlFor="delay-threshold">
          <Input
            id="delay-threshold"
            aria-label="延误阈值"
            value={draftThreshold}
            onChange={(event) => setDraftThreshold(event.target.value)}
            style={{ minWidth: 170 }}
            status={/^(0|[1-9][0-9]{0,15})(\.[0-9]{1,6})?$/.test(draftThreshold.trim()) ? undefined : "error"}
          />
        </FilterField>
      </FilterBar>

      {query.isLoading ? <LoadingState label="正在加载异常分析" /> : null}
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
          <div className="ns-grid" aria-label="异常分析汇总">
            <MetricCard title="命中延误运段">
              <span className="ns-metric-value">{summary?.total_delays ?? rows.length}</span>
            </MetricCard>
            <MetricCard title="延误总时长（小时）">
              <span className="ns-metric-value">{summary?.total_delay_hours ?? "0"}</span>
            </MetricCard>
            <MetricCard title="线路聚类 / 主因聚类">
              <span className="ns-metric-value">
                {summary?.route_clusters.length ?? 0} / {summary?.cause_clusters.length ?? 0}
              </span>
            </MetricCard>
            <MetricCard title="受影响订单行 / 采购行">
              <span className="ns-metric-value">
                {summary?.affected_lines.length ?? 0} / {summary?.purchase_lines.length ?? 0}
              </span>
            </MetricCard>
          </div>

          <Alert
            type="info"
            showIcon
            className="indicator-na-alert"
            title={`阈值口径：延误时长 严格大于 ${summary?.threshold_hours ?? applied.threshold} 小时`}
            description={summary?.note ?? "按同一时区计算；恰好等于阈值不命中；同一延误按主因只统计一次。"}
          />

          <section className="ns-card order-group-card" aria-label="线路聚类">
            <h2>按线路聚类</h2>
            <Table
              rowKey="route_key"
              size="small"
              pagination={false}
              scroll={{ x: 720 }}
              aria-label="线路聚类表"
              locale={{ emptyText: "当前阈值与时窗内无延误线路" }}
              dataSource={summary?.route_clusters ?? []}
              columns={[
                {
                  title: "线路",
                  key: "route",
                  render: (_: unknown, row: NonNullable<typeof summary>["route_clusters"][number]) =>
                    `${row.origin_code} → ${row.target_code}`,
                },
                {
                  title: "延误运段 / 运单",
                  key: "counts",
                  width: 140,
                  render: (_: unknown, row: NonNullable<typeof summary>["route_clusters"][number]) =>
                    `${row.leg_count} / ${row.waybill_count}`,
                },
                {
                  title: "总延误（小时）",
                  dataIndex: "total_delay_hours",
                  key: "total",
                  width: 130,
                },
                {
                  title: "平均延误（小时）",
                  dataIndex: "avg_delay_hours",
                  key: "avg",
                  width: 130,
                },
              ]}
            />
          </section>

          <section className="ns-card order-group-card" aria-label="主因聚类">
            <h2>按主因聚类（同一延误按主因只统计一次）</h2>
            <Table
              rowKey="cause"
              size="small"
              pagination={false}
              scroll={{ x: 620 }}
              aria-label="主因聚类表"
              locale={{ emptyText: "当前阈值与时窗内无延误主因" }}
              dataSource={summary?.cause_clusters ?? []}
              columns={[
                { title: "主因", dataIndex: "cause", key: "cause" },
                { title: "延误运段数", dataIndex: "leg_count", key: "leg_count", width: 120 },
                {
                  title: "总延误（小时）",
                  dataIndex: "total_delay_hours",
                  key: "total",
                  width: 140,
                },
                { title: "受影响订单行", dataIndex: "line_count", key: "line_count", width: 120 },
              ]}
            />
          </section>

          <section aria-label="延误运段列表">
            <h2 style={{ fontSize: 16 }}>延误运段（点击查看下游影响与纠正晚到消息）</h2>
            {rows.length === 0 ? (
              <EmptyState
                title="当前阈值与时窗内无符合条件的延误运段"
                description="阈值采用严格大于比较；可调整阈值或时间范围后重试。"
              />
            ) : (
              <DataTable<DelayRow>
                ariaLabel="延误运段列表"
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
                rowAriaLabel={(row) => `查看延误 ${row.ref_no}`}
                mobileFields={[
                  {
                    key: "shipment",
                    label: "运单 / 承运商",
                    render: (row) => `${row.ref_no} · ${row.carrier}`,
                  },
                  {
                    key: "route",
                    label: "线路",
                    render: (row) => `${row.origin_code} → ${row.target_code}`,
                  },
                  {
                    key: "delay",
                    label: "延误（小时）/ 依据",
                    render: (row) => `${row.delay_hours} · ${basisLabel(row)}`,
                  },
                  { key: "cause", label: "主因", render: (row) => row.cause ?? "—" },
                ]}
              />
            )}
          </section>
        </>
      ) : null}

      <DetailDrawer
        open={drawerOpen}
        onClose={() => setDrawerOpen(false)}
        width={780}
        title={selectedRow ? `延误 ${selectedRow.ref_no}` : "延误详情"}
        ariaLabel="延误详情"
      >
        {selectedRow ? (
          <div className="ns-detail-stack">
            <Alert
              type={selectedRow.predicted ? "warning" : "info"}
              showIcon
              title={
                selectedRow.predicted
                  ? "未到达：使用 ETA 计算偏差并标记预测"
                  : "已到达：使用实际到达计算偏差"
              }
              description={`到达偏差按 UTC 统一时区比较：实际/预测到达 ${selectedRow.arrival_at} 减锁定计划 ${selectedRow.planned_at}；延误 ${selectedRow.delay_hours} 小时，有符号偏差 ${selectedRow.deviation_hours} 小时。`}
            />
            <Descriptions column={1} bordered size="small">
              <Descriptions.Item label="运单 / 承运商 / 方式">
                {selectedRow.ref_no} · {selectedRow.carrier} · {selectedRow.mode}
              </Descriptions.Item>
              <Descriptions.Item label="线路">
                {selectedRow.origin_code} → {selectedRow.target_code}（运段 #{selectedRow.leg_id.slice(0, 8)}）
              </Descriptions.Item>
              <Descriptions.Item label="主因（按主因只计一次）">
                {selectedRow.cause}
              </Descriptions.Item>
              <Descriptions.Item label="预测标记 / 到达依据">
                {basisLabel(selectedRow)}
              </Descriptions.Item>
              <Descriptions.Item label="内容摘要">
                <code className="ns-digest">{selectedRow.digest}</code>
              </Descriptions.Item>
            </Descriptions>
            {canCorrect ? (
              <Button type="primary" onClick={() => openCorrect(selectedRow)}>
                纠正晚到消息
              </Button>
            ) : null}
            <section aria-label="受影响销售订单行">
              <h3>受影响销售订单行（{selectedRow.affected_lines?.length ?? 0}）</h3>
              <Table<AffectedLine>
                rowKey="line_id"
                size="small"
                pagination={false}
                scroll={{ x: 640 }}
                columns={affectedColumns}
                dataSource={selectedRow.affected_lines ?? []}
                aria-label="受影响订单行表"
                locale={{ emptyText: "无匹配风险影响或装载订单行" }}
              />
            </section>
            <section aria-label="受影响采购行">
              <h3>受影响采购行（{selectedRow.purchase_lines?.length ?? 0}）</h3>
              <Table<PurchaseLine>
                rowKey="po_id"
                size="small"
                pagination={false}
                scroll={{ x: 660 }}
                columns={purchaseColumns}
                dataSource={selectedRow.purchase_lines ?? []}
                aria-label="受影响采购行表"
                locale={{ emptyText: "无关联采购行" }}
              />
            </section>
          </div>
        ) : null}
      </DetailDrawer>

      <Modal
        open={correctOpen}
        title="纠正晚到消息"
        onCancel={() => setCorrectOpen(false)}
        onOk={() => void submitCorrect()}
        okText="提交更正"
        cancelText="取消"
        confirmLoading={busy}
        destroyOnHidden
      >
        <div className="policy-form">
          {correctError ? (
            <Alert type="error" showIcon title="更正失败" description={correctError} />
          ) : null}
          <Alert
            type="info"
            showIcon
            title="纠正晚到消息并重算运段偏差"
            description="保存里程碑旧值与运段旧实际到达时间；证据文件须已授权且通过扫描；同一 Idempotency-Key 重试返回原结果。"
          />
          <div className="policy-form-grid">
            <label htmlFor="delay-correct-seq">来源序号</label>
            <Input
              id="delay-correct-seq"
              aria-label="来源序号"
              value={correctSeq}
              onChange={(event) => setCorrectSeq(event.target.value)}
              placeholder="例如 1"
            />
            <label htmlFor="delay-correct-occurred">发生时间（含时区 ISO）</label>
            <Input
              id="delay-correct-occurred"
              aria-label="发生时间"
              value={correctOccurred}
              onChange={(event) => setCorrectOccurred(event.target.value)}
              placeholder="2026-12-19T06:00:00+00:00"
            />
            <label htmlFor="delay-correct-location">位置</label>
            <Input
              id="delay-correct-location"
              aria-label="位置"
              value={correctLocation}
              onChange={(event) => setCorrectLocation(event.target.value)}
              placeholder="例如 SITE-NJ"
            />
            <label htmlFor="delay-correct-evidence">证据文件编号</label>
            <Input
              id="delay-correct-evidence"
              aria-label="证据文件编号"
              value={correctEvidence}
              onChange={(event) => setCorrectEvidence(event.target.value)}
              placeholder="已通过扫描的证据文件 UUID"
            />
          </div>
        </div>
      </Modal>
    </>
  );
}
