import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Alert, Button, Descriptions, Input, InputNumber, Modal, Select, Tag, message } from "antd";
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
import { DateTimeText } from "../shared/Metric";
import { EmptyState, ErrorState, LoadingState } from "../shared/States";

type PolicyRow = components["schemas"]["PoliciesRow"];
type PolicyPage = components["schemas"]["PoliciesRowPage"];

interface QueryFailure {
  ok: false;
  status: number;
  problem?: Problem;
}
interface QuerySuccess {
  ok: true;
  page: PolicyPage;
  status: number;
}

const STATE_LABELS: Record<string, { label: string; color: string }> = {
  draft: { label: "草稿", color: "default" },
  active: { label: "生效中", color: "success" },
  disabled: { label: "已停用", color: "warning" },
};

const LEVEL_LABELS: Record<number, { label: string; color: string }> = {
  1: { label: "低危", color: "default" },
  2: { label: "中危", color: "blue" },
  3: { label: "高危", color: "orange" },
  4: { label: "严重", color: "red" },
};

const HISTORY_LABELS: Record<string, string> = {
  draft: "创建草稿",
  approve: "批准生效",
  disable: "停用",
  rollback: "回退启用",
};

function triggerSummary(row: PolicyRow): string {
  const direction = row.direction ?? "upper";
  const includeEqual = row.include_equal ?? true;
  const operator =
    direction === "lower" ? (includeEqual ? "≤" : "<") : includeEqual ? "≥" : ">";
  return `指标 ${operator} ${row.threshold} ${row.unit ?? ""}`.trim();
}

function recoverySummary(row: PolicyRow): string {
  const direction = row.direction ?? "upper";
  const includeEqual = row.recovery_include_equal ?? true;
  const operator =
    direction === "lower" ? (includeEqual ? "≥" : ">") : includeEqual ? "≤" : "<";
  return `恢复：指标 ${operator} ${row.recovery} ${row.unit ?? ""}`.trim();
}

function localInputNow(): string {
  const date = new Date();
  const pad = (value: number) => String(value).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(
    date.getHours(),
  )}:${pad(date.getMinutes())}`;
}

function HistoryList({ history }: { history: NonNullable<PolicyRow["history"]> }) {
  if (history.length === 0) return <p className="indicator-hint">暂无历史记录。</p>;
  return (
    <ol className="policy-history-list" aria-label="规则审批历史">
      {history.map((item, index) => (
        <li key={`${item.transition}-${item.effective_at}-${index}`} className="policy-history-item">
          <div>
            <strong>{HISTORY_LABELS[item.transition] ?? item.transition}</strong>
            <span className="indicator-hint"> {item.reason}</span>
          </div>
          <div className="indicator-hint">
            生效时间 <DateTimeText value={item.effective_at} /> · 记录时间{" "}
            <DateTimeText value={item.created_at} /> · 操作人 {item.actor_id.slice(0, 8)}…
          </div>
        </li>
      ))}
    </ol>
  );
}

export function PoliciesPage() {
  const api = useApi();
  const session = useSession();
  const [messageApi, contextHolder] = message.useMessage();
  const canDraft = hasPermission(session.permissions, "policies.draft");
  const canReplay = hasPermission(session.permissions, "policies.replay");
  const canPublish = hasPermission(session.permissions, "policies.publish");
  const canDisable = hasPermission(session.permissions, "policies.disable");

  const [draftFamily, setDraftFamily] = useState("");
  const [draftState, setDraftState] = useState<string | undefined>(undefined);
  const [applied, setApplied] = useState<{ family: string; state?: string }>({ family: "" });
  const [cursors, setCursors] = useState<(string | undefined)[]>([undefined]);
  const [cursorIndex, setCursorIndex] = useState(0);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);

  const [modal, setModal] = useState<"draft" | "publish" | "disable" | null>(null);
  const [actionTarget, setActionTarget] = useState<PolicyRow | null>(null);
  const [modalError, setModalError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  const [formFamily, setFormFamily] = useState("");
  const [formSubjectScope, setFormSubjectScope] = useState("subject");
  const [formDirection, setFormDirection] = useState<"upper" | "lower">("upper");
  const [formThreshold, setFormThreshold] = useState("");
  const [formRecovery, setFormRecovery] = useState("");
  const [formIncludeEqual, setFormIncludeEqual] = useState(true);
  const [formRecoveryIncludeEqual, setFormRecoveryIncludeEqual] = useState(true);
  const [formUnit, setFormUnit] = useState("天");
  const [formWindowSec, setFormWindowSec] = useState<number | null>(3600);
  const [formLevel, setFormLevel] = useState(2);
  const [publishValidFrom, setPublishValidFrom] = useState(localInputNow());
  const [disableReason, setDisableReason] = useState("");

  const currentCursor = cursors[cursorIndex];
  const query = useQuery({
    queryKey: listQueryKey({
      resource: "policies",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: applied,
      cursor: currentCursor ?? null,
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && session.status === "authenticated"),
    queryFn: async (): Promise<QuerySuccess | QueryFailure> => {
      const result = await api.get("/policies", {
        query: {
          family: applied.family.trim() || undefined,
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

  const pageData = query.data?.ok ? query.data.page : null;
  const rows = useMemo(() => pageData?.items ?? [], [pageData]);
  const selected = useMemo(
    () => (selectedId ? rows.find((row) => row.id === selectedId) ?? null : null),
    [rows, selectedId],
  );

  const openDraftModal = () => {
    setModalError(null);
    setFormFamily("");
    setFormSubjectScope("subject");
    setFormDirection("upper");
    setFormThreshold("");
    setFormRecovery("");
    setFormIncludeEqual(true);
    setFormRecoveryIncludeEqual(true);
    setFormUnit("天");
    setFormWindowSec(3600);
    setFormLevel(2);
    setModal("draft");
  };

  const openPublishModal = (row: PolicyRow) => {
    setActionTarget(row);
    setModalError(null);
    setPublishValidFrom(localInputNow());
    setModal("publish");
  };

  const openDisableModal = (row: PolicyRow) => {
    setActionTarget(row);
    setModalError(null);
    setDisableReason("");
    setModal("disable");
  };

  const postAction = async (
    path: "/policies/draft" | "/policies/replay" | "/policies/publish" | "/policies/disable",
    body: Record<string, unknown>,
  ): Promise<boolean> => {
    setSubmitting(true);
    setModalError(null);
    try {
      const result =
        path === "/policies/draft"
          ? await api.post("/policies/draft", {
              body: body as components["schemas"]["PoliciesDraftInput"],
              idempotencyKey: createIntentKey(),
            })
          : path === "/policies/replay"
            ? await api.post("/policies/replay", {
                body: body as components["schemas"]["PoliciesReplayInput"],
                idempotencyKey: createIntentKey(),
              })
            : path === "/policies/publish"
              ? await api.post("/policies/publish", {
                  body: body as components["schemas"]["PoliciesPublishInput"],
                  idempotencyKey: createIntentKey(),
                })
              : await api.post("/policies/disable", {
                  body: body as components["schemas"]["PoliciesDisableInput"],
                  idempotencyKey: createIntentKey(),
                });
      if (result.error || !result.data) {
        setModalError(result.error?.message ?? `操作失败（${result.status}）`);
        return false;
      }
      await query.refetch();
      return true;
    } catch (error) {
      setModalError(error instanceof Error ? error.message : "操作失败，请稍后重试");
      return false;
    } finally {
      setSubmitting(false);
    }
  };

  const handleDraftSubmit = async () => {
    const ok = await postAction("/policies/draft", {
      family: formFamily.trim(),
      subject_scope: formSubjectScope.trim() || "subject",
      direction: formDirection,
      threshold: formThreshold.trim(),
      recovery: formRecovery.trim(),
      include_equal: formIncludeEqual,
      recovery_include_equal: formRecoveryIncludeEqual,
      unit: formUnit.trim(),
      window_sec: formWindowSec ?? 0,
      level: formLevel,
    });
    if (ok) {
      setModal(null);
      messageApi.success("已创建预警规则草稿，发布前请先完成历史回放");
    }
  };

  const handlePublishSubmit = async () => {
    if (!actionTarget) return;
    const parsed = new Date(publishValidFrom);
    if (Number.isNaN(parsed.getTime())) {
      setModalError("生效时间格式无效，请填写有效的日期时间");
      return;
    }
    const ok = await postAction("/policies/publish", {
      id: actionTarget.id,
      expected_version: actionTarget.row_ver,
      valid_from: parsed.toISOString(),
    });
    if (ok) {
      setModal(null);
      messageApi.success(actionTarget.state === "disabled" ? "已回退启用该规则版本" : "规则已批准生效");
    }
  };

  const handleDisableSubmit = async () => {
    if (!actionTarget) return;
    if (!disableReason.trim()) {
      setModalError("请填写停用原因");
      return;
    }
    const ok = await postAction("/policies/disable", {
      id: actionTarget.id,
      expected_version: actionTarget.row_ver,
      reason: disableReason.trim(),
    });
    if (ok) {
      setModal(null);
      messageApi.success("规则已停用，不产生新事件，已有事件仍可跟踪");
    }
  };

  const handleReplay = async (row: PolicyRow) => {
    if (!pageData?.snapshot_id) {
      messageApi.warning("当前没有可用的封存快照，无法回放历史窗口");
      return;
    }
    setSubmitting(true);
    try {
      const result = await api.post("/policies/replay", {
        body: {
          id: row.id,
          expected_version: row.row_ver,
          snapshot_id: pageData.snapshot_id,
        },
        idempotencyKey: createIntentKey(),
      });
      if (result.error || !result.data) {
        messageApi.error(result.error?.message ?? `回放失败（${result.status}）`);
        return;
      }
      await query.refetch();
      messageApi.success("历史回放完成，已刷新去重命中与已裁定误报");
    } catch (error) {
      messageApi.error(error instanceof Error ? error.message : "回放失败，请稍后重试");
    } finally {
      setSubmitting(false);
    }
  };

  const columns: ColumnsType<PolicyRow> = useMemo(
    () => [
      {
        title: "规则族",
        dataIndex: "family",
        key: "family",
        width: 160,
      },
      {
        title: "版本",
        dataIndex: "rev",
        key: "rev",
        width: 70,
        render: (value: number) => `rev${value}`,
      },
      {
        title: "触发条件",
        key: "trigger",
        width: 210,
        render: (_: unknown, row) => (
          <div>
            <div>{triggerSummary(row)}</div>
            <div className="indicator-hint">
              {row.include_equal ?? true ? "等于阈值触发" : "等于阈值不触发"} · 对象{" "}
              {row.subject_scope ?? "subject"}
            </div>
          </div>
        ),
      },
      {
        title: "恢复条件",
        key: "recovery",
        width: 190,
        render: (_: unknown, row) => (
          <div>
            <div>{recoverySummary(row)}</div>
            <div className="indicator-hint">
              {row.recovery_include_equal ?? true ? "等于恢复值恢复" : "等于恢复值不恢复"}
            </div>
          </div>
        ),
      },
      {
        title: "窗口",
        dataIndex: "window_sec",
        key: "window_sec",
        width: 100,
        align: "right",
        render: (value: number) => `${value} 秒`,
      },
      {
        title: "等级",
        key: "level",
        width: 90,
        render: (_: unknown, row) => {
          const level = LEVEL_LABELS[row.level ?? 2] ?? { label: "中危", color: "blue" };
          return <Tag color={level.color}>{level.label}</Tag>;
        },
      },
      {
        title: "状态",
        key: "state",
        width: 100,
        render: (_: unknown, row) => {
          const style = STATE_LABELS[row.state] ?? { label: row.state, color: "default" };
          return (
            <Tag color={style.color} aria-label={`规则状态：${style.label}`}>
              {style.label}
            </Tag>
          );
        },
      },
      {
        title: "最近回放",
        key: "replay",
        width: 180,
        render: (_: unknown, row) =>
          row.replay
            ? `去重命中 ${row.replay.hits} · 连续合并 ${row.replay.merged_hits} · 误报 ${row.replay.false_positives}`
            : "尚未回放",
      },
    ],
    [],
  );

  return (
    <>
      {contextHolder}
      <PageHeader
        objectName="预警规则"
        objectCode="POLICIES"
        title="预警规则"
        subtitle="配置阈值、方向、包含关系与恢复滞回区；试算历史命中与已裁定误报，审批发布、停用与回退均记录历史。"
        dataTime={pageData?.as_of ? new Date(pageData.as_of).toLocaleString("zh-CN") : "待核验"}
        scope={session.orgId ? orgLabel(session.orgId) : "当前授权组织"}
        snapshot={pageData?.snapshot_id ? `${pageData.snapshot_id.slice(0, 8)}…` : "未发布"}
        actions={
          canDraft ? (
            <Button type="primary" onClick={openDraftModal}>
              新建规则
            </Button>
          ) : null
        }
      />

      <FilterBar
        ariaLabel="预警规则筛选"
        onSubmit={() => {
          setApplied({ family: draftFamily.trim(), state: draftState });
          setCursors([undefined]);
          setCursorIndex(0);
        }}
        onReset={() => {
          setDraftFamily("");
          setDraftState(undefined);
          setApplied({ family: "" });
          setCursors([undefined]);
          setCursorIndex(0);
        }}
      >
        <FilterField label="规则族" htmlFor="policy-family">
          <Input
            id="policy-family"
            aria-label="规则族"
            value={draftFamily}
            onChange={(event) => setDraftFamily(event.target.value)}
            placeholder="规则族，如 库存覆盖天数"
            allowClear
            style={{ minWidth: 210 }}
          />
        </FilterField>
        <FilterField label="状态" htmlFor="policy-state">
          <Select
            id="policy-state"
            aria-label="规则状态"
            allowClear
            value={draftState}
            onChange={(value) => setDraftState(value)}
            style={{ minWidth: 150 }}
            options={Object.entries(STATE_LABELS).map(([value, style]) => ({
              value,
              label: style.label,
            }))}
          />
        </FilterField>
      </FilterBar>

      {query.isLoading ? <LoadingState label="正在加载预警规则" /> : null}
      {query.data && !query.data.ok ? (
        <ErrorState
          status={query.data.status}
          problem={query.data.problem}
          onRetry={() => void query.refetch()}
          onLogin={() => window.location.reload()}
        />
      ) : null}
      {query.data && query.data.ok ? (
        rows.length === 0 ? (
          <EmptyState
            title="当前条件下无预警规则"
            description="可清除筛选或新建规则草稿；规则发布前应完成历史回放。"
            onClear={() => {
              setDraftFamily("");
              setDraftState(undefined);
              setApplied({ family: "" });
              setCursors([undefined]);
              setCursorIndex(0);
            }}
          />
        ) : (
          <DataTable<PolicyRow>
            ariaLabel="预警规则列表"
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
            rowAriaLabel={(row) => `查看预警规则 ${row.family} rev${row.rev}`}
            mobileFields={[
              { key: "family", label: "规则族", render: (row) => `${row.family} rev${row.rev}` },
              { key: "trigger", label: "触发", render: (row) => triggerSummary(row) },
              { key: "recovery", label: "恢复", render: (row) => recoverySummary(row) },
              {
                key: "state",
                label: "状态",
                render: (row) => STATE_LABELS[row.state]?.label ?? row.state,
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
        )
      ) : null}

      <DetailDrawer
        open={drawerOpen}
        onClose={() => setDrawerOpen(false)}
        width={680}
        title={selected ? `预警规则 ${selected.family} rev${selected.rev}` : "预警规则详情"}
        ariaLabel="预警规则详情"
        footer={
          selected ? (
            <div className="policy-drawer-actions">
              {canReplay ? (
                <Button
                  disabled={submitting || !pageData?.snapshot_id}
                  loading={submitting}
                  onClick={() => void handleReplay(selected)}
                >
                  历史回放
                </Button>
              ) : null}
              {canPublish && (selected.state === "draft" || selected.state === "disabled") ? (
                <Button type="primary" onClick={() => openPublishModal(selected)}>
                  {selected.state === "draft" ? "发布生效" : "回退启用"}
                </Button>
              ) : null}
              {canDisable && (selected.state === "active" || selected.state === "draft") ? (
                <Button danger onClick={() => openDisableModal(selected)}>
                  停用规则
                </Button>
              ) : null}
            </div>
          ) : null
        }
      >
        {selected ? (
          <div className="ns-detail-stack">
            {selected.state === "draft" ? (
              <Alert
                type="info"
                showIcon
                title="规则尚未生效"
                description="发布前必须先完成历史回放，核对去重命中与已裁定误报；发布后新触发将引用生效配置。"
              />
            ) : null}
            {selected.state === "disabled" ? (
              <Alert
                type="warning"
                showIcon
                title="规则已停用"
                description="停用只停止产生新事件，已有风险事件与证据仍可继续跟踪；可在版本历史允许时回退启用。"
              />
            ) : null}
            <Descriptions column={1} bordered size="small">
              <Descriptions.Item label="规则族 / 版本">
                {selected.family} · rev{selected.rev}
              </Descriptions.Item>
              <Descriptions.Item label="状态">
                {STATE_LABELS[selected.state]?.label ?? selected.state}
              </Descriptions.Item>
              <Descriptions.Item label="触发条件">{triggerSummary(selected)}</Descriptions.Item>
              <Descriptions.Item label="包含关系">
                {selected.include_equal ?? true
                  ? "等于阈值时触发（包含等于）"
                  : "严格越过阈值才触发（不包含等于）"}
              </Descriptions.Item>
              <Descriptions.Item label="恢复条件">{recoverySummary(selected)}</Descriptions.Item>
              <Descriptions.Item label="恢复包含关系">
                {selected.recovery_include_equal ?? true
                  ? "等于恢复值时视为恢复"
                  : "严格越过恢复值才恢复"}
              </Descriptions.Item>
              <Descriptions.Item label="等级">
                {LEVEL_LABELS[selected.level ?? 2]?.label ?? selected.level}
              </Descriptions.Item>
              <Descriptions.Item label="对象粒度">
                {selected.subject_scope ?? "subject"}
              </Descriptions.Item>
              <Descriptions.Item label="负责人">
                {selected.owner_id ? `${selected.owner_id.slice(0, 8)}…` : "当前操作者"}
              </Descriptions.Item>
              <Descriptions.Item label="窗口">{selected.window_sec} 秒</Descriptions.Item>
              <Descriptions.Item label="生效时间">
                {selected.valid_from ? <DateTimeText value={selected.valid_from} /> : "待发布"}
              </Descriptions.Item>
              <Descriptions.Item label="截止时间">
                {selected.valid_to ? <DateTimeText value={selected.valid_to} /> : "未截止"}
              </Descriptions.Item>
              <Descriptions.Item label="内容摘要">
                <code className="ns-digest">{selected.digest}</code>
              </Descriptions.Item>
            </Descriptions>

            <section aria-label="历史回放结果" className="indicator-detail-section">
              <h3>历史回放结果</h3>
              {selected.replay ? (
                <>
                  <Descriptions column={1} bordered size="small">
                    <Descriptions.Item label="回放窗口">
                      <DateTimeText value={selected.replay.window_start} /> 至{" "}
                      <DateTimeText value={selected.replay.window_end} />
                    </Descriptions.Item>
                    <Descriptions.Item label="回放观测">
                      有效 {selected.replay.observations} 条 · 非法/缺失{" "}
                      {selected.replay.invalid_observations} 条（不按 0 处理）
                    </Descriptions.Item>
                    <Descriptions.Item label="去重主事件命中">
                      {selected.replay.hits}
                    </Descriptions.Item>
                    <Descriptions.Item label="触发观测 / 连续合并">
                      {selected.replay.trigger_hits} 次触发，恢复前连续命中合并{" "}
                      {selected.replay.merged_hits} 次
                    </Descriptions.Item>
                    <Descriptions.Item label="已恢复区间">
                      {selected.replay.recovered_intervals}
                    </Descriptions.Item>
                    <Descriptions.Item label="已裁定误报">
                      {selected.replay.false_positives}
                    </Descriptions.Item>
                    <Descriptions.Item label="回放摘要">
                      <code className="ns-digest">{selected.replay.digest}</code>
                    </Descriptions.Item>
                  </Descriptions>
                  {selected.replay.events && selected.replay.events.length > 0 ? (
                    <div>
                      <h4>去重命中事件</h4>
                      <ul className="policy-replay-list">
                        {selected.replay.events.map((event) => (
                          <li key={`${event.index}-${event.subject}`}>
                            主体 {event.subject} · 首次{" "}
                            <DateTimeText value={event.started_at} /> · 触发{" "}
                            {event.trigger_hits} 次（合并 {event.merged_hits}） ·{" "}
                            {event.previous_event_index
                              ? `关联前案 #${event.previous_event_index}`
                              : "新事件"}
                          </li>
                        ))}
                      </ul>
                    </div>
                  ) : (
                    <p className="indicator-hint">回放窗口内没有命中。</p>
                  )}
                  {selected.replay.false_positive_risks &&
                  selected.replay.false_positive_risks.length > 0 ? (
                    <div>
                      <h4>已裁定误报</h4>
                      <ul className="policy-replay-list">
                        {selected.replay.false_positive_risks.map((item) => (
                          <li key={item.risk_id}>
                            误报 {item.risk_id.slice(0, 8)}… · {item.conclusion}
                          </li>
                        ))}
                      </ul>
                    </div>
                  ) : null}
                </>
              ) : (
                <p className="indicator-hint">
                  尚未回放。点击下方“历史回放”查看去重命中与已裁定误报。
                </p>
              )}
            </section>

            <section aria-label="审批与停用历史" className="indicator-detail-section">
              <h3>审批与停用历史</h3>
              <HistoryList history={selected.history ?? []} />
            </section>
          </div>
        ) : null}
      </DetailDrawer>

      <Modal
        open={modal === "draft"}
        title="新建预警规则草稿"
        onCancel={() => setModal(null)}
        onOk={() => void handleDraftSubmit()}
        okText="保存草稿"
        cancelText="取消"
        confirmLoading={submitting}
        width={640}
        destroyOnHidden
      >
        <div className="policy-form">
          {modalError ? <Alert type="error" showIcon title="保存失败" description={modalError} /> : null}
          <div className="policy-form-grid">
            <label htmlFor="policy-form-family">规则族</label>
            <Input
              id="policy-form-family"
              aria-label="新建规则族"
              value={formFamily}
              onChange={(event) => setFormFamily(event.target.value)}
              placeholder="如 库存覆盖天数"
            />
            <label htmlFor="policy-form-scope">对象粒度</label>
            <Input
              id="policy-form-scope"
              aria-label="新建对象粒度"
              value={formSubjectScope}
              onChange={(event) => setFormSubjectScope(event.target.value)}
              placeholder="如 material_site"
            />
            <label htmlFor="policy-form-direction">方向</label>
            <Select
              id="policy-form-direction"
              aria-label="新建方向"
              value={formDirection}
              onChange={(value: "upper" | "lower") => setFormDirection(value)}
              options={[
                { value: "upper", label: "上限：指标 ≥ 阈值触发" },
                { value: "lower", label: "下限：指标 ≤ 阈值触发" },
              ]}
            />
            <label htmlFor="policy-form-threshold">阈值</label>
            <Input
              id="policy-form-threshold"
              aria-label="新建阈值"
              value={formThreshold}
              onChange={(event) => setFormThreshold(event.target.value)}
              placeholder="如 4"
            />
            <label htmlFor="policy-form-include">等于阈值时触发</label>
            <Select
              id="policy-form-include"
              aria-label="新建包含关系"
              value={formIncludeEqual ? "yes" : "no"}
              onChange={(value) => setFormIncludeEqual(value === "yes")}
              options={[
                { value: "yes", label: "是（包含等于阈值）" },
                { value: "no", label: "否（严格越过阈值）" },
              ]}
            />
            <label htmlFor="policy-form-recovery">恢复值</label>
            <Input
              id="policy-form-recovery"
              aria-label="新建恢复值"
              value={formRecovery}
              onChange={(event) => setFormRecovery(event.target.value)}
              placeholder="如 5"
            />
            <label htmlFor="policy-form-recovery-include">恢复包含关系</label>
            <Select
              id="policy-form-recovery-include"
              aria-label="新建恢复包含关系"
              value={formRecoveryIncludeEqual ? "yes" : "no"}
              onChange={(value) => setFormRecoveryIncludeEqual(value === "yes")}
              options={[
                { value: "yes", label: "等于恢复值视为恢复" },
                { value: "no", label: "严格越过恢复值才恢复" },
              ]}
            />
            <label htmlFor="policy-form-unit">单位</label>
            <Input
              id="policy-form-unit"
              aria-label="新建单位"
              value={formUnit}
              onChange={(event) => setFormUnit(event.target.value)}
              placeholder="如 天"
            />
            <label htmlFor="policy-form-window">窗口（秒）</label>
            <InputNumber
              id="policy-form-window"
              aria-label="新建窗口秒数"
              min={1}
              max={31536000}
              value={formWindowSec}
              onChange={(value) => setFormWindowSec(typeof value === "number" ? value : null)}
              style={{ width: "100%" }}
            />
            <label htmlFor="policy-form-level">等级</label>
            <Select
              id="policy-form-level"
              aria-label="新建等级"
              value={formLevel}
              onChange={(value: number) => setFormLevel(value)}
              options={[
                { value: 1, label: "1 低危" },
                { value: 2, label: "2 中危" },
                { value: 3, label: "3 高危" },
                { value: 4, label: "4 严重" },
              ]}
            />
          </div>
          <Alert
            type="info"
            showIcon
            title="滞回条件校验"
            description="上限规则的恢复值必须严格小于触发阈值；下限规则的恢复值必须严格大于触发阈值。否则服务端将拒绝草稿。"
          />
        </div>
      </Modal>

      <Modal
        open={modal === "publish"}
        title={actionTarget?.state === "disabled" ? "回退启用规则" : "审批发布规则"}
        onCancel={() => setModal(null)}
        onOk={() => void handlePublishSubmit()}
        okText={actionTarget?.state === "disabled" ? "确认回退启用" : "确认发布"}
        cancelText="取消"
        confirmLoading={submitting}
        destroyOnHidden
      >
        <div className="policy-form">
          {modalError ? <Alert type="error" showIcon title="操作失败" description={modalError} /> : null}
          {actionTarget ? (
            <Alert
              type="warning"
              showIcon
              title={`${actionTarget.family} rev${actionTarget.rev}`}
              description={
                actionTarget.state === "disabled"
                  ? "回退将重新启用该历史版本，并自动停止同规则族当前生效版本；操作会记录在审批历史中。"
                  : "发布后将自动停止同规则族当前生效版本；新触发引用该生效配置，历史记录保留。"
              }
            />
          ) : null}
          <div className="policy-form-grid">
            <label htmlFor="policy-publish-valid-from">生效时间</label>
            <Input
              id="policy-publish-valid-from"
              type="datetime-local"
              aria-label="生效时间"
              value={publishValidFrom}
              onChange={(event) => setPublishValidFrom(event.target.value)}
            />
          </div>
        </div>
      </Modal>

      <Modal
        open={modal === "disable"}
        title="停用预警规则"
        onCancel={() => setModal(null)}
        onOk={() => void handleDisableSubmit()}
        okText="确认停用"
        okButtonProps={{ danger: true }}
        cancelText="取消"
        confirmLoading={submitting}
        destroyOnHidden
      >
        <div className="policy-form">
          {modalError ? <Alert type="error" showIcon title="操作失败" description={modalError} /> : null}
          <Alert
            type="warning"
            showIcon
            title="停用影响"
            description="停用只停止规则产生新事件；已有风险事件与证据仍继续跟踪，不会被删除。"
          />
          <div className="policy-form-grid">
            <label htmlFor="policy-disable-reason">停用原因</label>
            <Input.TextArea
              id="policy-disable-reason"
              aria-label="停用原因"
              rows={3}
              value={disableReason}
              onChange={(event) => setDisableReason(event.target.value)}
              placeholder="请填写停用原因与生效依据"
            />
          </div>
        </div>
      </Modal>
    </>
  );
}
