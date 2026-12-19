"""F04 写入幂等、outbox/inbox 与后台任务租约测试。"""

from __future__ import annotations

import threading
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from app.core.errors import DomainError
from app.core.idempotency import execute_idempotent, get_request_record, payload_digest
from app.core.jobs import (
    CANCELLED,
    FAILED,
    PARTIAL,
    QUEUED,
    RUNNING,
    SUCCEEDED,
    JobResult,
    cancel_job,
    claim_next_job,
    create_job,
    decode_result,
    encode_result,
    finish_job,
    get_job,
    job_progress,
    renew_lease,
)
from app.core.messaging import (
    claim_outbox,
    consume_inbox,
    enqueue_outbox,
    mark_outbox_sent,
)
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError

from tests.test_identity_audit import Seeded, call, expected_problem

# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


@pytest.fixture
def repo(app_database: Engine, api_runtime: None) -> Seeded:
    """一个带组织、操作人和完整任务权限的租户。"""
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_person("operator", state="active")
    seeded.grant("operator", "HQ", "ops_admin", ["*.*"], ["*"])
    return seeded


def _with_tenant(engine: Engine, tenant_id: uuid.UUID):
    from contextlib import contextmanager

    @contextmanager
    def scope() -> Iterator:
        with engine.begin() as conn:
            conn.execute(
                text("SELECT set_config('app.tenant_id', :tenant, true)"),
                {"tenant": str(tenant_id)},
            )
            yield conn

    return scope()


def _create_job(repo: Seeded, key: str, kind: str = "export") -> uuid.UUID:
    with _with_tenant(repo.engine, repo.tenant_id) as conn:
        job_id, _ = create_job(
            conn,
            tenant_id=repo.tenant_id,
            org_id=repo.orgs["HQ"],
            actor_id=repo.people["operator"],
            job_key=key,
            kind=kind,
        )
        return job_id


def _run_job_sql(repo: Seeded, job_id: uuid.UUID, **columns: object) -> dict:
    sets = ", ".join(f"{name} = :{name}" for name in columns)
    with _with_tenant(repo.engine, repo.tenant_id) as conn:
        conn.execute(
            text(f"UPDATE gov.job SET {sets} WHERE id = :id"),
            {**columns, "id": str(job_id)},
        )
        row = conn.execute(text("SELECT state, attempts, lease_until FROM gov.job WHERE id = :id"), {"id": str(job_id)}).mappings().one()
        return dict(row)


# ---------------------------------------------------------------------------
# 幂等登记
# ---------------------------------------------------------------------------


def test_execute_idempotent_replays_and_detects_payload_change(repo: Seeded) -> None:
    calls: list[int] = []

    def handler() -> tuple[int, dict]:
        calls.append(1)
        return 201, {"id": str(uuid.uuid4()), "row_ver": 1, "state": "created", "trace": "tr-x"}

    with _with_tenant(repo.engine, repo.tenant_id) as conn:
        first = execute_idempotent(
            conn,
            tenant_id=repo.tenant_id,
            org_id=repo.orgs["HQ"],
            principal=str(repo.people["operator"]),
            operation="suppliers.register",
            request_key="idem-key-0001",
            payload={"name": "甲", "legal_no": "L1"},
            handler=handler,
        )
        assert first.replayed is False
        assert first.status == 201
        assert len(calls) == 1

        # 同键同文：返回原结果，不再执行 handler。
        second = execute_idempotent(
            conn,
            tenant_id=repo.tenant_id,
            org_id=repo.orgs["HQ"],
            principal=str(repo.people["operator"]),
            operation="suppliers.register",
            request_key="idem-key-0001",
            payload={"name": "甲", "legal_no": "L1"},
            handler=handler,
        )
        assert second.replayed is True
        assert second.status == 201
        assert second.body == first.body
        assert len(calls) == 1

        # 同键异文：409，且不执行 handler。
        with pytest.raises(DomainError) as excinfo:
            execute_idempotent(
                conn,
                tenant_id=repo.tenant_id,
                org_id=repo.orgs["HQ"],
                principal=str(repo.people["operator"]),
                operation="suppliers.register",
                request_key="idem-key-0001",
                payload={"name": "乙", "legal_no": "L2"},
                handler=handler,
            )
        assert excinfo.value.status_code == 409
        assert excinfo.value.code == "CONFLICT"
        assert len(calls) == 1

        record = get_request_record(
            conn,
            tenant_id=repo.tenant_id,
            operation="suppliers.register",
            request_key="idem-key-0001",
        )
        assert record is not None
        assert record["status"] == 201
        assert record["result_ref"] == first.body
        assert record["digest"] == payload_digest(
            "suppliers.register", {"name": "甲", "legal_no": "L1"}
        )


def test_execute_idempotent_rolls_back_record_when_handler_fails(repo: Seeded) -> None:
    attempts = {"n": 0}

    def failing_handler() -> tuple[int, dict]:
        attempts["n"] += 1
        raise DomainError(422, "RULE_FAILED", "业务前提未满足")

    with _with_tenant(repo.engine, repo.tenant_id) as conn:
        with pytest.raises(DomainError):
            execute_idempotent(
                conn,
                tenant_id=repo.tenant_id,
                org_id=repo.orgs["HQ"],
                principal=str(repo.people["operator"]),
                operation="suppliers.register",
                request_key="idem-fail-0001",
                payload={"name": "丙"},
                handler=failing_handler,
            )
        # 事务内登记已被回滚，不在库中残留。
        assert (
            get_request_record(
                conn, tenant_id=repo.tenant_id, operation="suppliers.register", request_key="idem-fail-0001"
            )
            is None
        )

    # 前提满足后用同一个键重试可以成功。
    def succeeding_handler() -> tuple[int, dict]:
        attempts["n"] += 1
        return 201, {"id": str(uuid.uuid4()), "row_ver": 1, "state": "created", "trace": "tr-x"}

    with _with_tenant(repo.engine, repo.tenant_id) as conn:
        outcome = execute_idempotent(
            conn,
            tenant_id=repo.tenant_id,
            org_id=repo.orgs["HQ"],
            principal=str(repo.people["operator"]),
            operation="suppliers.register",
            request_key="idem-fail-0001",
            payload={"name": "丙"},
            handler=succeeding_handler,
        )
        assert outcome.replayed is False
        assert outcome.status == 201
    assert attempts["n"] == 2


def test_execute_idempotent_reuses_expired_key(repo: Seeded) -> None:
    """超过保留期的登记可以被覆盖用于新意图。"""
    old_digest = payload_digest("orders.submit", {"x": 1})
    with _with_tenant(repo.engine, repo.tenant_id) as conn:
        conn.execute(
            text(
                """
                INSERT INTO gov.request_record
                  (tenant_id, org_id, principal, operation, request_key, digest, status,
                   result_ref, created_at, expires_at)
                VALUES (:tenant, :org, :principal, 'orders.submit', 'idem-expired-01', :digest,
                        200, CAST(:ref AS jsonb), :created, :expires)
                """
            ),
            {
                "tenant": str(repo.tenant_id),
                "org": str(repo.orgs["HQ"]),
                "principal": str(repo.people["operator"]),
                "digest": old_digest,
                "ref": '{"id":"old"}',
                "created": datetime.now(UTC) - timedelta(days=3),
                "expires": datetime.now(UTC) - timedelta(days=1),
            },
        )

    with _with_tenant(repo.engine, repo.tenant_id) as conn:
        outcome = execute_idempotent(
            conn,
            tenant_id=repo.tenant_id,
            org_id=repo.orgs["HQ"],
            principal=str(repo.people["operator"]),
            operation="orders.submit",
            request_key="idem-expired-01",
            payload={"x": 2},
            handler=lambda: (201, {"id": "new"}),
        )
        assert outcome.replayed is False
        assert outcome.body == {"id": "new"}
        record = get_request_record(
            conn, tenant_id=repo.tenant_id, operation="orders.submit", request_key="idem-expired-01"
        )
        assert record is not None
        assert record["status"] == 201
        assert record["result_ref"] == {"id": "new"}
        assert record["digest"] == payload_digest("orders.submit", {"x": 2})


def test_concurrent_same_key_produces_only_one_effect(repo: Seeded) -> None:
    """10 个并发同键请求只产生一笔有效结果，其余回放同一结果。"""
    barrier = threading.Barrier(10)
    call_lock = threading.Lock()
    handler_calls = 0
    outcomes: list[tuple[int, dict]] = []
    errors: list[BaseException] = []

    def worker() -> None:
        nonlocal handler_calls
        try:
            barrier.wait(timeout=10)
            with _with_tenant(repo.engine, repo.tenant_id) as conn:
                def handler() -> tuple[int, dict]:
                    nonlocal handler_calls
                    with call_lock:
                        handler_calls += 1
                    row_id = conn.execute(
                        text(
                            """
                            INSERT INTO plan.material
                              (tenant_id, code, uom, family, valid_from)
                            VALUES (:tenant, :code, 'EA', 'chip', :vf)
                            RETURNING id
                            """
                        ),
                        {
                            "tenant": str(repo.tenant_id),
                            "code": "CONC-0001",
                            "vf": datetime.now(UTC) - timedelta(days=1),
                        },
                    ).scalar_one()
                    return 201, {
                        "id": str(row_id),
                        "row_ver": 1,
                        "state": "created",
                        "trace": "tr-conc",
                    }

                outcome = execute_idempotent(
                    conn,
                    tenant_id=repo.tenant_id,
                    org_id=repo.orgs["HQ"],
                    principal=str(repo.people["operator"]),
                    operation="materials.create",
                    request_key="idem-concurrent-001",
                    payload={"code": "CONC-0001"},
                    handler=handler,
                )
                outcomes.append((outcome.status, outcome.body))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert errors == []
    assert len(outcomes) == 10
    assert handler_calls == 1
    assert len({body["id"] for _, body in outcomes}) == 1
    assert all(status == 201 for status, _ in outcomes)

    with _with_tenant(repo.engine, repo.tenant_id) as conn:
        materials = conn.execute(
            text("SELECT count(*) FROM plan.material WHERE code = 'CONC-0001'")
        ).scalar_one()
        records = conn.execute(
            text("SELECT count(*) FROM gov.request_record WHERE request_key = 'idem-concurrent-001'")
        ).scalar_one()
    assert materials == 1
    assert records == 1


def test_validate_idempotency_key_length(repo: Seeded) -> None:
    with _with_tenant(repo.engine, repo.tenant_id) as conn:
        with pytest.raises(DomainError) as excinfo:
            execute_idempotent(
                conn,
                tenant_id=repo.tenant_id,
                org_id=repo.orgs["HQ"],
                principal=str(repo.people["operator"]),
                operation="orders.submit",
                request_key="short",
                payload={},
                handler=lambda: (200, {}),
            )
        assert excinfo.value.status_code == 400
        assert excinfo.value.field == "Idempotency-Key"


# ---------------------------------------------------------------------------
# Outbox / Inbox
# ---------------------------------------------------------------------------


def test_outbox_is_transactional_with_business_write(repo: Seeded) -> None:
    now = datetime.now(UTC)
    # 回滚时业务记录与待发消息一起消失。
    with repo.engine.connect() as conn:
        trans = conn.begin()
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(repo.tenant_id)},
        )
        conn.execute(
            text(
                """
                INSERT INTO plan.material (tenant_id, code, uom, family, valid_from)
                VALUES (:tenant, 'OUTBOX-ROLLBACK', 'EA', 'chip', :vf)
                """
            ),
            {"tenant": str(repo.tenant_id), "vf": now - timedelta(days=1)},
        )
        enqueue_outbox(
            conn,
            tenant_id=repo.tenant_id,
            topic="material.created",
            event_key="evt-rollback-1",
            payload={"code": "OUTBOX-ROLLBACK"},
        )
        trans.rollback()

    with _with_tenant(repo.engine, repo.tenant_id) as conn:
        materials = conn.execute(
            text("SELECT count(*) FROM plan.material WHERE code = 'OUTBOX-ROLLBACK'")
        ).scalar_one()
        outbox = conn.execute(
            text("SELECT count(*) FROM gov.outbox WHERE event_key = 'evt-rollback-1'")
        ).scalar_one()
    assert materials == 0
    assert outbox == 0

    # 提交后两者同时存在；重复登记同一事件键不产生第二条。
    with _with_tenant(repo.engine, repo.tenant_id) as conn:
        conn.execute(
            text(
                """
                INSERT INTO plan.material (tenant_id, code, uom, family, valid_from)
                VALUES (:tenant, 'OUTBOX-COMMIT', 'EA', 'chip', :vf)
                """
            ),
            {"tenant": str(repo.tenant_id), "vf": now - timedelta(days=1)},
        )
        first = enqueue_outbox(
            conn,
            tenant_id=repo.tenant_id,
            topic="material.created",
            event_key="evt-commit-1",
            payload={"code": "OUTBOX-COMMIT"},
        )
        second = enqueue_outbox(
            conn,
            tenant_id=repo.tenant_id,
            topic="material.created",
            event_key="evt-commit-1",
            payload={"code": "OUTBOX-COMMIT"},
        )
        assert first is not None
        assert second is None
        rows = conn.execute(
            text("SELECT attempts, sent_at, topic FROM gov.outbox WHERE event_key = 'evt-commit-1'")
        ).mappings().all()
        assert len(rows) == 1
        assert rows[0]["attempts"] == 0
        assert rows[0]["sent_at"] is None
        assert rows[0]["topic"] == "material.created"


def test_outbox_claim_lease_retry_and_mark_sent(repo: Seeded) -> None:
    base_now = datetime.now(UTC)
    with _with_tenant(repo.engine, repo.tenant_id) as conn:
        for i in range(2):
            enqueue_outbox(
                conn,
                tenant_id=repo.tenant_id,
                topic="risk.opened",
                event_key=f"evt-lease-{i}",
                payload={"n": i},
                available_at=base_now - timedelta(seconds=1),
            )

        claimed = claim_outbox(
            conn,
            tenant_id=repo.tenant_id,
            limit=10,
            lease=timedelta(seconds=60),
            now=base_now,
        )
        assert len(claimed) == 2
        assert {m.event_key for m in claimed} == {"evt-lease-0", "evt-lease-1"}
        assert all(m.attempts == 1 for m in claimed)

        # 租约内不会被重复领取。
        again = claim_outbox(
            conn,
            tenant_id=repo.tenant_id,
            limit=10,
            lease=timedelta(seconds=60),
            now=base_now + timedelta(seconds=30),
        )
        assert again == []

        # 租约到期后重新领取，尝试次数递增。
        retried = claim_outbox(
            conn,
            tenant_id=repo.tenant_id,
            limit=10,
            lease=timedelta(seconds=60),
            now=base_now + timedelta(seconds=61),
        )
        assert len(retried) == 2
        assert all(m.attempts == 2 for m in retried)

        sent = mark_outbox_sent(
            conn,
            tenant_id=repo.tenant_id,
            message_ids=[retried[0].id],
            now=base_now + timedelta(seconds=62),
        )
        assert sent == 1

        unclaimed = claim_outbox(
            conn,
            tenant_id=repo.tenant_id,
            limit=10,
            lease=timedelta(seconds=60),
            now=base_now + timedelta(seconds=130),
        )
        assert len(unclaimed) == 1
        assert unclaimed[0].id == retried[1].id

        # 已发的消息再次标记无效。
        second_mark = mark_outbox_sent(
            conn, tenant_id=repo.tenant_id, message_ids=[retried[0].id], now=base_now + timedelta(seconds=131)
        )
        assert second_mark == 0


def test_outbox_concurrent_claimers_do_not_double_claim(repo: Seeded) -> None:
    """两个投递器并发领取时，同一事件不会被同时领走。"""
    base_now = datetime.now(UTC)
    with _with_tenant(repo.engine, repo.tenant_id) as conn:
        for i in range(2):
            enqueue_outbox(
                conn,
                tenant_id=repo.tenant_id,
                topic="risk.opened",
                event_key=f"evt-skip-{i}",
                payload={"n": i},
                available_at=base_now - timedelta(seconds=1),
            )

    conn_a = repo.engine.connect()
    conn_b = repo.engine.connect()
    try:
        trans_a = conn_a.begin()
        trans_b = conn_b.begin()
        for conn in (conn_a, conn_b):
            conn.execute(
                text("SELECT set_config('app.tenant_id', :tenant, true)"),
                {"tenant": str(repo.tenant_id)},
            )
        claimed_a = claim_outbox(conn_a, tenant_id=repo.tenant_id, limit=10, now=base_now)
        claimed_b = claim_outbox(conn_b, tenant_id=repo.tenant_id, limit=10, now=base_now)
        assert len(claimed_a) == 2
        assert claimed_b == []
        trans_a.commit()
        trans_b.commit()
    finally:
        conn_a.close()
        conn_b.close()


def test_inbox_deduplicates_and_is_append_only(repo: Seeded) -> None:
    with _with_tenant(repo.engine, repo.tenant_id) as conn:
        assert consume_inbox(conn, tenant_id=repo.tenant_id, consumer="risk-updater", event_key="evt-1") is True
        assert consume_inbox(conn, tenant_id=repo.tenant_id, consumer="risk-updater", event_key="evt-1") is False
        # 不同消费者各自消费一次。
        assert consume_inbox(conn, tenant_id=repo.tenant_id, consumer="notifier", event_key="evt-1") is True
        count = conn.execute(text("SELECT count(*) FROM gov.inbox")).scalar_one()
        assert count == 2

    with pytest.raises(DBAPIError), _with_tenant(repo.engine, repo.tenant_id) as conn:
        conn.execute(text("UPDATE gov.inbox SET event_key = 'changed'"))
    with pytest.raises(DBAPIError), _with_tenant(repo.engine, repo.tenant_id) as conn:
        conn.execute(text("DELETE FROM gov.inbox"))


def test_inbox_rolls_back_with_business_effect(repo: Seeded) -> None:
    now = datetime.now(UTC)
    with repo.engine.connect() as conn:
        trans = conn.begin()
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(repo.tenant_id)},
        )
        first = consume_inbox(conn, tenant_id=repo.tenant_id, consumer="risk-updater", event_key="evt-rollback")
        assert first is True
        conn.execute(
            text(
                """
                INSERT INTO plan.material (tenant_id, code, uom, family, valid_from)
                VALUES (:tenant, 'EVT-ROLLBACK', 'EA', 'chip', :vf)
                """
            ),
            {"tenant": str(repo.tenant_id), "vf": now - timedelta(days=1)},
        )
        trans.rollback()

    # 事务回滚后 inbox 与业务记录都未落库，同一事件可重新消费。
    with _with_tenant(repo.engine, repo.tenant_id) as conn:
        inbox_count = conn.execute(
            text("SELECT count(*) FROM gov.inbox WHERE event_key = 'evt-rollback'")
        ).scalar_one()
        assert inbox_count == 0
        assert consume_inbox(conn, tenant_id=repo.tenant_id, consumer="risk-updater", event_key="evt-rollback") is True


# ---------------------------------------------------------------------------
# 后台任务租约
# ---------------------------------------------------------------------------


def test_create_job_deduplicates_by_job_key(repo: Seeded) -> None:
    with _with_tenant(repo.engine, repo.tenant_id) as conn:
        first_id, created_first = create_job(
            conn,
            tenant_id=repo.tenant_id,
            org_id=repo.orgs["HQ"],
            actor_id=repo.people["operator"],
            job_key="export-2026-01",
            kind="export",
        )
        second_id, created_second = create_job(
            conn,
            tenant_id=repo.tenant_id,
            org_id=repo.orgs["HQ"],
            actor_id=repo.people["operator"],
            job_key="export-2026-01",
            kind="export",
        )
        assert created_first is True
        assert created_second is False
        assert second_id == first_id
        third_id, created_third = create_job(
            conn,
            tenant_id=repo.tenant_id,
            org_id=repo.orgs["HQ"],
            actor_id=repo.people["operator"],
            job_key="export-2026-02",
            kind="export",
        )
        assert created_third is True
        assert third_id != first_id


def test_job_lease_claim_expiry_recovery_and_finish(repo: Seeded) -> None:
    job_id = _create_job(repo, "lease-job-001")
    base_now = datetime.now(UTC)

    with _with_tenant(repo.engine, repo.tenant_id) as conn:
        queued = get_job(conn, tenant_id=repo.tenant_id, job_id=job_id)
        assert queued is not None
        assert queued.state == QUEUED
        assert job_progress(queued, decode_result(queued.result_key)) == 0

        claimed = claim_next_job(
            conn, tenant_id=repo.tenant_id, lease=timedelta(seconds=60), now=base_now
        )
        assert claimed is not None
        assert claimed.id == job_id
        assert claimed.state == RUNNING
        assert claimed.attempts == 1
        assert claimed.lease_until is not None
        assert claimed.lease_until == base_now + timedelta(seconds=60)

        # 租约内不可被第二个工作者领取。
        assert claim_next_job(
            conn, tenant_id=repo.tenant_id, now=base_now + timedelta(seconds=30)
        ) is None

        # 续租后仍不可领取。
        assert renew_lease(
            conn, tenant_id=repo.tenant_id, job_id=job_id, lease=timedelta(seconds=60), now=base_now + timedelta(seconds=40)
        )
        assert claim_next_job(
            conn, tenant_id=repo.tenant_id, now=base_now + timedelta(seconds=90)
        ) is None

        # 租约过期后可被再次领取，尝试次数递增。
        recovered = claim_next_job(
            conn, tenant_id=repo.tenant_id, lease=timedelta(seconds=60), now=base_now + timedelta(seconds=110)
        )
        assert recovered is not None
        assert recovered.id == job_id
        assert recovered.attempts == 2

        # 未领取不能直接结束（先结束会失败）。
        finished = finish_job(
            conn,
            tenant_id=repo.tenant_id,
            job_id=job_id,
            state=PARTIAL,
            result=JobResult(
                result_ids=[uuid.uuid4()],
                failures=[{"id": str(uuid.uuid4()), "problem": {"code": "FAILED", "message": "x", "trace": "t", "retryable": False}}],
                progress=100,
            ),
        )
        assert finished.state == PARTIAL
        assert finished.lease_until is None
        decoded = decode_result(finished.result_key)
        assert len(decoded.result_ids) == 1
        assert len(decoded.failures) == 1
        assert job_progress(finished, decoded) == 100

        # 终态任务不可再领取、不可重复结束。
        assert claim_next_job(conn, tenant_id=repo.tenant_id, now=base_now + timedelta(seconds=500)) is None
        with pytest.raises(DomainError) as excinfo:
            finish_job(conn, tenant_id=repo.tenant_id, job_id=job_id, state=SUCCEEDED)
        assert excinfo.value.status_code == 409


def test_job_state_transitions_and_failure_problem(repo: Seeded) -> None:
    job_id = _create_job(repo, "fail-job-001", kind="calc")
    base_now = datetime.now(UTC)
    with _with_tenant(repo.engine, repo.tenant_id) as conn:
        with pytest.raises(DomainError) as excinfo:
            finish_job(conn, tenant_id=repo.tenant_id, job_id=job_id, state=SUCCEEDED)
        assert excinfo.value.status_code == 409  # 未领取

        claimed = claim_next_job(conn, tenant_id=repo.tenant_id, now=base_now)
        assert claimed is not None and claimed.id == job_id
        failed = finish_job(
            conn, tenant_id=repo.tenant_id, job_id=job_id, state=FAILED, result=JobResult()
        )
        assert failed.state == FAILED
        decoded = decode_result(failed.result_key)
        assert decoded.error is not None
        assert decoded.error["code"] == "JOB_FAILED"


def test_job_concurrent_claim_uses_skip_locked(repo: Seeded) -> None:
    """两个工作者并发领取不同任务，不会领到同一个。"""
    first = _create_job(repo, "skip-job-001")
    second = _create_job(repo, "skip-job-002")
    base_now = datetime.now(UTC)

    conn_a = repo.engine.connect()
    conn_b = repo.engine.connect()
    try:
        trans_a = conn_a.begin()
        trans_b = conn_b.begin()
        for conn in (conn_a, conn_b):
            conn.execute(
                text("SELECT set_config('app.tenant_id', :tenant, true)"),
                {"tenant": str(repo.tenant_id)},
            )
        claimed_a = claim_next_job(conn_a, tenant_id=repo.tenant_id, now=base_now)
        claimed_b = claim_next_job(conn_b, tenant_id=repo.tenant_id, now=base_now)
        assert claimed_a is not None
        assert claimed_b is not None
        assert {claimed_a.id, claimed_b.id} == {first, second}
        trans_a.commit()
        trans_b.commit()
    finally:
        conn_a.close()
        conn_b.close()


def test_cancel_job_only_when_queued(repo: Seeded) -> None:
    queued_id = _create_job(repo, "cancel-queued-001")
    with _with_tenant(repo.engine, repo.tenant_id) as conn:
        cancelled = cancel_job(
            conn, tenant_id=repo.tenant_id, org_id=repo.orgs["HQ"], job_id=queued_id
        )
        assert cancelled.state == CANCELLED
        again = cancel_job(
            conn, tenant_id=repo.tenant_id, org_id=repo.orgs["HQ"], job_id=queued_id
        )
        assert again.state == CANCELLED
        assert again.row_ver == cancelled.row_ver

    running_id = _create_job(repo, "cancel-running-001")
    with _with_tenant(repo.engine, repo.tenant_id) as conn:
        claimed = claim_next_job(conn, tenant_id=repo.tenant_id)
        assert claimed is not None and claimed.id == running_id
        with pytest.raises(DomainError) as excinfo:
            cancel_job(conn, tenant_id=repo.tenant_id, org_id=repo.orgs["HQ"], job_id=running_id)
        assert excinfo.value.status_code == 409

    done_id = _create_job(repo, "cancel-done-001")
    with _with_tenant(repo.engine, repo.tenant_id) as conn:
        claimed = claim_next_job(conn, tenant_id=repo.tenant_id)
        assert claimed is not None and claimed.id == done_id
        finish_job(conn, tenant_id=repo.tenant_id, job_id=done_id, state=SUCCEEDED)
        with pytest.raises(DomainError) as excinfo:
            cancel_job(conn, tenant_id=repo.tenant_id, org_id=repo.orgs["HQ"], job_id=done_id)
        assert excinfo.value.status_code == 409


def test_job_result_encoding_roundtrip() -> None:
    result_id = uuid.uuid4()
    file_id = uuid.uuid4()
    encoded = encode_result(
        JobResult(
            result_ids=[result_id],
            failures=[{"id": str(uuid.uuid4()), "problem": {"code": "X", "message": "m", "trace": "t", "retryable": False}}],
            file_id=file_id,
            error={"code": "E", "message": "bad", "trace": "t", "retryable": True},
            progress=80,
        )
    )
    decoded = decode_result(encoded)
    assert decoded.result_ids == [result_id]
    assert decoded.file_id == file_id
    assert decoded.error is not None and decoded.error["code"] == "E"
    assert decoded.progress == 80
    assert len(decoded.failures) == 1
    assert decode_result(None) == JobResult()
    assert decode_result("not-json") == JobResult()


# ---------------------------------------------------------------------------
# API 层：GET /jobs/{job_id} 与 POST /jobs/cancel
# ---------------------------------------------------------------------------


def test_get_job_api_returns_contract_fields(repo: Seeded) -> None:
    job_id = _create_job(repo, "api-get-job-001")
    token = repo.token("operator")
    org_id = repo.orgs["HQ"]

    response = call(
        "GET",
        f"/api/jobs/{job_id}",
        token=token,
        org_id=org_id,
        headers={"X-Trace-Id": "tr-job-read-1"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) >= {"job_id", "state", "progress", "trace", "result_ids", "failures"}
    assert body["job_id"] == str(job_id)
    assert body["state"] == "queued"
    assert body["progress"] == 0
    assert body["trace"] == "tr-job-read-1"
    assert body["result_ids"] == []
    assert body["failures"] == []

    # 不存在的任务与跨组织任务均返回 404，不泄露其它组织存在性。
    missing = call("GET", f"/api/jobs/{uuid.uuid4()}", token=token, org_id=org_id)
    expected_problem(missing, 404, "NOT_VISIBLE")

    other_org = repo.create_org("OTHER")
    other_job = uuid.uuid4()
    with _with_tenant(repo.engine, repo.tenant_id) as conn:
        other_job, _ = create_job(
            conn,
            tenant_id=repo.tenant_id,
            org_id=other_org,
            actor_id=repo.people["operator"],
            job_key="api-other-org-job",
            kind="export",
        )
    hidden = call("GET", f"/api/jobs/{other_job}", token=token, org_id=org_id)
    expected_problem(hidden, 404, "NOT_VISIBLE")


def test_get_job_api_requires_permission(repo: Seeded) -> None:
    job_id = _create_job(repo, "api-perm-job-001")
    repo.create_person("noperm")
    repo.grant("noperm", "HQ", "viewer", ["supplier.read"], ["quantity"])
    token = repo.token("noperm")
    org_id = repo.orgs["HQ"]

    response = call(
        "GET",
        f"/api/jobs/{job_id}",
        token=token,
        org_id=org_id,
        headers={"X-Trace-Id": "tr-job-denied"},
    )
    expected_problem(response, 403, "DENIED")
    rows = repo.audit_rows(trace="tr-job-denied")
    assert any(r["decision"] == "deny" and r["operation"] == "jobs.read" for r in rows)


def test_post_jobs_cancel_idempotent_and_audited(repo: Seeded) -> None:
    job_id = _create_job(repo, "api-cancel-job-001")
    token = repo.token("operator")
    org_id = repo.orgs["HQ"]
    key = "cancel-key-0001"
    payload = {"job_id": str(job_id), "reason": "计划已变更"}

    def post_cancel(request_key: str | None, body: dict, trace: str) -> object:
        headers = {"X-Trace-Id": trace}
        if request_key is not None:
            headers["Idempotency-Key"] = request_key
        return call("POST", "/api/jobs/cancel", token=token, org_id=org_id, headers=headers, json_body=body)

    missing_key = post_cancel(None, payload, "tr-cancel-0")
    body0 = expected_problem(missing_key, 400, "BAD_INPUT")
    assert body0.get("field") == "Idempotency-Key"

    first = post_cancel(key, payload, "tr-cancel-1")
    assert first.status_code == 200, first.text
    first_body = first.json()
    assert set(first_body) == {"id", "row_ver", "state", "trace"}
    assert first_body["id"] == str(job_id)
    assert first_body["state"] == "cancelled"
    assert first_body["row_ver"] == 2  # 版本自增一次
    assert first_body["trace"] == "tr-cancel-1"

    # 同键同文：回放原结果，不再改动任务，不再新增审计。
    replay = post_cancel(key, payload, "tr-cancel-2")
    assert replay.status_code == 200
    assert replay.json() == first_body

    # 同键异文：409。
    conflict = post_cancel(key, {"job_id": str(job_id), "reason": "另一个原因"}, "tr-cancel-3")
    expected_problem(conflict, 409, "CONFLICT")

    # 再连续重试 10 次同键同文：始终只有一笔取消、一条审计。
    for i in range(10):
        retry = post_cancel(key, payload, f"tr-cancel-retry-{i}")
        assert retry.status_code == 200
        assert retry.json() == first_body

    with _with_tenant(repo.engine, repo.tenant_id) as conn:
        job_state, row_ver = conn.execute(
            text("SELECT state, row_ver FROM gov.job WHERE id = :id"), {"id": str(job_id)}
        ).one()
        assert job_state == "cancelled"
        assert row_ver == 2
        records = conn.execute(
            text("SELECT count(*) FROM gov.request_record WHERE request_key = :k"), {"k": key}
        ).scalar_one()
        assert records == 1
    allow_audits = [
        r for r in repo.audit_rows() if r["operation"] == "jobs.cancel" and r["decision"] == "allow"
    ]
    assert len(allow_audits) == 1
    assert allow_audits[0]["reason"] == "计划已变更"


def test_post_jobs_cancel_conflicts_when_running_or_finished(repo: Seeded) -> None:
    running_id = _create_job(repo, "api-cancel-running-001")
    token = repo.token("operator")
    org_id = repo.orgs["HQ"]
    with _with_tenant(repo.engine, repo.tenant_id) as conn:
        claim_next_job(conn, tenant_id=repo.tenant_id)
    response = call(
        "POST",
        "/api/jobs/cancel",
        token=token,
        org_id=org_id,
        headers={"Idempotency-Key": "cancel-running-key-01"},
        json_body={"job_id": str(running_id), "reason": "试图取消运行中任务"},
    )
    expected_problem(response, 409, "CONFLICT")

    finished_id = _create_job(repo, "api-cancel-finished-001")
    with _with_tenant(repo.engine, repo.tenant_id) as conn:
        claimed = claim_next_job(conn, tenant_id=repo.tenant_id)
        assert claimed is not None and claimed.id == finished_id
        finish_job(conn, tenant_id=repo.tenant_id, job_id=finished_id, state=SUCCEEDED)
    done = call(
        "POST",
        "/api/jobs/cancel",
        token=token,
        org_id=org_id,
        headers={"Idempotency-Key": "cancel-finished-key-01"},
        json_body={"job_id": str(finished_id), "reason": "试图取消已完成任务"},
    )
    expected_problem(done, 409, "CONFLICT")


def test_post_jobs_cancel_requires_permission(repo: Seeded) -> None:
    job_id = _create_job(repo, "api-cancel-perm-001")
    repo.create_person("reader")
    repo.grant("reader", "HQ", "viewer", ["jobs.read"], ["*"])
    token = repo.token("reader")
    org_id = repo.orgs["HQ"]
    response = call(
        "POST",
        "/api/jobs/cancel",
        token=token,
        org_id=org_id,
        headers={"Idempotency-Key": "cancel-denied-key-01", "X-Trace-Id": "tr-cancel-denied"},
        json_body={"job_id": str(job_id), "reason": "无权取消"},
    )
    expected_problem(response, 403, "DENIED")
    rows = repo.audit_rows(trace="tr-cancel-denied")
    assert any(r["decision"] == "deny" and r["operation"] == "jobs.cancel" for r in rows)


def test_post_jobs_cancel_concurrent_same_key(repo: Seeded) -> None:
    """两个并发同键取消只产生一次状态变更与一条审计。"""
    job_id = _create_job(repo, "api-cancel-concurrent-001")
    token = repo.token("operator")
    org_id = repo.orgs["HQ"]
    key = "cancel-concurrent-key-01"
    payload = {"job_id": str(job_id), "reason": "并发取消"}
    barrier = threading.Barrier(2)

    def worker() -> dict:
        barrier.wait(timeout=10)
        response = call(
            "POST",
            "/api/jobs/cancel",
            token=token,
            org_id=org_id,
            headers={"Idempotency-Key": key},
            json_body=payload,
        )
        assert response.status_code == 200, response.text
        return response.json()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(worker) for _ in range(2)]
        results = [f.result(timeout=30) for f in futures]

    assert results[0] == results[1]
    with _with_tenant(repo.engine, repo.tenant_id) as conn:
        row_ver = conn.execute(
            text("SELECT row_ver FROM gov.job WHERE id = :id"), {"id": str(job_id)}
        ).scalar_one()
        assert row_ver == 2
        records = conn.execute(
            text("SELECT count(*) FROM gov.request_record WHERE request_key = :k"), {"k": key}
        ).scalar_one()
        assert records == 1
    allow_audits = [
        r for r in repo.audit_rows() if r["operation"] == "jobs.cancel" and r["decision"] == "allow"
    ]
    assert len(allow_audits) == 1
