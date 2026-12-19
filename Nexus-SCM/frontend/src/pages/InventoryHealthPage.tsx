import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Alert, Descriptions, Input, Select, Tag } from "antd";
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

type HealthRow = components["schemas"]["InventoryHealthRow"];
type HealthPage = components["schemas"]["InventoryHealthRowPage"];

const SITE_LABELS: Record<string, string> = {
  "00000000-0000-0000-0000-000000000040": "苏州仓",
  "00000000-0000-0000-0000-000000000041": "上海仓",
};
const MATERIAL_LABELS: Record<string, string> = {
  "00000000-0000-0000-0000-000000000031": "MCU-3201",
};
const HEALTH_LABELS: Record<string, string> = {
  critical: "严重紧缺",
  shortage: "紧缺",
  overstock: "积压",
  stagnant: "呆滞",
  healthy: "健康",
};
const HEALTH_COLORS: Record<string, string> = {
  critical: "error",
  shortage: "warning",
  overstock: "default",
  stagnant: "default",
  healthy: "success",
};

interface QueryFailure {
  ok: false;
  status: number;
  problem?: Problem;
}
interface QuerySuccess {
  ok: true;
  page: HealthPage;
  status: number;
}

function siteLabel(id: string): string {
  return SITE_LABELS[id] ?? `仓库 ${id.slice(0, 8)}`;
}
function materialLabel(id: string): string {
  return MATERIAL_LABELS[id] ?? `物料 ${id.slice(0, 8)}`;
}

export function InventoryHealthPage() {
  const api = useApi();
  const session = useSession();
  const [draftHealth, setDraftHealth] = useState<string | undefined>(undefined);
  const [draftMaterial, setDraftMaterial] = useState("");
  const [applied, setApplied] = useState<{ health?: string; materialId: string }>({ materialId: "" });
  const [cursors, setCursors] = useState<(string | undefined)[]>([undefined]);
  const [cursorIndex, setCursorIndex] = useState(0);
  const [selected, setSelected] = useState<HealthRow | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);

  const currentCursor = cursors[cursorIndex];
  const query = useQuery({
    queryKey: listQueryKey({
      resource: "inventory-health",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: applied,
      cursor: currentCursor ?? null,
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && session.status === "authenticated"),
    queryFn: async (): Promise<QuerySuccess | QueryFailure> => {
      const result = await api.get("/inventory-health", {
        query: {
          health: applied.health,
          material_id: applied.materialId.trim() || undefined,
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
  const counts = useMemo(() => {
    const result = { critical: 0, shortage: 0, overstock: 0, stagnant: 0, healthy: 0 };
    for (const row of rows) {
      const key = (row as HealthRow & { health?: string }).health ?? "healthy";
      if (key in result) {
        result[key as keyof typeof result] += 1;
      }
    }
    return result;
  }, [rows]);

  const columns: ColumnsType<HealthRow> = useMemo(
    () => [
      {
        title: "健康状态",
        key: "health",
        width: 120,
        render: (_: unknown, row) => {
          const value = (row as HealthRow & { health?: string }).health ?? "healthy";
          return <Tag color={HEALTH_COLORS[value] ?? "default"}>{HEALTH_LABELS[value] ?? value}</Tag>;
        },
      },
      {
        title: "仓库",
        dataIndex: "site_id",
        key: "site_id",
        width: 120,
        render: (value: string) => siteLabel(value),
      },
      {
        title: "物料",
        dataIndex: "material_id",
        key: "material_id",
        width: 130,
        render: (value: string) => materialLabel(value),
      },
      {
        title: "安全量",
        dataIndex: "safety_qty",
        key: "safety_qty",
        width: 100,
        align: "right",
        render: (value: string) => `${value} 件`,
      },
      {
        title: "日耗",
        dataIndex: "daily",
        key: "daily",
        width: 100,
        align: "right",
        render: (value: string) => `${value} 件/天`,
      },
      {
        title: "覆盖天数",
        dataIndex: "coverage",
        key: "coverage",
        width: 120,
        align: "right",
        render: (value?: string) => (value !== undefined ? `${value} 天` : "不适用（日耗为零）"),
      },
      {
        title: "周转天数",
        dataIndex: "turnover_days",
        key: "turnover_days",
        width: 110,
        align: "right",
        render: (value?: string) => (value !== undefined ? `${value} 天` : "待核验"),
      },
      {
        title: "安全差额",
        dataIndex: "safety_gap",
        key: "safety_gap",
        width: 110,
        align: "right",
      },
      {
        title: "物理缺口",
        dataIndex: "physical_gap",
        key: "physical_gap",
        width: 110,
        align: "right",
      },
      {
        title: "效期剩余",
        key: "expiry",
        width: 140,
        render: (_: unknown, row) => {
          const days = (row as HealthRow & { days_to_expiry?: number }).days_to_expiry;
          if (days === undefined) return "待核验";
          return days < 0 ? `已过期 ${Math.abs(days)} 天` : `剩余 ${days} 天`;
        },
      },
    ],
    [],
  );

  return (
    <>
      <PageHeader
        objectName="库存健康"
        objectCode="INVENTORY-HEALTH"
        title="库存健康"
        subtitle="按覆盖天数、安全量、效期与呆滞规则分类；日耗为零不做除法；安全差额与物理缺口分列。"
        dataTime={pageData?.as_of ? new Date(pageData.as_of).toLocaleString("zh-CN") : "待核验"}
        scope={session.orgId ? orgLabel(session.orgId) : "当前授权组织"}
        snapshot={pageData?.snapshot_id ?? "实时"}
      />

      <div className="ns-grid" aria-label="库存健康汇总">
        <MetricCard title="严重紧缺 / 紧缺">
          <MetricValue value={counts.critical + counts.shortage} unit="项" kind="quantity" />
        </MetricCard>
        <MetricCard title="积压 / 呆滞">
          <MetricValue value={counts.overstock + counts.stagnant} unit="项" kind="quantity" />
        </MetricCard>
        <MetricCard title="健康">
          <MetricValue value={counts.healthy} unit="项" kind="quantity" />
        </MetricCard>
        <MetricCard title="当前列表">
          <MetricValue value={rows.length} unit="项" kind="quantity" />
        </MetricCard>
      </div>

      <FilterBar
        onSubmit={() => {
          setApplied({ health: draftHealth, materialId: draftMaterial });
          setCursors([undefined]);
          setCursorIndex(0);
        }}
        onReset={() => {
          setDraftHealth(undefined);
          setDraftMaterial("");
          setApplied({ health: undefined, materialId: "" });
          setCursors([undefined]);
          setCursorIndex(0);
        }}
      >
        <FilterField label="健康分类" htmlFor="health-filter">
          <Select
            id="health-filter"
            aria-label="健康分类"
            allowClear
            value={draftHealth}
            onChange={(value) => setDraftHealth(value)}
            style={{ minWidth: 160 }}
            options={Object.entries(HEALTH_LABELS).map(([value, label]) => ({ value, label }))}
          />
        </FilterField>
        <FilterField label="物料 ID" htmlFor="health-material-filter">
          <Input
            id="health-material-filter"
            name="material_id"
            value={draftMaterial}
            onChange={(event) => setDraftMaterial(event.target.value)}
            placeholder="物料 UUID（可选）"
            allowClear
          />
        </FilterField>
      </FilterBar>

      {query.isLoading ? <LoadingState label="正在加载库存健康" /> : null}
      {query.data && !query.data.ok ? (
        <ErrorState
          status={query.data.status}
          problem={query.data.problem}
          onRetry={() => void query.refetch()}
          onLogin={() => window.location.reload()}
        />
      ) : null}
      {query.data && query.data.ok ? (
        <DataTable<HealthRow>
          ariaLabel="库存健康列表"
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
          rowAriaLabel={(row) => `查看库存健康 ${materialLabel(row.material_id)} ${siteLabel(row.site_id)}`}
          mobileFields={[
            {
              key: "health",
              label: "健康",
              render: (row) => HEALTH_LABELS[(row as HealthRow & { health?: string }).health ?? "healthy"] ?? "健康",
            },
            { key: "material_id", label: "物料", render: (row) => materialLabel(row.material_id) },
            { key: "daily", label: "日耗", render: (row) => `${row.daily} 件/天` },
            {
              key: "coverage",
              label: "覆盖天数",
              render: (row) =>
                (row as HealthRow & { coverage?: string }).coverage !== undefined
                  ? `${(row as HealthRow & { coverage?: string }).coverage} 天`
                  : "不适用",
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
          emptyContent={
            <EmptyState
              title="当前条件下无记录"
              description="可清除健康分类或物料筛选后重试。"
              onClear={() => {
                setDraftHealth(undefined);
                setDraftMaterial("");
                setApplied({ health: undefined, materialId: "" });
                setCursors([undefined]);
                setCursorIndex(0);
              }}
            />
          }
        />
      ) : null}

      <DetailDrawer
        open={drawerOpen}
        title={selected ? `库存健康 ${materialLabel(selected.material_id)}` : "库存健康详情"}
        onClose={() => setDrawerOpen(false)}
        ariaLabel="库存健康详情"
      >
        {selected ? (
          <div className="ns-detail-stack">
            <Descriptions column={1} bordered size="small">
              <Descriptions.Item label="物料">{materialLabel(selected.material_id)}</Descriptions.Item>
              <Descriptions.Item label="仓库">{siteLabel(selected.site_id)}</Descriptions.Item>
              <Descriptions.Item label="健康状态">
                {HEALTH_LABELS[(selected as HealthRow & { health?: string }).health ?? "healthy"] ?? "健康"}
              </Descriptions.Item>
              <Descriptions.Item label="安全量">{selected.safety_qty} 件</Descriptions.Item>
              <Descriptions.Item label="日耗">{selected.daily} 件/天</Descriptions.Item>
              <Descriptions.Item label="覆盖天数">
                {(selected as HealthRow & { coverage?: string }).coverage !== undefined
                  ? `${(selected as HealthRow & { coverage?: string }).coverage} 天`
                  : "不适用（日耗为零，不除零）"}
              </Descriptions.Item>
              <Descriptions.Item label="安全差额">{selected.safety_gap} 件</Descriptions.Item>
              <Descriptions.Item label="物理缺口">{selected.physical_gap} 件</Descriptions.Item>
              <Descriptions.Item label="效期到期">{(selected as HealthRow & { expires?: string }).expires ?? "待核验"}</Descriptions.Item>
              <Descriptions.Item label="剩余有效天数">
                {(selected as HealthRow & { days_to_expiry?: number }).days_to_expiry ?? "待核验"}
              </Descriptions.Item>
              <Descriptions.Item label="最后消耗">
                {(selected as HealthRow & { last_consumed_at?: string }).last_consumed_at ? (
                  <DateTimeText value={(selected as HealthRow & { last_consumed_at?: string }).last_consumed_at} />
                ) : (
                  "无消耗记录"
                )}
              </Descriptions.Item>
              <Descriptions.Item label="判断依据">{selected.basis ?? "待核验"}</Descriptions.Item>
              <Descriptions.Item label="内容摘要">
                <code className="ns-digest">{selected.digest}</code>
              </Descriptions.Item>
            </Descriptions>
            {selected.daily === "0" ? (
              <Alert
                type="warning"
                showIcon
                title="日耗为零，已进入呆滞/积压核查"
                description="覆盖天数不执行除法；长期无消耗物料进入呆滞核查并保留最后消耗时间。"
              />
            ) : null}
            {((selected as HealthRow & { days_to_expiry?: number }).days_to_expiry ?? 999) <= 30 ? (
              <Alert
                type="warning"
                showIcon
                title="效期预警"
                description={`剩余有效天数 ${(selected as HealthRow & { days_to_expiry?: number }).days_to_expiry} 天，请按节点日期安排使用或处理。`}
              />
            ) : null}
          </div>
        ) : null}
      </DetailDrawer>
    </>
  );
}
