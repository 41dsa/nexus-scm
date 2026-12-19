import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Alert, Button, Descriptions, Input, InputNumber, Modal, Select, Table, Tag, message } from "antd";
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
import { DateTimeText, MetricCard } from "../shared/Metric";
import { EmptyState, ErrorState, LoadingState } from "../shared/States";

type KnowledgeRow = components["schemas"]["KnowledgeRow"];
type KnowledgePage = components["schemas"]["KnowledgeRowPage"];
type Citation = NonNullable<KnowledgeRow["citations"]>[number];

interface QueryFailure {
  ok: false;
  status: number;
  problem?: Problem;
}
interface QuerySuccess {
  ok: true;
  page: KnowledgePage;
  status: number;
}

const STATE_LABELS: Record<string, { label: string; color: string }> = {
  pending: { label: "待审核", color: "warning" },
  active: { label: "生效中", color: "success" },
  scheduled: { label: "待生效", color: "blue" },
  expired: { label: "已到期", color: "orange" },
  rejected: { label: "已驳回", color: "error" },
  revoked: { label: "已撤回", color: "default" },
  superseded: { label: "已被新修订替代", color: "default" },
};

function pad(value: number): string {
  return String(value).padStart(2, "0");
}

function toLocalInput(value: Date): string {
  return `${value.getFullYear()}-${pad(value.getMonth() + 1)}-${pad(value.getDate())}T${pad(
    value.getHours(),
  )}:${pad(value.getMinutes())}`;
}

function isoToLocalInput(value?: string): string {
  if (!value) return "";
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return "";
  return toLocalInput(parsed);
}

function stateLabel(value: string): { label: string; color: string } {
  return STATE_LABELS[value] ?? { label: value, color: "default" };
}

function orgText(orgId?: string): string {
  if (!orgId) return "—";
  const label = orgLabel(orgId);
  return label || `${orgId.slice(0, 8)}…`;
}

export function KnowledgePage() {
  const api = useApi();
  const session = useSession();
  const [messageApi, contextHolder] = message.useMessage();
  const canCreate = hasPermission(session.permissions, "knowledge.create");
  const canReview = hasPermission(session.permissions, "knowledge.review");
  const canRevoke = hasPermission(session.permissions, "knowledge.revoke");

  const [draftKeyword, setDraftKeyword] = useState("");
  const [draftState, setDraftState] = useState<string | undefined>(undefined);
  const [applied, setApplied] = useState<{ keyword: string; state?: string }>({ keyword: "" });
  const [cursors, setCursors] = useState<(string | undefined)[]>([undefined]);
  const [cursorIndex, setCursorIndex] = useState(0);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [busy, setBusy] = useState(false);

  const [createOpen, setCreateOpen] = useState(false);
  const [createFileId, setCreateFileId] = useState("");
  const [createSourceKey, setCreateSourceKey] = useState("");
  const [createRev, setCreateRev] = useState<number | null>(1);
  const [createValidFrom, setCreateValidFrom] = useState("");
  const [createValidTo, setCreateValidTo] = useState("");
  const [createError, setCreateError] = useState<string | null>(null);

  const [reviewMode, setReviewMode] = useState<"approve" | "reject" | "renew" | null>(null);
  const [reviewReason, setReviewReason] = useState("");
  const [reviewValidFrom, setReviewValidFrom] = useState("");
  const [reviewValidTo, setReviewValidTo] = useState("");
  const [reviewError, setReviewError] = useState<string | null>(null);

  const [revokeOpen, setRevokeOpen] = useState(false);
  const [revokeReason, setRevokeReason] = useState("");
  const [revokeError, setRevokeError] = useState<string | null>(null);

  const currentCursor = cursors[cursorIndex];
  const query = useQuery({
    queryKey: listQueryKey({
      resource: "knowledge",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: applied,
      cursor: currentCursor ?? null,
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && session.status === "authenticated"),
    queryFn: async (): Promise<QuerySuccess | QueryFailure> => {
      const result = await api.get("/knowledge", {
        query: {
          keyword: applied.keyword.trim() || undefined,
          state: applied.state,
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

  const pageData = query.data?.ok ? query.data.page : null;
  const rows = useMemo(() => pageData?.items ?? [], [pageData]);
  const selected = useMemo(
    () => (selectedId ? rows.find((row) => row.id === selectedId) ?? null : null),
    [rows, selectedId],
  );
  const counts = useMemo(() => {
    const active = rows.filter((row) => row.state === "active").length;
    const pending = rows.filter((row) => row.state === "pending").length;
    const invalidCitations = rows.reduce(
      (sum, row) => sum + (row.invalid_citation_count ?? 0),
      0,
    );
    return { active, pending, invalidCitations };
  }, [rows]);

  const openCreateModal = () => {
    const now = new Date();
    const later = new Date(now.getTime() + 90 * 24 * 3600 * 1000);
    setCreateFileId("");
    setCreateSourceKey("");
    setCreateRev(1);
    setCreateValidFrom(toLocalInput(now));
    setCreateValidTo(toLocalInput(later));
    setCreateError(null);
    setCreateOpen(true);
  };

  const handleCreate = async () => {
    if (!createFileId.trim()) {
      setCreateError("请填写已上传并通过扫描的文件编号");
      return;
    }
    if (!createSourceKey.trim()) {
      setCreateError("请填写来源标识");
      return;
    }
    const validFromDate = new Date(createValidFrom);
    if (Number.isNaN(validFromDate.getTime())) {
      setCreateError("生效时间格式无效");
      return;
    }
    let validToIso: string | undefined;
    if (createValidTo) {
      const validToDate = new Date(createValidTo);
      if (Number.isNaN(validToDate.getTime())) {
        setCreateError("失效时间格式无效");
        return;
      }
      validToIso = validToDate.toISOString();
    }
    setBusy(true);
    setCreateError(null);
    try {
      const result = await api.post("/knowledge/create", {
        body: {
          file_id: createFileId.trim(),
          source_key: createSourceKey.trim(),
          rev: createRev ?? 1,
          valid_from: validFromDate.toISOString(),
          ...(validToIso ? { valid_to: validToIso } : {}),
        } as components["schemas"]["KnowledgeCreateInput"],
        idempotencyKey: createIntentKey(),
      });
      if (result.error || !result.data) {
        setCreateError(result.error?.message ?? `录入失败（${result.status}）`);
        return;
      }
      setCreateOpen(false);
      await query.refetch();
      messageApi.success("已录入知识条目，待审核通过后进入检索索引");
    } catch (error) {
      setCreateError(error instanceof Error ? error.message : "录入失败，请稍后重试");
    } finally {
      setBusy(false);
    }
  };

  const openReviewModal = (mode: "approve" | "reject" | "renew") => {
    if (!selected) return;
    setReviewMode(mode);
    setReviewReason("");
    setReviewError(null);
    setReviewValidFrom(isoToLocalInput(selected.valid_from) || toLocalInput(new Date()));
    setReviewValidTo(
      isoToLocalInput(selected.valid_to) ||
        toLocalInput(new Date(Date.now() + 90 * 24 * 3600 * 1000)),
    );
  };

  const handleReview = async () => {
    if (!selected || !reviewMode) return;
    const verdict = reviewMode === "reject" ? "reject" : "approve";
    if (!reviewReason.trim()) {
      setReviewError("请填写审核说明");
      return;
    }
    let validFromIso: string | undefined;
    let validToIso: string | undefined;
    if (verdict === "approve") {
      const fromDate = new Date(reviewValidFrom);
      const toDate = reviewValidTo ? new Date(reviewValidTo) : null;
      if (Number.isNaN(fromDate.getTime())) {
        setReviewError("生效时间格式无效");
        return;
      }
      if (reviewValidTo && (!toDate || Number.isNaN(toDate.getTime()))) {
        setReviewError("失效时间格式无效");
        return;
      }
      validFromIso = fromDate.toISOString();
      validToIso = toDate ? toDate.toISOString() : undefined;
    }
    setBusy(true);
    setReviewError(null);
    try {
      const result = await api.post("/knowledge/review", {
        body: {
          id: selected.id,
          expected_version: selected.row_ver,
          verdict,
          reason: reviewReason.trim(),
          ...(validFromIso ? { valid_from: validFromIso } : {}),
          ...(validToIso ? { valid_to: validToIso } : {}),
        } as components["schemas"]["KnowledgeReviewInput"],
        idempotencyKey: createIntentKey(),
      });
      if (result.error || !result.data) {
        setReviewError(result.error?.message ?? `审核失败（${result.status}）`);
        return;
      }
      setReviewMode(null);
      await query.refetch();
      messageApi.success(verdict === "approve" ? "审核通过，条目已进入检索索引" : "已驳回，条目未进入检索索引");
    } catch (error) {
      setReviewError(error instanceof Error ? error.message : "审核失败，请稍后重试");
    } finally {
      setBusy(false);
    }
  };

  const openRevokeModal = () => {
    setRevokeReason("");
    setRevokeError(null);
    setRevokeOpen(true);
  };

  const handleRevoke = async () => {
    if (!selected) return;
    if (!revokeReason.trim()) {
      setRevokeError("请填写撤回原因");
      return;
    }
    setBusy(true);
    setRevokeError(null);
    try {
      const result = await api.post("/knowledge/revoke", {
        body: {
          id: selected.id,
          expected_version: selected.row_ver,
          reason: revokeReason.trim(),
        },
        idempotencyKey: createIntentKey(),
      });
      if (result.error || !result.data) {
        setRevokeError(result.error?.message ?? `撤回失败（${result.status}）`);
        return;
      }
      setRevokeOpen(false);
      await query.refetch();
      messageApi.success("已撤回：不再进入新答案，历史引用已标记失效");
    } catch (error) {
      setRevokeError(error instanceof Error ? error.message : "撤回失败，请稍后重试");
    } finally {
      setBusy(false);
    }
  };

  const columns: ColumnsType<KnowledgeRow> = useMemo(
    () => [
      {
        title: "来源 / 修订",
        key: "source",
        width: 220,
        render: (_: unknown, row) => (
          <div>
            <div>
              {row.source_key} · rev{row.rev}
            </div>
            <div className="indicator-hint">{row.fragment}</div>
          </div>
        ),
      },
      {
        title: "状态",
        key: "state",
        width: 120,
        render: (_: unknown, row) => {
          const style = stateLabel(row.state);
          return (
            <Tag color={style.color} aria-label={`知识状态：${style.label}`}>
              {style.label}
            </Tag>
          );
        },
      },
      {
        title: "可用范围",
        dataIndex: "org_id",
        key: "org_id",
        width: 110,
        render: (value?: string) => orgText(value),
      },
      {
        title: "有效期",
        key: "validity",
        width: 280,
        render: (_: unknown, row) => (
          <div>
            <div>
              <DateTimeText value={row.valid_from} />
            </div>
            <div className="indicator-hint">
              {row.valid_to ? (
                <>
                  至 <DateTimeText value={row.valid_to} />
                </>
              ) : (
                "长期有效"
              )}
            </div>
          </div>
        ),
      },
      {
        title: "分片 / 引用",
        key: "chunks",
        width: 150,
        render: (_: unknown, row) => (
          <div>
            <div>
              {row.chunk_count ?? 0} 片 / {row.citation_count ?? 0} 引用
            </div>
            {(row.invalid_citation_count ?? 0) > 0 ? (
              <Tag color="error">失效引用 {row.invalid_citation_count}</Tag>
            ) : null}
          </div>
        ),
      },
      {
        title: "审核人 / 时间",
        key: "review",
        width: 170,
        render: (_: unknown, row) =>
          row.reviewed_at ? (
            <div>
              <div>{row.reviewer_id ? `${row.reviewer_id.slice(0, 8)}…` : "—"}</div>
              <div className="indicator-hint">
                <DateTimeText value={row.reviewed_at} />
              </div>
            </div>
          ) : (
            "待审核"
          ),
      },
    ],
    [],
  );

  const citationColumns: ColumnsType<Citation> = useMemo(
    () => [
      {
        title: "回答运行",
        dataIndex: "run_id",
        key: "run_id",
        width: 110,
        render: (value: string) => `${value.slice(0, 8)}…`,
      },
      {
        title: "定位",
        dataIndex: "locator",
        key: "locator",
        width: 140,
        render: (value: string) => value.split(":").slice(-2).join(":"),
      },
      { title: "引用片段", dataIndex: "fragment", key: "fragment" },
      {
        title: "引用状态",
        dataIndex: "invalid",
        key: "invalid",
        width: 100,
        render: (value: boolean) =>
          value ? (
            <Tag color="error" aria-label="引用已失效">
              已失效
            </Tag>
          ) : (
            <Tag color="success" aria-label="引用有效">
              有效
            </Tag>
          ),
      },
    ],
    [],
  );

  return (
    <>
      {contextHolder}
      <PageHeader
        objectName="企业知识库"
        objectCode="KNOWLEDGE"
        title="企业知识库"
        subtitle="维护供助手检索的知识条目：录入、审核、索引、引用与撤回并保留修订历史；仅审核生效条目进入检索索引，撤回后不再进入新答案且历史引用显示已失效。"
        dataTime={pageData?.as_of ? new Date(pageData.as_of).toLocaleString("zh-CN") : "待核验"}
        scope={session.orgId ? orgLabel(session.orgId) : "当前授权组织"}
        snapshot={pageData?.snapshot_id ? `${pageData.snapshot_id.slice(0, 8)}…` : "实时"}
        actions={
          canCreate ? (
            <Button type="primary" onClick={openCreateModal}>
              录入文档
            </Button>
          ) : null
        }
      />

      <FilterBar
        ariaLabel="知识库筛选"
        onSubmit={() => {
          setApplied({ keyword: draftKeyword.trim(), state: draftState });
          setCursors([undefined]);
          setCursorIndex(0);
        }}
        onReset={() => {
          setDraftKeyword("");
          setDraftState(undefined);
          setApplied({ keyword: "" });
          setCursors([undefined]);
          setCursorIndex(0);
        }}
      >
        <FilterField label="关键字" htmlFor="knowledge-keyword">
          <Input
            id="knowledge-keyword"
            aria-label="知识关键字"
            value={draftKeyword}
            onChange={(event) => setDraftKeyword(event.target.value)}
            placeholder="来源或正文关键字"
            allowClear
            style={{ minWidth: 210 }}
          />
        </FilterField>
        <FilterField label="状态" htmlFor="knowledge-state">
          <Select
            id="knowledge-state"
            aria-label="知识状态"
            allowClear
            value={draftState}
            onChange={(value) => setDraftState(value)}
            style={{ minWidth: 170 }}
            options={Object.entries(STATE_LABELS).map(([value, style]) => ({
              value,
              label: style.label,
            }))}
          />
        </FilterField>
      </FilterBar>

      {query.isLoading ? <LoadingState label="正在加载企业知识库" /> : null}
      {query.data && !query.data.ok ? (
        <ErrorState
          status={query.data.status}
          problem={query.data.problem}
          onRetry={() => void query.refetch()}
          onLogin={() => window.location.reload()}
        />
      ) : null}
      {query.data && query.data.ok ? (
        <>
          <div className="ns-grid" aria-label="知识库汇总">
            <MetricCard title="知识条目">
              <span className="ns-metric-value">{rows.length}</span>
            </MetricCard>
            <MetricCard title="生效中">
              <span className="ns-metric-value">{counts.active}</span>
            </MetricCard>
            <MetricCard title="待审核">
              <span className="ns-metric-value">{counts.pending}</span>
            </MetricCard>
            <MetricCard title="历史失效引用">
              <span className="ns-metric-value">{counts.invalidCitations}</span>
            </MetricCard>
          </div>

          {rows.length === 0 ? (
            <EmptyState
              title="当前条件下无知识条目"
              description="可调整关键字或状态筛选，或录入新的企业文档。"
              onClear={() => {
                setDraftKeyword("");
                setDraftState(undefined);
                setApplied({ keyword: "" });
                setCursors([undefined]);
                setCursorIndex(0);
              }}
            />
          ) : (
            <DataTable<KnowledgeRow>
              ariaLabel="企业知识库列表"
              columns={columns}
              rows={rows}
              total={rows.length}
              page={1}
              pageSize={30}
              onPageChange={() => undefined}
              loading={query.isFetching}
              onRowActivate={(row) => {
                setSelectedId(row.id);
                setDrawerOpen(true);
              }}
              rowAriaLabel={(row) => `查看知识条目 ${row.source_key} rev${row.rev}`}
              mobileFields={[
                {
                  key: "source",
                  label: "来源 / 修订",
                  render: (row) => `${row.source_key} rev${row.rev}`,
                },
                {
                  key: "state",
                  label: "状态",
                  render: (row) => stateLabel(row.state).label,
                },
                {
                  key: "chunks",
                  label: "分片 / 引用",
                  render: (row) =>
                    `${row.chunk_count ?? 0} 片 / ${row.citation_count ?? 0} 引用${
                      (row.invalid_citation_count ?? 0) > 0
                        ? `（失效 ${row.invalid_citation_count}）`
                        : ""
                    }`,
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
            />
          )}
        </>
      ) : null}

      <DetailDrawer
        open={drawerOpen}
        onClose={() => setDrawerOpen(false)}
        width={700}
        title={selected ? `知识条目 ${selected.source_key} rev${selected.rev}` : "知识条目详情"}
        ariaLabel="知识条目详情"
        footer={
          selected ? (
            <div className="policy-drawer-actions">
              {canReview && selected.state === "pending" ? (
                <>
                  <Button danger onClick={() => openReviewModal("reject")}>
                    驳回
                  </Button>
                  <Button type="primary" onClick={() => openReviewModal("approve")}>
                    审核通过
                  </Button>
                </>
              ) : null}
              {canReview && selected.state === "expired" ? (
                <Button type="primary" onClick={() => openReviewModal("renew")}>
                  续期复审
                </Button>
              ) : null}
              {canRevoke && (selected.state === "active" || selected.state === "scheduled") ? (
                <Button danger onClick={openRevokeModal}>
                  撤回资料
                </Button>
              ) : null}
            </div>
          ) : null
        }
      >
        {selected ? (
          <div className="ns-detail-stack">
            {selected.state === "pending" ? (
              <Alert
                type="info"
                showIcon
                title="待审核：尚未进入检索索引"
                description="审核通过前不会被助手检索引用；请由非录入人的审核人复审。"
              />
            ) : null}
            {selected.state === "rejected" ? (
              <Alert
                type="error"
                showIcon
                title="已驳回：不进入检索索引"
                description={selected.review_reason ?? "审核已驳回，条目不会进入检索索引。"}
              />
            ) : null}
            {selected.state === "expired" ? (
              <Alert
                type="warning"
                showIcon
                title="已到期：未经续期已退出当前检索"
                description="到期条目不再进入新答案；可填写新的失效时间进行续期复审。"
              />
            ) : null}
            {selected.state === "revoked" ? (
              <Alert
                type="warning"
                showIcon
                title="已撤回：不再进入新答案，历史引用已标记失效"
                description={selected.revoke_reason ?? "资料已撤回，历史回答中的引用显示为已失效。"}
              />
            ) : null}
            {selected.state === "superseded" ? (
              <Alert
                type="info"
                showIcon
                title="已被同来源新修订替代"
                description="旧修订退出当前检索索引，历史引用按失效处理。"
              />
            ) : null}
            {selected.state === "scheduled" ? (
              <Alert
                type="info"
                showIcon
                title="待生效"
                description="尚未到生效时间，暂不进入检索索引。"
              />
            ) : null}
            <Descriptions column={1} bordered size="small">
              <Descriptions.Item label="来源 / 修订">
                {selected.source_key} · rev{selected.rev}
              </Descriptions.Item>
              <Descriptions.Item label="状态">
                {stateLabel(selected.state).label}
              </Descriptions.Item>
              <Descriptions.Item label="可见范围">{orgText(selected.org_id)}</Descriptions.Item>
              <Descriptions.Item label="来源文件">
                {selected.file_id ? `${selected.file_id.slice(0, 8)}…` : "—"}
              </Descriptions.Item>
              <Descriptions.Item label="生效时间">
                <DateTimeText value={selected.valid_from} />
              </Descriptions.Item>
              <Descriptions.Item label="失效时间">
                {selected.valid_to ? <DateTimeText value={selected.valid_to} /> : "长期有效"}
              </Descriptions.Item>
              <Descriptions.Item label="录入人 / 时间">
                {selected.created_by ? `${selected.created_by.slice(0, 8)}…` : "—"} ·{" "}
                {selected.created_at ? <DateTimeText value={selected.created_at} /> : "—"}
              </Descriptions.Item>
              <Descriptions.Item label="审核人 / 时间">
                {selected.reviewer_id ? `${selected.reviewer_id.slice(0, 8)}…` : "未审核"} ·{" "}
                {selected.reviewed_at ? <DateTimeText value={selected.reviewed_at} /> : "—"}
              </Descriptions.Item>
              {selected.review_reason ? (
                <Descriptions.Item label="审核说明">{selected.review_reason}</Descriptions.Item>
              ) : null}
              {selected.revoked_at ? (
                <Descriptions.Item label="撤回时间">
                  <DateTimeText value={selected.revoked_at} />
                </Descriptions.Item>
              ) : null}
              {selected.revoke_reason ? (
                <Descriptions.Item label="撤回原因">{selected.revoke_reason}</Descriptions.Item>
              ) : null}
              <Descriptions.Item label="分片 / 引用">
                {selected.chunk_count ?? 0} 片 · {selected.citation_count ?? 0} 条历史引用 ·{" "}
                {selected.invalid_citation_count ?? 0} 条已失效
              </Descriptions.Item>
              <Descriptions.Item label="内容摘要">
                <code className="ns-digest">{selected.digest}</code>
              </Descriptions.Item>
            </Descriptions>

            <section aria-label="检索分片" className="indicator-detail-section">
              <h3>检索分片</h3>
              {selected.chunks && selected.chunks.length > 0 ? (
                <ol className="knowledge-chunk-list">
                  {selected.chunks.map((chunk) => (
                    <li key={chunk.id}>
                      <strong>第 {chunk.seq} 段</strong>
                      <p>{chunk.content}</p>
                    </li>
                  ))}
                </ol>
              ) : (
                <p className="indicator-hint">暂无正文分片。</p>
              )}
            </section>

            <section aria-label="历史引用" className="indicator-detail-section">
              <h3>历史引用</h3>
              {selected.citations && selected.citations.length > 0 ? (
                <Table<Citation>
                  rowKey="id"
                  size="small"
                  pagination={false}
                  scroll={{ x: 640 }}
                  columns={citationColumns}
                  dataSource={selected.citations}
                  aria-label="历史引用表"
                />
              ) : (
                <p className="indicator-hint">
                  该条目尚未被历史回答引用；撤回后同样不会进入新答案。
                </p>
              )}
            </section>
          </div>
        ) : null}
      </DetailDrawer>

      <Modal
        open={createOpen}
        title="录入企业文档"
        onCancel={() => setCreateOpen(false)}
        onOk={() => void handleCreate()}
        okText="保存待审"
        cancelText="取消"
        confirmLoading={busy}
        width={620}
        destroyOnHidden
      >
        <div className="policy-form">
          {createError ? <Alert type="error" showIcon title="录入失败" description={createError} /> : null}
          <div className="policy-form-grid">
            <label htmlFor="knowledge-file-id">文件编号</label>
            <Input
              id="knowledge-file-id"
              aria-label="来源文件编号"
              value={createFileId}
              onChange={(event) => setCreateFileId(event.target.value)}
              placeholder="已上传并通过扫描的文件 UUID"
            />
            <label htmlFor="knowledge-source-key">来源标识</label>
            <Input
              id="knowledge-source-key"
              aria-label="来源标识"
              value={createSourceKey}
              onChange={(event) => setCreateSourceKey(event.target.value)}
              placeholder="如 SOP-库存覆盖-01"
            />
            <label htmlFor="knowledge-rev">修订号</label>
            <InputNumber
              id="knowledge-rev"
              aria-label="修订号"
              min={1}
              value={createRev}
              onChange={(value) => setCreateRev(typeof value === "number" ? value : null)}
              style={{ width: "100%" }}
            />
            <label htmlFor="knowledge-valid-from">生效时间</label>
            <Input
              id="knowledge-valid-from"
              type="datetime-local"
              aria-label="生效时间"
              value={createValidFrom}
              onChange={(event) => setCreateValidFrom(event.target.value)}
            />
            <label htmlFor="knowledge-valid-to">失效时间</label>
            <Input
              id="knowledge-valid-to"
              type="datetime-local"
              aria-label="失效时间"
              value={createValidTo}
              onChange={(event) => setCreateValidTo(event.target.value)}
            />
          </div>
          <Alert
            type="info"
            showIcon
            title="审核前不进入检索索引"
            description="录入后状态为待审核，须由非录入人的审核人复审通过后才生效；来源、可见组织与有效期随条目冻结。"
          />
        </div>
      </Modal>

      <Modal
        open={reviewMode !== null}
        title={
          reviewMode === "reject"
            ? "驳回知识条目"
            : reviewMode === "renew"
              ? "到期续期复审"
              : "审核通过知识条目"
        }
        onCancel={() => setReviewMode(null)}
        onOk={() => void handleReview()}
        okText={reviewMode === "reject" ? "确认驳回" : reviewMode === "renew" ? "确认续期" : "确认通过"}
        okButtonProps={{ danger: reviewMode === "reject" }}
        cancelText="取消"
        confirmLoading={busy}
        destroyOnHidden
      >
        <div className="policy-form">
          {reviewError ? <Alert type="error" showIcon title="操作失败" description={reviewError} /> : null}
          {reviewMode === "approve" || reviewMode === "renew" ? (
            <div className="policy-form-grid">
              <label htmlFor="knowledge-review-from">生效时间</label>
              <Input
                id="knowledge-review-from"
                type="datetime-local"
                aria-label="审核生效时间"
                value={reviewValidFrom}
                onChange={(event) => setReviewValidFrom(event.target.value)}
              />
              <label htmlFor="knowledge-review-to">失效时间</label>
              <Input
                id="knowledge-review-to"
                type="datetime-local"
                aria-label="审核失效时间"
                value={reviewValidTo}
                onChange={(event) => setReviewValidTo(event.target.value)}
              />
            </div>
          ) : null}
          <div className="policy-form-grid">
            <label htmlFor="knowledge-review-reason">审核说明</label>
            <Input.TextArea
              id="knowledge-review-reason"
              aria-label="审核说明"
              rows={3}
              value={reviewReason}
              onChange={(event) => setReviewReason(event.target.value)}
              placeholder="请填写审核通过或驳回依据"
            />
          </div>
        </div>
      </Modal>

      <Modal
        open={revokeOpen}
        title="撤回知识条目"
        onCancel={() => setRevokeOpen(false)}
        onOk={() => void handleRevoke()}
        okText="确认撤回"
        okButtonProps={{ danger: true }}
        cancelText="取消"
        confirmLoading={busy}
        destroyOnHidden
      >
        <div className="policy-form">
          {revokeError ? <Alert type="error" showIcon title="撤回失败" description={revokeError} /> : null}
          <Alert
            type="warning"
            showIcon
            title="撤回影响"
            description="撤回后该资料不再进入新答案，所有历史回答引用显示已失效；操作保留修订历史与审计记录。"
          />
          <div className="policy-form-grid">
            <label htmlFor="knowledge-revoke-reason">撤回原因</label>
            <Input.TextArea
              id="knowledge-revoke-reason"
              aria-label="撤回原因"
              rows={3}
              value={revokeReason}
              onChange={(event) => setRevokeReason(event.target.value)}
              placeholder="请填写撤回依据"
            />
          </div>
        </div>
      </Modal>
    </>
  );
}
