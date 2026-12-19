import { useState } from "react";
import { Alert, Button, Descriptions, Space, Tag } from "antd";
import { StatusTag } from "./StatusTag";
import { DateTimeText, MetricValue } from "./Metric";

export interface ApprovalStep {
  step: number;
  role: string;
  approverName: string;
  state: "waiting" | "pending" | "approved" | "rejected";
}

export interface ApprovalInfo {
  id: string;
  state: string;
  applicantId: string;
  applicantName: string;
  source: string;
  target: string;
  quantity: number | string | null;
  unit: string;
  budget: number | string | null;
  currency: string;
  chain: ApprovalStep[];
  digest: string;
  expiresAt: string | null;
  impact?: string;
  reversible?: string;
}

const STEP_LABELS: Record<ApprovalStep["state"], string> = {
  waiting: "未开始",
  pending: "待表决",
  approved: "已通过",
  rejected: "已驳回",
};

export function ApprovalPanel({
  approval,
  currentPersonId,
  onVote,
  onWithdraw,
  disabledReason,
}: {
  approval: ApprovalInfo;
  currentPersonId: string | null;
  onVote?: (verdict: "approve" | "reject") => void;
  onWithdraw?: () => void;
  disabledReason?: string;
}) {
  const [referenceTime] = useState(() => Date.now());
  const isApplicant = currentPersonId !== null && currentPersonId === approval.applicantId;
  const expiresAtMs = approval.expiresAt === null ? null : Date.parse(approval.expiresAt);
  const expired = expiresAtMs !== null && Number.isFinite(expiresAtMs) && expiresAtMs <= referenceTime;
  const pending = approval.state === "pending";
  const blocked = isApplicant || expired || !pending || Boolean(disabledReason);
  const blockReason = isApplicant
    ? "申请人不得自批（即使切换岗位仍按自然人校验）"
    : expired
      ? "审批已过期，不能继续表决"
      : disabledReason;

  return (
    <section className="ns-card ns-approval" aria-label="审批信息">
      <div className="ns-section-head">
        <h2>审批 {approval.id}</h2>
        <StatusTag status={approval.state} />
      </div>
      <Descriptions column={1} size="small" bordered>
        <Descriptions.Item label="申请人">{approval.applicantName}</Descriptions.Item>
        <Descriptions.Item label="来源">{approval.source}</Descriptions.Item>
        <Descriptions.Item label="目标">{approval.target}</Descriptions.Item>
        <Descriptions.Item label="数量">
          <MetricValue value={approval.quantity} unit={approval.unit} kind="quantity" align="left" />
        </Descriptions.Item>
        <Descriptions.Item label="预算">
          <MetricValue value={approval.budget} currency={approval.currency} kind="money" align="left" />
        </Descriptions.Item>
        <Descriptions.Item label="内容摘要">
          <code className="ns-digest">{approval.digest}</code>
        </Descriptions.Item>
        <Descriptions.Item label="失效时间">
          <DateTimeText value={approval.expiresAt} />
        </Descriptions.Item>
        <Descriptions.Item label="影响范围">{approval.impact ?? "未提供"}</Descriptions.Item>
        <Descriptions.Item label="可撤销条件">{approval.reversible ?? "未发生副作用前可撤回"}</Descriptions.Item>
      </Descriptions>

      <h3 className="ns-subhead">审批链</h3>
      <ol className="ns-approval-chain">
        {approval.chain.map((item) => (
          <li key={item.step}>
            <span>
              第 {item.step} 步 · {item.role} · {item.approverName}
            </span>
            <Tag color={item.state === "approved" ? "success" : item.state === "rejected" ? "error" : "default"}>
              {STEP_LABELS[item.state]}
            </Tag>
          </li>
        ))}
      </ol>

      {isApplicant && pending && !expired ? (
        <Alert type="warning" showIcon title="申请人不得自批" description={blockReason} />
      ) : null}
      {expired && pending ? <Alert type="warning" showIcon title="审批已失效" description={blockReason} /> : null}
      {disabledReason && !isApplicant && !expired ? (
        <Alert type="info" showIcon title={disabledReason} />
      ) : null}

      <Space wrap className="ns-approval-actions">
        <Button
          type="primary"
          disabled={blocked}
          onClick={() => onVote?.("approve")}
          title={blocked ? blockReason : undefined}
        >
          批准
        </Button>
        <Button danger disabled={blocked} onClick={() => onVote?.("reject")} title={blocked ? blockReason : undefined}>
          驳回
        </Button>
        {pending && onWithdraw ? (
          <Button onClick={onWithdraw} disabled={!isApplicant && approval.state !== "pending"}>
            撤回申请
          </Button>
        ) : null}
      </Space>
    </section>
  );
}
