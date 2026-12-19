import { useEffect, useRef, useState, type ReactNode } from "react";
import { Alert, Button, Card, Skeleton, Typography } from "antd";
import { classifyProblem, focusField, type ProblemLike } from "./errors";

const { Text } = Typography;

export function LoadingState({ rows = 4, label = "正在加载" }: { rows?: number; label?: string }) {
  return (
    <div role="status" aria-live="polite" aria-label={label} className="ns-card">
      <Skeleton active paragraph={{ rows }} title />
    </div>
  );
}

export function EmptyState({
  title = "当前条件下无记录",
  description,
  onClear,
  clearLabel = "清除筛选",
}: {
  title?: string;
  description?: string;
  onClear?: () => void;
  clearLabel?: string;
}) {
  return (
    <div className="ns-state" role="status" data-state="empty">
      <strong>{title}</strong>
      {description ? <Text type="secondary">{description}</Text> : null}
      {onClear ? (
        <Button onClick={onClear} className="ns-state-action">
          {clearLabel}
        </Button>
      ) : null}
    </div>
  );
}

export function ForbiddenState({ description = "当前身份或岗位无权查看此内容。" }: { description?: string }) {
  return (
    <div className="ns-state" role="alert" data-state="forbidden">
      <strong>无权访问</strong>
      <Text type="secondary">{description}</Text>
    </div>
  );
}

export function NotFoundState({ description = "对象不存在，或不在你的授权范围内。" }: { description?: string }) {
  return (
    <div className="ns-state" role="alert" data-state="not-found">
      <strong>对象不可见</strong>
      <Text type="secondary">{description}</Text>
    </div>
  );
}

/** 来源中断：显示最后可信时点，禁止展示零风险。 */
export function SourceInterruptedState({ lastTrustedTime }: { lastTrustedTime: string }) {
  return (
    <div className="ns-state ns-state-warn" role="alert" data-state="source-interrupted">
      <strong>数据来源已中断</strong>
      <Text>最后可信时点：{lastTrustedTime}。当前无法确认最新状态，不展示为零风险。</Text>
    </div>
  );
}

export interface ErrorStateProps {
  status: number | null;
  problem?: ProblemLike;
  onRetry?: () => void;
  onLogin?: () => void;
  onOpenJob?: (jobId: string) => void;
  jobId?: string;
  retryAfterSeconds?: number | null;
  children?: ReactNode;
}

export function ErrorState({
  status,
  problem,
  onRetry,
  onLogin,
  onOpenJob,
  jobId,
  retryAfterSeconds,
  children,
}: ErrorStateProps) {
  const view = classifyProblem(status, problem);
  const alertRef = useRef<HTMLDivElement | null>(null);
  const [wait, setWait] = useState(retryAfterSeconds ?? 0);

  useEffect(() => {
    if (wait <= 0) return;
    const timer = window.setInterval(() => {
      setWait((prev) => (prev <= 1 ? 0 : prev - 1));
    }, 1000);
    return () => window.clearInterval(timer);
  }, [wait]);

  useEffect(() => {
    if (view.field) {
      focusField(view.field);
      alertRef.current?.focus();
    }
  }, [view.field]);

  const needWait = (view.kind === "rate_limit" || view.kind === "unavailable") && wait > 0;

  return (
    <div
      ref={alertRef}
      tabIndex={-1}
      className="ns-error"
      data-kind={view.kind}
      aria-label={`${view.title}：${view.description}`}
    >
      <Alert
        type={view.kind === "not_found" || view.kind === "conflict" ? "warning" : "error"}
        showIcon
        title={view.title}
        description={
          <div className="ns-error-body">
            <p>{view.description}</p>
            {view.field ? <p>问题字段：{view.field}</p> : null}
            {view.kind === "conflict" && view.currentVersion ? (
              <p>
                当前版本：{view.currentVersion}。请核对版本差异，已保留非敏感草稿，确认后再提交。
              </p>
            ) : null}
            {view.kind === "accepted" || jobId ? (
              <p>
                任务编号：{jobId ?? "未提供"}。可凭任务编号恢复进度，请勿更换幂等键重复提交。
              </p>
            ) : null}
            {(view.kind === "rate_limit" || view.kind === "unavailable") && wait > 0 ? (
              <p>请在 {wait} 秒后重试（Retry-After）。</p>
            ) : null}
            <p className="ns-trace">关联号：{view.trace}</p>
          </div>
        }
        action={
          <div className="ns-error-actions">
            {view.kind === "unauthorized" && onLogin ? (
              <Button type="primary" onClick={onLogin}>
                重新登录
              </Button>
            ) : null}
            {onRetry && view.kind !== "unauthorized" && view.kind !== "forbidden" ? (
              <Button onClick={onRetry} disabled={needWait}>
                {needWait ? `请等待 ${wait}s` : "重试"}
              </Button>
            ) : null}
            {jobId && onOpenJob ? <Button onClick={() => onOpenJob(jobId)}>查看任务</Button> : null}
            {children}
          </div>
        }
      />
    </div>
  );
}

export function ProblemCard({ title, children }: { title: string; children: ReactNode }) {
  return (
    <Card size="small" title={title} className="ns-card">
      {children}
    </Card>
  );
}
