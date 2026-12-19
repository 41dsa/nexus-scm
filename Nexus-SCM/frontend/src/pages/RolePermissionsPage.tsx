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
import { StatusTag } from "../shared/StatusTag";
import { DateTimeText } from "../shared/Metric";
import { EmptyState, ErrorState, LoadingState } from "../shared/States";

type PermissionsRow = components["schemas"]["PermissionsRow"] & { valid_from?: string };
type PermissionsRowPage = components["schemas"]["PermissionsRowPage"];
type PreviewResponse = {
  job_id: string;
  state: "queued";
  trace: string;
  preview: {
    person_id: string;
    org_id: string;
    role_code: string;
    added_actions: string[];
    removed_actions: string[];
    added_fields: string[];
    removed_fields: string[];
    effective_actions: string[];
    separation_of_duty_warning?: string;
  };
};

interface QueryFailure {
  ok: false;
  status: number;
  problem?: Problem;
}
interface QuerySuccess {
  ok: true;
  page: PermissionsRowPage;
  status: number;
}

function splitLines(value: string): string[] {
  return value
    .split(/[\n,，]+/)
    .map((item) => item.trim())
    .filter(Boolean);
}

function rowStatus(row: PermissionsRow): string {
  const now = Date.now();
  if (row.valid_to && Date.parse(row.valid_to) <= now) return "revoked";
  if (row.valid_from && Date.parse(row.valid_from) > now) return "scheduled";
  return "active";
}

export function RolePermissionsPage() {
  const api = useApi();
  const session = useSession();
  const queryClient = useQueryClient();
  const [messageApi, contextHolder] = message.useMessage();
  const canGrant = hasPermission(session.permissions, "permissions.grant");
  const canPreview = hasPermission(session.permissions, "permissions.preview");
  const canRevoke = hasPermission(session.permissions, "permissions.revoke");

  const [draftRole, setDraftRole] = useState("");
  const [draftPerson, setDraftPerson] = useState("");
  const [applied, setApplied] = useState<{ role: string; person: string }>({ role: "", person: "" });
  const [cursors, setCursors] = useState<(string | undefined)[]>([undefined]);
  const [cursorIndex, setCursorIndex] = useState(0);

  const [selected, setSelected] = useState<PermissionsRow | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [grantOpen, setGrantOpen] = useState(false);
  const [previewOpen, setRevokeOpen] = useState(false);
  const [grantError, setGrantError] = useState<{ status: number; problem?: Problem } | null>(null);
  const [preview, setPreview] = useState<PreviewResponse | null>(null);
  const [revokeError, setRevokeError] = useState<{ status: number; problem?: Problem } | null>(null);
  const [intentKey, setIntentKey] = useState("");
  const [grantPerson, setGrantPerson] = useState("");
  const [grantOrg, setGrantOrg] = useState<string | undefined>(undefined);
  const [grantRole, setGrantRole] = useState("");
  const [grantActions, setGrantActions] = useState("");
  const [grantFields, setGrantFields] = useState("");
  const [grantFrom, setGrantFrom] = useState("");
  const [grantTo, setGrantTo] = useState("");
  const [revokeReason, setRevokeReason] = useState("");
  const [lastGrantId, setLastGrantId] = useState<string | null>(null);

  const currentCursor = cursors[cursorIndex];
  const query = useQuery({
    queryKey: listQueryKey({
      resource: "permissions",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: applied,
      cursor: currentCursor ?? null,
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && session.status === "authenticated"),
    queryFn: async (): Promise<QuerySuccess | QueryFailure> => {
      const result = await api.get("/permissions", {
        query: {
          role_code: applied.role.trim() || undefined,
          person_id: applied.person.trim() || undefined,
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
  const rows = (query.data?.ok ? query.data.page.items : []) as PermissionsRow[];
  const pageData = query.data?.ok ? query.data.page : null;

  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: ["list"] });
    void query.refetch();
  };

  const openGrant = () => {
    setGrantError(null);
    setPreview(null);
    setIntentKey(createIntentKey());
    setGrantPerson("");
    setGrantOrg(session.orgId ?? undefined);
    setGrantRole("");
    setGrantActions("");
    setGrantFields("");
    setGrantFrom(new Date().toISOString());
    setGrantTo("");
    setLastGrantId(null);
    setGrantOpen(true);
  };

  const previewMutation = useMutation({
    mutationFn: async () => {
      const result = await api.post("/permissions/preview", {
        body: {
          person_id: grantPerson.trim(),
          org_id: grantOrg ?? session.orgId ?? "",
          role_code: grantRole.trim(),
          actions: splitLines(grantActions),
          fields: splitLines(grantFields),
        },
        idempotencyKey: createIntentKey(),
      });
      return result;
    },
    onSuccess: (result) => {
      if (result.error || !result.data) {
        setGrantError({ status: result.status, problem: result.error });
        setPreview(null);
        return;
      }
      setGrantError(null);
      setPreview(result.data as unknown as PreviewResponse);
    },
  });

  const grantMutation = useMutation({
    mutationFn: async () => {
      const result = await api.post("/permissions/grant", {
        body: {
          person_id: grantPerson.trim(),
          org_id: grantOrg ?? session.orgId ?? "",
          role_code: grantRole.trim(),
          actions: splitLines(grantActions),
          fields: splitLines(grantFields),
          valid_from: grantFrom.trim(),
          ...(grantTo.trim() ? { valid_to: grantTo.trim() } : {}),
        },
        idempotencyKey: intentKey,
      });
      return result;
    },
    onSuccess: (result) => {
      if (result.error || !result.data) {
        setGrantError({ status: result.status, problem: result.error });
        return;
      }
      setLastGrantId(result.data && typeof result.data === "object" && "id" in result.data ? String(result.data.id) : null);
      void messageApi.success("授权已生效");
      setGrantOpen(false);
      refresh();
    },
  });

  const revokeMutation = useMutation({
    mutationFn: async () => {
      const result = await api.post("/permissions/revoke", {
        body: {
          id: selected!.id,
          expected_version: selected!.row_ver,
          reason: revokeReason.trim(),
        },
        idempotencyKey: createIntentKey(),
      });
      return result;
    },
    onSuccess: (result) => {
      if (result.error) {
        setRevokeError({ status: result.status, problem: result.error });
        return;
      }
      void messageApi.success("授权已撤销");
      setRevokeOpen(false);
      setDrawerOpen(false);
      refresh();
    },
  });

  const columns: ColumnsType<PermissionsRow> = useMemo(
    () => [
      { title: "岗位", dataIndex: "role_code", key: "role_code", width: 160 },
      {
        title: "人员",
        dataIndex: "person_id",
        key: "person_id",
        width: 140,
        render: (value: string) => value.slice(0, 8),
      },
      {
        title: "组织",
        dataIndex: "org_id",
        key: "org_id",
        width: 140,
        render: (value: string) => orgLabel(value),
      },
      {
        title: "动作",
        dataIndex: "actions",
        key: "actions",
        width: 220,
        render: (value: string[]) => (value.length ? value.slice(0, 4).map((a) => <Tag key={a}>{a}</Tag>) : "—"),
      },
      {
        title: "字段",
        dataIndex: "fields",
        key: "fields",
        width: 160,
        render: (value: string[]) => (value.length ? value.slice(0, 3).map((f) => <Tag key={f}>{f}</Tag>) : "—"),
      },
      {
        title: "生效",
        dataIndex: "valid_from",
        key: "valid_from",
        width: 210,
        render: (value?: string) => <DateTimeText value={value} fallback="待核验" />,
      },
      {
        title: "截止",
        dataIndex: "valid_to",
        key: "valid_to",
        width: 210,
        render: (value?: string) => (value ? <DateTimeText value={value} /> : "长期"),
      },
      {
        title: "状态",
        key: "status",
        width: 110,
        render: (_: unknown, row) => <StatusTag status={rowStatus(row)} />,
      },
    ],
    [],
  );

  const grantFormValid =
    grantPerson.trim() && grantRole.trim() && splitLines(grantActions).length > 0 && splitLines(grantFields).length > 0;
  const busy = previewMutation.isPending || grantMutation.isPending || revokeMutation.isPending;

  return (
    <>
      {contextHolder}
      <PageHeader
        objectName="角色权限"
        objectCode="PERMISSIONS"
        title="角色权限"
        subtitle="按组织授予动作与字段；动作取并集、字段取交集，显式拒绝优先；撤权下一次请求立即生效。"
        dataTime={pageData?.as_of ? new Date(pageData.as_of).toLocaleString("zh-CN") : "待核验"}
        scope={session.orgId ? orgLabel(session.orgId) : "当前授权组织"}
        snapshot={pageData?.snapshot_id ?? "实时"}
        actions={
          <>
            <Button onClick={refresh}>刷新</Button>
            {canGrant ? (
              <Button type="primary" onClick={openGrant}>
                授权
              </Button>
            ) : null}
          </>
        }
      />

      <FilterBar
        onSubmit={() => {
          setApplied({ role: draftRole, person: draftPerson });
          setCursors([undefined]);
          setCursorIndex(0);
        }}
        onReset={() => {
          setDraftRole("");
          setDraftPerson("");
          setApplied({ role: "", person: "" });
          setCursors([undefined]);
          setCursorIndex(0);
        }}
      >
        <FilterField label="岗位编码" htmlFor="perm-role-filter">
          <Input
            id="perm-role-filter"
            name="role_code"
            value={draftRole}
            onChange={(event) => setDraftRole(event.target.value)}
            placeholder="例如 purchase_manager"
            allowClear
          />
        </FilterField>
        <FilterField label="人员 ID" htmlFor="perm-person-filter">
          <Input
            id="perm-person-filter"
            name="person_id"
            value={draftPerson}
            onChange={(event) => setDraftPerson(event.target.value)}
            placeholder="人员 UUID"
            allowClear
          />
        </FilterField>
      </FilterBar>

      {lastGrantId ? (
        <Alert
          type="success"
          showIcon
          style={{ marginBottom: 12 }}
          title={`最近授权记录：${lastGrantId}`}
        />
      ) : null}

      {query.isLoading ? <LoadingState label="正在加载角色权限" /> : null}
      {query.data && !query.data.ok ? (
        <ErrorState
          status={query.data.status}
          problem={query.data.problem}
          onRetry={() => void query.refetch()}
          onLogin={() => window.location.reload()}
        />
      ) : null}
      {query.data && query.data.ok ? (
        <DataTable<PermissionsRow>
          ariaLabel="角色权限列表"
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
          rowAriaLabel={(row) => `查看授权 ${row.role_code}`}
          mobileFields={[
            { key: "role_code", label: "岗位", render: (row) => row.role_code },
            { key: "person_id", label: "人员", render: (row) => row.person_id.slice(0, 8) },
            { key: "org_id", label: "组织", render: (row) => orgLabel(row.org_id) },
            { key: "status", label: "状态", render: (row) => <StatusTag status={rowStatus(row)} /> },
            {
              key: "valid_to",
              label: "截止",
              render: (row) => (row.valid_to ? <DateTimeText value={row.valid_to} /> : "长期"),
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
              description="可清除筛选或调整岗位编码后重试。"
              onClear={() => {
                setDraftRole("");
                setDraftPerson("");
                setApplied({ role: "", person: "" });
                setCursors([undefined]);
                setCursorIndex(0);
              }}
            />
          }
        />
      ) : null}

      <DetailDrawer
        open={drawerOpen}
        title={selected ? `授权 ${selected.role_code}` : "授权详情"}
        onClose={() => setDrawerOpen(false)}
        ariaLabel="授权详情"
      >
        {selected ? (
          <div className="ns-detail-stack">
            <Descriptions column={1} bordered size="small">
              <Descriptions.Item label="记录编号">{selected.id}</Descriptions.Item>
              <Descriptions.Item label="人员">{selected.person_id}</Descriptions.Item>
              <Descriptions.Item label="组织">{orgLabel(selected.org_id)}</Descriptions.Item>
              <Descriptions.Item label="岗位">{selected.role_code}</Descriptions.Item>
              <Descriptions.Item label="动作">{selected.actions.join("、") || "—"}</Descriptions.Item>
              <Descriptions.Item label="字段">{selected.fields.join("、") || "—"}</Descriptions.Item>
              <Descriptions.Item label="生效">
                <DateTimeText value={selected.valid_from} fallback="待核验" />
              </Descriptions.Item>
              <Descriptions.Item label="截止">
                {selected.valid_to ? <DateTimeText value={selected.valid_to} /> : "长期"}
              </Descriptions.Item>
              <Descriptions.Item label="状态">
                <StatusTag status={rowStatus(selected)} />
              </Descriptions.Item>
              <Descriptions.Item label="内容摘要">
                <code className="ns-digest">{selected.digest}</code>
              </Descriptions.Item>
            </Descriptions>
            {canRevoke ? (
              <Button
                danger
                disabled={rowStatus(selected) === "revoked"}
                onClick={() => {
                  setRevokeError(null);
                  setRevokeReason("");
                  setRevokeOpen(true);
                }}
              >
                撤销授权
              </Button>
            ) : (
              <Alert type="info" showIcon title="当前岗位仅可查看授权" />
            )}
          </div>
        ) : null}
      </DetailDrawer>

      <Modal
        open={grantOpen}
        title="授予岗位权限"
        onCancel={() => setGrantOpen(false)}
        footer={null}
        width={640}
        destroyOnHidden
      >
        <div className="ns-detail-stack">
          <FilterField label="人员 ID" htmlFor="grant-person">
            <Input
              id="grant-person"
              name="person_id"
              value={grantPerson}
              onChange={(event) => setGrantPerson(event.target.value)}
              placeholder="人员 UUID，例如 00000000-0000-0000-0000-000000000021"
            />
          </FilterField>
          <FilterField label="授权组织" htmlFor="grant-org">
            <Select
              id="grant-org"
              aria-label="授权组织"
              value={grantOrg}
              onChange={(value) => setGrantOrg(value)}
              options={session.orgIds.map((id) => ({ value: id, label: orgLabel(id) }))}
              style={{ width: "100%" }}
            />
          </FilterField>
          <FilterField label="岗位编码" htmlFor="grant-role">
            <Input
              id="grant-role"
              name="role_code"
              value={grantRole}
              onChange={(event) => setGrantRole(event.target.value)}
              placeholder="例如 purchase_manager"
            />
          </FilterField>
          <FilterField label="动作（逗号或换行分隔）" htmlFor="grant-actions">
            <Input.TextArea
              id="grant-actions"
              name="actions"
              value={grantActions}
              onChange={(event) => setGrantActions(event.target.value)}
              rows={3}
              placeholder="例如 orders.read, suppliers.read；以 ! 前缀表示显式拒绝"
            />
          </FilterField>
          <FilterField label="字段（逗号或换行分隔）" htmlFor="grant-fields">
            <Input.TextArea
              id="grant-fields"
              name="fields"
              value={grantFields}
              onChange={(event) => setGrantFields(event.target.value)}
              rows={2}
              placeholder="例如 quantity, amount；* 表示全部字段"
            />
          </FilterField>
          <FilterField label="生效时间（ISO，含时区）" htmlFor="grant-from">
            <Input
              id="grant-from"
              name="valid_from"
              value={grantFrom}
              onChange={(event) => setGrantFrom(event.target.value)}
            />
          </FilterField>
          <FilterField label="截止时间（可选，ISO，含时区）" htmlFor="grant-to">
            <Input
              id="grant-to"
              name="valid_to"
              value={grantTo}
              onChange={(event) => setGrantTo(event.target.value)}
              placeholder="留空表示长期有效"
            />
          </FilterField>

          {preview ? (
            <section className="ns-card" aria-label="权限预览结果">
              <h3 className="ns-subhead">权限调整预览</h3>
              <p>新增动作：{preview.preview.added_actions.join("、") || "无"}</p>
              <p>撤销动作：{preview.preview.removed_actions.join("、") || "无"}</p>
              <p>新增字段：{preview.preview.added_fields.join("、") || "无"}</p>
              <p>撤销字段：{preview.preview.removed_fields.join("、") || "无"}</p>
              <p>生效动作：{preview.preview.effective_actions.join("、") || "无"}</p>
              {preview.preview.separation_of_duty_warning ? (
                <Alert
                  type="warning"
                  showIcon
                  title={preview.preview.separation_of_duty_warning}
                />
              ) : null}
            </section>
          ) : null}
          {grantError ? <ErrorState status={grantError.status} problem={grantError.problem} /> : null}

          <div className="ns-approval-actions">
            {canPreview ? (
              <Button loading={previewMutation.isPending} disabled={!grantFormValid} onClick={() => previewMutation.mutate()}>
                预览权限调整
              </Button>
            ) : null}
            <Button
              type="primary"
              loading={grantMutation.isPending}
              disabled={!grantFormValid || !grantFrom.trim()}
              onClick={() => grantMutation.mutate()}
            >
              确认授权
            </Button>
          </div>
        </div>
      </Modal>

      <Modal
        open={previewOpen}
        title={selected ? `撤销授权：${selected.role_code}` : "撤销授权"}
        onCancel={() => setRevokeOpen(false)}
        footer={null}
        destroyOnHidden
      >
        <div className="ns-detail-stack">
          <Alert
            type="warning"
            showIcon
            title="撤权后立即生效"
            description="接口、导出、检索摘要与旧下载链接在下一次请求都会重新鉴权，不再返回原授权范围内的值。"
          />
          <FilterField label="撤销原因" htmlFor="revoke-reason">
            <Input.TextArea
              id="revoke-reason"
              name="reason"
              value={revokeReason}
              onChange={(event) => setRevokeReason(event.target.value)}
              rows={3}
              maxLength={2000}
              placeholder="请填写撤权原因"
            />
          </FilterField>
          {revokeError ? <ErrorState status={revokeError.status} problem={revokeError.problem} /> : null}
          <Button
            type="primary"
            danger
            loading={busy}
            disabled={!revokeReason.trim()}
            onClick={() => revokeMutation.mutate()}
          >
            确认撤销
          </Button>
        </div>
      </Modal>
    </>
  );
}
