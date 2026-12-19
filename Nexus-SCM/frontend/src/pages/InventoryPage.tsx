import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router";
import { Alert, Button, Descriptions, Input, Modal, Tag, message } from "antd";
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
import { DateTimeText, MetricCard, MetricValue } from "../shared/Metric";
import { EmptyState, ErrorState, LoadingState } from "../shared/States";

type InventoryRow = components["schemas"]["InventoryRow"];
type InventoryRowPage = components["schemas"]["InventoryRowPage"];

const SITE_LABELS: Record<string, string> = {
  "00000000-0000-0000-0000-000000000040": "苏州仓",
  "00000000-0000-0000-0000-000000000041": "上海仓",
};
const MATERIAL_LABELS: Record<string, string> = {
  "00000000-0000-0000-0000-000000000031": "MCU-3201",
};

interface QueryFailure {
  ok: false;
  status: number;
  problem?: Problem;
}
interface QuerySuccess {
  ok: true;
  page: InventoryRowPage;
  status: number;
}

function siteLabel(value: string): string {
  return SITE_LABELS[value] ?? `仓库 ${value.slice(0, 8)}`;
}

function materialLabel(value: string): string {
  return MATERIAL_LABELS[value] ?? `物料 ${value.slice(0, 8)}`;
}

function sumField(rows: InventoryRow[], field: "good" | "blocked" | "reserved" | "free" | "transit"): number {
  return rows.reduce((acc, row) => acc + Number(row[field]), 0);
}

export function InventoryPage() {
  const api = useApi();
  const session = useSession();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [messageApi, contextHolder] = message.useMessage();
  const canCorrect = hasPermission(session.permissions, "inventory.correct");

  const [draftLot, setDraftLot] = useState("");
  const [draftSite, setDraftSite] = useState("");
  const [applied, setApplied] = useState<{ lot: string; site: string }>({ lot: "", site: "" });
  const [cursors, setCursors] = useState<(string | undefined)[]>([undefined]);
  const [cursorIndex, setCursorIndex] = useState(0);

  const [selected, setSelected] = useState<InventoryRow | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [correctOpen, setCorrectOpen] = useState(false);
  const [intentKey, setIntentKey] = useState("");
  const [modalError, setModalError] = useState<{ status: number; problem?: Problem } | null>(null);
  const [delta, setDelta] = useState("");
  const [reason, setReason] = useState("");
  const [evidenceId, setEvidenceId] = useState("");
  const [lastJobId, setLastJobId] = useState<string | null>(null);

  const currentCursor = cursors[cursorIndex];
  const query = useQuery({
    queryKey: listQueryKey({
      resource: "inventory",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: applied,
      cursor: currentCursor ?? null,
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && session.status === "authenticated"),
    queryFn: async (): Promise<QuerySuccess | QueryFailure> => {
      const result = await api.get("/inventory", {
        query: {
          lot: applied.lot.trim() || undefined,
          site_id: applied.site.trim() || undefined,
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

  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: ["list"] });
    void query.refetch();
  };

  const openCorrect = () => {
    setModalError(null);
    setIntentKey(createIntentKey());
    setDelta("");
    setReason("");
    setEvidenceId("");
    setCorrectOpen(true);
  };

  const correctMutation = useMutation({
    mutationFn: async () =>
      api.post("/inventory/correct", {
        body: {
          id: selected!.id,
          expected_version: selected!.row_ver,
          delta: delta.trim(),
          reason: reason.trim(),
          evidence_id: evidenceId.trim(),
        },
        idempotencyKey: intentKey,
      }),
    onSuccess: (result) => {
      if (result.error || !result.data) {
        setModalError({ status: result.status, problem: result.error });
        return;
      }
      const jobId =
        result.data && typeof result.data === "object" && "job_id" in result.data
          ? String(result.data.job_id)
          : null;
      setLastJobId(jobId);
      void messageApi.success("更正申请已受理，仅生成待核实调整单，不直接修改库存");
      setCorrectOpen(false);
      setDrawerOpen(false);
      refresh();
    },
  });

  const columns: ColumnsType<InventoryRow> = useMemo(
    () => [
      {
        title: "仓库",
        dataIndex: "site_id",
        key: "site_id",
        width: 140,
        render: (value: string) => siteLabel(value),
      },
      {
        title: "物料",
        dataIndex: "material_id",
        key: "material_id",
        width: 140,
        render: (value: string) => materialLabel(value),
      },
      { title: "批次", dataIndex: "lot", key: "lot", width: 110 },
      {
        title: "现存",
        dataIndex: "good",
        key: "good",
        width: 110,
        align: "right",
        render: (value: string) => <MetricValue value={value} unit="件" kind="quantity" />,
      },
      {
        title: "冻结",
        dataIndex: "blocked",
        key: "blocked",
        width: 100,
        align: "right",
        render: (value: string) => <MetricValue value={value} unit="件" kind="quantity" />,
      },
      {
        title: "预留",
        dataIndex: "reserved",
        key: "reserved",
        width: 100,
        align: "right",
        render: (value: string) => <MetricValue value={value} unit="件" kind="quantity" />,
      },
      {
        title: "可用",
        dataIndex: "free",
        key: "free",
        width: 110,
        align: "right",
        render: (value: string) => (
          <span style={{ fontWeight: 700 }}>
            <MetricValue value={value} unit="件" kind="quantity" />
          </span>
        ),
      },
      {
        title: "在途",
        dataIndex: "transit",
        key: "transit",
        width: 110,
        align: "right",
        render: (value: string) => <MetricValue value={value} unit="件" kind="quantity" />,
      },
      {
        title: "流水",
        key: "journals",
        width: 80,
        align: "right",
        render: (_: unknown, row) => row.journals?.length ?? 0,
      },
    ],
    [],
  );

  const busy = correctMutation.isPending;
  const totals = {
    good: sumField(rows, "good"),
    blocked: sumField(rows, "blocked"),
    reserved: sumField(rows, "reserved"),
    free: sumField(rows, "free"),
    transit: sumField(rows, "transit"),
  };

  return (
    <>
      {contextHolder}
      <PageHeader
        objectName="库存批次"
        objectCode="INVENTORY"
        title="库存总览"
        subtitle="分列现存、冻结、预留、可用与在途；调拨在途只在来源仓列一次且不计入目标可用；更正值生成待核实调整单。"
        dataTime={pageData?.as_of ? new Date(pageData.as_of).toLocaleString("zh-CN") : "待核验"}
        scope={session.orgId ? orgLabel(session.orgId) : "当前授权组织"}
        snapshot={pageData?.snapshot_id ?? "实时"}
        actions={<Button onClick={refresh}>刷新</Button>}
      />

      <div className="ns-grid" aria-label="库存汇总">
        <MetricCard title="现存合计">
          <MetricValue value={totals.good} unit="件" kind="quantity" />
        </MetricCard>
        <MetricCard title="可用合计">
          <MetricValue value={totals.free} unit="件" kind="quantity" />
        </MetricCard>
        <MetricCard title="冻结 + 预留">
          <MetricValue value={totals.blocked + totals.reserved} unit="件" kind="quantity" />
        </MetricCard>
        <MetricCard title="在途合计（只计一次）">
          <MetricValue value={totals.transit} unit="件" kind="quantity" />
        </MetricCard>
      </div>

      <FilterBar
        onSubmit={() => {
          setApplied({ lot: draftLot, site: draftSite });
          setCursors([undefined]);
          setCursorIndex(0);
        }}
        onReset={() => {
          setDraftLot("");
          setDraftSite("");
          setApplied({ lot: "", site: "" });
          setCursors([undefined]);
          setCursorIndex(0);
        }}
      >
        <FilterField label="批次" htmlFor="inv-lot-filter">
          <Input
            id="inv-lot-filter"
            name="lot"
            value={draftLot}
            onChange={(event) => setDraftLot(event.target.value)}
            placeholder="例如 B120"
            allowClear
          />
        </FilterField>
        <FilterField label="仓库 ID" htmlFor="inv-site-filter">
          <Input
            id="inv-site-filter"
            name="site_id"
            value={draftSite}
            onChange={(event) => setDraftSite(event.target.value)}
            placeholder="仓库 UUID（可选）"
            allowClear
          />
        </FilterField>
      </FilterBar>

      {lastJobId ? (
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 12 }}
          title={`最近更正任务：${lastJobId}`}
          action={
            <Button size="small" onClick={() => navigate(`/jobs/${lastJobId}`)}>
              查看任务
            </Button>
          }
        />
      ) : null}

      {query.isLoading ? <LoadingState label="正在加载库存" /> : null}
      {query.data && !query.data.ok ? (
        <ErrorState
          status={query.data.status}
          problem={query.data.problem}
          onRetry={() => void query.refetch()}
          onLogin={() => window.location.reload()}
        />
      ) : null}
      {query.data && query.data.ok ? (
        <DataTable<InventoryRow>
          ariaLabel="库存批次列表"
          columns={columns}
          rows={rows}
          total={rows.length}
          page={1}
          pageSize={30}
          onPageChange={() => undefined}
          loading={query.isFetching}
          onRowActivate={(row) => {
            setModalError(null);
            setSelected(row);
            setDrawerOpen(true);
          }}
          rowAriaLabel={(row) => `查看库存 ${siteLabel(row.site_id)} ${row.lot}`}
          mobileFields={[
            { key: "site_id", label: "仓库", render: (row) => siteLabel(row.site_id) },
            { key: "lot", label: "批次", render: (row) => row.lot },
            { key: "good", label: "现存", render: (row) => `${row.good} 件` },
            { key: "free", label: "可用", render: (row) => `${row.free} 件` },
            { key: "transit", label: "在途", render: (row) => `${row.transit} 件` },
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
              description="可清除批次或仓库筛选后重试。"
              onClear={() => {
                setDraftLot("");
                setDraftSite("");
                setApplied({ lot: "", site: "" });
                setCursors([undefined]);
                setCursorIndex(0);
              }}
            />
          }
        />
      ) : null}

      <DetailDrawer
        open={drawerOpen}
        title={selected ? `库存 ${siteLabel(selected.site_id)} / ${selected.lot}` : "库存详情"}
        onClose={() => setDrawerOpen(false)}
        ariaLabel="库存详情"
      >
        {selected ? (
          <div className="ns-detail-stack">
            <Descriptions column={1} bordered size="small">
              <Descriptions.Item label="仓库">{siteLabel(selected.site_id)}</Descriptions.Item>
              <Descriptions.Item label="物料">{materialLabel(selected.material_id)}</Descriptions.Item>
              <Descriptions.Item label="批次">{selected.lot}</Descriptions.Item>
              <Descriptions.Item label="现存">{selected.good} 件</Descriptions.Item>
              <Descriptions.Item label="冻结">{selected.blocked} 件</Descriptions.Item>
              <Descriptions.Item label="预留">{selected.reserved} 件</Descriptions.Item>
              <Descriptions.Item label="可用">{selected.free} 件</Descriptions.Item>
              <Descriptions.Item label="在途（来源仓）">{selected.transit} 件</Descriptions.Item>
              <Descriptions.Item label="版本">{selected.row_ver}</Descriptions.Item>
              <Descriptions.Item label="内容摘要">
                <code className="ns-digest">{selected.digest}</code>
              </Descriptions.Item>
            </Descriptions>

            <section className="ns-card" aria-label="库存变动流水">
              <div className="ns-section-head">
                <h2>库存变动</h2>
                <span className="ns-hint">流水差额可与前后状态核对</span>
              </div>
              {selected.journals && selected.journals.length ? (
                <ul className="ns-evidence-list">
                  {selected.journals.map((journal) => (
                    <li key={journal.id} className="ns-evidence-item">
                      <div className="ns-evidence-head">
                        <strong>{journal.external}</strong>
                        <Tag color={Number(journal.delta) >= 0 ? "success" : "warning"}>
                          差额 {journal.delta}
                        </Tag>
                      </div>
                      <div className="ns-evidence-meta">
                        <span>之前：{journal.before_state}</span>
                        <span>之后：{journal.after_state}</span>
                        <span>
                          发生时间：<DateTimeText value={journal.occurred_at} />
                        </span>
                      </div>
                    </li>
                  ))}
                </ul>
              ) : (
                <p className="ns-hint">暂无库存流水</p>
              )}
            </section>

            {modalError ? <ErrorState status={modalError.status} problem={modalError.problem} /> : null}
            <div className="ns-approval-actions">
              {canCorrect ? (
                <Button type="primary" onClick={openCorrect}>
                  发起库存更正
                </Button>
              ) : (
                <Alert type="info" showIcon title="当前岗位仅可查看库存与流水" />
              )}
            </div>
          </div>
        ) : null}
      </DetailDrawer>

      <Modal
        open={correctOpen}
        title={selected ? `发起库存更正：${siteLabel(selected.site_id)} / ${selected.lot}` : "发起库存更正"}
        onCancel={() => setCorrectOpen(false)}
        footer={null}
        destroyOnHidden
      >
        <div className="ns-detail-stack">
          <Alert
            type="warning"
            showIcon
            title="仅生成待核实调整单"
            description="更正不会直接修改库存数量，只写入待核实调整流水，需附已通过扫描的证据文件。"
          />
          <FilterField label="更正差额（可正可负）" htmlFor="inv-delta">
            <Input
              id="inv-delta"
              name="delta"
              value={delta}
              onChange={(event) => setDelta(event.target.value)}
              placeholder="例如 -50"
            />
          </FilterField>
          <FilterField label="更正原因" htmlFor="inv-reason">
            <Input.TextArea
              id="inv-reason"
              name="reason"
              value={reason}
              onChange={(event) => setReason(event.target.value)}
              rows={3}
              maxLength={2000}
              placeholder="请填写更正原因"
            />
          </FilterField>
          <FilterField label="证据文件 ID" htmlFor="inv-evidence">
            <Input
              id="inv-evidence"
              name="evidence_id"
              value={evidenceId}
              onChange={(event) => setEvidenceId(event.target.value)}
              placeholder="已扫描通过的文件 UUID"
            />
          </FilterField>
          {modalError ? <ErrorState status={modalError.status} problem={modalError.problem} /> : null}
          <Button
            type="primary"
            loading={busy}
            disabled={!delta.trim() || !reason.trim() || !evidenceId.trim()}
            onClick={() => correctMutation.mutate()}
          >
            提交更正申请
          </Button>
        </div>
      </Modal>
    </>
  );
}
