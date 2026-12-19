import createClient, { type Client, type Middleware } from "openapi-fetch";
import type { components, paths } from "./contract";

export type Problem = components["schemas"]["Problem"];

type Ops = paths;
type Method = "get" | "post";

/** 只保留定义了对应方法的路径。 */
export type PathsWithMethod<M extends Method> = {
  [K in keyof Ops]: Ops[K] extends Record<M, unknown> ? K : never;
}[keyof Ops];

type OperationOf<P extends keyof Ops, M extends Method> = Ops[P][M];

type QueryParams<P extends keyof Ops, M extends Method> =
  OperationOf<P, M> extends { parameters: { query?: infer Q } } ? Q : never;

type PathParams<P extends keyof Ops, M extends Method> =
  OperationOf<P, M> extends { parameters: { path?: infer PP } } ? PP : never;

type BodyParams<P extends keyof Ops, M extends Method> =
  OperationOf<P, M> extends { requestBody: { content: { "application/json": infer B } } } ? B : never;

type HeaderParams<P extends keyof Ops, M extends Method> =
  OperationOf<P, M> extends { parameters: { header: infer H } } ? H : never;

type SuccessContent<R> = R extends { 200: { content: { "application/json": infer D } } }
  ? D
  : R extends { 201: { content: { "application/json": infer D } } }
    ? D
    : R extends { 202: { content: { "application/json": infer D } } }
      ? D
      : never;

type SuccessData<P extends keyof Ops, M extends Method> =
  OperationOf<P, M> extends { responses: infer R } ? SuccessContent<R> : never;

export interface ApiResult<P extends keyof Ops, M extends Method> {
  data: SuccessData<P, M> | undefined;
  error: Problem | undefined;
  response: Response;
  status: number;
}

export interface SessionContext {
  token: string | null;
  orgId: string | null;
  permissions: readonly string[];
}

export interface ApiClientOptions {
  baseUrl?: string;
  fetch?: typeof fetch;
  getSession: () => SessionContext;
}

export class ApiClientConfigError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "ApiClientConfigError";
  }
}

/** 生成一次业务意图的幂等键。同一意图的重试必须复用同一个键。 */
export function createIntentKey(): string {
  return crypto.randomUUID();
}

export interface ApiRequestInit<P extends keyof Ops, M extends Method> {
  query?: QueryParams<P, M>;
  path?: PathParams<P, M>;
  body?: BodyParams<P, M>;
  /** 写操作必填。同一意图重试复用同一个键，载荷改变必须换键。 */
  idempotencyKey?: string;
  /** 取消请求，例如切换组织时终止旧组织请求。 */
  signal?: AbortSignal;
}

interface ApiFacade {
  get<P extends PathsWithMethod<"get">>(
    path: P,
    init?: ApiRequestInit<P, "get">,
  ): Promise<ApiResult<P, "get">>;
  post<P extends PathsWithMethod<"post">>(
    path: P,
    init: ApiRequestInit<P, "post"> & { idempotencyKey: string },
  ): Promise<ApiResult<P, "post">>;
  /** 原始 openapi-fetch 客户端，仅用于契约之外的场景。 */
  raw: Client<Ops>;
}

/**
 * 内部调用通道。公开的类型由 paths 派生，这里放宽只是为了调用统一入口。
 * 对外的类型安全由 ApiRequestInit 与 ApiResult 承担。
 */
type RawInvoker = (
  method: Method,
  url: string,
  init: {
    params?: {
      header?: Record<string, string>;
      query?: Record<string, unknown>;
      path?: Record<string, unknown>;
    };
    body?: unknown;
    signal?: AbortSignal;
  },
) => Promise<{ data?: unknown; error?: unknown; response: Response }>;

function buildHeader(method: Method, orgId: string, idempotencyKey: string | undefined) {
  const header: Record<string, string> = { "X-Org-Id": orgId };
  if (method === "post") {
    if (!idempotencyKey) {
      throw new ApiClientConfigError("写操作必须提供 Idempotency-Key");
    }
    header["Idempotency-Key"] = idempotencyKey;
  }
  return header;
}

/**
 * 授权 API 客户端。
 * 契约要求每个操作都带 X-Org-Id，写操作还要带 Idempotency-Key。
 * 这里统一注入，避免页面漏传；令牌由企业登录会话提供，前端不接触服务凭据。
 */
export function createApiClient(options: ApiClientOptions): ApiFacade {
  const raw = createClient<Ops>({
    baseUrl: options.baseUrl ?? "/api",
    fetch: options.fetch,
  });

  const authMiddleware: Middleware = {
    onRequest({ request, schemaPath }) {
      const session = options.getSession();
      if (!session.token) {
        throw new ApiClientConfigError(`缺少访问令牌，无法请求 ${schemaPath}`);
      }
      if (!request.headers.has("Authorization")) {
        request.headers.set("Authorization", `Bearer ${session.token}`);
      }
      request.headers.set("Accept", "application/json");
      return request;
    },
  };

  raw.use(authMiddleware);

  const invoker = raw.request as unknown as RawInvoker;

  async function call<P extends keyof Ops, M extends Method>(
    method: M,
    path: P,
    init: ApiRequestInit<P, M>,
  ): Promise<ApiResult<P, M>> {
    const session = options.getSession();
    if (!session.orgId) {
      throw new ApiClientConfigError(`缺少当前授权组织，无法请求 ${String(path)}`);
    }
    const header = buildHeader(method, session.orgId, init.idempotencyKey);

    const result = await invoker(method, String(path), {
      params: {
        header,
        ...(init.query !== undefined ? { query: init.query as Record<string, unknown> } : {}),
        ...(init.path !== undefined ? { path: init.path as Record<string, unknown> } : {}),
      },
      ...(method === "post" ? { body: init.body } : {}),
      ...(init.signal ? { signal: init.signal } : {}),
    });

    const status = result.response.status;
    if (result.response.ok) {
      return {
        data: result.data as SuccessData<P, M>,
        error: undefined,
        response: result.response,
        status,
      };
    }
    const payload = result.error;
    return {
      data: undefined,
      error: (payload as Problem | undefined) ?? {
        code: "UNKNOWN",
        message: "服务端未返回可读的错误信息",
        trace: result.response.headers.get("X-Trace-Id") ?? "tr-unknown",
        retryable: status >= 500,
      },
      response: result.response,
      status,
    };
  }

  return {
    get: (path, init) => call("get", path, init ?? {}),
    post: (path, init) => call("post", path, init),
    raw,
  };
}

export type ApiClient = ApiFacade;
export type { HeaderParams, BodyParams, QueryParams, PathParams };
