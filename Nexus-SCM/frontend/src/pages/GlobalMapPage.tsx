import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Alert, Button, Descriptions, Modal, Select, Table, Tag, message } from "antd";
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

type MapRow = components["schemas"]["MapRow"];
type MapPageData = components["schemas"]["MapRowPage"];
type MapRoute = components["schemas"]["MapRoute"] & { id: string };
type MapCluster = components["schemas"]["MapCluster"];
type MapUnlocated = components["schemas"]["MapUnlocated"];
type MapRouteWaybill = components["schemas"]["MapRouteWaybill"];
type MapFileBrief = components["schemas"]["MapFileBrief"];

interface QueryFailure {
  ok: false;
  status: number;
  problem?: Problem;
}
interface QuerySuccess {
  ok: true;
  page: MapPageData;
  status: number;
}

const LEVEL_LABELS: Record<number, { label: string; color: string }> = {
  1: { label: "低危", color: "default" },
  2: { label: "中危", color: "blue" },
  3: { label: "高危", color: "orange" },
  4: { label: "严重", color: "red" },
};

function levelInfo(level?: number): { label: string; color: string } {
  return LEVEL_LABELS[level ?? 0] ?? { label: "—", color: "default" };
}

export function GlobalMapPage() {
  const api = useApi();
  const session = useSession();
  const [messageApi, contextHolder] = message.useMessage();
  const canImport = hasPermission(session.permissions, "map.import-nodes");

  const [draftLevel, setDraftLevel] = useState<number | undefined>(undefined);
  const [draftRegion, setDraftRegion] = useState<string | undefined>(undefined);
  const [draftZoom, setDraftZoom] = useState("4");
  const [applied, setApplied] = useState<{
    level?: number;
    region?: string;
    zoom: string;
  }>({ zoom: "4" });
  const [refreshSeq, setRefreshSeq] = useState(0);
  const [selectedRoute, setSelectedRoute] = useState<MapRoute | null>(null);
  const [routeOpen, setRouteOpen] = useState(false);
  const [selectedNode, setSelectedNode] = useState<MapRow | null>(null);
  const [nodeOpen, setNodeOpen] = useState(false);

  const [importOpen, setImportOpen] = useState(false);
  const [importFile, setImportFile] = useState<string | undefined>(undefined);
  const [importError, setImportError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const query = useQuery({
    queryKey: listQueryKey({
      resource: "map",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: { ...applied, refresh: refreshSeq },
      cursor: null,
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && session.status === "authenticated"),
    queryFn: async (): Promise<QuerySuccess | QueryFailure> => {
      const result = await api.get("/map", {
        query: {
          level: applied.level,
          region: applied.region,
          zoom: Number(applied.zoom),
        },
      });
      if (result.error || !result.data) {
        return { ok: false, status: result.status, problem: result.error };
      }
      return { ok: true, page: result.data, status: result.status };
    },
  });

  const pageData = query.data?.ok ? query.data.page : null;
  const nodes = useMemo(() => pageData?.items ?? [], [pageData]);
  const routes = useMemo<MapRoute[]>(
    () => (pageData?.routes ?? []).map((route) => ({ ...route, id: route.route_key })),
    [pageData],
  );
  const clusters = useMemo(() => pageData?.clusters ?? [], [pageData]);
  const unlocated = useMemo(() => pageData?.unlocated ?? [], [pageData]);
  const summary = pageData?.summary ?? null;
  const regions = useMemo(() => pageData?.regions ?? [], [pageData]);
  const files = useMemo(() => pageData?.files ?? [], [pageData]);

  const mapProjection = useMemo(() => {
    const coords: { lat: number; lon: number }[] = [];
    for (const node of nodes) {
      if (node.lat !== undefined && node.lon !== undefined) {
        coords.push({ lat: Number(node.lat), lon: Number(node.lon) });
      }
    }
    for (const route of routes) {
      if (route.origin_lat !== undefined && route.origin_lon !== undefined) {
        coords.push({ lat: Number(route.origin_lat), lon: Number(route.origin_lon) });
      }
      if (route.target_lat !== undefined && route.target_lon !== undefined) {
        coords.push({ lat: Number(route.target_lat), lon: Number(route.target_lon) });
      }
    }
    if (coords.length === 0) return null;
    const lats = coords.map((p) => p.lat);
    const lons = coords.map((p) => p.lon);
    let minLat = Math.min(...lats);
    let maxLat = Math.max(...lats);
    let minLon = Math.min(...lons);
    let maxLon = Math.max(...lons);
    if (maxLat - minLat < 0.5) {
      minLat -= 0.25;
      maxLat += 0.25;
    }
    if (maxLon - minLon < 0.5) {
      minLon -= 0.25;
      maxLon += 0.25;
    }
    const width = 860;
    const height = 360;
    const padding = 52;
    return {
      width,
      height,
      project: (lat: number, lon: number) => ({
        x: padding + ((lon - minLon) / (maxLon - minLon)) * (width - padding * 2),
        y: height - padding - ((lat - minLat) / (maxLat - minLat)) * (height - padding * 2),
      }),
    };
  }, [nodes, routes]);

  const plottedClusters = useMemo(() => {
    if (!mapProjection) return [];
    const placed: { x: number; y: number }[] = [];
    return clusters.map((cluster) => {
      const point = mapProjection.project(Number(cluster.lat), Number(cluster.lon));
      let offset = 0;
      for (const previous of placed) {
        if (Math.abs(previous.x - point.x) < 28 && Math.abs(previous.y - point.y) < 18) {
          offset += 1;
        }
      }
      placed.push(point);
      return { cluster, point, offset };
    });
  }, [clusters, mapProjection]);

  const openImport = () => {
    setImportFile(undefined);
    setImportError(null);
    setImportOpen(true);
  };

  const handleImport = async () => {
    if (!importFile) {
      setImportError("请选择节点清单文件");
      return;
    }
    setBusy(true);
    setImportError(null);
    try {
      const result = await api.post("/map/import-nodes", {
        body: { file_id: importFile },
        idempotencyKey: createIntentKey(),
      });
      if (result.error || !result.data) {
        setImportError(result.error?.message ?? `导入失败（${result.status}）`);
        return;
      }
      const job = await api.get("/jobs/{job_id}", { path: { job_id: result.data.job_id } });
      if (!job.data) {
        setImportError(job.error?.message ?? `任务状态查询失败（${job.status}）`);
        return;
      }
      const state = (job.data as unknown as { state: string }).state;
      if (state === "failed") {
        setImportError("节点导入任务失败，请检查文件后重试");
        return;
      }
      setImportOpen(false);
      setRefreshSeq((value) => value + 1);
      await query.refetch();
      messageApi.success("节点清单已导入；无坐标节点转入未定位列表并仍计入授权范围汇总");
    } catch (error) {
      setImportError(error instanceof Error ? error.message : "导入失败，请稍后重试");
    } finally {
      setBusy(false);
    }
  };

  const nodeColumns: ColumnsType<MapRow> = useMemo(
    () => [
      {
        title: "节点",
        key: "node",
        width: 190,
        render: (_: unknown, row) => (
          <div>
            <div>{row.code}</div>
            <div className="indicator-hint">
              {row.kind} · {row.zone ?? "—"}
            </div>
          </div>
        ),
      },
      {
        title: "地域 / 坐标",
        key: "location",
        width: 170,
        render: (_: unknown, row) =>
          row.located ? (
            <div>
              <div>{row.region ?? "—"}</div>
              <div className="indicator-hint">
                {row.lat}, {row.lon}
              </div>
            </div>
          ) : (
            <Tag color="warning">未定位（坐标缺失）</Tag>
          ),
      },
      {
        title: "风险等级",
        key: "level",
        width: 95,
        render: (_: unknown, row) => {
          const info = levelInfo(row.level);
          return <Tag color={info.color}>{info.label}</Tag>;
        },
      },
      {
        title: "线路 / 运单 / 风险",
        key: "counts",
        width: 145,
        render: (_: unknown, row) =>
          `${row.leg_count ?? 0} / ${row.waybill_count ?? 0} / ${row.risk_count ?? 0}`,
      },
    ],
    [],
  );

  const clusterColumns: ColumnsType<MapCluster> = useMemo(
    () => [
      {
        title: "聚合点",
        key: "cluster",
        width: 160,
        render: (_: unknown, row) => `${row.cluster_id}（${row.lat}, ${row.lon}）`,
      },
      { title: "节点数", dataIndex: "node_count", key: "node_count", width: 80 },
      {
        title: "节点身份与独立计数",
        key: "members",
        render: (_: unknown, row) => (
          <div>
            {row.members.map((member) => (
              <div key={member.site_id}>
                <strong>{member.code}</strong>（{member.kind} · 等级 {member.level} · 线路{" "}
                {member.leg_count} · 运单 {member.waybill_count} · 风险 {member.risk_count}）
              </div>
            ))}
          </div>
        ),
      },
    ],
    [],
  );

  const routeColumns: ColumnsType<MapRoute> = useMemo(
    () => [
      {
        title: "线路",
        key: "route",
        width: 185,
        render: (_: unknown, row) => (
          <div>
            <div>
              {row.origin_code} → {row.target_code}
            </div>
            <div className="indicator-hint">
              {row.origin_kind} → {row.target_kind}
            </div>
          </div>
        ),
      },
      {
        title: "地域",
        key: "region",
        width: 120,
        render: (_: unknown, row) =>
          `${row.origin_region ?? "—"} → ${row.target_region ?? "—"}`,
      },
      {
        title: "等级",
        key: "level",
        width: 86,
        render: (_: unknown, row) => {
          const info = levelInfo(row.level);
          return <Tag color={info.color}>{info.label}</Tag>;
        },
      },
      {
        title: "运单（在途/过期）",
        key: "waybills",
        width: 145,
        render: (_: unknown, row) =>
          `${row.waybill_count}（${row.in_transit_count}/${row.stale_count}）`,
      },
      {
        title: "末次采集时间",
        key: "last",
        width: 155,
        render: (_: unknown, row) => {
          const first = row.waybills[0];
          return first ? <DateTimeText value={first.last_collected_at} /> : "—";
        },
      },
    ],
    [],
  );

  const waybillColumns: ColumnsType<MapRouteWaybill> = useMemo(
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
        title: "状态",
        key: "status",
        width: 100,
        render: (_: unknown, row) =>
          row.status === "arrived" ? <Tag color="success">已到达</Tag> : <Tag color="blue">在途</Tag>,
      },
      {
        title: "末次位置 / 采集时间",
        key: "last",
        width: 210,
        render: (_: unknown, row) => (
          <div>
            <div>
              {row.last_location}（{row.position_source}）
            </div>
            <div className="indicator-hint">
              <DateTimeText value={row.last_collected_at} />
            </div>
          </div>
        ),
      },
      {
        title: "定位状态",
        key: "stale",
        width: 110,
        render: (_: unknown, row) =>
          row.stale ? <Tag color="warning">定位过期</Tag> : <Tag color="success">正常</Tag>,
      },
    ],
    [],
  );

  const unlocatedColumns: ColumnsType<MapUnlocated> = useMemo(
    () => [
      { title: "节点编码", dataIndex: "code", key: "code", width: 180 },
      { title: "类型", dataIndex: "kind", key: "kind", width: 90 },
      { title: "时区", dataIndex: "zone", key: "zone", width: 140 },
      {
        title: "等级",
        dataIndex: "level",
        key: "level",
        width: 86,
        render: (value: number) => {
          const info = levelInfo(value);
          return <Tag color={info.color}>{info.label}</Tag>;
        },
      },
      { title: "说明", dataIndex: "reason", key: "reason" },
    ],
    [],
  );

  return (
    <>
      {contextHolder}
      <PageHeader
        objectName="全球地图"
        objectCode="MAP"
        title="全球地图"
        subtitle="按地域、层级和风险过滤供应与履约节点；点位、线路和列表共用同一筛选条件；坐标缺失节点转入未定位列表且仍计入授权范围汇总；低缩放聚合点可展开查看各节点身份与独立计数；定位过期仅显示末次位置及采集时间。"
        dataTime={pageData?.as_of ? new Date(pageData.as_of).toLocaleString("zh-CN") : "待核验"}
        scope={session.orgId ? orgLabel(session.orgId) : "当前授权组织"}
        snapshot={pageData?.snapshot_id ? `${pageData.snapshot_id.slice(0, 8)}…` : "未发布"}
        actions={
          canImport ? (
            <Button type="primary" onClick={openImport}>
              导入节点
            </Button>
          ) : null
        }
      />

      <FilterBar
        ariaLabel="全球地图筛选"
        onSubmit={() => {
          setApplied({ level: draftLevel, region: draftRegion, zoom: draftZoom });
          setRefreshSeq((value) => value + 1);
        }}
        onReset={() => {
          setDraftLevel(undefined);
          setDraftRegion(undefined);
          setDraftZoom("4");
          setApplied({ zoom: "4" });
          setRefreshSeq((value) => value + 1);
        }}
      >
        <FilterField label="风险等级" htmlFor="map-level">
          <Select
            id="map-level"
            aria-label="风险等级筛选"
            allowClear
            value={draftLevel}
            onChange={(value) => setDraftLevel(value)}
            placeholder="全部等级"
            style={{ minWidth: 130 }}
            options={Object.entries(LEVEL_LABELS).map(([value, info]) => ({
              value: Number(value),
              label: info.label,
            }))}
          />
        </FilterField>
        <FilterField label="地域" htmlFor="map-region">
          <Select
            id="map-region"
            aria-label="地域筛选"
            allowClear
            value={draftRegion}
            onChange={(value) => setDraftRegion(value)}
            placeholder="全部地域"
            style={{ minWidth: 150 }}
            options={regions.map((regionName) => ({ value: regionName, label: regionName }))}
          />
        </FilterField>
        <FilterField label="缩放级别" htmlFor="map-zoom">
          <Select
            id="map-zoom"
            aria-label="缩放级别"
            value={draftZoom}
            onChange={(value) => setDraftZoom(value)}
            style={{ minWidth: 160 }}
            options={[
              { value: "0", label: "0 · 聚合视图" },
              { value: "1", label: "1 · 低缩放" },
              { value: "2", label: "2 · 中缩放" },
              { value: "3", label: "3 · 高缩放" },
              { value: "4", label: "4 · 展开节点" },
            ]}
          />
        </FilterField>
      </FilterBar>

      {query.isLoading ? <LoadingState label="正在加载全球地图" /> : null}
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
          <div className="ns-grid" aria-label="全球地图汇总">
            <MetricCard title="授权节点总数 / 未定位">
              <span className="ns-metric-value">
                {summary?.node_count ?? nodes.length} / {summary?.unlocated_count ?? 0}
              </span>
            </MetricCard>
            <MetricCard title="已定位节点">
              <span className="ns-metric-value">{summary?.located_count ?? 0}</span>
            </MetricCard>
            <MetricCard title="线路 / 运单">
              <span className="ns-metric-value">
                {summary?.route_count ?? 0} / {summary?.waybill_count ?? 0}
              </span>
            </MetricCard>
            <MetricCard title="在途 / 定位过期">
              <span className="ns-metric-value">
                {summary?.in_transit_count ?? 0} / {summary?.stale_count ?? 0}
              </span>
            </MetricCard>
          </div>

          <Alert
            type="info"
            showIcon
            className="indicator-na-alert"
            title="地图口径与边界"
            description={
              summary?.note ??
              "坐标缺失节点转入未定位列表且仍计入授权范围汇总；定位过期仅显示末次位置及采集时间，不虚构当前位置。"
            }
          />

          <section className="ns-card order-group-card" aria-label="全球节点地图">
            <h2>全球节点与线路地图</h2>
            {mapProjection ? (
              <div className="tracking-map-wrap">
                <svg
                  viewBox={`0 0 ${mapProjection.width} ${mapProjection.height}`}
                  className="tracking-map"
                  role="img"
                  aria-label="全球节点与线路示意图"
                >
                  <rect
                    x="0"
                    y="0"
                    width={mapProjection.width}
                    height={mapProjection.height}
                    rx="12"
                    fill="#F4F7F8"
                  />
                  {routes.map((route) => {
                    if (
                      route.origin_lat === undefined ||
                      route.origin_lon === undefined ||
                      route.target_lat === undefined ||
                      route.target_lon === undefined
                    ) {
                      return null;
                    }
                    const from = mapProjection.project(
                      Number(route.origin_lat),
                      Number(route.origin_lon),
                    );
                    const to = mapProjection.project(
                      Number(route.target_lat),
                      Number(route.target_lon),
                    );
                    return (
                      <line
                        key={route.route_key}
                        x1={from.x}
                        y1={from.y}
                        x2={to.x}
                        y2={to.y}
                        stroke={route.stale_count > 0 ? "#D97706" : "#0E7C66"}
                        strokeWidth="2"
                        strokeDasharray={route.stale_count > 0 ? "5 4" : undefined}
                        opacity="0.75"
                      >
                        <title>
                          {route.origin_code} → {route.target_code}（运单 {route.waybill_count}）
                        </title>
                      </line>
                    );
                  })}
                  {plottedClusters.map(({ cluster, point, offset }) => {
                    if (cluster.node_count > 1) {
                      return (
                        <g key={cluster.cluster_id}>
                          <circle cx={point.x} cy={point.y} r="15" fill="#0F3D3E" opacity="0.85" />
                          <text
                            x={point.x}
                            y={point.y + 5}
                            textAnchor="middle"
                            fontSize="12"
                            fill="#fff"
                          >
                            {cluster.node_count}
                          </text>
                          <text
                            x={point.x + 18}
                            y={point.y + 4 + offset * 12}
                            fontSize="10"
                            fill="#0F172A"
                          >
                            {cluster.members.map((member) => member.code).join(" / ")}
                          </text>
                        </g>
                      );
                    }
                    const member = cluster.members[0];
                    return (
                      <g key={cluster.cluster_id}>
                        <rect
                          x={point.x - 6}
                          y={point.y - 6}
                          width="12"
                          height="12"
                          rx="3"
                          fill="#0F3D3E"
                        />
                        <text
                          x={point.x + 10}
                          y={point.y + 4 + offset * 12}
                          fontSize="10"
                          fill="#0F172A"
                        >
                          {member?.code}
                        </text>
                      </g>
                    );
                  })}
                </svg>
              </div>
            ) : (
              <EmptyState title="当前条件下无可定位节点" description="检查等级/地域筛选或导入带坐标节点。" />
            )}
          </section>

          <section className="ns-card order-group-card" aria-label="聚合点">
            <h2>聚合点（低缩放重叠节点展开显示节点身份及独立计数）</h2>
            <Table<MapCluster>
              rowKey="cluster_id"
              size="small"
              pagination={false}
              scroll={{ x: 760 }}
              columns={clusterColumns}
              dataSource={clusters}
              aria-label="聚合点表"
              locale={{ emptyText: "当前条件下无已定位节点" }}
            />
          </section>

          <section aria-label="线路列表">
            <h2 style={{ fontSize: 16 }}>线路与运单集合（点击线路查看起讫点及运单）</h2>
            {routes.length === 0 ? (
              <EmptyState title="当前条件下无线路" description="调整风险等级、地域或时间条件后重试。" />
            ) : (
              <DataTable<MapRoute>
                ariaLabel="地图线路列表"
                columns={routeColumns}
                rows={routes}
                total={routes.length}
                page={1}
                pageSize={30}
                onPageChange={() => undefined}
                loading={query.isFetching}
                onRowActivate={(row) => {
                  setSelectedRoute(row);
                  setRouteOpen(true);
                }}
                rowAriaLabel={(row) => `查看线路 ${row.origin_code}→${row.target_code}`}
                mobileFields={[
                  {
                    key: "route",
                    label: "线路",
                    render: (row) => `${row.origin_code} → ${row.target_code}`,
                  },
                  {
                    key: "waybills",
                    label: "运单（在途/过期）",
                    render: (row) =>
                      `${row.waybill_count}（${row.in_transit_count}/${row.stale_count}）`,
                  },
                  {
                    key: "level",
                    label: "等级",
                    render: (row) => levelInfo(row.level).label,
                  },
                ]}
              />
            )}
          </section>

          <section aria-label="节点列表">
            <h2 style={{ fontSize: 16 }}>授权节点列表（点位、线路与列表共用同一条件）</h2>
            <DataTable<MapRow>
              ariaLabel="全球地图节点列表"
              columns={nodeColumns}
              rows={nodes}
              total={nodes.length}
              page={1}
              pageSize={30}
              onPageChange={() => undefined}
              loading={query.isFetching}
              onRowActivate={(row) => {
                setSelectedNode(row);
                setNodeOpen(true);
              }}
              rowAriaLabel={(row) => `查看节点 ${row.code}`}
              mobileFields={[
                { key: "node", label: "节点", render: (row) => `${row.code} · ${row.kind}` },
                {
                  key: "region",
                  label: "地域 / 坐标",
                  render: (row) =>
                    row.located ? `${row.region ?? "—"} · ${row.lat}, ${row.lon}` : "未定位（坐标缺失）",
                },
                { key: "level", label: "风险等级", render: (row) => levelInfo(row.level).label },
                {
                  key: "counts",
                  label: "线路 / 运单 / 风险",
                  render: (row) =>
                    `${row.leg_count ?? 0} / ${row.waybill_count ?? 0} / ${row.risk_count ?? 0}`,
                },
              ]}
            />
          </section>

          <section className="ns-card order-group-card" aria-label="未定位节点">
            <h2>未定位节点（坐标缺失，仍计入授权范围汇总）</h2>
            <Table<MapUnlocated>
              rowKey="site_id"
              size="small"
              pagination={false}
              scroll={{ x: 660 }}
              columns={unlocatedColumns}
              dataSource={unlocated}
              aria-label="未定位节点表"
              locale={{ emptyText: "无未定位节点" }}
            />
          </section>
        </>
      ) : null}

      <DetailDrawer
        open={routeOpen}
        onClose={() => setRouteOpen(false)}
        width={780}
        title={
          selectedRoute
            ? `线路 ${selectedRoute.origin_code}→${selectedRoute.target_code}`
            : "线路详情"
        }
        ariaLabel="线路详情"
      >
        {selectedRoute ? (
          <div className="ns-detail-stack">
            {selectedRoute.stale_count > 0 ? (
              <Alert
                type="warning"
                showIcon
                title="存在定位过期运单：显示末次位置及采集时间，不虚构当前位置"
                description={`共 ${selectedRoute.stale_count} 条运单定位超过有效期，仅展示末次位置与采集时间。`}
              />
            ) : null}
            <Descriptions column={1} bordered size="small">
              <Descriptions.Item label="起点">
                {selectedRoute.origin_code}（{selectedRoute.origin_kind} ·{" "}
                {selectedRoute.origin_region ?? "—"}） · 坐标{" "}
                {selectedRoute.origin_lat !== undefined
                  ? `${selectedRoute.origin_lat}, ${selectedRoute.origin_lon}`
                  : "缺失"}
              </Descriptions.Item>
              <Descriptions.Item label="终点">
                {selectedRoute.target_code}（{selectedRoute.target_kind} ·{" "}
                {selectedRoute.target_region ?? "—"}） · 坐标{" "}
                {selectedRoute.target_lat !== undefined
                  ? `${selectedRoute.target_lat}, ${selectedRoute.target_lon}`
                  : "缺失"}
              </Descriptions.Item>
              <Descriptions.Item label="风险等级 / 运单计数">
                {levelInfo(selectedRoute.level).label} · 运单 {selectedRoute.waybill_count}（在途{" "}
                {selectedRoute.in_transit_count} / 定位过期 {selectedRoute.stale_count}）
              </Descriptions.Item>
            </Descriptions>
            <section className="ns-card order-group-card" aria-label="线路运单集合">
              <h2>运单集合</h2>
              <Table<MapRouteWaybill>
                rowKey="leg_id"
                size="small"
                pagination={false}
                scroll={{ x: 700 }}
                columns={waybillColumns}
                dataSource={selectedRoute.waybills}
                aria-label="运单集合表"
              />
            </section>
          </div>
        ) : null}
      </DetailDrawer>

      <DetailDrawer
        open={nodeOpen}
        onClose={() => setNodeOpen(false)}
        width={640}
        title={selectedNode ? `节点 ${selectedNode.code}` : "节点详情"}
        ariaLabel="节点详情"
      >
        {selectedNode ? (
          <div className="ns-detail-stack">
            {!selectedNode.located ? (
              <Alert
                type="warning"
                showIcon
                title="坐标缺失：转入未定位列表"
                description="该节点不显示在地图上，但仍计入授权范围汇总，不虚构坐标。"
              />
            ) : null}
            <Descriptions column={1} bordered size="small">
              <Descriptions.Item label="节点编码 / 类型">
                {selectedNode.code} · {selectedNode.kind}
              </Descriptions.Item>
              <Descriptions.Item label="时区 / 日历">
                {selectedNode.zone} / {selectedNode.calendar}
              </Descriptions.Item>
              <Descriptions.Item label="地域 / 坐标">
                {selectedNode.located
                  ? `${selectedNode.region ?? "—"} · ${selectedNode.lat}, ${selectedNode.lon}`
                  : "未定位（坐标缺失）"}
              </Descriptions.Item>
              <Descriptions.Item label="风险等级 / 风险数">
                {levelInfo(selectedNode.level).label} · {selectedNode.risk_count ?? 0}
              </Descriptions.Item>
              <Descriptions.Item label="关联风险指纹">
                {(selectedNode.risk_fingerprints ?? []).join("；") || "—"}
              </Descriptions.Item>
              <Descriptions.Item label="线路 / 在途 / 运单">
                {selectedNode.route_count ?? 0} 条线路 · {selectedNode.active_leg_count ?? 0} 在途 ·{" "}
                {selectedNode.waybill_count ?? 0} 运单
              </Descriptions.Item>
              <Descriptions.Item label="内容摘要">
                <code className="ns-digest">{selectedNode.digest}</code>
              </Descriptions.Item>
            </Descriptions>
          </div>
        ) : null}
      </DetailDrawer>

      <Modal
        open={importOpen}
        title="导入节点"
        onCancel={() => setImportOpen(false)}
        onOk={() => void handleImport()}
        okText="开始导入"
        cancelText="取消"
        confirmLoading={busy}
        destroyOnHidden
      >
        <div className="policy-form">
          {importError ? (
            <Alert type="error" showIcon title="导入失败" description={importError} />
          ) : null}
          <Alert
            type="info"
            showIcon
            title="导入节点清单（支持无坐标仓库）"
            description="CSV 列：节点编码、节点类型、时区、日历、纬度、经度；坐标成对且经纬度须在合法范围，无坐标节点转入未定位列表并仍计入授权范围汇总；整批校验失败零写入。"
          />
          <div className="policy-form-grid">
            <label htmlFor="map-import-file">节点清单文件</label>
            <Select
              id="map-import-file"
              aria-label="节点清单文件"
              showSearch
              optionFilterProp="label"
              value={importFile}
              onChange={(value) => setImportFile(value)}
              placeholder="选择 CSV 文件"
              options={files.map((file: MapFileBrief) => ({
                value: file.id,
                label: `${file.classification} · ${file.id.slice(-8)} · ${file.digest.slice(0, 8)}`,
              }))}
            />
          </div>
        </div>
      </Modal>
    </>
  );
}
