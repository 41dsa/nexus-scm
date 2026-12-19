"""系统管理 / 用户管理接口：同步、调岗、禁用与任务交接。"""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import UTC, datetime, timedelta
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
from app.modules.gov.directory import get_directory_provider

router = APIRouter(tags=["系统管理"])

DEFAULT_LIMIT = 30
MAX_LIMIT = 100


class UsersSyncInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    connector_id: UUID


class UsersTransferInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)
    org_id: UUID
    valid_from: datetime


class UsersDisableInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)
    reason: str = Field(min_length=1, max_length=2000)


class UsersHandoverInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)
    owner_id: UUID
    reason: str = Field(min_length=1, max_length=2000)


def _encode_cursor(last_id: UUID) -> str:
    return base64.urlsafe_b64encode(f"v1:{last_id}".encode()).decode().rstrip("=")


def _decode_cursor(cursor: str) -> UUID:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        raw = base64.urlsafe_b64decode(padded.encode()).decode()
        prefix, _, value = raw.partition(":")
        if prefix != "v1":
            raise ValueError
        return UUID(value)
    except (ValueError, UnicodeDecodeError) as exc:
        raise DomainError(400, "BAD_INPUT", "游标格式无效", field="cursor") from exc


def _digest_person(row: dict[str, Any], org_ids: list[str]) -> str:
    payload = {
        "id": str(row["id"]),
        "identity_key": row["identity_key"],
        "state": row["state"],
        "valid_from": row["valid_from"].isoformat(),
        "valid_to": row["valid_to"].isoformat() if row["valid_to"] else None,
        "org_ids": sorted(org_ids),
        "row_ver": int(row["row_ver"]),
    }
    return "sha256:" + hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def _person_org_ids(conn: Any, tenant_id: UUID, person_id: UUID) -> list[str]:
    rows = conn.execute(
        text(
            """
            SELECT DISTINCT org_id FROM gov.role_grant
            WHERE tenant_id = :tenant AND person_id = :person
            ORDER BY org_id
            """
        ),
        {"tenant": str(tenant_id), "person": str(person_id)},
    ).scalars().all()
    return [str(o) for o in rows]


def _lock_person(conn: Any, tenant_id: UUID, person_id: UUID) -> dict[str, Any]:
    row = (
        conn.execute(
            text(
                """
                SELECT id, identity_key, state, valid_from, valid_to, row_ver
                FROM gov.person
                WHERE tenant_id = :tenant AND id = :id
                FOR UPDATE
                """
            ),
            {"tenant": str(tenant_id), "id": str(person_id)},
        )
        .mappings()
        .first()
    )
    if row is None:
        raise DomainError(404, "NOT_VISIBLE", "用户不存在或不可见")
    return dict(row)


def _check_version(expected: int, actual: int) -> None:
    if expected != actual:
        raise DomainError(409, "CONFLICT", "用户版本已变化，请刷新后重试", current_version=actual)


def _touch_person(conn: Any, tenant_id: UUID, person_id: UUID) -> int:
    """通过更新触发 gov.bump 递增 row_ver，返回新版本。"""
    new_ver = conn.execute(
        text(
            """
            UPDATE gov.person SET valid_from = valid_from
            WHERE tenant_id = :tenant AND id = :id
            RETURNING row_ver
            """
        ),
        {"tenant": str(tenant_id), "id": str(person_id)},
    ).scalar_one()
    return int(new_ver)


def _audit(
    conn: Any,
    context: RequestContext,
    *,
    operation: str,
    object_key: str,
    reason: str,
    digest: str,
) -> None:
    conn.execute(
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


@router.get("/users")
def list_users(
    context: Annotated[RequestContext, Depends(require_permission("users.read"))],
    id: Annotated[UUID | None, Query()] = None,
    identity_key: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    state: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    from_at: Annotated[datetime | None, Query()] = None,
    to_at: Annotated[datetime | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    snapshot_id: Annotated[UUID | None, Query()] = None,
    job_id: Annotated[UUID | None, Query()] = None,
) -> dict[str, Any]:
    """分页查询人员名册。"""
    del job_id
    after = _decode_cursor(cursor) if cursor else None
    clauses = ["tenant_id = :tenant"]
    params: dict[str, Any] = {"tenant": str(context.tenant_id), "limit": limit + 1}
    if id is not None:
        clauses.append("id = :id")
        params["id"] = str(id)
    if identity_key:
        clauses.append("identity_key ILIKE :identity_key")
        params["identity_key"] = f"%{identity_key}%"
    if state:
        clauses.append("state = :state")
        params["state"] = state
    if from_at is not None:
        clauses.append("valid_from >= :from_at")
        params["from_at"] = from_at
    if to_at is not None:
        clauses.append("valid_from <= :to_at")
        params["to_at"] = to_at
    if after is not None:
        clauses.append("id > :after")
        params["after"] = str(after)
    sql = (
        "SELECT id, identity_key, state, valid_from, valid_to, row_ver "
        "FROM gov.person WHERE " + " AND ".join(clauses) + " ORDER BY id LIMIT :limit"
    )
    rows = context.session.execute(text(sql), params).mappings().all()
    has_more = len(rows) > limit
    page = rows[:limit]

    items: list[dict[str, Any]] = []
    for row in page:
        org_ids = _person_org_ids(context.session, context.tenant_id, row["id"])
        item: dict[str, Any] = {
            "id": str(row["id"]),
            "row_ver": int(row["row_ver"]),
            "identity_key": row["identity_key"],
            "state": row["state"],
            "valid_from": row["valid_from"].isoformat(),
            "org_ids": org_ids,
            "digest": _digest_person(dict(row), org_ids),
        }
        if row["valid_to"] is not None:
            item["valid_to"] = row["valid_to"].isoformat()
        items.append(item)

    response: dict[str, Any] = {
        "items": items,
        "trace": context.trace,
        "as_of": datetime.now(UTC).isoformat(),
        "stale": False,
        "redacted": [],
    }
    if has_more and page:
        response["next_cursor"] = _encode_cursor(page[-1]["id"])
    if snapshot_id is not None:
        response["snapshot_id"] = str(snapshot_id)
    return response


@router.post("/users/sync", status_code=202)
def sync_users(
    payload: UsersSyncInput,
    context: Annotated[RequestContext, Depends(require_permission("users.sync"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """按身份目录唯一标识同步新成员并建立账号。"""
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        connector = (
            context.session.execute(
                text(
                    """
                    SELECT id, org_id, source_key, scope_key, cursor_seq
                    FROM gov.connector
                    WHERE tenant_id = :tenant AND id = :id
                    """
                ),
                {"tenant": str(context.tenant_id), "id": str(payload.connector_id)},
            )
            .mappings()
            .first()
        )
        if connector is None or connector["org_id"] != context.org_id:
            raise DomainError(404, "NOT_VISIBLE", "连接器不存在或不可见")

        job_id, _ = create_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            job_key=f"users.sync:{uuid4()}",
            kind="users.sync",
        )
        start_job(context.session, tenant_id=context.tenant_id, job_id=job_id)
        members = get_directory_provider().fetch(dict(connector))
        created_ids: list[UUID] = []
        for member in members:
            new_person = context.session.execute(
                text(
                    """
                    INSERT INTO gov.person
                      (tenant_id, identity_key, state, valid_from, valid_to)
                    VALUES (:tenant, :key, :state, :vf, :vt)
                    ON CONFLICT (tenant_id, identity_key) DO NOTHING
                    RETURNING id
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "key": member.identity_key,
                    "state": member.state,
                    "vf": member.valid_from,
                    "vt": member.valid_to,
                },
            ).scalar_one_or_none()
            if new_person is None:
                continue
            created_ids.append(new_person)
            context.session.execute(
                text(
                    """
                    INSERT INTO gov.role_grant
                      (tenant_id, person_id, org_id, role_code, actions, fields, valid_from, valid_to)
                    VALUES (:tenant, :person, :org, :role, CAST(:actions AS jsonb),
                            CAST(:fields AS jsonb), :vf, :vt)
                    ON CONFLICT (tenant_id, person_id, org_id, role_code, valid_from) DO NOTHING
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "person": str(new_person),
                    "org": str(member.org_id),
                    "role": member.role_code,
                    "actions": json.dumps(list(member.actions)),
                    "fields": json.dumps(list(member.fields)),
                    "vf": member.valid_from,
                    "vt": member.valid_to,
                },
            )
        finish_job(
            context.session,
            tenant_id=context.tenant_id,
            job_id=job_id,
            state="succeeded",
            result=JobResult(result_ids=created_ids, progress=100),
        )
        _audit(
            context.session,
            context,
            operation="users.sync",
            object_key=f"connector:{payload.connector_id}",
            reason=f"同步身份目录成员，新增 {len(created_ids)} 人",
            digest=digest_of("users.sync", payload.connector_id, len(created_ids)),
        )
        return 202, {"job_id": str(job_id), "state": "queued", "trace": context.trace}

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="users.sync",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return JSONResponse(status_code=outcome.status, content=outcome.body)


@router.post("/users/transfer")
def transfer_user(
    payload: UsersTransferInput,
    context: Annotated[RequestContext, Depends(require_permission("users.transfer"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    """调岗生效：撤销旧授权，并在目标组织授予原岗位。"""
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        person = _lock_person(context.session, context.tenant_id, payload.id)
        _check_version(payload.expected_version, int(person["row_ver"]))
        if person["state"] != "active":
            raise DomainError(422, "RULE_FAILED", "已停用用户不能调岗")

        target_org = context.session.execute(
            text(
                """
                SELECT id, code FROM gov.org
                WHERE tenant_id = :tenant AND id = :id
                  AND valid_from <= clock_timestamp()
                  AND (valid_to IS NULL OR valid_to > clock_timestamp())
                """
            ),
            {"tenant": str(context.tenant_id), "id": str(payload.org_id)},
        ).first()
        if target_org is None:
            raise DomainError(422, "RULE_FAILED", "目标组织不存在或已失效")

        # 读取待迁移的有效授权（仅取当前组织范围内，防止跨组织越权搬运）。
        source_grants = (
            context.session.execute(
                text(
                    """
                    SELECT role_code, actions, fields, valid_from, valid_to
                    FROM gov.role_grant
                    WHERE tenant_id = :tenant AND person_id = :person
                      AND org_id = :org
                      AND (valid_to IS NULL OR valid_to > :vf)
                    ORDER BY valid_from
                    FOR UPDATE
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "person": str(payload.id),
                    "org": str(context.org_id),
                    "vf": payload.valid_from,
                },
            )
            .mappings()
            .all()
        )
        if not source_grants:
            raise DomainError(422, "RULE_FAILED", "用户在源组织没有可迁移的岗位授权")

        effective_from = payload.valid_from
        if effective_from.tzinfo is None:
            raise DomainError(400, "BAD_INPUT", "valid_from 必须包含时区", field="valid_from")

        # 撤销旧授权：将当前组织下的有效授权在生效时刻截止，保留历史。
        for grant in source_grants:
            cut = max(effective_from, grant["valid_from"] + timedelta(microseconds=1))
            context.session.execute(
                text(
                    """
                    UPDATE gov.role_grant
                    SET valid_to = :cut
                    WHERE tenant_id = :tenant AND person_id = :person AND org_id = :org
                      AND role_code = :role AND valid_from = :vf
                      AND (valid_to IS NULL OR valid_to > :cut)
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "person": str(payload.id),
                    "org": str(context.org_id),
                    "role": grant["role_code"],
                    "vf": grant["valid_from"],
                    "cut": cut,
                },
            )
            context.session.execute(
                text(
                    """
                    INSERT INTO gov.role_grant
                      (tenant_id, person_id, org_id, role_code, actions, fields, valid_from, valid_to)
                    VALUES (:tenant, :person, :org, :role, CAST(:actions AS jsonb),
                            CAST(:fields AS jsonb), :vf, :vt)
                    ON CONFLICT (tenant_id, person_id, org_id, role_code, valid_from) DO NOTHING
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "person": str(payload.id),
                    "org": str(payload.org_id),
                    "role": grant["role_code"],
                    "actions": json.dumps(grant["actions"]),
                    "fields": json.dumps(grant["fields"]),
                    "vf": cut,
                    "vt": grant["valid_to"] if grant["valid_to"] and grant["valid_to"] > cut else None,
                },
            )

        new_ver = _touch_person(context.session, context.tenant_id, payload.id)
        _audit(
            context.session,
            context,
            operation="users.transfer",
            object_key=f"person:{payload.id}",
            reason=f"调岗至组织 {payload.org_id}",
            digest=digest_of("users.transfer", payload.id, payload.org_id, payload.valid_from),
        )
        return 200, {
            "id": str(payload.id),
            "row_ver": new_ver,
            "state": person["state"],
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="users.transfer",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.post("/users/disable")
def disable_user(
    payload: UsersDisableInput,
    context: Annotated[RequestContext, Depends(require_permission("users.disable"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    """禁用成员：下一次会话请求与下载授权即被拒绝。"""
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        person = _lock_person(context.session, context.tenant_id, payload.id)
        _check_version(payload.expected_version, int(person["row_ver"]))
        if person["state"] == "disabled":
            return 200, {
                "id": str(payload.id),
                "row_ver": int(person["row_ver"]),
                "state": "disabled",
                "trace": context.trace,
            }

        now = datetime.now(UTC)
        new_ver = int(
            context.session.execute(
                text(
                    """
                    UPDATE gov.person SET state = 'disabled'
                    WHERE tenant_id = :tenant AND id = :id
                    RETURNING row_ver
                    """
                ),
                {"tenant": str(context.tenant_id), "id": str(payload.id)},
            ).scalar_one()
        )
        # 有效授权同时在当前时刻截止，撤权立即生效。
        context.session.execute(
            text(
                """
                UPDATE gov.role_grant
                SET valid_to = :now
                WHERE tenant_id = :tenant AND person_id = :person
                  AND (valid_to IS NULL OR valid_to > :now)
                  AND valid_from < :now
                """
            ),
            {"tenant": str(context.tenant_id), "person": str(payload.id), "now": now},
        )
        _audit(
            context.session,
            context,
            operation="users.disable",
            object_key=f"person:{payload.id}",
            reason=payload.reason,
            digest=digest_of("users.disable", payload.id, payload.reason),
        )
        return 200, {
            "id": str(payload.id),
            "row_ver": new_ver,
            "state": "disabled",
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="users.disable",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.post("/users/handover", status_code=202)
def handover_user_tasks(
    payload: UsersHandoverInput,
    context: Annotated[RequestContext, Depends(require_permission("users.handover"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """离岗任务交接：转给接手人，原责任人和处理时限留痕不变。"""
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        person = _lock_person(context.session, context.tenant_id, payload.id)
        _check_version(payload.expected_version, int(person["row_ver"]))
        if payload.owner_id == payload.id:
            raise DomainError(422, "RULE_FAILED", "不能将任务交接给本人")
        target = context.session.execute(
            text(
                "SELECT id, state FROM gov.person WHERE tenant_id = :tenant AND id = :id"
            ),
            {"tenant": str(context.tenant_id), "id": str(payload.owner_id)},
        ).first()
        if target is None or target[1] != "active":
            raise DomainError(422, "RULE_FAILED", "接手人不存在或已停用")

        job_id, _ = create_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            job_key=f"users.handover:{uuid4()}",
            kind="users.handover",
        )
        start_job(context.session, tenant_id=context.tenant_id, job_id=job_id)
        tasks = (
            context.session.execute(
                text(
                    """
                    SELECT id, due_at FROM risk.task
                    WHERE tenant_id = :tenant AND owner_id = :owner
                      AND state NOT IN ('closed', 'cancelled', 'done', 'completed')
                    FOR UPDATE
                    """
                ),
                {"tenant": str(context.tenant_id), "owner": str(payload.id)},
            )
            .mappings()
            .all()
        )
        now = datetime.now(UTC)
        moved: list[UUID] = []
        for task in tasks:
            # 只改责任人，截止时间保持不变。
            context.session.execute(
                text(
                    """
                    UPDATE risk.task SET owner_id = :new_owner
                    WHERE tenant_id = :tenant AND id = :id
                    """
                ),
                {
                    "new_owner": str(payload.owner_id),
                    "tenant": str(context.tenant_id),
                    "id": str(task["id"]),
                },
            )
            context.session.execute(
                text(
                    """
                    INSERT INTO risk.timeline
                      (tenant_id, task_id, actor_id, event_type, reason, occurred_at)
                    VALUES (:tenant, :task, :actor, 'handover', :reason, :at)
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "task": str(task["id"]),
                    "actor": str(context.principal.person_id),
                    "reason": (
                        f"{payload.reason}（原责任人 {payload.id}，"
                        f"原处理时限 {task['due_at'].isoformat()}）"
                    ),
                    "at": now,
                },
            )
            moved.append(task["id"])

        new_ver = _touch_person(context.session, context.tenant_id, payload.id)
        del new_ver
        finish_job(
            context.session,
            tenant_id=context.tenant_id,
            job_id=job_id,
            state="succeeded",
            result=JobResult(result_ids=moved, progress=100),
        )
        _audit(
            context.session,
            context,
            operation="users.handover",
            object_key=f"person:{payload.id}",
            reason=payload.reason,
            digest=digest_of("users.handover", payload.id, payload.owner_id, payload.reason),
        )
        return 202, {"job_id": str(job_id), "state": "queued", "trace": context.trace}

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="users.handover",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return JSONResponse(status_code=outcome.status, content=outcome.body)
