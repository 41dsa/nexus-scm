import { useMemo, useState } from "react";
import { Button, Card, Input, Tag } from "antd";
import type { ColumnsType } from "antd/es/table";
import { useSession } from "../auth/SessionContext";
import { orgLabel } from "../app/orgLabels";
import { PageHeader } from "../shared/PageHeader";
import { FilterBar, FilterField } from "../shared/FilterBar";
import { DataTable } from "../shared/DataTable";
import { DetailDrawer } from "../shared/DetailDrawer";
import { StatusTag } from "../shared/StatusTag";
import { DateTimeText, MetricCard, MetricValue } from "../shared/Metric";
import { ApprovalPanel, type ApprovalInfo } from "../shared/ApprovalPanel";
import { EvidencePanel, type EvidenceItem } from "../shared/EvidencePanel";
import { Timeline, type TimelineEvent } from "../shared/Timeline";
import { EmptyState, ErrorState, ForbiddenState, SourceInterruptedState } from "../shared/States";

/**
 * 共享组件自检页：仅用于 F05 框架与组件验收，样例数据明确标注为非业务数据。
 * 真实业务页面在对应 P 任务中接入接口后替换本页用途。
 */
interface DemoRow {
  id: string;
  transferNo: string;
  material: string;
  route: string;
  qty: number;
  amount: number;
  status: string;
  dueAt: string;
}

const DEMO_ROWS: DemoRow[] = [
  {
    id: "00000000-0000-4000-8000-000000000101",
    transferNo: "M-700",
    material: "MCU-3201",
    route: "苏州仓 → 上海仓",
    qty: 270,
    amount: 128000,
    status: "awaiting_receipt",
    dueAt: "2026-12-20T08:30:00+08:00",
  },
  {
    id: "00000000-0000-4000-8000-000000000102",
    transferNo: "M-701",
    material: "MCU-3202",
    route: "苏州仓 → 上海仓",
    qty: 120,
    amount: 54000,
    status: "pending",
    dueAt: "2026-12-20T10:15:00+08:00",
  },
  {
    id: "00000000-0000-4000-8000-000000000103",
    transferNo: "M-702",
    material: "CAP-1108",
    route: "上海仓 → 华北仓",
    qty: 500,
    amount: 21500,
    status: "approved",
    dueAt: "2026-12-21T09:00:00+08:00",
  },
  {
    id: "00000000-0000-4000-8000-000000000104",
    transferNo: "M-703",
    material: "RES-0805",
    route: "苏州仓 → 华北仓",
    qty: 0,
    amount: 0,
    status: "unknown",
    dueAt: "2026-12-21T14:20:00+08:00",
  },
  {
    id: "00000000-0000-4000-8000-000000000105",
    transferNo: "M-704",
    material: "PCB-9001",
    route: "上海仓 → 苏州仓",
    qty: 75,
    amount: 96000,
    status: "partial",
    dueAt: "2026-12-22T11:00:00+08:00",
  },
  {
    id: "00000000-0000-4000-8000-000000000106",
    transferNo: "M-705",
    material: "MCU-3201",
    route: "苏州仓 → 上海仓",
    qty: 40,
    amount: 18900,
    status: "verified",
    dueAt: "2026-12-20T16:45:00+08:00",
  },
];

const DEMO_EVIDENCE: EvidenceItem[] = [
  {
    id: "ev-1",
    orderNo: "M-700",
    occurredAt: "2026-12-20T08:30:00+08:00",
    source: "WMS 出库回执",
    caliber: "按件",
    revision: 2,
    summary: "累计发出 700 件，仓库回执已核对。",
  },
  {
    id: "ev-2",
    orderNo: "RCV-406-01",
    occurredAt: "2026-12-20T09:10:00+08:00",
    source: "收货单",
    caliber: "按件",
    revision: 1,
    summary: "实收 400 件，待检验放行。",
  },
  {
    id: "ev-3",
    orderNo: "LOSS-12",
    occurredAt: "2026-12-20T09:25:00+08:00",
    source: "损耗确认",
    caliber: "按件",
    revision: 1,
    summary: "确认损耗 30 件。",
    invalid: false,
  },
];

const DEMO_TIMELINE: TimelineEvent[] = [
  {
    id: "tl-1",
    occurredAt: "2026-12-20T08:30:00+08:00",
    receivedAt: "2026-12-20T08:30:02+08:00",
    title: "调拨出库",
    description: "苏州仓发出 700 件",
    actor: "仓管员",
  },
  {
    id: "tl-2",
    occurredAt: "2026-12-20T09:10:00+08:00",
    receivedAt: "2026-12-20T09:10:04+08:00",
    title: "收货回执",
    description: "上海仓实收 400 件，待检验",
    actor: "收货员",
  },
  {
    id: "tl-3",
    occurredAt: "2026-12-20T09:25:00+08:00",
    receivedAt: "2026-12-20T09:25:01+08:00",
    title: "损耗确认",
    description: "在途确认损耗 30 件",
    actor: "仓管员",
    status: "warn",
  },
];

function demoApproval(applicantId: string, applicantName: string): ApprovalInfo {
  return {
    id: "APR-DEMO-001",
    state: "pending",
    applicantId,
    applicantName,
    source: "苏州仓",
    target: "上海仓",
    quantity: 700,
    unit: "件",
    budget: 128000,
    currency: "CNY",
    digest: "sha256:demo-not-real-business-data",
    expiresAt: "2026-12-21T08:00:00+08:00",
    impact: "锁定苏州仓 700 件可用库存；来源不足时阻止占用。",
    reversible: "出库前可撤回；出库后只能按退回流程处理。",
    chain: [
      { step: 1, role: "供应链总监", approverName: "演示审批人", state: "pending" },
      { step: 2, role: "财务复核", approverName: "演示复核人", state: "waiting" },
    ],
  };
}

export function FrameworkDemoPage() {
  const session = useSession();
  const [materialFilter, setMaterialFilter] = useState("");
  const [appliedFilter, setAppliedFilter] = useState("");
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(30);
  const [selected, setSelected] = useState<DemoRow | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);

  const filtered = useMemo(() => {
    const keyword = appliedFilter.trim().toLowerCase();
    if (!keyword) return DEMO_ROWS;
    return DEMO_ROWS.filter(
      (row) =>
        row.material.toLowerCase().includes(keyword) ||
        row.transferNo.toLowerCase().includes(keyword),
    );
  }, [appliedFilter]);

  const paged = useMemo(() => {
    const start = (page - 1) * pageSize;
    return filtered.slice(start, start + pageSize);
  }, [filtered, page, pageSize]);

  const openRow = (row: DemoRow) => {
    setSelected(row);
    setDrawerOpen(true);
  };

  const columns: ColumnsType<DemoRow> = [
    { title: "单号", dataIndex: "transferNo", key: "transferNo", width: 110 },
    { title: "物料", dataIndex: "material", key: "material", width: 130 },
    { title: "路线", dataIndex: "route", key: "route", width: 190 },
    {
      title: "数量",
      dataIndex: "qty",
      key: "qty",
      align: "right",
      width: 120,
      render: (value: number) => <MetricValue value={value} unit="件" kind="quantity" />,
    },
    {
      title: "金额",
      dataIndex: "amount",
      key: "amount",
      align: "right",
      width: 160,
      render: (value: number) => <MetricValue value={value} currency="CNY" kind="money" />,
    },
    {
      title: "状态",
      dataIndex: "status",
      key: "status",
      width: 130,
      render: (value: string) => <StatusTag status={value} />,
    },
    {
      title: "截止时间",
      dataIndex: "dueAt",
      key: "dueAt",
      width: 220,
      render: (value: string) => <DateTimeText value={value} />,
    },
  ];

  return (
    <>
      <PageHeader
        objectName="调拨样例"
        objectCode="F05-DEMO"
        title="共享组件自检"
        subtitle="本页仅用于框架与共享组件验收，页面内数值为明确标注的样例，不代表真实业务结果。"
        dataTime="2026-12-20 10:00 (Asia/Shanghai)"
        scope={session.orgId ? orgLabel(session.orgId) : "未选择组织"}
        snapshot="SNAP-DEMO-001"
        actions={
          <Button
            type="primary"
            onClick={() => {
              setSelected(DEMO_ROWS[0]!);
              setDrawerOpen(true);
            }}
          >
            查看样例详情
          </Button>
        }
      />

      <div className="ns-grid" aria-label="指标样例">
        <MetricCard title="累计发出">
          <MetricValue value={700} unit="件" kind="quantity" />
        </MetricCard>
        <MetricCard title="累计实收">
          <MetricValue value={400} unit="件" kind="quantity" />
        </MetricCard>
        <MetricCard title="确认损耗">
          <MetricValue value={30} unit="件" kind="quantity" />
        </MetricCard>
        <MetricCard title="剩余在途">
          <MetricValue value={270} unit="件" kind="quantity" />
        </MetricCard>
        <MetricCard title="未知金额（无金额权）">
          <MetricValue value={null} currency="CNY" kind="money" />
        </MetricCard>
        <MetricCard title="真实零值">
          <MetricValue value={0} unit="件" kind="quantity" />
        </MetricCard>
      </div>

      <FilterBar
        onSubmit={() => {
          setAppliedFilter(materialFilter);
          setPage(1);
        }}
        onReset={() => {
          setMaterialFilter("");
          setAppliedFilter("");
          setPage(1);
        }}
      >
        <FilterField label="物料或单号" htmlFor="demo-material-filter">
          <Input
            id="demo-material-filter"
            name="material_code"
            value={materialFilter}
            onChange={(event) => setMaterialFilter(event.target.value)}
            placeholder="例如 MCU-3201"
            allowClear
          />
        </FilterField>
        <div className="ns-filter-summary">
          <Tag>当前条件：{appliedFilter || "全部"}</Tag>
        </div>
      </FilterBar>

      <DataTable<DemoRow>
        ariaLabel="调拨样例列表"
        columns={columns}
        rows={paged}
        total={filtered.length}
        page={page}
        pageSize={pageSize}
        onPageChange={(nextPage, nextSize) => {
          setPage(nextPage);
          setPageSize(Math.min(nextSize, 100));
        }}
        onRowActivate={openRow}
        rowAriaLabel={(row) => `查看调拨单 ${row.transferNo}`}
        mobileFields={[
          { key: "transferNo", label: "单号", render: (row) => row.transferNo },
          { key: "material", label: "物料", render: (row) => row.material },
          { key: "route", label: "路线", render: (row) => row.route },
          { key: "qty", label: "数量", render: (row) => <MetricValue value={row.qty} unit="件" kind="quantity" /> },
          { key: "amount", label: "金额", render: (row) => <MetricValue value={row.amount} currency="CNY" kind="money" /> },
          { key: "status", label: "状态", render: (row) => <StatusTag status={row.status} /> },
        ]}
        emptyContent={
          <EmptyState
            title="当前条件下无记录"
            description="可清除物料筛选后重试。"
            onClear={() => {
              setMaterialFilter("");
              setAppliedFilter("");
              setPage(1);
            }}
          />
        }
      />

      <section className="ns-demo-section" aria-label="状态与异常样例">
        <h2>状态与异常表现</h2>
        <div className="ns-state-grid">
          <Card className="ns-card" size="small" title="空列表">
            <EmptyState description="示例：当前筛选没有匹配记录。" />
          </Card>
          <Card className="ns-card" size="small" title="无权限">
            <ForbiddenState />
          </Card>
          <Card className="ns-card" size="small" title="来源中断">
            <SourceInterruptedState lastTrustedTime="2026-12-20 09:30 (Asia/Shanghai)" />
          </Card>
          <Card className="ns-card" size="small" title="冲突与重试">
            <ErrorState
              status={409}
              problem={{
                code: "CONFLICT",
                message: "版本已变化，请核对后重新提交。",
                trace: "tr-demo-conflict",
                retryable: false,
                current_version: 3,
              }}
              onRetry={() => undefined}
            />
            <ErrorState
              status={503}
              problem={{
                code: "UNAVAILABLE",
                message: "依赖服务暂不可用，任务编号已保存。",
                trace: "tr-demo-503",
                retryable: true,
              }}
              jobId="00000000-0000-4000-8000-000000000777"
              retryAfterSeconds={5}
              onRetry={() => undefined}
            />
          </Card>
        </div>
      </section>

      <DetailDrawer
        open={drawerOpen}
        title={selected ? `调拨单 ${selected.transferNo}` : "调拨详情"}
        onClose={() => setDrawerOpen(false)}
        ariaLabel="调拨样例详情"
      >
        {selected ? (
          <div className="ns-detail-stack">
            <div className="ns-detail-summary">
              <span>物料：{selected.material}</span>
              <span>路线：{selected.route}</span>
              <StatusTag status={selected.status} />
            </div>
            <ApprovalPanel
              approval={demoApproval(session.personId ?? "demo-person", "当前登录人（样例）")}
              currentPersonId={session.personId}
              onVote={() => undefined}
            />
            <EvidencePanel
              evidence={DEMO_EVIDENCE}
              assistant={{
                facts: ["累计发出 700 件，实收 400 件，损耗 30 件，在途 270 件。"],
                assumptions: ["检验放行前不计入可用库存。"],
                conflicts: [],
                suggestions: ["跟进质检放行后再确认可用库存。"],
                citations: ["M-700", "RCV-406-01"],
              }}
            />
            <section className="ns-card" aria-label="时间线">
              <h2>时间线</h2>
              <Timeline events={DEMO_TIMELINE} />
            </section>
          </div>
        ) : null}
      </DetailDrawer>
    </>
  );
}
