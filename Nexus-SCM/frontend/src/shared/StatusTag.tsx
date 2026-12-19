import { Tag } from "antd";

export type KnownStatus =
  | "draft"
  | "pending"
  | "approved"
  | "rejected"
  | "void"
  | "queued"
  | "running"
  | "succeeded"
  | "partial"
  | "failed"
  | "cancelled"
  | "awaiting_receipt"
  | "unknown"
  | "verified"
  | "open"
  | "closed";

interface StatusStyle {
  label: string;
  color: string;
  background: string;
}

const STYLES: Record<string, StatusStyle> = {
  draft: { label: "草稿", color: "#536479", background: "#EEF1F5" },
  pending: { label: "待审批", color: "#915000", background: "#FFF2D6" },
  approved: { label: "已批准", color: "#147541", background: "#E3F4EC" },
  rejected: { label: "已驳回", color: "#B42336", background: "#FBE6EA" },
  void: { label: "已作废", color: "#536479", background: "#EEF1F5" },
  queued: { label: "排队中", color: "#245DA6", background: "#E5EEF9" },
  running: { label: "执行中", color: "#245DA6", background: "#E5EEF9" },
  succeeded: { label: "部分成功", color: "#147541", background: "#E3F4EC" },
  partial: { label: "部分成功", color: "#915000", background: "#FFF2D6" },
  failed: { label: "失败", color: "#B42336", background: "#FBE6EA" },
  cancelled: { label: "已取消", color: "#536479", background: "#EEF1F5" },
  awaiting_receipt: { label: "待回执", color: "#915000", background: "#FFF2D6" },
  unknown: { label: "结果未知", color: "#915000", background: "#FFF2D6" },
  verified: { label: "已核实", color: "#147541", background: "#E3F4EC" },
  open: { label: "处理中", color: "#245DA6", background: "#E5EEF9" },
  closed: { label: "已关闭", color: "#536479", background: "#EEF1F5" },
  active: { label: "已启用", color: "#147541", background: "#E3F4EC" },
  disabled: { label: "已停用", color: "#B42336", background: "#FBE6EA" },
  allow: { label: "允许", color: "#147541", background: "#E3F4EC" },
  deny: { label: "拒绝", color: "#B42336", background: "#FBE6EA" },
  revoked: { label: "已撤销", color: "#536479", background: "#EEF1F5" },
  scheduled: { label: "待生效", color: "#245DA6", background: "#E5EEF9" },
  claimed: { label: "已认领", color: "#245DA6", background: "#E5EEF9" },
  processing: { label: "处理中", color: "#915000", background: "#FFF2D6" },
  completed: { label: "已完成", color: "#147541", background: "#E3F4EC" },
  overdue: { label: "已逾期", color: "#B42336", background: "#FBE6EA" },
  delivered: { label: "已送达", color: "#147541", background: "#E3F4EC" },
  unread: { label: "未读", color: "#915000", background: "#FFF2D6" },
  read: { label: "已读", color: "#536479", background: "#EEF1F5" },
  testing: { label: "待验证", color: "#915000", background: "#FFF2D6" },
  enabled: { label: "已启用", color: "#147541", background: "#E3F4EC" },
  error: { label: "连接异常", color: "#B42336", background: "#FBE6EA" },
};

const LABEL_ONLY: Record<string, string> = {
  succeeded: "已完成",
  partial: "部分成功",
  unknown: "结果未知",
};

export function statusLabel(status: string): string {
  return LABEL_ONLY[status] ?? STYLES[status]?.label ?? status;
}

export function StatusTag({ status, label }: { status: string; label?: string }) {
  const style = STYLES[status] ?? { label: status, color: "#536479", background: "#EEF1F5" };
  const text = label ?? statusLabel(status);
  return (
    <Tag
      className="ns-status-tag"
      data-status={status}
      style={{
        color: style.color,
        backgroundColor: style.background,
        borderColor: style.color,
        marginInlineEnd: 0,
        fontWeight: 600,
      }}
      aria-label={`状态：${text}`}
    >
      {text}
    </Tag>
  );
}
