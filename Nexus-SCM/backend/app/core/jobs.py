"""持久化后台任务与租约。

任务状态保存在 gov.job：
queued → running → succeeded / partial / failed，或 queued → cancelled。
工作者按租约领取任务；超时未续租的任务可被重新领取，重复触发由 job_key 去重。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.errors import DomainError

QUEUED = "queued"
RUNNING = "running"
SUCCEEDED = "succeeded"
PARTIAL = "partial"
FAILED = "failed"
CANCELLED = "cancelled"

TERMINAL_STATES = frozenset({SUCCEEDED, PARTIAL, FAILED, CANCELLED})
ALL_STATES = frozenset({QUEUED, RUNNING, SUCCEEDED, PARTIAL, FAILED, CANCELLED})


@dataclass
class JobRecord:
    id: UUID
    org_id: UUID
    actor_id: UUID
    job_key: str
    kind: str
    state: str
    attempts: int
    lease_until: datetime | None
    result_key: str | None
    row_ver: int
    created_at: datetime
    snapshot_id: UUID | None = None


@dataclass
class JobResult:
    result_ids: list[UUID] = field(default_factory=list)
    failures: list[dict[str, Any]] = field(default_factory=list)
    file_id: UUID | None = None
    error: dict[str, Any] | None = None
    progress: int | None = None


def encode_result(result: JobResult) -> str:
    payload: dict[str, Any] = {
        "result_ids": [str(i) for i in result.result_ids],
        "failures": result.failures,
    }
    if result.file_id is not None:
        payload["file_id"] = str(result.file_id)
    if result.error is not None:
        payload["error"] = result.error
    if result.progress is not None:
        payload["progress"] = result.progress
    return json.dumps(payload, ensure_ascii=False)


def decode_result(result_key: str | None) -> JobResult:
    if not result_key:
        return JobResult()
    try:
        payload = json.loads(result_key)
    except json.JSONDecodeError:
        return JobResult()
    if not isinstance(payload, dict):
        return JobResult()
    result = JobResult()
    result.result_ids = [UUID(str(i)) for i in payload.get("result_ids", []) if _is_uuid(i)]
    failures = payload.get("failures", [])
    result.failures = failures if isinstance(failures, list) else []
    if payload.get("file_id") and _is_uuid(payload["file_id"]):
        result.file_id = UUID(str(payload["file_id"]))
    if isinstance(payload.get("error"), dict):
        result.error = payload["error"]
    progress = payload.get("progress")
    if isinstance(progress, int) and 0 <= progress <= 100:
        result.progress = progress
    return result


def _is_uuid(value: object) -> bool:
    try:
        UUID(str(value))
        return True
    except (ValueError, TypeError):
        return False


def _row_to_job(row: Any) -> JobRecord:
    return JobRecord(
        id=row["id"],
        org_id=row["org_id"],
        actor_id=row["actor_id"],
        job_key=row["job_key"],
        kind=row["kind"],
        state=row["state"],
        attempts=int(row["attempts"]),
        lease_until=row["lease_until"],
        result_key=row["result_key"],
        row_ver=int(row["row_ver"]),
        created_at=row["created_at"],
        snapshot_id=row["snapshot_id"],
    )


def create_job(
    session: Session,
    *,
    tenant_id: UUID,
    org_id: UUID,
    actor_id: UUID,
    job_key: str,
    kind: str,
    snapshot_id: UUID | None = None,
) -> tuple[UUID, bool]:
    """登记后台任务。

    同一 job_key 重复提交返回原任务编号，不产生第二个任务。
    返回 (job_id, created)。
    """
    job_id = session.execute(
        text(
            """
            INSERT INTO gov.job (tenant_id, org_id, actor_id, snapshot_id, job_key, kind, state, attempts)
            VALUES (:tenant, :org, :actor, :snapshot, :key, :kind, 'queued', 0)
            ON CONFLICT (tenant_id, job_key) DO NOTHING
            RETURNING id
            """
        ),
        {
            "tenant": str(tenant_id),
            "org": str(org_id),
            "actor": str(actor_id),
            "snapshot": str(snapshot_id) if snapshot_id else None,
            "key": job_key,
            "kind": kind,
        },
    ).scalar_one_or_none()
    if job_id is not None:
        return job_id, True
    existing = session.execute(
        text("SELECT id FROM gov.job WHERE tenant_id = :tenant AND job_key = :key"),
        {"tenant": str(tenant_id), "key": job_key},
    ).scalar_one()
    return existing, False


def get_job(session: Session, *, tenant_id: UUID, job_id: UUID) -> JobRecord | None:
    row = (
        session.execute(
            text(
                """
                SELECT id, org_id, actor_id, snapshot_id, job_key, kind, state,
                       lease_until, attempts, result_key, row_ver, created_at
                FROM gov.job WHERE tenant_id = :tenant AND id = :id
                """
            ),
            {"tenant": str(tenant_id), "id": str(job_id)},
        )
        .mappings()
        .first()
    )
    return _row_to_job(row) if row else None


def claim_next_job(
    session: Session,
    *,
    tenant_id: UUID,
    lease: timedelta = timedelta(seconds=60),
    now: datetime | None = None,
    kind: str | None = None,
) -> JobRecord | None:
    """领取一个可执行任务：排队中，或租约已过期的运行中任务。"""
    at = now or datetime.now(UTC)
    extra = " AND kind = :kind" if kind else ""
    params: dict[str, Any] = {"tenant": str(tenant_id), "now": at}
    if kind:
        params["kind"] = kind
    row = (
        session.execute(
            text(
                f"""
                SELECT id, org_id, actor_id, snapshot_id, job_key, kind, state,
                       lease_until, attempts, result_key, row_ver, created_at
                FROM gov.job
                WHERE tenant_id = :tenant
                  AND (
                        state = 'queued'
                     OR (state = 'running' AND (lease_until IS NULL OR lease_until <= :now))
                  ){extra}
                ORDER BY created_at
                LIMIT 1
                FOR UPDATE SKIP LOCKED
                """
            ),
            params,
        )
        .mappings()
        .first()
    )
    if row is None:
        return None
    session.execute(
        text(
            """
            UPDATE gov.job
            SET state = 'running', attempts = attempts + 1, lease_until = :lease
            WHERE tenant_id = :tenant AND id = :id
            """
        ),
        {"lease": at + lease, "tenant": str(tenant_id), "id": str(row["id"])},
    )
    claimed = get_job(session, tenant_id=tenant_id, job_id=row["id"])
    if claimed is None:
        raise RuntimeError("任务领取后读取失败")
    return claimed


def start_job(
    session: Session,
    *,
    tenant_id: UUID,
    job_id: UUID,
    lease: timedelta = timedelta(seconds=60),
) -> JobRecord:
    """把排队中的任务置为运行中并设置租约（供同步执行器使用）。"""
    current = get_job(session, tenant_id=tenant_id, job_id=job_id)
    if current is None:
        raise DomainError(404, "NOT_VISIBLE", "任务不存在或不可见")
    if current.state != QUEUED:
        raise DomainError(409, "CONFLICT", "只有排队中的任务可以开始")
    now = datetime.now(UTC)
    session.execute(
        text(
            """
            UPDATE gov.job
            SET state = 'running', attempts = attempts + 1, lease_until = :lease
            WHERE tenant_id = :tenant AND id = :id
            """
        ),
        {"lease": now + lease, "tenant": str(tenant_id), "id": str(job_id)},
    )
    started = get_job(session, tenant_id=tenant_id, job_id=job_id)
    if started is None:
        raise RuntimeError("任务开始后读取失败")
    return started


def renew_lease(
    session: Session,
    *,
    tenant_id: UUID,
    job_id: UUID,
    lease: timedelta = timedelta(seconds=60),
    now: datetime | None = None,
) -> bool:
    """续租运行中的任务。"""
    at = now or datetime.now(UTC)
    result = session.execute(
        text(
            """
            UPDATE gov.job SET lease_until = :lease
            WHERE tenant_id = :tenant AND id = :id AND state = 'running'
            """
        ),
        {"lease": at + lease, "tenant": str(tenant_id), "id": str(job_id)},
    )
    return bool(result.rowcount)


def finish_job(
    session: Session,
    *,
    tenant_id: UUID,
    job_id: UUID,
    state: str,
    result: JobResult | None = None,
) -> JobRecord:
    """结束任务并写入结果引用。只允许 running → 终态。"""
    if state not in (SUCCEEDED, PARTIAL, FAILED):
        raise DomainError(400, "BAD_INPUT", "结束状态只能是 succeeded/partial/failed")
    current = get_job(session, tenant_id=tenant_id, job_id=job_id)
    if current is None:
        raise DomainError(404, "NOT_VISIBLE", "任务不存在或不可见")
    if current.state in TERMINAL_STATES:
        raise DomainError(409, "CONFLICT", "任务已结束")
    if current.state != RUNNING:
        raise DomainError(409, "CONFLICT", "任务尚未被领取")
    payload = result or JobResult()
    if state == FAILED and payload.error is None:
        payload.error = {
            "code": "JOB_FAILED",
            "message": "任务执行失败",
            "trace": "tr-job",
            "retryable": True,
        }
    session.execute(
        text(
            """
            UPDATE gov.job
            SET state = :state, result_key = :result_key, lease_until = NULL
            WHERE tenant_id = :tenant AND id = :id
            """
        ),
        {
            "state": state,
            "result_key": encode_result(payload),
            "tenant": str(tenant_id),
            "id": str(job_id),
        },
    )
    finished = get_job(session, tenant_id=tenant_id, job_id=job_id)
    if finished is None:
        raise RuntimeError("任务结束后读取失败")
    return finished


def cancel_job(session: Session, *, tenant_id: UUID, org_id: UUID, job_id: UUID) -> JobRecord:
    """取消尚未发生副作用的任务。

    只有 queued 状态可以取消；已运行的任务可能已产生副作用，不自动取消。
    已取消的任务重复取消返回当前记录。
    """
    row = (
        session.execute(
            text(
                """
                SELECT id, org_id, actor_id, snapshot_id, job_key, kind, state,
                       lease_until, attempts, result_key, row_ver, created_at
                FROM gov.job
                WHERE tenant_id = :tenant AND id = :id
                FOR UPDATE
                """
            ),
            {"tenant": str(tenant_id), "id": str(job_id)},
        )
        .mappings()
        .first()
    )
    if row is None or row["org_id"] != org_id:
        raise DomainError(404, "NOT_VISIBLE", "任务不存在或不可见")
    if row["state"] == CANCELLED:
        return _row_to_job(row)
    if row["state"] == QUEUED:
        session.execute(
            text(
                """
                UPDATE gov.job
                SET state = 'cancelled', lease_until = NULL, result_key = :result_key
                WHERE tenant_id = :tenant AND id = :id
                """
            ),
            {
                "result_key": encode_result(JobResult(progress=100)),
                "tenant": str(tenant_id),
                "id": str(job_id),
            },
        )
        updated = get_job(session, tenant_id=tenant_id, job_id=job_id)
        if updated is None:
            raise RuntimeError("任务取消后读取失败")
        return updated
    raise DomainError(409, "CONFLICT", "任务已开始或已结束，不能取消")


def job_progress(job: JobRecord, result: JobResult) -> int:
    if result.progress is not None:
        return result.progress
    if job.state == QUEUED:
        return 0
    if job.state == RUNNING:
        return 50
    return 100
