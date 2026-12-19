import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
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
import { StatusTag } from "../shared/StatusTag";
import { DateTimeText } from "../shared/Metric";
import { EmptyState, ErrorState, LoadingState } from "../shared/States";

type TasksRow = components["schemas"]["TasksRow"];
type TasksRowPage = components["schemas"]["TasksRowPage"];

interface QueryFailure {
  ok: false;
  status: number;
  problem?: Problem;
}
interface QuerySuccess {
  ok: true;
  page: TasksRowPage;
  status: number;
}

const TERMINAL = new Set(["closed", "completed", "done", "cancelled"]);

function isOverdue(row: TasksRow): boolean {
  return Date.parse(row.due_at) < Date.now() && !TERMINAL.has(row.state);
}

export function TasksPage() {
  const api = useApi();
  const session = useSession();
  const queryClient = useQueryClient();
  const [messageApi, contextHolder] = message.useMessage();
  const canClaim = hasPermission(session.permissions, "tasks.claim");
  const canTransfer = hasPermission(session.permissions, "tasks.transfer");
  const canComplete = hasPermission(session.permissions, "tasks.complete");

  const [draftState, setDraftState] = useState<string | undefined>(undefined);
  const [draftOwner, setDraftOwner] = useState("");
  const [applied, setApplied] = useState<{ state?: string; owner: string }>({ state: undefined, owner: "" });
  const [cursors, setCursors] = useState<(string | undefined)[]>([undefined]);
  const [cursorIndex, setCursorIndex] = useState(0);

  const [selected, setSelected] = useState<TasksRow | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [modal, setModal] = useState<"transfer" | "complete" | null>(null);
  const [intentKey, setIntentKey] = useState("");
  const [modalError, setModalError] = useState<{ status: number; problem?: Problem } | null>(null);
  const [transferOwner, setTransferOwner] = useState("");
  const [transferReason, setTransferReason] = useState("");
  const [conclusion, setConclusion] = useState("");
  const [proofId, setProofId] = useState("");

  const currentCursor = cursors[cursorIndex];
  const query = useQuery({
    queryKey: listQueryKey({
      resource: "tasks",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: applied,
      cursor: currentCursor ?? null,
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && session.status === "authenticated"),
    queryFn: async (): Promise<QuerySuccess | QueryFailure> => {
      const result = await api.get("/tasks", {
        query: {
          state: applied.state || undefined,
          owner_id: applied.owner.trim() || undefined,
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

  const selectRow = (row: TasksRow) => {
    setSelected(row);
    setDrawerOpen(true);
    setModalError(null);
  };

  const openModal = (next: "transfer" | "complete") => {
    setModalError(null);
    setIntentKey(createIntentKey());
    if (next === "transfer") {
      setTransferOwner("");
      setTransferReason("");
    } else {
      setConclusion("");
      setProofId("");
    }
    setModal(next);
  };

  const claimMutation = useMutation({
    mutationFn: async (row: TasksRow) =>
      api.post("/tasks/claim", {
        body: { id: row.id, expected_version: row.row_ver },
        idempotencyKey: createIntentKey(),
      }),
    onSuccess: (result) => {
      if (result.error) {
        setModalError({ status: result.status, problem: result.error });
        void messageApi.error(
          result.status === 409 ? "任务已被认领，已刷新最新归属" : result.error.message,
        );
        refresh();
        setDrawerOpen(false);
        return;
      }
      void messageApi.success("任务已认领");
      setDrawerOpen(false);
      refresh();
    },
  });

  const transferMutation = useMutation({
    mutationFn: async () =>
      api.post("/tasks/transfer", {
        body: {
          id: selected!.id,
          expected_version: selected!.row_ver,
          owner_id: transferOwner.trim(),
          reason: transferReason.trim(),
        },
        idempotencyKey: intentKey,
      }),
    onSuccess: (result) => {
      if (result.error) {
        setModalError({ status: result.status, problem: result.error });
        return;
      }
      void messageApi.success("任务已转派，截止时间保持不变");
      setModal(null);
      setDrawerOpen(false);
      refresh();
    },
  });

  const completeMutation = useMutation({
    mutationFn: async () =>
      api.post("/tasks/complete", {
        body: {
          id: selected!.id,
          expected_version: selected!.row_ver,
          conclusion: conclusion.trim(),
          proof_id: proofId.trim(),
        },
        idempotencyKey: intentKey,
      }),
    onSuccess: (result) => {
      if (result.error) {
        setModalError({ status: result.status, problem: result.error });
        return;
      }
      const state =
        result.data && typeof result.data === "object" && "state" in result.data
          ? String(result.data.state)
          : "";
      void messageApi.success(state === "processing" ? "缺少有效凭证，任务保留处理中并标出缺项" : "任务已办结");
      setModal(null);
      setDrawerOpen(false);
      refresh();
    },
  });

  const columns: ColumnsType<TasksRow> = useMemo(
    () => [
      {
        title: "任务编号",
        dataIndex: "id",
        key: "id",
        width: 140,
        render: (value: string) => <code>{value.slice(0, 8)}</code>,
      },
      {
        title: "状态",
        dataIndex: "state",
        key: "state",
        width: 150,
        render: (value: string, row) => (
          <>
            <StatusTag status={value} />
            {isOverdue(row) ? (
              <>
                {" "}
                <StatusTag status="overdue" />
              </>
            ) : null}
          </>
        ),
      },
      {
        title: "负责人",
        dataIndex: "owner_id",
        key: "owner_id",
        width: 140,
        render: (value?: string) => (value ? value.slice(0, 8) : "待认领"),
      },
      {
        title: "截止时间",
        dataIndex: "due_at",
        key: "due_at",
        width: 220,
        render: (value: string) => <DateTimeText value={value} />,
      },
      {
        title: "认领时间",
        dataIndex: "claimed_at",
        key: "claimed_at",
        width: 220,
        render: (value?: string) => (value ? <DateTimeText value={value} /> : "—"),
      },
      {
        title: "凭证",
        dataIndex: "proof_id",
        key: "proof_id",
        width: 130,
        render: (value?: string) => (value ? value.slice(0, 8) : "—"),
      },
    ],
    [],
  );

  const busy = claimMutation.isPending || transferMutation.isPending || completeMutation.isPending;

  return (
    <>
      {contextHolder}
      <PageHeader
        objectName="待办任务"
        objectCode="TASKS"
        title="待办中心"
        subtitle="认领、转派、补证、办结均写时间线并保留原始时限；逾期任务自动升级并通知主管。"
        dataTime={pageData?.as_of ? new Date(pageData.as_of).toLocaleString("zh-CN") : "待核验"}
        scope={session.orgId ? orgLabel(session.orgId) : "当前授权组织"}
        snapshot={pageData?.snapshot_id ?? "实时"}
        actions={<Button onClick={refresh}>刷新</Button>}
      />

      <FilterBar
        onSubmit={() => {
          setApplied({ state: draftState, owner: draftOwner });
          setCursors([undefined]);
          setCursorIndex(0);
        }}
        onReset={() => {
          setDraftState(undefined);
          setDraftOwner("");
          setApplied({ state: undefined, owner: "" });
          setCursors([undefined]);
          setCursorIndex(0);
        }}
      >
        <FilterField label="任务状态" htmlFor="task-state-filter">
          <Select
            id="task-state-filter"
            aria-label="任务状态"
            allowClear
            value={draftState}
            onChange={(value) => setDraftState(value)}
            style={{ minWidth: 160 }}
            options={[
              { value: "open", label: "待认领" },
              { value: "claimed", label: "已认领" },
              { value: "processing", label: "处理中" },
              { value: "completed", label: "已完成" },
            ]}
          />
        </FilterField>
        <FilterField label="负责人 ID" htmlFor="task-owner-filter">
          <Input
            id="task-owner-filter"
            name="owner_id"
            value={draftOwner}
            onChange={(event) => setDraftOwner(event.target.value)}
            placeholder="负责人 UUID"
            allowClear
          />
        </FilterField>
      </FilterBar>

      {modalError ? (
        <ErrorState
          status={modalError.status}
          problem={modalError.problem}
          onRetry={refresh}
        />
      ) : null}

      {query.isLoading ? <LoadingState label="正在加载待办任务" /> : null}
      {query.data && !query.data.ok ? (
        <ErrorState
          status={query.data.status}
          problem={query.data.problem}
          onRetry={() => void query.refetch()}
          onLogin={() => window.location.reload()}
        />
      ) : null}
      {query.data && query.data.ok ? (
        <DataTable<TasksRow>
          ariaLabel="待办任务列表"
          columns={columns}
          rows={rows}
          total={rows.length}
          page={1}
          pageSize={30}
          onPageChange={() => undefined}
          loading={query.isFetching}
          onRowActivate={selectRow}
          rowAriaLabel={(row) => `查看任务 ${row.id.slice(0, 8)}`}
          mobileFields={[
            { key: "id", label: "任务", render: (row) => row.id.slice(0, 8) },
            {
              key: "state",
              label: "状态",
              render: (row) => (
                <>
                  <StatusTag status={row.state} />
                  {isOverdue(row) ? (
                    <>
                      {" "}
                      <StatusTag status="overdue" />
                    </>
                  ) : null}
                </>
              ),
            },
            { key: "due_at", label: "截止", render: (row) => <DateTimeText value={row.due_at} /> },
            { key: "owner_id", label: "负责人", render: (row) => (row.owner_id ? row.owner_id.slice(0, 8) : "待认领") },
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
              description="可清除筛选条件后重试。"
              onClear={() => {
                setDraftState(undefined);
                setDraftOwner("");
                setApplied({ state: undefined, owner: "" });
                setCursors([undefined]);
                setCursorIndex(0);
              }}
            />
          }
        />
      ) : null}

      <DetailDrawer
        open={drawerOpen}
        title={selected ? `待办任务 ${selected.id.slice(0, 8)}` : "任务详情"}
        onClose={() => setDrawerOpen(false)}
        ariaLabel="任务详情"
      >
        {selected ? (
          <div className="ns-detail-stack">
            <Descriptions column={1} bordered size="small">
              <Descriptions.Item label="任务编号">{selected.id}</Descriptions.Item>
              <Descriptions.Item label="状态">
                <StatusTag status={selected.state} />
                {isOverdue(selected) ? (
                  <>
                    {" "}
                    <StatusTag status="overdue" />
                  </>
                ) : null}
              </Descriptions.Item>
              <Descriptions.Item label="负责人">{selected.owner_id ?? "待认领"}</Descriptions.Item>
              <Descriptions.Item label="截止时间">
                <DateTimeText value={selected.due_at} />
              </Descriptions.Item>
              <Descriptions.Item label="认领时间">
                {selected.claimed_at ? <DateTimeText value={selected.claimed_at} /> : "—"}
              </Descriptions.Item>
              <Descriptions.Item label="父风险">{selected.risk_id ?? "—"}</Descriptions.Item>
              <Descriptions.Item label="办结凭证">{selected.proof_id ?? "—"}</Descriptions.Item>
              <Descriptions.Item label="内容摘要">
                <code className="ns-digest">{selected.digest}</code>
              </Descriptions.Item>
            </Descriptions>
            <div className="ns-approval-actions">
              {canClaim && selected.owner_id === undefined && selected.state === "open" ? (
                <Button type="primary" loading={busy} onClick={() => claimMutation.mutate(selected)}>
                  认领
                </Button>
              ) : null}
              {canTransfer && selected.owner_id && !TERMINAL.has(selected.state) ? (
                <Button onClick={() => openModal("transfer")}>转派</Button>
              ) : null}
              {canComplete && !TERMINAL.has(selected.state) ? (
                <Button type="primary" onClick={() => openModal("complete")}>
                  办结
                </Button>
              ) : null}
            </div>
            {!canClaim && !canTransfer && !canComplete ? (
              <Alert type="info" showIcon title="当前岗位仅可查看待办" />
            ) : null}
          </div>
        ) : null}
      </DetailDrawer>

      <Modal
        open={modal === "transfer"}
        title="转派任务"
        onCancel={() => setModal(null)}
        footer={null}
        destroyOnHidden
      >
        <div className="ns-detail-stack">
          <Alert type="info" showIcon title="转派后接收人获得任务，原截止时间保持不变" />
          <FilterField label="接收人 ID" htmlFor="task-transfer-owner">
            <Input
              id="task-transfer-owner"
              name="owner_id"
              value={transferOwner}
              onChange={(event) => setTransferOwner(event.target.value)}
              placeholder="接收人 UUID"
            />
          </FilterField>
          <FilterField label="转派原因" htmlFor="task-transfer-reason">
            <Input.TextArea
              id="task-transfer-reason"
              name="reason"
              value={transferReason}
              onChange={(event) => setTransferReason(event.target.value)}
              rows={3}
              maxLength={2000}
              placeholder="请填写转派原因"
            />
          </FilterField>
          {modalError ? <ErrorState status={modalError.status} problem={modalError.problem} /> : null}
          <Button
            type="primary"
            loading={busy}
            disabled={!transferOwner.trim() || !transferReason.trim()}
            onClick={() => transferMutation.mutate()}
          >
            确认转派
          </Button>
        </div>
      </Modal>

      <Modal
        open={modal === "complete"}
        title="办结任务"
        onCancel={() => setModal(null)}
        footer={null}
        destroyOnHidden
      >
        <div className="ns-detail-stack">
          <Alert
            type="warning"
            showIcon
            title="办结必须附已通过扫描的凭证"
            description="未附有效凭证时任务保留处理中并标出缺项；完整提交后会重新检查父事件剩余任务。"
          />
          <FilterField label="办结结论" htmlFor="task-conclusion">
            <Input.TextArea
              id="task-conclusion"
              name="conclusion"
              value={conclusion}
              onChange={(event) => setConclusion(event.target.value)}
              rows={3}
              maxLength={2000}
              placeholder="请填写办结结论"
            />
          </FilterField>
          <FilterField label="凭证文件 ID" htmlFor="task-proof-id">
            <Input
              id="task-proof-id"
              name="proof_id"
              value={proofId}
              onChange={(event) => setProofId(event.target.value)}
              placeholder="已扫描通过的文件 UUID"
            />
          </FilterField>
          {modalError ? <ErrorState status={modalError.status} problem={modalError.problem} /> : null}
          <Button
            type="primary"
            loading={busy}
            disabled={!conclusion.trim() || !proofId.trim()}
            onClick={() => completeMutation.mutate()}
          >
            提交办结
          </Button>
        </div>
      </Modal>
    </>
  );
}
