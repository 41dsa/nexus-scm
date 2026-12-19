"""P04 智能工作台 / 消息中心测试。"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from app.modules.gov.notifications import (
    subscription_allows_delivery,
    upsert_notice,
)
from sqlalchemy import text
from sqlalchemy.engine import Engine

from tests.test_identity_audit import Seeded, call, expected_problem


@pytest.fixture
def notify_org(app_database: Engine, api_runtime: None) -> Seeded:
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_person("alice")
    seeded.grant(
        "alice",
        "HQ",
        "reader",
        [
            "notifications.read",
            "notifications.subscribe",
            "notifications.retry",
            "jobs.read",
            "session.read",
        ],
        ["*"],
    )
    seeded.create_person("bob")
    seeded.grant(
        "bob",
        "HQ",
        "reader",
        [
            "notifications.read",
            "notifications.subscribe",
            "notifications.retry",
            "jobs.read",
            "session.read",
        ],
        ["*"],
    )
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
    account: str = "alice",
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
        token=seeded.token(account, org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
        headers=headers,
        json_body=body,
    )


def _insert_notice(
    seeded: Seeded,
    *,
    recipient_key: str = "alice",
    channel: str = "in_app",
    stage: str = "risk_assigned",
    dedup: str | None = None,
    receipt: str | None = None,
    task_id: uuid.UUID | None = None,
) -> uuid.UUID:
    notice_id = uuid.uuid4()
    with _tx(seeded) as conn:
        conn.execute(
            text(
                """
                INSERT INTO risk.notice
                  (tenant_id, id, task_id, recipient_id, channel, stage, dedup, receipt)
                VALUES (:tenant, :id, :task, :recipient, :channel, :stage, :dedup, :receipt)
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "id": str(notice_id),
                "task": str(task_id) if task_id else None,
                "recipient": str(seeded.people[recipient_key]),
                "channel": channel,
                "stage": stage,
                "dedup": dedup or f"dedup-{notice_id}",
                "receipt": receipt,
            },
        )
    return notice_id


def test_subscribe_controls_delivery_by_channel_and_level(notify_org: Seeded) -> None:
    seeded = notify_org
    body = {"channel": "enterprise", "level": 3, "enabled": True}
    created = _post(seeded, "/api/notifications/subscribe", body, "sub-key-0001")
    assert created.status_code == 201, created.text
    result = created.json()
    assert set(result) == {"id", "row_ver", "state", "trace"}
    assert result["state"] == "enabled"
    assert result["row_ver"] == 1

    replay = _post(seeded, "/api/notifications/subscribe", body, "sub-key-0001")
    assert replay.status_code == 201
    assert replay.json()["id"] == result["id"]

    with _tx(seeded) as conn:
        allowed_l3 = subscription_allows_delivery(
            conn,
            tenant_id=seeded.tenant_id,
            person_id=seeded.people["alice"],
            org_id=seeded.orgs["HQ"],
            channel="enterprise",
            level=3,
        )
        allowed_l4 = subscription_allows_delivery(
            conn,
            tenant_id=seeded.tenant_id,
            person_id=seeded.people["alice"],
            org_id=seeded.orgs["HQ"],
            channel="enterprise",
            level=4,
        )
        allowed_other_channel = subscription_allows_delivery(
            conn,
            tenant_id=seeded.tenant_id,
            person_id=seeded.people["alice"],
            org_id=seeded.orgs["HQ"],
            channel="email",
            level=1,
        )
    assert allowed_l3 is True
    assert allowed_l4 is False
    assert allowed_other_channel is False

    # 退订后不再投递
    disabled = _post(
        seeded,
        "/api/notifications/subscribe",
        {**body, "enabled": False},
        "sub-key-0002",
    )
    assert disabled.status_code == 201
    assert disabled.json()["state"] == "disabled"
    assert disabled.json()["id"] == result["id"]
    assert disabled.json()["row_ver"] == 2
    with _tx(seeded) as conn:
        assert not subscription_allows_delivery(
            conn,
            tenant_id=seeded.tenant_id,
            person_id=seeded.people["alice"],
            org_id=seeded.orgs["HQ"],
            channel="enterprise",
            level=1,
        )
    assert any(
        r["operation"] == "notifications.subscribe" for r in seeded.audit_rows()
    )

    seeded.create_person("limited")
    seeded.grant("limited", "HQ", "limited", ["session.read"], ["*"])
    denied = _post(
        seeded,
        "/api/notifications/subscribe",
        body,
        "sub-key-0003",
        account="limited",
        trace="tr-sub-denied",
    )
    expected_problem(denied, 403, "DENIED")
    assert any(
        r["decision"] == "deny" and r["operation"] == "notifications.subscribe"
        for r in seeded.audit_rows(trace="tr-sub-denied")
    )


def test_list_notifications_only_own_and_redacts_task_when_unauthorized(notify_org: Seeded) -> None:
    seeded = notify_org
    # 创建风险与任务作为原单引用
    risk_id = uuid.uuid4()
    task_id = uuid.uuid4()
    with _tx(seeded) as conn:
        conn.execute(
            text(
                """
                INSERT INTO risk.risk
                  (tenant_id, id, org_id, fingerprint, level, detected_at, state)
                VALUES (:tenant, :id, :org, :fp, 3, :at, 'open')
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "id": str(risk_id),
                "org": str(seeded.orgs["HQ"]),
                "fp": f"fp-{risk_id}",
                "at": datetime.now(UTC),
            },
        )
        conn.execute(
            text(
                """
                INSERT INTO risk.task
                  (tenant_id, id, risk_id, owner_id, due_at, state)
                VALUES (:tenant, :id, :risk, :owner, :due, 'open')
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "id": str(task_id),
                "risk": str(risk_id),
                "owner": str(seeded.people["alice"]),
                "due": datetime.now(UTC) + timedelta(days=1),
            },
        )
    notice_alice = _insert_notice(
        seeded, channel="in_app", stage="risk_assigned", task_id=task_id
    )
    failed_external = _insert_notice(
        seeded,
        channel="enterprise",
        stage="escalation",
        receipt=json.dumps({"status": "timeout", "count": 1}),
        dedup="ext-1",
    )
    notice_bob = _insert_notice(seeded, recipient_key="bob", stage="bob_stage")

    # alice 未授予 tasks.read：task_id 被脱敏，redacted=["task_id"]，摘要不含原单
    listed = call(
        "GET",
        "/api/notifications?limit=10",
        token=seeded.token("alice", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
    )
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert {"items", "trace", "as_of", "stale", "redacted"} <= set(body)
    assert body["redacted"] == ["task_id"]
    items = {item["id"]: item for item in body["items"]}
    assert str(notice_alice) in items
    assert str(failed_external) in items
    assert str(notice_bob) not in items
    assert "task_id" not in items[str(notice_alice)]
    assert items[str(notice_alice)]["delivery_state"] == "pending"
    assert items[str(failed_external)]["delivery_state"] == "failed"
    assert items[str(failed_external)]["count"] == 1
    assert items[str(notice_alice)]["digest"].startswith("sha256:")

    # 授予 tasks.read 后可看到原单引用；channel 与 unread 筛选生效
    seeded.grant("alice", "HQ", "task_reader", ["tasks.read"], ["*"])
    after = call(
        "GET",
        "/api/notifications?channel=in_app&unread=true",
        token=seeded.token("alice", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
    )
    assert after.status_code == 200
    after_body = after.json()
    assert after_body["redacted"] == []
    assert len(after_body["items"]) == 1
    assert after_body["items"][0]["task_id"] == str(task_id)

    # 游标翻页
    p1 = call(
        "GET",
        "/api/notifications?limit=1",
        token=seeded.token("alice", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
    )
    assert len(p1.json()["items"]) == 1
    cursor = p1.json().get("next_cursor")
    assert cursor
    p2 = call(
        "GET",
        f"/api/notifications?limit=1&cursor={cursor}",
        token=seeded.token("alice", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
    )
    assert len(p2.json()["items"]) == 1
    assert p2.json()["items"][0]["id"] != p1.json()["items"][0]["id"]


def test_duplicate_notice_keeps_one_row_and_increments_count(notify_org: Seeded) -> None:
    seeded = notify_org
    with _tx(seeded) as conn:
        first_id, first_ver = upsert_notice(
            conn,
            tenant_id=seeded.tenant_id,
            recipient_id=seeded.people["alice"],
            channel="enterprise",
            stage="risk_escalated",
            dedup="risk:1:stage",
            receipt=json.dumps({"status": "timeout"}),
        )
        second_id, second_ver = upsert_notice(
            conn,
            tenant_id=seeded.tenant_id,
            recipient_id=seeded.people["alice"],
            channel="enterprise",
            stage="risk_escalated",
            dedup="risk:1:stage",
            receipt=json.dumps({"status": "timeout"}),
        )
        rows = conn.execute(
            text(
                "SELECT row_ver, receipt FROM risk.notice WHERE id = :id"
            ),
            {"id": str(first_id)},
        ).mappings().all()
        total = conn.execute(
            text(
                "SELECT count(*) FROM risk.notice WHERE recipient_id = :r AND dedup = 'risk:1:stage'"
            ),
            {"r": str(seeded.people["alice"])},
        ).scalar_one()
    assert first_id == second_id
    assert len(rows) == 1
    assert total == 1
    assert second_ver > first_ver
    assert json.loads(rows[0]["receipt"])["count"] == 2

    listed = call(
        "GET",
        "/api/notifications?channel=enterprise",
        token=seeded.token("alice", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
    )
    item = listed.json()["items"][0]
    assert item["count"] == 2
    assert item["delivery_state"] == "failed"


def test_read_only_decrements_own_unread(notify_org: Seeded) -> None:
    seeded = notify_org
    notice_id = _insert_notice(seeded, stage="stage_a")
    other_notice = _insert_notice(seeded, recipient_key="bob", stage="stage_b")
    alice_token = seeded.token("alice", org_codes=["HQ"])
    org = seeded.orgs["HQ"]

    before = call("GET", "/api/notifications?unread=true", token=alice_token, org_id=org)
    assert len(before.json()["items"]) == 1

    # 不能读他人通知
    other = _post(
        seeded,
        "/api/notifications/read",
        {"id": str(other_notice), "expected_version": 1},
        "read-key-0001",
    )
    expected_problem(other, 404, "NOT_VISIBLE")

    read = _post(
        seeded,
        "/api/notifications/read",
        {"id": str(notice_id), "expected_version": 1},
        "read-key-0002",
        trace="tr-read",
    )
    assert read.status_code == 200, read.text
    assert read.json()["state"] == "read"
    assert read.json()["row_ver"] == 2
    after = call("GET", "/api/notifications?unread=true", token=alice_token, org_id=org)
    assert after.json()["items"] == []

    with _tx(seeded) as conn:
        read_at = conn.execute(
            text("SELECT read_at FROM risk.notice WHERE id = :id"), {"id": str(notice_id)}
        ).scalar_one()
        bob_read = conn.execute(
            text("SELECT read_at FROM risk.notice WHERE id = :id"), {"id": str(other_notice)}
        ).scalar_one()
    assert read_at is not None
    assert bob_read is None

    # 重复已读保持幂等；版本冲突
    again = _post(
        seeded,
        "/api/notifications/read",
        {"id": str(notice_id), "expected_version": 2},
        "read-key-0003",
    )
    assert again.status_code == 200
    assert again.json()["row_ver"] == 2
    stale = _post(
        seeded,
        "/api/notifications/read",
        {"id": str(notice_id), "expected_version": 1},
        "read-key-0004",
    )
    conflict = expected_problem(stale, 409, "CONFLICT")
    assert conflict.get("current_version") == 2


def test_retry_failed_external_notification_does_not_change_task_state(notify_org: Seeded) -> None:
    seeded = notify_org
    risk_id = uuid.uuid4()
    task_id = uuid.uuid4()
    with _tx(seeded) as conn:
        conn.execute(
            text(
                """
                INSERT INTO risk.risk
                  (tenant_id, id, org_id, fingerprint, level, detected_at, state)
                VALUES (:tenant, :id, :org, :fp, 3, :at, 'open')
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "id": str(risk_id),
                "org": str(seeded.orgs["HQ"]),
                "fp": f"fp-{risk_id}",
                "at": datetime.now(UTC),
            },
        )
        conn.execute(
            text(
                """
                INSERT INTO risk.task
                  (tenant_id, id, risk_id, owner_id, due_at, state)
                VALUES (:tenant, :id, :risk, :owner, :due, 'open')
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "id": str(task_id),
                "risk": str(risk_id),
                "owner": str(seeded.people["alice"]),
                "due": datetime.now(UTC) + timedelta(days=1),
            },
        )
    failed_id = _insert_notice(
        seeded,
        channel="enterprise",
        stage="task_escalated",
        task_id=task_id,
        receipt=json.dumps({"status": "timeout", "count": 1}),
    )
    in_app_id = _insert_notice(seeded, channel="in_app", stage="in_app_stage")
    pending_id = _insert_notice(seeded, channel="email", stage="pending_stage", receipt=None)
    body = {"id": str(failed_id), "expected_version": 1, "reason": "消息网关超时重试"}

    missing_key = call(
        "POST",
        "/api/notifications/retry",
        token=seeded.token("alice", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
        json_body=body,
    )
    expected_problem(missing_key, 400, "BAD_INPUT")

    retried = _post(
        seeded,
        "/api/notifications/retry",
        body,
        "retry-key-0001",
        trace="tr-notice-retry",
    )
    assert retried.status_code == 202, retried.text
    accepted = retried.json()
    assert set(accepted) == {"job_id", "state", "trace"}
    assert accepted["state"] == "queued"

    replay = _post(seeded, "/api/notifications/retry", body, "retry-key-0001")
    assert replay.status_code == 202
    assert replay.json()["job_id"] == accepted["job_id"]

    job = call(
        "GET",
        f"/api/jobs/{accepted['job_id']}",
        token=seeded.token("alice", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
    )
    assert job.json()["state"] == "succeeded"

    with _tx(seeded) as conn:
        notice = conn.execute(
            text("SELECT receipt, read_at, row_ver FROM risk.notice WHERE id = :id"),
            {"id": str(failed_id)},
        ).mappings().one()
        task_state = conn.execute(
            text("SELECT state, row_ver FROM risk.task WHERE id = :id"), {"id": str(task_id)}
        ).one()
        risk_state = conn.execute(
            text("SELECT state FROM risk.risk WHERE id = :id"), {"id": str(risk_id)}
        ).scalar_one()
    receipt = json.loads(notice["receipt"])
    assert receipt["status"] == "success"
    assert receipt["retried"] is True
    assert notice["read_at"] is None
    assert task_state[0] == "open"
    assert task_state[1] == 1
    assert risk_state == "open"

    listed = call(
        "GET",
        "/api/notifications?channel=enterprise",
        token=seeded.token("alice", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
    )
    assert listed.json()["items"][0]["delivery_state"] == "delivered"
    assert any(
        r["operation"] == "notifications.retry" and r["reason"] == "消息网关超时重试"
        for r in seeded.audit_rows(trace="tr-notice-retry")
    )

    # 站内通知无需重试；未失败的通知不可重试；版本冲突
    in_app = _post(
        seeded,
        "/api/notifications/retry",
        {"id": str(in_app_id), "expected_version": 1, "reason": "尝试重试站内"},
        "retry-key-0002",
    )
    expected_problem(in_app, 422, "RULE_FAILED")
    pending = _post(
        seeded,
        "/api/notifications/retry",
        {"id": str(pending_id), "expected_version": 1, "reason": "尝试重试未失败"},
        "retry-key-0003",
    )
    expected_problem(pending, 409, "CONFLICT")
    already = _post(
        seeded,
        "/api/notifications/retry",
        {"id": str(failed_id), "expected_version": 2, "reason": "已成功再重试"},
        "retry-key-0004",
    )
    expected_problem(already, 409, "CONFLICT")
    stale = _post(
        seeded,
        "/api/notifications/retry",
        {"id": str(failed_id), "expected_version": 1, "reason": "旧版本"},
        "retry-key-0005",
    )
    expected_problem(stale, 409, "CONFLICT")

    # 不能重试他人通知
    bob_retry = _post(
        seeded,
        "/api/notifications/retry",
        {"id": str(failed_id), "expected_version": 1, "reason": "越权重试"},
        "retry-key-0006",
        account="bob",
    )
    expected_problem(bob_retry, 404, "NOT_VISIBLE")
