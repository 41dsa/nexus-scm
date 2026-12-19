"""P03 智能工作台 / 待办中心测试。"""

from __future__ import annotations

import hashlib
import threading
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine

from tests.test_identity_audit import Seeded, call, expected_problem


@pytest.fixture
def task_org(app_database: Engine, api_runtime: None) -> Seeded:
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_org("OTHER")
    seeded.create_person("admin")
    seeded.grant("admin", "HQ", "root", ["*.*"], ["*"])
    seeded.create_person("agent1")
    seeded.grant(
        "agent1",
        "HQ",
        "handler1",
        ["tasks.read", "tasks.claim", "tasks.transfer", "tasks.complete", "files.create",
         "files.complete", "files.download", "session.read"],
        ["*"],
    )
    seeded.create_person("agent2")
    seeded.grant(
        "agent2",
        "HQ",
        "handler2",
        ["tasks.read", "tasks.claim", "tasks.transfer", "tasks.complete", "session.read"],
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


def _create_risk_task(
    seeded: Seeded,
    *,
    owner_id: uuid.UUID | None = None,
    due_at: datetime | None = None,
    state: str = "open",
    org_id: uuid.UUID | None = None,
    risk_owner_id: uuid.UUID | None = None,
) -> tuple[uuid.UUID, uuid.UUID]:
    risk_id = uuid.uuid4()
    task_id = uuid.uuid4()
    due = due_at or datetime.now(UTC) + timedelta(days=1)
    with _tx(seeded) as conn:
        conn.execute(
            text(
                """
                INSERT INTO risk.risk
                  (tenant_id, id, org_id, owner_id, fingerprint, level, detected_at, state)
                VALUES (:tenant, :id, :org, :risk_owner, :fp, 2, :detected, 'open')
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "id": str(risk_id),
                "org": str(org_id or seeded.orgs["HQ"]),
                "risk_owner": str(risk_owner_id) if risk_owner_id else None,
                "fp": f"fp-{risk_id}",
                "detected": due - timedelta(hours=1),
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
                "due": due,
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
    account: str = "admin",
    trace: str | None = None,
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
        token=seeded.token(account, org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
        headers=headers,
        json_body=body,
    )


def _create_scanned_proof(seeded: Seeded) -> str:
    data = b"task-proof-content"
    checksum = hashlib.sha256(data).hexdigest()
    token = seeded.token("admin", org_codes=["HQ"])
    org = seeded.orgs["HQ"]
    created = call(
        "POST",
        "/api/files",
        token=token,
        org_id=org,
        headers={"Idempotency-Key": f"proof-create-{uuid.uuid4()}"},
        json_body={"name": "proof.txt", "media_type": "text/plain", "size": len(data), "checksum": checksum},
    )
    assert created.status_code == 201, created.text
    body = created.json()
    from tests.test_ingest_f06 import _raw_request

    assert _raw_request("PUT", body["upload_url"], content=data).status_code == 200
    completed = call(
        "POST",
        "/api/files/complete",
        token=token,
        org_id=org,
        headers={"Idempotency-Key": f"proof-complete-{uuid.uuid4()}"},
        json_body={"file_id": body["file_id"], "checksum": checksum},
    )
    assert completed.status_code == 202, completed.text
    return str(body["file_id"])


def test_list_tasks_filters_pagination_and_overdue_escalation(task_org: Seeded) -> None:
    seeded = task_org
    now = datetime.now(UTC)
    risk_id, overdue_task = _create_risk_task(
        seeded, due_at=now - timedelta(hours=2), risk_owner_id=seeded.people["admin"]
    )
    _, upcoming_task = _create_risk_task(seeded, due_at=now + timedelta(hours=2))
    token = seeded.token("agent1", org_codes=["HQ"])
    org = seeded.orgs["HQ"]

    listed = call("GET", "/api/tasks?limit=1", token=token, org_id=org)
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert {"items", "trace", "as_of", "stale", "redacted"} <= set(body)
    assert len(body["items"]) == 1
    assert body["items"][0]["id"] == str(overdue_task)
    assert body.get("next_cursor")

    # 逾期任务生成一次升级记录与主管通知
    with _tx(seeded) as conn:
        timeline = conn.execute(
            text(
                "SELECT event_type, reason, actor_id FROM risk.timeline WHERE task_id = :id"
            ),
            {"id": str(overdue_task)},
        ).mappings().all()
        notices = conn.execute(
            text(
                "SELECT recipient_id, channel, stage, dedup FROM risk.notice WHERE task_id = :id"
            ),
            {"id": str(overdue_task)},
        ).mappings().all()
    assert len(timeline) == 1
    assert timeline[0]["event_type"] == "overdue_escalation"
    assert timeline[0]["actor_id"] == seeded.people["agent1"]
    assert len(notices) == 1
    assert notices[0]["recipient_id"] == seeded.people["admin"]
    assert notices[0]["stage"] == "overdue_escalation"

    # 再次查询不重复升级
    second = call("GET", "/api/tasks", token=token, org_id=org)
    assert second.status_code == 200
    with _tx(seeded) as conn:
        count = conn.execute(
            text("SELECT count(*) FROM risk.timeline WHERE task_id = :id"), {"id": str(overdue_task)}
        ).scalar_one()
        notice_count = conn.execute(
            text("SELECT count(*) FROM risk.notice WHERE task_id = :id"), {"id": str(overdue_task)}
        ).scalar_one()
    assert count == 1
    assert notice_count == 1

    # 游标翻页不重不漏
    page2 = call("GET", f"/api/tasks?limit=1&cursor={body['next_cursor']}", token=token, org_id=org)
    assert page2.status_code == 200
    assert page2.json()["items"][0]["id"] == str(upcoming_task)
    assert page2.json().get("next_cursor") is None

    from urllib.parse import quote

    filtered = call(
        "GET", "/api/tasks?due_before=" + quote(now.isoformat()), token=token, org_id=org
    )
    assert [item["id"] for item in filtered.json()["items"]] == [str(overdue_task)]
    by_state = call("GET", "/api/tasks?state=open", token=token, org_id=org)
    assert len(by_state.json()["items"]) == 2

    # 逾期升级后仍保留原截止时间与 owner_id 为空
    item = body["items"][0]
    assert item["due_at"] == (now - timedelta(hours=2)).isoformat() or item["due_at"].startswith(
        (now - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M")
    )
    # 跨组织任务不可见
    _, other_task = _create_risk_task(seeded, org_id=seeded.orgs["OTHER"])
    other = call("GET", f"/api/tasks?id={other_task}", token=token, org_id=org)
    assert other.json()["items"] == []

    # 无权限 403 留痕
    seeded.create_person("limited")
    seeded.grant("limited", "HQ", "limited", ["session.read"], ["*"])
    denied = call(
        "GET",
        "/api/tasks",
        token=seeded.token("limited", org_codes=["HQ"]),
        org_id=org,
        headers={"X-Trace-Id": "tr-tasks-denied"},
    )
    expected_problem(denied, 403, "DENIED")
    assert any(
        r["decision"] == "deny" and r["operation"] == "tasks.read"
        for r in seeded.audit_rows(trace="tr-tasks-denied")
    )
    del risk_id, upcoming_task, other_task


def test_claim_once_and_version_conflict(task_org: Seeded) -> None:
    seeded = task_org
    _, task_id = _create_risk_task(seeded)
    assert _post(seeded, "/api/tasks/claim", {"id": str(task_id), "expected_version": 1}, "claim-key-0001",
                 account="agent1", trace="tr-claim").status_code == 200
    first = _post(seeded, "/api/tasks/claim", {"id": str(task_id), "expected_version": 1}, "claim-key-0002",
                  account="agent2")
    conflict = expected_problem(first, 409, "CONFLICT")
    assert conflict.get("current_version") == 2
    with _tx(seeded) as conn:
        row = conn.execute(
            text("SELECT owner_id, claimed_at, state, row_ver FROM risk.task WHERE id = :id"),
            {"id": str(task_id)},
        ).mappings().one()
        timeline = conn.execute(
            text("SELECT event_type, actor_id FROM risk.timeline WHERE task_id = :id"),
            {"id": str(task_id)},
        ).all()
    assert row["owner_id"] == seeded.people["agent1"]
    assert row["claimed_at"] is not None
    assert row["state"] == "claimed"
    assert row["row_ver"] == 2
    assert len(timeline) == 1
    assert timeline[0][0] == "claim"
    assert timeline[0][1] == seeded.people["agent1"]

    # 同键重放返回原结果，不重复写时间线
    replay = _post(seeded, "/api/tasks/claim", {"id": str(task_id), "expected_version": 1}, "claim-key-0001",
                   account="agent1")
    assert replay.status_code == 200
    assert replay.json()["row_ver"] == 2
    with _tx(seeded) as conn:
        timeline_count = conn.execute(
            text("SELECT count(*) FROM risk.timeline WHERE task_id = :id"), {"id": str(task_id)}
        ).scalar_one()
    assert timeline_count == 1

    # 已办结任务不可认领
    _, completed_task = _create_risk_task(seeded, state="completed")
    expected_problem(
        _post(seeded, "/api/tasks/claim", {"id": str(completed_task), "expected_version": 1},
              "claim-key-0003", account="agent1"),
        409,
        "CONFLICT",
    )
    # 不存在/跨组织 404
    expected_problem(
        _post(seeded, "/api/tasks/claim", {"id": str(uuid.uuid4()), "expected_version": 1},
              "claim-key-0004", account="agent1"),
        404,
        "NOT_VISIBLE",
    )


def test_concurrent_claim_only_one_succeeds(task_org: Seeded) -> None:
    seeded = task_org
    _, task_id = _create_risk_task(seeded)
    barrier = threading.Barrier(2)
    results: list[int] = []
    lock = threading.Lock()

    def worker(account: str) -> None:
        barrier.wait(timeout=10)
        response = _post(
            seeded,
            "/api/tasks/claim",
            {"id": str(task_id), "expected_version": 1},
            f"claim-race-{account}",
            account=account,
        )
        with lock:
            results.append(response.status_code)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(worker, account) for account in ("agent1", "agent2")]
        for future in futures:
            future.result(timeout=30)

    assert sorted(results) == [200, 409]
    with _tx(seeded) as conn:
        timeline_count = conn.execute(
            text("SELECT count(*) FROM risk.timeline WHERE task_id = :id AND event_type='claim'"),
            {"id": str(task_id)},
        ).scalar_one()
        owner = conn.execute(
            text("SELECT owner_id FROM risk.task WHERE id = :id"), {"id": str(task_id)}
        ).scalar_one()
    assert timeline_count == 1
    assert owner in (seeded.people["agent1"], seeded.people["agent2"])


def test_transfer_keeps_due_time_and_records_history(task_org: Seeded) -> None:
    seeded = task_org
    due = datetime.now(UTC) + timedelta(days=3)
    _, task_id = _create_risk_task(seeded, due_at=due)
    assert _post(seeded, "/api/tasks/claim", {"id": str(task_id), "expected_version": 1},
                 "t-claim-0001", account="agent1").status_code == 200
    body = {
        "id": str(task_id),
        "expected_version": 2,
        "owner_id": str(seeded.people["agent2"]),
        "reason": "休假交接",
    }
    transferred = _post(seeded, "/api/tasks/transfer", body, "transfer-key-0001", account="agent1",
                        trace="tr-transfer")
    assert transferred.status_code == 200, transferred.text
    result = transferred.json()
    assert result["state"] == "claimed"
    assert result["row_ver"] == 3
    with _tx(seeded) as conn:
        row = conn.execute(
            text("SELECT owner_id, due_at FROM risk.task WHERE id = :id"), {"id": str(task_id)}
        ).mappings().one()
        timeline = conn.execute(
            text(
                "SELECT event_type, reason FROM risk.timeline WHERE task_id = :id "
                "ORDER BY created_at"
            ),
            {"id": str(task_id)},
        ).mappings().all()
    assert row["owner_id"] == seeded.people["agent2"]
    assert row["due_at"] == due
    transfer_event = [r for r in timeline if r["event_type"] == "transfer"]
    assert len(transfer_event) == 1
    assert "原责任人" in transfer_event[0]["reason"]
    assert "截止时间不变" in transfer_event[0]["reason"]

    # 同键重放不重复写时间线
    replay = _post(seeded, "/api/tasks/transfer", body, "transfer-key-0001", account="agent1")
    assert replay.status_code == 200
    assert replay.json()["row_ver"] == 3
    with _tx(seeded) as conn:
        count = conn.execute(
            text("SELECT count(*) FROM risk.timeline WHERE task_id = :id AND event_type='transfer'"),
            {"id": str(task_id)},
        ).scalar_one()
    assert count == 1

    # 版本冲突
    stale = _post(seeded, "/api/tasks/transfer", {**body, "expected_version": 2}, "transfer-key-0002",
                  account="agent1")
    conflict = expected_problem(stale, 409, "CONFLICT")
    assert conflict.get("current_version") == 3

    # 未认领任务不可转派
    _, open_task = _create_risk_task(seeded)
    unclaimed = _post(
        seeded,
        "/api/tasks/transfer",
        {"id": str(open_task), "expected_version": 1, "owner_id": str(seeded.people["agent2"]),
         "reason": "无主任务转派"},
        "transfer-key-0003",
        account="agent1",
    )
    expected_problem(unclaimed, 422, "RULE_FAILED")
    # 接收人不存在/停用
    disabled_id = seeded.create_person("disabled", state="disabled")
    bad_target = _post(
        seeded,
        "/api/tasks/transfer",
        {**body, "expected_version": 3, "owner_id": str(disabled_id)},
        "transfer-key-0004",
        account="agent1",
    )
    expected_problem(bad_target, 422, "RULE_FAILED")


def test_complete_requires_scanned_proof_and_rechecks_parent(task_org: Seeded) -> None:
    seeded = task_org
    risk_id, task_one = _create_risk_task(seeded)
    _, task_two = _create_risk_task(seeded)
    # 让 task_two 属于同一父事件
    with _tx(seeded) as conn:
        risk_two = conn.execute(
            text("SELECT risk_id FROM risk.task WHERE id = :id"), {"id": str(task_two)}
        ).scalar_one()
        conn.execute(
            text("UPDATE risk.task SET risk_id = :risk WHERE id = :id"),
            {"risk": str(risk_id), "id": str(task_two)},
        )
        del risk_two
    for task, version in ((task_one, 1), (task_two, 2)):
        assert _post(seeded, "/api/tasks/claim", {"id": str(task), "expected_version": version},
                     f"claim-complete-{task}", account="agent1").status_code == 200

    # 未上传完成的文件作为凭证 → 保留处理中并标出缺项
    token = seeded.token("admin", org_codes=["HQ"])
    org = seeded.orgs["HQ"]
    raw_file = call(
        "POST",
        "/api/files",
        token=token,
        org_id=org,
        headers={"Idempotency-Key": "bad-proof-file-1"},
        json_body={"name": "x.txt", "media_type": "text/plain", "size": 3, "checksum": "abc"},
    ).json()
    blocked = _post(
        seeded,
        "/api/tasks/complete",
        {"id": str(task_one), "expected_version": 2, "conclusion": "处理完成", "proof_id": raw_file["file_id"]},
        "complete-key-0001",
        account="agent1",
        trace="tr-complete-blocked",
    )
    assert blocked.status_code == 200, blocked.text
    assert blocked.json()["state"] == "processing"
    with _tx(seeded) as conn:
        task_row = conn.execute(
            text("SELECT state, reason, proof, row_ver FROM risk.task WHERE id = :id"),
            {"id": str(task_one)},
        ).mappings().one()
        timeline = conn.execute(
            text(
                "SELECT event_type, reason FROM risk.timeline WHERE task_id = :id ORDER BY created_at"
            ),
            {"id": str(task_one)},
        ).mappings().all()
        notice = conn.execute(
            text("SELECT count(*) FROM risk.notice WHERE task_id = :id"), {"id": str(task_one)}
        ).scalar_one()
    assert task_row["state"] == "processing"
    assert task_row["proof"] is None
    assert "待补充有效办结凭证" in task_row["reason"]
    assert timeline[-1]["event_type"] == "complete_blocked"
    del notice

    # 同键重放不重复写时间线
    replay = _post(
        seeded,
        "/api/tasks/complete",
        {"id": str(task_one), "expected_version": 2, "conclusion": "处理完成", "proof_id": raw_file["file_id"]},
        "complete-key-0001",
        account="agent1",
    )
    assert replay.status_code == 200
    assert replay.json()["state"] == "processing"
    with _tx(seeded) as conn:
        blocked_count = conn.execute(
            text("SELECT count(*) FROM risk.timeline WHERE task_id = :id AND event_type='complete_blocked'"),
            {"id": str(task_one)},
        ).scalar_one()
    assert blocked_count == 1

    # 提交完整办结记录（已扫描凭证）→ 记录结果并重新检查父事件
    proof_id = _create_scanned_proof(seeded)
    completed = _post(
        seeded,
        "/api/tasks/complete",
        {"id": str(task_one), "expected_version": 3, "conclusion": "已核验并关闭", "proof_id": proof_id},
        "complete-key-0002",
        account="agent1",
        trace="tr-complete-ok",
    )
    assert completed.status_code == 200, completed.text
    assert completed.json()["state"] == "completed"
    with _tx(seeded) as conn:
        task_row = conn.execute(
            text("SELECT state, reason, proof FROM risk.task WHERE id = :id"),
            {"id": str(task_one)},
        ).mappings().one()
        timeline = conn.execute(
            text(
                "SELECT event_type, reason FROM risk.timeline WHERE task_id = :id ORDER BY created_at"
            ),
            {"id": str(task_one)},
        ).mappings().all()
    assert task_row["state"] == "completed"
    assert task_row["proof"] == proof_id
    assert task_row["reason"] == "已核验并关闭"
    assert timeline[-1]["event_type"] == "complete"
    assert "父事件剩余未办结任务 1 项" in timeline[-1]["reason"]

    # 办结第二个任务后剩余 0 项
    second = _post(
        seeded,
        "/api/tasks/complete",
        {"id": str(task_two), "expected_version": 3, "conclusion": "全部核验", "proof_id": proof_id},
        "complete-key-0003",
        account="agent1",
    )
    assert second.status_code == 200
    assert second.json()["state"] == "completed"
    with _tx(seeded) as conn:
        second_timeline = conn.execute(
            text(
                "SELECT reason FROM risk.timeline WHERE task_id = :id AND event_type='complete'"
            ),
            {"id": str(task_two)},
        ).scalar_one()
    assert "父事件剩余未办结任务 0 项" in second_timeline
    del risk_id

    # 已办结再办结 409；版本冲突 409
    expected_problem(
        _post(
            seeded,
            "/api/tasks/complete",
            {"id": str(task_one), "expected_version": 4, "conclusion": "重复", "proof_id": proof_id},
            "complete-key-0004",
            account="agent1",
        ),
        409,
        "CONFLICT",
    )
