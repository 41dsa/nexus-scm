"""后台任务查询与取消接口。"""

from __future__ import annotations

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Header
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from app.core.audit import digest_of
from app.core.deps import RequestContext, require_permission
from app.core.errors import DomainError
from app.core.idempotency import execute_idempotent, validate_key
from app.core.jobs import cancel_job, decode_result, get_job, job_progress

router = APIRouter(tags=["基础服务"])


class JobsCancelInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    job_id: UUID
    reason: str = Field(min_length=1, max_length=2000)


@router.get("/jobs/{job_id}")
def get_job_status(
    job_id: UUID,
    context: Annotated[RequestContext, Depends(require_permission("jobs.read"))],
) -> dict[str, Any]:
    """按任务编号查询状态与结果。断线后用原任务编号恢复，不重复下发。"""
    job = get_job(context.session, tenant_id=context.tenant_id, job_id=job_id)
    if job is None or job.org_id != context.org_id:
        raise DomainError(404, "NOT_VISIBLE", "任务不存在或不可见")
    result = decode_result(job.result_key)
    response: dict[str, Any] = {
        "job_id": str(job.id),
        "state": job.state,
        "progress": job_progress(job, result),
        "trace": context.trace,
        "result_ids": [str(i) for i in result.result_ids],
        "failures": result.failures,
    }
    if result.file_id is not None:
        response["file_id"] = str(result.file_id)
    if result.error is not None:
        response["error"] = result.error
    return response


@router.post("/jobs/cancel", status_code=200)
def cancel_job_endpoint(
    payload: JobsCancelInput,
    context: Annotated[RequestContext, Depends(require_permission("jobs.cancel"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    """取消尚未发生副作用的排队任务。"""
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        job = cancel_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            job_id=payload.job_id,
        )
        context.session.execute(
            text(
                """
                INSERT INTO gov.audit
                  (tenant_id, actor_id, object_key, operation, decision, reason, trace, digest)
                VALUES (:tenant, :actor, :object_key, 'jobs.cancel', 'allow', :reason, :trace, :digest)
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "actor": str(context.principal.person_id),
                "object_key": f"job:{job.id}",
                "reason": payload.reason,
                "trace": context.trace,
                "digest": digest_of("jobs.cancel", job.id, payload.reason),
            },
        )
        return 200, {
            "id": str(job.id),
            "row_ver": job.row_ver,
            "state": job.state,
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="jobs.cancel",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body
