import { useMemo, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, Button, Descriptions, Input, Modal, Select, Table, Tag, message } from "antd";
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

type IntelPage = components["schemas"]["IntelligenceRowPage"];
type IntelRow = components["schemas"]["IntelligenceRow"];
type IntelMatch = components["schemas"]["IntelligenceMatch"];
type SupplyRelation = components["schemas"]["IntelligenceSupplyRelation"];

interface QueryFailure {
  ok: false;
  status: number;
  problem?: Problem;
}
interface QuerySuccess {
  ok: true;
  page: IntelPage;
  status: number;
}

const STATE_LABELS: Record<string, { label: string; color: string }> = {
  pending: { label: "待核实", color: "blue" },
  confirmed: { label: "已核实转事件", color: "success" },
  dismissed: { label: "已排除", color: "default" },
};

function stateInfo(state?: string): { label: string; color: string } {
  return STATE_LABELS[state ?? ""] ?? { label: state ?? "—", color: "default" };
}

export function IntelligencePage() {
  const api = useApi();
  const session = useSession();
  const queryClient = useQueryClient();
  const [messageApi, contextHolder] = message.useMessage();
  const canIngest = hasPermission(session.permissions, "intelligence.ingest");
  const canConfirm = hasPermission(session.permissions, "intelligence.confirm");
  const canDismiss = hasPermission(session.permissions, "intelligence.dismiss");

  const [draftState, setDraftState] = useState<string | undefined>(undefined);
  const [draftSubject, setDraftSubject] = useState("");
  const [applied, setApplied] = useState<{ state?: string; subject?: string }>({});
  const [selectedRow, setSelectedRow] = useState<IntelRow | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [busy, setBusy] = useState(false);

  const [ingestOpen, setIngestOpen] = useState(false);
  const [inOrigin, setInOrigin] = useState("news-wire");
  const [inEventKey, setInEventKey] = useState("");
  const [inSubject, setInSubject] = useState("");
  const [inObserved, setInObserved] = useState("2026-12-19T10:00:00+00:00");
  const [inEvidence, setInEvidence] = useState<string | undefined>(undefined);
  const [ingestError, setIngestError] = useState<string | null>(null);

  const [confirmOpen, setConfirmOpen] = useState(false);
  const [confirmSubject, setConfirmSubject] = useState<string | undefined>(undefined);
  const [confirmEvidence, setConfirmEvidence] = useState<string | undefined>(undefined);
  const [confirmError, setConfirmError] = useState<string | null>(null);

  const [dismissOpen, setDismissOpen] = useState(false);
  const [dismissReason, setDismissReason] = useState("");
  const [dismissError, setDismissError] = useState<string | null>(null);

  const query = useQuery({
    queryKey: listQueryKey({
      resource: "intelligence",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: applied,
      cursor: null,
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && session.status === "authenticated"),
    queryFn: async (): Promise<QuerySuccess | QueryFailure> => {
      const result = await api.get("/intelligence", {
        query: {
          state: applied.state,
          subject: applied.subject || undefined,
          limit: 100,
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
  const summary = pageData?.summary ?? null;
  const files = useMemo(() => pageData?.files ?? [], [pageData]);

  const refresh = async (focusId?: string) => {
    await queryClient.invalidateQueries({ queryKey: ["list", "intelligence"] });
    const result = await query.refetch();
    if (focusId && result.data?.ok) {
      const updated = result.data.page.items.find((item) => item.id === focusId);
      if (updated) setSelectedRow(updated);
      else setDrawerOpen(false);
    }
  };

  const openIngest = () => {
    setInOrigin("news-wire");
    setInEventKey(`intel-${Date.now()}`);
    setInSubject("");
    setInObserved("2026-12-19T10:00:00+00:00");
    setInEvidence(undefined);
    setIngestError(null);
    setIngestOpen(true);
  };

  const submitIngest = async () => {
    setIngestError(null);
    if (!inOrigin.trim() || !inEventKey.trim() || !inSubject.trim() || !inObserved.trim()) {
      setIngestError("请填写来源、事件键、主体与发布时间");
      return;
    }
    if (!inEvidence) {
      setIngestError("请选择证据文件");
      return;
    }
    setBusy(true);
    try {
      const result = await api.post("/intelligence/ingest", {
        body: {
          origin: inOrigin.trim(),
          event_key: inEventKey.trim(),
          subject: inSubject.trim(),
          observed_at: inObserved.trim(),
          evidence_id: inEvidence,
        },
        idempotencyKey: createIntentKey(),
      });
      if (result.error || !result.data) {
        setIngestError(result.error?.message ?? `登记失败（${result.status}）`);
        return;
      }
      setIngestOpen(false);
      await refresh();
      messageApi.success("情报已登记：来源、发布时间与证据地址已保存，待人工匹配核实");
    } catch (error) {
      setIngestError(error instanceof Error ? error.message : "登记失败，请稍后重试");
    } finally {
      setBusy(false);
    }
  };

  const openConfirm = () => {
    setConfirmSubject(undefined);
    setConfirmEvidence(undefined);
    setConfirmError(null);
    setConfirmOpen(true);
  };

  const submitConfirm = async () => {
    if (!selectedRow) return;
    if (!confirmSubject) {
      setConfirmError("请选择唯一匹配主体");
      return;
    }
    if (!confirmEvidence) {
      setConfirmError("请选择核实证据文件");
      return;
    }
    setBusy(true);
    setConfirmError(null);
    try {
      const result = await api.post("/intelligence/confirm", {
        body: {
          id: selectedRow.id,
          expected_version: selectedRow.row_ver,
          subject_id: confirmSubject,
          evidence_id: confirmEvidence,
        },
        idempotencyKey: createIntentKey(),
      });
      if (result.error || !result.data) {
        setConfirmError(result.error?.message ?? `核实失败（${result.status}）`);
        await refresh(selectedRow.id);
        return;
      }
      setConfirmOpen(false);
      await refresh(selectedRow.id);
      messageApi.success("情报已核实并转为风险事件，可反查原情报与核实人");
    } catch (error) {
      setConfirmError(error instanceof Error ? error.message : "核实失败，请稍后重试");
    } finally {
      setBusy(false);
    }
  };

  const openDismiss = () => {
    setDismissReason("");
    setDismissError(null);
    setDismissOpen(true);
  };

  const submitDismiss = async () => {
    if (!selectedRow) return;
    if (!dismissReason.trim()) {
      setDismissError("请填写排除依据");
      return;
    }
    setBusy(true);
    setDismissError(null);
    try {
      const result = await api.post("/intelligence/dismiss", {
        body: {
          id: selectedRow.id,
          expected_version: selectedRow.row_ver,
          reason: dismissReason.trim(),
        },
        idempotencyKey: createIntentKey(),
      });
      if (result.error || !result.data) {
        setDismissError(result.error?.message ?? `排除失败（${result.status}）`);
        await refresh(selectedRow.id);
        return;
      }
      setDismissOpen(false);
      await refresh(selectedRow.id);
      messageApi.success("已排除情报并保留否决依据，未冻结任何供应商采购");
    } catch (error) {
      setDismissError(error instanceof Error ? error.message : "排除失败，请稍后重试");
    } finally {
      setBusy(false);
    }
  };

  const columns: ColumnsType<IntelRow> = useMemo(
    () => [
      {
        title: "情报主体 / 来源",
        key: "subject",
        width: 210,
        render: (_: unknown, row) => (
          <div>
            <div>{row.subject}</div>
            <div className="indicator-hint">{row.origin}</div>
          </div>
        ),
      },
      {
        title: "状态",
        key: "state",
        width: 130,
        render: (_: unknown, row) => {
          const info = stateInfo(row.state);
          return <Tag color={info.color}>{info.label}</Tag>;
        },
      },
      {
        title: "发布时间",
        key: "observed",
        width: 180,
        render: (_: unknown, row) => <DateTimeText value={row.observed_at} />,
      },
      {
        title: "候选主体（同名需人工消歧）",
        key: "candidates",
        width: 260,
        render: (_: unknown, row) => (
          <div>
            {(row.matches ?? []).length === 0 ? (
              <span className="indicator-hint">无匹配主体</span>
            ) : (
              (row.matches ?? []).map((match) => (
                <Tag key={match.id} color={match.subject_type === "supplier" ? "blue" : "cyan"}>
                  {match.subject_type === "supplier" ? "供应商" : "节点"} · {match.name}
                </Tag>
              ))
            )}
            {row.matched_name ? (
              <div className="indicator-hint">已核实主体：{row.matched_name}</div>
            ) : null}
          </div>
        ),
      },
      {
        title: "有效供货关系 / 置信度",
        key: "relations",
        width: 170,
        render: (_: unknown, row) =>
          `${(row.supply_relations ?? []).length} 条 / ${row.confidence ?? "0"}`,
      },
    ],
    [],
  );

  const matchColumns: ColumnsType<IntelMatch> = useMemo(
    () => [
      {
        title: "候选主体",
        key: "name",
        width: 200,
        render: (_: unknown, row) => (
          <div>
            <div>{row.name}</div>
            <div className="indicator-hint">
              {row.subject_type === "supplier" ? "供应商" : "节点"}
              {row.legal_no ? ` · ${row.legal_no}` : row.code ? ` · ${row.code}` : ""}
            </div>
          </div>
        ),
      },
      {
        title: "匹配原因",
        key: "reasons",
        width: 260,
        render: (_: unknown, row) => (row.reasons ?? []).join("；"),
      },
      {
        title: "有效供货关系",
        key: "relations",
        width: 160,
        render: (_: unknown, row) =>
          row.supply_relations.length === 0
            ? "无"
            : row.supply_relations
                .map((rel) => `${rel.supplier_name} → ${rel.site_code}`)
                .join("；"),
      },
    ],
    [],
  );

  const relationColumns: ColumnsType<SupplyRelation> = useMemo(
    () => [
      { title: "供应商", dataIndex: "supplier_name", key: "supplier_name", width: 180 },
      { title: "节点", dataIndex: "site_code", key: "site_code", width: 130 },
      { title: "物料", key: "material", width: 160, render: (_: unknown, row) => row.material_id.slice(0, 8) },
      {
        title: "有效期 / 原因",
        key: "valid",
        render: (_: unknown, row) => (
          <div>
            <div>
              <DateTimeText value={row.valid_from} />
              {row.valid_to ? (
                <>
                  {" ~ "}
                  <DateTimeText value={row.valid_to} />
                </>
              ) : (
                " ~ 长期"
              )}
            </div>
            <div className="indicator-hint">{row.reason}</div>
          </div>
        ),
      },
    ],
    [],
  );

  const fileOptions = files.map((file) => ({
    value: file.id,
    label: `${file.classification} · ${file.id.slice(-8)} · ${file.digest.slice(0, 8)}`,
  }));

  return (
    <>
      {contextHolder}
      <PageHeader
        objectName="外部情报"
        objectCode="INTELLIGENCE"
        title="外部情报"
        subtitle="登记带来源链接与发布时间的外部情报并保存证据地址；按供应商名称/法人号、节点编码与发布时点有效供货关系匹配候选主体并给出理由与置信度；同名或多候选不得自动归属，须人工选择唯一主体核实转事件并可反查原情报与核实人；排除保留依据且不冻结采购。"
        dataTime={pageData?.as_of ? new Date(pageData.as_of).toLocaleString("zh-CN") : "待核验"}
        scope={session.orgId ? orgLabel(session.orgId) : "当前授权组织"}
        snapshot="情报实时队列"
        actions={
          canIngest ? (
            <Button type="primary" onClick={openIngest}>
              登记情报
            </Button>
          ) : null
        }
      />

      <FilterBar
        ariaLabel="外部情报筛选"
        onSubmit={() => {
          setApplied({ state: draftState, subject: draftSubject.trim() || undefined });
        }}
        onReset={() => {
          setDraftState(undefined);
          setDraftSubject("");
          setApplied({});
        }}
      >
        <FilterField label="处理状态" htmlFor="intel-state">
          <Select
            id="intel-state"
            aria-label="处理状态"
            allowClear
            value={draftState}
            onChange={(value) => setDraftState(value)}
            placeholder="全部状态"
            style={{ minWidth: 150 }}
            options={Object.entries(STATE_LABELS).map(([value, info]) => ({
              value,
              label: info.label,
            }))}
          />
        </FilterField>
        <FilterField label="主体关键词" htmlFor="intel-subject-filter">
          <Input
            id="intel-subject-filter"
            aria-label="主体关键词"
            value={draftSubject}
            onChange={(event) => setDraftSubject(event.target.value)}
            placeholder="按情报主体筛选"
            style={{ minWidth: 200 }}
          />
        </FilterField>
      </FilterBar>

      {query.isLoading ? <LoadingState label="正在加载外部情报" /> : null}
      {query.data && !query.data.ok ? (
        <ErrorState
          status={query.data.status}
          problem={query.data.problem}
          onRetry={() => void query.refetch()}
          onLogin={() => window.location.reload()}
        />
      ) : null}
      {pageData ? (
        <>
          <div className="ns-grid" aria-label="外部情报汇总">
            <MetricCard title="情报总数">
              <span className="ns-metric-value">{summary?.total ?? rows.length}</span>
            </MetricCard>
            <MetricCard title="待核实">
              <span className="ns-metric-value">{summary?.pending ?? 0}</span>
            </MetricCard>
            <MetricCard title="同名/多候选歧义">
              <span className="ns-metric-value">{summary?.ambiguous ?? 0}</span>
            </MetricCard>
            <MetricCard title="已核实转事件 / 已排除">
              <span className="ns-metric-value">
                {summary?.confirmed ?? 0} / {summary?.dismissed ?? 0}
              </span>
            </MetricCard>
          </div>

          <Alert
            type="info"
            showIcon
            className="indicator-na-alert"
            title="主体消歧与采购冻结边界"
            description={summary?.note}
          />

          <section aria-label="外部情报列表">
            <h2 style={{ fontSize: 16 }}>外部情报队列（点击查看候选主体、匹配原因与有效供货关系）</h2>
            {rows.length === 0 ? (
              <EmptyState title="当前筛选下无外部情报" description="可点击登记情报录入新的外部信号。" />
            ) : (
              <DataTable<IntelRow>
                ariaLabel="外部情报列表"
                columns={columns}
                rows={rows}
                total={rows.length}
                page={1}
                pageSize={30}
                onPageChange={() => undefined}
                loading={query.isFetching}
                onRowActivate={(row) => {
                  setSelectedRow(row);
                  setDrawerOpen(true);
                }}
                rowAriaLabel={(row) => `查看情报 ${row.subject}`}
                mobileFields={[
                  { key: "subject", label: "情报主体", render: (row) => `${row.subject} · ${row.origin}` },
                  { key: "state", label: "状态", render: (row) => stateInfo(row.state).label },
                  {
                    key: "candidates",
                    label: "候选主体",
                    render: (row) =>
                      (row.matches ?? [])
                        .map((match) => match.name)
                        .join("、") || "无匹配主体",
                  },
                ]}
              />
            )}
          </section>
        </>
      ) : null}

      <DetailDrawer
        open={drawerOpen}
        onClose={() => setDrawerOpen(false)}
        width={760}
        title={selectedRow ? `情报 ${selectedRow.subject}` : "外部情报"}
        ariaLabel="外部情报详情"
      >
        {selectedRow ? (
          <div className="ns-detail-stack">
            <Alert
              type={
                selectedRow.state === "confirmed"
                  ? "success"
                  : selectedRow.state === "dismissed"
                    ? "info"
                    : (selectedRow.candidate_ids ?? []).length > 1
                      ? "warning"
                      : "info"
              }
              showIcon
              title={
                selectedRow.state === "confirmed"
                  ? "已核实并转为风险事件，可反查原情报与核实人"
                  : selectedRow.state === "dismissed"
                    ? "已排除：保留否决依据，未冻结采购"
                    : (selectedRow.candidate_ids ?? []).length > 1
                      ? "存在同名/多候选主体，不得自动归属，请选择唯一主体"
                      : "待人工核实"
              }
              description={
                selectedRow.state === "confirmed"
                  ? `风险事件 ${selectedRow.risk_id ?? "—"} · 核实人 ${selectedRow.confirmed_by ?? "—"} · 核实时间 ${
                      selectedRow.confirmed_at ?? "—"
                    }`
                  : selectedRow.state === "dismissed"
                    ? `排除依据：${selectedRow.dismiss_reason ?? "—"}；供应商采购状态未修改`
                    : "核实前不冻结采购；候选主体来自当前组织供应商与节点编码匹配。"
              }
            />
            <Descriptions column={1} bordered size="small">
              <Descriptions.Item label="来源 / 事件键">
                {selectedRow.origin} · {selectedRow.id.slice(0, 8)}
              </Descriptions.Item>
              <Descriptions.Item label="发布时间">
                <DateTimeText value={selectedRow.observed_at} />
              </Descriptions.Item>
              <Descriptions.Item label="证据地址">
                {selectedRow.evidence_url ?? selectedRow.evidence_id ?? "—"}
              </Descriptions.Item>
              <Descriptions.Item label="置信度 / 候选数">
                {selectedRow.confidence ?? "0"} · {(selectedRow.candidate_ids ?? []).length} 个候选
              </Descriptions.Item>
              <Descriptions.Item label="已核实主体">
                {selectedRow.matched_type
                  ? `${selectedRow.matched_type === "supplier" ? "供应商" : "节点"} · ${selectedRow.matched_name}`
                  : "未核实"}
              </Descriptions.Item>
              <Descriptions.Item label="内容摘要">
                <code className="ns-digest">{selectedRow.digest}</code>
              </Descriptions.Item>
            </Descriptions>
            <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
              {canConfirm && selectedRow.state === "pending" ? (
                <Button type="primary" onClick={openConfirm}>
                  核实转事件
                </Button>
              ) : null}
              {canDismiss && selectedRow.state === "pending" ? (
                <Button onClick={openDismiss}>排除</Button>
              ) : null}
            </div>
            <section aria-label="候选主体匹配">
              <h3>候选主体与匹配原因（{(selectedRow.matches ?? []).length}）</h3>
              <Table<IntelMatch>
                rowKey="id"
                size="small"
                pagination={false}
                scroll={{ x: 700 }}
                columns={matchColumns}
                dataSource={selectedRow.matches ?? []}
                aria-label="匹配主体表"
                locale={{ emptyText: "未匹配到当前组织供应商或节点" }}
              />
            </section>
            <section aria-label="有效供货关系">
              <h3>有效供货关系（发布时点有效，{(selectedRow.supply_relations ?? []).length}）</h3>
              <Table<SupplyRelation>
                rowKey="source_id"
                size="small"
                pagination={false}
                scroll={{ x: 700 }}
                columns={relationColumns}
                dataSource={selectedRow.supply_relations ?? []}
                aria-label="有效供货关系表"
                locale={{ emptyText: "无有效供货关系" }}
              />
            </section>
          </div>
        ) : null}
      </DetailDrawer>

      <Modal
        open={ingestOpen}
        title="登记情报"
        onCancel={() => setIngestOpen(false)}
        onOk={() => void submitIngest()}
        okText="提交登记"
        cancelText="取消"
        confirmLoading={busy}
        destroyOnHidden
      >
        <div className="policy-form">
          {ingestError ? <Alert type="error" showIcon title="登记失败" description={ingestError} /> : null}
          <Alert
            type="info"
            showIcon
            title="保存来源、发布时间与证据地址"
            description="同名或多候选主体不会自动归属，需在详情中选择唯一主体核实；证据文件须属当前组织且通过扫描。"
          />
          <div className="policy-form-grid">
            <label htmlFor="intel-ingest-origin">来源</label>
            <Input id="intel-ingest-origin" aria-label="来源" value={inOrigin} onChange={(e) => setInOrigin(e.target.value)} />
            <label htmlFor="intel-ingest-key">来源事件键</label>
            <Input id="intel-ingest-key" aria-label="来源事件键" value={inEventKey} onChange={(e) => setInEventKey(e.target.value)} />
            <label htmlFor="intel-ingest-subject">主体</label>
            <Input id="intel-ingest-subject" aria-label="情报主体" value={inSubject} onChange={(e) => setInSubject(e.target.value)} />
            <label htmlFor="intel-ingest-observed">发布时间（含时区）</label>
            <Input id="intel-ingest-observed" aria-label="发布时间" value={inObserved} onChange={(e) => setInObserved(e.target.value)} />
            <label htmlFor="intel-ingest-evidence">证据文件</label>
            <Select
              id="intel-ingest-evidence"
              aria-label="证据文件"
              showSearch
              optionFilterProp="label"
              value={inEvidence}
              onChange={(value) => setInEvidence(value)}
              placeholder="选择证据文件"
              options={fileOptions}
            />
          </div>
        </div>
      </Modal>

      <Modal
        open={confirmOpen}
        title="核实转事件"
        onCancel={() => setConfirmOpen(false)}
        onOk={() => void submitConfirm()}
        okText="确认核实"
        cancelText="取消"
        confirmLoading={busy}
        destroyOnHidden
      >
        <div className="policy-form">
          {confirmError ? <Alert type="error" showIcon title="核实失败" description={confirmError} /> : null}
          <Alert
            type="warning"
            showIcon
            title="请选择唯一匹配主体"
            description="同名或多候选主体必须人工消歧；核实后将创建风险事件并保留原情报与核实人反查关系。"
          />
          <div className="policy-form-grid">
            <label htmlFor="intel-confirm-subject">唯一主体</label>
            <Select
              id="intel-confirm-subject"
              aria-label="唯一主体"
              value={confirmSubject}
              onChange={(value) => setConfirmSubject(value)}
              placeholder="选择匹配主体"
              options={(selectedRow?.matches ?? []).map((match) => ({
                value: match.id,
                label: `${match.subject_type === "supplier" ? "供应商" : "节点"} · ${match.name} · ${match.id.slice(0, 8)}`,
              }))}
            />
            <label htmlFor="intel-confirm-evidence">核实证据文件</label>
            <Select
              id="intel-confirm-evidence"
              aria-label="核实证据文件"
              showSearch
              optionFilterProp="label"
              value={confirmEvidence}
              onChange={(value) => setConfirmEvidence(value)}
              placeholder="选择证据文件"
              options={fileOptions}
            />
          </div>
        </div>
      </Modal>

      <Modal
        open={dismissOpen}
        title="排除情报"
        onCancel={() => setDismissOpen(false)}
        onOk={() => void submitDismiss()}
        okText="确认排除"
        cancelText="取消"
        confirmLoading={busy}
        destroyOnHidden
      >
        <div className="policy-form">
          {dismissError ? <Alert type="error" showIcon title="排除失败" description={dismissError} /> : null}
          <Alert
            type="info"
            showIcon
            title="保留否决依据且不冻结采购"
            description="排除不会修改任何供应商状态，也不会停止或冻结采购；证据与原因继续留痕。"
          />
          <div className="policy-form-grid">
            <label htmlFor="intel-dismiss-reason">排除依据</label>
            <Input
              id="intel-dismiss-reason"
              aria-label="排除依据"
              value={dismissReason}
              onChange={(event) => setDismissReason(event.target.value)}
              placeholder="说明排除依据"
            />
          </div>
        </div>
      </Modal>
    </>
  );
}
