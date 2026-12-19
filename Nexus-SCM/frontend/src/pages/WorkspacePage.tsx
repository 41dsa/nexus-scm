import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router";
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
import { DateTimeText, MetricCard, MetricValue } from "../shared/Metric";
import { EmptyState, ErrorState, LoadingState } from "../shared/States";

type WorkspaceRow = components["schemas"]["WorkspaceRow"];
type WorkspaceRowPage = components["schemas"]["WorkspaceRowPage"];

interface QueryFailure {
  ok: false;
  status: number;
  problem?: Problem;
}
interface QuerySuccess {
  ok: true;
  page: WorkspaceRowPage;
  status: number;
}

export function WorkspacePage() {
  const api = useApi();
  const session = useSession();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [messageApi, contextHolder] = message.useMessage();
  const canSaveView = hasPermission(session.permissions, "workspace.save-view");
  const canReadNotifications = hasPermission(session.permissions, "notifications.read");

  const [referenceNow] = useState(() => Date.now());
  const [level, setLevel] = useState<number | undefined>(undefined);
  const [appliedLevel, setAppliedLevel] = useState<number | undefined>(undefined);
  const [selected, setSelected] = useState<WorkspaceRow | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [saveOpen, setSaveOpen] = useState(false);
  const [viewName, setViewName] = useState("");
  const [intentKey, setIntentKey] = useState("");
  const [modalError, setModalError] = useState<{ status: number; problem?: Problem } | null>(null);

  const query = useQuery({
    queryKey: listQueryKey({
      resource: "workspace",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: { level: appliedLevel ?? null },
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && session.status === "authenticated"),
    queryFn: async (): Promise<QuerySuccess | QueryFailure> => {
      const result = await api.get("/workspace", {
        query: { level: appliedLevel, limit: 30 },
      });
      if (result.error || !result.data) {
        return { ok: false, status: result.status, problem: result.error };
      }
      return { ok: true, page: result.data, status: result.status };
    },
  });

  const notificationQuery = useQuery({
    queryKey: listQueryKey({
      resource: "workspace-unread",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: { unread: true },
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && canReadNotifications),
    queryFn: async () => {
      const result = await api.get("/notifications", { query: { unread: true, limit: 100 } });
      return result.error || !result.data ? 0 : result.data.items.length;
    },
  });

  const rows = query.data?.ok ? query.data.page.items : [];
  const pageData = query.data?.ok ? query.data.page : null;
  const restoredViewName = rows.find((row) => row.view_name)?.view_name ?? null;
  const highestLevel = rows.length ? Math.max(...rows.map((row) => row.level)) : null;
  const overdueCount = rows.filter((row) => Date.parse(row.due_at) < referenceNow).length;

  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: ["list"] });
    void query.refetch();
  };

  const openSave = () => {
    setModalError(null);
    setViewName("");
    setIntentKey(createIntentKey());
    setSaveOpen(true);
  };

  const saveMutation = useMutation({
    mutationFn: async () =>
      api.post("/workspace/save-view", {
        body: {
          name: viewName.trim(),
          filters: appliedLevel ? { level: appliedLevel } : {},
        },
        idempotencyKey: intentKey,
      }),
    onSuccess: (result) => {
      if (result.error || !result.data) {
        setModalError({ status: result.status, problem: result.error });
        return;
      }
      void messageApi.success("视图已收藏");
      setSaveOpen(false);
      refresh();
    },
  });

  const columns: ColumnsType<WorkspaceRow> = useMemo(
    () => [
      {
        title: "风险等级",
        dataIndex: "level",
        key: "level",
        width: 110,
        render: (value: number) => (
          <Tag color={value >= 3 ? "error" : value === 2 ? "warning" : "default"}>L{value}</Tag>
        ),
      },
      {
        title: "任务编号",
        dataIndex: "task_id",
        key: "task_id",
        width: 140,
        render: (value: string) => <code>{value.slice(0, 8)}</code>,
      },
      {
        title: "截止时间",
        dataIndex: "due_at",
        key: "due_at",
        width: 230,
        render: (value: string, row) => (
          <>
            <DateTimeText value={value} />{" "}
            {Date.parse(value) < referenceNow ? <StatusTag status="overdue" /> : null}
            {row.view_name ? null : null}
          </>
        ),
      },
      {
        title: "剩余处置",
        key: "remaining",
        width: 140,
        render: (_: unknown, row) => {
          const diff = Date.parse(row.due_at) - referenceNow;
          if (diff <= 0) return "已超时";
          const hours = Math.floor(diff / 3_600_000);
          const minutes = Math.floor((diff % 3_600_000) / 60_000);
          return `${hours} 小时 ${minutes} 分`;
        },
      },
      {
        title: "未读消息",
        dataIndex: "unread_count",
        key: "unread_count",
        width: 110,
        align: "right",
        render: (value: number) => <MetricValue value={value} kind="number" />,
      },
      {
        title: "风险编号",
        dataIndex: "risk_id",
        key: "risk_id",
        width: 140,
        render: (value?: string) => (value ? <code>{value.slice(0, 8)}</code> : "—"),
      },
    ],
    [referenceNow],
  );

  return (
    <>
      {contextHolder}
      <PageHeader
        objectName="个人工作台"
        objectCode="WORKSPACE"
        title="个人工作台"
        subtitle="按风险等级与剩余处置时长排序；收藏视图重新登录后恢复筛选并重新校验权限。"
        dataTime={pageData?.as_of ? new Date(pageData.as_of).toLocaleString("zh-CN") : "待核验"}
        scope={session.orgId ? orgLabel(session.orgId) : "当前授权组织"}
        snapshot={pageData?.snapshot_id ?? "实时"}
        actions={
          <>
            <Button onClick={refresh}>刷新</Button>
            {canSaveView ? (
              <Button type="primary" onClick={openSave}>
                收藏当前视图
              </Button>
            ) : null}
          </>
        }
      />

      {restoredViewName ? (
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 12 }}
          title={`已恢复收藏视图：${restoredViewName}`}
          description="已按保存的筛选条件重新查询并校验当前权限。"
        />
      ) : null}

      <div className="ns-grid" aria-label="个人工作台汇总">
        <MetricCard title="待办任务">
          <MetricValue value={rows.length} unit="项" kind="quantity" />
        </MetricCard>
        <MetricCard title="最高风险等级">
          {highestLevel === null ? (
            <span className="ns-metric ns-metric-unknown">暂无</span>
          ) : (
            <span className="ns-metric">L{highestLevel}</span>
          )}
        </MetricCard>
        <MetricCard title="已逾期任务">
          <MetricValue value={overdueCount} unit="项" kind="quantity" />
        </MetricCard>
        <MetricCard title="未读消息">
          <MetricValue
            value={notificationQuery.data ?? 0}
            unit="条"
            kind="quantity"
          />
        </MetricCard>
      </div>

      <FilterBar
        onSubmit={() => setAppliedLevel(level)}
        onReset={() => {
          setLevel(undefined);
          setAppliedLevel(undefined);
        }}
      >
        <FilterField label="风险等级" htmlFor="workspace-level-filter">
          <Select
            id="workspace-level-filter"
            aria-label="风险等级"
            allowClear
            value={level}
            onChange={(value) => setLevel(value)}
            style={{ minWidth: 140 }}
            options={[1, 2, 3, 4, 5].map((n) => ({ value: n, label: `L${n}` }))}
          />
        </FilterField>
      </FilterBar>

      {query.isLoading ? <LoadingState label="正在加载个人工作台" /> : null}
      {query.data && !query.data.ok ? (
        <ErrorState
          status={query.data.status}
          problem={query.data.problem}
          onRetry={() => void query.refetch()}
          onLogin={() => window.location.reload()}
        />
      ) : null}
      {query.data && query.data.ok ? (
        <DataTable<WorkspaceRow>
          ariaLabel="个人工作台任务列表"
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
          rowAriaLabel={(row) => `查看工作台任务 ${row.task_id.slice(0, 8)}`}
          mobileFields={[
            { key: "level", label: "等级", render: (row) => `L${row.level}` },
            { key: "task_id", label: "任务", render: (row) => row.task_id.slice(0, 8) },
            { key: "due_at", label: "截止", render: (row) => <DateTimeText value={row.due_at} /> },
            { key: "unread_count", label: "未读", render: (row) => row.unread_count },
          ]}
          emptyContent={
            <EmptyState
              title="当前条件下无待办"
              description="可清除风险等级筛选后重试。"
              onClear={() => {
                setLevel(undefined);
                setAppliedLevel(undefined);
              }}
            />
          }
        />
      ) : null}

      <DetailDrawer
        open={drawerOpen}
        title={selected ? `工作台任务 ${selected.task_id.slice(0, 8)}` : "任务详情"}
        onClose={() => setDrawerOpen(false)}
        ariaLabel="工作台任务详情"
      >
        {selected ? (
          <div className="ns-detail-stack">
            <Descriptions column={1} bordered size="small">
              <Descriptions.Item label="任务编号">{selected.task_id}</Descriptions.Item>
              <Descriptions.Item label="风险等级">L{selected.level}</Descriptions.Item>
              <Descriptions.Item label="截止时间">
                <DateTimeText value={selected.due_at} />
              </Descriptions.Item>
              <Descriptions.Item label="未读消息">{selected.unread_count}</Descriptions.Item>
              <Descriptions.Item label="风险编号">{selected.risk_id ?? "—"}</Descriptions.Item>
              {selected.view_name ? (
                <Descriptions.Item label="收藏视图">{selected.view_name}</Descriptions.Item>
              ) : null}
              <Descriptions.Item label="内容摘要">
                <code className="ns-digest">{selected.digest}</code>
              </Descriptions.Item>
            </Descriptions>
            <div className="ns-approval-actions">
              <Button type="primary" onClick={() => navigate("/p/3")}>
                前往待办中心
              </Button>
              <Button onClick={() => navigate("/p/4")}>前往消息中心</Button>
            </div>
          </div>
        ) : null}
      </DetailDrawer>

      <Modal
        open={saveOpen}
        title="收藏当前视图"
        onCancel={() => setSaveOpen(false)}
        footer={null}
        destroyOnHidden
      >
        <div className="ns-detail-stack">
          <Alert
            type="info"
            showIcon
            title="保存本人筛选条件"
            description="再次登录或无筛选参数进入个人工作台时恢复最近保存的视图，并重新校验当前权限。"
          />
          <FilterField label="视图名称" htmlFor="workspace-view-name">
            <Input
              id="workspace-view-name"
              name="name"
              value={viewName}
              onChange={(event) => setViewName(event.target.value)}
              placeholder="例如 我的高优先待办"
              maxLength={2000}
            />
          </FilterField>
          {modalError ? <ErrorState status={modalError.status} problem={modalError.problem} /> : null}
          <Button
            type="primary"
            loading={saveMutation.isPending}
            disabled={!viewName.trim()}
            onClick={() => saveMutation.mutate()}
          >
            保存视图
          </Button>
        </div>
      </Modal>
    </>
  );
}
