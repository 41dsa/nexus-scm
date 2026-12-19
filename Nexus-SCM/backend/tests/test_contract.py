"""Contract regression tests for the design OpenAPI baseline."""

from __future__ import annotations

import json
from pathlib import Path

SPEC_PATH = Path(__file__).resolve().parents[2] / "docs" / "Nexus-OpenAPI.json"
METHODS = ("get", "post", "put", "patch", "delete")
ERROR_CODES = {"400", "401", "403", "404", "409", "422", "429", "503"}


def _load_spec() -> dict:
    return json.loads(SPEC_PATH.read_text(encoding="utf8"))


def _operations(spec: dict) -> list[tuple[str, str, dict]]:
    ops: list[tuple[str, str, dict]] = []
    for path, item in spec["paths"].items():
        for method, operation in item.items():
            if method in METHODS:
                ops.append((method, path, operation))
    return ops


def test_contract_has_201_operations_and_unique_operation_ids() -> None:
    spec = _load_spec()
    ops = _operations(spec)
    assert spec["openapi"] == "3.1.0"
    assert spec["servers"] == [{"url": "/api"}]
    assert len(spec["paths"]) == 201
    assert len(ops) == 201
    ids = [operation["operationId"] for _, _, operation in ops]
    assert len(set(ids)) == 201


def test_every_operation_declares_permission_headers_and_error_responses() -> None:
    spec = _load_spec()
    for method, path, operation in _operations(spec):
        assert operation.get("x-permission"), path
        params = {p["name"]: p for p in operation.get("parameters", []) if p.get("in") == "header"}
        assert params["X-Org-Id"]["required"] is True, path
        if method == "post":
            assert params["Idempotency-Key"]["required"] is True, path
            assert operation.get("requestBody") is not None, path
        assert ERROR_CODES.issubset(operation["responses"]), path
        assert operation.get("security"), path


def test_all_refs_resolve_and_examples_match_success_status() -> None:
    spec = _load_spec()

    def visit(node: object) -> None:
        if isinstance(node, dict):
            if "$ref" in node:
                ref = node["$ref"]
                assert ref.startswith("#/"), ref
                target: object = spec
                for part in ref[2:].split("/"):
                    assert isinstance(target, dict) and part in target, ref
                    target = target[part]
            for value in node.values():
                visit(value)
        elif isinstance(node, list):
            for value in node:
                visit(value)

    visit(spec)
    for method, path, operation in _operations(spec):
        success = next(code for code in ("200", "201", "202") if code in operation["responses"])
        content = operation["responses"][success]["content"]["application/json"]
        assert "example" in content, f"{method} {path} missing example"
        required = content["schema"].get("required", [])
        for field in required:
            assert field in content["example"], f"{method} {path} example missing {field}"
