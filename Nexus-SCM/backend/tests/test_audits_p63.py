"""P63 系统管理 / 审计日志测试。"""

from __future__ import annotations

import csv
import io
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine

from tests.test_identity_audit import Seeded, call, expected_problem


@pytest.fixture
def audit_org(app_database: Engine, api_runtime: None) -> Seeded:
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_person("auditor")
    seeded.grant("auditor", "HQ", "auditor", ["audits.read", "audits.export", "files.download", "jobs.read", "session.read"], ["*"])
    seeded.create_person("admin")
    seeded.grant("admin", "HQ", "admin", ["*.*"], ["*"])
    return seeded


@contextmanager
def _tx(seeded: Seeded) -> Iterator[Any]:
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        yield conn


def _insert_audit(
    seeded: Seeded,
    *,
    actor_key: str | None,
    object_key: str,
    operation: str,
    decision: str,
    reason: str,
    trace: str,
    created_at: datetime | None = None,
) -> uuid.UUID:
    row_id = uuid.uuid4()
    with _tx(seeded) as conn:
        conn.execute(
            text(
                """
                INSERT INTO gov.audit
                  (tenant_id, id, created_at, actor_id, object_key, operation,
                   decision, reason, trace, digest)
                VALUES (:tenant, :id, :created_at, :actor, :object_key, :operation,
                        :decision, :reason, :trace, :digest)
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "id": str(row_id),
                "created_at": created_at or datetime.now(UTC),
                "actor": str(seeded.people[actor_key]) if actor_key else None,
                "object_key": object_key,
                "operation": operation,
                "decision": decision,
                "reason": reason,
                "trace": trace,
                "digest": f"sha256:{row_id}",
            },
        )
    return row_id


def _raw_get(path: str) -> httpx.Response:
    import asyncio

    from app.main import create_app

    async def run() -> httpx.Response:
        transport = httpx.ASGITransport(app=create_app())
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get(path)

    return asyncio.run(run())


def test_list_audits_filters_cursor_and_audits_denial(audit_org: Seeded) -> None:
    seeded = audit_org
    base = datetime.now(UTC) - timedelta(hours=5)
    ids = []
    for i in range(4):
        ids.append(
            _insert_audit(
                seeded,
                actor_key="admin",
                object_key=f"supplier:{i}",
                operation=["suppliers.register", "orders.submit", "suppliers.register", "orders.submit"][i],
                decision="allow" if i != 2 else "deny",
                reason="ok" if i != 2 else "越权尝试",
                trace=f"tr-chain-{i}",
                created_at=base + timedelta(minutes=i),
            )
        )
    # 跨系统同一关联号
    _insert_audit(
        seeded,
        actor_key="auditor",
        object_key="orders:1",
        operation="orders.submit",
        decision="allow",
        reason="ok",
        trace="tr-chain-2",
        created_at=base + timedelta(minutes=10),
    )
    token = seeded.token("auditor", org_codes=["HQ"])
    org = seeded.orgs["HQ"]

    page1 = call("GET", "/api/audits?limit=2", token=token, org_id=org)
    assert page1.status_code == 200, page1.text
    body = page1.json()
    assert {"items", "trace", "as_of", "stale", "redacted"} <= set(body)
    assert len(body["items"]) == 2
    assert "created_at" in body["items"][0]
    # 倒序：最新在前
    assert body["items"][0]["created_at"] >= body["items"][1]["created_at"]
    assert body.get("next_cursor")

    seen: set[str] = {item["id"] for item in body["items"]}
    cursor = body["next_cursor"]
    while cursor:
        page = call("GET", f"/api/audits?limit=2&cursor={cursor}", token=token, org_id=org)
        assert page.status_code == 200
        for item in page.json()["items"]:
            assert item["id"] not in seen
            seen.add(item["id"])
        cursor = page.json().get("next_cursor")
    assert len(seen) >= 5

    # 按关联号还原跨系统环节
    by_trace = call("GET", "/api/audits?trace=tr-chain-2", token=token, org_id=org)
    assert by_trace.status_code == 200
    trace_items = by_trace.json()["items"]
    assert {item["operation"] for item in trace_items} == {"suppliers.register", "orders.submit"}
    assert len(trace_items) == 2

    # 拒绝事件与操作者筛选
    denied = call("GET", "/api/audits?decision=deny", token=token, org_id=org)
    assert {item["decision"] for item in denied.json()["items"]} == {"deny"}
    assert any(item["reason"] == "越权尝试" for item in denied.json()["items"])
    by_actor = call(
        "GET", f"/api/audits?actor_id={seeded.people['auditor']}", token=token, org_id=org
    )
    assert by_actor.status_code == 200
    assert by_actor.json()["items"]

    # 时间范围筛选
    from urllib.parse import quote

    window = call(
        "GET",
        f"/api/audits?from_at={quote((base + timedelta(minutes=1)).isoformat())}"
        f"&to_at={quote((base + timedelta(minutes=2)).isoformat())}",
        token=token,
        org_id=org,
    )
    window_items = window.json()["items"]
    assert {item["id"] for item in window_items} == {str(ids[1]), str(ids[2])}

    bad_cursor = call("GET", "/api/audits?cursor=bad", token=token, org_id=org)
    expected_problem(bad_cursor, 400, "BAD_INPUT")

    # 无权限访问也被审计
    seeded.create_person("limited")
    seeded.grant("limited", "HQ", "limited", ["session.read"], ["*"])
    denied_list = call(
        "GET",
        "/api/audits",
        token=seeded.token("limited", org_codes=["HQ"]),
        org_id=org,
        headers={"X-Trace-Id": "tr-audits-forbidden"},
    )
    expected_problem(denied_list, 403, "DENIED")
    denial_rows = seeded.audit_rows(trace="tr-audits-forbidden")
    assert len(denial_rows) == 1
    assert denial_rows[0]["decision"] == "deny"
    assert denial_rows[0]["operation"] == "audits.read"


def test_export_creates_file_and_new_audit_event_with_csv_safety(audit_org: Seeded) -> None:
    seeded = audit_org
    _insert_audit(
        seeded,
        actor_key="admin",
        object_key="=cmd|' /C calc'!A0",
        operation="suppliers.register",
        decision="deny",
        reason="+SUM(1,1) 可疑公式",
        trace="tr-export-1",
    )
    _insert_audit(
        seeded,
        actor_key="admin",
        object_key="orders:99",
        operation="orders.submit",
        decision="allow",
        reason="ok",
        trace="tr-export-2",
    )
    token = seeded.token("auditor", org_codes=["HQ"])
    org = seeded.orgs["HQ"]
    body = {
        "filters": {"keyword": "tr-export-1"},
        "reason": "季度审计抽取",
    }

    missing_key = call(
        "POST", "/api/audits/export", token=token, org_id=org, json_body=body
    )
    expected_problem(missing_key, 400, "BAD_INPUT")

    invalid_state = call(
        "POST",
        "/api/audits/export",
        token=token,
        org_id=org,
        headers={"Idempotency-Key": "audit-export-bad-1"},
        json_body={"filters": {"state": "unknown"}, "reason": "x"},
    )
    expected_problem(invalid_state, 400, "BAD_INPUT")

    exported = call(
        "POST",
        "/api/audits/export",
        token=token,
        org_id=org,
        headers={"Idempotency-Key": "audit-export-key-01", "X-Trace-Id": "tr-audit-export"},
        json_body=body,
    )
    assert exported.status_code == 202, exported.text
    accepted = exported.json()
    assert set(accepted) == {"job_id", "state", "trace"}
    assert accepted["state"] == "queued"

    replay = call(
        "POST",
        "/api/audits/export",
        token=token,
        org_id=org,
        headers={"Idempotency-Key": "audit-export-key-01"},
        json_body=body,
    )
    assert replay.status_code == 202
    assert replay.json()["job_id"] == accepted["job_id"]

    job = call("GET", f"/api/jobs/{accepted['job_id']}", token=token, org_id=org)
    assert job.status_code == 200
    assert job.json()["state"] == "succeeded"
    file_id = job.json().get("file_id")
    assert file_id

    download = call("GET", f"/api/files/{file_id}/download", token=token, org_id=org)
    assert download.status_code == 200, download.text
    content = _raw_get(download.json()["download_url"])
    assert content.status_code == 200
    text_csv = content.content.decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(text_csv)))
    assert rows[0][0] == "created_at"
    assert len(rows) == 2  # 表头 + 匹配的 1 条
    assert rows[1][3].startswith("'=")  # 公式型内容按文本处理
    assert rows[1][6].startswith("'+")

    # 导出行为写入新的审计事件（同键重试只写一条）
    with _tx(seeded) as conn:
        export_audits = conn.execute(
            text(
                """
                SELECT reason, trace, digest FROM gov.audit
                WHERE operation = 'audits.export' AND decision = 'allow'
                """
            )
        ).mappings().all()
        file_row = conn.execute(
            text("SELECT classification, org_id FROM gov.file_ref WHERE id = :id"),
            {"id": file_id},
        ).mappings().one()
    assert len(export_audits) == 1
    assert export_audits[0]["reason"] == "季度审计抽取"
    assert file_row["classification"] == "audit_export"
    assert file_row["org_id"] == org

    # 无导出权限被拒绝并留痕
    seeded.create_person("viewer")
    seeded.grant("viewer", "HQ", "viewer", ["audits.read", "session.read"], ["*"])
    denied = call(
        "POST",
        "/api/audits/export",
        token=seeded.token("viewer", org_codes=["HQ"]),
        org_id=org,
        headers={"Idempotency-Key": "audit-export-denied-1", "X-Trace-Id": "tr-export-denied"},
        json_body=body,
    )
    expected_problem(denied, 403, "DENIED")
    assert any(
        row["decision"] == "deny" and row["operation"] == "audits.export"
        for row in seeded.audit_rows(trace="tr-export-denied")
    )


def test_delete_audit_is_rejected_and_audited(audit_org: Seeded) -> None:
    seeded = audit_org
    audit_id = _insert_audit(
        seeded,
        actor_key="admin",
        object_key="approval:1",
        operation="approvals.vote",
        decision="allow",
        reason="同意",
        trace="tr-delete-test",
    )
    token = seeded.token("admin", org_codes=["HQ"])
    org = seeded.orgs["HQ"]

    response = call(
        "DELETE",
        f"/api/audits/{audit_id}",
        token=token,
        org_id=org,
        headers={"X-Trace-Id": "tr-delete-attempt"},
    )
    expected_problem(response, 403, "DENIED")
    rows = seeded.audit_rows(trace="tr-delete-attempt")
    assert len(rows) == 1
    assert rows[0]["decision"] == "deny"
    assert rows[0]["operation"] == "audits.delete"

    with _tx(seeded) as conn:
        still_there = conn.execute(
            text("SELECT count(*) FROM gov.audit WHERE id = :id"), {"id": str(audit_id)}
        ).scalar_one()
    assert still_there == 1

    # 另一租户看不到本租户的审计
    other = Seeded(engine=seeded.engine, tenant_id=uuid.uuid4())
    other.create_org("HQ")
    other.create_person("auditor")
    other.grant("auditor", "HQ", "auditor", ["audits.read", "session.read"], ["*"])
    other_list = call(
        "GET",
        "/api/audits",
        token=other.token("auditor", org_codes=["HQ"]),
        org_id=other.orgs["HQ"],
    )
    assert other_list.status_code == 200
    assert other_list.json()["items"] == []
