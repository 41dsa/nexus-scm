import { readFileSync } from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

const docPath = path.resolve(process.cwd(), "../docs/Nexus-OpenAPI.json");
const generatedPath = path.resolve(process.cwd(), "src/api/contract.d.ts");
const spec = JSON.parse(readFileSync(docPath, "utf8")) as {
  openapi: string;
  servers: { url: string }[];
  paths: Record<string, Record<string, { operationId?: string; "x-permission"?: string }>>;
};
const generated = readFileSync(generatedPath, "utf8");

const METHODS = new Set(["get", "post", "put", "patch", "delete"]);

describe("OpenAPI 契约与生成类型", () => {
  const operations = Object.entries(spec.paths).flatMap(([route, item]) =>
    Object.entries(item)
      .filter(([method]) => METHODS.has(method))
      .map(([method, operation]) => ({ method, route, operation })),
  );

  it("声明 OpenAPI 3.1 与 /api 服务前缀", () => {
    expect(spec.openapi).toBe("3.1.0");
    expect(spec.servers).toEqual([{ url: "/api" }]);
  });

  it("包含 201 个操作且 operationId 与权限声明唯一完备", () => {
    expect(operations).toHaveLength(201);
    const ids = operations.map((o) => o.operation.operationId);
    expect(ids.every((id) => typeof id === "string" && id.length > 0)).toBe(true);
    expect(new Set(ids).size).toBe(201);
    expect(operations.every((o) => typeof o.operation["x-permission"] === "string")).toBe(true);
  });

  it("生成的 TypeScript 类型覆盖全部 201 个操作路径", () => {
    for (const { method, route } of operations) {
      const key = `"${route}":`;
      expect(generated, `契约类型缺少路径 ${route}`).toContain(key);
      const blockStart = generated.indexOf(key);
      const blockEnd = generated.indexOf("\n    \"", blockStart + key.length);
      const block = generated.slice(blockStart, blockEnd === -1 ? undefined : blockEnd);
      expect(block, `${method.toUpperCase()} ${route} 未映射到 operations`).toContain(
        `${method}: operations[`,
      );
    }
  });
});
