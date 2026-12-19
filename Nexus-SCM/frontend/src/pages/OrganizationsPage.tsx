import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router";
import { Alert, Button, Descriptions, Input, Modal, Select, message } from "antd";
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
import { MetricValue } from "../shared/Metric";
import { EmptyState, ErrorState, LoadingState } from "../shared/States";

type OrgRow = components["schemas"]["OrganizationsRow"];
type OrgPage = components["schemas"]["OrganizationsRowPage"];
type PreviewResponse = {
  job_id: string;
  state: "queued";
  trace: string;
  preview: {
    preview_id: string;
    digest: string;
    org_id: string;
    parent_id: string;
    valid_from: string;
    expires_at: string;
    member_count: number;
    members: { person_id: string; identity_key: string }[];
    open_tasks: number;
    open_orders: number;
    descendant_count: number;
  };
};

interface QueryFailure {
  ok: false;
  status: number;
  problem?: Problem;
}
interface QuerySuccess {
  ok: true;
  page: OrgPage;
  status: number;
}

export function OrganizationsPage() {
  const api = useApi();
  const session = useSession();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [messageApi, contextHolder] = message.useMessage();
  const canCreate = hasPermission(session.permissions, "organizations.create");
  const canPreview = hasPermission(session.permissions, "organizations.preview");
  const canMove = hasPermission(session.permissions, "organizations.move");
  const canClose = hasPermission(session.permissions, "organizations.close");

  const [draftCode, setDraftCode] = useState("");
  const [appliedCode, setAppliedCode] = useState("");
  const [cursors, setCursors] = useState<(string | undefined)[]>([undefined]);
  const [cursorIndex, setCursorIndex] = useState(0);

  const [selected, setSelected] = useState<OrgRow | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [createOpen, setCreateOpen] = useState(false);
  const [previewOpen, setPreviewOpen] = useState(false);
  const [closeOpen, setCloseOpen] = useState(false);
  const [modalError, setModalError] = useState<{ status: number; problem?: Problem } | null>(null);
  const [intentKey, setIntentKey] = useState("");
  const [createParent, setCreateParent] = useState<string | undefined>(undefined);
  const [createLegal, setCreateLegal] = useState("");
  const [createCode, setCreateCode] = useState("");
  const [createZone, setCreateZone] = useState("Asia/Shanghai");
  const [createFrom, setCreateFrom] = useState("");
  const [moveParent, setMoveParent] = useState<string | undefined>(undefined);
  const [moveFrom, setMoveFrom] = useState("");
  const [preview, setPreview] = useState<PreviewResponse | null>(null);
  const [closeReason, setCloseReason] = useState("");
  const [lastJobId, setLastJobId] = useState<string | null>(null);

  const currentCursor = cursors[cursorIndex];
  const query = useQuery({
    queryKey: listQueryKey({
      resource: "organizations",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: { code: appliedCode },
      cursor: currentCursor ?? null,
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && session.status === "authenticated"),
    queryFn: async (): Promise<QuerySuccess | QueryFailure> => {
      const result = await api.get("/organizations", {
        query: {
          code: appliedCode.trim() || undefined,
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

  const codeById = useMemo(() => {
    const map: Record<string, string> = {};
    for (const row of rows) map[row.id] = row.code;
    map[session.orgId ?? ""] = orgLabel(session.orgId ?? "");
    return map;
  }, [rows, session.orgId]);

  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: ["list"] });
    void query.refetch();
  };

  const openCreate = () => {
    setModalError(null);
    setIntentKey(createIntentKey());
    setCreateParent(session.orgId ?? undefined);
    setCreateLegal("");
    setCreateCode("");
    setCreateZone("Asia/Shanghai");
    setCreateFrom(new Date().toISOString());
    setLastJobId(null);
    setCreateOpen(true);
  };

  const openPreview = () => {
    setModalError(null);
    setIntentKey(createIntentKey());
    setPreview(null);
    const candidates = rows.filter((row) => row.id !== selected?.id);
    setMoveParent(candidates[0]?.id);
    setMoveFrom(new Date().toISOString());
    setPreviewOpen(true);
  };

  const openClose = () => {
    setModalError(null);
    setIntentKey(createIntentKey());
    setCloseReason("");
    setCloseOpen(true);
  };

  const createMutation = useMutation({
    mutationFn: async () =>
      api.post("/organizations/create", {
        body: {
          parent_id: createParent!,
          legal_no: createLegal.trim(),
          code: createCode.trim(),
          zone: createZone.trim(),
          valid_from: createFrom.trim(),
        },
        idempotencyKey: intentKey,
      }),
    onSuccess: (result) => {
      if (result.error || !result.data) {
        setModalError({ status: result.status, problem: result.error });
        return;
      }
      void messageApi.success("组织已创建");
      setCreateOpen(false);
      refresh();
    },
  });

  const previewMutation = useMutation({
    mutationFn: async () =>
      api.post("/organizations/preview", {
        body: {
          id: selected!.id,
          expected_version: selected!.row_ver,
          parent_id: moveParent!,
          valid_from: moveFrom.trim(),
        },
        idempotencyKey: intentKey,
      }),
    onSuccess: (result) => {
      if (result.error || !result.data) {
        setModalError({ status: result.status, problem: result.error });
        setPreview(null);
        return;
      }
      setModalError(null);
      setPreview(result.data as unknown as PreviewResponse);
      refresh();
    },
  });

  const moveMutation = useMutation({
    mutationFn: async () =>
      api.post("/organizations/move", {
        body: {
          id: selected!.id,
          expected_version: selected!.row_ver,
          parent_id: moveParent!,
          valid_from: moveFrom.trim(),
          digest: preview!.preview.digest,
        },
        idempotencyKey: createIntentKey(),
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
      void messageApi.success("组织迁移已受理");
      setPreviewOpen(false);
      setDrawerOpen(false);
      refresh();
    },
  });

  const closeMutation = useMutation({
    mutationFn: async () =>
      api.post("/organizations/close", {
        body: {
          id: selected!.id,
          expected_version: selected!.row_ver,
          reason: closeReason.trim(),
        },
        idempotencyKey: intentKey,
      }),
    onSuccess: (result) => {
      if (result.error || !result.data) {
        setModalError({ status: result.status, problem: result.error });
        return;
      }
      void messageApi.success("组织已撤销");
      setCloseOpen(false);
      setDrawerOpen(false);
      refresh();
    },
  });

  const columns: ColumnsType<OrgRow> = useMemo(
    () => [
      { title: "组织编码", dataIndex: "code", key: "code", width: 150 },
      { title: "法人号", dataIndex: "legal_no", key: "legal_no", width: 190 },
      {
        title: "父级组织",
        dataIndex: "parent_id",
        key: "parent_id",
        width: 150,
        render: (value?: string) => (value ? codeById[value] ?? value.slice(0, 8) : "根组织"),
      },
      { title: "时区", dataIndex: "zone", key: "zone", width: 140 },
      {
        title: "成员数",
        dataIndex: "member_count",
        key: "member_count",
        align: "right",
        width: 100,
        render: (value: number) => <MetricValue value={value} kind="number" />,
      },
      {
        title: "迁移预览",
        dataIndex: "preview_id",
        key: "preview_id",
        width: 140,
        render: (value?: string) => (value ? <code>{value.slice(0, 8)}</code> : "无"),
      },
    ],
    [codeById],
  );

  const busy = previewMutation.isPending || moveMutation.isPending || closeMutation.isPending;

  return (
    <>
      {contextHolder}
      <PageHeader
        objectName="组织架构"
        objectCode="ORGANIZATIONS"
        title="组织架构"
        subtitle="组织变更前预览受影响成员和在途单据；禁止挂接到自身后代，原组织路径保留在审计中。"
        dataTime={pageData?.as_of ? new Date(pageData.as_of).toLocaleString("zh-CN") : "待核验"}
        scope={session.orgId ? orgLabel(session.orgId) : "当前授权组织"}
        snapshot={pageData?.snapshot_id ?? "实时"}
        actions={
          <>
            <Button onClick={refresh}>刷新</Button>
            {canCreate ? (
              <Button type="primary" onClick={openCreate}>
                新建组织
              </Button>
            ) : null}
          </>
        }
      />

      <FilterBar
        onSubmit={() => {
          setAppliedCode(draftCode);
          setCursors([undefined]);
          setCursorIndex(0);
        }}
        onReset={() => {
          setDraftCode("");
          setAppliedCode("");
          setCursors([undefined]);
          setCursorIndex(0);
        }}
      >
        <FilterField label="组织编码" htmlFor="org-code-filter">
          <Input
            id="org-code-filter"
            name="code"
            value={draftCode}
            onChange={(event) => setDraftCode(event.target.value)}
            placeholder="例如 EAST-CN"
            allowClear
          />
        </FilterField>
      </FilterBar>

      {lastJobId ? (
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 12 }}
          title={`最近迁移任务：${lastJobId}`}
          action={
            <Button size="small" onClick={() => navigate(`/jobs/${lastJobId}`)}>
              查看任务
            </Button>
          }
        />
      ) : null}

      {query.isLoading ? <LoadingState label="正在加载组织架构" /> : null}
      {query.data && !query.data.ok ? (
        <ErrorState
          status={query.data.status}
          problem={query.data.problem}
          onRetry={() => void query.refetch()}
          onLogin={() => window.location.reload()}
        />
      ) : null}
      {query.data && query.data.ok ? (
        <DataTable<OrgRow>
          ariaLabel="组织架构列表"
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
          rowAriaLabel={(row) => `查看组织 ${row.code}`}
          mobileFields={[
            { key: "code", label: "组织编码", render: (row) => row.code },
            { key: "legal_no", label: "法人号", render: (row) => row.legal_no },
            { key: "member_count", label: "成员数", render: (row) => row.member_count },
            {
              key: "parent_id",
              label: "父级组织",
              render: (row) => (row.parent_id ? codeById[row.parent_id] ?? row.parent_id.slice(0, 8) : "根组织"),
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
              description="可清除组织编码筛选后重试。"
              onClear={() => {
                setDraftCode("");
                setAppliedCode("");
                setCursors([undefined]);
                setCursorIndex(0);
              }}
            />
          }
        />
      ) : null}

      <DetailDrawer
        open={drawerOpen}
        title={selected ? `组织 ${selected.code}` : "组织详情"}
        onClose={() => setDrawerOpen(false)}
        ariaLabel="组织详情"
      >
        {selected ? (
          <div className="ns-detail-stack">
            <Descriptions column={1} bordered size="small">
              <Descriptions.Item label="组织编码">{selected.code}</Descriptions.Item>
              <Descriptions.Item label="法人号">{selected.legal_no}</Descriptions.Item>
              <Descriptions.Item label="父级组织">
                {selected.parent_id ? codeById[selected.parent_id] ?? selected.parent_id : "根组织"}
              </Descriptions.Item>
              <Descriptions.Item label="时区">{selected.zone}</Descriptions.Item>
              <Descriptions.Item label="成员数">{selected.member_count}</Descriptions.Item>
              <Descriptions.Item label="版本">{selected.row_ver}</Descriptions.Item>
              <Descriptions.Item label="内容摘要">
                <code className="ns-digest">{selected.digest}</code>
              </Descriptions.Item>
            </Descriptions>
            <div className="ns-approval-actions">
              {canPreview ? (
                <Button type="primary" onClick={openPreview}>
                  迁移预览
                </Button>
              ) : null}
              {canClose ? (
                <Button danger onClick={openClose}>
                  撤销组织
                </Button>
              ) : null}
            </div>
            {!canPreview && !canClose ? (
              <Alert type="info" showIcon title="当前岗位仅可查看组织架构" />
            ) : null}
          </div>
        ) : null}
      </DetailDrawer>

      <Modal
        open={createOpen}
        title="新建下级组织"
        onCancel={() => setCreateOpen(false)}
        footer={null}
        destroyOnHidden
      >
        <div className="ns-detail-stack">
          <FilterField label="上级组织" htmlFor="create-parent">
            <Select
              id="create-parent"
              aria-label="上级组织"
              value={createParent}
              onChange={(value) => setCreateParent(value)}
              options={rows.map((row) => ({ value: row.id, label: `${row.code}（${orgLabel(row.id)}）` }))}
              style={{ width: "100%" }}
            />
          </FilterField>
          <FilterField label="法人号" htmlFor="create-legal">
            <Input
              id="create-legal"
              name="legal_no"
              value={createLegal}
              onChange={(event) => setCreateLegal(event.target.value)}
              placeholder="统一社会信用代码或法人号"
            />
          </FilterField>
          <FilterField label="组织编码" htmlFor="create-code">
            <Input
              id="create-code"
              name="code"
              value={createCode}
              onChange={(event) => setCreateCode(event.target.value)}
              placeholder="例如 SOUTH-CN"
            />
          </FilterField>
          <FilterField label="时区" htmlFor="create-zone">
            <Input
              id="create-zone"
              name="zone"
              value={createZone}
              onChange={(event) => setCreateZone(event.target.value)}
            />
          </FilterField>
          <FilterField label="生效时间（ISO，含时区）" htmlFor="create-from">
            <Input
              id="create-from"
              name="valid_from"
              value={createFrom}
              onChange={(event) => setCreateFrom(event.target.value)}
            />
          </FilterField>
          {modalError ? <ErrorState status={modalError.status} problem={modalError.problem} /> : null}
          <Button
            type="primary"
            loading={createMutation.isPending}
            disabled={!createParent || !createLegal.trim() || !createCode.trim() || !createZone.trim() || !createFrom.trim()}
            onClick={() => createMutation.mutate()}
          >
            确认创建
          </Button>
        </div>
      </Modal>

      <Modal
        open={previewOpen}
        title={selected ? `迁移组织：${selected.code}` : "迁移组织"}
        onCancel={() => setPreviewOpen(false)}
        footer={null}
        width={600}
        destroyOnHidden
      >
        <div className="ns-detail-stack">
          <FilterField label="目标上级组织" htmlFor="move-parent">
            <Select
              id="move-parent"
              aria-label="目标上级组织"
              value={moveParent}
              onChange={(value) => {
                setMoveParent(value);
                setPreview(null);
              }}
              options={rows
                .filter((row) => row.id !== selected?.id)
                .map((row) => ({ value: row.id, label: row.code }))}
              style={{ width: "100%" }}
            />
          </FilterField>
          <FilterField label="生效时间（ISO，含时区）" htmlFor="move-from">
            <Input
              id="move-from"
              name="valid_from"
              value={moveFrom}
              onChange={(event) => {
                setMoveFrom(event.target.value);
                setPreview(null);
              }}
            />
          </FilterField>
          {preview ? (
            <section className="ns-card" aria-label="迁移预览结果">
              <h3 className="ns-subhead">迁移影响预览</h3>
              <p>受影响成员：{preview.preview.member_count} 人</p>
              <p>
                成员：
                {preview.preview.members.length
                  ? preview.preview.members.map((m) => m.identity_key).join("、")
                  : "无"}
              </p>
              <p>在途任务：{preview.preview.open_tasks} 项；未完成采购单：{preview.preview.open_orders} 项</p>
              <p>下级组织：{preview.preview.descendant_count} 个</p>
              <p>
                预览摘要：<code className="ns-digest">{preview.preview.digest}</code>
              </p>
              <p>有效期至：{new Date(preview.preview.expires_at).toLocaleString("zh-CN")}</p>
            </section>
          ) : null}
          {modalError ? <ErrorState status={modalError.status} problem={modalError.problem} /> : null}
          <div className="ns-approval-actions">
            <Button
              loading={previewMutation.isPending}
              disabled={!moveParent || !moveFrom.trim()}
              onClick={() => previewMutation.mutate()}
            >
              生成迁移预览
            </Button>
            {canMove ? (
              <Button
                type="primary"
                loading={busy}
                disabled={!preview}
                onClick={() => moveMutation.mutate()}
              >
                确认迁移
              </Button>
            ) : null}
          </div>
        </div>
      </Modal>

      <Modal
        open={closeOpen}
        title={selected ? `撤销组织：${selected.code}` : "撤销组织"}
        onCancel={() => setCloseOpen(false)}
        footer={null}
        destroyOnHidden
      >
        <div className="ns-detail-stack">
          <Alert
            type="warning"
            showIcon
            title="撤销前请完成成员与任务交接"
            description="仍有成员、下级组织或在途任务的组织不能撤销；撤销后有效截止时间写入组织记录。"
          />
          <FilterField label="撤销原因" htmlFor="org-close-reason">
            <Input.TextArea
              id="org-close-reason"
              name="reason"
              value={closeReason}
              onChange={(event) => setCloseReason(event.target.value)}
              rows={3}
              maxLength={2000}
              placeholder="请填写撤销原因"
            />
          </FilterField>
          {modalError ? <ErrorState status={modalError.status} problem={modalError.problem} /> : null}
          <Button
            type="primary"
            danger
            loading={busy}
            disabled={!closeReason.trim()}
            onClick={() => closeMutation.mutate()}
          >
            确认撤销
          </Button>
        </div>
      </Modal>
    </>
  );
}
