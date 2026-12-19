"""智能工作台 / 待办中心：任务认领、转派、办结与逾期升级。"""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from app.core.audit import digest_of
from app.core.deps import RequestContext, require_permission
from app.core.errors import DomainError
from app.core.idempotency import execute_idempotent, validate_key
from app.modules.gov.files import is_file_scanned

router = APIRouter(tags=["智能工作台"])

DEFAULT_LIMIT = 30
MAX_LIMIT = 100
TERMINAL_STATES = ("closed", "completed", "done", "cancelled")


class TasksClaimInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)


class TasksTransferInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)
    owner_id: UUID
    reason: str = Field(min_length=1, max_length=2000)


class TasksCompleteInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)
    conclusion: str = Field(min_length=1, max_length=2000)
    proof_id: UUID


def _encode_cursor(due_at: datetime, row_id: UUID) -> str:
    raw = json.dumps({"t": due_at.isoformat(), "i": str(row_id)})
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[datetime, UUID]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode()).decode())
        return datetime.fromisoformat(data["t"]), UUID(data["i"])
    except (ValueError, KeyError, TypeError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DomainError(400, "BAD_INPUT", "游标格式无效", field="cursor") from exc


def _lock_visible_task(context: RequestContext, task_id: UUID) -> dict[str, Any]:
    row = (
        context.session.execute(
            text(
                """
                SELECT t.id, t.risk_id, t.owner_id, t.due_at, t.claimed_at,
                       t.state, t.reason, t.proof, t.row_ver
                FROM risk.task t
                JOIN risk.risk r ON r.tenant_id = t.tenant_id AND r.id = t.risk_id
                WHERE t.tenant_id = :tenant AND t.id = :id AND r.org_id = :org
                FOR UPDATE OF t
                """
            ),
            {"tenant": str(context.tenant_id), "id": str(task_id), "org": str(context.org_id)},
        )
        .mappings()
        .first()
    )
    if row is None:
        raise DomainError(404, "NOT_VISIBLE", "任务不存在或不可见")
    return dict(row)


def _timeline(
    context: RequestContext,
    *,
    task_id: UUID,
    actor_id: UUID,
    event_type: str,
    reason: str,
) -> None:
    context.session.execute(
        text(
            """
            INSERT INTO risk.timeline
              (tenant_id, task_id, actor_id, event_type, reason, occurred_at)
            VALUES (:tenant, :task, :actor, :event_type, :reason, :at)
            """
        ),
        {
            "tenant": str(context.tenant_id),
            "task": str(task_id),
            "actor": str(actor_id),
            "event_type": event_type,
            "reason": reason,
            "at": datetime.now(UTC),
        },
    )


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


def _check_version(expected: int, row: dict[str, Any]) -> None:
    if int(row["row_ver"]) != expected:
        raise DomainError(
            409,
            "CONFLICT",
            "任务版本已变化，请刷新后查看最新归属",
            current_version=int(row["row_ver"]),
        )


def _digest(row: dict[str, Any]) -> str:
    payload = {
        "id": str(row["id"]),
        "row_ver": int(row["row_ver"]),
        "state": row["state"],
        "owner_id": str(row["owner_id"]) if row["owner_id"] else None,
        "due_at": row["due_at"].isoformat(),
        "claimed_at": row["claimed_at"].isoformat() if row["claimed_at"] else None,
        "risk_id": str(row["risk_id"]) if row["risk_id"] else None,
        "proof_id": row["proof"] or None,
    }
    return "sha256:" + hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


@router.get("/tasks")
def list_tasks(
    context: Annotated[RequestContext, Depends(require_permission("tasks.read"))],
    id: Annotated[UUID | None, Query()] = None,
    owner_id: Annotated[UUID | None, Query()] = None,
    state: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    from_at: Annotated[datetime | None, Query()] = None,
    to_at: Annotated[datetime | None, Query()] = None,
    due_before: Annotated[datetime | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    snapshot_id: Annotated[UUID | None, Query()] = None,
    job_id: Annotated[UUID | None, Query()] = None,
) -> dict[str, Any]:
    """查询当前组织范围内的待办任务，并对逾期任务生成一次升级记录与主管通知。"""
    del job_id
    clauses = ["t.tenant_id = :tenant", "r.org_id = :org"]
    params: dict[str, Any] = {
        "tenant": str(context.tenant_id),
        "org": str(context.org_id),
        "limit": limit + 1,
    }
    if id is not None:
        clauses.append("t.id = :id")
        params["id"] = str(id)
    if owner_id is not None:
        clauses.append("t.owner_id = :owner_id")
        params["owner_id"] = str(owner_id)
    if state:
        clauses.append("t.state = :state")
        params["state"] = state
    if from_at is not None:
        clauses.append("t.due_at >= :from_at")
        params["from_at"] = from_at
    if to_at is not None:
        clauses.append("t.due_at <= :to_at")
        params["to_at"] = to_at
    if due_before is not None:
        clauses.append("t.due_at <= :due_before")
        params["due_before"] = due_before
    if cursor:
        c_time, c_id = _decode_cursor(cursor)
        clauses.append("(t.due_at > :c_time OR (t.due_at = :c_time AND t.id > :c_id))")
        params["c_time"] = c_time
        params["c_id"] = str(c_id)
    sql = (
        "SELECT t.id, t.risk_id, t.owner_id, t.due_at, t.claimed_at, t.state, "
        "t.reason, t.proof, t.row_ver, r.owner_id AS risk_owner_id "
        "FROM risk.task t JOIN risk.risk r ON r.tenant_id = t.tenant_id AND r.id = t.risk_id "
        "WHERE " + " AND ".join(clauses) + " ORDER BY t.due_at ASC, t.id ASC LIMIT :limit"
    )
    rows = context.session.execute(text(sql), params).mappings().all()
    has_more = len(rows) > limit
    page = rows[:limit]

    now = datetime.now(UTC)
    items: list[dict[str, Any]] = []
    for row in page:
        # 逾期升级：每个任务只生成一次升级记录并通知主管。
        if row["due_at"] < now and row["state"] not in TERMINAL_STATES:
            escalated = context.session.execute(
                text(
                    """
                    SELECT 1 FROM risk.timeline
                    WHERE tenant_id = :tenant AND task_id = :task
                      AND event_type = 'overdue_escalation' LIMIT 1
                    """
                ),
                {"tenant": str(context.tenant_id), "task": str(row["id"])},
            ).first()
            if escalated is None:
                _timeline(
                    context,
                    task_id=row["id"],
                    actor_id=context.principal.person_id,
                    event_type="overdue_escalation",
                    reason="任务超过截止时间，升级通知主管",
                )
                supervisor = row["risk_owner_id"] or row["owner_id"] or context.principal.person_id
                context.session.execute(
                    text(
                        """
                        INSERT INTO risk.notice
                          (tenant_id, task_id, recipient_id, channel, stage, dedup)
                        VALUES (:tenant, :task, :recipient, 'in_app', 'overdue_escalation', :dedup)
                        ON CONFLICT (tenant_id, recipient_id, channel, stage, dedup) DO NOTHING
                        """
                    ),
                    {
                        "tenant": str(context.tenant_id),
                        "task": str(row["id"]),
                        "recipient": str(supervisor),
                        "dedup": f"task:{row['id']}:overdue_escalation",
                    },
                )
        item: dict[str, Any] = {
            "id": str(row["id"]),
            "row_ver": int(row["row_ver"]),
            "state": row["state"],
            "due_at": row["due_at"].isoformat(),
            "digest": _digest(dict(row)),
        }
        if row["owner_id"] is not None:
            item["owner_id"] = str(row["owner_id"])
        if row["claimed_at"] is not None:
            item["claimed_at"] = row["claimed_at"].isoformat()
        if row["risk_id"] is not None:
            item["risk_id"] = str(row["risk_id"])
        if row["proof"]:
            item["proof_id"] = row["proof"]
        items.append(item)

    response: dict[str, Any] = {
        "items": items,
        "trace": context.trace,
        "as_of": now.isoformat(),
        "stale": False,
        "redacted": [],
    }
    if has_more and page:
        response["next_cursor"] = _encode_cursor(page[-1]["due_at"], page[-1]["id"])
    if snapshot_id is not None:
        response["snapshot_id"] = str(snapshot_id)
    return response


@router.post("/tasks/claim")
def claim_task(
    payload: TasksClaimInput,
    context: Annotated[RequestContext, Depends(require_permission("tasks.claim"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    """认领无主任务：并发认领只成功一次，后来者得到最新版本与归属。"""
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        row = _lock_visible_task(context, payload.id)
        _check_version(payload.expected_version, row)
        if row["state"] in TERMINAL_STATES:
            raise DomainError(409, "CONFLICT", "任务已办结或关闭，不能认领", current_version=int(row["row_ver"]))
        if row["owner_id"] is not None or row["state"] != "open":
            raise DomainError(
                409, "CONFLICT", "任务已被认领，请查看最新归属", current_version=int(row["row_ver"])
            )
        now = datetime.now(UTC)
        updated = (
            context.session.execute(
                text(
                    """
                    UPDATE risk.task
                    SET owner_id = :owner, claimed_at = :now, state = 'claimed'
                    WHERE tenant_id = :tenant AND id = :id AND row_ver = :expected
                      AND owner_id IS NULL
                    RETURNING row_ver
                    """
                ),
                {
                    "owner": str(context.principal.person_id),
                    "now": now,
                    "tenant": str(context.tenant_id),
                    "id": str(payload.id),
                    "expected": payload.expected_version,
                },
            ).scalar_one_or_none()
        )
        if updated is None:
            latest = _lock_visible_task(context, payload.id)
            raise DomainError(
                409, "CONFLICT", "任务已被其他账号认领", current_version=int(latest["row_ver"])
            )
        _timeline(
            context,
            task_id=payload.id,
            actor_id=context.principal.person_id,
            event_type="claim",
            reason="认领任务",
        )
        _audit(
            context,
            operation="tasks.claim",
            object_key=f"risk_task:{payload.id}",
            reason="认领任务",
            digest=digest_of("tasks.claim", payload.id, context.principal.person_id),
        )
        return 200, {
            "id": str(payload.id),
            "row_ver": int(updated),
            "state": "claimed",
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="tasks.claim",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.post("/tasks/transfer")
def transfer_task(
    payload: TasksTransferInput,
    context: Annotated[RequestContext, Depends(require_permission("tasks.transfer"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    """转派已认领任务：接收人获得任务且截止时间不变。"""
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        row = _lock_visible_task(context, payload.id)
        _check_version(payload.expected_version, row)
        if row["state"] in TERMINAL_STATES:
            raise DomainError(409, "CONFLICT", "任务已办结或关闭，不能转派", current_version=int(row["row_ver"]))
        if row["owner_id"] is None:
            raise DomainError(422, "RULE_FAILED", "任务尚未认领，不能转派")
        target = context.session.execute(
            text(
                "SELECT 1 FROM gov.person WHERE tenant_id = :tenant AND id = :id AND state = 'active'"
            ),
            {"tenant": str(context.tenant_id), "id": str(payload.owner_id)},
        ).first()
        if target is None:
            raise DomainError(422, "RULE_FAILED", "接收人不存在或已停用", field="owner_id")
        old_owner = row["owner_id"]
        updated = (
            context.session.execute(
                text(
                    """
                    UPDATE risk.task SET owner_id = :owner, state = 'claimed'
                    WHERE tenant_id = :tenant AND id = :id
                    RETURNING row_ver, due_at
                    """
                ),
                {
                    "owner": str(payload.owner_id),
                    "tenant": str(context.tenant_id),
                    "id": str(payload.id),
                },
            )
            .mappings()
            .one()
        )
        _timeline(
            context,
            task_id=payload.id,
            actor_id=context.principal.person_id,
            event_type="transfer",
            reason=f"{payload.reason}（原责任人 {old_owner} → 新责任人 {payload.owner_id}，截止时间不变）",
        )
        _audit(
            context,
            operation="tasks.transfer",
            object_key=f"risk_task:{payload.id}",
            reason=payload.reason,
            digest=digest_of("tasks.transfer", payload.id, old_owner, payload.owner_id),
        )
        return 200, {
            "id": str(payload.id),
            "row_ver": int(updated["row_ver"]),
            "state": "claimed",
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="tasks.transfer",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.post("/tasks/complete")
def complete_task(
    payload: TasksCompleteInput,
    context: Annotated[RequestContext, Depends(require_permission("tasks.complete"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    """办结任务：缺少扫描通过的凭证时保留处理中并标出缺项；完整时重新检查父事件。"""
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        row = _lock_visible_task(context, payload.id)
        _check_version(payload.expected_version, row)
        if row["state"] in TERMINAL_STATES:
            raise DomainError(409, "CONFLICT", "任务已办结或关闭", current_version=int(row["row_ver"]))

        proof_valid = False
        file_row = context.session.execute(
            text("SELECT id, org_id FROM gov.file_ref WHERE tenant_id = :tenant AND id = :id"),
            {"tenant": str(context.tenant_id), "id": str(payload.proof_id)},
        ).first()
        if file_row is not None and file_row[1] == context.org_id:
            proof_valid = is_file_scanned(
                context.session, tenant_id=context.tenant_id, file_id=payload.proof_id
            )

        if not proof_valid:
            # 保留处理中，记录缺项，等待补充有效凭证。
            updated = (
                context.session.execute(
                    text(
                        """
                        UPDATE risk.task
                        SET state = 'processing', reason = :reason
                        WHERE tenant_id = :tenant AND id = :id
                        RETURNING row_ver
                        """
                    ),
                    {
                        "reason": f"待补充有效办结凭证：{payload.proof_id}",
                        "tenant": str(context.tenant_id),
                        "id": str(payload.id),
                    },
                )
                .scalars()
                .one()
            )
            _timeline(
                context,
                task_id=payload.id,
                actor_id=context.principal.person_id,
                event_type="complete_blocked",
                reason=f"办结申请缺少有效凭证，保留处理中（{payload.conclusion}）",
            )
            return 200, {
                "id": str(payload.id),
                "row_ver": int(updated),
                "state": "processing",
                "trace": context.trace,
            }

        updated = (
            context.session.execute(
                text(
                    """
                    UPDATE risk.task
                    SET state = 'completed', reason = :conclusion, proof = :proof
                    WHERE tenant_id = :tenant AND id = :id
                    RETURNING row_ver
                    """
                ),
                {
                    "conclusion": payload.conclusion,
                    "proof": str(payload.proof_id),
                    "tenant": str(context.tenant_id),
                    "id": str(payload.id),
                },
            )
            .scalars()
            .one()
        )
        remaining = int(
            context.session.execute(
                text(
                    """
                    SELECT count(*) FROM risk.task
                    WHERE tenant_id = :tenant AND risk_id = :risk AND id <> :id
                      AND state NOT IN ('closed', 'completed', 'done', 'cancelled')
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "risk": str(row["risk_id"]),
                    "id": str(payload.id),
                },
            ).scalar_one()
        )
        _timeline(
            context,
            task_id=payload.id,
            actor_id=context.principal.person_id,
            event_type="complete",
            reason=f"{payload.conclusion}（父事件剩余未办结任务 {remaining} 项）",
        )
        _audit(
            context,
            operation="tasks.complete",
            object_key=f"risk_task:{payload.id}",
            reason=payload.conclusion,
            digest=digest_of("tasks.complete", payload.id, payload.proof_id, payload.conclusion),
        )
        return 200, {
            "id": str(payload.id),
            "row_ver": int(updated),
            "state": "completed",
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="tasks.complete",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body
