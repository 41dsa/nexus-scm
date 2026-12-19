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
import { StatusTag } from "../shared/StatusTag";
import { DateTimeText } from "../shared/Metric";
import { EmptyState, ErrorState, LoadingState } from "../shared/States";

type ConnectorRow = components["schemas"]["ConnectorsRow"];
type ConnectorPage = components["schemas"]["ConnectorsRowPage"];
type TestResponse = {
  job_id: string;
  state: "queued";
  trace: string;
  details: { accessible_objects: string[]; scope: string; error_code?: string };
};

interface QueryFailure {
  ok: false;
  status: number;
  problem?: Problem;
}
interface QuerySuccess {
  ok: true;
  page: ConnectorPage;
  status: number;
}

export function DataSourcesPage() {
  const api = useApi();
  const session = useSession();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [messageApi, contextHolder] = message.useMessage();
  const canConfigure = hasPermission(session.permissions, "connectors.configure");
  const canTest = hasPermission(session.permissions, "connectors.test");
  const canSwitch = hasPermission(session.permissions, "connectors.switch");

  const [draftState, setDraftState] = useState<string | undefined>(undefined);
  const [draftSource, setDraftSource] = useState("");
  const [applied, setApplied] = useState<{ state?: string; source: string }>({ source: "" });
  const [cursors, setCursors] = useState<(string | undefined)[]>([undefined]);
  const [cursorIndex, setCursorIndex] = useState(0);

  const [selected, setSelected] = useState<ConnectorRow | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [configureOpen, setConfigureOpen] = useState(false);
  const [testOpen, setTestOpen] = useState(false);
  const [switchOpen, setSwitchOpen] = useState(false);
  const [modalError, setModalError] = useState<{ status: number; problem?: Problem } | null>(null);
  const [intentKey, setIntentKey] = useState("");
  const [confSource, setConfSource] = useState("ERP");
  const [confScope, setConfScope] = useState("");
  const [confSecret, setConfSecret] = useState("");
  const [confSchedule, setConfSchedule] = useState("0 6 * * *");
  const [reason, setReason] = useState("");
  const [testResult, setTestResult] = useState<TestResponse | null>(null);
  const [lastJobId, setLastJobId] = useState<string | null>(null);

  const currentCursor = cursors[cursorIndex];
  const query = useQuery({
    queryKey: listQueryKey({
      resource: "connectors",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: applied,
      cursor: currentCursor ?? null,
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && session.status === "authenticated"),
    queryFn: async (): Promise<QuerySuccess | QueryFailure> => {
      const result = await api.get("/connectors", {
        query: {
          state: applied.state || undefined,
          source_key: applied.source.trim() || undefined,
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

  const openConfigure = () => {
    setModalError(null);
    setIntentKey(createIntentKey());
    setConfSource("ERP");
    setConfScope("");
    setConfSecret("");
    setConfSchedule("0 6 * * *");
    setConfigureOpen(true);
  };

  const openTest = () => {
    setModalError(null);
    setIntentKey(createIntentKey());
    setReason("");
    setTestResult(null);
    setTestOpen(true);
  };

  const openSwitch = () => {
    setModalError(null);
    setIntentKey(createIntentKey());
    setReason("");
    setSwitchOpen(true);
  };

  const configureMutation = useMutation({
    mutationFn: async () =>
      api.post("/connectors/configure", {
        body: {
          source_key: confSource.trim(),
          scope_key: confScope.trim(),
          secret_ref: confSecret.trim(),
          schedule: confSchedule.trim(),
        },
        idempotencyKey: intentKey,
      }),
    onSuccess: (result) => {
      if (result.error || !result.data) {
        setModalError({ status: result.status, problem: result.error });
        return;
      }
      void messageApi.success("连接器已登记，凭据引用已保存为密钥服务引用");
      setConfigureOpen(false);
      refresh();
    },
  });

  const testMutation = useMutation({
    mutationFn: async () =>
      api.post("/connectors/test", {
        body: { id: selected!.id, expected_version: selected!.row_ver, reason: reason.trim() },
        idempotencyKey: intentKey,
      }),
    onSuccess: (result) => {
      if (result.error || !result.data) {
        setModalError({ status: result.status, problem: result.error });
        return;
      }
      const data = result.data as unknown as TestResponse;
      setTestResult(data);
      setLastJobId(data.job_id);
      const failed = Boolean(data.details.error_code);
      void messageApi[failed ? "error" : "success"](
        failed ? `连接失败：${data.details.error_code}` : "连接验证通过",
      );
      setTestOpen(false);
      setDrawerOpen(false);
      refresh();
    },
  });

  const switchMutation = useMutation({
    mutationFn: async () =>
      api.post("/connectors/switch", {
        body: {
          id: selected!.id,
          expected_version: selected!.row_ver,
          enabled: selected!.state === "disabled",
          reason: reason.trim(),
        },
        idempotencyKey: intentKey,
      }),
    onSuccess: (result) => {
      if (result.error || !result.data) {
        setModalError({ status: result.status, problem: result.error });
        return;
      }
      void messageApi.success(selected?.state === "disabled" ? "连接器已启用，从原检查点恢复" : "连接器已停用，保留历史快照");
      setSwitchOpen(false);
      setDrawerOpen(false);
      refresh();
    },
  });

  const columns: ColumnsType<ConnectorRow> = useMemo(
    () => [
      { title: "来源", dataIndex: "source_key", key: "source_key", width: 130 },
      { title: "授权范围", dataIndex: "scope_key", key: "scope_key", width: 170 },
      { title: "同步计划", dataIndex: "schedule", key: "schedule", width: 150 },
      {
        title: "状态",
        dataIndex: "state",
        key: "state",
        width: 120,
        render: (value: string) => <StatusTag status={value} />,
      },
      {
        title: "最近成功时间",
        dataIndex: "last_success_at",
        key: "last_success_at",
        width: 220,
        render: (value?: string) => (value ? <DateTimeText value={value} /> : "暂无"),
      },
      {
        title: "错误码",
        dataIndex: "error_code",
        key: "error_code",
        width: 150,
        render: (value?: string) => value ?? "—",
      },
    ],
    [],
  );

  const busy = configureMutation.isPending || testMutation.isPending || switchMutation.isPending;

  return (
    <>
      {contextHolder}
      <PageHeader
        objectName="数据源"
        objectCode="CONNECTORS"
        title="数据源"
        subtitle="连接器只保存密钥服务引用，界面与日志不回显凭据原文；连接失败不覆盖上次成功时间。"
        dataTime={pageData?.as_of ? new Date(pageData.as_of).toLocaleString("zh-CN") : "待核验"}
        scope={session.orgId ? orgLabel(session.orgId) : "当前授权组织"}
        snapshot={pageData?.snapshot_id ?? "实时"}
        actions={
          <>
            <Button onClick={refresh}>刷新</Button>
            {canConfigure ? (
              <Button type="primary" onClick={openConfigure}>
                登记连接器
              </Button>
            ) : null}
          </>
        }
      />

      <FilterBar
        onSubmit={() => {
          setApplied({ state: draftState, source: draftSource });
          setCursors([undefined]);
          setCursorIndex(0);
        }}
        onReset={() => {
          setDraftState(undefined);
          setDraftSource("");
          setApplied({ state: undefined, source: "" });
          setCursors([undefined]);
          setCursorIndex(0);
        }}
      >
        <FilterField label="来源" htmlFor="connector-source-filter">
          <Input
            id="connector-source-filter"
            name="source_key"
            value={draftSource}
            onChange={(event) => setDraftSource(event.target.value)}
            placeholder="例如 ERP"
            allowClear
          />
        </FilterField>
        <FilterField label="状态" htmlFor="connector-state-filter">
          <Select
            id="connector-state-filter"
            aria-label="连接器状态"
            allowClear
            value={draftState}
            onChange={(value) => setDraftState(value)}
            style={{ minWidth: 160 }}
            options={[
              { value: "testing", label: "待验证" },
              { value: "enabled", label: "已启用" },
              { value: "disabled", label: "已停用" },
              { value: "error", label: "连接异常" },
            ]}
          />
        </FilterField>
      </FilterBar>

      {lastJobId ? (
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 12 }}
          title={`最近验证任务：${lastJobId}`}
          action={
            <Button size="small" onClick={() => navigate(`/jobs/${lastJobId}`)}>
              查看任务
            </Button>
          }
        />
      ) : null}
      {testResult ? (
        <Alert
          type={testResult.details.error_code ? "error" : "success"}
          showIcon
          style={{ marginBottom: 12 }}
          title={testResult.details.error_code ? "连接验证失败" : "连接验证通过"}
          description={
            testResult.details.error_code
              ? `错误码：${testResult.details.error_code}；上次成功时间保持不变。`
              : `可访问对象：${testResult.details.accessible_objects.join("、")}；授权范围：${testResult.details.scope}`
          }
        />
      ) : null}

      {query.isLoading ? <LoadingState label="正在加载数据源" /> : null}
      {query.data && !query.data.ok ? (
        <ErrorState
          status={query.data.status}
          problem={query.data.problem}
          onRetry={() => void query.refetch()}
          onLogin={() => window.location.reload()}
        />
      ) : null}
      {query.data && query.data.ok ? (
        <DataTable<ConnectorRow>
          ariaLabel="连接器列表"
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
          rowAriaLabel={(row) => `查看连接器 ${row.source_key} ${row.scope_key}`}
          mobileFields={[
            { key: "source_key", label: "来源", render: (row) => row.source_key },
            { key: "scope_key", label: "范围", render: (row) => row.scope_key },
            { key: "state", label: "状态", render: (row) => <StatusTag status={row.state} /> },
            {
              key: "last_success_at",
              label: "最近成功",
              render: (row) => (row.last_success_at ? <DateTimeText value={row.last_success_at} /> : "暂无"),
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
              description="可清除来源或状态筛选后重试。"
              onClear={() => {
                setDraftState(undefined);
                setDraftSource("");
                setApplied({ state: undefined, source: "" });
                setCursors([undefined]);
                setCursorIndex(0);
              }}
            />
          }
        />
      ) : null}

      <DetailDrawer
        open={drawerOpen}
        title={selected ? `连接器 ${selected.source_key}/${selected.scope_key}` : "连接器详情"}
        onClose={() => setDrawerOpen(false)}
        ariaLabel="连接器详情"
      >
        {selected ? (
          <div className="ns-detail-stack">
            <Descriptions column={1} bordered size="small">
              <Descriptions.Item label="来源">{selected.source_key}</Descriptions.Item>
              <Descriptions.Item label="授权范围">{selected.scope_key}</Descriptions.Item>
              <Descriptions.Item label="同步计划">{selected.schedule}</Descriptions.Item>
              <Descriptions.Item label="状态">
                <StatusTag status={selected.state} />
              </Descriptions.Item>
              <Descriptions.Item label="最近成功时间">
                {selected.last_success_at ? <DateTimeText value={selected.last_success_at} /> : "暂无"}
              </Descriptions.Item>
              <Descriptions.Item label="错误码">{selected.error_code ?? "—"}</Descriptions.Item>
              <Descriptions.Item label="凭据引用">已隐藏（仅保存密钥服务引用，不回显原文）</Descriptions.Item>
              <Descriptions.Item label="内容摘要">
                <code className="ns-digest">{selected.digest}</code>
              </Descriptions.Item>
            </Descriptions>
            {modalError ? <ErrorState status={modalError.status} problem={modalError.problem} /> : null}
            <div className="ns-approval-actions">
              {canTest ? (
                <Button type="primary" onClick={openTest}>
                  测试连接
                </Button>
              ) : null}
              {canSwitch ? (
                <Button danger={selected.state !== "disabled"} onClick={openSwitch}>
                  {selected.state === "disabled" ? "启用" : "停用"}
                </Button>
              ) : null}
            </div>
          </div>
        ) : null}
      </DetailDrawer>

      <Modal
        open={configureOpen}
        title="登记连接器"
        onCancel={() => setConfigureOpen(false)}
        footer={null}
        destroyOnHidden
      >
        <div className="ns-detail-stack">
          <Alert
            type="info"
            showIcon
            title="仅登记密钥服务引用"
            description="例如 vault://scm/erp；系统拒绝接收或回显明文凭据。新登记连接器需验证通过后启用。"
          />
          <FilterField label="来源类型" htmlFor="conn-source">
            <Select
              id="conn-source"
              aria-label="来源类型"
              value={confSource}
              onChange={(value) => setConfSource(value)}
              options={["ERP", "WMS", "MES", "TMS", "DIRECTORY"].map((s) => ({ value: s, label: s }))}
              style={{ width: "100%" }}
            />
          </FilterField>
          <FilterField label="授权范围" htmlFor="conn-scope">
            <Input
              id="conn-scope"
              name="scope_key"
              value={confScope}
              onChange={(event) => setConfScope(event.target.value)}
              placeholder="例如 east-region"
            />
          </FilterField>
          <FilterField label="密钥引用" htmlFor="conn-secret">
            <Input
              id="conn-secret"
              name="secret_ref"
              value={confSecret}
              onChange={(event) => setConfSecret(event.target.value)}
              placeholder="vault://scm/erp-key"
              autoComplete="off"
            />
          </FilterField>
          <FilterField label="同步计划" htmlFor="conn-schedule">
            <Input
              id="conn-schedule"
              name="schedule"
              value={confSchedule}
              onChange={(event) => setConfSchedule(event.target.value)}
              placeholder="0 6 * * *"
            />
          </FilterField>
          {modalError ? <ErrorState status={modalError.status} problem={modalError.problem} /> : null}
          <Button
            type="primary"
            loading={busy}
            disabled={!confSource.trim() || !confScope.trim() || !confSecret.trim() || !confSchedule.trim()}
            onClick={() => configureMutation.mutate()}
          >
            保存连接器
          </Button>
        </div>
      </Modal>

      <Modal
        open={testOpen}
        title="测试连接"
        onCancel={() => setTestOpen(false)}
        footer={null}
        destroyOnHidden
      >
        <div className="ns-detail-stack">
          <Alert
            type="info"
            showIcon
            title="验证接入权限与连通性"
            description="验证失败不会覆盖上次成功时间；界面与日志不回显密钥引用原文。"
          />
          <FilterField label="验证说明" htmlFor="conn-test-reason">
            <Input.TextArea
              id="conn-test-reason"
              name="reason"
              value={reason}
              onChange={(event) => setReason(event.target.value)}
              rows={3}
              maxLength={2000}
              placeholder="请填写验证原因"
            />
          </FilterField>
          {modalError ? <ErrorState status={modalError.status} problem={modalError.problem} /> : null}
          <Button
            type="primary"
            loading={busy}
            disabled={!reason.trim()}
            onClick={() => testMutation.mutate()}
          >
            开始验证
          </Button>
        </div>
      </Modal>

      <Modal
        open={switchOpen}
        title={selected?.state === "disabled" ? "启用连接器" : "停用连接器"}
        onCancel={() => setSwitchOpen(false)}
        footer={null}
        destroyOnHidden
      >
        <div className="ns-detail-stack">
          <Alert
            type="warning"
            showIcon
            title={selected?.state === "disabled" ? "从核验通过的检查点恢复" : "停用后禁止启动新同步"}
            description={
              selected?.state === "disabled"
                ? "保留原游标检查点与最近成功时间，重新启用后继续同步。"
                : "停用不影响历史快照与已登记批次；重新启用后从原检查点恢复。"
            }
          />
          <FilterField label="操作原因" htmlFor="conn-switch-reason">
            <Input.TextArea
              id="conn-switch-reason"
              name="reason"
              value={reason}
              onChange={(event) => setReason(event.target.value)}
              rows={3}
              maxLength={2000}
              placeholder="请填写操作原因"
            />
          </FilterField>
          {modalError ? <ErrorState status={modalError.status} problem={modalError.problem} /> : null}
          <Button
            type="primary"
            loading={busy}
            disabled={!reason.trim()}
            onClick={() => switchMutation.mutate()}
          >
            {selected?.state === "disabled" ? "确认启用" : "确认停用"}
          </Button>
        </div>
      </Modal>
    </>
  );
}
