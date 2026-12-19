import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, Button, Descriptions, Input, Modal, Select, Tag, message } from "antd";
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
import { EmptyState, ErrorState, LoadingState } from "../shared/States";

type TierRow = components["schemas"]["TiersRow"];
type TierPage = components["schemas"]["TiersRowPage"];
type SupplierRow = components["schemas"]["SuppliersRow"];

interface QueryFailure {
  ok: false;
  status: number;
  problem?: Problem;
}
interface QuerySuccess {
  ok: true;
  page: TierPage;
  status: number;
}

const CERT_LABELS: Record<string, string> = {
  valid: "认证有效",
  expired: "认证已过期",
  missing: "待核验",
};

const VERIFY_LABELS: Record<string, string> = {
  recorded: "已记录依据",
  pending_verification: "待核实",
};

export function TiersPage() {
  const api = useApi();
  const session = useSession();
  const queryClient = useQueryClient();
  const [messageApi, contextHolder] = message.useMessage();
  const canReadSuppliers = hasPermission(session.permissions, "suppliers.read");
  const canDocument = hasPermission(session.permissions, "tiers.document");

  const [draftSupplier, setDraftSupplier] = useState<string | undefined>(undefined);
  const [draftDepth, setDraftDepth] = useState<number>(2);
  const [applied, setApplied] = useState<{ supplier?: string; depth: number }>({ depth: 2 });
  const [cursors, setCursors] = useState<(string | undefined)[]>([undefined]);
  const [cursorIndex, setCursorIndex] = useState(0);

  const [selected, setSelected] = useState<TierRow | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [docOpen, setDocOpen] = useState(false);
  const [intentKey, setIntentKey] = useState("");
  const [evidenceId, setEvidenceId] = useState("");
  const [modalError, setModalError] = useState<{ status: number; problem?: Problem } | null>(null);

  const supplierQuery = useQuery({
    queryKey: listQueryKey({
      resource: "tier-suppliers",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: {},
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && canReadSuppliers),
    queryFn: async () => {
      const result = await api.get("/suppliers", { query: { limit: 100 } });
      return result.error || !result.data ? [] : (result.data.items as SupplierRow[]);
    },
  });
  const suppliers = supplierQuery.data ?? [];
  const supplierNames = useMemo(() => {
    const map: Record<string, string> = {};
    for (const supplier of suppliers) map[supplier.id] = `${supplier.name}（${supplier.legal_no}）`;
    return map;
  }, [suppliers]);

  const currentCursor = cursors[cursorIndex];
  const query = useQuery({
    queryKey: listQueryKey({
      resource: "tiers",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: applied,
      cursor: currentCursor ?? null,
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && session.status === "authenticated"),
    queryFn: async (): Promise<QuerySuccess | QueryFailure> => {
      const result = await api.get("/tiers", {
        query: {
          supplier_id: applied.supplier,
          depth: applied.depth,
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

  const openDocument = () => {
    setModalError(null);
    setIntentKey(createIntentKey());
    setEvidenceId("");
    setDocOpen(true);
  };

  const documentMutation = useMutation({
    mutationFn: async () =>
      api.post("/tiers/document", {
        body: {
          id: selected!.id,
          expected_version: selected!.row_ver,
          evidence_id: evidenceId.trim(),
        },
        idempotencyKey: intentKey,
      }),
    onSuccess: (result) => {
      if (result.error || !result.data) {
        setModalError({ status: result.status, problem: result.error });
        return;
      }
      void messageApi.success("已补录关系依据，标记为待核实");
      setDocOpen(false);
      setDrawerOpen(false);
      refresh();
    },
  });

  const supplierLabel = (id: string) => supplierNames[id] ?? `供应商 ${id.slice(0, 8)}`;

  const columns: ColumnsType<TierRow> = useMemo(
    () => [
      {
        title: "层级",
        dataIndex: "level",
        key: "level",
        width: 80,
        render: (value: number | undefined) => (value ? `第 ${value} 层` : "—"),
      },
      {
        title: "上游供应商",
        dataIndex: "upstream_id",
        key: "upstream_id",
        width: 220,
        render: (value: string, row) => {
          if (row.unknown) return <Tag color="warning">未知上游（资料不足）</Tag>;
          return (
            <>
              {supplierLabel(value)}{" "}
              {row.shared_upstream ? <Tag color="warning">共享上游</Tag> : null}
            </>
          );
        },
      },
      {
        title: "下游供应商",
        dataIndex: "downstream_id",
        key: "downstream_id",
        width: 200,
        render: (value: string) => supplierLabel(value),
      },
      {
        title: "上游认证",
        dataIndex: "cert_status",
        key: "cert_status",
        width: 130,
        render: (value: string | undefined, row) =>
          row.unknown ? (
            "—"
          ) : (
            <Tag color={value === "valid" ? "success" : value === "expired" ? "error" : "default"}>
              {CERT_LABELS[value ?? "missing"] ?? value}
            </Tag>
          ),
      },
      {
        title: "认证到期",
        dataIndex: "expires",
        key: "expires",
        width: 120,
        render: (value?: string) => value ?? "待核验",
      },
      {
        title: "依据状态",
        dataIndex: "verification_state",
        key: "verification_state",
        width: 130,
        render: (value: string | undefined, row) =>
          row.unknown ? "—" : <Tag>{VERIFY_LABELS[value ?? "recorded"] ?? value}</Tag>,
      },
    ],
    [supplierNames],
  );

  const busy = documentMutation.isPending;

  return (
    <>
      {contextHolder}
      <PageHeader
        objectName="多级供应链"
        objectCode="TIERS"
        title="多级供应链"
        subtitle="展开二级来源并标识共享上游集中风险；认证过期从可用替代来源排除；未知上游显示资料不足。"
        dataTime={pageData?.as_of ? new Date(pageData.as_of).toLocaleString("zh-CN") : "待核验"}
        scope={session.orgId ? orgLabel(session.orgId) : "当前授权组织"}
        snapshot={pageData?.snapshot_id ?? "实时"}
        actions={<Button onClick={refresh}>刷新</Button>}
      />

      <FilterBar
        onSubmit={() => {
          setApplied({ supplier: draftSupplier, depth: draftDepth });
          setCursors([undefined]);
          setCursorIndex(0);
        }}
        onReset={() => {
          setDraftSupplier(undefined);
          setDraftDepth(2);
          setApplied({ supplier: undefined, depth: 2 });
          setCursors([undefined]);
          setCursorIndex(0);
        }}
      >
        <FilterField label="下游供应商" htmlFor="tier-supplier-filter">
          <Select
            id="tier-supplier-filter"
            aria-label="下游供应商"
            allowClear
            showSearch
            optionFilterProp="label"
            value={draftSupplier}
            onChange={(value) => setDraftSupplier(value)}
            style={{ minWidth: 260 }}
            options={suppliers.map((s) => ({ value: s.id, label: `${s.name}（${s.legal_no}）` }))}
            placeholder="选择下游供应商展开上游"
          />
        </FilterField>
        <FilterField label="展开层级" htmlFor="tier-depth-filter">
          <Select
            id="tier-depth-filter"
            aria-label="展开层级"
            value={draftDepth}
            onChange={(value) => setDraftDepth(value)}
            style={{ minWidth: 120 }}
            options={[1, 2, 3, 4, 5].map((n) => ({ value: n, label: `深度 ${n}` }))}
          />
        </FilterField>
      </FilterBar>

      {query.isLoading ? <LoadingState label="正在加载供应关系" /> : null}
      {query.data && !query.data.ok ? (
        <ErrorState
          status={query.data.status}
          problem={query.data.problem}
          onRetry={() => void query.refetch()}
          onLogin={() => window.location.reload()}
        />
      ) : null}
      {query.data && query.data.ok ? (
        <DataTable<TierRow>
          ariaLabel="多级供应链关系列表"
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
          rowAriaLabel={(row) =>
            row.unknown
              ? `查看未知上游 ${row.downstream_id.slice(0, 8)}`
              : `查看供应关系 ${row.upstream_id.slice(0, 8)} 到 ${row.downstream_id.slice(0, 8)}`
          }
          mobileFields={[
            { key: "level", label: "层级", render: (row) => (row.level ? `第 ${row.level} 层` : "—") },
            {
              key: "upstream_id",
              label: "上游",
              render: (row) => (row.unknown ? "未知上游（资料不足）" : supplierLabel(row.upstream_id)),
            },
            { key: "downstream_id", label: "下游", render: (row) => supplierLabel(row.downstream_id) },
            {
              key: "cert_status",
              label: "认证",
              render: (row) => (row.unknown ? "—" : CERT_LABELS[row.cert_status ?? "missing"] ?? "待核验"),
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
              description="可选择下游供应商展开上游关系，或清除筛选查看全部关系。"
              onClear={() => {
                setDraftSupplier(undefined);
                setDraftDepth(2);
                setApplied({ supplier: undefined, depth: 2 });
                setCursors([undefined]);
                setCursorIndex(0);
              }}
            />
          }
        />
      ) : null}

      <DetailDrawer
        open={drawerOpen}
        title={selected ? (selected.unknown ? "未知上游提示" : "供应关系详情") : "供应关系详情"}
        onClose={() => setDrawerOpen(false)}
        ariaLabel="供应关系详情"
      >
        {selected ? (
          <div className="ns-detail-stack">
            {selected.unknown ? (
              <Alert
                type="warning"
                showIcon
                title="未知上游：资料不足"
                description={`供应商 ${supplierLabel(selected.downstream_id)} 的上游关系尚无已完成调查的依据，不得推断为无依赖，请补录调查依据。`}
              />
            ) : (
              <Descriptions column={1} bordered size="small">
                <Descriptions.Item label="层级">第 {selected.level ?? 1} 层</Descriptions.Item>
                <Descriptions.Item label="上游供应商">{supplierLabel(selected.upstream_id)}</Descriptions.Item>
                <Descriptions.Item label="下游供应商">{supplierLabel(selected.downstream_id)}</Descriptions.Item>
                <Descriptions.Item label="共享上游">
                  {selected.shared_upstream ? "是（潜在集中风险）" : "否"}
                </Descriptions.Item>
                <Descriptions.Item label="上游认证状态">
                  {CERT_LABELS[selected.cert_status ?? "missing"] ?? "待核验"}
                </Descriptions.Item>
                <Descriptions.Item label="认证到期">{selected.expires ?? "待核验"}</Descriptions.Item>
                <Descriptions.Item label="依据状态">
                  {VERIFY_LABELS[selected.verification_state ?? "recorded"] ?? "已记录依据"}
                </Descriptions.Item>
                <Descriptions.Item label="依据文件">{selected.evidence_id ?? "未关联文件"}</Descriptions.Item>
                <Descriptions.Item label="版本">{selected.row_ver}</Descriptions.Item>
                <Descriptions.Item label="内容摘要">
                  <code className="ns-digest">{selected.digest}</code>
                </Descriptions.Item>
              </Descriptions>
            )}
            {selected.cert_status === "expired" ? (
              <Alert
                type="warning"
                showIcon
                title="认证已过期，已从可用替代来源集合排除"
                description={`上游供应商认证已于 ${selected.expires} 到期，需重新认证或改用其他可用来源。`}
              />
            ) : null}
            {modalError ? <ErrorState status={modalError.status} problem={modalError.problem} /> : null}
            {canDocument && !selected.unknown ? (
              <Button type="primary" onClick={openDocument}>
                补录依据
              </Button>
            ) : null}
          </div>
        ) : null}
      </DetailDrawer>

      <Modal
        open={docOpen}
        title="补录供应关系依据"
        onCancel={() => setDocOpen(false)}
        footer={null}
        destroyOnHidden
      >
        <div className="ns-detail-stack">
          <Alert
            type="info"
            showIcon
            title="补录后标为待核实"
            description="必须引用已通过扫描的证据文件；补录只在审批前标记待核实，不直接确认二级关系成立。"
          />
          <FilterField label="证据文件 ID" htmlFor="tier-evidence-id">
            <Input
              id="tier-evidence-id"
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
            disabled={!evidenceId.trim()}
            onClick={() => documentMutation.mutate()}
          >
            提交依据
          </Button>
        </div>
      </Modal>
    </>
  );
}
