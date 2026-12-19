"""P01 智能工作台 / 个人工作台测试。"""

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
def work_org(app_database: Engine, api_runtime: None) -> Seeded:
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_org("OTHER")
    seeded.create_person("alice")
    seeded.grant(
        "alice",
        "HQ",
        "member",
        ["workspace.read", "workspace.save-view", "notifications.read", "session.read"],
        ["*"],
    )
    seeded.create_person("bob")
    seeded.grant(
        "bob",
        "HQ",
        "member",
        ["workspace.read", "workspace.save-view", "session.read"],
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


def _create_task(
    seeded: Seeded,
    *,
    level: int,
    due_at: datetime,
    owner_id: uuid.UUID | None = None,
    state: str = "open",
    org_id: uuid.UUID | None = None,
) -> tuple[uuid.UUID, uuid.UUID]:
    risk_id = uuid.uuid4()
    task_id = uuid.uuid4()
    with _tx(seeded) as conn:
        conn.execute(
            text(
                """
                INSERT INTO risk.risk
                  (tenant_id, id, org_id, owner_id, fingerprint, level, detected_at, state)
                VALUES (:tenant, :id, :org, :owner, :fp, :level, :at, 'open')
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "id": str(risk_id),
                "org": str(org_id or seeded.orgs["HQ"]),
                "owner": str(owner_id) if owner_id else None,
                "fp": f"fp-{risk_id}",
                "level": level,
                "at": due_at - timedelta(hours=1),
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
                "owner": str(owner_id) if owner_id else None,
                "due": due_at,
                "state": state,
            },
        )
    return risk_id, task_id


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


def test_workspace_sorted_by_level_and_remaining_time_with_unread_count(work_org: Seeded) -> None:
    seeded = work_org
    now = datetime.now(UTC)
    alice = seeded.people["alice"]
    bob = seeded.people["bob"]
    risk_a, task_a = _create_task(seeded, level=2, due_at=now + timedelta(hours=1), owner_id=alice)
    _, task_b = _create_task(seeded, level=2, due_at=now + timedelta(minutes=30), owner_id=alice)
    risk_c, task_c = _create_task(seeded, level=3, due_at=now + timedelta(hours=2), owner_id=alice)
    _, task_unowned = _create_task(seeded, level=2, due_at=now + timedelta(minutes=20))
    # 其他组织任务与分配给其他人的任务不出现在个人工作台
    _, task_other_org = _create_task(
        seeded, level=5, due_at=now, owner_id=alice, org_id=seeded.orgs["OTHER"]
    )
    _, task_bob = _create_task(seeded, level=4, due_at=now, owner_id=bob)
    # 未读通知（本人 vs 他人、已读）
    with _tx(seeded) as conn:
        for recipient, task_id, read_at in (
            (alice, task_a, None),
            (alice, task_b, now),
            (bob, task_a, None),
        ):
            conn.execute(
                text(
                    """
                    INSERT INTO risk.notice
                      (tenant_id, task_id, recipient_id, channel, stage, dedup, read_at)
                    VALUES (:tenant, :task, :recipient, 'in_app', 'task_alert', :dedup, :read_at)
                    """
                ),
                {
                    "tenant": str(seeded.tenant_id),
                    "task": str(task_id),
                    "recipient": str(recipient),
                    "dedup": f"d-{uuid.uuid4()}",
                    "read_at": read_at,
                },
            )

    token = seeded.token("alice", org_codes=["HQ"])
    org = seeded.orgs["HQ"]
    response = call("GET", "/api/workspace?limit=10", token=token, org_id=org)
    assert response.status_code == 200, response.text
    body = response.json()
    assert {"items", "trace", "as_of", "stale", "redacted"} <= set(body)
    ids = [item["id"] for item in body["items"]]
    assert ids == [str(task_c), str(task_unowned), str(task_b), str(task_a)]
    assert str(task_other_org) not in ids
    assert str(task_bob) not in ids

    by_id = {item["id"]: item for item in body["items"]}
    assert by_id[str(task_a)]["unread_count"] == 1
    assert by_id[str(task_b)]["unread_count"] == 0
    assert by_id[str(task_c)]["unread_count"] == 0
    assert by_id[str(task_a)]["level"] == 2
    assert by_id[str(task_c)]["level"] == 3
    assert by_id[str(task_a)]["task_id"] == str(task_a)
    assert by_id[str(task_a)]["risk_id"] == str(risk_a)
    assert by_id[str(task_c)]["risk_id"] == str(risk_c)
    assert by_id[str(task_a)]["digest"].startswith("sha256:")

    # 阅读通知后未读数减少
    notice_id = None
    with _tx(seeded) as conn:
        notice_id = conn.execute(
            text(
                """
                SELECT id FROM risk.notice
                WHERE recipient_id = :r AND task_id = :t AND read_at IS NULL
                """
            ),
            {"r": str(alice), "t": str(task_a)},
        ).scalar_one()
        row_ver = conn.execute(
            text(
                "SELECT row_ver FROM risk.notice WHERE id = :id"
            ),
            {"id": str(notice_id)},
        ).scalar_one()
    read = _post(
        seeded,
        "/api/notifications/read",
        {"id": str(notice_id), "expected_version": int(row_ver)},
        "ws-read-notice-1",
    )
    assert read.status_code == 200, read.text
    after = call("GET", "/api/workspace", token=token, org_id=org)
    assert {i["id"]: i for i in after.json()["items"]}[str(task_a)]["unread_count"] == 0

    # 游标翻页保持排序且不重不漏
    p1 = call("GET", "/api/workspace?limit=2", token=token, org_id=org)
    assert [i["id"] for i in p1.json()["items"]] == [str(task_c), str(task_unowned)]
    cursor = p1.json()["next_cursor"]
    p2 = call("GET", f"/api/workspace?limit=2&cursor={cursor}", token=token, org_id=org)
    assert [i["id"] for i in p2.json()["items"]] == [str(task_b), str(task_a)]
    assert not p2.json().get("next_cursor")

    # 显式过滤：等级、截止区间、负责人、id、非法游标
    level3 = call("GET", "/api/workspace?level=3", token=token, org_id=org)
    assert [i["id"] for i in level3.json()["items"]] == [str(task_c)]
    due_before = call(
        "GET",
        "/api/workspace?to_at=" + (now + timedelta(minutes=45)).isoformat().replace("+", "%2B"),
        token=token,
        org_id=org,
    )
    assert [i["id"] for i in due_before.json()["items"]] == [str(task_unowned), str(task_b)]
    by_owner = call(
        "GET", f"/api/workspace?owner_id={alice}", token=token, org_id=org
    )
    assert {i["id"] for i in by_owner.json()["items"]} == {str(task_a), str(task_b), str(task_c)}
    by_id = call("GET", f"/api/workspace?id={task_c}", token=token, org_id=org)
    assert [i["id"] for i in by_id.json()["items"]] == [str(task_c)]
    bad_cursor = call("GET", "/api/workspace?cursor=bad", token=token, org_id=org)
    expected_problem(bad_cursor, 400, "BAD_INPUT")


def test_save_view_restores_after_login_and_rechecks_permission(work_org: Seeded) -> None:
    seeded = work_org
    now = datetime.now(UTC)
    alice = seeded.people["alice"]
    _, task_low = _create_task(seeded, level=2, due_at=now + timedelta(hours=2), owner_id=alice)
    _, task_high = _create_task(seeded, level=3, due_at=now + timedelta(hours=1), owner_id=alice)
    token = seeded.token("alice", org_codes=["HQ"])
    org = seeded.orgs["HQ"]

    body = {"name": "我的二级视图", "filters": {"level": 2, "state": "open"}}
    created = _post(seeded, "/api/workspace/save-view", body, "save-view-key-0001", trace="tr-save-view")
    assert created.status_code == 201, created.text
    result = created.json()
    assert set(result) == {"id", "row_ver", "state", "trace"}
    assert result["state"] == "saved"
    replay = _post(seeded, "/api/workspace/save-view", body, "save-view-key-0001")
    assert replay.status_code == 201
    assert replay.json()["id"] == result["id"]

    # 重新获取工作台（模拟重新登录后无筛选参数）→ 恢复本人收藏的筛选条件
    restored = call("GET", "/api/workspace", token=token, org_id=org)
    assert restored.status_code == 200, restored.text
    items = restored.json()["items"]
    assert [i["id"] for i in items] == [str(task_low)]
    assert items[0]["view_name"] == "我的二级视图"

    # 任务状态变化后恢复视图重新查询，不再返回已办结任务
    with _tx(seeded) as conn:
        conn.execute(
            text("UPDATE risk.task SET state = 'completed' WHERE id = :id"), {"id": str(task_low)}
        )
    restored_after = call("GET", "/api/workspace", token=token, org_id=org)
    assert restored_after.json()["items"] == []
    # 高等级任务仍在显式查询中可见
    high = call("GET", "/api/workspace?level=3", token=token, org_id=org)
    assert [i["id"] for i in high.json()["items"]] == [str(task_high)]

    # 同学生同名视图更新筛选
    updated_body = {"name": "我的二级视图", "filters": {"level": 3, "state": "open"}}
    updated = _post(seeded, "/api/workspace/save-view", updated_body, "save-view-key-0002")
    assert updated.status_code == 201
    assert updated.json()["id"] == result["id"]
    assert updated.json()["row_ver"] == 2
    restored2 = call("GET", "/api/workspace", token=token, org_id=org)
    assert [i["id"] for i in restored2.json()["items"]] == [str(task_high)]

    # 撤权后重新请求被拒绝并留痕（重查权限）
    with _tx(seeded) as conn:
        conn.execute(
            text(
                """
                UPDATE gov.role_grant SET valid_to = clock_timestamp() - interval '1 second'
                WHERE person_id = :p AND org_id = :o AND role_code = 'member'
                """
            ),
            {"p": str(alice), "o": str(org)},
        )
    denied = call(
        "GET",
        "/api/workspace",
        token=token,
        org_id=org,
        headers={"X-Trace-Id": "tr-workspace-revoked"},
    )
    expected_problem(denied, 403, "DENIED")
    assert any(
        r["decision"] == "deny" and r["operation"] == "workspace.read"
        for r in seeded.audit_rows(trace="tr-workspace-revoked")
    )

    # 无权限账号保存视图 403 留痕
    seeded.create_person("limited")
    seeded.grant("limited", "HQ", "limited", ["session.read"], ["*"])
    denied_save = _post(
        seeded,
        "/api/workspace/save-view",
        {"name": "无权限", "filters": {}},
        "save-view-key-0003",
        account="limited",
        trace="tr-save-view-denied",
    )
    expected_problem(denied_save, 403, "DENIED")
    assert any(
        r["decision"] == "deny" and r["operation"] == "workspace.save-view"
        for r in seeded.audit_rows(trace="tr-save-view-denied")
    )
