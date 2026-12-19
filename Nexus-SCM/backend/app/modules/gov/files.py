"""文件上传、扫描与授权下载接口。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Annotated, Any
from urllib.parse import quote
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from app.core.audit import audit_denied
from app.core.authorization import load_scope
from app.core.config import get_settings
from app.core.deps import RequestContext, require_permission
from app.core.errors import DomainError
from app.core.idempotency import execute_idempotent, validate_key
from app.core.jobs import JobResult, create_job, finish_job, get_job, start_job
from app.core.storage import LocalObjectStore, compute_checksum, scan_bytes, sign_token, verify_token
from app.core.tenant import tenant_session

router = APIRouter(tags=["基础服务"])


class FilesCreateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=2000)
    media_type: str = Field(min_length=1, max_length=2000)
    size: int = Field(ge=1)
    checksum: str = Field(min_length=1, max_length=2000)


class FilesCompleteInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    file_id: UUID
    checksum: str = Field(min_length=1, max_length=2000)


def _scan_job_key(file_id: UUID | str) -> str:
    return f"files.scan:{file_id}"


def is_file_scanned(session: Any, *, tenant_id: UUID, file_id: UUID | str) -> bool:
    """文件是否已通过安全扫描。"""
    row = session.execute(
        text(
            """
            SELECT id, state FROM gov.job
            WHERE tenant_id = :tenant AND job_key = :key
            ORDER BY created_at DESC LIMIT 1
            """
        ),
        {"tenant": str(tenant_id), "key": _scan_job_key(file_id)},
    ).first()
    return bool(row and row[1] == "succeeded")


@router.post("/files", status_code=201)
def create_file(
    payload: FilesCreateInput,
    context: Annotated[RequestContext, Depends(require_permission("files.create"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """申请上传：返回短时有效的上传地址。"""
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        settings = get_settings()
        file_id = uuid4()
        object_key = f"{context.tenant_id}/{context.org_id}/{file_id}"
        retain_until = (datetime.now(UTC) + timedelta(days=365)).date()
        context.session.execute(
            text(
                """
                INSERT INTO gov.file_ref
                  (tenant_id, id, org_id, object_key, digest, classification, retain_until, legal_hold)
                VALUES (:tenant, :id, :org, :object_key, :digest, 'internal', :retain, false)
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "id": str(file_id),
                "org": str(context.org_id),
                "object_key": object_key,
                "digest": payload.checksum,
                "retain": retain_until,
            },
        )
        store = LocalObjectStore()
        store.save_metadata(
            file_id,
            {
                "file_id": str(file_id),
                "tenant_id": str(context.tenant_id),
                "org_id": str(context.org_id),
                "name": payload.name,
                "media_type": payload.media_type,
                "size": payload.size,
                "checksum": payload.checksum,
                "uploaded": False,
            },
        )
        token, expires_epoch = sign_token(
            "upload",
            {
                "tenant_id": str(context.tenant_id),
                "org_id": str(context.org_id),
                "file_id": str(file_id),
                "person_id": str(context.principal.person_id),
            },
            settings.upload_url_ttl_seconds,
        )
        body = {
            "file_id": str(file_id),
            "upload_url": f"/api/files/{file_id}/content?token={token}",
            "expires_at": datetime.fromtimestamp(expires_epoch, UTC).isoformat(),
            "trace": context.trace,
        }
        return 201, body

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="files.create",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return JSONResponse(status_code=outcome.status, content=outcome.body)


@router.put("/files/{file_id}/content", include_in_schema=False)
async def upload_file_content(
    file_id: UUID,
    request: Request,
    token: str = "",
) -> dict[str, Any]:
    """接收上传内容。仅接受签名有效且未过期的上传地址。"""
    claims = verify_token(token, "upload")
    if claims.get("file_id") != str(file_id):
        raise DomainError(403, "DENIED", "上传链接与文件不匹配")
    store = LocalObjectStore()
    meta = store.read_metadata(file_id)
    if meta is None:
        raise DomainError(404, "NOT_VISIBLE", "文件不存在或不可见")
    data = await request.body()
    if len(data) > int(meta.get("size", 0)):
        raise DomainError(422, "RULE_FAILED", "上传内容超过声明大小")
    store.put_bytes(file_id, data)
    meta["uploaded"] = True
    store.save_metadata(file_id, meta)
    return {"file_id": str(file_id), "size": len(data)}


@router.post("/files/complete", status_code=202)
def complete_file(
    payload: FilesCompleteInput,
    context: Annotated[RequestContext, Depends(require_permission("files.complete"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """确认上传：校验大小与摘要后进入扫描，扫描成功后才可引用。"""
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        file_row = (
            context.session.execute(
                text(
                    """
                    SELECT id, org_id, digest FROM gov.file_ref
                    WHERE tenant_id = :tenant AND id = :id
                    """
                ),
                {"tenant": str(context.tenant_id), "id": str(payload.file_id)},
            )
            .mappings()
            .first()
        )
        if file_row is None or file_row["org_id"] != context.org_id:
            raise DomainError(404, "NOT_VISIBLE", "文件不存在或不可见")

        store = LocalObjectStore()
        meta = store.read_metadata(payload.file_id)
        data = store.get_bytes(payload.file_id)
        if meta is None or data is None:
            raise DomainError(422, "RULE_FAILED", "文件尚未上传")
        actual_checksum = compute_checksum(data)
        if (
            len(data) != int(meta.get("size", -1))
            or actual_checksum != file_row["digest"]
            or payload.checksum != file_row["digest"]
        ):
            raise DomainError(422, "RULE_FAILED", "文件摘要或大小校验失败")

        existing_job = context.session.execute(
            text(
                """
                SELECT id, state FROM gov.job
                WHERE tenant_id = :tenant AND job_key = :key
                ORDER BY created_at DESC LIMIT 1
                """
            ),
            {"tenant": str(context.tenant_id), "key": _scan_job_key(payload.file_id)},
        ).first()
        if existing_job is not None and existing_job[1] in ("succeeded", "failed"):
            job_id = existing_job[0]
        else:
            job_id, created = create_job(
                context.session,
                tenant_id=context.tenant_id,
                org_id=context.org_id,
                actor_id=context.principal.person_id,
                job_key=_scan_job_key(payload.file_id),
                kind="files.scan",
            )
            if created:
                start_job(context.session, tenant_id=context.tenant_id, job_id=job_id)
                passed, reason = scan_bytes(data)
                if passed:
                    finish_job(
                        context.session,
                        tenant_id=context.tenant_id,
                        job_id=job_id,
                        state="succeeded",
                        result=JobResult(file_id=payload.file_id, progress=100),
                    )
                else:
                    finish_job(
                        context.session,
                        tenant_id=context.tenant_id,
                        job_id=job_id,
                        state="failed",
                        result=JobResult(
                            file_id=payload.file_id,
                            progress=100,
                            error={
                                "code": "SCAN_FAILED",
                                "message": reason or "安全扫描未通过",
                                "trace": context.trace,
                                "retryable": False,
                            },
                        ),
                    )
            else:
                job = get_job(context.session, tenant_id=context.tenant_id, job_id=job_id)
                if job is not None and job.state == "queued":
                    start_job(context.session, tenant_id=context.tenant_id, job_id=job_id)
                    finish_job(
                        context.session,
                        tenant_id=context.tenant_id,
                        job_id=job_id,
                        state="succeeded",
                        result=JobResult(file_id=payload.file_id, progress=100),
                    )
        return 202, {"job_id": str(job_id), "state": "queued", "trace": context.trace}

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="files.complete",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return JSONResponse(status_code=outcome.status, content=outcome.body)


@router.get("/files/{file_id}/download")
def authorize_download(
    file_id: UUID,
    context: Annotated[RequestContext, Depends(require_permission("files.download"))],
) -> dict[str, Any]:
    """授权下载：每次申请都重新校验权限与扫描状态，链接短时有效。"""
    file_row = (
        context.session.execute(
            text(
                """
                SELECT id, org_id, object_key FROM gov.file_ref
                WHERE tenant_id = :tenant AND id = :id
                """
            ),
            {"tenant": str(context.tenant_id), "id": str(file_id)},
        )
        .mappings()
        .first()
    )
    if file_row is None or file_row["org_id"] != context.org_id:
        raise DomainError(404, "NOT_VISIBLE", "文件不存在或不可见")
    if not is_file_scanned(context.session, tenant_id=context.tenant_id, file_id=file_id):
        raise DomainError(422, "RULE_FAILED", "文件尚未通过安全扫描，不能下载")

    settings = get_settings()
    token, expires_epoch = sign_token(
        "download",
        {
            "tenant_id": str(context.tenant_id),
            "org_id": str(context.org_id),
            "file_id": str(file_id),
            "person_id": str(context.principal.person_id),
        },
        settings.download_url_ttl_seconds,
    )
    return {
        "file_id": str(file_id),
        "download_url": f"/api/files/{file_id}/content?token={token}",
        "expires_at": datetime.fromtimestamp(expires_epoch, UTC).isoformat(),
        "trace": context.trace,
    }


@router.get("/files/{file_id}/content", include_in_schema=False)
def download_file_content(
    file_id: UUID,
    token: str = "",
) -> Response:
    """受控下载内容：验证签名、人员状态、权限与扫描状态后返回字节。"""
    claims = verify_token(token, "download")
    if claims.get("file_id") != str(file_id):
        raise DomainError(403, "DENIED", "下载链接与文件不匹配")
    tenant_id = UUID(str(claims["tenant_id"]))
    org_id = UUID(str(claims["org_id"]))
    person_id = UUID(str(claims["person_id"]))
    trace = f"tr-file-{file_id.hex[:8]}"

    now = datetime.now(UTC)
    with tenant_session(tenant_id) as session:
        person = session.execute(
            text(
                """
                SELECT state, valid_from, valid_to FROM gov.person
                WHERE tenant_id = :tenant AND id = :id
                """
            ),
            {"tenant": str(tenant_id), "id": str(person_id)},
        ).first()
        reason: str | None = None
        if person is None:
            reason = "下载用户不存在"
        else:
            state, valid_from, valid_to = person
            if state != "active":
                reason = "下载用户已停用"
            elif valid_from > now or (valid_to is not None and valid_to <= now):
                reason = "下载用户授权不在有效期内"
            else:
                scope = load_scope(
                    session, tenant_id=tenant_id, person_id=person_id, org_id=org_id
                )
                if not scope.allows("files.download"):
                    reason = "文件下载权限已撤销"
        if reason is None:
            file_row = session.execute(
                text(
                    """
                    SELECT id, org_id FROM gov.file_ref
                    WHERE tenant_id = :tenant AND id = :id
                    """
                ),
                {"tenant": str(tenant_id), "id": str(file_id)},
            ).first()
            if file_row is None or file_row[1] != org_id:
                reason = "文件不存在或不可见"
            elif not is_file_scanned(session, tenant_id=tenant_id, file_id=file_id):
                reason = "文件尚未通过安全扫描"

    if reason is not None:
        audit_denied(
            tenant_id=tenant_id,
            actor_id=person_id,
            operation="files.download",
            object_key=f"file:{file_id}",
            reason=reason,
            trace=trace,
        )
        if reason == "文件不存在或不可见":
            raise DomainError(404, "NOT_VISIBLE", reason)
        if reason == "文件尚未通过安全扫描":
            raise DomainError(422, "RULE_FAILED", reason)
        raise DomainError(403, "DENIED", reason)

    store = LocalObjectStore()
    meta = store.read_metadata(file_id)
    data = store.get_bytes(file_id)
    if meta is None or data is None:
        raise DomainError(404, "NOT_VISIBLE", "文件内容不存在")
    filename = quote(str(meta.get("name", "download")))
    return Response(
        content=data,
        media_type=str(meta.get("media_type", "application/octet-stream")),
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"},
    )
