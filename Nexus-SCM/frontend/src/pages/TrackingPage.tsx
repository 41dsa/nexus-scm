import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Alert, Descriptions, Input, Select, Table, Tag } from "antd";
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

type TrackingRow = components["schemas"]["TrackingRow"];
type TrackingPageData = components["schemas"]["TrackingRowPage"];
type TrackingMilestone = components["schemas"]["TrackingMilestone"];
type TrackingGap = components["schemas"]["TrackingGap"];
type TrackingShipmentBrief = components["schemas"]["TrackingShipmentBrief"];
type TrackingSiteBrief = components["schemas"]["TrackingSiteBrief"];

interface QueryFailure {
  ok: false;
  status: number;
  problem?: Problem;
}
interface QuerySuccess {
  ok: true;
  page: TrackingPageData;
  status: number;
}

const POSITION_LABELS: Record<string, { label: string; color: string }> = {
  live: { label: "定位正常", color: "success" },
  stale: { label: "定位过期", color: "warning" },
  no_position: { label: "无定位", color: "default" },
  arrived: { label: "已到达", color: "blue" },
};

function positionInfo(value?: string): { label: string; color: string } {
  if (!value) return { label: "—", color: "default" };
  return POSITION_LABELS[value] ?? { label: value, color: "default" };
}

function toIso(value: string): string | undefined {
  if (!value) return undefined;
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? undefined : parsed.toISOString();
}

export function TrackingPage() {
  const api = useApi();
  const session = useSession();
  const [draftRoute, setDraftRoute] = useState<string | undefined>(undefined);
  const [draftCarrier, setDraftCarrier] = useState<string | undefined>(undefined);
  const [draftFrom, setDraftFrom] = useState("");
  const [draftTo, setDraftTo] = useState("");
  const [applied, setApplied] = useState<{
    routeId?: string;
    carrier?: string;
    fromAt?: string;
    toAt?: string;
  }>({});
  const [cursors, setCursors] = useState<(string | undefined)[]>([undefined]);
  const [cursorIndex, setCursorIndex] = useState(0);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);

  const currentCursor = cursors[cursorIndex];
  const query = useQuery({
    queryKey: listQueryKey({
      resource: "tracking",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: applied,
      cursor: currentCursor ?? null,
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && session.status === "authenticated"),
    queryFn: async (): Promise<QuerySuccess | QueryFailure> => {
      const result = await api.get("/tracking", {
        query: {
          route_id: applied.routeId,
          carrier: applied.carrier,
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
  const sites = useMemo(() => pageData?.sites ?? [], [pageData]);
  const summary = pageData?.summary ?? null;
  const selected = useMemo(
    () => (selectedId ? rows.find((row) => row.id === selectedId) ?? null : null),
    [rows, selectedId],
  );
  const carriers = useMemo(
    () => Array.from(new Set(shipments.map((item) => item.carrier))).sort(),
    [shipments],
  );

  const resetCursors = () => {
    setCursors([undefined]);
    setCursorIndex(0);
  };

  const mapProjection = useMemo(() => {
    const coordinates = sites
      .filter((site) => site.lat !== undefined && site.lon !== undefined)
      .map((site) => ({ lat: Number(site.lat), lon: Number(site.lon) }));
    if (coordinates.length === 0) return null;
    const lats = coordinates.map((point) => point.lat);
    const lons = coordinates.map((point) => point.lon);
    let minLat = Math.min(...lats);
    let maxLat = Math.max(...lats);
    let minLon = Math.min(...lons);
    let maxLon = Math.max(...lons);
    if (maxLat - minLat < 0.2) {
      minLat -= 0.1;
      maxLat += 0.1;
    }
    if (maxLon - minLon < 0.2) {
      minLon -= 0.1;
      maxLon += 0.1;
    }
    const width = 820;
    const height = 330;
    const padding = 48;
    const project = (lat: number, lon: number) => ({
      x: padding + ((lon - minLon) / (maxLon - minLon)) * (width - padding * 2),
      y: height - padding - ((lat - minLat) / (maxLat - minLat)) * (height - padding * 2),
    });
    return { project, width, height };
  }, [sites]);

  const openRow = (row: TrackingRow) => {
    setSelectedId(row.id);
    setDrawerOpen(true);
  };

  const handleSiteClick = (siteCode: string) => {
    const match = rows.find(
      (row) => row.origin_code === siteCode || row.target_code === siteCode,
    );
    if (match) openRow(match);
  };

  const columns: ColumnsType<TrackingRow> = useMemo(
    () => [
      {
        title: "运单 / 运段",
        key: "shipment",
        width: 170,
        render: (_: unknown, row) => (
          <div>
            <div>
              {row.shipment_ref_no}#{row.leg_seq}
            </div>
            <div className="indicator-hint">
              {row.carrier} · {row.mode}
            </div>
          </div>
        ),
      },
      {
        title: "路线",
        key: "route",
        width: 150,
        render: (_: unknown, row) => `${row.origin_code} → ${row.target_code}`,
      },
      {
        title: "计划 / ETA / 实际到达",
        key: "times",
        width: 185,
        render: (_: unknown, row) => (
          <div>
            <div>
              计划 <DateTimeText value={row.planned_at} />
            </div>
            <div className="indicator-hint">
              ETA {row.eta ? <DateTimeText value={row.eta} /> : "—"} · 实际{" "}
              {row.actual_at ? <DateTimeText value={row.actual_at} /> : "未到达"}
            </div>
          </div>
        ),
      },
      {
        title: "状态",
        key: "state",
        width: 140,
        render: (_: unknown, row) => {
          const info = positionInfo(row.position_state);
          return (
            <span>
              <Tag color={info.color} aria-label={`定位状态：${info.label}`}>
                {info.label}
              </Tag>
              {row.gap ? <Tag color="orange">无信号断点</Tag> : null}
            </span>
          );
        },
      },
      {
        title: "最后定位 / 时间",
        key: "last",
        width: 195,
        render: (_: unknown, row) =>
          row.position_state === "no_position" ? (
            <span>无定位（仅计划线路，不虚构位置）</span>
          ) : row.location ? (
            <div>
              <div>
                {row.stale ? "最后定位 " : row.position_state === "arrived" ? "到达定位 " : ""}
                {row.location}
              </div>
              <div className="indicator-hint">
                {row.observed_at ? <DateTimeText value={row.observed_at} /> : "—"}
              </div>
            </div>
          ) : (
            <span>—</span>
          ),
      },
      {
        title: "断点",
        key: "gaps",
        width: 80,
        align: "right",
        render: (_: unknown, row) =>
          row.gaps && row.gaps.length > 0 ? `${row.gaps.length} 段` : "—",
      },
    ],
    [],
  );

  const milestoneColumns: ColumnsType<TrackingMilestone> = useMemo(
    () => [
      { title: "序号", dataIndex: "seq", key: "seq", width: 60 },
      { title: "定位", dataIndex: "location", key: "location", width: 150 },
      {
        title: "发生时间",
        dataIndex: "occurred_at",
        key: "occurred_at",
        width: 165,
        render: (value: string) => <DateTimeText value={value} />,
      },
      {
        title: "接收时间",
        dataIndex: "received_at",
        key: "received_at",
        width: 165,
        render: (value: string) => <DateTimeText value={value} />,
      },
      { title: "时区", dataIndex: "zone", key: "zone", width: 110 },
      {
        title: "坐标",
        key: "coords",
        width: 110,
        render: (_: unknown, row) =>
          row.lat !== undefined && row.lon !== undefined
            ? `${row.lat}, ${row.lon}`
            : "未解析（不编造）",
      },
    ],
    [],
  );

  const gapColumns: ColumnsType<TrackingGap> = useMemo(
    () => [
      {
        title: "无信号区间",
        key: "range",
        width: 220,
        render: (_: unknown, row) => (
          <span>
            <DateTimeText value={row.from_at} /> → <DateTimeText value={row.to_at} />
          </span>
        ),
      },
      { title: "说明", dataIndex: "reason", key: "reason" },
    ],
    [],
  );

  return (
    <>
      <PageHeader
        objectName="运输地图"
        objectCode="TRACKING"
        title="运输地图"
        subtitle="区分计划线路、实际轨迹与无定位状态；定位断点明确标示无信号区间；定位源断开超过有效期时只显示最后定位及时间，不虚构当前位置；点击运输节点进入相应运单时间线。"
        dataTime={pageData?.as_of ? new Date(pageData.as_of).toLocaleString("zh-CN") : "待核验"}
        scope={session.orgId ? orgLabel(session.orgId) : "当前授权组织"}
        snapshot={pageData?.snapshot_id ? `${pageData.snapshot_id.slice(0, 8)}…` : "未发布"}
      />

      <FilterBar
        ariaLabel="运输地图筛选"
        onSubmit={() => {
          setApplied({
            routeId: draftRoute,
            carrier: draftCarrier,
            fromAt: toIso(draftFrom),
            toAt: toIso(draftTo),
          });
          resetCursors();
        }}
        onReset={() => {
          setDraftRoute(undefined);
          setDraftCarrier(undefined);
          setDraftFrom("");
          setDraftTo("");
          setApplied({});
          resetCursors();
        }}
      >
        <FilterField label="运输路线（运单）" htmlFor="tracking-route">
          <Select
            id="tracking-route"
            aria-label="运输路线筛选"
            allowClear
            value={draftRoute}
            onChange={(value) => setDraftRoute(value)}
            placeholder="全部路线"
            style={{ minWidth: 210 }}
            options={shipments.map((shipment: TrackingShipmentBrief) => ({
              value: shipment.id,
              label: `${shipment.ref_no} · ${shipment.carrier}`,
            }))}
          />
        </FilterField>
        <FilterField label="承运商" htmlFor="tracking-carrier">
          <Select
            id="tracking-carrier"
            aria-label="承运商筛选"
            allowClear
            value={draftCarrier}
            onChange={(value) => setDraftCarrier(value)}
            placeholder="全部承运商"
            style={{ minWidth: 150 }}
            options={carriers.map((carrier) => ({ value: carrier, label: carrier }))}
          />
        </FilterField>
        <FilterField label="在途窗口起" htmlFor="tracking-from">
          <Input
            id="tracking-from"
            type="datetime-local"
            aria-label="在途时间窗起"
            value={draftFrom}
            onChange={(event) => setDraftFrom(event.target.value)}
            style={{ minWidth: 190 }}
          />
        </FilterField>
        <FilterField label="在途窗口止" htmlFor="tracking-to">
          <Input
            id="tracking-to"
            type="datetime-local"
            aria-label="在途时间窗止"
            value={draftTo}
            onChange={(event) => setDraftTo(event.target.value)}
            style={{ minWidth: 190 }}
          />
        </FilterField>
      </FilterBar>

      {query.isLoading ? <LoadingState label="正在加载运输地图" /> : null}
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
          <div className="ns-grid" aria-label="运输地图汇总">
            <MetricCard title="运段 / 在途 / 已到达">
              <span className="ns-metric-value">
                {summary?.leg_count ?? rows.length} / {summary?.in_transit_count ?? 0} /{" "}
                {summary?.arrived_count ?? 0}
              </span>
            </MetricCard>
            <MetricCard title="定位正常">
              <span className="ns-metric-value">{summary?.live_count ?? 0}</span>
            </MetricCard>
            <MetricCard title="定位过期">
              <span className="ns-metric-value">{summary?.stale_count ?? 0}</span>
            </MetricCard>
            <MetricCard title="无定位 / 断点运段">
              <span className="ns-metric-value">
                {summary?.no_position_count ?? 0} / {summary?.gap_count ?? 0}
              </span>
            </MetricCard>
          </div>

          {mapProjection ? (
            <section className="ns-card order-group-card" aria-label="运输路线地图">
              <h2>运输路线地图（点击节点查看运单时间线）</h2>
              <div className="tracking-legend" aria-label="地图图例">
                <span><strong>图例：</strong></span>
                <span>计划线路（虚线）</span>
                <span>实际轨迹（实线）</span>
                <span>无信号区间（橙色虚线）</span>
                <span>定位过期（最后定位点，不虚构当前位置）</span>
                <span>无定位（仅计划线路）</span>
              </div>
              <div className="tracking-map-wrap">
                <svg
                  viewBox={`0 0 ${mapProjection.width} ${mapProjection.height}`}
                  className="tracking-map"
                  role="img"
                  aria-label="运输路线与轨迹示意图"
                >
                  <rect
                    x="0"
                    y="0"
                    width={mapProjection.width}
                    height={mapProjection.height}
                    rx="12"
                    fill="#F4F7F8"
                  />
                  {rows.map((row) => {
                    if (
                      row.origin_lat === undefined ||
                      row.origin_lon === undefined ||
                      row.target_lat === undefined ||
                      row.target_lon === undefined
                    ) {
                      return null;
                    }
                    const origin = mapProjection.project(row.origin_lat, row.origin_lon);
                    const target = mapProjection.project(row.target_lat, row.target_lon);
                    return (
                      <line
                        key={`planned-${row.id}`}
                        x1={origin.x}
                        y1={origin.y}
                        x2={target.x}
                        y2={target.y}
                        stroke="#94A3B8"
                        strokeWidth="1.5"
                        strokeDasharray="6 5"
                      />
                    );
                  })}
                  {rows.map((row) => {
                    const points = (row.actual_trajectory ?? []).filter(
                      (point): point is typeof point & { lat: number; lon: number } =>
                        point.lat !== undefined && point.lon !== undefined,
                    );
                    if (points.length < 2) return null;
                    const coords = points.map((point) =>
                      mapProjection.project(Number(point.lat), Number(point.lon)),
                    );
                    return (
                      <polyline
                        key={`actual-${row.id}`}
                        points={coords.map((point) => `${point.x},${point.y}`).join(" ")}
                        fill="none"
                        stroke="#0E7C66"
                        strokeWidth="2.5"
                        strokeLinejoin="round"
                      />
                    );
                  })}
                  {rows.flatMap((row) =>
                    (row.gaps ?? []).map((gap, index) => {
                      if (
                        gap.from_lat === undefined ||
                        gap.from_lon === undefined ||
                        gap.to_lat === undefined ||
                        gap.to_lon === undefined
                      ) {
                        return null;
                      }
                      const from = mapProjection.project(gap.from_lat, gap.from_lon);
                      const to = mapProjection.project(gap.to_lat, gap.to_lon);
                      return (
                        <g key={`gap-${row.id}-${index}`}>
                          <line
                            x1={from.x}
                            y1={from.y}
                            x2={to.x}
                            y2={to.y}
                            stroke="#D97706"
                            strokeWidth="4"
                            strokeDasharray="3 6"
                          />
                          <text
                            x={(from.x + to.x) / 2}
                            y={(from.y + to.y) / 2 - 6}
                            fontSize="10"
                            fill="#B45309"
                            textAnchor="middle"
                          >
                            无信号
                          </text>
                        </g>
                      );
                    }),
                  )}
                  {rows.map((row) => {
                    if (
                      row.current_lat === undefined ||
                      row.current_lon === undefined ||
                      row.position_state === "no_position"
                    ) {
                      return null;
                    }
                    const point = mapProjection.project(row.current_lat, row.current_lon);
                    const color =
                      row.position_state === "stale"
                        ? "#D97706"
                        : row.position_state === "arrived"
                          ? "#2563EB"
                          : "#0E7C66";
                    return (
                      <g key={`current-${row.id}`}>
                        <circle cx={point.x} cy={point.y} r="5" fill={color} stroke="#fff" strokeWidth="1.5" />
                        {row.stale ? (
                          <text
                            x={point.x + 8}
                            y={point.y - 8}
                            fontSize="10"
                            fill={color}
                          >
                            最后定位
                          </text>
                        ) : null}
                      </g>
                    );
                  })}
                  {sites
                    .filter(
                      (site): site is TrackingSiteBrief & { lat: number; lon: number } =>
                        site.lat !== undefined && site.lon !== undefined,
                    )
                    .map((site) => {
                      const point = mapProjection.project(Number(site.lat), Number(site.lon));
                      return (
                        <g
                          key={site.id}
                          role="button"
                          tabIndex={0}
                          aria-label={`查看节点 ${site.code} 运单时间线`}
                          style={{ cursor: "pointer" }}
                          onClick={() => handleSiteClick(site.code)}
                          onKeyDown={(event) => {
                            if (event.key === "Enter" || event.key === " ") {
                              event.preventDefault();
                              handleSiteClick(site.code);
                            }
                          }}
                        >
                          <rect
                            x={point.x - 7}
                            y={point.y - 7}
                            width="14"
                            height="14"
                            rx="3"
                            fill="#0F3D3E"
                            stroke="#fff"
                            strokeWidth="1.5"
                          />
                          <text
                            x={point.x + 10}
                            y={point.y + 4}
                            fontSize="11"
                            fill="#0F172A"
                          >
                            {site.code}
                          </text>
                        </g>
                      );
                    })}
                </svg>
              </div>
            </section>
          ) : null}

          {rows.length === 0 ? (
            <EmptyState
              title="当前条件下无在途运段"
              description="可调整路线、承运商或在途时间窗后重试。"
              onClear={() => {
                setDraftRoute(undefined);
                setDraftCarrier(undefined);
                setDraftFrom("");
                setDraftTo("");
                setApplied({});
                resetCursors();
              }}
            />
          ) : (
            <DataTable<TrackingRow>
              ariaLabel="在途运段列表"
              columns={columns}
              rows={rows}
              total={rows.length}
              page={1}
              pageSize={30}
              onPageChange={() => undefined}
              loading={query.isFetching}
              onRowActivate={openRow}
              rowAriaLabel={(row) => `查看运单 ${row.shipment_ref_no} 第${row.leg_seq}段`}
              mobileFields={[
                {
                  key: "shipment",
                  label: "运单 / 路线",
                  render: (row) =>
                    `${row.shipment_ref_no}#${row.leg_seq} · ${row.origin_code}→${row.target_code}`,
                },
                {
                  key: "state",
                  label: "状态",
                  render: (row) =>
                    `${positionInfo(row.position_state).label}${row.gap ? " / 无信号断点" : ""}`,
                },
                {
                  key: "last",
                  label: "最后定位",
                  render: (row) =>
                    row.position_state === "no_position"
                      ? "无定位（仅计划线路）"
                      : `${row.location ?? "—"}${row.stale ? "（最后定位）" : ""}`,
                },
                {
                  key: "time",
                  label: "定位时间",
                  render: (row) =>
                    row.observed_at ? <DateTimeText value={row.observed_at} /> : "—",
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
        width={760}
        title={
          selected
            ? `运单时间线 ${selected.shipment_ref_no} 第${selected.leg_seq}段`
            : "运单时间线"
        }
        ariaLabel="运单时间线"
      >
        {selected ? (
          <div className="ns-detail-stack">
            {selected.position_state === "stale" ? (
              <Alert
                type="warning"
                showIcon
                title="轨迹过期：仅显示最后定位及时间，不虚构当前位置"
                description={selected.freshness_note}
              />
            ) : null}
            {selected.position_state === "no_position" ? (
              <Alert
                type="info"
                showIcon
                title="无定位状态：仅显示计划线路，不虚构当前位置"
                description={selected.freshness_note}
              />
            ) : null}
            {selected.gaps && selected.gaps.length > 0 ? (
              <Alert
                type="warning"
                showIcon
                title={`定位断点：存在 ${selected.gaps.length} 段无信号区间`}
                description={selected.gaps.map((gap) => gap.reason).join("；")}
              />
            ) : null}
            {selected.position_state === "arrived" ? (
              <Alert
                type="success"
                showIcon
                title="已实际到达（状态不回退）"
                description={selected.freshness_note}
              />
            ) : null}
            <Descriptions column={2} bordered size="small">
              <Descriptions.Item label="运单">
                {selected.shipment_ref_no}#{selected.leg_seq}（共 {selected.shipment_leg_count} 段）
              </Descriptions.Item>
              <Descriptions.Item label="承运商 / 方式">
                {selected.carrier} · {selected.mode}
              </Descriptions.Item>
              <Descriptions.Item label="路线">
                {selected.origin_code}（{selected.origin_kind}） → {selected.target_code}（
                {selected.target_kind}）
              </Descriptions.Item>
              <Descriptions.Item label="定位状态">
                {positionInfo(selected.position_state).label}
                {selected.stale ? "（stale）" : ""}
                {selected.gap ? " · 含定位断点" : ""}
              </Descriptions.Item>
              <Descriptions.Item label="计划出发">
                <DateTimeText value={selected.planned_at} />
              </Descriptions.Item>
              <Descriptions.Item label="预计到达 ETA">
                {selected.eta ? <DateTimeText value={selected.eta} /> : "—"}
              </Descriptions.Item>
              <Descriptions.Item label="实际到达">
                {selected.actual_at ? <DateTimeText value={selected.actual_at} /> : "未到达"}
              </Descriptions.Item>
              <Descriptions.Item label="最后定位">
                {selected.location ?? "无定位"}
              </Descriptions.Item>
              <Descriptions.Item label="定位时间">
                {selected.observed_at ? <DateTimeText value={selected.observed_at} /> : "—"}
              </Descriptions.Item>
              <Descriptions.Item label="最后可信坐标">
                {selected.current_lat !== undefined && selected.current_lon !== undefined
                  ? `${selected.current_lat}, ${selected.current_lon}`
                  : selected.position_state === "no_position"
                    ? "无固定位置"
                    : "未解析节点坐标（不编造）"}
              </Descriptions.Item>
              <Descriptions.Item label="新鲜度说明" span={2}>
                {selected.freshness_note}
              </Descriptions.Item>
              <Descriptions.Item label="内容摘要" span={2}>
                <code className="ns-digest">{selected.digest}</code>
              </Descriptions.Item>
            </Descriptions>

            {selected.gaps && selected.gaps.length > 0 ? (
              <section className="ns-card order-group-card" aria-label="无信号区间">
                <h2>无信号区间（定位断点）</h2>
                <Table<TrackingGap>
                  rowKey={(row) => `${row.from_at}-${row.to_at}`}
                  size="small"
                  pagination={false}
                  scroll={{ x: 560 }}
                  columns={gapColumns}
                  dataSource={selected.gaps}
                  aria-label="无信号区间表"
                />
              </section>
            ) : null}

            <section className="ns-card order-group-card" aria-label="运单里程碑">
              <h2>运单里程碑时间线（按发生时间，迟到旧消息不回退）</h2>
              <Table<TrackingMilestone>
                rowKey={(row) => row.id}
                size="small"
                pagination={false}
                scroll={{ x: 760 }}
                columns={milestoneColumns}
                dataSource={selected.milestones ?? []}
                aria-label="运单里程碑表"
                locale={{ emptyText: "尚无有效定位里程碑（不虚构当前位置）" }}
              />
            </section>
          </div>
        ) : null}
      </DetailDrawer>
    </>
  );
}
