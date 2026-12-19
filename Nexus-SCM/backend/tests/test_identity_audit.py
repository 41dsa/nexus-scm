"""企业身份、租户事务与审计的集成测试。

覆盖：OIDC 适配、GET /session、逐请求租户事务、岗位与字段交集、
两租户互不可见、撤权即时生效、停用即时拒绝、拒绝审计独立落库。
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

import httpx
import jwt
import pytest
from app.core.authorization import Scope, load_scope, redact
from app.core.deps import RequestContext, require_permission
from app.core.errors import DomainError
from app.core.identity import (
    MockIdentityProvider,
    OidcProvider,
    Principal,
    principal_from_claims,
)
from fastapi import Depends
from sqlalchemy import text
from sqlalchemy.engine import Engine

# ---------------------------------------------------------------------------
# 测试数据工具
# ---------------------------------------------------------------------------


@dataclass
class Seeded:
    """在隔离测试库上建立的一个租户的数据。"""

    engine: Engine
    tenant_id: uuid.UUID
    orgs: dict[str, uuid.UUID] = field(default_factory=dict)
    people: dict[str, uuid.UUID] = field(default_factory=dict)
    grants: dict[str, uuid.UUID] = field(default_factory=dict)

    def _run(self, sql: str, params: dict[str, Any]) -> Any:
        with self.engine.begin() as conn:
            conn.execute(
                text("SELECT set_config('app.tenant_id', :tenant, true)"),
                {"tenant": str(self.tenant_id)},
            )
            result = conn.execute(text(sql), params)
            try:
                return result.scalar_one_or_none()
            except Exception:
                return None

    def create_org(self, code: str, *, parent: uuid.UUID | None = None, valid_to=None) -> uuid.UUID:
        org_id = uuid.uuid4()
        self._run(
            """
            INSERT INTO gov.org (tenant_id, id, parent_id, legal_no, code, zone, valid_from, valid_to)
            VALUES (:t, :id, :parent, :legal, :code, 'Asia/Shanghai', :vf, :vt)
            """,
            {
                "t": str(self.tenant_id),
                "id": str(org_id),
                "parent": str(parent) if parent else None,
                "legal": f"LEGAL-{code}-{org_id.hex[:6]}",
                "code": code,
                "vf": datetime.now(UTC) - timedelta(days=1),
                "vt": valid_to,
            },
        )
        self.orgs[code] = org_id
        return org_id

    def create_person(
        self,
        key: str,
        *,
        state: str = "active",
        valid_from: datetime | None = None,
        valid_to: datetime | None = None,
    ) -> uuid.UUID:
        person_id = uuid.uuid4()
        self._run(
            """
            INSERT INTO gov.person (tenant_id, id, identity_key, state, valid_from, valid_to)
            VALUES (:t, :id, :key, :state, :vf, :vt)
            """,
            {
                "t": str(self.tenant_id),
                "id": str(person_id),
                "key": key,
                "state": state,
                "vf": valid_from or datetime.now(UTC) - timedelta(days=1),
                "vt": valid_to,
            },
        )
        self.people[key] = person_id
        return person_id

    def grant(
        self,
        person_key: str,
        org_code: str,
        role_code: str,
        actions: list[str],
        fields: list[str],
        *,
        valid_from: datetime | None = None,
        valid_to: datetime | None = None,
    ) -> uuid.UUID:
        grant_id = uuid.uuid4()
        self._run(
            """
            INSERT INTO gov.role_grant
              (tenant_id, id, person_id, org_id, role_code, actions, fields, valid_from, valid_to)
            VALUES (:t, :id, :person, :org, :role, CAST(:actions AS jsonb),
                    CAST(:fields AS jsonb), :vf, :vt)
            """,
            {
                "t": str(self.tenant_id),
                "id": str(grant_id),
                "person": str(self.people[person_key]),
                "org": str(self.orgs[org_code]),
                "role": role_code,
                "actions": json.dumps(actions),
                "fields": json.dumps(fields),
                "vf": valid_from or datetime.now(UTC) - timedelta(days=1),
                "vt": valid_to,
            },
        )
        self.grants[f"{person_key}:{role_code}"] = grant_id
        return grant_id

    def delegate(
        self,
        grant_id: uuid.UUID,
        delegate_key: str,
        *,
        valid_from: datetime | None = None,
        valid_to: datetime | None = None,
    ) -> uuid.UUID:
        delegation_id = uuid.uuid4()
        self._run(
            """
            INSERT INTO gov.delegation
              (tenant_id, id, grant_id, delegate_id, valid_from, valid_to)
            VALUES (:t, :id, :grant, :delegate, :vf, :vt)
            """,
            {
                "t": str(self.tenant_id),
                "id": str(delegation_id),
                "grant": str(grant_id),
                "delegate": str(self.people[delegate_key]),
                "vf": valid_from or datetime.now(UTC) - timedelta(days=1),
                "vt": valid_to,
            },
        )
        return delegation_id

    def token(
        self,
        person_key: str,
        *,
        org_codes: list[str] | None = None,
        identity_key: str | None = None,
        expires_in: int | None = None,
    ) -> str:
        orgs = [self.orgs[c] for c in (org_codes or list(self.orgs)[:1])]
        return MockIdentityProvider().issue(
            tenant_id=self.tenant_id,
            person_id=self.people[person_key],
            identity_key=identity_key or person_key,
            org_ids=orgs,
            expires_in=expires_in,
        )

    def audit_rows(self, *, trace: str | None = None) -> list[dict[str, Any]]:
        sql = (
            "SELECT operation, decision, reason, trace, actor_id::text AS actor_id, object_key "
            "FROM gov.audit WHERE tenant_id = :t"
        )
        params: dict[str, Any] = {"t": str(self.tenant_id)}
        if trace is not None:
            sql += " AND trace = :trace"
            params["trace"] = trace
        sql += " ORDER BY created_at ASC"
        with self.engine.begin() as conn:
            conn.execute(
                text("SELECT set_config('app.tenant_id', :tenant, true)"),
                {"tenant": str(self.tenant_id)},
            )
            return [dict(row._mapping) for row in conn.execute(text(sql), params).all()]


@pytest.fixture
def seeded(app_database: Engine, api_runtime: None) -> Seeded:
    tenant = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    tenant.create_org("HQ")
    tenant.create_person("director", state="active")
    tenant.grant(
        "director",
        "HQ",
        "supply_chain_director",
        ["*.*"],
        ["*"],
    )
    return tenant


async def _request(
    method: str,
    path: str,
    *,
    token: str | None = None,
    org_id: uuid.UUID | None = None,
    headers: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
    app=None,
) -> httpx.Response:
    from app.main import create_app

    transport = httpx.ASGITransport(app=app or create_app())
    request_headers = dict(headers or {})
    if token is not None:
        request_headers["Authorization"] = f"Bearer {token}"
    if org_id is not None:
        request_headers["X-Org-Id"] = str(org_id)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.request(method, path, headers=request_headers, json=json_body)


def call(method: str, path: str, **kwargs) -> httpx.Response:
    return asyncio.run(_request(method, path, **kwargs))


def expected_problem(response: httpx.Response, status: int, code: str) -> dict[str, Any]:
    assert response.status_code == status, response.text
    body = response.json()
    assert set(body) >= {"code", "message", "trace", "retryable"}
    assert body["code"] == code
    return body


# ---------------------------------------------------------------------------
# GET /session 与会话
# ---------------------------------------------------------------------------


def test_session_returns_identity_orgs_permissions_and_trace(seeded: Seeded) -> None:
    token = seeded.token("director")
    org_id = seeded.orgs["HQ"]

    response = call("GET", "/api/session", token=token, org_id=org_id)

    body = response.json()
    assert response.status_code == 200
    assert set(body) == {"person_id", "org_ids", "permissions", "trace"}
    assert body["person_id"] == str(seeded.people["director"])
    assert body["org_ids"] == [str(org_id)]
    assert "*.*" in body["permissions"]
    assert body["trace"].startswith("tr-")


def test_session_echoes_trace_header(seeded: Seeded) -> None:
    token = seeded.token("director")
    org_id = seeded.orgs["HQ"]

    response = call(
        "GET",
        "/api/session",
        token=token,
        org_id=org_id,
        headers={"X-Trace-Id": "tr-session-001"},
    )

    assert response.status_code == 200
    assert response.json()["trace"] == "tr-session-001"
    assert response.headers["X-Trace-Id"] == "tr-session-001"


def test_missing_or_malformed_token_is_rejected(seeded: Seeded) -> None:
    org_id = seeded.orgs["HQ"]

    no_token = call("GET", "/api/session", org_id=org_id)
    expected_problem(no_token, 401, "AUTH_REQUIRED")

    bad_scheme = call(
        "GET",
        "/api/session",
        org_id=org_id,
        headers={"Authorization": f"Basic {seeded.token('director')}"},
    )
    expected_problem(bad_scheme, 401, "AUTH_REQUIRED")

    garbage = call(
        "GET",
        "/api/session",
        org_id=org_id,
        headers={"Authorization": "Bearer not-a-jwt"},
    )
    expected_problem(garbage, 401, "AUTH_REQUIRED")


def test_expired_token_is_rejected(seeded: Seeded) -> None:
    token = seeded.token("director", expires_in=-10)
    response = call("GET", "/api/session", token=token, org_id=seeded.orgs["HQ"])
    expected_problem(response, 401, "AUTH_REQUIRED")


def test_missing_org_header_is_rejected(seeded: Seeded) -> None:
    token = seeded.token("director")
    response = call("GET", "/api/session", token=token)
    expected_problem(response, 400, "BAD_INPUT")


def test_org_outside_token_is_denied_and_audited(seeded: Seeded) -> None:
    other_org = seeded.create_org("OTHER")
    token = seeded.token("director", org_codes=["HQ"])

    response = call("GET", "/api/session", token=token, org_id=other_org)

    body = expected_problem(response, 403, "DENIED")
    rows = seeded.audit_rows(trace=body["trace"])
    assert any(r["decision"] == "deny" for r in rows)
    assert any("组织" in (r["reason"] or "") for r in rows)


# ---------------------------------------------------------------------------
# 租户隔离
# ---------------------------------------------------------------------------


def test_two_tenants_are_invisible_to_each_other(seeded: Seeded, app_database: Engine) -> None:
    other = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    other.create_org("HQ")
    other.create_person("director")
    other.grant("director", "HQ", "supply_chain_director", ["*.*"], ["*"])

    # 租户 A 的令牌只带 A 的组织，看不到 B 的组织。
    token_a = seeded.token("director")
    response_a = call("GET", "/api/session", token=token_a, org_id=other.orgs["HQ"])
    body_a = expected_problem(response_a, 403, "DENIED")
    assert body_a["code"] == "DENIED"
    assert seeded.audit_rows(trace=body_a["trace"])

    # 把 B 的人员 id 塞进 A 的租户令牌：A 的租户上下文看不到 B 的人员。
    forged = MockIdentityProvider().issue(
        tenant_id=seeded.tenant_id,
        person_id=other.people["director"],
        identity_key="director",
        org_ids=[seeded.orgs["HQ"]],
    )
    forged_response = call("GET", "/api/session", token=forged, org_id=seeded.orgs["HQ"])
    forged_body = expected_problem(forged_response, 403, "DENIED")
    rows_a = seeded.audit_rows(trace=forged_body["trace"])
    assert any(r["decision"] == "deny" and "身份" in (r["reason"] or "") for r in rows_a)
    # B 的审计与数据完全不受影响。
    assert other.audit_rows() == []

    # 各自的正常会话互不影响。
    token_b = other.token("director")
    ok_b = call("GET", "/api/session", token=token_b, org_id=other.orgs["HQ"])
    assert ok_b.status_code == 200
    assert ok_b.json()["person_id"] == str(other.people["director"])


def test_same_connection_does_not_leak_tenant_between_transactions(
    app_database: Engine, seeded: Seeded
) -> None:
    """同一连接归还后再次使用，不带租户上下文就看不到任何行。"""
    from sqlalchemy import create_engine
    from sqlalchemy.pool import NullPool

    isolated = create_engine(
        app_database.url.render_as_string(hide_password=False), poolclass=NullPool, future=True
    )
    try:
        _assert_no_tenant_leak(isolated, seeded)
    finally:
        isolated.dispose()


def _assert_no_tenant_leak(engine: Engine, seeded: Seeded) -> None:
    with engine.connect() as conn:
        with conn.begin():
            conn.execute(
                text("SELECT set_config('app.tenant_id', :t, true)"),
                {"t": str(seeded.tenant_id)},
            )
            visible = conn.execute(text("SELECT count(*) FROM gov.person")).scalar_one()
            assert visible >= 1

        with conn.begin():
            # 上一个事务的 SET LOCAL 已随事务结束失效。
            leaked = conn.execute(text("SELECT count(*) FROM gov.person")).scalar_one()
            assert leaked == 0


# ---------------------------------------------------------------------------
# 人员状态与撤权即时生效
# ---------------------------------------------------------------------------


def test_disabled_person_is_rejected_on_next_request_and_audited(seeded: Seeded) -> None:
    token = seeded.token("director")
    org_id = seeded.orgs["HQ"]

    assert call("GET", "/api/session", token=token, org_id=org_id).status_code == 200

    # 停用人员。
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :t, true)"),
            {"t": str(seeded.tenant_id)},
        )
        conn.execute(
            text("UPDATE gov.person SET state = 'disabled' WHERE id = :id"),
            {"id": str(seeded.people["director"])},
        )

    response = call(
        "GET",
        "/api/session",
        token=token,
        org_id=org_id,
        headers={"X-Trace-Id": "tr-disabled-001"},
    )
    expected_problem(response, 403, "DENIED")
    rows = seeded.audit_rows(trace="tr-disabled-001")
    assert len(rows) == 1
    assert rows[0]["decision"] == "deny"
    assert "停用" in rows[0]["reason"]

    # 重新启用后旧会话恢复（撤权与停用在下一次请求重新判断）。
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :t, true)"),
            {"t": str(seeded.tenant_id)},
        )
        conn.execute(
            text("UPDATE gov.person SET state = 'active' WHERE id = :id"),
            {"id": str(seeded.people["director"])},
        )
    assert call("GET", "/api/session", token=token, org_id=org_id).status_code == 200


def test_revocation_takes_effect_on_next_request(seeded: Seeded) -> None:
    seeded.create_person("buyer")
    grant_id = seeded.grant(
        "buyer",
        "HQ",
        "purchase_manager",
        ["supplier.read", "supplier.register"],
        ["quantity"],
    )
    token = seeded.token("buyer")
    org_id = seeded.orgs["HQ"]

    first = call("GET", "/api/session", token=token, org_id=org_id)
    assert first.status_code == 200
    assert set(first.json()["permissions"]) == {"supplier.read", "supplier.register"}

    # 只撤销 supplier.register：把原授权置为已到期，另授一条只剩只读的岗位。
    past = datetime.now(UTC) - timedelta(seconds=1)
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :t, true)"),
            {"t": str(seeded.tenant_id)},
        )
        conn.execute(
            text("UPDATE gov.role_grant SET valid_to = :past WHERE id = :id"),
            {"past": past, "id": str(grant_id)},
        )
    seeded.grant("buyer", "HQ", "purchase_viewer", ["supplier.read"], ["quantity"])

    second = call("GET", "/api/session", token=token, org_id=org_id)
    assert second.status_code == 200
    assert set(second.json()["permissions"]) == {"supplier.read"}


def test_require_permission_denies_and_audits_denial(seeded: Seeded) -> None:
    """无权动作返回 403，并在独立事务中留下拒绝审计。"""
    from app.main import create_app

    seeded.create_person("buyer")
    seeded.grant("buyer", "HQ", "purchase_viewer", ["supplier.read"], ["quantity"])
    seeded.grant("buyer", "HQ", "flow_reader", ["orders.read"], ["quantity"])
    token = seeded.token("buyer")
    org_id = seeded.orgs["HQ"]

    probe = create_app()

    @probe.get("/api/_probe/read")
    def probe_read(
        context: Annotated[RequestContext, Depends(require_permission("supplier.read"))],
    ) -> dict[str, str]:
        return {"ok": str(context.principal.person_id)}

    @probe.get("/api/_probe/write")
    def probe_write(
        _: Annotated[RequestContext, Depends(require_permission("supplier.register"))],
    ) -> dict[str, str]:
        return {"ok": "yes"}

    allowed = call("GET", "/api/_probe/read", token=token, org_id=org_id, app=probe)
    assert allowed.status_code == 200

    denied = call(
        "GET",
        "/api/_probe/write",
        token=token,
        org_id=org_id,
        headers={"X-Trace-Id": "tr-denied-write"},
        app=probe,
    )
    expected_problem(denied, 403, "DENIED")
    rows = seeded.audit_rows(trace="tr-denied-write")
    assert len(rows) == 1
    assert rows[0]["decision"] == "deny"
    assert rows[0]["operation"] == "supplier.register"
    assert rows[0]["actor_id"] == str(seeded.people["buyer"])


# ---------------------------------------------------------------------------
# 岗位与字段交集
# ---------------------------------------------------------------------------


def test_multiple_roles_union_actions_and_intersect_fields(seeded: Seeded) -> None:
    person_id = seeded.create_person("buyer")
    org_id = seeded.orgs["HQ"]
    seeded.grant("buyer", "HQ", "role_a", ["supplier.read"], ["quantity", "amount"])
    seeded.grant("buyer", "HQ", "role_b", ["orders.read"], ["quantity", "due_at"])

    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :t, true)"),
            {"t": str(seeded.tenant_id)},
        )
        scope = load_scope(
            conn,
            tenant_id=seeded.tenant_id,
            person_id=person_id,
            org_id=org_id,
        )
    assert scope.allows("supplier.read")
    assert scope.allows("orders.read")
    assert not scope.allows("supplier.register")
    # 字段取交集：只有 quantity 同时被两个岗位授权。
    assert scope.allows_field("quantity")
    assert not scope.allows_field("amount")
    assert not scope.allows_field("due_at")


def test_wildcard_fields_do_not_weaken_restricted_role(seeded: Seeded) -> None:
    person_id = seeded.create_person("buyer")
    org_id = seeded.orgs["HQ"]
    seeded.grant("buyer", "HQ", "director", ["*.*"], ["*"])
    seeded.grant("buyer", "HQ", "viewer", ["supplier.read"], ["quantity"])

    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :t, true)"),
            {"t": str(seeded.tenant_id)},
        )
        scope = load_scope(conn, tenant_id=seeded.tenant_id, person_id=person_id, org_id=org_id)
    assert scope.allows("supplier.read")
    # 动作取并集：director 的通配授权使 supplier.register 被允许；
    # 字段取交集：只保留两个岗位都授权的 quantity。
    assert scope.allows("supplier.register")
    assert scope.allows_field("quantity")
    assert not scope.allows_field("amount")


def test_wildcard_only_grants_allow_all_fields(seeded: Seeded) -> None:
    person_id = seeded.create_person("director2")
    org_id = seeded.orgs["HQ"]
    seeded.grant("director2", "HQ", "director", ["*.*"], ["*"])
    seeded.grant("director2", "HQ", "director_scope", ["orders.read"], ["*"])

    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :t, true)"),
            {"t": str(seeded.tenant_id)},
        )
        scope = load_scope(conn, tenant_id=seeded.tenant_id, person_id=person_id, org_id=org_id)
    assert scope.allows_field("amount")
    assert scope.allows_field("anything_at_all")


def test_explicit_deny_wins_over_wildcard_allow(seeded: Seeded) -> None:
    person_id = seeded.create_person("hybrid")
    org_id = seeded.orgs["HQ"]
    seeded.grant("hybrid", "HQ", "director", ["*.*"], ["*"])
    seeded.grant("hybrid", "HQ", "restricted", ["!supplier.register"], ["!amount"])

    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :t, true)"),
            {"t": str(seeded.tenant_id)},
        )
        scope = load_scope(conn, tenant_id=seeded.tenant_id, person_id=person_id, org_id=org_id)
    assert scope.allows("supplier.read")
    assert not scope.allows("supplier.register")
    assert not scope.allows_field("amount")
    assert scope.allows_field("quantity")


def test_expired_grant_and_future_grant_are_ignored(seeded: Seeded) -> None:
    person_id = seeded.create_person("late")
    org_id = seeded.orgs["HQ"]
    now = datetime.now(UTC)
    seeded.grant(
        "late", "HQ", "expired", ["supplier.read"], ["*"],
        valid_from=now - timedelta(days=10), valid_to=now - timedelta(days=1),
    )
    seeded.grant(
        "late", "HQ", "future", ["orders.read"], ["*"],
        valid_from=now + timedelta(days=1),
    )

    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :t, true)"),
            {"t": str(seeded.tenant_id)},
        )
        scope = load_scope(conn, tenant_id=seeded.tenant_id, person_id=person_id, org_id=org_id)
    assert scope.grants == []
    assert scope.action_codes() == []
    assert not scope.allows("supplier.read")


def test_delegation_grants_delegate_without_removing_owner(seeded: Seeded) -> None:
    owner_id = seeded.create_person("owner")
    delegate_id = seeded.create_person("delegate")
    org_id = seeded.orgs["HQ"]
    grant_id = seeded.grant("owner", "HQ", "approver", ["approvals.vote"], ["amount"])

    now = datetime.now(UTC)
    # 已过期的代理不生效。
    seeded.delegate(
        grant_id, "delegate",
        valid_from=now - timedelta(days=5), valid_to=now - timedelta(days=1),
    )
    # 未生效的代理不生效。
    seeded.delegate(
        grant_id, "delegate",
        valid_from=now + timedelta(days=1),
    )

    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :t, true)"),
            {"t": str(seeded.tenant_id)},
        )
        expired_scope = load_scope(conn, tenant_id=seeded.tenant_id, person_id=delegate_id, org_id=org_id)
    assert not expired_scope.allows("approvals.vote")

    # 有效的代理：受托人获得权限，原持有人不因存在代理而失去权限。
    seeded.delegate(
        grant_id, "delegate",
        valid_from=now - timedelta(hours=1), valid_to=now + timedelta(hours=1),
    )
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :t, true)"),
            {"t": str(seeded.tenant_id)},
        )
        delegate_scope = load_scope(conn, tenant_id=seeded.tenant_id, person_id=delegate_id, org_id=org_id)
        owner_scope = load_scope(conn, tenant_id=seeded.tenant_id, person_id=owner_id, org_id=org_id)
    assert delegate_scope.allows("approvals.vote")
    assert delegate_scope.grants[0].delegated_from == owner_id
    assert owner_scope.allows("approvals.vote")
    assert owner_scope.grants[0].delegated_from is None


def test_redact_hides_sensitive_fields_without_permission(seeded: Seeded) -> None:
    person_id = seeded.create_person("planner")
    org_id = seeded.orgs["HQ"]
    seeded.grant("planner", "HQ", "planner", ["orders.read"], ["quantity"])
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :t, true)"),
            {"t": str(seeded.tenant_id)},
        )
        scope = load_scope(conn, tenant_id=seeded.tenant_id, person_id=person_id, org_id=org_id)

    payload = {"quantity": 12, "amount": 9800, "cost": 8800, "status": "open"}
    redacted, hidden = redact(payload, scope)
    assert redacted["quantity"] == 12
    assert redacted["status"] == "open"
    assert redacted["amount"] is None
    assert redacted["cost"] is None
    assert set(hidden) == {"amount", "cost"}


# ---------------------------------------------------------------------------
# 审计只增与独立落库
# ---------------------------------------------------------------------------


def test_audit_row_survives_unrelated_transaction_rollback(seeded: Seeded) -> None:
    """业务事务回滚不会带走已经独立提交的审计行。"""
    from app.core.audit import ALLOW, AuditEntry, digest_of, write_audit

    engine = seeded.engine
    with engine.connect() as conn:
        trans = conn.begin()
        conn.execute(
            text("SELECT set_config('app.tenant_id', :t, true)"),
            {"t": str(seeded.tenant_id)},
        )
        conn.execute(
            text(
                """
                INSERT INTO gov.audit
                  (tenant_id, actor_id, object_key, operation, decision, reason, trace, digest)
                VALUES (:t, :actor, 'org:test', 'supplier.read', 'allow', 'ok', 'tr-independent', 'sha256:x')
                """
            ),
            {"t": str(seeded.tenant_id), "actor": str(seeded.people["director"])},
        )
        trans.rollback()

    # 业务事务回滚后审计表里没有该行（它属于被回滚的事务）。
    assert seeded.audit_rows(trace="tr-independent") == []

    # 独立的审计写入不受影响。
    write_audit(
        engine,
        AuditEntry(
            tenant_id=seeded.tenant_id,
            actor_id=seeded.people["director"],
            object_key="org:test",
            operation="supplier.read",
            decision=ALLOW,
            reason="ok",
            trace="tr-independent-2",
            digest=digest_of("x"),
        ),
    )
    rows = seeded.audit_rows(trace="tr-independent-2")
    assert len(rows) == 1
    assert rows[0]["decision"] == "allow"


def test_audit_rejects_update_and_delete_by_app_role(seeded: Seeded) -> None:
    """应用账号对审计表没有改写与删除权限。"""
    from sqlalchemy.exc import DBAPIError

    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :t, true)"),
            {"t": str(seeded.tenant_id)},
        )
        conn.execute(
            text(
                """
                INSERT INTO gov.audit
                  (tenant_id, actor_id, object_key, operation, decision, reason, trace, digest)
                VALUES (:t, :actor, 'org:test', 'supplier.read', 'allow', 'ok', 'tr-priv', 'sha256:x')
                """
            ),
            {"t": str(seeded.tenant_id), "actor": str(seeded.people["director"])},
        )

    with pytest.raises(DBAPIError), seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :t, true)"),
            {"t": str(seeded.tenant_id)},
        )
        conn.execute(text("DELETE FROM gov.audit WHERE trace = 'tr-priv'"))

    with pytest.raises(DBAPIError), seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :t, true)"),
            {"t": str(seeded.tenant_id)},
        )
        conn.execute(text("UPDATE gov.audit SET reason = 'x' WHERE trace = 'tr-priv'"))

    assert len(seeded.audit_rows(trace="tr-priv")) == 1


# ---------------------------------------------------------------------------
# OIDC 适配
# ---------------------------------------------------------------------------


class _StubJwkClient:
    def __init__(self, public_key: Any) -> None:
        self._public_key = public_key

    def get_signing_key_from_jwt(self, _token: str) -> Any:
        class _Key:
            key = self._public_key

        return _Key()


def test_oidc_provider_verifies_rs256_token_and_rejects_expired() -> None:
    from cryptography.hazmat.primitives.asymmetric import rsa

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_key = private_key.public_key()
    provider = OidcProvider(
        issuer="https://idp.example.test",
        audience="nexus-scm",
        jwks_url="https://idp.example.test/.well-known/jwks.json",
        jwk_client=_StubJwkClient(public_key),
    )

    now = int(time.time())
    person_id = str(uuid.uuid4())
    tenant_id = str(uuid.uuid4())
    org_id = str(uuid.uuid4())
    payload = {
        "iss": "https://idp.example.test",
        "aud": "nexus-scm",
        "sub": "alice",
        "iat": now,
        "exp": now + 300,
        "tenant_id": tenant_id,
        "person_id": person_id,
        "org_ids": [org_id],
    }
    token = jwt.encode(payload, private_key, algorithm="RS256")

    principal = provider.verify(token)
    assert isinstance(principal, Principal)
    assert str(principal.tenant_id) == tenant_id
    assert str(principal.person_id) == person_id
    assert principal.identity_key == "alice"
    assert str(principal.org_ids[0]) == org_id

    expired_payload = {**payload, "iat": now - 600, "exp": now - 300}
    expired = jwt.encode(expired_payload, private_key, algorithm="RS256")
    with pytest.raises(DomainError) as excinfo:
        provider.verify(expired)
    assert excinfo.value.status_code == 401

    wrong_audience = jwt.encode({**payload, "aud": "another-service"}, private_key, algorithm="RS256")
    with pytest.raises(DomainError):
        provider.verify(wrong_audience)

    wrong_issuer = jwt.encode({**payload, "iss": "https://evil.example.test"}, private_key, algorithm="RS256")
    with pytest.raises(DomainError):
        provider.verify(wrong_issuer)


def test_principal_requires_tenant_and_person_and_org_format() -> None:
    now = int(time.time())
    base = {
        "sub": "alice",
        "iat": now,
        "exp": now + 300,
        "tenant_id": str(uuid.uuid4()),
        "person_id": str(uuid.uuid4()),
        "org_ids": [str(uuid.uuid4())],
    }
    assert principal_from_claims(base).identity_key == "alice"
    with pytest.raises(DomainError):
        principal_from_claims({**base, "tenant_id": None})
    with pytest.raises(DomainError):
        principal_from_claims({**base, "person_id": "not-a-uuid"})
    with pytest.raises(DomainError):
        principal_from_claims({**base, "org_ids": "all"})


def test_scope_action_wildcards() -> None:
    allow_all = Scope(org_id=uuid.uuid4(), allowed_actions={"*.*"})
    assert allow_all.allows("supplier.read")
    assert allow_all.allows("orders.submit")

    denied = Scope(org_id=uuid.uuid4(), allowed_actions={"*.*"}, denied_actions={"supplier.register"})
    assert denied.allows("supplier.read")
    assert not denied.allows("supplier.register")

    resource = Scope(org_id=uuid.uuid4(), allowed_actions={"supplier.*"})
    assert resource.allows("supplier.read")
    assert not resource.allows("orders.read")
