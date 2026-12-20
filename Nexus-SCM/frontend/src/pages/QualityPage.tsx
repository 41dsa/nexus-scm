import { useMemo, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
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
import { DateTimeText, MetricCard } from "../shared/Metric";
import { EmptyState, ErrorState, LoadingState } from "../shared/States";

type QualityRow = components["schemas"]["QualityRow"];
type QualityPageData = components["schemas"]["QualityRowPage"];

interface QueryFailure {
  ok: false;
  status: number;
  problem?: Problem;
}
interface QuerySuccess {
  ok: true;
  page: QualityPageData;
  status: number;
}

const STATE_LABELS: Record<string, { label: string; color: string }> = {
  open: { label: "待处理", color: "red" },
  fixed: { label: "待复验", color: "orange" },
  verified: { label: "复验通过", color: "success" },
};

const RULE_LABELS: Record<string, string> = {
  invalid_checksum: "校验和格式无效",
  future_timestamp: "发生时间晚于当前",
  orphan_reference: "引用对象不存在",
  batch_count_mismatch: "批次行数不一致",
  import_rejected: "导入预检拒绝",
  legacy: "历史隔离问题",
};

function stateInfo(state?: string): { label: string; color: string } {
  return STATE_LABELS[state ?? ""] ?? { label: state ?? "—", color: "default" };
}

export function QualityPage() {
  const api = useApi();
  const session = useSession();
  const queryClient = useQueryClient();
  const [messageApi, contextHolder] = message.useMessage();
  const canScan = hasPermission(session.permissions, "quality.scan");
  const canFix = hasPermission(session.permissions, "quality.fix");
  const canVerify = hasPermission(session.permissions, "quality.verify");

  const [draftState, setDraftState] = useState<string | undefined>(undefined);
  const [draftBatch, setDraftBatch] = useState<string | undefined>(undefined);
  const [applied, setApplied] = useState<{ state?: string; batchId?: string }>({});
  const [selectedRow, setSelectedRow] = useState<QualityRow | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);

  const [scanOpen, setScanOpen] = useState(false);
  const [scanBatch, setScanBatch] = useState<string | undefined>(undefined);
  const [scanError, setScanError] = useState<string | null>(null);

  const [fixOpen, setFixOpen] = useState(false);
  const [fixFile, setFixFile] = useState<string | undefined>(undefined);
  const [fixReason, setFixReason] = useState("");
  const [fixError, setFixError] = useState<string | null>(null);

  const [verifyOpen, setVerifyOpen] = useState(false);
  const [verifyFile, setVerifyFile] = useState<string | undefined>(undefined);
  const [verifyError, setVerifyError] = useState<string | null>(null);

  const [busy, setBusy] = useState(false);

  const query = useQuery({
    queryKey: listQueryKey({
      resource: "quality",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: applied,
      cursor: null,
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && session.status === "authenticated"),
    queryFn: async (): Promise<QuerySuccess | QueryFailure> => {
      const result = await api.get("/quality", {
        query: {
          state: applied.state,
          batch_id: applied.batchId,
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
  const batches = useMemo(() => pageData?.batches ?? [], [pageData]);
  const files = useMemo(() => pageData?.files ?? [], [pageData]);

  const waitJob = async (jobId: string) => {
    const job = await api.get("/jobs/{job_id}", { path: { job_id: jobId } });
    if (!job.data) {
      return { ok: false as const, message: job.error?.message ?? `任务状态查询失败（${job.status}）` };
    }
    const data = job.data as unknown as {
      state: string;
      result_ids?: string[];
      error?: { message?: string };
    };
    if (data.state === "failed") {
      return { ok: false as const, message: data.error?.message ?? "任务执行失败" };
    }
    return { ok: true as const, resultIds: data.result_ids ?? [] };
  };

  const refreshQuality = async (focusId?: string) => {
    await queryClient.invalidateQueries({ queryKey: ["list", "quality"] });
    const result = await query.refetch();
    if (focusId && result.data?.ok) {
      const updated = result.data.page.items.find((item) => item.id === focusId);
      if (updated) {
        setSelectedRow(updated);
      } else {
        setDrawerOpen(false);
      }
    }
  };

  const openScan = () => {
    setScanBatch(undefined);
    setScanError(null);
    setScanOpen(true);
  };

  const submitScan = async () => {
    if (!scanBatch) {
      setScanError("请选择需要扫描的接入批次");
      return;
    }
    setBusy(true);
    setScanError(null);
    try {
      const result = await api.post("/quality/scan", {
        body: { batch_id: scanBatch },
        idempotencyKey: createIntentKey(),
      });
      if (result.error || !result.data) {
        setScanError(result.error?.message ?? `扫描失败（${result.status}）`);
        return;
      }
      const job = await waitJob(result.data.job_id);
      if (!job.ok) {
        setScanError(job.message);
        await refreshQuality();
        return;
      }
      setScanOpen(false);
      await refreshQuality();
      messageApi.success(`批次扫描完成：问题行 ${job.resultIds.length} 条，原始行已保留`);
    } catch (error) {
      setScanError(error instanceof Error ? error.message : "扫描失败，请稍后重试");
    } finally {
      setBusy(false);
    }
  };

  const openFix = () => {
    setFixFile(undefined);
    setFixReason("");
    setFixError(null);
    setFixOpen(true);
  };

  const submitFix = async () => {
    if (!selectedRow) return;
    if (!fixFile) {
      setFixError("请选择已通过扫描的修正文件");
      return;
    }
    if (!fixReason.trim()) {
      setFixError("请填写修正原因");
      return;
    }
    setBusy(true);
    setFixError(null);
    try {
      const result = await api.post("/quality/fix", {
        body: {
          id: selectedRow.id,
          expected_version: selectedRow.row_ver,
          file_id: fixFile,
          reason: fixReason.trim(),
        },
        idempotencyKey: createIntentKey(),
      });
      if (result.error || !result.data) {
        setFixError(result.error?.message ?? `修正失败（${result.status}）`);
        await refreshQuality(selectedRow.id);
        return;
      }
      const job = await waitJob(result.data.job_id);
      if (!job.ok) {
        setFixError(job.message);
        await refreshQuality(selectedRow.id);
        return;
      }
      setFixOpen(false);
      await refreshQuality(selectedRow.id);
      messageApi.success("已修正并重放，等待复验通过后恢复可计算状态");
    } catch (error) {
      setFixError(error instanceof Error ? error.message : "修正失败，请稍后重试");
    } finally {
      setBusy(false);
    }
  };

  const openVerify = () => {
    setVerifyFile(undefined);
    setVerifyError(null);
    setVerifyOpen(true);
  };

  const submitVerify = async () => {
    if (!selectedRow) return;
    if (!verifyFile) {
      setVerifyError("请选择复验证据文件");
      return;
    }
    setBusy(true);
    setVerifyError(null);
    try {
      const result = await api.post("/quality/verify", {
        body: {
          id: selectedRow.id,
          expected_version: selectedRow.row_ver,
          evidence_id: verifyFile,
        },
        idempotencyKey: createIntentKey(),
      });
      if (result.error || !result.data) {
        setVerifyError(result.error?.message ?? `复验失败（${result.status}）`);
        await refreshQuality(selectedRow.id);
        return;
      }
      const job = await waitJob(result.data.job_id);
      if (!job.ok) {
        setVerifyError(job.message);
        await refreshQuality(selectedRow.id);
        return;
      }
      setVerifyOpen(false);
      await refreshQuality(selectedRow.id);
      messageApi.success("复验通过：处置证据已保留，可计算状态已恢复");
    } catch (error) {
      setVerifyError(error instanceof Error ? error.message : "复验失败，请稍后重试");
    } finally {
      setBusy(false);
    }
  };

  const columns: ColumnsType<QualityRow> = useMemo(
    () => [
      {
        title: "业务键 / 规则",
        key: "business",
        width: 220,
        render: (_: unknown, row) => (
          <div>
            <div>{row.business_key}</div>
            <div className="indicator-hint">
              {RULE_LABELS[row.rule_code ?? ""] ?? row.rule_code ?? "历史问题"}
            </div>
          </div>
        ),
      },
      {
        title: "问题行状态",
        key: "state",
        width: 112,
        render: (_: unknown, row) => {
          const info = stateInfo(row.state);
          return <Tag color={info.color}>{info.label}</Tag>;
        },
      },
      {
        title: "批次 / 原始定位",
        key: "batch",
        width: 175,
        render: (_: unknown, row) => (
          <div>
            <div>{row.batch_id.slice(-8)}</div>
            <div className="indicator-hint">{row.original_ref}</div>
          </div>
        ),
      },
      {
        title: "复验结果",
        key: "result",
        width: 230,
        render: (_: unknown, row) => row.result ?? "—",
      },
      {
        title: "责任人 / 创建时间",
        key: "owner",
        width: 175,
        render: (_: unknown, row) => (
          <div>
            <div className="indicator-hint">责任人 {row.owner_id.slice(-8)}</div>
            <div className="indicator-hint">
              {row.created_at ? <DateTimeText value={row.created_at} /> : "—"}
            </div>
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

  const batchOptions = batches.map((batch) => ({
    value: batch.id,
    label: `${batch.checksum} · ${batch.state} · 未通过问题 ${batch.problem_count}`,
  }));

  return (
    <>
      {contextHolder}
      <PageHeader
        objectName="数据质量"
        objectCode="QUALITY"
        title="数据质量"
        subtitle="按规则扫描接入批次并保留原始问题行与原文定位；未通过数据隔离并阻断批次自动动作；修正文件重放校验通过后进入待复验并保存原值与修正值；复验通过保留证据并恢复可计算状态，仅点击确认而未通过复验不会消除质量告警。"
        dataTime={pageData?.as_of ? new Date(pageData.as_of).toLocaleString("zh-CN") : "待核验"}
        scope={session.orgId ? orgLabel(session.orgId) : "当前授权组织"}
        snapshot="当前批次"
        actions={
          canScan ? (
            <Button type="primary" onClick={openScan}>
              扫描批次
            </Button>
          ) : null
        }
      />

      <FilterBar
        ariaLabel="数据质量筛选"
        onSubmit={() => {
          setApplied({ state: draftState, batchId: draftBatch });
        }}
        onReset={() => {
          setDraftState(undefined);
          setDraftBatch(undefined);
          setApplied({});
        }}
      >
        <FilterField label="问题状态" htmlFor="quality-state">
          <Select
            id="quality-state"
            aria-label="问题状态"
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
        <FilterField label="接入批次" htmlFor="quality-batch">
          <Select
            id="quality-batch"
            aria-label="接入批次"
            allowClear
            showSearch
            optionFilterProp="label"
            value={draftBatch}
            onChange={(value) => setDraftBatch(value)}
            placeholder="全部批次"
            style={{ minWidth: 240 }}
            options={batchOptions}
          />
        </FilterField>
      </FilterBar>

      {query.isLoading ? <LoadingState label="正在加载数据质量" /> : null}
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
          <div className="ns-grid" aria-label="数据质量汇总">
            <MetricCard title="问题行 / 待处理">
              <span className="ns-metric-value">
                {summary?.total ?? rows.length} / {summary?.open ?? 0}
              </span>
            </MetricCard>
            <MetricCard title="待复验 / 复验通过">
              <span className="ns-metric-value">
                {summary?.fixed ?? 0} / {summary?.verified ?? 0}
              </span>
            </MetricCard>
            <MetricCard title="复验通过率">
              <span className="ns-metric-value">{summary?.verification_rate ?? "0"}</span>
            </MetricCard>
            <MetricCard title="阻断批次（坏数据隔离）">
              <span className="ns-metric-value">{summary?.blocked_batches ?? 0}</span>
            </MetricCard>
          </div>

          <Alert
            type="info"
            showIcon
            className="indicator-na-alert"
            title="质量告警处置边界"
            description={
              summary?.note ??
              "只点击确认未通过复验时不会消除质量告警；修正重放通过并复验成功后才恢复可计算状态。"
            }
          />

          <section aria-label="质量问题列表">
            <h2 style={{ fontSize: 16 }}>质量问题队列（点击查看原值、修正值与复验证据）</h2>
            {rows.length === 0 ? (
              <EmptyState
                title="当前筛选下无质量问题"
                description="可点击“扫描批次”对接入批次执行规则校验。"
              />
            ) : (
              <DataTable<QualityRow>
                ariaLabel="质量问题列表"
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
                rowAriaLabel={(row) => `查看质量问题 ${row.business_key}`}
                mobileFields={[
                  { key: "business", label: "业务键", render: (row) => row.business_key },
                  {
                    key: "state",
                    label: "状态",
                    render: (row) => stateInfo(row.state).label,
                  },
                  {
                    key: "rule",
                    label: "规则",
                    render: (row) => RULE_LABELS[row.rule_code ?? ""] ?? row.rule_code ?? "—",
                  },
                  { key: "result", label: "复验结果", render: (row) => row.result ?? "—" },
                ]}
              />
            )}
          </section>
        </>
      ) : null}

      <DetailDrawer
        open={drawerOpen}
        onClose={() => setDrawerOpen(false)}
        width={720}
        title={selectedRow ? `质量问题 ${selectedRow.business_key}` : "质量问题"}
        ariaLabel="质量问题详情"
      >
        {selectedRow ? (
          <div className="ns-detail-stack">
            <Alert
              type={
                selectedRow.state === "verified"
                  ? "success"
                  : selectedRow.state === "fixed"
                    ? "warning"
                    : "error"
              }
              showIcon
              title={`当前状态：${stateInfo(selectedRow.state).label}`}
              description={
                selectedRow.state === "verified"
                  ? "复验通过：已保留处置证据并恢复可计算状态。"
                  : selectedRow.state === "fixed"
                    ? "已修正并重放，等待复验通过后才恢复可计算状态。"
                    : "问题未消除：仅点击确认而未通过复验不会消除质量告警。"
              }
            />
            <Descriptions column={1} bordered size="small">
              <Descriptions.Item label="业务键 / 规则">
                {selectedRow.business_key} ·{" "}
                {RULE_LABELS[selectedRow.rule_code ?? ""] ?? selectedRow.rule_code ?? "—"}
              </Descriptions.Item>
              <Descriptions.Item label="批次 / 原始定位">
                {selectedRow.batch_id} · {selectedRow.original_ref}
              </Descriptions.Item>
              <Descriptions.Item label="复验结果">
                {selectedRow.result ?? "—"}
              </Descriptions.Item>
              <Descriptions.Item label="原始值">
                <code className="ns-digest">{selectedRow.original_value ?? "—"}</code>
              </Descriptions.Item>
              <Descriptions.Item label="修正值">
                <code className="ns-digest">{selectedRow.fixed_value ?? "—"}</code>
              </Descriptions.Item>
              <Descriptions.Item label="重放摘要">
                <code className="ns-digest">{selectedRow.replay_ref ?? "—"}</code>
              </Descriptions.Item>
              <Descriptions.Item label="证据 / 复验人时间">
                {selectedRow.evidence_id ?? "—"} ·{" "}
                {selectedRow.verified_at ? (
                  <DateTimeText value={selectedRow.verified_at} />
                ) : (
                  "未复验通过"
                )}
              </Descriptions.Item>
              <Descriptions.Item label="内容摘要">
                <code className="ns-digest">{selectedRow.digest}</code>
              </Descriptions.Item>
            </Descriptions>
            <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
              {canFix &&
              (selectedRow.original_ref ?? "").startsWith("raw_event:") &&
              selectedRow.state !== "verified" ? (
                <Button type="primary" onClick={openFix}>
                  修正重放
                </Button>
              ) : null}
              {canVerify && selectedRow.state !== "verified" ? (
                <Button onClick={openVerify}>复验</Button>
              ) : null}
            </div>
          </div>
        ) : null}
      </DetailDrawer>

      <Modal
        open={scanOpen}
        title="扫描批次"
        onCancel={() => setScanOpen(false)}
        onOk={() => void submitScan()}
        okText="开始扫描"
        cancelText="取消"
        confirmLoading={busy}
        destroyOnHidden
      >
        <div className="policy-form">
          {scanError ? <Alert type="error" showIcon title="扫描失败" description={scanError} /> : null}
          <Alert
            type="info"
            showIcon
            title="按规则扫描并保留原始问题行"
            description="校验校验和格式、发生时间与引用对象；发现未通过行时写入质量问题并阻断批次自动动作，重复扫描不会重复创建问题行。"
          />
          <div className="policy-form-grid">
            <label htmlFor="quality-scan-batch">接入批次</label>
            <Select
              id="quality-scan-batch"
              aria-label="扫描批次"
              showSearch
              optionFilterProp="label"
              value={scanBatch}
              onChange={(value) => setScanBatch(value)}
              placeholder="选择接入批次"
              options={batchOptions}
            />
          </div>
        </div>
      </Modal>

      <Modal
        open={fixOpen}
        title="修正重放"
        onCancel={() => setFixOpen(false)}
        onOk={() => void submitFix()}
        okText="提交修正"
        cancelText="取消"
        confirmLoading={busy}
        destroyOnHidden
      >
        <div className="policy-form">
          {fixError ? <Alert type="error" showIcon title="修正失败" description={fixError} /> : null}
          <Alert
            type="info"
            showIcon
            title="修正文件重放校验通过后进入待复验"
            description="来源行保持只追加不覆盖；修正值作为叠加层保存，原始值保留在问题行；文件须已授权、通过扫描且摘要一致。"
          />
          <div className="policy-form-grid">
            <label htmlFor="quality-fix-file">修正文件</label>
            <Select
              id="quality-fix-file"
              aria-label="修正文件"
              showSearch
              optionFilterProp="label"
              value={fixFile}
              onChange={(value) => setFixFile(value)}
              placeholder="选择修正文件"
              options={fileOptions}
            />
            <label htmlFor="quality-fix-reason">修正原因</label>
            <Input
              id="quality-fix-reason"
              aria-label="修正原因"
              value={fixReason}
              onChange={(event) => setFixReason(event.target.value)}
              placeholder="说明修正依据"
            />
          </div>
        </div>
      </Modal>

      <Modal
        open={verifyOpen}
        title="复验"
        onCancel={() => setVerifyOpen(false)}
        onOk={() => void submitVerify()}
        okText="提交复验"
        cancelText="取消"
        confirmLoading={busy}
        destroyOnHidden
      >
        <div className="policy-form">
          {verifyError ? (
            <Alert type="error" showIcon title="复验失败" description={verifyError} />
          ) : null}
          <Alert
            type="warning"
            showIcon
            title="复验未通过不会消除质量告警"
            description="复验将重新执行规则校验；未修复或修正未通过时问题保持待处理状态并记录复验结果；只有复验通过才保留证据并恢复可计算状态。"
          />
          <div className="policy-form-grid">
            <label htmlFor="quality-verify-file">复验证据文件</label>
            <Select
              id="quality-verify-file"
              aria-label="复验证据文件"
              showSearch
              optionFilterProp="label"
              value={verifyFile}
              onChange={(value) => setVerifyFile(value)}
              placeholder="选择证据文件"
              options={fileOptions}
            />
          </div>
        </div>
      </Modal>
    </>
  );
}
