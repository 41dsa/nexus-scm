"""P59 系统管理 / 用户管理：同步、调岗、禁用与任务交接。"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from app.core.authorization import load_scope
from sqlalchemy import text
from sqlalchemy.engine import Engine

from tests.test_identity_audit import Seeded, call, expected_problem


@pytest.fixture
def admin_org(app_database: Engine, api_runtime: None) -> Seeded:
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_org("TARGET")
    seeded.create_person("admin")
    seeded.grant("admin", "HQ", "system_admin", ["*.*"], ["*"])
    return seeded


@contextmanager
def _tx(seeded: Seeded) -> Iterator:
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        yield conn


def _create_connector(seeded: Seeded, org_code: str, scope_key: str = "demo-directory") -> uuid.UUID:
    connector_id = uuid.uuid4()
    with _tx(seeded) as conn:
        conn.execute(
            text(
                """
                INSERT INTO gov.connector
                  (tenant_id, id, org_id, source_key, scope_key, secret_ref, schedule, cursor_seq)
                VALUES (:tenant, :id, :org, 'DIRECTORY', :scope, 'vault://demo/directory', 'daily', 0)
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "id": str(connector_id),
                "org": str(seeded.orgs[org_code]),
                "scope": scope_key,
            },
        )
    return connector_id


def _create_risk_task(
    seeded: Seeded,
    owner_id: uuid.UUID,
    *,
    due_at: datetime,
    state: str = "open",
) -> tuple[uuid.UUID, uuid.UUID]:
    risk_id = uuid.uuid4()
    task_id = uuid.uuid4()
    with _tx(seeded) as conn:
        conn.execute(
            text(
                """
                INSERT INTO risk.risk
                  (tenant_id, id, org_id, owner_id, fingerprint, level, detected_at, state)
                VALUES (:tenant, :id, :org, :owner, :fp, 2, :detected, 'open')
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "id": str(risk_id),
                "org": str(seeded.orgs["HQ"]),
                "owner": str(owner_id),
                "fp": f"fp-{risk_id}",
                "detected": due_at - timedelta(hours=2),
            },
        )
        conn.execute(
            text(
                """
                INSERT INTO risk.task
                  (tenant_id, id, risk_id, owner_id, due_at, state)
                VALUES (:tenant, :id, :risk, :owner, :due, :state)
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "id": str(task_id),
                "risk": str(risk_id),
                "owner": str(owner_id),
                "due": due_at,
                "state": state,
            },
        )
    return risk_id, task_id


def _post(path: str, seeded: Seeded, body: dict, key: str | None, trace: str | None = None,
          account: str = "admin", org_code: str = "HQ"):
    headers = {}
    if key is not None:
        headers["Idempotency-Key"] = key
    if trace:
        headers["X-Trace-Id"] = trace
    return call(
        "POST",
        path,
        token=seeded.token(account, org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
        headers=headers,
        json_body=body,
    )


def test_list_users_pagination_filters_and_permission(admin_org: Seeded) -> None:
    seeded = admin_org
    for i in range(3):
        seeded.create_person(f"member-{i}")
    token = seeded.token("admin", org_codes=["HQ"])
    org = seeded.orgs["HQ"]

    response = call("GET", "/api/users?limit=2", token=token, org_id=org)
    assert response.status_code == 200, response.text
    body = response.json()
    assert {"items", "trace", "as_of", "stale", "redacted"} <= set(body)
    assert len(body["items"]) == 2
    assert body["stale"] is False
    assert body["redacted"] == []
    first_item = body["items"][0]
    assert {"id", "row_ver", "identity_key", "state", "valid_from", "org_ids", "digest"} <= set(first_item)
    assert body.get("next_cursor")

    # 游标翻页不重不漏
    seen = {item["id"] for item in body["items"]}
    cursor = body["next_cursor"]
    while cursor:
        page = call("GET", f"/api/users?limit=2&cursor={cursor}", token=token, org_id=org)
        assert page.status_code == 200
        page_body = page.json()
        for item in page_body["items"]:
            assert item["id"] not in seen
            seen.add(item["id"])
        cursor = page_body.get("next_cursor")
    assert len(seen) == 4  # admin + member-0/1/2

    filtered = call("GET", "/api/users?identity_key=member-1&state=active", token=token, org_id=org)
    items = filtered.json()["items"]
    assert len(items) == 1
    assert items[0]["identity_key"] == "member-1"

    bad_cursor = call("GET", "/api/users?cursor=not-valid-cursor", token=token, org_id=org)
    expected_problem(bad_cursor, 400, "BAD_INPUT")

    seeded.create_person("reader")
    seeded.grant("reader", "HQ", "viewer", ["session.read"], ["*"])
    denied = call(
        "GET",
        "/api/users",
        token=seeded.token("reader"),
        org_id=org,
        headers={"X-Trace-Id": "tr-users-read-denied"},
    )
    expected_problem(denied, 403, "DENIED")
    assert any(
        row["decision"] == "deny" and row["operation"] == "users.read"
        for row in seeded.audit_rows(trace="tr-users-read-denied")
    )


def test_sync_users_creates_accounts_idempotently(admin_org: Seeded) -> None:
    seeded = admin_org
    connector_id = _create_connector(seeded, "HQ", "sync-scope")
    body = {"connector_id": str(connector_id)}

    missing_key = _post("/api/users/sync", seeded, body, None)
    expected_problem(missing_key, 400, "BAD_INPUT")

    first = _post("/api/users/sync", seeded, body, "sync-key-0001", trace="tr-sync-1")
    assert first.status_code == 202, first.text
    first_body = first.json()
    assert set(first_body) == {"job_id", "state", "trace"}
    assert first_body["state"] == "queued"
    assert first_body["trace"] == "tr-sync-1"

    with _tx(seeded) as conn:
        keys = {
            row[0]
            for row in conn.execute(
                text("SELECT identity_key FROM gov.person WHERE identity_key LIKE 'sync-scope-%'")
            ).all()
        }
        assert keys == {"sync-scope-001", "sync-scope-002"}
        grants = conn.execute(
            text(
                """
                SELECT count(*) FROM gov.role_grant g
                JOIN gov.person p ON p.tenant_id = g.tenant_id AND p.id = g.person_id
                WHERE p.identity_key LIKE 'sync-scope-%' AND g.role_code = 'directory_member'
                """
            )
        ).scalar_one()
        assert grants == 2

    # 同键同文：回放同一个任务号，不重复建账号。
    replay = _post("/api/users/sync", seeded, body, "sync-key-0001", trace="tr-sync-2")
    assert replay.status_code == 202
    assert replay.json()["job_id"] == first_body["job_id"]

    # 任务已成功完成，结果引用包含新建账号。
    job = call("GET", f"/api/jobs/{first_body['job_id']}", token=seeded.token("admin", org_codes=["HQ"]),
               org_id=seeded.orgs["HQ"])
    assert job.status_code == 200
    assert job.json()["state"] == "succeeded"
    assert len(job.json()["result_ids"]) == 2

    # 新键再次同步：目录成员已存在，不再新增账号。
    second = _post("/api/users/sync", seeded, body, "sync-key-0002")
    assert second.status_code == 202
    assert second.json()["job_id"] != first_body["job_id"]
    with _tx(seeded) as conn:
        count = conn.execute(
            text("SELECT count(*) FROM gov.person WHERE identity_key LIKE 'sync-scope-%'")
        ).scalar_one()
    assert count == 2

    # 跨组织连接器不可见
    other_org_connector = _create_connector(seeded, "TARGET", "other-scope")
    forbidden = _post(
        "/api/users/sync", seeded, {"connector_id": str(other_org_connector)}, "sync-key-0003"
    )
    expected_problem(forbidden, 404, "NOT_VISIBLE")


def test_transfer_user_revokes_old_and_grants_target(admin_org: Seeded) -> None:
    seeded = admin_org
    user_id = seeded.create_person("transferee")
    seeded.grant("transferee", "HQ", "buyer", ["suppliers.read", "orders.read"], ["quantity"])
    valid_from = datetime.now(UTC) + timedelta(seconds=2)
    body = {
        "id": str(user_id),
        "expected_version": 1,
        "org_id": str(seeded.orgs["TARGET"]),
        "valid_from": valid_from.isoformat(),
    }

    response = _post("/api/users/transfer", seeded, body, "transfer-key-0001", trace="tr-transfer")
    assert response.status_code == 200, response.text
    result = response.json()
    assert set(result) == {"id", "row_ver", "state", "trace"}
    assert result["id"] == str(user_id)
    assert result["row_ver"] == 2
    assert result["state"] == "active"

    moment = valid_from + timedelta(seconds=1)
    with _tx(seeded) as conn:
        old_scope = load_scope(conn, tenant_id=seeded.tenant_id, person_id=user_id,
                               org_id=seeded.orgs["HQ"], moment=moment)
        new_scope = load_scope(conn, tenant_id=seeded.tenant_id, person_id=user_id,
                               org_id=seeded.orgs["TARGET"], moment=moment)
        old_grants = conn.execute(
            text(
                """
                SELECT valid_from, valid_to FROM gov.role_grant
                WHERE person_id = :p AND org_id = :org
                """
            ),
            {"p": str(user_id), "org": str(seeded.orgs["HQ"])},
        ).all()
    assert old_scope.grants == []
    assert new_scope.allows("suppliers.read")
    assert new_scope.allows("orders.read")
    assert new_scope.allows_field("quantity")
    assert old_grants and all(row[1] is not None for row in old_grants)

    # 版本冲突 409
    stale = _post("/api/users/transfer", seeded, {**body, "expected_version": 1}, "transfer-key-0002")
    conflict = expected_problem(stale, 409, "CONFLICT")
    assert conflict.get("current_version") == 2

    # 目标组织不存在 422
    bad_target = _post(
        "/api/users/transfer",
        seeded,
        {**body, "expected_version": 2, "org_id": str(uuid.uuid4())},
        "transfer-key-0003",
    )
    expected_problem(bad_target, 422, "RULE_FAILED")

    # 无岗位授权用户 422
    seeded.create_person("nogrant")
    no_grant_id = seeded.people["nogrant"]
    no_grant = _post(
        "/api/users/transfer",
        seeded,
        {
            "id": str(no_grant_id),
            "expected_version": 1,
            "org_id": str(seeded.orgs["TARGET"]),
            "valid_from": valid_from.isoformat(),
        },
        "transfer-key-0004",
    )
    expected_problem(no_grant, 422, "RULE_FAILED")


def test_disable_user_invalidates_next_session_request(admin_org: Seeded) -> None:
    seeded = admin_org
    user_id = seeded.create_person("leaver")
    seeded.grant("leaver", "HQ", "buyer", ["workspace.read"], ["*"])
    user_token = seeded.token("leaver", org_codes=["HQ"])
    org = seeded.orgs["HQ"]

    assert call("GET", "/api/session", token=user_token, org_id=org).status_code == 200

    body = {"id": str(user_id), "expected_version": 1, "reason": "离职停用"}
    response = _post("/api/users/disable", seeded, body, "disable-key-0001", trace="tr-disable")
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["state"] == "disabled"
    assert result["row_ver"] == 2
    assert result["id"] == str(user_id)

    # 旧令牌下一次请求立即被拒绝，并留下拒绝审计。
    denied = call(
        "GET",
        "/api/session",
        token=user_token,
        org_id=org,
        headers={"X-Trace-Id": "tr-disabled-user-session"},
    )
    expected_problem(denied, 403, "DENIED")
    rows = seeded.audit_rows(trace="tr-disabled-user-session")
    assert any(r["decision"] == "deny" and "停用" in (r["reason"] or "") for r in rows)

    # 授权同时到期。
    with _tx(seeded) as conn:
        scope = load_scope(
            conn,
            tenant_id=seeded.tenant_id,
            person_id=user_id,
            org_id=org,
            moment=datetime.now(UTC) + timedelta(seconds=1),
        )
    assert scope.grants == []

    # 列表可筛选到已停用用户。
    listed = call("GET", "/api/users?state=disabled", token=seeded.token("admin", org_codes=["HQ"]), org_id=org)
    assert listed.status_code == 200
    assert {item["id"] for item in listed.json()["items"]} == {str(user_id)}

    # 版本冲突与重复禁用
    stale = _post(
        "/api/users/disable",
        seeded,
        {"id": str(user_id), "expected_version": 1, "reason": "旧版本"},
        "disable-key-0002",
    )
    expected_problem(stale, 409, "CONFLICT")
    repeat = _post(
        "/api/users/disable",
        seeded,
        {"id": str(user_id), "expected_version": 2, "reason": "重复禁用"},
        "disable-key-0003",
    )
    assert repeat.status_code == 200
    assert repeat.json()["state"] == "disabled"
    assert repeat.json()["row_ver"] == 2


def test_handover_preserves_original_owner_and_due_time(admin_org: Seeded) -> None:
    seeded = admin_org
    seeded.create_person("departing")
    seeded.create_person("receiver")
    seeded.grant("departing", "HQ", "buyer", ["workspace.read"], ["*"])
    departing = seeded.people["departing"]
    receiver = seeded.people["receiver"]
    due = datetime.now(UTC) + timedelta(days=2)
    _, task_open = _create_risk_task(seeded, departing, due_at=due, state="open")
    _, task_claimed = _create_risk_task(seeded, departing, due_at=due + timedelta(hours=1), state="claimed")
    _, task_closed = _create_risk_task(seeded, departing, due_at=due, state="closed")

    body = {
        "id": str(departing),
        "expected_version": 1,
        "owner_id": str(receiver),
        "reason": "离岗交接",
    }
    response = _post("/api/users/handover", seeded, body, "handover-key-0001", trace="tr-handover")
    assert response.status_code == 202, response.text
    accepted = response.json()
    assert accepted["state"] == "queued"
    assert accepted["trace"] == "tr-handover"

    with _tx(seeded) as conn:
        tasks = {
            row["id"]: row
            for row in conn.execute(
                text("SELECT id, owner_id, due_at, state FROM risk.task")
            ).mappings().all()
        }
        assert tasks[task_open]["owner_id"] == receiver
        assert tasks[task_claimed]["owner_id"] == receiver
        assert tasks[task_closed]["owner_id"] == departing
        assert tasks[task_open]["due_at"] == due
        assert tasks[task_claimed]["due_at"] == due + timedelta(hours=1)
        timeline = conn.execute(
            text(
                """
                SELECT task_id, actor_id, event_type, reason FROM risk.timeline
                WHERE tenant_id = :t ORDER BY created_at
                """
            ),
            {"t": str(seeded.tenant_id)},
        ).mappings().all()
    assert len(timeline) == 2
    assert {row["task_id"] for row in timeline} == {task_open, task_claimed}
    for row in timeline:
        assert row["event_type"] == "handover"
        assert str(departing) in row["reason"]
        assert "原处理时限" in row["reason"]

    job = call(
        "GET",
        f"/api/jobs/{accepted['job_id']}",
        token=seeded.token("admin", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
    )
    assert job.status_code == 200
    assert job.json()["state"] == "succeeded"
    assert set(job.json()["result_ids"]) == {str(task_open), str(task_claimed)}

    # 同键重试不重复写时间线
    replay = _post("/api/users/handover", seeded, body, "handover-key-0001")
    assert replay.status_code == 202
    assert replay.json()["job_id"] == accepted["job_id"]
    with _tx(seeded) as conn:
        timeline_count = conn.execute(
            text("SELECT count(*) FROM risk.timeline WHERE tenant_id = :t"),
            {"t": str(seeded.tenant_id)},
        ).scalar_one()
    assert timeline_count == 2

    # 版本已变化 409
    stale = _post("/api/users/handover", seeded, {**body, "expected_version": 1}, "handover-key-0002")
    expected_problem(stale, 409, "CONFLICT")

    # 交接给本人 422
    seeded.create_person("solo")
    solo = seeded.people["solo"]
    self_handover = _post(
        "/api/users/handover",
        seeded,
        {
            "id": str(solo),
            "expected_version": 1,
            "owner_id": str(solo),
            "reason": "交给自己",
        },
        "handover-key-0003",
    )
    expected_problem(self_handover, 422, "RULE_FAILED")
