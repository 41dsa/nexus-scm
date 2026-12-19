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

type AuditsRow = components["schemas"]["AuditsRow"] & { created_at?: string };
type AuditsRowPage = components["schemas"]["AuditsRowPage"];

interface QueryFailure {
  ok: false;
  status: number;
  problem?: Problem;
}
interface QuerySuccess {
  ok: true;
  page: AuditsRowPage;
  status: number;
}

export function AuditLogPage() {
  const api = useApi();
  const session = useSession();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [messageApi, contextHolder] = message.useMessage();
  const canExport = hasPermission(session.permissions, "audits.export");

  const [draftTrace, setDraftTrace] = useState("");
  const [draftDecision, setDraftDecision] = useState<string | undefined>(undefined);
  const [draftActor, setDraftActor] = useState("");
  const [applied, setApplied] = useState<{ trace: string; decision?: string; actor: string }>({
    trace: "",
    decision: undefined,
    actor: "",
  });
  const [cursors, setCursors] = useState<(string | undefined)[]>([undefined]);
  const [cursorIndex, setCursorIndex] = useState(0);

  const [selected, setSelected] = useState<AuditsRow | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [exportOpen, setExportOpen] = useState(false);
  const [exportReason, setExportReason] = useState("");
  const [intentKey, setIntentKey] = useState("");
  const [exportError, setExportError] = useState<{ status: number; problem?: Problem } | null>(null);
  const [lastJobId, setLastJobId] = useState<string | null>(null);

  const currentCursor = cursors[cursorIndex];
  const query = useQuery({
    queryKey: listQueryKey({
      resource: "audits",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: applied,
      cursor: currentCursor ?? null,
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && session.status === "authenticated"),
    queryFn: async (): Promise<QuerySuccess | QueryFailure> => {
      const result = await api.get("/audits", {
        query: {
          trace: applied.trace.trim() || undefined,
          decision: applied.decision || undefined,
          actor_id: applied.actor.trim() || undefined,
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

  const rows = (query.data?.ok ? query.data.page.items : []) as AuditsRow[];
  const pageData = query.data?.ok ? query.data.page : null;

  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: ["list"] });
    void query.refetch();
  };

  const openExport = () => {
    setExportReason("");
    setExportError(null);
    setIntentKey(createIntentKey());
    setExportOpen(true);
  };

  const exportMutation = useMutation({
    mutationFn: async () => {
      const filters: Record<string, string> = {};
      if (applied.trace.trim()) filters.keyword = applied.trace.trim();
      if (applied.decision) filters.state = applied.decision;
      if (applied.actor.trim()) filters.scope = `person:${applied.actor.trim()}`;
      const result = await api.post("/audits/export", {
        body: { filters, reason: exportReason.trim() },
        idempotencyKey: intentKey,
      });
      return result;
    },
    onSuccess: (result) => {
      if (result.error) {
        setExportError({ status: result.status, problem: result.error });
        return;
      }
      const jobId =
        result.data && typeof result.data === "object" && "job_id" in result.data
          ? String(result.data.job_id)
          : null;
      setLastJobId(jobId);
      setExportOpen(false);
      void messageApi.success(jobId ? `导出任务已受理：${jobId}` : "导出任务已受理");
      refresh();
    },
  });

  const columns: ColumnsType<AuditsRow> = useMemo(
    () => [
      {
        title: "时间",
        dataIndex: "created_at",
        key: "created_at",
        width: 220,
        render: (value?: string) => <DateTimeText value={value} fallback="待核验" />,
      },
      {
        title: "操作者",
        dataIndex: "actor_id",
        key: "actor_id",
        width: 150,
        render: (value?: string) => (value ? value.slice(0, 8) : "系统"),
      },
      { title: "对象", dataIndex: "object_key", key: "object_key", width: 180 },
      { title: "动作", dataIndex: "operation", key: "operation", width: 180 },
      {
        title: "结果",
        dataIndex: "decision",
        key: "decision",
        width: 100,
        render: (value: string) => <StatusTag status={value} />,
      },
      {
        title: "原因",
        dataIndex: "reason",
        key: "reason",
        width: 200,
        render: (value?: string) => value ?? "—",
      },
      {
        title: "关联号",
        dataIndex: "trace",
        key: "trace",
        width: 160,
        render: (value: string) => <code>{value}</code>,
      },
    ],
    [],
  );

  return (
    <>
      {contextHolder}
      <PageHeader
        objectName="审计日志"
        objectCode="AUDIT"
        title="审计日志"
        subtitle="按关联号还原全链路；拒绝访问同样留痕；审计只增不改，导出行为另记审计事件。"
        dataTime={pageData?.as_of ? new Date(pageData.as_of).toLocaleString("zh-CN") : "待核验"}
        scope={session.orgId ? orgLabel(session.orgId) : "当前授权组织"}
        snapshot={pageData?.snapshot_id ?? "实时"}
        actions={
          <>
            <Button onClick={refresh}>刷新</Button>
            {canExport ? (
              <Button type="primary" onClick={openExport}>
                导出审计
              </Button>
            ) : null}
          </>
        }
      />

      <FilterBar
        onSubmit={() => {
          setApplied({ trace: draftTrace, decision: draftDecision, actor: draftActor });
          setCursors([undefined]);
          setCursorIndex(0);
        }}
        onReset={() => {
          setDraftTrace("");
          setDraftDecision(undefined);
          setDraftActor("");
          setApplied({ trace: "", decision: undefined, actor: "" });
          setCursors([undefined]);
          setCursorIndex(0);
        }}
      >
        <FilterField label="关联号" htmlFor="audit-trace">
          <Input
            id="audit-trace"
            name="trace"
            value={draftTrace}
            onChange={(event) => setDraftTrace(event.target.value)}
            placeholder="例如 tr-001"
            allowClear
          />
        </FilterField>
        <FilterField label="结果" htmlFor="audit-decision">
          <Select
            id="audit-decision"
            aria-label="结果"
            allowClear
            value={draftDecision}
            onChange={(value) => setDraftDecision(value)}
            style={{ minWidth: 140 }}
            options={[
              { value: "allow", label: "允许" },
              { value: "deny", label: "拒绝" },
            ]}
          />
        </FilterField>
        <FilterField label="操作者 ID" htmlFor="audit-actor">
          <Input
            id="audit-actor"
            name="actor_id"
            value={draftActor}
            onChange={(event) => setDraftActor(event.target.value)}
            placeholder="操作者 UUID"
            allowClear
          />
        </FilterField>
      </FilterBar>

      {lastJobId ? (
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 12 }}
          title={`最近导出任务：${lastJobId}`}
          action={
            <Button size="small" onClick={() => navigate(`/jobs/${lastJobId}`)}>
              查看任务
            </Button>
          }
        />
      ) : null}

      {query.isLoading ? <LoadingState label="正在加载审计日志" /> : null}
      {query.data && !query.data.ok ? (
        <ErrorState
          status={query.data.status}
          problem={query.data.problem}
          onRetry={() => void query.refetch()}
          onLogin={() => window.location.reload()}
        />
      ) : null}
      {query.data && query.data.ok ? (
        <DataTable<AuditsRow>
          ariaLabel="审计日志列表"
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
          rowAriaLabel={(row) => `查看审计记录 ${row.operation} ${row.trace}`}
          mobileFields={[
            { key: "created_at", label: "时间", render: (row) => <DateTimeText value={row.created_at} fallback="待核验" /> },
            { key: "operation", label: "动作", render: (row) => row.operation },
            { key: "decision", label: "结果", render: (row) => <StatusTag status={row.decision} /> },
            { key: "object_key", label: "对象", render: (row) => row.object_key },
            { key: "trace", label: "关联号", render: (row) => row.trace },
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
              description="可清除筛选或调整关联号后重试。"
              onClear={() => {
                setDraftTrace("");
                setDraftDecision(undefined);
                setDraftActor("");
                setApplied({ trace: "", decision: undefined, actor: "" });
                setCursors([undefined]);
                setCursorIndex(0);
              }}
            />
          }
        />
      ) : null}

      <DetailDrawer
        open={drawerOpen}
        title={selected ? `审计记录 ${selected.operation}` : "审计详情"}
        onClose={() => setDrawerOpen(false)}
        ariaLabel="审计详情"
      >
        {selected ? (
          <div className="ns-detail-stack">
            <Descriptions column={1} bordered size="small">
              <Descriptions.Item label="时间">
                <DateTimeText value={selected.created_at} fallback="待核验" />
              </Descriptions.Item>
              <Descriptions.Item label="操作者">{selected.actor_id ?? "系统"}</Descriptions.Item>
              <Descriptions.Item label="对象">{selected.object_key}</Descriptions.Item>
              <Descriptions.Item label="动作">{selected.operation}</Descriptions.Item>
              <Descriptions.Item label="结果">
                <StatusTag status={selected.decision} />
              </Descriptions.Item>
              <Descriptions.Item label="原因">{selected.reason ?? "—"}</Descriptions.Item>
              <Descriptions.Item label="关联号">
                <code>{selected.trace}</code>
              </Descriptions.Item>
              <Descriptions.Item label="内容摘要">
                <code className="ns-digest">{selected.digest}</code>
              </Descriptions.Item>
            </Descriptions>
            <Button
              onClick={() => {
                setDraftTrace(selected.trace);
                setApplied({ trace: selected.trace, decision: undefined, actor: "" });
                setCursors([undefined]);
                setCursorIndex(0);
                setDrawerOpen(false);
              }}
            >
              按关联号查看全链路
            </Button>
          </div>
        ) : null}
      </DetailDrawer>

      <Modal
        open={exportOpen}
        title="导出审计材料"
        onCancel={() => setExportOpen(false)}
        footer={null}
        destroyOnHidden
      >
        <div className="ns-detail-stack">
          <Alert
            type="info"
            showIcon
            title="导出按当前筛选条件执行"
            description="导出文件需通过下载权限获取；导出行为本身会写入新的审计事件。"
          />
          <FilterField label="导出原因" htmlFor="audit-export-reason">
            <Input.TextArea
              id="audit-export-reason"
              name="reason"
              value={exportReason}
              onChange={(event) => setExportReason(event.target.value)}
              rows={3}
              maxLength={2000}
              placeholder="请填写导出用途"
            />
          </FilterField>
          {exportError ? <ErrorState status={exportError.status} problem={exportError.problem} /> : null}
          <Button
            type="primary"
            loading={exportMutation.isPending}
            disabled={!exportReason.trim()}
            onClick={() => exportMutation.mutate()}
          >
            确认导出
          </Button>
        </div>
      </Modal>
    </>
  );
}
