import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { useQueryClient } from "@tanstack/react-query";
import { createApiClient, type ApiClient, type Problem, type SessionContext as ApiSession } from "../api/client";

const STORAGE_KEY = "nexus.session.v1";

export interface StoredSession {
  token: string;
  orgId: string;
  displayName?: string;
}

export interface SessionState {
  status: "loading" | "anonymous" | "authenticated" | "error";
  token: string | null;
  orgId: string | null;
  orgIds: string[];
  personId: string | null;
  permissions: string[];
  displayName: string | null;
  permissionRevision: number;
  error: Problem | string | null;
}

export interface DevAccountOption {
  key: string;
  label: string;
  hint: string;
}

export const DEV_ACCOUNTS: DevAccountOption[] = [
  { key: "director", label: "供应链总监", hint: "全模块授权（华东 / 华北）" },
  { key: "buyer", label: "采购经理", hint: "采购、订单与风险处置" },
  { key: "planner", label: "计划员", hint: "预测、补货与库存" },
  { key: "finance", label: "财务经理", hint: "凭证、收益与审批" },
  { key: "admin", label: "系统管理员", hint: "用户、权限、组织与审计" },
];

interface SessionController {
  state: SessionState;
  api: ApiClient;
  loginWithDevAccount: (account: string) => Promise<void>;
  switchOrg: (orgId: string) => Promise<void>;
  logout: () => void;
  refreshSession: () => Promise<void>;
}

const SessionCtx = createContext<SessionController | null>(null);

function readStored(): StoredSession | null {
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as Partial<StoredSession>;
    if (typeof parsed.token === "string" && typeof parsed.orgId === "string") {
      return { token: parsed.token, orgId: parsed.orgId, displayName: parsed.displayName };
    }
  } catch {
    // 本地存储损坏时按未登录处理
  }
  return null;
}

function writeStored(value: StoredSession | null): void {
  try {
    if (value) {
      window.localStorage.setItem(STORAGE_KEY, JSON.stringify(value));
    } else {
      window.localStorage.removeItem(STORAGE_KEY);
    }
  } catch {
    // 无存储权限时忽略
  }
}

const INITIAL_STATE: SessionState = {
  status: "loading",
  token: null,
  orgId: null,
  orgIds: [],
  personId: null,
  permissions: [],
  displayName: null,
  permissionRevision: 0,
  error: null,
};

export function SessionProvider({ children }: { children: ReactNode }) {
  const queryClient = useQueryClient();
  const [state, setState] = useState<SessionState>(() => {
    const stored = readStored();
    if (!stored) return { ...INITIAL_STATE, status: "anonymous" };
    return { ...INITIAL_STATE, token: stored.token, orgId: stored.orgId, displayName: stored.displayName ?? null };
  });
  const abortRef = useRef<AbortController | null>(null);

  const fetchSession = useCallback(async (token: string, orgId: string) => {
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    try {
      const response = await fetch("/api/session", {
        headers: {
          Authorization: `Bearer ${token}`,
          "X-Org-Id": orgId,
          Accept: "application/json",
        },
        signal: controller.signal,
      });
      const payload = (await response.json().catch(() => undefined)) as
        | { person_id: string; org_ids: string[]; permissions: string[]; trace: string }
        | Problem
        | undefined;
      if (!response.ok) {
        const problem = payload as Problem | undefined;
        if (response.status === 401 || response.status === 403) {
          writeStored(null);
          setState({ ...INITIAL_STATE, status: "anonymous", error: problem ?? "登录已失效，请重新登录" });
        } else {
          setState((prev) => ({
            ...prev,
            status: "error",
            error: problem ?? "无法获取会话信息",
          }));
        }
        return;
      }
      const data = payload as { person_id: string; org_ids: string[]; permissions: string[]; trace: string };
      const nextPerson = data.person_id;
      const nextOrgs = data.org_ids;
      setState((prev) => ({
        ...prev,
        status: "authenticated",
        token,
        orgId,
        orgIds: nextOrgs,
        personId: nextPerson,
        permissions: data.permissions,
        error: null,
        permissionRevision: prev.orgId === orgId ? prev.permissionRevision : prev.permissionRevision + 1,
      }));
    } catch (err) {
      if ((err as { name?: string }).name === "AbortError") return;
      setState((prev) => ({
        ...prev,
        status: "error",
        error: "无法连接服务，请检查后端是否启动",
      }));
    }
  }, []);

  useEffect(() => {
    const stored = readStored();
    if (!stored) return;
    // 延迟到宏任务中发起，避免在 effect 同步阶段更新状态。
    const timer = window.setTimeout(() => {
      void fetchSession(stored.token, stored.orgId);
    }, 0);
    return () => {
      window.clearTimeout(timer);
      abortRef.current?.abort();
    };
  }, [fetchSession]);

  const loginWithDevAccount = useCallback(
    async (account: string) => {
      const response = await fetch("/api/dev/session", {
        method: "POST",
        headers: { "Content-Type": "application/json", Accept: "application/json" },
        body: JSON.stringify({ account }),
      });
      if (!response.ok) {
        const problem = (await response.json().catch(() => undefined)) as Problem | undefined;
        throw new Error(
          response.status === 404
            ? "当前未开启本地模拟登录，请使用企业单点登录"
            : problem?.message ?? "登录失败，请稍后重试",
        );
      }
      const data = (await response.json()) as {
        token: string;
        org_id: string;
        display_name: string;
      };
      const stored: StoredSession = {
        token: data.token,
        orgId: data.org_id,
        displayName: data.display_name,
      };
      writeStored(stored);
      setState({ ...INITIAL_STATE, token: data.token, orgId: data.org_id, status: "loading", displayName: data.display_name });
      await fetchSession(data.token, data.org_id);
    },
    [fetchSession],
  );

  const switchOrg = useCallback(
    async (orgId: string) => {
      const token = state.token;
      if (!token || orgId === state.orgId) return;
      // 切换组织：取消旧请求并清空缓存、选中行与会话引用，旧响应不得写入新组织。
      abortRef.current?.abort();
      await queryClient.cancelQueries();
      queryClient.clear();
      const stored = readStored();
      writeStored({ token, orgId, displayName: stored?.displayName });
      setState((prev) => ({
        ...prev,
        orgId,
        orgIds: [],
        permissions: [],
        personId: null,
        status: "loading",
        permissionRevision: prev.permissionRevision + 1,
        error: null,
      }));
      await fetchSession(token, orgId);
    },
    [fetchSession, queryClient, state.orgId, state.token],
  );

  const logout = useCallback(() => {
    abortRef.current?.abort();
    writeStored(null);
    queryClient.clear();
    setState({ ...INITIAL_STATE, status: "anonymous" });
  }, [queryClient]);

  const refreshSession = useCallback(async () => {
    if (state.token && state.orgId) {
      await fetchSession(state.token, state.orgId);
    }
  }, [fetchSession, state.orgId, state.token]);

  const api = useMemo(() => {
    const sessionAccessor = (): ApiSession => ({
      token: state.token,
      orgId: state.orgId,
      permissions: state.permissions,
    });
    return createApiClient({ getSession: sessionAccessor });
  }, [state.orgId, state.permissions, state.token]);

  const controller = useMemo<SessionController>(
    () => ({ state, api, loginWithDevAccount, switchOrg, logout, refreshSession }),
    [state, api, loginWithDevAccount, switchOrg, logout, refreshSession],
  );

  return <SessionCtx.Provider value={controller}>{children}</SessionCtx.Provider>;
}

export function useSessionController(): SessionController {
  const value = useContext(SessionCtx);
  if (!value) throw new Error("SessionProvider 尚未挂载");
  return value;
}

export function useSession(): SessionState {
  return useSessionController().state;
}

export function useApi(): ApiClient {
  return useSessionController().api;
}
