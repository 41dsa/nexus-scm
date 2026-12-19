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
import type { components } from "../api/contract";
import type { Problem } from "../api/client";
import { PageHeader } from "../shared/PageHeader";
import { FilterBar, FilterField } from "../shared/FilterBar";
import { DataTable } from "../shared/DataTable";
import { DetailDrawer } from "../shared/DetailDrawer";
import { StatusTag } from "../shared/StatusTag";
import { DateTimeText } from "../shared/Metric";
import { EmptyState, ErrorState, LoadingState } from "../shared/States";

type UsersRow = components["schemas"]["UsersRow"];
type UsersRowPage = components["schemas"]["UsersRowPage"];

type ActionModal = "sync" | "transfer" | "disable" | "handover" | null;

interface QueryFailure {
  ok: false;
  status: number;
  problem?: Problem;
}

interface QuerySuccess {
  ok: true;
  page: UsersRowPage;
  status: number;
}

export function UserManagementPage() {
  const api = useApi();
  const session = useSession();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [messageApi, contextHolder] = message.useMessage();

  const canSync = hasPermission(session.permissions, "users.sync");
  const canTransfer = hasPermission(session.permissions, "users.transfer");
  const canDisable = hasPermission(session.permissions, "users.disable");
  const canHandover = hasPermission(session.permissions, "users.handover");

  const [draftKey, setDraftKey] = useState("");
  const [draftState, setDraftState] = useState<string | undefined>(undefined);
  const [applied, setApplied] = useState<{ identityKey: string; state?: string }>({ identityKey: "" });
  const [cursors, setCursors] = useState<(string | undefined)[]>([undefined]);
  const [cursorIndex, setCursorIndex] = useState(0);

  const [selected, setSelected] = useState<UsersRow | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [modal, setModal] = useState<ActionModal>(null);
  const [intentKey, setIntentKey] = useState("");
  const [modalError, setModalError] = useState<{ status: number; problem?: Problem } | null>(null);
  const [syncConnector, setSyncConnector] = useState("");
  const [transferOrg, setTransferOrg] = useState<string | undefined>(undefined);
  const [transferValidFrom, setTransferValidFrom] = useState("");
  const [reason, setReason] = useState("");
  const [handoverOwner, setHandoverOwner] = useState<string | undefined>(undefined);
  const [lastJobId, setLastJobId] = useState<string | null>(null);

  const currentCursor = cursors[cursorIndex];
  const query = useQuery({
    queryKey: listQueryKey({
      resource: "users",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: applied,
      cursor: currentCursor ?? null,
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && session.status === "authenticated"),
    queryFn: async (): Promise<QuerySuccess | QueryFailure> => {
      const result = await api.get("/users", {
        query: {
          identity_key: applied.identityKey.trim() || undefined,
          state: applied.state || undefined,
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

  const openModal = (next: Exclude<ActionModal, null>) => {
    setModalError(null);
    setIntentKey(createIntentKey());
    setReason("");
    setLastJobId(null);
    if (next === "transfer") {
      const targetOrgs = session.orgIds.filter((id) => id !== session.orgId);
      setTransferOrg(targetOrgs[0]);
      setTransferValidFrom(new Date().toISOString());
    }
    setModal(next);
  };

  const closeModal = () => {
    setModal(null);
    setModalError(null);
  };

  const handleResult = (ok: boolean, status: number, error: Problem | undefined, text: string, jobId?: string) => {
    if (!ok) {
      setModalError({ status, problem: error });
      return;
    }
    void messageApi.success(text);
    setLastJobId(jobId ?? null);
    closeModal();
    setDrawerOpen(false);
    refresh();
  };

  const syncMutation = useMutation({
    mutationFn: async () => {
      const result = await api.post("/users/sync", {
        body: { connector_id: syncConnector.trim() },
        idempotencyKey: intentKey,
      });
      return result;
    },
    onSuccess: (result) => {
      const data = result.data;
      const jobId = data && typeof data === "object" && "job_id" in data ? String(data.job_id) : undefined;
      handleResult(
        !result.error,
        result.status,
        result.error,
        jobId ? `同步任务已受理：${jobId}` : "同步任务已受理",
        jobId,
      );
    },
  });

  const transferMutation = useMutation({
    mutationFn: async () => {
      const result = await api.post("/users/transfer", {
        body: {
          id: selected!.id,
          expected_version: selected!.row_ver,
          org_id: transferOrg!,
          valid_from: transferValidFrom.trim(),
        },
        idempotencyKey: intentKey,
      });
      return result;
    },
    onSuccess: (result) => handleResult(!result.error, result.status, result.error, "调岗已生效"),
  });

  const disableMutation = useMutation({
    mutationFn: async () => {
      const result = await api.post("/users/disable", {
        body: { id: selected!.id, expected_version: selected!.row_ver, reason: reason.trim() },
        idempotencyKey: intentKey,
      });
      return result;
    },
    onSuccess: (result) => handleResult(!result.error, result.status, result.error, "成员已停用"),
  });

  const handoverMutation = useMutation({
    mutationFn: async () => {
      const result = await api.post("/users/handover", {
        body: {
          id: selected!.id,
          expected_version: selected!.row_ver,
          owner_id: handoverOwner!,
          reason: reason.trim(),
        },
        idempotencyKey: intentKey,
      });
      return result;
    },
    onSuccess: (result) => {
      const data = result.data;
      const jobId = data && typeof data === "object" && "job_id" in data ? String(data.job_id) : undefined;
      handleResult(
        !result.error,
        result.status,
        result.error,
        jobId ? `交接任务已受理：${jobId}` : "交接任务已受理",
        jobId,
      );
    },
  });

  const busy =
    syncMutation.isPending ||
    transferMutation.isPending ||
    disableMutation.isPending ||
    handoverMutation.isPending;

  const columns: ColumnsType<UsersRow> = useMemo(
    () => [
      { title: "身份标识", dataIndex: "identity_key", key: "identity_key", width: 200 },
      {
        title: "状态",
        dataIndex: "state",
        key: "state",
        width: 110,
        render: (value: string) => <StatusTag status={value} />,
      },
      {
        title: "有效起始",
        dataIndex: "valid_from",
        key: "valid_from",
        width: 220,
        render: (value: string) => <DateTimeText value={value} />,
      },
      {
        title: "有效截止",
        dataIndex: "valid_to",
        key: "valid_to",
        width: 200,
        render: (value?: string) => (value ? <DateTimeText value={value} /> : "长期"),
      },
      {
        title: "授权组织",
        dataIndex: "org_ids",
        key: "org_ids",
        width: 180,
        render: (value: string[]) =>
          value.length ? value.map((org) => orgLabel(org)).join("、") : "无授权",
      },
      { title: "版本", dataIndex: "row_ver", key: "row_ver", width: 80 },
    ],
    [],
  );

  const handoverCandidates = rows.filter(
    (row) => selected && row.id !== selected.id && row.state === "active",
  );

  return (
    <>
      {contextHolder}
      <PageHeader
        objectName="人员名册"
        objectCode="USERS"
        title="用户管理"
        subtitle="人员以企业身份目录为准；停用后旧会话与下载授权在下一次请求即被拒绝。"
        dataTime={pageData?.as_of ? new Date(pageData.as_of).toLocaleString("zh-CN") : "待核验"}
        scope={session.orgId ? orgLabel(session.orgId) : "当前授权组织"}
        snapshot={pageData?.snapshot_id ?? "实时"}
        actions={
          <>
            <Button onClick={refresh}>刷新</Button>
            {canSync ? (
              <Button type="primary" onClick={() => openModal("sync")}>
                同步成员
              </Button>
            ) : null}
          </>
        }
      />

      <FilterBar
        onSubmit={() => {
          setApplied({ identityKey: draftKey, state: draftState });
          setCursors([undefined]);
          setCursorIndex(0);
        }}
        onReset={() => {
          setDraftKey("");
          setDraftState(undefined);
          setApplied({ identityKey: "", state: undefined });
          setCursors([undefined]);
          setCursorIndex(0);
        }}
      >
        <FilterField label="身份标识" htmlFor="users-identity-key">
          <Input
            id="users-identity-key"
            name="identity_key"
            value={draftKey}
            onChange={(event) => setDraftKey(event.target.value)}
            placeholder="例如 demo-buyer"
            allowClear
          />
        </FilterField>
        <FilterField label="账号状态" htmlFor="users-state">
          <Select
            id="users-state"
            aria-label="账号状态"
            allowClear
            value={draftState}
            onChange={(value) => setDraftState(value)}
            style={{ minWidth: 160 }}
            options={[
              { value: "active", label: "已启用" },
              { value: "disabled", label: "已停用" },
            ]}
          />
        </FilterField>
      </FilterBar>

      {lastJobId ? (
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 12 }}
          title={`最近任务：${lastJobId}`}
          action={
            <Button size="small" onClick={() => navigate(`/jobs/${lastJobId}`)}>
              查看任务
            </Button>
          }
        />
      ) : null}

      {query.isLoading ? <LoadingState label="正在加载用户" /> : null}
      {query.data && !query.data.ok ? (
        <ErrorState
          status={query.data.status}
          problem={query.data.problem}
          onRetry={() => void query.refetch()}
          onLogin={() => window.location.reload()}
        />
      ) : null}
      {query.data && query.data.ok ? (
        <DataTable<UsersRow>
          ariaLabel="用户列表"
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
          rowAriaLabel={(row) => `查看用户 ${row.identity_key}`}
          mobileFields={[
            { key: "identity_key", label: "身份标识", render: (row) => row.identity_key },
            { key: "state", label: "状态", render: (row) => <StatusTag status={row.state} /> },
            { key: "valid_from", label: "有效起始", render: (row) => <DateTimeText value={row.valid_from} /> },
            {
              key: "org_ids",
              label: "授权组织",
              render: (row) => (row.org_ids.length ? row.org_ids.map(orgLabel).join("、") : "无授权"),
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
              description="可清除身份标识或状态筛选后重试。"
              onClear={() => {
                setDraftKey("");
                setDraftState(undefined);
                setApplied({ identityKey: "", state: undefined });
                setCursors([undefined]);
                setCursorIndex(0);
              }}
            />
          }
        />
      ) : null}

      <DetailDrawer
        open={drawerOpen}
        title={selected ? `用户 ${selected.identity_key}` : "用户详情"}
        onClose={() => setDrawerOpen(false)}
        ariaLabel="用户详情"
      >
        {selected ? (
          <div className="ns-detail-stack">
            <Descriptions column={1} bordered size="small">
              <Descriptions.Item label="身份标识">{selected.identity_key}</Descriptions.Item>
              <Descriptions.Item label="状态">
                <StatusTag status={selected.state} />
              </Descriptions.Item>
              <Descriptions.Item label="行版本">{selected.row_ver}</Descriptions.Item>
              <Descriptions.Item label="有效起始">
                <DateTimeText value={selected.valid_from} />
              </Descriptions.Item>
              <Descriptions.Item label="有效截止">
                {selected.valid_to ? <DateTimeText value={selected.valid_to} /> : "长期"}
              </Descriptions.Item>
              <Descriptions.Item label="授权组织">
                {selected.org_ids.length ? selected.org_ids.map(orgLabel).join("、") : "无授权"}
              </Descriptions.Item>
              <Descriptions.Item label="内容摘要">
                <code className="ns-digest">{selected.digest}</code>
              </Descriptions.Item>
            </Descriptions>
            <div className="ns-approval-actions">
              {canTransfer ? (
                <Button
                  type="primary"
                  disabled={selected.state !== "active"}
                  onClick={() => openModal("transfer")}
                >
                  调岗
                </Button>
              ) : null}
              {canDisable ? (
                <Button danger disabled={selected.state === "disabled"} onClick={() => openModal("disable")}>
                  停用
                </Button>
              ) : null}
              {canHandover ? (
                <Button onClick={() => openModal("handover")}>任务交接</Button>
              ) : null}
            </div>
            {!canTransfer && !canDisable && !canHandover ? (
              <Alert type="info" showIcon title="当前岗位仅可查看用户信息" />
            ) : null}
          </div>
        ) : null}
      </DetailDrawer>

      <Modal
        open={modal === "sync"}
        title="同步身份目录成员"
        onCancel={closeModal}
        footer={null}
        destroyOnHidden
      >
        <div className="ns-detail-stack">
          <FilterField label="身份目录连接器 ID" htmlFor="sync-connector">
            <Input
              id="sync-connector"
              name="connector_id"
              value={syncConnector}
              onChange={(event) => setSyncConnector(event.target.value)}
              placeholder="例如 00000000-0000-0000-0000-000000000050"
            />
          </FilterField>
          {modalError ? (
            <ErrorState status={modalError.status} problem={modalError.problem} />
          ) : null}
          <Button
            type="primary"
            loading={busy}
            disabled={!syncConnector.trim()}
            onClick={() => syncMutation.mutate()}
          >
            提交同步
          </Button>
        </div>
      </Modal>

      <Modal
        open={modal === "transfer"}
        title={selected ? `调岗：${selected.identity_key}` : "调岗"}
        onCancel={closeModal}
        footer={null}
        destroyOnHidden
      >
        <div className="ns-detail-stack">
          <FilterField label="目标组织" htmlFor="transfer-org">
            <Select
              id="transfer-org"
              aria-label="目标组织"
              value={transferOrg}
              onChange={(value) => setTransferOrg(value)}
              options={session.orgIds
                .filter((id) => id !== session.orgId)
                .map((id) => ({ value: id, label: orgLabel(id) }))}
              style={{ width: "100%" }}
            />
          </FilterField>
          <FilterField label="生效时间（ISO，含时区）" htmlFor="transfer-valid-from">
            <Input
              id="transfer-valid-from"
              name="valid_from"
              value={transferValidFrom}
              onChange={(event) => setTransferValidFrom(event.target.value)}
            />
          </FilterField>
          <Alert
            type="warning"
            showIcon
            title="确认前请核对影响范围"
            description="调岗生效时会撤销源组织的有效授权，并在目标组织授予原岗位；历史授权保留截止记录。"
          />
          {modalError ? (
            <ErrorState status={modalError.status} problem={modalError.problem} />
          ) : null}
          <Button
            type="primary"
            loading={busy}
            disabled={!transferOrg || !transferValidFrom.trim()}
            onClick={() => transferMutation.mutate()}
          >
            确认调岗
          </Button>
        </div>
      </Modal>

      <Modal
        open={modal === "disable"}
        title={selected ? `停用成员：${selected.identity_key}` : "停用成员"}
        onCancel={closeModal}
        footer={null}
        destroyOnHidden
      >
        <div className="ns-detail-stack">
          <Alert
            type="warning"
            showIcon
            title="停用后影响"
            description="下一次会话请求与旧文件下载链接将被拒绝；有效授权同时截止。该操作可在审计日志追溯。"
          />
          <FilterField label="停用原因" htmlFor="disable-reason">
            <Input.TextArea
              id="disable-reason"
              name="reason"
              value={reason}
              onChange={(event) => setReason(event.target.value)}
              rows={3}
              maxLength={2000}
              placeholder="请填写停用理由"
            />
          </FilterField>
          {modalError ? (
            <ErrorState status={modalError.status} problem={modalError.problem} />
          ) : null}
          <Button
            type="primary"
            danger
            loading={busy}
            disabled={!reason.trim()}
            onClick={() => disableMutation.mutate()}
          >
            确认停用
          </Button>
        </div>
      </Modal>

      <Modal
        open={modal === "handover"}
        title={selected ? `任务交接：${selected.identity_key}` : "任务交接"}
        onCancel={closeModal}
        footer={null}
        destroyOnHidden
      >
        <div className="ns-detail-stack">
          <FilterField label="接手人" htmlFor="handover-owner">
            <Select
              id="handover-owner"
              aria-label="接手人"
              value={handoverOwner}
              onChange={(value) => setHandoverOwner(value)}
              options={handoverCandidates.map((row) => ({
                value: row.id,
                label: row.identity_key,
              }))}
              style={{ width: "100%" }}
              placeholder="选择当前页中的启用成员"
            />
          </FilterField>
          <FilterField label="交接原因" htmlFor="handover-reason">
            <Input.TextArea
              id="handover-reason"
              name="reason"
              value={reason}
              onChange={(event) => setReason(event.target.value)}
              rows={3}
              maxLength={2000}
              placeholder="请填写交接说明"
            />
          </FilterField>
          <Alert
            type="info"
            showIcon
            title="保留原责任人和处理时限"
            description="任务转给接手人后，原责任人与原处理时限写入任务时间线，不被覆盖。"
          />
          {modalError ? (
            <ErrorState status={modalError.status} problem={modalError.problem} />
          ) : null}
          <Button
            type="primary"
            loading={busy}
            disabled={!handoverOwner || !reason.trim()}
            onClick={() => handoverMutation.mutate()}
          >
            确认交接
          </Button>
        </div>
      </Modal>
    </>
  );
}
