import type { Problem as ApiProblem } from "../api/client";

export type ProblemKind =
  | "unauthorized"
  | "forbidden"
  | "not_found"
  | "conflict"
  | "rule_failed"
  | "validation"
  | "rate_limit"
  | "unavailable"
  | "accepted"
  | "network"
  | "server"
  | "unknown";

export interface ProblemView {
  kind: ProblemKind;
  title: string;
  description: string;
  status: number | null;
  trace: string;
  retryable: boolean;
  field?: string;
  currentVersion?: number;
}

export interface ProblemLike {
  code?: string;
  message?: string;
  trace?: string;
  retryable?: boolean;
  field?: string;
  current_version?: number;
}

const TITLES: Record<ProblemKind, string> = {
  unauthorized: "登录已失效",
  forbidden: "无权访问",
  not_found: "对象不可见",
  conflict: "数据已变更",
  rule_failed: "业务前提未满足",
  validation: "输入有误",
  rate_limit: "请求过快",
  unavailable: "依赖暂不可用",
  accepted: "任务已受理",
  network: "网络中断",
  server: "服务异常",
  unknown: "操作未完成",
};

const DESCRIPTIONS: Record<ProblemKind, string> = {
  unauthorized: "请重新登录后继续操作。",
  forbidden: "当前身份或岗位无权执行该操作。",
  not_found: "对象不存在，或不在你的授权范围内。",
  conflict: "数据版本或状态已变化，请核对差异后再提交。",
  rule_failed: "当前业务前提不满足，请查看说明后调整。",
  validation: "请检查标红的输入项并修正。",
  rate_limit: "请求过快，请按建议等待后重试。",
  unavailable: "依赖服务暂时不可用，已保留任务编号，可稍后回查。",
  accepted: "后台任务已受理，可凭任务编号恢复进度。",
  network: "网络连接中断，未确认是否落单，请先查原任务。",
  server: "服务端处理异常，请稍后重试或联系管理员。",
  unknown: "未能确认操作结果。",
};

export function classifyProblem(status: number | null, problem?: ProblemLike): ProblemView {
  let kind: ProblemKind;
  const code = problem?.code ?? "";
  switch (status) {
    case 401:
      kind = "unauthorized";
      break;
    case 403:
      kind = "forbidden";
      break;
    case 404:
      kind = "not_found";
      break;
    case 409:
      kind = "conflict";
      break;
    case 422:
      kind = code === "RULE_FAILED" || !code ? "rule_failed" : "validation";
      break;
    case 400:
      kind = "validation";
      break;
    case 429:
      kind = "rate_limit";
      break;
    case 503:
      kind = "unavailable";
      break;
    case 202:
      kind = "accepted";
      break;
    case null:
      kind = "network";
      break;
    default:
      kind = status >= 500 ? "server" : "unknown";
  }
  if (code === "RULE_FAILED") kind = "rule_failed";
  if (code === "DENIED") kind = "forbidden";
  if (code === "NOT_VISIBLE") kind = "not_found";
  if (code === "CONFLICT") kind = "conflict";
  if (code === "AUTH_REQUIRED") kind = "unauthorized";
  return {
    kind,
    title: TITLES[kind],
    description: problem?.message?.trim() || DESCRIPTIONS[kind],
    status,
    trace: problem?.trace ?? "tr-unknown",
    retryable: Boolean(problem?.retryable),
    field: problem?.field,
    currentVersion: problem?.current_version,
  };
}

export function parseRetryAfter(value: string | null): number | null {
  if (!value) return null;
  const seconds = Number(value);
  if (Number.isFinite(seconds) && seconds > 0) return Math.ceil(seconds);
  const date = Date.parse(value);
  if (!Number.isNaN(date)) {
    const diff = Math.ceil((date - Date.now()) / 1000);
    return diff > 0 ? diff : null;
  }
  return null;
}

/** 字段错误时聚焦第一个失败项，并返回是否找到对应控件。 */
export function focusField(field: string | undefined): boolean {
  if (!field) return false;
  const el = document.querySelector<HTMLElement>(`[name="${CSS.escape(field)}"], [data-field="${CSS.escape(field)}"]`);
  if (!el) return false;
  el.focus();
  return true;
}

export function isAbortError(error: unknown): boolean {
  return typeof error === "object" && error !== null && (error as { name?: string }).name === "AbortError";
}

export type Problem = ApiProblem;
