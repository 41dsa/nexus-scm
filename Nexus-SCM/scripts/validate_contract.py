#!/usr/bin/env python3
"""校验设计契约 docs/Nexus-OpenAPI.json 与数据库基线 docs/Nexus-SCM.sql。

只使用 Python 标准库。任一不一致直接以非零状态退出，供 CI 与本地复现。
"""

from __future__ import annotations

import json
import re
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC_PATH = ROOT / "docs" / "Nexus-OpenAPI.json"
SQL_PATH = ROOT / "docs" / "Nexus-SCM.sql"
INDEX_PATH = ROOT / "docs" / "AI开发" / "开发索引.md"

METHODS = ("get", "post", "put", "patch", "delete")
ERROR_CODES = {"400", "401", "403", "404", "409", "422", "429", "503"}
EXPECTED_OPERATIONS = 201
EXPECTED_TABLES = 88
EXPECTED_REQUIREMENTS = 345


def fail(message: str) -> None:
    print(f"[契约校验失败] {message}", file=sys.stderr)
    raise SystemExit(1)


def load_spec() -> dict:
    if not SPEC_PATH.exists():
        fail(f"缺少契约文件 {SPEC_PATH}")
    return json.loads(SPEC_PATH.read_text(encoding="utf8"))


def operations(spec: dict) -> list[tuple[str, str, dict]]:
    ops: list[tuple[str, str, dict]] = []
    for path, item in spec["paths"].items():
        for method, operation in item.items():
            if method in METHODS:
                ops.append((method, path, operation))
    return ops


def check_refs(spec: dict, node: object, seen: set[str]) -> None:
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str):
            if ref in seen:
                return
            seen.add(ref)
            if not ref.startswith("#/"):
                fail(f"外部引用不被允许：{ref}")
            target: object = spec
            for part in ref[2:].split("/"):
                if not isinstance(target, dict) or part not in target:
                    fail(f"无法解析引用 {ref}")
                target = target[part]
            check_refs(spec, target, seen)
        for value in node.values():
            check_refs(spec, value, seen)
    elif isinstance(node, list):
        for value in node:
            check_refs(spec, value, seen)


def main() -> int:
    spec = load_spec()

    if spec.get("openapi") != "3.1.0":
        fail(f"OpenAPI 版本应为 3.1.0，实际 {spec.get('openapi')}")
    if spec.get("servers") != [{"url": "/api"}]:
        fail(f"服务前缀应为 /api，实际 {spec.get('servers')}")

    ops = operations(spec)
    if len(ops) != EXPECTED_OPERATIONS:
        fail(f"操作数量应为 {EXPECTED_OPERATIONS}，实际 {len(ops)}")
    if len(spec["paths"]) != EXPECTED_OPERATIONS:
        fail(f"路径数量应为 {EXPECTED_OPERATIONS}，实际 {len(spec['paths'])}")

    ids = [operation["operationId"] for _, _, operation in ops]
    duplicates = [name for name, count in Counter(ids).items() if count > 1]
    if duplicates:
        fail(f"operationId 重复：{duplicates}")

    tables: set[str] = set()
    requirements: set[str] = set()
    tests: set[str] = set()
    permissions: set[str] = set()

    for method, path, operation in ops:
        where = f"{method.upper()} {path}"
        permission = operation.get("x-permission")
        if not isinstance(permission, str) or not permission:
            fail(f"{where} 缺少 x-permission")
        permissions.add(permission)

        params = {
            p["name"]: p for p in operation.get("parameters", []) if p.get("in") == "header"
        }
        org = params.get("X-Org-Id")
        if org is None or org.get("required") is not True:
            fail(f"{where} 必须要求 X-Org-Id 请求头")
        if method == "post":
            idem = params.get("Idempotency-Key")
            if idem is None or idem.get("required") is not True:
                fail(f"{where} 必须要求 Idempotency-Key 请求头")
            if operation.get("requestBody") is None:
                fail(f"{where} 缺少请求体定义")
        if not operation.get("security"):
            fail(f"{where} 缺少安全声明")

        responses = operation.get("responses", {})
        missing = ERROR_CODES - set(responses)
        if missing:
            fail(f"{where} 缺少错误响应 {sorted(missing)}")
        success = [c for c in ("200", "201", "202") if c in responses]
        if len(success) != 1:
            fail(f"{where} 成功响应数量应为 1，实际 {success}")

        tables.update(operation.get("x-tables", []))
        requirements.update(operation.get("x-requirements", []))
        tests.update(operation.get("x-tests", []))

    check_refs(spec, spec, set())

    sql = SQL_PATH.read_text(encoding="utf8")
    sql_tables = set(re.findall(r"CREATE TABLE ([\w.]+)", sql))
    if len(sql_tables) != EXPECTED_TABLES:
        fail(f"数据库基线表数量应为 {EXPECTED_TABLES}，实际 {len(sql_tables)}")
    if tables != sql_tables:
        missing = sorted(sql_tables - tables)
        extra = sorted(tables - sql_tables)
        fail(f"操作引用的表与数据库基线不一致，缺失 {missing}，多余 {extra}")

    if len(requirements) != EXPECTED_REQUIREMENTS:
        fail(f"需求数量应为 {EXPECTED_REQUIREMENTS}，实际 {len(requirements)}")
    if {r.replace("-FR-", "-TC-") for r in requirements} != tests:
        fail("需求与测试编号无法一一对应")

    print(
        f"契约校验通过：{len(ops)} 个操作，{len(tables)} 张表，"
        f"{len(requirements)} 项需求，{len(tests)} 项测试，{len(permissions)} 个权限点。"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
