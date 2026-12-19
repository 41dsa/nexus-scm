import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Descriptions, Input, Tag } from "antd";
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
import { DateTimeText, MetricCard, MetricValue } from "../shared/Metric";
import { EmptyState, ErrorState, LoadingState } from "../shared/States";

type ShipmentRow = components["schemas"]["ShipmentsRow"];
type ShipmentPage = components["schemas"]["ShipmentsRowPage"];

const SITE_LABELS: Record<string, string> = {
  "00000000-0000-0000-0000-000000000040": "苏州仓",
  "00000000-0000-0000-0000-000000000041": "上海仓",
};

interface QueryFailure {
  ok: false;
  status: number;
  problem?: Problem;
}
interface QuerySuccess {
  ok: true;
  page: ShipmentPage;
  status: number;
}

function siteLabel(id: string): string {
  return SITE_LABELS[id] ?? `节点 ${id.slice(0, 8)}`;
}

export function ShipmentsPage() {
  const api = useApi();
  const session = useSession();
  const [draftBox, setDraftBox] = useState("");
  const [draftCarrier, setDraftCarrier] = useState("");
  const [draftRef, setDraftRef] = useState("");
  const [applied, setApplied] = useState<{ box: string; carrier: string; ref: string }>({
    box: "",
    carrier: "",
    ref: "",
  });
  const [cursors, setCursors] = useState<(string | undefined)[]>([undefined]);
  const [cursorIndex, setCursorIndex] = useState(0);
  const [selected, setSelected] = useState<ShipmentRow | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);

  const currentCursor = cursors[cursorIndex];
  const query = useQuery({
    queryKey: listQueryKey({
      resource: "shipments",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: applied,
      cursor: currentCursor ?? null,
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && session.status === "authenticated"),
    queryFn: async (): Promise<QuerySuccess | QueryFailure> => {
      const result = await api.get("/shipments", {
        query: {
          box: applied.box.trim() || undefined,
          carrier: applied.carrier.trim() || undefined,
          ref_no: applied.ref.trim() || undefined,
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
  const rows = query.data?.ok ? query.data.page.items : [];
  const pageData = query.data?.ok ? query.data.page : null;

  const summary = useMemo(() => {
    const shipments = new Set<string>();
    const boxes = new Set<string>();
    const refs = new Set<string>();
    let legs = 0;
    for (const row of rows) {
      const shipmentKey = row.shipment_id ?? row.id;
      shipments.add(shipmentKey);
      boxes.add(`${shipmentKey}:${row.box}`);
      if (row.line_id ?? row.lotplan_id ?? row.move_id) refs.add(row.line_id ?? row.lotplan_id ?? row.move_id ?? "");
      legs += row.legs?.length ?? 0;
    }
    return { shipments: shipments.size, boxes: boxes.size, refs: refs.size, legs };
  }, [rows]);

  const columns: ColumnsType<ShipmentRow> = useMemo(
    () => [
      { title: "运单号", dataIndex: "ref_no", key: "ref_no", width: 140 },
      { title: "承运人", dataIndex: "carrier", key: "carrier", width: 150 },
      { title: "运输方式", dataIndex: "mode", key: "mode", width: 110 },
      { title: "箱号", dataIndex: "box", key: "box", width: 130 },
      {
        title: "数量",
        dataIndex: "qty",
        key: "qty",
        width: 120,
        align: "right",
        render: (value: string, row) => <MetricValue value={value} unit={row.uom} kind="quantity" />,
      },
      {
        title: "关联采购行",
        key: "line",
        width: 150,
        render: (_: unknown, row) => {
          const ref = row.line_id ?? row.lotplan_id ?? row.move_id;
          return ref ? <code>{ref.slice(0, 8)}</code> : "—";
        },
      },
      {
        title: "运输段",
        key: "legs",
        width: 100,
        align: "right",
        render: (_: unknown, row) => `${row.legs?.length ?? 0} 段`,
      },
    ],
    [],
  );

  return (
    <>
      <PageHeader
        objectName="运单管理"
        objectCode="SHIPMENTS"
        title="运单管理"
        subtitle="按箱号、运单、运输段与采购行互查；同一运单关联多行时运单计数仍为一。"
        dataTime={pageData?.as_of ? new Date(pageData.as_of).toLocaleString("zh-CN") : "待核验"}
        scope={session.orgId ? orgLabel(session.orgId) : "当前授权组织"}
        snapshot={pageData?.snapshot_id ?? "实时"}
      />

      <div className="ns-grid" aria-label="运输汇总">
        <MetricCard title="运单数（按运单去重）">
          <MetricValue value={summary.shipments} unit="票" kind="quantity" />
        </MetricCard>
        <MetricCard title="箱数">
          <MetricValue value={summary.boxes} unit="箱" kind="quantity" />
        </MetricCard>
        <MetricCard title="关联采购行">
          <MetricValue value={summary.refs} unit="行" kind="quantity" />
        </MetricCard>
        <MetricCard title="运输段">
          <MetricValue value={summary.legs} unit="段" kind="quantity" />
        </MetricCard>
      </div>

      <FilterBar
        onSubmit={() => {
          setApplied({ box: draftBox, carrier: draftCarrier, ref: draftRef });
          setCursors([undefined]);
          setCursorIndex(0);
        }}
        onReset={() => {
          setDraftBox("");
          setDraftCarrier("");
          setDraftRef("");
          setApplied({ box: "", carrier: "", ref: "" });
          setCursors([undefined]);
          setCursorIndex(0);
        }}
      >
        <FilterField label="箱号" htmlFor="ship-box-filter">
          <Input
            id="ship-box-filter"
            name="box"
            value={draftBox}
            onChange={(event) => setDraftBox(event.target.value)}
            placeholder="例如 BOX-001"
            allowClear
          />
        </FilterField>
        <FilterField label="承运人" htmlFor="ship-carrier-filter">
          <Input
            id="ship-carrier-filter"
            name="carrier"
            value={draftCarrier}
            onChange={(event) => setDraftCarrier(event.target.value)}
            placeholder="承运人名称"
            allowClear
          />
        </FilterField>
        <FilterField label="运单号" htmlFor="ship-ref-filter">
          <Input
            id="ship-ref-filter"
            name="ref_no"
            value={draftRef}
            onChange={(event) => setDraftRef(event.target.value)}
            placeholder="例如 M-700"
            allowClear
          />
        </FilterField>
      </FilterBar>

      {query.isLoading ? <LoadingState label="正在加载运单" /> : null}
      {query.data && !query.data.ok ? (
        <ErrorState
          status={query.data.status}
          problem={query.data.problem}
          onRetry={() => void query.refetch()}
          onLogin={() => window.location.reload()}
        />
      ) : null}
      {query.data && query.data.ok ? (
        <DataTable<ShipmentRow>
          ariaLabel="运单列表"
          columns={columns}
          rows={rows}
          total={rows.length}
          page={1}
          pageSize={30}
          onPageChange={() => undefined}
          loading={query.isFetching}
          onRowActivate={(row) => {
            setSelected(row);
            setDrawerOpen(true);
          }}
          rowAriaLabel={(row) => `查看运单 ${row.ref_no} ${row.box}`}
          mobileFields={[
            { key: "ref_no", label: "运单号", render: (row) => row.ref_no },
            { key: "box", label: "箱号", render: (row) => row.box },
            { key: "carrier", label: "承运人", render: (row) => row.carrier },
            { key: "qty", label: "数量", render: (row) => `${row.qty} ${row.uom}` },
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
          emptyContent={
            <EmptyState
              title="当前条件下无记录"
              description="可清除箱号、承运人或运单号筛选后重试。"
              onClear={() => {
                setDraftBox("");
                setDraftCarrier("");
                setDraftRef("");
                setApplied({ box: "", carrier: "", ref: "" });
                setCursors([undefined]);
                setCursorIndex(0);
              }}
            />
          }
        />
      ) : null}

      <DetailDrawer
        open={drawerOpen}
        title={selected ? `运单 ${selected.ref_no}` : "运单详情"}
        onClose={() => setDrawerOpen(false)}
        ariaLabel="运单详情"
      >
        {selected ? (
          <div className="ns-detail-stack">
            <Descriptions column={1} bordered size="small">
              <Descriptions.Item label="运单号">{selected.ref_no}</Descriptions.Item>
              <Descriptions.Item label="承运人">{selected.carrier}</Descriptions.Item>
              <Descriptions.Item label="运输方式">{selected.mode}</Descriptions.Item>
              <Descriptions.Item label="箱号">{selected.box}</Descriptions.Item>
              <Descriptions.Item label="数量">
                {selected.qty} {selected.uom}
              </Descriptions.Item>
              <Descriptions.Item label="关联采购行">
                {selected.line_id ?? selected.lotplan_id ?? selected.move_id ?? "—"}
              </Descriptions.Item>
              <Descriptions.Item label="运单编号">{selected.shipment_id ?? selected.id}</Descriptions.Item>
              <Descriptions.Item label="内容摘要">
                <code className="ns-digest">{selected.digest}</code>
              </Descriptions.Item>
            </Descriptions>
            <section className="ns-card" aria-label="运输段">
              <div className="ns-section-head">
                <h2>运输段与交接</h2>
                <span className="ns-hint">各段显示独立承运人与交接点</span>
              </div>
              {selected.legs && selected.legs.length ? (
                <ul className="ns-evidence-list">
                  {selected.legs.map((leg) => (
                    <li key={leg.id} className="ns-evidence-item">
                      <div className="ns-evidence-head">
                        <strong>第 {leg.seq} 段</strong>
                        <Tag>{leg.carrier ?? selected.carrier}</Tag>
                      </div>
                      <div className="ns-evidence-meta">
                        <span>
                          {siteLabel(leg.origin_id)} → {siteLabel(leg.target_id)}
                        </span>
                        <span>计划时间：{leg.planned_at}</span>
                        <span>
                          {leg.actual_at ? (
                            <>
                              实际到达：<DateTimeText value={leg.actual_at} />
                            </>
                          ) : leg.eta ? (
                            <>
                              预计到达：<DateTimeText value={leg.eta} />
                            </>
                          ) : (
                            "到达时间：待核验"
                          )}
                        </span>
                      </div>
                    </li>
                  ))}
                </ul>
              ) : (
                <p className="ns-hint">暂无运输段记录</p>
              )}
            </section>
          </div>
        ) : null}
      </DetailDrawer>
    </>
  );
}
