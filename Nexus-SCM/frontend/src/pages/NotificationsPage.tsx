import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router";
import { Alert, Button, Descriptions, Input, InputNumber, Modal, Select, message } from "antd";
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

type NotificationsRow = components["schemas"]["NotificationsRow"] & { created_at?: string };
type NotificationsRowPage = components["schemas"]["NotificationsRowPage"];

interface QueryFailure {
  ok: false;
  status: number;
  problem?: Problem;
}
interface QuerySuccess {
  ok: true;
  page: NotificationsRowPage;
  redacted: string[];
  status: number;
}

const CHANNEL_LABELS: Record<string, string> = {
  in_app: "站内消息",
  enterprise: "企业消息",
  email: "邮件",
};

const CHANNEL_OPTIONS = Object.entries(CHANNEL_LABELS).map(([value, label]) => ({ value, label }));

function channelLabel(channel: string): string {
  return CHANNEL_LABELS[channel] ?? channel;
}

function deliveryLabel(state: string): string {
  return state === "delivered" ? "已送达" : state === "failed" ? "发送失败" : "待发送";
}

export function NotificationsPage() {
  const api = useApi();
  const session = useSession();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [messageApi, contextHolder] = message.useMessage();
  const canSubscribe = hasPermission(session.permissions, "notifications.subscribe");
  const canRetry = hasPermission(session.permissions, "notifications.retry");

  const [draftChannel, setDraftChannel] = useState("");
  const [draftUnread, setDraftUnread] = useState<string | undefined>(undefined);
  const [applied, setApplied] = useState<{ channel: string; unread?: string }>({ channel: "" });
  const [cursors, setCursors] = useState<(string | undefined)[]>([undefined]);
  const [cursorIndex, setCursorIndex] = useState(0);

  const [selected, setSelected] = useState<NotificationsRow | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [subscribeOpen, setSubscribeOpen] = useState(false);
  const [retryOpen, setRetryOpen] = useState(false);
  const [modalError, setModalError] = useState<{ status: number; problem?: Problem } | null>(null);
  const [intentKey, setIntentKey] = useState("");
  const [subChannel, setSubChannel] = useState("enterprise");
  const [subLevel, setSubLevel] = useState<number>(3);
  const [subEnabled, setSubEnabled] = useState<string>("true");
  const [retryReason, setRetryReason] = useState("");
  const [lastJobId, setLastJobId] = useState<string | null>(null);
  const [redacted, setRedacted] = useState<string[]>([]);

  const currentCursor = cursors[cursorIndex];
  const query = useQuery({
    queryKey: listQueryKey({
      resource: "notifications",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: applied,
      cursor: currentCursor ?? null,
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && session.status === "authenticated"),
    queryFn: async (): Promise<QuerySuccess | QueryFailure> => {
      const result = await api.get("/notifications", {
        query: {
          channel: applied.channel.trim() || undefined,
          unread: applied.unread === undefined ? undefined : applied.unread === "true",
          cursor: currentCursor,
          limit: 30,
        },
      });
      if (result.error || !result.data) {
        return { ok: false, status: result.status, problem: result.error };
      }
      return {
        ok: true,
        page: result.data,
        redacted: result.data.redacted,
        status: result.status,
      };
    },
  });
  const rows = (query.data?.ok ? query.data.page.items : []) as NotificationsRow[];
  const pageData = query.data?.ok ? query.data.page : null;

  const refresh = () => {
    if (query.data?.ok) setRedacted(query.data.redacted);
    void queryClient.invalidateQueries({ queryKey: ["list"] });
    void query.refetch();
  };

  const openSubscribe = () => {
    setModalError(null);
    setIntentKey(createIntentKey());
    setSubChannel("enterprise");
    setSubLevel(3);
    setSubEnabled("true");
    setSubscribeOpen(true);
  };

  const openRetry = () => {
    setModalError(null);
    setIntentKey(createIntentKey());
    setRetryReason("");
    setRetryOpen(true);
  };

  const subscribeMutation = useMutation({
    mutationFn: async () =>
      api.post("/notifications/subscribe", {
        body: { channel: subChannel.trim(), level: subLevel, enabled: subEnabled === "true" },
        idempotencyKey: intentKey,
      }),
    onSuccess: (result) => {
      if (result.error || !result.data) {
        setModalError({ status: result.status, problem: result.error });
        return;
      }
      void messageApi.success(subEnabled === "true" ? "订阅已保存" : "已停用该订阅");
      setSubscribeOpen(false);
    },
  });

  const readMutation = useMutation({
    mutationFn: async (row: NotificationsRow) =>
      api.post("/notifications/read", {
        body: { id: row.id, expected_version: row.row_ver },
        idempotencyKey: createIntentKey(),
      }),
    onSuccess: (result) => {
      if (result.error) {
        setModalError({ status: result.status, problem: result.error });
        return;
      }
      void messageApi.success("已标记为已读，仅本人未读数减一");
      setDrawerOpen(false);
      refresh();
    },
  });

  const retryMutation = useMutation({
    mutationFn: async () =>
      api.post("/notifications/retry", {
        body: { id: selected!.id, expected_version: selected!.row_ver, reason: retryReason.trim() },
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
      void messageApi.success("重试已受理，任务与风险状态保持不变");
      setRetryOpen(false);
      setDrawerOpen(false);
      refresh();
    },
  });

  const columns: ColumnsType<NotificationsRow> = useMemo(
    () => [
      {
        title: "接收时间",
        dataIndex: "created_at",
        key: "created_at",
        width: 210,
        render: (value?: string) => <DateTimeText value={value} fallback="待核验" />,
      },
      {
        title: "渠道",
        dataIndex: "channel",
        key: "channel",
        width: 120,
        render: (value: string) => channelLabel(value),
      },
      { title: "环节", dataIndex: "stage", key: "stage", width: 160 },
      {
        title: "送达状态",
        dataIndex: "delivery_state",
        key: "delivery_state",
        width: 130,
        render: (value: string) => <StatusTag status={value} label={deliveryLabel(value)} />,
      },
      {
        title: "阅读",
        dataIndex: "read_at",
        key: "read_at",
        width: 100,
        render: (value?: string) => (value ? <StatusTag status="read" /> : <StatusTag status="unread" />),
      },
      {
        title: "次数",
        dataIndex: "count",
        key: "count",
        width: 80,
        align: "right",
        render: (value?: number) => value ?? 1,
      },
      {
        title: "原单",
        dataIndex: "task_id",
        key: "task_id",
        width: 120,
        render: (value?: string) => (value ? value.slice(0, 8) : "已隐藏"),
      },
    ],
    [],
  );

  const busy = subscribeMutation.isPending || readMutation.isPending || retryMutation.isPending;
  const canOpenOriginal = Boolean(selected?.task_id) && !redacted.includes("task_id");

  return (
    <>
      {contextHolder}
      <PageHeader
        objectName="消息中心"
        objectCode="NOTIFICATIONS"
        title="消息中心"
        subtitle="仅展示本人通知；重复通知同渠道合并计数；外部发送失败可重试，不改变任务或风险状态。"
        dataTime={pageData?.as_of ? new Date(pageData.as_of).toLocaleString("zh-CN") : "待核验"}
        scope={session.orgId ? orgLabel(session.orgId) : "当前授权组织"}
        snapshot={pageData?.snapshot_id ?? "实时"}
        actions={
          <>
            <Button onClick={refresh}>刷新</Button>
            {canSubscribe ? (
              <Button type="primary" onClick={openSubscribe}>
                订阅
              </Button>
            ) : null}
          </>
        }
      />

      <FilterBar
        onSubmit={() => {
          setApplied({ channel: draftChannel, unread: draftUnread });
          setCursors([undefined]);
          setCursorIndex(0);
        }}
        onReset={() => {
          setDraftChannel("");
          setDraftUnread(undefined);
          setApplied({ channel: "", unread: undefined });
          setCursors([undefined]);
          setCursorIndex(0);
        }}
      >
        <FilterField label="渠道" htmlFor="notify-channel-filter">
          <Select
            id="notify-channel-filter"
            aria-label="渠道"
            allowClear
            value={draftChannel || undefined}
            onChange={(value) => setDraftChannel(value ?? "")}
            options={CHANNEL_OPTIONS}
            style={{ minWidth: 160 }}
          />
        </FilterField>
        <FilterField label="阅读状态" htmlFor="notify-unread-filter">
          <Select
            id="notify-unread-filter"
            aria-label="阅读状态"
            allowClear
            value={draftUnread}
            onChange={(value) => setDraftUnread(value)}
            style={{ minWidth: 140 }}
            options={[
              { value: "true", label: "未读" },
              { value: "false", label: "已读" },
            ]}
          />
        </FilterField>
      </FilterBar>

      {lastJobId ? (
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 12 }}
          title={`最近重试任务：${lastJobId}`}
          action={
            <Button size="small" onClick={() => navigate(`/jobs/${lastJobId}`)}>
              查看任务
            </Button>
          }
        />
      ) : null}
      {redacted.includes("task_id") ? (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 12 }}
          title="原单引用已按权限隐藏，消息摘要不包含敏感字段"
        />
      ) : null}

      {query.isLoading ? <LoadingState label="正在加载消息" /> : null}
      {query.data && !query.data.ok ? (
        <ErrorState
          status={query.data.status}
          problem={query.data.problem}
          onRetry={() => void query.refetch()}
          onLogin={() => window.location.reload()}
        />
      ) : null}
      {query.data && query.data.ok ? (
        <DataTable<NotificationsRow>
          ariaLabel="消息列表"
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
          rowAriaLabel={(row) => `查看通知 ${channelLabel(row.channel)} ${row.stage}`}
          mobileFields={[
            { key: "channel", label: "渠道", render: (row) => channelLabel(row.channel) },
            { key: "stage", label: "环节", render: (row) => row.stage },
            {
              key: "delivery_state",
              label: "送达",
              render: (row) => <StatusTag status={row.delivery_state} label={deliveryLabel(row.delivery_state)} />,
            },
            {
              key: "read_at",
              label: "阅读",
              render: (row) => (row.read_at ? <StatusTag status="read" /> : <StatusTag status="unread" />),
            },
            { key: "count", label: "次数", render: (row) => row.count ?? 1 },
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
              description="可清除渠道或阅读状态筛选后重试。"
              onClear={() => {
                setDraftChannel("");
                setDraftUnread(undefined);
                setApplied({ channel: "", unread: undefined });
                setCursors([undefined]);
                setCursorIndex(0);
              }}
            />
          }
        />
      ) : null}

      <DetailDrawer
        open={drawerOpen}
        title={selected ? `通知 ${channelLabel(selected.channel)}` : "通知详情"}
        onClose={() => setDrawerOpen(false)}
        ariaLabel="通知详情"
      >
        {selected ? (
          <div className="ns-detail-stack">
            <Descriptions column={1} bordered size="small">
              <Descriptions.Item label="接收时间">
                <DateTimeText value={selected.created_at} fallback="待核验" />
              </Descriptions.Item>
              <Descriptions.Item label="渠道">{channelLabel(selected.channel)}</Descriptions.Item>
              <Descriptions.Item label="环节">{selected.stage}</Descriptions.Item>
              <Descriptions.Item label="送达状态">
                <StatusTag status={selected.delivery_state} label={deliveryLabel(selected.delivery_state)} />
              </Descriptions.Item>
              <Descriptions.Item label="阅读状态">
                {selected.read_at ? <StatusTag status="read" /> : <StatusTag status="unread" />}
              </Descriptions.Item>
              <Descriptions.Item label="累计次数">{selected.count ?? 1}</Descriptions.Item>
              <Descriptions.Item label="原单">
                {selected.task_id ? selected.task_id : "不可见或已按权限隐藏"}
              </Descriptions.Item>
              <Descriptions.Item label="内容摘要">
                <code className="ns-digest">{selected.digest}</code>
              </Descriptions.Item>
            </Descriptions>
            {!canOpenOriginal ? (
              <Alert
                type="warning"
                showIcon
                title="无法查看原单"
                description="原单引用不可见或权限已撤销，消息摘要已隐藏敏感字段。"
              />
            ) : null}
            {modalError ? <ErrorState status={modalError.status} problem={modalError.problem} /> : null}
            <div className="ns-approval-actions">
              {!selected.read_at ? (
                <Button
                  type="primary"
                  loading={busy}
                  onClick={() => readMutation.mutate(selected)}
                >
                  标记已读
                </Button>
              ) : null}
              {selected.task_id ? (
                <Button onClick={() => navigate("/p/3")}>查看原单</Button>
              ) : null}
              {canRetry && selected.delivery_state === "failed" && selected.channel !== "in_app" ? (
                <Button danger onClick={openRetry}>
                  重试发送
                </Button>
              ) : null}
            </div>
          </div>
        ) : null}
      </DetailDrawer>

      <Modal
        open={subscribeOpen}
        title="订阅消息渠道"
        onCancel={() => setSubscribeOpen(false)}
        footer={null}
        destroyOnHidden
      >
        <div className="ns-detail-stack">
          <Alert
            type="info"
            showIcon
            title="仅投递符合订阅渠道与严重等级的消息"
            description="停用订阅后不再向该渠道投递达到该等级的新消息；历史通知仍可查看。"
          />
          <FilterField label="渠道" htmlFor="sub-channel">
            <Select
              id="sub-channel"
              aria-label="订阅渠道"
              value={subChannel}
              onChange={(value) => setSubChannel(value)}
              options={CHANNEL_OPTIONS}
              style={{ width: "100%" }}
            />
          </FilterField>
          <FilterField label="最低严重等级" htmlFor="sub-level">
            <InputNumber
              id="sub-level"
              min={1}
              max={10}
              value={subLevel}
              onChange={(value) => setSubLevel(Number(value ?? 1))}
              style={{ width: "100%" }}
            />
          </FilterField>
          <FilterField label="订阅状态" htmlFor="sub-enabled">
            <Select
              id="sub-enabled"
              aria-label="订阅状态"
              value={subEnabled}
              onChange={(value) => setSubEnabled(value)}
              options={[
                { value: "true", label: "启用" },
                { value: "false", label: "停用" },
              ]}
              style={{ width: "100%" }}
            />
          </FilterField>
          {modalError ? <ErrorState status={modalError.status} problem={modalError.problem} /> : null}
          <Button
            type="primary"
            loading={busy}
            disabled={!subChannel.trim()}
            onClick={() => subscribeMutation.mutate()}
          >
            保存订阅
          </Button>
        </div>
      </Modal>

      <Modal
        open={retryOpen}
        title={selected ? `重试发送：${selected.stage}` : "重试发送"}
        onCancel={() => setRetryOpen(false)}
        footer={null}
        destroyOnHidden
      >
        <div className="ns-detail-stack">
          <Alert
            type="warning"
            showIcon
            title="仅重试外部通知发送"
            description="重试只更新通知回执，不改变关联任务或风险状态；发送成功后状态变为已送达。"
          />
          <FilterField label="重试原因" htmlFor="notify-retry-reason">
            <Input.TextArea
              id="notify-retry-reason"
              name="reason"
              value={retryReason}
              onChange={(event) => setRetryReason(event.target.value)}
              rows={3}
              maxLength={2000}
              placeholder="请填写重试原因"
            />
          </FilterField>
          {modalError ? <ErrorState status={modalError.status} problem={modalError.problem} /> : null}
          <Button
            type="primary"
            loading={busy}
            disabled={!retryReason.trim()}
            onClick={() => retryMutation.mutate()}
          >
            确认重试
          </Button>
        </div>
      </Modal>
    </>
  );
}
