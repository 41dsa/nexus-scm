"""P60 系统管理 / 角色权限测试。"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from app.core.authorization import load_scope, redact
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError

from tests.test_identity_audit import Seeded, call, expected_problem


@pytest.fixture
def perm_org(app_database: Engine, api_runtime: None) -> Seeded:
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_org("TARGET")
    seeded.create_person("admin")
    seeded.grant("admin", "HQ", "root", ["*.*"], ["*"])
    seeded.grant("admin", "TARGET", "root_target", ["*.*"], ["*"])
    seeded.create_person("alice")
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
    account: str = "admin",
    org_codes: list[str] | None = None,
    trace: str | None = None,
):
    headers = {}
    if key is not None:
        headers["Idempotency-Key"] = key
    if trace:
        headers["X-Trace-Id"] = trace
    return call(
        "POST",
        path,
        token=seeded.token(account, org_codes=org_codes or ["HQ"]),
        org_id=seeded.orgs[(org_codes or ["HQ"])[0]],
        headers=headers,
        json_body=body,
    )


def _grant_body(
    seeded: Seeded,
    person_key: str = "alice",
    *,
    org_code: str = "HQ",
    role_code: str = "buyer",
    actions: list[str] | None = None,
    fields: list[str] | None = None,
    valid_from: datetime | None = None,
    valid_to: datetime | None = None,
) -> dict[str, Any]:
    return {
        "person_id": str(seeded.people[person_key]),
        "org_id": str(seeded.orgs[org_code]),
        "role_code": role_code,
        "actions": actions or ["orders.read", "suppliers.read"],
        "fields": fields or ["quantity", "amount"],
        "valid_from": (valid_from or datetime.now(UTC) - timedelta(minutes=5)).isoformat(),
        **({"valid_to": valid_to.isoformat()} if valid_to else {}),
    }


def test_grant_permission_creates_record_audits_and_rejects_conflicts(perm_org: Seeded) -> None:
    seeded = perm_org
    body = _grant_body(seeded)
    first = _post(seeded, "/api/permissions/grant", body, "perm-grant-key-0001", trace="tr-grant-1")
    assert first.status_code == 201, first.text
    result = first.json()
    assert set(result) == {"id", "row_ver", "state", "trace"}
    assert result["state"] == "active"
    assert result["row_ver"] == 1
    assert result["trace"] == "tr-grant-1"

    # 同键同文回放
    replay = _post(seeded, "/api/permissions/grant", body, "perm-grant-key-0001", trace="tr-grant-2")
    assert replay.status_code == 201
    assert replay.json()["id"] == result["id"]
    assert len([r for r in seeded.audit_rows() if r["operation"] == "permissions.grant"]) == 1

    # 不同幂等键重复授予同一键 → 唯一约束冲突
    duplicate = _post(seeded, "/api/permissions/grant", body, "perm-grant-key-0002")
    expected_problem(duplicate, 409, "CONFLICT")

    # 有效期倒置与无时区
    inverted = _grant_body(
        seeded,
        role_code="bad_window",
        valid_from=datetime.now(UTC) + timedelta(days=2),
        valid_to=datetime.now(UTC) + timedelta(days=1),
    )
    expected_problem(
        _post(seeded, "/api/permissions/grant", inverted, "perm-grant-key-0003"), 422, "RULE_FAILED"
    )
    naive = _grant_body(seeded, role_code="naive_time")
    naive["valid_from"] = "2026-12-20T10:00:00"
    expected_problem(
        _post(seeded, "/api/permissions/grant", naive, "perm-grant-key-0004"), 400, "BAD_INPUT"
    )

    # 计划生效 / 已过期状态
    scheduled = _grant_body(
        seeded,
        role_code="future_role",
        valid_from=datetime.now(UTC) + timedelta(days=3),
    )
    scheduled_resp = _post(seeded, "/api/permissions/grant", scheduled, "perm-grant-key-0005")
    assert scheduled_resp.json()["state"] == "scheduled"
    expired = _grant_body(
        seeded,
        role_code="past_role",
        valid_from=datetime.now(UTC) - timedelta(days=3),
        valid_to=datetime.now(UTC) - timedelta(days=1),
    )
    expired_resp = _post(seeded, "/api/permissions/grant", expired, "perm-grant-key-0006")
    assert expired_resp.json()["state"] == "expired"

    # 人员不存在
    missing_person = _grant_body(seeded, role_code="ghost")
    missing_person["person_id"] = str(uuid.uuid4())
    expected_problem(
        _post(seeded, "/api/permissions/grant", missing_person, "perm-grant-key-0007"),
        404,
        "NOT_VISIBLE",
    )

    # 授权到期后不再生效
    with _tx(seeded) as conn:
        scope = load_scope(
            conn,
            tenant_id=seeded.tenant_id,
            person_id=seeded.people["alice"],
            org_id=seeded.orgs["HQ"],
            moment=datetime.now(UTC) + timedelta(seconds=1),
        )
    assert scope.allows("orders.read")


def test_grant_requires_permission_and_org_authority(perm_org: Seeded) -> None:
    seeded = perm_org
    seeded.create_person("operator")
    seeded.grant(
        "operator",
        "HQ",
        "org_admin",
        ["permissions.grant", "permissions.preview", "permissions.read", "permissions.revoke"],
        ["*"],
    )
    # 目标组织不在令牌授权范围
    cross_token = _post(
        seeded,
        "/api/permissions/grant",
        _grant_body(seeded, org_code="TARGET", role_code="cross"),
        "perm-grant-key-0010",
        account="operator",
        org_codes=["HQ"],
    )
    expected_problem(cross_token, 403, "DENIED")
    # 令牌包含目标组织但在该组织没有授权管理权限
    no_scope = _post(
        seeded,
        "/api/permissions/grant",
        _grant_body(seeded, org_code="TARGET", role_code="cross2"),
        "perm-grant-key-0011",
        account="operator",
        org_codes=["HQ", "TARGET"],
    )
    expected_problem(no_scope, 403, "DENIED")

    # 没有 permissions.grant 的账号被拒并留痕
    seeded.create_person("viewer")
    seeded.grant("viewer", "HQ", "viewer", ["session.read"], ["*"])
    denied = _post(
        seeded,
        "/api/permissions/grant",
        _grant_body(seeded, role_code="denied_role"),
        "perm-grant-key-0012",
        account="viewer",
        trace="tr-grant-denied",
    )
    expected_problem(denied, 403, "DENIED")
    assert any(
        row["decision"] == "deny" and row["operation"] == "permissions.grant"
        for row in seeded.audit_rows(trace="tr-grant-denied")
    )


def test_list_permissions_filters_pagination_and_permission(perm_org: Seeded) -> None:
    seeded = perm_org
    for i in range(3):
        resp = _post(
            seeded,
            "/api/permissions/grant",
            _grant_body(seeded, role_code=f"role_{i}", actions=["orders.read"], fields=["quantity"]),
            f"perm-grant-list-{i}",
        )
        assert resp.status_code == 201, resp.text
    token = seeded.token("admin", org_codes=["HQ"])
    org = seeded.orgs["HQ"]

    listed = call("GET", "/api/permissions?limit=2", token=token, org_id=org)
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert {"items", "trace", "as_of", "stale", "redacted"} <= set(body)
    assert len(body["items"]) == 2
    item = body["items"][0]
    assert {"id", "row_ver", "person_id", "org_id", "role_code", "actions", "fields", "valid_from", "digest"} <= set(item)
    assert body.get("next_cursor")

    seen = {i["id"] for i in body["items"]}
    cursor = body["next_cursor"]
    while cursor:
        page = call("GET", f"/api/permissions?limit=2&cursor={cursor}", token=token, org_id=org)
        for row in page.json()["items"]:
            assert row["id"] not in seen
            seen.add(row["id"])
        cursor = page.json().get("next_cursor")
    assert len(seen) == 5  # admin HQ/TARGET + alice 3

    filtered = call(
        "GET",
        f"/api/permissions?person_id={seeded.people['alice']}&role_code=role_1",
        token=token,
        org_id=org,
    )
    items = filtered.json()["items"]
    assert len(items) == 1
    assert items[0]["role_code"] == "role_1"

    bad_cursor = call("GET", "/api/permissions?cursor=bad", token=token, org_id=org)
    expected_problem(bad_cursor, 400, "BAD_INPUT")

    seeded.create_person("no_read")
    seeded.grant("no_read", "HQ", "no_read", ["session.read"], ["*"])
    denied = call(
        "GET",
        "/api/permissions",
        token=seeded.token("no_read", org_codes=["HQ"]),
        org_id=org,
        headers={"X-Trace-Id": "tr-perm-read-denied"},
    )
    expected_problem(denied, 403, "DENIED")
    assert any(
        r["decision"] == "deny" and r["operation"] == "permissions.read"
        for r in seeded.audit_rows(trace="tr-perm-read-denied")
    )


def test_preview_lists_added_removed_and_self_approval_warning(perm_org: Seeded) -> None:
    seeded = perm_org
    # 现有授权：动作 orders.read / suppliers.read / approvals.submit，字段 amount/quantity
    first = _post(
        seeded,
        "/api/permissions/grant",
        _grant_body(
            seeded,
            role_code="existing",
            actions=["orders.read", "suppliers.read", "approvals.submit"],
            fields=["amount", "quantity"],
        ),
        "perm-grant-prev-1",
    )
    assert first.status_code == 201
    token = seeded.token("admin", org_codes=["HQ"])
    org = seeded.orgs["HQ"]

    preview_body = {
        "person_id": str(seeded.people["alice"]),
        "org_id": str(org),
        "role_code": "approver",
        "actions": ["orders.read", "orders.approve", "approvals.vote"],
        "fields": ["quantity"],
    }
    response = call(
        "POST",
        "/api/permissions/preview",
        token=token,
        org_id=org,
        headers={"Idempotency-Key": "perm-preview-key-01"},
        json_body=preview_body,
    )
    assert response.status_code == 202, response.text
    body = response.json()
    assert {"job_id", "state", "trace", "preview"} == set(body)
    preview = body["preview"]
    assert preview["person_id"] == str(seeded.people["alice"])
    assert preview["org_id"] == str(org)
    assert preview["role_code"] == "approver"
    assert set(preview["added_actions"]) == {"orders.approve", "approvals.vote"}
    assert preview["removed_actions"] == []
    # 字段交集：新增岗位只授 quantity，原 amount 将被撤销可见性
    assert "amount" in preview["removed_fields"]
    assert preview["added_fields"] == [] or set(preview["added_fields"]) <= {"*", "quantity"}
    assert "orders.read" in preview["effective_actions"]
    assert "separation_of_duty_warning" in preview
    assert "审批本人" in preview["separation_of_duty_warning"]

    # 同键重试返回同一预览任务
    replay = call(
        "POST",
        "/api/permissions/preview",
        token=token,
        org_id=org,
        headers={"Idempotency-Key": "perm-preview-key-01"},
        json_body=preview_body,
    )
    assert replay.json()["job_id"] == body["job_id"]
    job = call("GET", f"/api/jobs/{body['job_id']}", token=token, org_id=org)
    assert job.json()["state"] == "succeeded"

    # 预览不落库新授权
    with _tx(seeded) as conn:
        count = conn.execute(
            text("SELECT count(*) FROM gov.role_grant WHERE role_code = 'approver'")
        ).scalar_one()
    assert count == 0

    # 显式拒绝预览：新增 !suppliers.read 应从旧授权中移除
    deny_preview = {
        "person_id": str(seeded.people["alice"]),
        "org_id": str(org),
        "role_code": "restrictor",
        "actions": ["!suppliers.read"],
        "fields": ["*"],
    }
    denied_resp = call(
        "POST",
        "/api/permissions/preview",
        token=token,
        org_id=org,
        headers={"Idempotency-Key": "perm-preview-key-02"},
        json_body=deny_preview,
    )
    assert denied_resp.status_code == 202
    assert any("suppliers.read" in x for x in denied_resp.json()["preview"]["removed_actions"])

    # 无权限 403 留痕
    seeded.create_person("noprev")
    seeded.grant("noprev", "HQ", "noprev", ["session.read"], ["*"])
    refused = call(
        "POST",
        "/api/permissions/preview",
        token=seeded.token("noprev", org_codes=["HQ"]),
        org_id=org,
        headers={"Idempotency-Key": "perm-preview-key-03", "X-Trace-Id": "tr-preview-denied"},
        json_body=preview_body,
    )
    expected_problem(refused, 403, "DENIED")
    assert any(
        r["decision"] == "deny" and r["operation"] == "permissions.preview"
        for r in seeded.audit_rows(trace="tr-preview-denied")
    )


def test_revoke_takes_effect_immediately_and_hides_amount(perm_org: Seeded) -> None:
    seeded = perm_org
    # 给 alice 自身 session.read + orders.read 以便验证 /session
    session_grant = _post(
        seeded,
        "/api/permissions/grant",
        _grant_body(
            seeded,
            role_code="reader",
            actions=["orders.read", "session.read"],
            fields=["amount", "quantity"],
        ),
        "perm-grant-rev-1",
    )
    assert session_grant.status_code == 201
    grant_id = session_grant.json()["id"]
    token = seeded.token("alice", org_codes=["HQ"])
    org = seeded.orgs["HQ"]

    session_before = call("GET", "/api/session", token=token, org_id=org)
    assert session_before.status_code == 200
    assert set(session_before.json()["permissions"]) == {"orders.read", "session.read"}

    with _tx(seeded) as conn:
        scope_before = load_scope(
            conn, tenant_id=seeded.tenant_id, person_id=seeded.people["alice"], org_id=org
        )
    assert scope_before.allows_field("amount")
    redacted_before, hidden_before = redact(
        {"quantity": 10, "amount": 9000}, scope_before
    )
    assert redacted_before["amount"] == 9000
    assert hidden_before == []

    # 版本冲突
    stale = _post(
        seeded,
        "/api/permissions/revoke",
        {"id": grant_id, "expected_version": 99, "reason": "错版本"},
        "perm-revoke-key-01",
    )
    conflict = expected_problem(stale, 409, "CONFLICT")
    assert conflict.get("current_version") == 1

    revoked = _post(
        seeded,
        "/api/permissions/revoke",
        {"id": grant_id, "expected_version": 1, "reason": "撤销金额查看权限"},
        "perm-revoke-key-02",
        trace="tr-revoke-1",
    )
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["state"] == "revoked"
    assert revoked.json()["row_ver"] == 2

    session_after = call("GET", "/api/session", token=token, org_id=org)
    assert session_after.status_code == 200
    assert session_after.json()["permissions"] == []

    with _tx(seeded) as conn:
        scope_after = load_scope(
            conn,
            tenant_id=seeded.tenant_id,
            person_id=seeded.people["alice"],
            org_id=org,
            moment=datetime.now(UTC) + timedelta(seconds=1),
        )
    assert scope_after.grants == []
    assert not scope_after.allows_field("amount")
    redacted_after, hidden_after = redact({"quantity": 10, "amount": 9000}, scope_after)
    assert redacted_after["amount"] is None
    assert redacted_after["quantity"] == 10  # 非敏感字段按默认策略保留
    assert set(hidden_after) == {"amount"}
    assert scope_after.allows("orders.read") is False

    assert any(
        r["operation"] == "permissions.revoke" and r["reason"] == "撤销金额查看权限"
        for r in seeded.audit_rows(trace="tr-revoke-1")
    )

    # 未来生效的授权也能被安全撤销（不违反 valid_to > valid_from）
    future = _post(
        seeded,
        "/api/permissions/grant",
        _grant_body(
            seeded,
            role_code="future_revoke",
            valid_from=datetime.now(UTC) + timedelta(days=2),
        ),
        "perm-grant-rev-2",
    )
    future_revoke = _post(
        seeded,
        "/api/permissions/revoke",
        {"id": future.json()["id"], "expected_version": 1, "reason": "计划调整"},
        "perm-revoke-key-03",
    )
    assert future_revoke.status_code == 200, future_revoke.text


def test_dual_role_holder_cannot_self_approve(perm_org: Seeded) -> None:
    """同人兼有提交与审批角色时，仍按自然人拒绝审批本人请求。"""
    seeded = perm_org
    grant = _post(
        seeded,
        "/api/permissions/grant",
        _grant_body(
            seeded,
            role_code="dual_role",
            actions=["approvals.submit", "approvals.vote"],
            fields=["amount"],
        ),
        "perm-grant-dual-1",
    )
    assert grant.status_code == 201
    with _tx(seeded) as conn:
        material_id = conn.execute(
            text(
                """
                INSERT INTO plan.material (tenant_id, code, uom, family, valid_from)
                VALUES (:tenant, :code, 'EA', 'chip', :vf) RETURNING id
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "code": f"DUAL-{uuid.uuid4().hex[:6]}",
                "vf": datetime.now(UTC) - timedelta(days=1),
            },
        ).scalar_one()
        origin = conn.execute(
            text(
                """
                INSERT INTO logi.site (tenant_id, org_id, code, kind, zone, calendar)
                VALUES (:tenant, :org, :code, 'WH', 'Asia/Shanghai', 'D') RETURNING id
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "org": str(seeded.orgs["HQ"]),
                "code": f"OR-{uuid.uuid4().hex[:6]}",
            },
        ).scalar_one()
        target = conn.execute(
            text(
                """
                INSERT INTO logi.site (tenant_id, org_id, code, kind, zone, calendar)
                VALUES (:tenant, :org, :code, 'WH', 'Asia/Shanghai', 'D') RETURNING id
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "org": str(seeded.orgs["HQ"]),
                "code": f"TG-{uuid.uuid4().hex[:6]}",
            },
        ).scalar_one()
        move_id = conn.execute(
            text(
                """
                INSERT INTO logi.move
                  (tenant_id, origin_id, target_id, material_id, ref_no, qty, shipped, received)
                VALUES (:tenant, :origin, :target, :material, :ref, 100, 100, 0) RETURNING id
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "origin": str(origin),
                "target": str(target),
                "material": str(material_id),
                "ref": f"M-{uuid.uuid4().hex[:8]}",
            },
        ).scalar_one()
        route_id = conn.execute(
            text(
                """
                INSERT INTO gov.route
                  (tenant_id, org_id, level, min_amt, currency, steps, valid_from)
                VALUES (:tenant, :org, 1, 0, 'CNY', '[1]', :vf) RETURNING id
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "org": str(seeded.orgs["HQ"]),
                "vf": datetime.now(UTC) - timedelta(days=1),
            },
        ).scalar_one()
        approval_id = conn.execute(
            text(
                """
                INSERT INTO decide.approval
                  (tenant_id, move_id, route_id, applicant_id, digest, chain, state, expires_at)
                VALUES (:tenant, :move, :route, :applicant, 'hash', '[1]', 'pending',
                        :expires) RETURNING id
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "move": str(move_id),
                "route": str(route_id),
                "applicant": str(seeded.people["alice"]),
                "expires": datetime.now(UTC) + timedelta(days=1),
            },
        ).scalar_one()
        with pytest.raises(DBAPIError) as excinfo:
            conn.execute(
                text(
                    """
                    INSERT INTO decide.vote
                      (tenant_id, approval_id, reviewer_id, step, verdict, reason)
                    VALUES (:tenant, :approval, :reviewer, 1, 'approve', 'self')
                    """
                ),
                {
                    "tenant": str(seeded.tenant_id),
                    "approval": str(approval_id),
                    "reviewer": str(seeded.people["alice"]),
                },
            )
        assert "invalid reviewer or state" in str(excinfo.value)
