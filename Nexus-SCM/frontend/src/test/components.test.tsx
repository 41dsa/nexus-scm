import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { hasPermission, visiblePageIds } from "../app/permissions";
import { MODULES, PAGES } from "../app/navigation";
import { detailQueryKey, listQueryKey } from "../app/queryKeys";
import { classifyProblem } from "../shared/errors";
import { MetricValue } from "../shared/Metric";
import { StatusTag, statusLabel } from "../shared/StatusTag";
import { ApprovalPanel } from "../shared/ApprovalPanel";
import { EvidencePanel } from "../shared/EvidencePanel";
import { Timeline } from "../shared/Timeline";
import { ErrorState, SourceInterruptedState, EmptyState, ForbiddenState } from "../shared/States";

describe("授权与导航元数据", () => {
  it("通配授权与显式拒绝优先", () => {
    expect(hasPermission(["*.*"], "supplier.read")).toBe(true);
    expect(hasPermission(["supplier.*"], "supplier.read")).toBe(true);
    expect(hasPermission(["supplier.read"], "supplier.register")).toBe(false);
    expect(hasPermission(["*.*", "!supplier.register"], "supplier.register")).toBe(false);
    expect(hasPermission(["supplier.read", "supplier.write"], "supplier.write")).toBe(true);
  });

  it("菜单按权限交集显隐，63 页全部有权限映射", () => {
    expect(MODULES).toHaveLength(12);
    expect(PAGES).toHaveLength(63);
    expect(PAGES.every((page) => page.permissions.length > 0)).toBe(true);
    const buyerPages = visiblePageIds(["suppliers.read", "purchase-lines.read"], PAGES);
    expect(buyerPages.has("P17")).toBe(true);
    expect(buyerPages.has("P22")).toBe(true);
    expect(buyerPages.has("P63")).toBe(false);
    const allPages = visiblePageIds(["*.*"], PAGES);
    expect(allPages.size).toBe(63);
  });
});

describe("查询键包含组织、权限修订、筛选、排序、游标与快照", () => {
  it("切换组织或权限修订会产生不同键", () => {
    const base = listQueryKey({
      resource: "orders",
      orgId: "org-a",
      permissionRevision: 1,
      filters: { status: "open" },
      sort: { field: "due_at", order: "asc" },
      cursor: "c1",
      snapshot: "s1",
    });
    const otherOrg = listQueryKey({
      resource: "orders",
      orgId: "org-b",
      permissionRevision: 1,
      filters: { status: "open" },
      sort: { field: "due_at", order: "asc" },
      cursor: "c1",
      snapshot: "s1",
    });
    const otherRevision = listQueryKey({
      resource: "orders",
      orgId: "org-a",
      permissionRevision: 2,
      filters: { status: "open" },
      sort: { field: "due_at", order: "asc" },
      cursor: "c1",
      snapshot: "s1",
    });
    expect(base).not.toEqual(otherOrg);
    expect(base).not.toEqual(otherRevision);
    expect(base).toContain("org-a");
    expect(base).toContain(1);
    expect(detailQueryKey({ resource: "jobs", id: "j1", orgId: "org-a", permissionRevision: 1 })).toContain("j1");
  });
});

describe("错误分类", () => {
  it("区分 401/403/404/409/422/429/503/网络", () => {
    expect(classifyProblem(401, { code: "AUTH_REQUIRED" }).kind).toBe("unauthorized");
    expect(classifyProblem(403, { code: "DENIED" }).kind).toBe("forbidden");
    expect(classifyProblem(404, { code: "NOT_VISIBLE" }).kind).toBe("not_found");
    const conflict = classifyProblem(409, {
      code: "CONFLICT",
      message: "版本冲突",
      trace: "t1",
      retryable: false,
      current_version: 3,
    });
    expect(conflict.kind).toBe("conflict");
    expect(conflict.currentVersion).toBe(3);
    expect(classifyProblem(422, { code: "RULE_FAILED", field: "qty" }).field).toBe("qty");
    expect(classifyProblem(429, { code: "RATE_LIMIT", retryable: true }).kind).toBe("rate_limit");
    expect(classifyProblem(503, { code: "UNAVAILABLE", retryable: true }).kind).toBe("unavailable");
    expect(classifyProblem(null, undefined).kind).toBe("network");
  });

  it("ErrorState 展示版本冲突与任务恢复入口", () => {
    const { rerender } = render(
      <ErrorState
        status={409}
        problem={{ code: "CONFLICT", message: "版本已变化", trace: "tr-1", retryable: false, current_version: 4 }}
        onRetry={() => undefined}
      />,
    );
    expect(screen.getByRole("alert")).toHaveTextContent("当前版本：4");
    rerender(
      <ErrorState
        status={503}
        problem={{ code: "UNAVAILABLE", message: "暂不可用", trace: "tr-2", retryable: true }}
        jobId="job-123"
        onOpenJob={() => undefined}
      />,
    );
    expect(screen.getByRole("alert")).toHaveTextContent("job-123");
    expect(screen.getByRole("button", { name: /查看任务/ })).toBeInTheDocument();
  });
});

describe("共享展示组件", () => {
  it("未知量显示待核验，真实零显示 0", () => {
    const { rerender } = render(<MetricValue value={null} unit="件" kind="quantity" />);
    expect(screen.getByText("待核验")).toBeInTheDocument();
    rerender(<MetricValue value={0} unit="件" kind="quantity" />);
    expect(screen.getByText("0 件")).toBeInTheDocument();
    rerender(<MetricValue value={1234.5} currency="CNY" kind="money" />);
    expect(screen.getByText("1,234.5 CNY")).toBeInTheDocument();
  });

  it("StatusTag 同时以文字与颜色表达状态", () => {
    render(
      <div>
        <StatusTag status="pending" />
        <StatusTag status="awaiting_receipt" />
        <StatusTag status="unknown" />
        <StatusTag status="partial" />
        <StatusTag status="verified" />
      </div>,
    );
    expect(screen.getByText("待审批")).toBeInTheDocument();
    expect(screen.getByText("待回执")).toBeInTheDocument();
    expect(screen.getByText("结果未知")).toBeInTheDocument();
    expect(screen.getByText("部分成功")).toBeInTheDocument();
    expect(screen.getByText("已核实")).toBeInTheDocument();
    expect(statusLabel("draft")).toBe("草稿");
    expect(statusLabel("approved")).toBe("已批准");
  });

  it("申请人不得自批：按钮禁用并说明原因", () => {
    render(
      <ApprovalPanel
        currentPersonId="person-a"
        approval={{
          id: "APR-1",
          state: "pending",
          applicantId: "person-a",
          applicantName: "张三",
          source: "苏州仓",
          target: "上海仓",
          quantity: 700,
          unit: "件",
          budget: 128000,
          currency: "CNY",
          chain: [{ step: 1, role: "总监", approverName: "李四", state: "pending" }],
          digest: "sha256:x",
          expiresAt: "2099-01-01T00:00:00Z",
        }}
      />,
    );
    expect(screen.getByText("申请人不得自批")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /批\s*准/ })).toBeDisabled();
    expect(screen.getByRole("button", { name: /驳\s*回/ })).toBeDisabled();
  });

  it("证据缺失引用时不展示确定性结论", () => {
    render(
      <EvidencePanel
        evidence={[]}
        assistant={{ facts: ["待核验"], assumptions: [], conflicts: [], suggestions: [], citations: [] }}
      />,
    );
    expect(screen.getByText("缺少引用，已禁用确定性结论")).toBeInTheDocument();
  });

  it("时间线按发生时间排序并显示接收时间", () => {
    const { container } = render(
      <Timeline
        events={[
          {
            id: "b",
            occurredAt: "2026-12-20T10:00:00+08:00",
            receivedAt: "2026-12-20T10:05:00+08:00",
            title: "后发生",
          },
          {
            id: "a",
            occurredAt: "2026-12-20T09:00:00+08:00",
            receivedAt: "2026-12-20T09:01:00+08:00",
            title: "先发生",
          },
        ]}
      />,
    );
    const items = container.querySelectorAll(".ns-timeline-item");
    expect(within(items[0] as HTMLElement).getByText("先发生")).toBeInTheDocument();
    expect(items[0]).toHaveTextContent("接收时间");
  });

  it("空列表、无权限、来源中断提示不同", () => {
    render(
      <div>
        <EmptyState />
        <ForbiddenState />
        <SourceInterruptedState lastTrustedTime="2026-12-20 09:30" />
      </div>,
    );
    expect(screen.getByText("当前条件下无记录")).toBeInTheDocument();
    expect(screen.getByText("无权访问")).toBeInTheDocument();
    expect(screen.getByText(/不展示为零风险/)).toBeInTheDocument();
  });
});
