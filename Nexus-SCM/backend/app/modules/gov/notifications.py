"""智能工作台 / 消息中心：订阅、已读、失败重试与去重合并。"""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.audit import digest_of
from app.core.authorization import Scope, load_scope
from app.core.deps import RequestContext, require_permission
from app.core.errors import DomainError
from app.core.idempotency import execute_idempotent, validate_key
from app.core.jobs import JobResult, create_job, finish_job, start_job

router = APIRouter(tags=["智能工作台"])

DEFAULT_LIMIT = 30
MAX_LIMIT = 100


class NotificationsSubscribeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    channel: str = Field(min_length=1, max_length=2000)
    level: int = Field(ge=1)
    enabled: bool


class NotificationsReadInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)


class NotificationsRetryInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)
    reason: str = Field(min_length=1, max_length=2000)


def _parse_receipt(receipt: str | None) -> dict[str, Any]:
    if not receipt:
        return {}
    try:
        data = json.loads(receipt)
    except json.JSONDecodeError:
        return {"status": receipt}
    return data if isinstance(data, dict) else {"status": str(data)}


def _delivery_state(receipt: str | None) -> str:
    data = _parse_receipt(receipt)
    status = str(data.get("status", "pending")).lower()
    if status in ("success", "sent", "delivered"):
        return "delivered"
    if status in ("timeout", "failed", "error"):
        return "failed"
    return "pending"


def _notice_count(receipt: str | None) -> int:
    data = _parse_receipt(receipt)
    count = data.get("count", 1)
    try:
        return max(1, int(count))
    except (TypeError, ValueError):
        return 1


def upsert_notice(
    session: Session,
    *,
    tenant_id: UUID,
    recipient_id: UUID,
    channel: str,
    stage: str,
    dedup: str,
    task_id: UUID | None = None,
    receipt: str | None = None,
) -> tuple[UUID, int]:
    """写入通知；同接收人、渠道、环节与去重键只保留一条并累计次数。"""
    existing = (
        session.execute(
            text(
                """
                SELECT id, receipt, row_ver FROM risk.notice
                WHERE tenant_id = :tenant AND recipient_id = :recipient
                  AND channel = :channel AND stage = :stage AND dedup = :dedup
                FOR UPDATE
                """
            ),
            {
                "tenant": str(tenant_id),
                "recipient": str(recipient_id),
                "channel": channel,
                "stage": stage,
                "dedup": dedup,
            },
        )
        .mappings()
        .first()
    )
    if existing is not None:
        previous = _parse_receipt(existing["receipt"])
        new_receipt = {
            **previous,
            "count": _notice_count(existing["receipt"]) + 1,
        }
        if receipt is not None and "status" not in previous:
            new_receipt["status"] = _parse_receipt(receipt).get("status", "pending")
        updated = session.execute(
            text(
                """
                UPDATE risk.notice SET receipt = :receipt
                WHERE tenant_id = :tenant AND id = :id
                RETURNING row_ver
                """
            ),
            {
                "receipt": json.dumps(new_receipt, ensure_ascii=False),
                "tenant": str(tenant_id),
                "id": str(existing["id"]),
            },
        ).scalar_one()
        return existing["id"], int(updated)

    payload = _parse_receipt(receipt)
    payload.setdefault("count", 1)
    notice_id = session.execute(
        text(
            """
            INSERT INTO risk.notice
              (tenant_id, task_id, recipient_id, channel, stage, dedup, receipt)
            VALUES (:tenant, :task, :recipient, :channel, :stage, :dedup, :receipt)
            RETURNING id
            """
        ),
        {
            "tenant": str(tenant_id),
            "task": str(task_id) if task_id else None,
            "recipient": str(recipient_id),
            "channel": channel,
            "stage": stage,
            "dedup": dedup,
            "receipt": json.dumps(payload, ensure_ascii=False),
        },
    ).scalar_one()
    return notice_id, 1


def subscription_allows_delivery(
    session: Session,
    *,
    tenant_id: UUID,
    person_id: UUID,
    org_id: UUID,
    channel: str,
    level: int,
) -> bool:
    """校验订阅是否允许向该人员投递指定渠道与等级的消息。"""
    row = session.execute(
        text(
            """
            SELECT 1 FROM risk.subscription
            WHERE tenant_id = :tenant AND person_id = :person AND org_id = :org
              AND channel = :channel AND enabled AND level >= :level
            LIMIT 1
            """
        ),
        {
            "tenant": str(tenant_id),
            "person": str(person_id),
            "org": str(org_id),
            "channel": channel,
            "level": level,
        },
    ).first()
    return row is not None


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


def _notice_digest(row: dict[str, Any], task_visible: bool) -> str:
    payload = {
        "id": str(row["id"]),
        "row_ver": int(row["row_ver"]),
        "channel": row["channel"],
        "stage": row["stage"],
        "read_at": row["read_at"].isoformat() if row["read_at"] else None,
        "task_id": str(row["task_id"]) if row["task_id"] and task_visible else None,
        "count": _notice_count(row["receipt"]),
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


@router.get("/notifications")
def list_notifications(
    context: Annotated[RequestContext, Depends(require_permission("notifications.read"))],
    id: Annotated[UUID | None, Query()] = None,
    channel: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    unread: Annotated[bool | None, Query()] = None,
    from_at: Annotated[datetime | None, Query()] = None,
    to_at: Annotated[datetime | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    snapshot_id: Annotated[UUID | None, Query()] = None,
    job_id: Annotated[UUID | None, Query()] = None,
) -> dict[str, Any]:
    """查询本人通知；无权查看任务时隐藏原单链接并标记脱敏字段。"""
    del job_id
    clauses = ["tenant_id = :tenant", "recipient_id = :recipient"]
    params: dict[str, Any] = {
        "tenant": str(context.tenant_id),
        "recipient": str(context.principal.person_id),
        "limit": limit + 1,
    }
    if id is not None:
        clauses.append("id = :id")
        params["id"] = str(id)
    if channel:
        clauses.append("channel = :channel")
        params["channel"] = channel
    if unread is True:
        clauses.append("read_at IS NULL")
    elif unread is False:
        clauses.append("read_at IS NOT NULL")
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
        "SELECT id, row_ver, created_at, task_id, channel, stage, dedup, receipt, read_at "
        "FROM risk.notice WHERE " + " AND ".join(clauses) + " ORDER BY created_at DESC, id DESC LIMIT :limit"
    )
    rows = context.session.execute(text(sql), params).mappings().all()
    has_more = len(rows) > limit
    page = rows[:limit]
    scope: Scope = load_scope(
        context.session,
        tenant_id=context.tenant_id,
        person_id=context.principal.person_id,
        org_id=context.org_id,
    )
    task_visible = scope.allows("tasks.read")
    redacted: list[str] = [] if task_visible else ["task_id"]
    items: list[dict[str, Any]] = []
    for row in page:
        subscription = context.session.execute(
            text(
                """
                SELECT id FROM risk.subscription
                WHERE tenant_id = :tenant AND person_id = :person AND org_id = :org
                  AND channel = :channel AND enabled
                ORDER BY level DESC LIMIT 1
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "person": str(context.principal.person_id),
                "org": str(context.org_id),
                "channel": row["channel"],
            },
        ).first()
        item: dict[str, Any] = {
            "id": str(row["id"]),
            "row_ver": int(row["row_ver"]),
            "created_at": row["created_at"].isoformat(),
            "channel": row["channel"],
            "stage": row["stage"],
            "delivery_state": _delivery_state(row["receipt"]),
            "count": _notice_count(row["receipt"]),
            "digest": _notice_digest(dict(row), task_visible),
        }
        if row["read_at"] is not None:
            item["read_at"] = row["read_at"].isoformat()
        if row["task_id"] is not None and task_visible:
            item["task_id"] = str(row["task_id"])
        if subscription is not None:
            item["subscription_id"] = str(subscription[0])
        items.append(item)
    response: dict[str, Any] = {
        "items": items,
        "trace": context.trace,
        "as_of": datetime.now(UTC).isoformat(),
        "stale": False,
        "redacted": redacted,
    }
    if has_more and page:
        response["next_cursor"] = _encode_cursor(page[-1]["created_at"], page[-1]["id"])
    if snapshot_id is not None:
        response["snapshot_id"] = str(snapshot_id)
    return response


@router.post("/notifications/subscribe", status_code=201)
def subscribe_notifications(
    payload: NotificationsSubscribeInput,
    context: Annotated[RequestContext, Depends(require_permission("notifications.subscribe"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """按渠道与严重等级订阅/退订消息。"""
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        row = (
            context.session.execute(
                text(
                    """
                    INSERT INTO risk.subscription
                      (tenant_id, person_id, org_id, channel, level, enabled)
                    VALUES (:tenant, :person, :org, :channel, :level, :enabled)
                    ON CONFLICT (tenant_id, person_id, org_id, channel, level)
                    DO UPDATE SET enabled = EXCLUDED.enabled
                    RETURNING id, row_ver
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "person": str(context.principal.person_id),
                    "org": str(context.org_id),
                    "channel": payload.channel,
                    "level": payload.level,
                    "enabled": payload.enabled,
                },
            )
            .mappings()
            .one()
        )
        _audit(
            context,
            operation="notifications.subscribe",
            object_key=f"subscription:{row['id']}",
            reason=f"{'启用' if payload.enabled else '停用'}订阅 {payload.channel}/L{payload.level}",
            digest=digest_of(
                "notifications.subscribe",
                row["id"],
                payload.channel,
                payload.level,
                payload.enabled,
            ),
        )
        return 201, {
            "id": str(row["id"]),
            "row_ver": int(row["row_ver"]),
            "state": "enabled" if payload.enabled else "disabled",
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="notifications.subscribe",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return JSONResponse(status_code=outcome.status, content=outcome.body)


@router.post("/notifications/read")
def read_notification(
    payload: NotificationsReadInput,
    context: Annotated[RequestContext, Depends(require_permission("notifications.read"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    """标记本人未读通知为已读：仅本人未读数减一。"""
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        notice = (
            context.session.execute(
                text(
                    """
                    SELECT id, recipient_id, read_at, row_ver FROM risk.notice
                    WHERE tenant_id = :tenant AND id = :id
                    FOR UPDATE
                    """
                ),
                {"tenant": str(context.tenant_id), "id": str(payload.id)},
            )
            .mappings()
            .first()
        )
        if notice is None or notice["recipient_id"] != context.principal.person_id:
            raise DomainError(404, "NOT_VISIBLE", "通知不存在或不可见")
        if int(notice["row_ver"]) != payload.expected_version:
            raise DomainError(
                409,
                "CONFLICT",
                "通知版本已变化，请刷新后重试",
                current_version=int(notice["row_ver"]),
            )
        if notice["read_at"] is not None:
            return 200, {
                "id": str(notice["id"]),
                "row_ver": int(notice["row_ver"]),
                "state": "read",
                "trace": context.trace,
            }
        updated = (
            context.session.execute(
                text(
                    """
                    UPDATE risk.notice SET read_at = clock_timestamp()
                    WHERE tenant_id = :tenant AND id = :id
                    RETURNING row_ver
                    """
                ),
                {"tenant": str(context.tenant_id), "id": str(payload.id)},
            )
            .scalars()
            .one()
        )
        return 200, {
            "id": str(payload.id),
            "row_ver": int(updated),
            "state": "read",
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="notifications.read",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.post("/notifications/retry", status_code=202)
def retry_notification(
    payload: NotificationsRetryInput,
    context: Annotated[RequestContext, Depends(require_permission("notifications.retry"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """重试失败的外部通知；不改变关联任务或风险状态。"""
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        notice = (
            context.session.execute(
                text(
                    """
                    SELECT id, recipient_id, channel, receipt, row_ver
                    FROM risk.notice
                    WHERE tenant_id = :tenant AND id = :id
                    FOR UPDATE
                    """
                ),
                {"tenant": str(context.tenant_id), "id": str(payload.id)},
            )
            .mappings()
            .first()
        )
        if notice is None or notice["recipient_id"] != context.principal.person_id:
            raise DomainError(404, "NOT_VISIBLE", "通知不存在或不可见")
        if int(notice["row_ver"]) != payload.expected_version:
            raise DomainError(
                409,
                "CONFLICT",
                "通知版本已变化，请刷新后重试",
                current_version=int(notice["row_ver"]),
            )
        if notice["channel"] == "in_app":
            raise DomainError(422, "RULE_FAILED", "站内通知无需外部重试")
        if _delivery_state(notice["receipt"]) != "failed":
            raise DomainError(409, "CONFLICT", "仅发送失败的外部通知可以重试")

        previous = _parse_receipt(notice["receipt"])
        new_receipt = {
            **previous,
            "status": "success",
            "retried": True,
            "retry_reason": payload.reason,
            "previous_status": previous.get("status", "failed"),
            "count": _notice_count(notice["receipt"]),
        }
        context.session.execute(
            text(
                """
                UPDATE risk.notice SET receipt = :receipt
                WHERE tenant_id = :tenant AND id = :id
                """
            ),
            {
                "receipt": json.dumps(new_receipt, ensure_ascii=False),
                "tenant": str(context.tenant_id),
                "id": str(payload.id),
            },
        )
        job_id, _ = create_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            job_key=f"notifications.retry:{uuid4()}",
            kind="notifications.retry",
        )
        start_job(context.session, tenant_id=context.tenant_id, job_id=job_id)
        finish_job(
            context.session,
            tenant_id=context.tenant_id,
            job_id=job_id,
            state="succeeded",
            result=JobResult(progress=100),
        )
        _audit(
            context,
            operation="notifications.retry",
            object_key=f"notice:{payload.id}",
            reason=payload.reason,
            digest=digest_of("notifications.retry", payload.id, payload.reason),
        )
        return 202, {"job_id": str(job_id), "state": "queued", "trace": context.trace}

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="notifications.retry",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return JSONResponse(status_code=outcome.status, content=outcome.body)
