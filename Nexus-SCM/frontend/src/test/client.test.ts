import { describe, expect, it, vi } from "vitest";
import { ApiClientConfigError, createApiClient, createIntentKey } from "../api/client";

const BASE_URL = "http://nexus.test/api";

function response(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function makeClient(fetchMock: ReturnType<typeof vi.fn>, session?: { token: string | null; orgId: string | null }) {
  return createApiClient({
    baseUrl: BASE_URL,
    fetch: fetchMock as unknown as typeof fetch,
    getSession: () => session ?? { token: "tok-1", orgId: "org-1", permissions: [] },
  });
}

describe("授权 API 客户端", () => {
  it("集中注入令牌与组织请求头", async () => {
    const fetchMock = vi.fn(async () =>
      response({ person_id: "p1", org_ids: [], permissions: [], trace: "t1" }),
    );
    const client = makeClient(fetchMock);

    const result = await client.get("/session");

    expect(result.error).toBeUndefined();
    expect(result.data?.person_id).toBe("p1");
    const [request] = fetchMock.mock.calls[0] as unknown as [Request];
    expect(request.url).toBe(`${BASE_URL}/session`);
    const headers = request.headers;
    expect(headers.get("Authorization")).toBe("Bearer tok-1");
    expect(headers.get("X-Org-Id")).toBe("org-1");
  });

  it("缺少令牌或组织时拒绝发送请求", async () => {
    const fetchMock = vi.fn();
    const noToken = makeClient(fetchMock, { token: null, orgId: "org-1" });
    await expect(noToken.get("/session")).rejects.toBeInstanceOf(ApiClientConfigError);

    const noOrg = makeClient(fetchMock, { token: "tok", orgId: null });
    await expect(noOrg.get("/session")).rejects.toBeInstanceOf(ApiClientConfigError);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("写操作强制要求幂等键，同意图重试复用同一个键", async () => {
    const fetchMock = vi.fn(async () => response({ id: "task-1", row_ver: 2, state: "claimed" }));
    const client = makeClient(fetchMock);

    await expect(
      client.post("/tasks/claim", { body: { id: "task-1", expected_version: 1 } } as never),
    ).rejects.toBeInstanceOf(ApiClientConfigError);

    const key = createIntentKey();
    const init = {
      body: { id: "task-1", expected_version: 1 },
      idempotencyKey: key,
    } as const;
    await client.post("/tasks/claim", init as never);
    await client.post("/tasks/claim", init as never);

    expect(fetchMock).toHaveBeenCalledTimes(2);
    for (const call of fetchMock.mock.calls as unknown as [Request][]) {
      const headers = call[0].headers;
      expect(headers.get("Idempotency-Key")).toBe(key);
      expect(headers.get("X-Org-Id")).toBe("org-1");
      expect(headers.get("Authorization")).toBe("Bearer tok-1");
    }
    const bodies = fetchMock.mock.calls.map(async (call) => {
      const request = call[0] as Request;
      return await request.clone().text();
    });
    expect(await bodies[0]).toBe(await bodies[1]);
  });

  it("失败响应返回结构化 Problem，不抛异常", async () => {
    const fetchMock = vi.fn(async () =>
      response(
        { code: "CONFLICT", message: "版本、状态或幂等冲突", trace: "tr-1", retryable: false },
        409,
      ),
    );
    const client = makeClient(fetchMock);

    const result = await client.get("/session");

    expect(result.status).toBe(409);
    expect(result.data).toBeUndefined();
    expect(result.error?.code).toBe("CONFLICT");
    expect(result.error?.trace).toBe("tr-1");
  });

  it("路径参数按契约拼接到请求地址", async () => {
    const fetchMock = vi.fn(async () =>
      response({ action_id: "act-1", state: "done", evidence: [], trace: "tr-1" }),
    );
    const client = makeClient(fetchMock);

    await client.get("/actions/{action_id}/status", { path: { action_id: "act-1" } } as never);

    const [request] = fetchMock.mock.calls[0] as unknown as [Request];
    expect(request.url).toBe(`${BASE_URL}/actions/act-1/status`);
  });
});
