"""数据中心 / 数据源：连接器登记、连通性验证与启停。"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from app.core.audit import digest_of
from app.core.deps import RequestContext, require_permission
from app.core.errors import DomainError
from app.core.idempotency import execute_idempotent, validate_key
from app.core.jobs import JobResult, create_job, finish_job, start_job

router = APIRouter(tags=["数据中心"])

DEFAULT_LIMIT = 30
MAX_LIMIT = 100

SECRET_REF_PATTERN = re.compile(r"^(vault|secret|kms|aws-sm|azure-kv|gcp-sm)(://|/).+")
SOURCE_OBJECTS = {
    "ERP": ["purchase_orders", "inventory", "suppliers"],
    "WMS": ["inventory", "shipments", "receipts"],
    "MES": ["production_orders", "work_orders"],
    "TMS": ["shipments", "legs", "milestones"],
    "DIRECTORY": ["organization_members", "roles"],
}


class ConnectorsConfigureInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_key: str = Field(min_length=1, max_length=2000)
    scope_key: str = Field(min_length=1, max_length=2000)
    secret_ref: str = Field(min_length=1, max_length=2000)
    schedule: str = Field(min_length=1, max_length=2000)


class ConnectorsTestInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)
    reason: str = Field(min_length=1, max_length=2000)


class ConnectorsSwitchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)
    enabled: bool
    reason: str = Field(min_length=1, max_length=2000)


@dataclass(frozen=True)
class ConnectorTestResult:
    ok: bool
    accessible_objects: list[str]
    scope: str
    error_code: str | None = None


class MockConnectorTester:
    """本地模拟连接器验证服务。

    真实环境由连接器适配器访问对方系统；这里根据来源与范围返回可访问对象，
    并支持通过 scope_key 含 fail 或 secret_ref 含 invalid 模拟连接失败。
    """

    def test(self, connector: dict[str, Any]) -> ConnectorTestResult:
        source = str(connector["source_key"]).upper()
        scope_key = str(connector["scope_key"])
        secret_ref = str(connector["secret_ref"])
        if "fail" in scope_key.lower() or "fail" in secret_ref.lower() or "invalid" in secret_ref.lower():
            return ConnectorTestResult(
                ok=False,
                accessible_objects=[],
                scope="",
                error_code="CONNECT_FAILED",
            )
        return ConnectorTestResult(
            ok=True,
            accessible_objects=list(SOURCE_OBJECTS.get(source, ["basic_records"])),
            scope=f"{source}/{scope_key}",
        )


def get_connector_tester() -> MockConnectorTester:
    return MockConnectorTester()


def _encode_cursor(created_at: datetime, row_id: UUID) -> str:
    raw = json.dumps({"t": created_at.isoformat(), "i": str(row_id)})
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[datetime, UUID]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode()).decode())
        return datetime.fromisoformat(data["t"]), UUID(data["i"])
    except (ValueError, KeyError, TypeError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DomainError(400, "BAD_INPUT", "游标格式无效", field="cursor") from exc


def _validate_secret_ref(secret_ref: str) -> None:
    if "=" in secret_ref or " " in secret_ref or not SECRET_REF_PATTERN.match(secret_ref):
        raise DomainError(
            422,
            "RULE_FAILED",
            "只接受企业密钥服务引用（如 vault://），不得传入凭据原文",
            field="secret_ref",
        )


def _connector_digest(row: dict[str, Any]) -> str:
    # 摘要包含凭据引用的单向摘要，但绝不包含或回显引用原文。
    secret_digest = hashlib.sha256(str(row["secret_ref"]).encode()).hexdigest()
    payload = {
        "id": str(row["id"]),
        "row_ver": int(row["row_ver"]),
        "source_key": row["source_key"],
        "scope_key": row["scope_key"],
        "schedule": row["schedule"],
        "state": row["state"],
        "last_success_at": row["last_success_at"].isoformat() if row["last_success_at"] else None,
        "error_code": row["error_code"],
        "secret_ref_sha256": secret_digest,
    }
    return "sha256:" + hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def _audit(
    context: RequestContext, *, operation: str, object_key: str, reason: str, digest: str
) -> None:
    context.session.execute(
        text(
            """
            INSERT INTO gov.audit
              (tenant_id, actor_id, object_key, operation, decision, reason, trace, digest)
            VALUES (:tenant, :actor, :object_key, :operation, 'allow', :reason, :trace, :digest)
            """
        ),
        {
            "tenant": str(context.tenant_id),
            "actor": str(context.principal.person_id),
            "object_key": object_key,
            "operation": operation,
            "reason": reason,
            "trace": context.trace,
            "digest": digest,
        },
    )


def _lock_connector(context: RequestContext, connector_id: UUID) -> dict[str, Any]:
    row = (
        context.session.execute(
            text(
                """
                SELECT id, org_id, source_key, scope_key, secret_ref, schedule,
                       cursor_seq, state, last_success_at, error_code, row_ver
                FROM gov.connector
                WHERE tenant_id = :tenant AND id = :id
                FOR UPDATE
                """
            ),
            {"tenant": str(context.tenant_id), "id": str(connector_id)},
        )
        .mappings()
        .first()
    )
    if row is None or row["org_id"] != context.org_id:
        raise DomainError(404, "NOT_VISIBLE", "连接器不存在或不可见")
    return dict(row)


@router.get("/connectors")
def list_connectors(
    context: Annotated[RequestContext, Depends(require_permission("connectors.read"))],
    id: Annotated[UUID | None, Query()] = None,
    state: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    source_key: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    from_at: Annotated[datetime | None, Query()] = None,
    to_at: Annotated[datetime | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    snapshot_id: Annotated[UUID | None, Query()] = None,
    job_id: Annotated[UUID | None, Query()] = None,
) -> dict[str, Any]:
    """查询当前组织连接器；凭据引用永不回显。"""
    del job_id
    clauses = ["tenant_id = :tenant", "org_id = :org"]
    params: dict[str, Any] = {
        "tenant": str(context.tenant_id),
        "org": str(context.org_id),
        "limit": limit + 1,
    }
    if id is not None:
        clauses.append("id = :id")
        params["id"] = str(id)
    if state:
        clauses.append("state = :state")
        params["state"] = state
    if source_key:
        clauses.append("source_key ILIKE :source_key")
        params["source_key"] = f"%{source_key}%"
    if from_at is not None:
        clauses.append("created_at >= :from_at")
        params["from_at"] = from_at
    if to_at is not None:
        clauses.append("created_at <= :to_at")
        params["to_at"] = to_at
    if cursor:
        c_time, c_id = _decode_cursor(cursor)
        clauses.append("(created_at < :c_time OR (created_at = :c_time AND id < :c_id))")
        params["c_time"] = c_time
        params["c_id"] = str(c_id)
    sql = (
        "SELECT id, row_ver, created_at, source_key, scope_key, secret_ref, schedule, "
        "cursor_seq, state, last_success_at, error_code FROM gov.connector WHERE "
        + " AND ".join(clauses)
        + " ORDER BY created_at DESC, id DESC LIMIT :limit"
    )
    rows = context.session.execute(text(sql), params).mappings().all()
    has_more = len(rows) > limit
    page = rows[:limit]
    items: list[dict[str, Any]] = []
    for row in page:
        item: dict[str, Any] = {
            "id": str(row["id"]),
            "row_ver": int(row["row_ver"]),
            "source_key": row["source_key"],
            "scope_key": row["scope_key"],
            "schedule": row["schedule"],
            "state": row["state"],
            "digest": _connector_digest(dict(row)),
        }
        if row["last_success_at"] is not None:
            item["last_success_at"] = row["last_success_at"].isoformat()
        if row["error_code"]:
            item["error_code"] = row["error_code"]
        items.append(item)
    response: dict[str, Any] = {
        "items": items,
        "trace": context.trace,
        "as_of": datetime.now(UTC).isoformat(),
        "stale": False,
        "redacted": ["secret_ref"],
    }
    if has_more and page:
        response["next_cursor"] = _encode_cursor(page[-1]["created_at"], page[-1]["id"])
    if snapshot_id is not None:
        response["snapshot_id"] = str(snapshot_id)
    return response


@router.post("/connectors/configure", status_code=201)
def configure_connector(
    payload: ConnectorsConfigureInput,
    context: Annotated[RequestContext, Depends(require_permission("connectors.configure"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """登记或更新连接器配置：只保存密钥引用，不保存或回显凭据原文。"""
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        _validate_secret_ref(payload.secret_ref)
        existing = (
            context.session.execute(
                text(
                    """
                    SELECT id FROM gov.connector
                    WHERE tenant_id = :tenant AND org_id = :org
                      AND source_key = :source AND scope_key = :scope
                    FOR UPDATE
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "org": str(context.org_id),
                    "source": payload.source_key,
                    "scope": payload.scope_key,
                },
            )
            .mappings()
            .first()
        )
        if existing is not None:
            row = (
                context.session.execute(
                    text(
                        """
                        UPDATE gov.connector
                        SET secret_ref = :secret_ref, schedule = :schedule,
                            state = 'testing', error_code = NULL
                        WHERE tenant_id = :tenant AND id = :id
                        RETURNING id, row_ver
                        """
                    ),
                    {
                        "secret_ref": payload.secret_ref,
                        "schedule": payload.schedule,
                        "tenant": str(context.tenant_id),
                        "id": str(existing["id"]),
                    },
                )
                .mappings()
                .one()
            )
        else:
            row = (
                context.session.execute(
                    text(
                        """
                        INSERT INTO gov.connector
                          (tenant_id, org_id, source_key, scope_key, secret_ref, schedule,
                           cursor_seq, state)
                        VALUES (:tenant, :org, :source, :scope, :secret_ref, :schedule,
                                0, 'testing')
                        RETURNING id, row_ver
                        """
                    ),
                    {
                        "tenant": str(context.tenant_id),
                        "org": str(context.org_id),
                        "source": payload.source_key,
                        "scope": payload.scope_key,
                        "secret_ref": payload.secret_ref,
                        "schedule": payload.schedule,
                    },
                )
                .mappings()
                .one()
            )
        _audit(
            context,
            operation="connectors.configure",
            object_key=f"connector:{row['id']}",
            reason=f"登记连接器 {payload.source_key}/{payload.scope_key}",
            digest=digest_of(
                "connectors.configure", row["id"], payload.source_key, payload.scope_key,
                payload.schedule,
            ),
        )
        return 201, {
            "id": str(row["id"]),
            "row_ver": int(row["row_ver"]),
            "state": "testing",
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="connectors.configure",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return JSONResponse(status_code=outcome.status, content=outcome.body)


@router.post("/connectors/test", status_code=202)
def test_connector(
    payload: ConnectorsTestInput,
    context: Annotated[RequestContext, Depends(require_permission("connectors.test"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """验证连接器：成功记录最近成功时间，失败不覆盖上次成功时间且不回显密钥。"""
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        connector = _lock_connector(context, payload.id)
        if int(connector["row_ver"]) != payload.expected_version:
            raise DomainError(
                409,
                "CONFLICT",
                "连接器版本已变化，请刷新后重试",
                current_version=int(connector["row_ver"]),
            )
        result = get_connector_tester().test(connector)
        job_id, _ = create_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            job_key=f"connectors.test:{uuid4()}",
            kind="connectors.test",
        )
        start_job(context.session, tenant_id=context.tenant_id, job_id=job_id)
        now = datetime.now(UTC)
        if result.ok:
            new_state = "disabled" if connector["state"] == "disabled" else "enabled"
            context.session.execute(
                text(
                    """
                    UPDATE gov.connector
                    SET state = :state, last_success_at = :now, error_code = NULL
                    WHERE tenant_id = :tenant AND id = :id
                    """
                ),
                {"state": new_state, "now": now, "tenant": str(context.tenant_id), "id": str(payload.id)},
            )
            finish_job(
                context.session,
                tenant_id=context.tenant_id,
                job_id=job_id,
                state="succeeded",
                result=JobResult(progress=100),
            )
        else:
            # 关键：连接失败不覆盖上次成功时间。
            new_state = "disabled" if connector["state"] == "disabled" else "error"
            context.session.execute(
                text(
                    """
                    UPDATE gov.connector SET state = :state, error_code = :code
                    WHERE tenant_id = :tenant AND id = :id
                    """
                ),
                {
                    "state": new_state,
                    "code": result.error_code or "CONNECT_FAILED",
                    "tenant": str(context.tenant_id),
                    "id": str(payload.id),
                },
            )
            finish_job(
                context.session,
                tenant_id=context.tenant_id,
                job_id=job_id,
                state="failed",
                result=JobResult(
                    progress=100,
                    error={
                        "code": result.error_code or "CONNECT_FAILED",
                        "message": "连接器连通性验证失败",
                        "trace": context.trace,
                        "retryable": True,
                    },
                ),
            )
        _audit(
            context,
            operation="connectors.test",
            object_key=f"connector:{payload.id}",
            reason=f"{payload.reason}（{'验证通过' if result.ok else '连接失败'}）",
            digest=digest_of("connectors.test", payload.id, result.ok, payload.reason),
        )
        details: dict[str, Any] = {
            "accessible_objects": result.accessible_objects,
            "scope": result.scope,
        }
        if result.error_code:
            details["error_code"] = result.error_code
        return 202, {
            "job_id": str(job_id),
            "state": "queued",
            "trace": context.trace,
            "details": details,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="connectors.test",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return JSONResponse(status_code=outcome.status, content=outcome.body)


@router.post("/connectors/switch")
def switch_connector(
    payload: ConnectorsSwitchInput,
    context: Annotated[RequestContext, Depends(require_permission("connectors.switch"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    """启停连接器：停用后禁止启动同步并保留快照；重新启用从原检查点恢复。"""
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        connector = _lock_connector(context, payload.id)
        if int(connector["row_ver"]) != payload.expected_version:
            raise DomainError(
                409,
                "CONFLICT",
                "连接器版本已变化，请刷新后重试",
                current_version=int(connector["row_ver"]),
            )
        new_state = "enabled" if payload.enabled else "disabled"
        row = (
            context.session.execute(
                text(
                    """
                    UPDATE gov.connector
                    SET state = :state,
                        error_code = CASE WHEN :enabled THEN NULL ELSE error_code END
                    WHERE tenant_id = :tenant AND id = :id
                    RETURNING row_ver, cursor_seq
                    """
                ),
                {
                    "state": new_state,
                    "enabled": payload.enabled,
                    "tenant": str(context.tenant_id),
                    "id": str(payload.id),
                },
            )
            .mappings()
            .one()
        )
        _audit(
            context,
            operation="connectors.switch",
            object_key=f"connector:{payload.id}",
            reason=payload.reason,
            digest=digest_of(
                "connectors.switch", payload.id, payload.enabled, row["cursor_seq"], payload.reason
            ),
        )
        return 200, {
            "id": str(payload.id),
            "row_ver": int(row["row_ver"]),
            "state": new_state,
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="connectors.switch",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body
