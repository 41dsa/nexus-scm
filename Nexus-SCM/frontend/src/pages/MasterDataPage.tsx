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

type MasterRow = components["schemas"]["MasterDataRow"];
type MasterPage = components["schemas"]["MasterDataRowPage"];

interface QueryFailure {
  ok: false;
  status: number;
  problem?: Problem;
}
interface QuerySuccess {
  ok: true;
  page: MasterPage;
  status: number;
}

const STATE_LABELS: Record<string, string> = {
  active: "生效中",
  disabled: "已停用",
  scheduled: "待生效",
};

export function MasterDataPage() {
  const api = useApi();
  const session = useSession();
  const queryClient = useQueryClient();
  const [messageApi, contextHolder] = message.useMessage();
  const canPropose = hasPermission(session.permissions, "master-data.propose");
  const canReview = hasPermission(session.permissions, "master-data.review");
  const canDisable = hasPermission(session.permissions, "master-data.disable");

  const [draftCode, setDraftCode] = useState("");
  const [draftState, setDraftState] = useState<string | undefined>(undefined);
  const [applied, setApplied] = useState<{ code: string; state?: string }>({ code: "" });
  const [cursors, setCursors] = useState<(string | undefined)[]>([undefined]);
  const [cursorIndex, setCursorIndex] = useState(0);

  const [selected, setSelected] = useState<MasterRow | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [proposeOpen, setProposeOpen] = useState(false);
  const [reviewOpen, setReviewOpen] = useState(false);
  const [disableOpen, setDisableOpen] = useState(false);
  const [modalError, setModalError] = useState<{ status: number; problem?: Problem } | null>(null);
  const [intentKey, setIntentKey] = useState("");
  const [propMaterial, setPropMaterial] = useState<string | undefined>(undefined);
  const [propExternal, setPropExternal] = useState("");
  const [propUom, setPropUom] = useState("");
  const [propFactor, setPropFactor] = useState("");
  const [propFrom, setPropFrom] = useState("");
  const [verdict, setVerdict] = useState<"approve" | "reject">("approve");
  const [reason, setReason] = useState("");

  const currentCursor = cursors[cursorIndex];
  const query = useQuery({
    queryKey: listQueryKey({
      resource: "master-data",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: applied,
      cursor: currentCursor ?? null,
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && session.status === "authenticated"),
    queryFn: async (): Promise<QuerySuccess | QueryFailure> => {
      const result = await api.get("/master-data", {
        query: {
          code: applied.code.trim() || undefined,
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

  const openPropose = () => {
    setModalError(null);
    setIntentKey(createIntentKey());
    const first = rows.find((row) => row.state !== "disabled");
    setPropMaterial(first?.id);
    setPropExternal("");
    setPropUom(first?.uom ?? "EA");
    setPropFactor("1");
    setPropFrom(new Date().toISOString());
    setProposeOpen(true);
  };

  const openReview = (nextVerdict: "approve" | "reject") => {
    setModalError(null);
    setIntentKey(createIntentKey());
    setVerdict(nextVerdict);
    setReason("");
    setReviewOpen(true);
  };

  const openDisable = () => {
    setModalError(null);
    setIntentKey(createIntentKey());
    setReason("");
    setDisableOpen(true);
  };

  const proposeMutation = useMutation({
    mutationFn: async () =>
      api.post("/master-data/propose", {
        body: {
          material_id: propMaterial!,
          external: propExternal.trim(),
          uom: propUom.trim(),
          factor: propFactor.trim(),
          valid_from: propFrom.trim(),
        },
        idempotencyKey: intentKey,
      }),
    onSuccess: (result) => {
      if (result.error || !result.data) {
        setModalError({ status: result.status, problem: result.error });
        return;
      }
      void messageApi.success("变更申请已提交，等待他人审核");
      setProposeOpen(false);
      refresh();
    },
  });

  const reviewMutation = useMutation({
    mutationFn: async () =>
      api.post("/master-data/review", {
        body: {
          id: selected!.change_id!,
          expected_version: selected!.change_version ?? 1,
          verdict,
          reason: reason.trim(),
        },
        idempotencyKey: intentKey,
      }),
    onSuccess: (result) => {
      if (result.error || !result.data) {
        setModalError({ status: result.status, problem: result.error });
        return;
      }
      void messageApi.success(verdict === "approve" ? "审核已通过，变更已生效" : "审核已驳回");
      setReviewOpen(false);
      setDrawerOpen(false);
      refresh();
    },
  });

  const disableMutation = useMutation({
    mutationFn: async () =>
      api.post("/master-data/disable", {
        body: { id: selected!.id, expected_version: selected!.row_ver, reason: reason.trim() },
        idempotencyKey: intentKey,
      }),
    onSuccess: (result) => {
      if (result.error || !result.data) {
        setModalError({ status: result.status, problem: result.error });
        return;
      }
      void messageApi.success("物料已停用，历史记录保留");
      setDisableOpen(false);
      setDrawerOpen(false);
      refresh();
    },
  });

  const columns: ColumnsType<MasterRow> = useMemo(
    () => [
      { title: "物料编码", dataIndex: "code", key: "code", width: 150 },
      { title: "单位", dataIndex: "uom", key: "uom", width: 100 },
      {
        title: "换算率",
        dataIndex: "factor",
        key: "factor",
        width: 110,
        align: "right",
        render: (value: string) => <span className="ns-num">{value}</span>,
      },
      { title: "来源映射", dataIndex: "external", key: "external", width: 180 },
      {
        title: "状态",
        dataIndex: "state",
        key: "state",
        width: 110,
        render: (value: string) => (
          <StatusTag status={value} label={STATE_LABELS[value] ?? value} />
        ),
      },
      {
        title: "有效起始",
        dataIndex: "valid_from",
        key: "valid_from",
        width: 220,
        render: (value?: string) => <DateTimeText value={value} fallback="待核验" />,
      },
      {
        title: "待审变更",
        dataIndex: "change_id",
        key: "change_id",
        width: 130,
        render: (value?: string) => (value ? <code>{value.slice(0, 8)}</code> : "—"),
      },
    ],
    [],
  );

  const busy = proposeMutation.isPending || reviewMutation.isPending || disableMutation.isPending;

  return (
    <>
      {contextHolder}
      <PageHeader
        objectName="主数据"
        objectCode="MASTER-DATA"
        title="主数据"
        subtitle="主数据变更需他人审核生效并记录新旧值与生效日；同一来源编码仅有一个有效映射；停用不删除历史。"
        dataTime={pageData?.as_of ? new Date(pageData.as_of).toLocaleString("zh-CN") : "待核验"}
        scope={session.orgId ? orgLabel(session.orgId) : "当前授权组织"}
        snapshot={pageData?.snapshot_id ?? "实时"}
        actions={
          <>
            <Button onClick={refresh}>刷新</Button>
            {canPropose ? (
              <Button type="primary" onClick={openPropose}>
                提交变更
              </Button>
            ) : null}
          </>
        }
      />

      <FilterBar
        onSubmit={() => {
          setApplied({ code: draftCode, state: draftState });
          setCursors([undefined]);
          setCursorIndex(0);
        }}
        onReset={() => {
          setDraftCode("");
          setDraftState(undefined);
          setApplied({ code: "", state: undefined });
          setCursors([undefined]);
          setCursorIndex(0);
        }}
      >
        <FilterField label="物料编码" htmlFor="md-code-filter">
          <Input
            id="md-code-filter"
            name="code"
            value={draftCode}
            onChange={(event) => setDraftCode(event.target.value)}
            placeholder="例如 MCU-3201"
            allowClear
          />
        </FilterField>
        <FilterField label="主数据状态" htmlFor="md-state-filter">
          <Select
            id="md-state-filter"
            aria-label="主数据状态"
            allowClear
            value={draftState}
            onChange={(value) => setDraftState(value)}
            style={{ minWidth: 160 }}
            options={[
              { value: "active", label: "生效中" },
              { value: "disabled", label: "已停用" },
              { value: "scheduled", label: "待生效" },
              { value: "pending_review", label: "待审核" },
            ]}
          />
        </FilterField>
      </FilterBar>

      {query.isLoading ? <LoadingState label="正在加载主数据" /> : null}
      {query.data && !query.data.ok ? (
        <ErrorState
          status={query.data.status}
          problem={query.data.problem}
          onRetry={() => void query.refetch()}
          onLogin={() => window.location.reload()}
        />
      ) : null}
      {query.data && query.data.ok ? (
        <DataTable<MasterRow>
          ariaLabel="主数据列表"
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
          rowAriaLabel={(row) => `查看物料 ${row.code}`}
          mobileFields={[
            { key: "code", label: "编码", render: (row) => row.code },
            { key: "uom", label: "单位", render: (row) => row.uom },
            { key: "factor", label: "换算率", render: (row) => row.factor },
            {
              key: "state",
              label: "状态",
              render: (row) => <StatusTag status={row.state} label={STATE_LABELS[row.state] ?? row.state} />,
            },
            { key: "external", label: "来源映射", render: (row) => row.external },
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
              description="可清除物料编码或状态筛选后重试。"
              onClear={() => {
                setDraftCode("");
                setDraftState(undefined);
                setApplied({ code: "", state: undefined });
                setCursors([undefined]);
                setCursorIndex(0);
              }}
            />
          }
        />
      ) : null}

      <DetailDrawer
        open={drawerOpen}
        title={selected ? `物料 ${selected.code}` : "物料详情"}
        onClose={() => setDrawerOpen(false)}
        ariaLabel="物料详情"
      >
        {selected ? (
          <div className="ns-detail-stack">
            <Descriptions column={1} bordered size="small">
              <Descriptions.Item label="物料编码">{selected.code}</Descriptions.Item>
              <Descriptions.Item label="单位">{selected.uom}</Descriptions.Item>
              <Descriptions.Item label="换算率">{selected.factor}</Descriptions.Item>
              <Descriptions.Item label="来源映射">{selected.external}</Descriptions.Item>
              <Descriptions.Item label="状态">
                <StatusTag status={selected.state} label={STATE_LABELS[selected.state] ?? selected.state} />
              </Descriptions.Item>
              <Descriptions.Item label="有效起始">
                <DateTimeText value={selected.valid_from} fallback="待核验" />
              </Descriptions.Item>
              <Descriptions.Item label="截止时间">
                {selected.valid_to ? <DateTimeText value={selected.valid_to} /> : "长期"}
              </Descriptions.Item>
              <Descriptions.Item label="待审变更">
                {selected.change_id ? `${selected.change_id}（版本 ${selected.change_version ?? 1}）` : "无"}
              </Descriptions.Item>
              <Descriptions.Item label="内容摘要">
                <code className="ns-digest">{selected.digest}</code>
              </Descriptions.Item>
            </Descriptions>
            {modalError ? <ErrorState status={modalError.status} problem={modalError.problem} /> : null}
            <div className="ns-approval-actions">
              {canReview && selected.change_id ? (
                <>
                  <Button type="primary" onClick={() => openReview("approve")}>
                    审核通过
                  </Button>
                  <Button danger onClick={() => openReview("reject")}>
                    审核驳回
                  </Button>
                </>
              ) : null}
              {canDisable && selected.state !== "disabled" ? (
                <Button danger onClick={openDisable}>
                  停用物料
                </Button>
              ) : null}
            </div>
          </div>
        ) : null}
      </DetailDrawer>

      <Modal
        open={proposeOpen}
        title="提交主数据变更"
        onCancel={() => setProposeOpen(false)}
        footer={null}
        destroyOnHidden
      >
        <div className="ns-detail-stack">
          <FilterField label="物料" htmlFor="prop-material">
            <Select
              id="prop-material"
              aria-label="物料"
              value={propMaterial}
              onChange={(value) => setPropMaterial(value)}
              options={rows
                .filter((row) => row.state !== "disabled")
                .map((row) => ({ value: row.id, label: row.code }))}
              style={{ width: "100%" }}
              placeholder="选择当前页物料"
            />
          </FilterField>
          <FilterField label="来源编码映射" htmlFor="prop-external">
            <Input
              id="prop-external"
              name="external"
              value={propExternal}
              onChange={(event) => setPropExternal(event.target.value)}
              placeholder="同一来源键仅允许一个有效映射"
            />
          </FilterField>
          <FilterField label="目标单位" htmlFor="prop-uom">
            <Input
              id="prop-uom"
              name="uom"
              value={propUom}
              onChange={(event) => setPropUom(event.target.value)}
              placeholder="例如 BOX"
            />
          </FilterField>
          <FilterField label="换算率" htmlFor="prop-factor">
            <Input
              id="prop-factor"
              name="factor"
              value={propFactor}
              onChange={(event) => setPropFactor(event.target.value)}
              placeholder="例如 12.5"
            />
          </FilterField>
          <FilterField label="生效时间（ISO，含时区）" htmlFor="prop-from">
            <Input
              id="prop-from"
              name="valid_from"
              value={propFrom}
              onChange={(event) => setPropFrom(event.target.value)}
            />
          </FilterField>
          {modalError ? <ErrorState status={modalError.status} problem={modalError.problem} /> : null}
          <Button
            type="primary"
            loading={busy}
            disabled={!propMaterial || !propExternal.trim() || !propUom.trim() || !propFactor.trim() || !propFrom.trim()}
            onClick={() => proposeMutation.mutate()}
          >
            提交申请
          </Button>
        </div>
      </Modal>

      <Modal
        open={reviewOpen}
        title={verdict === "approve" ? "审核通过主数据变更" : "驳回主数据变更"}
        onCancel={() => setReviewOpen(false)}
        footer={null}
        destroyOnHidden
      >
        <div className="ns-detail-stack">
          <Alert
            type="info"
            showIcon
            title="审核记录新旧值与生效日"
            description="申请人不能审核本人提交的变更；通过后在同一事务内切换物料单位与生效日并保留历史换算率。"
          />
          <FilterField label="审核意见" htmlFor="md-review-reason">
            <Input.TextArea
              id="md-review-reason"
              name="reason"
              value={reason}
              onChange={(event) => setReason(event.target.value)}
              rows={3}
              maxLength={2000}
              placeholder="请填写审核意见"
            />
          </FilterField>
          {modalError ? <ErrorState status={modalError.status} problem={modalError.problem} /> : null}
          <Button
            type="primary"
            danger={verdict === "reject"}
            loading={busy}
            disabled={!reason.trim()}
            onClick={() => reviewMutation.mutate()}
          >
            {verdict === "approve" ? "确认通过" : "确认驳回"}
          </Button>
        </div>
      </Modal>

      <Modal
        open={disableOpen}
        title={selected ? `停用物料：${selected.code}` : "停用物料"}
        onCancel={() => setDisableOpen(false)}
        footer={null}
        destroyOnHidden
      >
        <div className="ns-detail-stack">
          <Alert
            type="warning"
            showIcon
            title="停用不删除历史"
            description="停用后历史交易仍可查询，但禁止新增使用与新增变更；主数据不存在物理删除接口。"
          />
          <FilterField label="停用原因" htmlFor="md-disable-reason">
            <Input.TextArea
              id="md-disable-reason"
              name="reason"
              value={reason}
              onChange={(event) => setReason(event.target.value)}
              rows={3}
              maxLength={2000}
              placeholder="请填写停用原因"
            />
          </FilterField>
          {modalError ? <ErrorState status={modalError.status} problem={modalError.problem} /> : null}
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
    </>
  );
}
