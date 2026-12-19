"""P61 系统管理 / 组织架构测试。"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine

from tests.test_identity_audit import Seeded, call, expected_problem


@pytest.fixture
def org_tree(app_database: Engine, api_runtime: None) -> Seeded:
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_org("A", parent=seeded.orgs["HQ"])
    seeded.create_org("B", parent=seeded.orgs["HQ"])
    seeded.create_org("C", parent=seeded.orgs["A"])
    seeded.create_person("admin")
    seeded.grant("admin", "HQ", "root_admin", ["*.*"], ["*"])
    return seeded


@contextmanager
def _tx(seeded: Seeded) -> Iterator[Any]:
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        yield conn


def _post(
    seeded: Seeded,
    path: str,
    body: dict[str, Any],
    key: str | None = None,
    *,
    trace: str | None = None,
    token: str | None = None,
    org_code: str = "HQ",
):
    headers = {}
    if key is not None:
        headers["Idempotency-Key"] = key
    if trace:
        headers["X-Trace-Id"] = trace
    return call(
        "POST",
        path,
        token=token or seeded.token("admin", org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
        headers=headers,
        json_body=body,
    )


def test_list_organizations_tree_scope_and_filters(org_tree: Seeded) -> None:
    seeded = org_tree
    token = seeded.token("admin", org_codes=["HQ"])
    org = seeded.orgs["HQ"]

    listed = call("GET", "/api/organizations?limit=2", token=token, org_id=org)
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert {"items", "trace", "as_of", "stale", "redacted"} <= set(body)
    assert len(body["items"]) == 2
    first = body["items"][0]
    assert {"id", "row_ver", "legal_no", "code", "zone", "member_count", "digest"} <= set(first)
    assert body.get("next_cursor")

    seen = {item["id"] for item in body["items"]}
    cursor = body["next_cursor"]
    while cursor:
        page = call("GET", f"/api/organizations?limit=2&cursor={cursor}", token=token, org_id=org)
        assert page.status_code == 200
        for item in page.json()["items"]:
            assert item["id"] not in seen
            seen.add(item["id"])
        cursor = page.json().get("next_cursor")
    assert seen == {str(seeded.orgs[c]) for c in ("HQ", "A", "B", "C")}

    by_code = call("GET", "/api/organizations?code=C", token=token, org_id=org)
    assert [item["code"] for item in by_code.json()["items"]] == ["C"]
    children = call("GET", f"/api/organizations?parent_id={seeded.orgs['HQ']}", token=token, org_id=org)
    assert {item["code"] for item in children.json()["items"]} == {"A", "B"}
    bad_cursor = call("GET", "/api/organizations?cursor=bad", token=token, org_id=org)
    expected_problem(bad_cursor, 400, "BAD_INPUT")

    seeded.create_person("limited")
    seeded.grant("limited", "HQ", "limited", ["session.read"], ["*"])
    denied = call(
        "GET",
        "/api/organizations",
        token=seeded.token("limited", org_codes=["HQ"]),
        org_id=org,
        headers={"X-Trace-Id": "tr-org-read-denied"},
    )
    expected_problem(denied, 403, "DENIED")
    assert any(
        r["decision"] == "deny" and r["operation"] == "organizations.read"
        for r in seeded.audit_rows(trace="tr-org-read-denied")
    )


def test_create_organization_validations_and_idempotency(org_tree: Seeded) -> None:
    seeded = org_tree
    valid_from = datetime.now(UTC) - timedelta(minutes=1)
    body = {
        "parent_id": str(seeded.orgs["A"]),
        "legal_no": "91310000NEW001",
        "code": "NEW-1",
        "zone": "Asia/Shanghai",
        "valid_from": valid_from.isoformat(),
    }
    created = _post(seeded, "/api/organizations/create", body, "org-create-key-0001")
    assert created.status_code == 201, created.text
    result = created.json()
    assert set(result) == {"id", "row_ver", "state", "trace"}
    assert result["state"] == "active"
    assert result["row_ver"] == 1
    replay = _post(seeded, "/api/organizations/create", body, "org-create-key-0001")
    assert replay.json()["id"] == result["id"]

    duplicate = _post(seeded, "/api/organizations/create", body, "org-create-key-0002")
    expected_problem(duplicate, 409, "CONFLICT")

    future = {
        **body,
        "code": "NEW-2",
        "valid_from": (datetime.now(UTC) + timedelta(days=2)).isoformat(),
    }
    future_resp = _post(seeded, "/api/organizations/create", future, "org-create-key-0003")
    assert future_resp.status_code == 201
    assert future_resp.json()["state"] == "scheduled"

    # 父级不存在或属于其他租户
    missing_parent = {**body, "code": "NEW-3", "parent_id": str(uuid.uuid4())}
    expected_problem(
        _post(seeded, "/api/organizations/create", missing_parent, "org-create-key-0004"),
        404,
        "NOT_VISIBLE",
    )
    other_tenant = Seeded(engine=seeded.engine, tenant_id=uuid.uuid4())
    other_tenant.create_org("FOREIGN")
    foreign_parent = {**body, "code": "NEW-4", "parent_id": str(other_tenant.orgs["FOREIGN"])}
    expected_problem(
        _post(seeded, "/api/organizations/create", foreign_parent, "org-create-key-0005"),
        404,
        "NOT_VISIBLE",
    )
    # 父级在生效时刻无效（父级 valid_from 晚于子级）
    naive = {**body, "code": "NEW-5", "valid_from": "2026-12-20T10:00:00"}
    expected_problem(
        _post(seeded, "/api/organizations/create", naive, "org-create-key-0006"), 400, "BAD_INPUT"
    )

    with _tx(seeded) as conn:
        audit = conn.execute(
            text(
                "SELECT reason FROM gov.audit WHERE operation = 'organizations.create' "
                "AND object_key = :k"
            ),
            {"k": f"org:{result['id']}"},
        ).scalar_one()
    assert "NEW-1" in audit


def test_preview_move_digest_drift_cycle_and_history(org_tree: Seeded) -> None:
    seeded = org_tree
    seeded.create_person("alice")
    seeded.grant("alice", "C", "member", ["session.read"], ["*"])
    token = seeded.token("admin", org_codes=["HQ"])
    org = seeded.orgs["HQ"]
    moving = seeded.orgs["C"]
    target_parent = seeded.orgs["B"]
    valid_from = datetime.now(UTC)
    body = {
        "id": str(moving),
        "expected_version": 1,
        "parent_id": str(target_parent),
        "valid_from": valid_from.isoformat(),
    }

    preview_response = _post(seeded, "/api/organizations/preview", body, "org-preview-key-0001")
    assert preview_response.status_code == 202, preview_response.text
    payload = preview_response.json()
    assert {"job_id", "state", "trace", "preview"} == set(payload)
    preview = payload["preview"]
    assert preview["org_id"] == str(moving)
    assert preview["parent_id"] == str(target_parent)
    assert preview["member_count"] == 1  # C 内有效授权成员只有 alice
    # 只包含 C 子树内成员
    assert {m["identity_key"] for m in preview["members"]} == {"alice"}
    assert preview["descendant_count"] == 0
    assert preview["digest"].startswith("sha256:")

    job = call("GET", f"/api/jobs/{payload['job_id']}", token=token, org_id=org)
    assert job.json()["state"] == "succeeded"

    # 列表中包含最新预览的 preview_id 与 digest
    listed = call("GET", f"/api/organizations?id={moving}", token=token, org_id=org)
    item = listed.json()["items"][0]
    assert item["preview_id"] == preview["preview_id"]
    assert item["digest"] == preview["digest"]

    # 版本冲突与错误摘要
    stale = _post(
        seeded,
        "/api/organizations/move",
        {**body, "expected_version": 99, "digest": preview["digest"]},
        "org-move-key-0001",
    )
    conflict = expected_problem(stale, 409, "CONFLICT")
    assert conflict.get("current_version") == 1
    wrong_digest = _post(
        seeded,
        "/api/organizations/move",
        {**body, "digest": "sha256:" + "0" * 64},
        "org-move-key-0002",
    )
    expected_problem(wrong_digest, 409, "CONFLICT")

    # 不能挂接到自身或后代
    cycle_preview = _post(
        seeded,
        "/api/organizations/preview",
        {
            "id": str(seeded.orgs["A"]),
            "expected_version": 1,
            "parent_id": str(moving),  # C 是 A 的后代
            "valid_from": valid_from.isoformat(),
        },
        "org-preview-cycle-01",
    )
    expected_problem(cycle_preview, 422, "RULE_FAILED")
    self_preview = _post(
        seeded,
        "/api/organizations/preview",
        {
            "id": str(seeded.orgs["A"]),
            "expected_version": 1,
            "parent_id": str(seeded.orgs["A"]),
            "valid_from": valid_from.isoformat(),
        },
        "org-preview-self-01",
    )
    expected_problem(self_preview, 422, "RULE_FAILED")

    # 正确执行迁移
    moved = _post(
        seeded,
        "/api/organizations/move",
        {**body, "digest": preview["digest"]},
        "org-move-key-0003",
        trace="tr-org-move",
    )
    assert moved.status_code == 202, moved.text
    assert moved.json()["state"] == "queued"
    move_job = call("GET", f"/api/jobs/{moved.json()['job_id']}", token=token, org_id=org)
    assert move_job.json()["state"] == "succeeded"
    with _tx(seeded) as conn:
        parent = conn.execute(
            text("SELECT parent_id, row_ver FROM gov.org WHERE id = :id"), {"id": str(moving)}
        ).one()
    assert parent[0] == target_parent
    assert parent[1] == 2
    audit_rows = seeded.audit_rows(trace="tr-org-move")
    assert len(audit_rows) == 1
    assert "原父级" in audit_rows[0]["reason"]
    assert "新父级" in audit_rows[0]["reason"]

    # 预览后数据漂移：旧摘要与当前版本不一致
    preview2 = _post(
        seeded,
        "/api/organizations/preview",
        {
            "id": str(seeded.orgs["B"]),
            "expected_version": 1,
            "parent_id": str(seeded.orgs["HQ"]),
            "valid_from": valid_from.isoformat(),
        },
        "org-preview-key-0002",
    )
    preview2_body = preview2.json()["preview"]
    # 更改 B 的 row_ver（模拟并发修改）
    with _tx(seeded) as conn:
        conn.execute(
            text("UPDATE gov.org SET legal_no = legal_no WHERE id = :id"),
            {"id": str(seeded.orgs["B"])},
        )
    drifted = _post(
        seeded,
        "/api/organizations/move",
        {
            "id": str(seeded.orgs["B"]),
            "expected_version": 2,
            "parent_id": str(seeded.orgs["HQ"]),
            "valid_from": valid_from.isoformat(),
            "digest": preview2_body["digest"],
        },
        "org-move-key-0004",
    )
    expected_problem(drifted, 409, "CONFLICT")

    # 跨租户上级不可移动
    other_tenant = Seeded(engine=seeded.engine, tenant_id=uuid.uuid4())
    other_tenant.create_org("FOREIGN")
    cross = _post(
        seeded,
        "/api/organizations/preview",
        {
            "id": str(seeded.orgs["A"]),
            "expected_version": 1,
            "parent_id": str(other_tenant.orgs["FOREIGN"]),
            "valid_from": valid_from.isoformat(),
        },
        "org-preview-cross-01",
    )
    expected_problem(cross, 404, "NOT_VISIBLE")


def test_close_requires_handover_and_audits(org_tree: Seeded) -> None:
    seeded = org_tree
    # B 有下级? B 没有子级; C 有成员
    seeded.create_person("alice")
    seeded.grant("alice", "C", "member", ["session.read"], ["*"])
    with_member = _post(
        seeded,
        "/api/organizations/close",
        {"id": str(seeded.orgs["C"]), "expected_version": 1, "reason": "撤销部门"},
        "org-close-key-0001",
    )
    expected_problem(with_member, 422, "RULE_FAILED")

    # A 有下级 C，不能直接撤销
    with_child = _post(
        seeded,
        "/api/organizations/close",
        {"id": str(seeded.orgs["A"]), "expected_version": 1, "reason": "撤销部门"},
        "org-close-key-0002",
    )
    expected_problem(with_child, 422, "RULE_FAILED")

    # 新建的空组织可撤销；若存在在途任务则拒绝
    created = _post(
        seeded,
        "/api/organizations/create",
        {
            "parent_id": str(seeded.orgs["HQ"]),
            "legal_no": "91310000EMPTY1",
            "code": "EMPTY",
            "zone": "Asia/Shanghai",
            "valid_from": (datetime.now(UTC) - timedelta(minutes=1)).isoformat(),
        },
        "org-create-empty-01",
    )
    empty_id = created.json()["id"]
    risk_id = uuid.uuid4()
    task_id = uuid.uuid4()
    with _tx(seeded) as conn:
        conn.execute(
            text(
                """
                INSERT INTO risk.risk
                  (tenant_id, id, org_id, fingerprint, level, detected_at, state)
                VALUES (:tenant, :id, :org, :fp, 2, :at, 'open')
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "id": str(risk_id),
                "org": empty_id,
                "fp": f"fp-{risk_id}",
                "at": datetime.now(UTC),
            },
        )
        conn.execute(
            text(
                """
                INSERT INTO risk.task
                  (tenant_id, id, risk_id, due_at, state)
                VALUES (:tenant, :id, :risk, :due, 'open')
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "id": str(task_id),
                "risk": str(risk_id),
                "due": datetime.now(UTC) + timedelta(days=1),
            },
        )
    with_task = _post(
        seeded,
        "/api/organizations/close",
        {"id": empty_id, "expected_version": 1, "reason": "带任务撤销"},
        "org-close-key-0003",
    )
    expected_problem(with_task, 422, "RULE_FAILED")

    # 关闭任务后撤销成功
    with _tx(seeded) as conn:
        conn.execute(
            text("UPDATE risk.task SET state = 'closed' WHERE id = :id"), {"id": str(task_id)}
        )
    closed = _post(
        seeded,
        "/api/organizations/close",
        {"id": empty_id, "expected_version": 1, "reason": "部门合并撤销"},
        "org-close-key-0004",
        trace="tr-org-close",
    )
    assert closed.status_code == 200, closed.text
    result = closed.json()
    assert result["state"] == "closed"
    assert result["row_ver"] == 2
    assert any(
        r["reason"] == "部门合并撤销" and r["operation"] == "organizations.close"
        for r in seeded.audit_rows(trace="tr-org-close")
    )
    repeat = _post(
        seeded,
        "/api/organizations/close",
        {"id": empty_id, "expected_version": 2, "reason": "重复撤销"},
        "org-close-key-0005",
    )
    assert repeat.status_code == 200
    assert repeat.json()["state"] == "closed"

    stale = _post(
        seeded,
        "/api/organizations/close",
        {"id": empty_id, "expected_version": 1, "reason": "错版本"},
        "org-close-key-0006",
    )
    expected_problem(stale, 409, "CONFLICT")
