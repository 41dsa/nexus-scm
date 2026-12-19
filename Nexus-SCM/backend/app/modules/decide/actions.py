"""智能决策 / 执行追踪：动作发件箱、复验执行、原单查证、冲正与补交凭证。"""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from app.core.audit import digest_of
from app.core.deps import RequestContext, require_permission
from app.core.errors import DomainError
from app.core.idempotency import execute_idempotent, validate_key
from app.core.jobs import JobResult, create_job, finish_job, start_job
from app.core.messaging import enqueue_outbox
from app.modules.decide.common import (
    approval_org_id,
    subject_org_and_meta,
    write_audit,
)
from app.modules.gov.files import is_file_scanned

router = APIRouter(tags=["智能决策"])
DEFAULT_LIMIT = 30
MAX_LIMIT = 100


class ActionsExecuteInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approval_id: UUID
    digest: str = Field(min_length=1, max_length=2000)
    seq: int = Field(ge=1)
    snapshot_id: UUID


class ActionsReconcileInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)
    reason: str = Field(min_length=1, max_length=2000)


class ActionsReverseInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)
    approval_id: UUID
    reason: str = Field(min_length=1, max_length=2000)


class ActionsAttachInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)
    voucher_id: UUID
    evidence_id: UUID


def _encode_offset(offset: int) -> str:
    return base64.urlsafe_b64encode(f"offset:{offset}".encode()).decode().rstrip("=")


def _decode_offset(cursor: str) -> int:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        raw = base64.urlsafe_b64decode(padded.encode()).decode()
        prefix, _, value = raw.partition(":")
        if prefix != "offset":
            raise ValueError
        return max(0, int(value))
    except (ValueError, UnicodeDecodeError) as exc:
        raise DomainError(400, "BAD_INPUT", "游标格式无效", field="cursor") from exc


def _payload(action: dict[str, Any]) -> dict[str, Any]:
    value = action.get("payload")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return {}
    return value if isinstance(value, dict) else {}


def _lock_action(context: RequestContext, action_id: UUID) -> tuple[dict[str, Any], dict[str, Any]]:
    action = (
        context.session.execute(
            text(
                """
                SELECT id, row_ver, approval_id, request_key, target, seq, payload,
                       state, retry_at, reversal_id, created_at
                FROM decide.action
                WHERE tenant_id = :tenant AND id = :id
                FOR UPDATE
                """
            ),
            {"tenant": str(context.tenant_id), "id": str(action_id)},
        )
        .mappings()
        .first()
    )
    if action is None:
        raise DomainError(404, "NOT_VISIBLE", "动作不存在或不可见")
    approval, org_id = approval_org_id(context, action["approval_id"])
    if approval is None or org_id != context.org_id:
        raise DomainError(404, "NOT_VISIBLE", "动作不存在或不可见")
    return dict(action), approval


def _validate_snapshot(context: RequestContext, snapshot_id: UUID) -> dict[str, Any]:
    snapshot = (
        context.session.execute(
            text(
                """
                SELECT id, org_id, state, cutoff FROM gov.snapshot
                WHERE tenant_id = :tenant AND id = :id
                """
            ),
            {"tenant": str(context.tenant_id), "id": str(snapshot_id)},
        )
        .mappings()
        .first()
    )
    if snapshot is None or snapshot["org_id"] != context.org_id:
        raise DomainError(422, "RULE_FAILED", "快照不存在或不属于授权组织", field="snapshot_id")
    if snapshot["state"] != "sealed":
        raise DomainError(422, "RULE_FAILED", "快照未封存，不能执行动作", field="snapshot_id")
    return dict(snapshot)


def _revalidate_execution(
    context: RequestContext, approval: dict[str, Any], action: dict[str, Any], payload: dict[str, Any]
) -> None:
    """批准后执行前复验关键前提，变化导致不可行时中止。"""
    subject_type = "plan" if approval["plan_id"] else "move" if approval["move_id"] else "replen"
    subject_id = approval["plan_id"] or approval["move_id"] or approval["replen_id"]
    meta = subject_org_and_meta(context, subject_type, subject_id)
    if meta is None or meta["org_id"] != context.org_id:
        raise DomainError(404, "NOT_VISIBLE", "审批对象不存在或不可见")
    if subject_type == "plan":
        if not meta["feasible"]:
            raise DomainError(422, "RULE_FAILED", "方案已不可行，中止发送动作")
    elif subject_type == "move":
        move = meta.get("row") or {}
        action_payload = _payload(action)
        move_ref = action_payload.get("move_id")
        if move_ref and str(move_ref) != str(subject_id):
            raise DomainError(422, "RULE_FAILED", "动作参数与审批对象不一致")
        kind = str(action_payload.get("kind") or "")
        if kind == "dispatch":
            try:
                qty = Decimal(str(action_payload.get("qty", "0")))
            except Exception as exc:  # noqa: BLE001
                raise DomainError(422, "RULE_FAILED", "动作数量格式错误") from exc
            free = context.session.execute(
                text(
                    """
                    SELECT COALESCE(SUM(good - blocked - reserved), 0)
                    FROM logi.stock
                    WHERE tenant_id = :tenant AND site_id = :site AND material_id = :material
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "site": str(move["origin_id"]),
                    "material": str(move["material_id"]),
                },
            ).scalar_one()
            if Decimal(str(free)) < qty:
                raise DomainError(422, "RULE_FAILED", "执行前复验库存不足，中止发送动作")
    elif subject_type == "replen":
        replen = meta.get("row") or {}
        if Decimal(str(replen.get("qty", "0"))) <= 0:
            raise DomainError(422, "RULE_FAILED", "补货建议数量无效，中止发送动作")


@router.post("/actions/execute", status_code=202)
def execute_action(
    payload: ActionsExecuteInput,
    context: Annotated[RequestContext, Depends(require_permission("actions.execute"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        approval = (
            context.session.execute(
                text(
                    """
                    SELECT id, plan_id, move_id, replen_id, route_id, applicant_id, digest,
                           chain, state, expires_at, row_ver
                    FROM decide.approval
                    WHERE tenant_id = :tenant AND id = :id FOR UPDATE
                    """
                ),
                {"tenant": str(context.tenant_id), "id": str(payload.approval_id)},
            )
            .mappings()
            .first()
        )
        if approval is None:
            raise DomainError(404, "NOT_VISIBLE", "审批实例不存在或不可见")
        meta = subject_org_and_meta(
            context,
            "plan" if approval["plan_id"] else "move" if approval["move_id"] else "replen",
            approval["plan_id"] or approval["move_id"] or approval["replen_id"],
        )
        if meta is None or meta["org_id"] != context.org_id:
            raise DomainError(404, "NOT_VISIBLE", "审批实例不存在或不可见")
        if approval["digest"] != payload.digest:
            raise DomainError(409, "CONFLICT", "审批摘要不一致，拒绝执行")
        if approval["state"] != "approved":
            raise DomainError(422, "RULE_FAILED", "审批尚未通过，禁止执行")
        if approval["expires_at"] <= datetime.now(UTC):
            raise DomainError(409, "CONFLICT", "审批授权已过期，请重新履行审批")
        if meta["subject_type"] == "plan" and meta["snapshot_id"] and str(meta["snapshot_id"]) != str(payload.snapshot_id):
            raise DomainError(422, "RULE_FAILED", "执行快照与方案快照不一致", field="snapshot_id")
        _validate_snapshot(context, payload.snapshot_id)

        action = (
            context.session.execute(
                text(
                    """
                    SELECT id, row_ver, approval_id, request_key, target, seq, payload,
                           state, retry_at, reversal_id, created_at
                    FROM decide.action
                    WHERE tenant_id = :tenant AND approval_id = :approval AND seq = :seq
                    FOR UPDATE
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "approval": str(payload.approval_id),
                    "seq": payload.seq,
                },
            )
            .mappings()
            .first()
        )
        if action is None:
            raise DomainError(404, "NOT_VISIBLE", "动作行不存在或不可见")
        if action["state"] == "done":
            raise DomainError(409, "CONFLICT", "动作已完成，不能重复执行")
        if action["state"] in ("sent", "unknown"):
            raise DomainError(409, "CONFLICT", "动作已发送或结果未知，请先查证原单再决定重试")
        if action["state"] in ("failed", "void"):
            raise DomainError(409, "CONFLICT", "动作已失败或作废，不能再次发送")
        _revalidate_execution(context, dict(approval), dict(action), _payload(dict(action)))

        action_payload = _payload(dict(action))
        simulate_timeout = action_payload.get("simulate") == "timeout" or action["target"] == "TIMEOUT"
        next_state = "unknown" if simulate_timeout else "sent"
        now = datetime.now(UTC)
        updated_ver = context.session.execute(
            text(
                """
                UPDATE decide.action
                SET state = :state, retry_at = :retry_at
                WHERE tenant_id = :tenant AND id = :id
                RETURNING row_ver
                """
            ),
            {
                "state": next_state,
                "retry_at": now if simulate_timeout else None,
                "tenant": str(context.tenant_id),
                "id": str(action["id"]),
            },
        ).scalar_one()
        enqueue_outbox(
            context.session,
            tenant_id=context.tenant_id,
            topic="actions.dispatched",
            event_key=f"action:{action['id']}:{next_state}",
            payload={
                "action_id": str(action["id"]),
                "approval_id": str(payload.approval_id),
                "request_key": action["request_key"],
                "target": action["target"],
                "state": next_state,
            },
            available_at=now,
        )
        job_id, _ = create_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            job_key=f"actions.execute:{uuid4()}",
            kind="actions.execute",
        )
        start_job(context.session, tenant_id=context.tenant_id, job_id=job_id)
        finish_job(
            context.session,
            tenant_id=context.tenant_id,
            job_id=job_id,
            state="succeeded",
            result=JobResult(result_ids=[action["id"]], progress=100),
        )
        write_audit(
            context,
            operation="actions.execute",
            object_key=f"action:{action['id']}",
            reason=f"复验并发送动作 {action['request_key']}（{next_state}）",
            digest=digest_of(
                "actions.execute", action["id"], payload.approval_id, payload.seq, next_state
            ),
        )
        del updated_ver
        return 202, {"job_id": str(job_id), "state": "queued", "trace": context.trace}

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="actions.execute",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.post("/actions/reconcile", status_code=202)
def reconcile_action(
    payload: ActionsReconcileInput,
    context: Annotated[RequestContext, Depends(require_permission("actions.reconcile"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        action, _approval = _lock_action(context, payload.id)
        if int(action["row_ver"]) != payload.expected_version:
            raise DomainError(
                409, "CONFLICT", "动作版本已变化，请刷新后重试",
                current_version=int(action["row_ver"]),
            )
        if action["state"] not in ("sent", "unknown"):
            raise DomainError(422, "RULE_FAILED", "仅已发送或结果未知的动作需要查证原单")
        now = datetime.now(UTC)
        context.session.execute(
            text(
                """
                UPDATE decide.action SET retry_at = :now
                WHERE tenant_id = :tenant AND id = :id
                """
            ),
            {"now": now, "tenant": str(context.tenant_id), "id": str(payload.id)},
        )
        enqueue_outbox(
            context.session,
            tenant_id=context.tenant_id,
            topic="actions.reconcile",
            event_key=f"reconcile:{payload.id}:{uuid4()}",
            payload={"action_id": str(payload.id), "request_key": action["request_key"]},
            available_at=now,
        )
        job_id, _ = create_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            job_key=f"actions.reconcile:{uuid4()}",
            kind="actions.reconcile",
        )
        start_job(context.session, tenant_id=context.tenant_id, job_id=job_id)
        finish_job(
            context.session,
            tenant_id=context.tenant_id,
            job_id=job_id,
            state="succeeded",
            result=JobResult(result_ids=[payload.id], progress=100),
        )
        write_audit(
            context,
            operation="actions.reconcile",
            object_key=f"action:{payload.id}",
            reason=payload.reason,
            digest=digest_of("actions.reconcile", payload.id, payload.reason),
        )
        return 202, {"job_id": str(job_id), "state": "queued", "trace": context.trace}

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="actions.reconcile",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.post("/actions/reverse", status_code=202)
def reverse_action(
    payload: ActionsReverseInput,
    context: Annotated[RequestContext, Depends(require_permission("actions.reverse"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        original, _approval = _lock_action(context, payload.id)
        if int(original["row_ver"]) != payload.expected_version:
            raise DomainError(
                409, "CONFLICT", "动作版本已变化，请刷新后重试",
                current_version=int(original["row_ver"]),
            )
        if original["state"] != "done":
            raise DomainError(422, "RULE_FAILED", "仅已过账动作可以发起冲正")
        existing_reversal = context.session.execute(
            text(
                """
                SELECT id FROM decide.action
                WHERE tenant_id = :tenant AND reversal_id = :original LIMIT 1
                """
            ),
            {"tenant": str(context.tenant_id), "original": str(payload.id)},
        ).first()
        if existing_reversal is not None:
            raise DomainError(409, "CONFLICT", "该动作已存在关联冲销单")
        reversal_approval, org_id = approval_org_id(context, payload.approval_id)
        if reversal_approval is None or org_id != context.org_id:
            raise DomainError(404, "NOT_VISIBLE", "冲正审批实例不存在或不可见")
        if reversal_approval["id"] == original["approval_id"]:
            raise DomainError(422, "RULE_FAILED", "冲正需独立的审批授权")
        if reversal_approval["state"] != "approved":
            raise DomainError(422, "RULE_FAILED", "冲正审批尚未通过")
        if reversal_approval["expires_at"] <= datetime.now(UTC):
            raise DomainError(409, "CONFLICT", "冲正审批授权已过期")
        seq = int(
            context.session.execute(
                text(
                    "SELECT COALESCE(MAX(seq), 0) + 1 FROM decide.action "
                    "WHERE tenant_id = :tenant AND approval_id = :approval"
                ),
                {"tenant": str(context.tenant_id), "approval": str(payload.approval_id)},
            ).scalar_one()
        )
        new_id = context.session.execute(
            text(
                """
                INSERT INTO decide.action
                  (tenant_id, approval_id, request_key, target, seq, payload, state, reversal_id)
                VALUES (:tenant, :approval, :request_key, :target, :seq,
                        CAST(:payload AS jsonb), 'ready', :reversal_id)
                RETURNING id
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "approval": str(payload.approval_id),
                "request_key": f"REV-{original['request_key']}-{seq:02d}",
                "target": original["target"],
                "seq": seq,
                "payload": json.dumps(
                    {
                        "reversal_of": str(original["id"]),
                        "original_request_key": original["request_key"],
                        "kind": "reverse",
                    }
                ),
                "reversal_id": str(original["id"]),
            },
        ).scalar_one()
        job_id, _ = create_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            job_key=f"actions.reverse:{uuid4()}",
            kind="actions.reverse",
        )
        start_job(context.session, tenant_id=context.tenant_id, job_id=job_id)
        finish_job(
            context.session,
            tenant_id=context.tenant_id,
            job_id=job_id,
            state="succeeded",
            result=JobResult(result_ids=[new_id], progress=100),
        )
        write_audit(
            context,
            operation="actions.reverse",
            object_key=f"action:{original['id']}",
            reason=payload.reason,
            digest=digest_of("actions.reverse", original["id"], payload.approval_id, payload.reason),
        )
        return 202, {"job_id": str(job_id), "state": "queued", "trace": context.trace}

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="actions.reverse",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.post("/actions/attach")
def attach_action_voucher(
    payload: ActionsAttachInput,
    context: Annotated[RequestContext, Depends(require_permission("actions.attach"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        action, _approval = _lock_action(context, payload.id)
        if int(action["row_ver"]) != payload.expected_version:
            raise DomainError(
                409, "CONFLICT", "动作版本已变化，请刷新后重试",
                current_version=int(action["row_ver"]),
            )
        if action["state"] != "done":
            raise DomainError(422, "RULE_FAILED", "仅已过账动作可以补交财务凭证")
        voucher = context.session.execute(
            text(
                "SELECT id, org_id FROM fin.voucher WHERE tenant_id = :tenant AND id = :id"
            ),
            {"tenant": str(context.tenant_id), "id": str(payload.voucher_id)},
        ).first()
        if voucher is None or voucher[1] != context.org_id:
            raise DomainError(422, "RULE_FAILED", "财务凭证不存在或不属于授权组织", field="voucher_id")
        evidence = context.session.execute(
            text("SELECT id, org_id FROM gov.file_ref WHERE tenant_id = :tenant AND id = :id"),
            {"tenant": str(context.tenant_id), "id": str(payload.evidence_id)},
        ).first()
        if evidence is None or evidence[1] != context.org_id:
            raise DomainError(422, "RULE_FAILED", "证据文件不存在或无权限", field="evidence_id")
        if not is_file_scanned(context.session, tenant_id=context.tenant_id, file_id=payload.evidence_id):
            raise DomainError(422, "RULE_FAILED", "证据文件尚未通过扫描", field="evidence_id")
        external = f"voucher:{payload.voucher_id}"
        next_rev = int(
            context.session.execute(
                text(
                    "SELECT COALESCE(MAX(rev), 0) + 1 FROM decide.ack "
                    "WHERE tenant_id = :tenant AND external = :external"
                ),
                {"tenant": str(context.tenant_id), "external": external},
            ).scalar_one()
        )
        context.session.execute(
            text(
                """
                INSERT INTO decide.ack
                  (tenant_id, action_id, external, state, rev, event_key, evidence)
                VALUES (:tenant, :action, :external, 'attached', :rev, :event_key, :evidence)
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "action": str(payload.id),
                "external": external,
                "rev": next_rev,
                "event_key": f"attach:{payload.id}:{payload.voucher_id}:{uuid4()}",
                "evidence": str(payload.evidence_id),
            },
        )
        write_audit(
            context,
            operation="actions.attach",
            object_key=f"action:{payload.id}",
            reason=f"补交财务凭证 {payload.voucher_id}",
            digest=digest_of("actions.attach", payload.id, payload.voucher_id, payload.evidence_id),
        )
        return 200, {
            "id": str(payload.id),
            "row_ver": int(action["row_ver"]),
            "state": "attached",
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="actions.attach",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.get("/actions/{action_id}/status")
def action_status(
    action_id: UUID,
    context: Annotated[RequestContext, Depends(require_permission("actions.status"))],
) -> dict[str, Any]:
    action = (
        context.session.execute(
            text(
                """
                SELECT id, row_ver, approval_id, request_key, target, state
                FROM decide.action WHERE tenant_id = :tenant AND id = :id
                """
            ),
            {"tenant": str(context.tenant_id), "id": str(action_id)},
        )
        .mappings()
        .first()
    )
    if action is None:
        raise DomainError(404, "NOT_VISIBLE", "动作不存在或不可见")
    _approval, org_id = approval_org_id(context, action["approval_id"])
    if org_id != context.org_id:
        raise DomainError(404, "NOT_VISIBLE", "动作不存在或不可见")
    ack = (
        context.session.execute(
            text(
                """
                SELECT external, rev FROM decide.ack
                WHERE tenant_id = :tenant AND action_id = :action
                ORDER BY created_at DESC, rev DESC LIMIT 1
                """
            ),
            {"tenant": str(context.tenant_id), "action": str(action_id)},
        )
        .mappings()
        .first()
    )
    response: dict[str, Any] = {
        "action_id": str(action["id"]),
        "request_key": action["request_key"],
        "state": action["state"],
        "trace": context.trace,
    }
    if ack is not None:
        response["external"] = ack["external"]
        response["rev"] = int(ack["rev"])
    return response


@router.get("/actions")
def list_actions(
    context: Annotated[RequestContext, Depends(require_permission("actions.read"))],
    id: Annotated[UUID | None, Query()] = None,
    approval_id: Annotated[UUID | None, Query()] = None,
    request_key: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    state: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    from_at: Annotated[datetime | None, Query()] = None,
    to_at: Annotated[datetime | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    snapshot_id: Annotated[UUID | None, Query()] = None,
    job_id: Annotated[UUID | None, Query()] = None,
) -> dict[str, Any]:
    del job_id
    clauses = [
        "a.tenant_id = :tenant",
        "COALESCE(pr.org_id, mv_site.org_id, rp_site.org_id) = :org",
    ]
    params: dict[str, Any] = {"tenant": str(context.tenant_id), "org": str(context.org_id)}
    if id is not None:
        clauses.append("a.id = :id")
        params["id"] = str(id)
    if approval_id is not None:
        clauses.append("a.approval_id = :approval_id")
        params["approval_id"] = str(approval_id)
    if request_key:
        clauses.append("a.request_key = :request_key")
        params["request_key"] = request_key
    if state:
        clauses.append("a.state = :state")
        params["state"] = state
    if from_at is not None:
        clauses.append("a.created_at >= :from_at")
        params["from_at"] = from_at
    if to_at is not None:
        clauses.append("a.created_at <= :to_at")
        params["to_at"] = to_at
    sql = (
        """
        SELECT a.id, a.row_ver, a.approval_id, a.request_key, a.target, a.seq,
               a.state, a.retry_at, a.reversal_id, a.created_at
        FROM decide.action a
        JOIN decide.approval ap ON ap.tenant_id = a.tenant_id AND ap.id = a.approval_id
        LEFT JOIN decide.plan p ON p.tenant_id = ap.tenant_id AND p.id = ap.plan_id
        LEFT JOIN decide.scene sc ON sc.tenant_id = p.tenant_id AND sc.id = p.scene_id
        LEFT JOIN risk.risk pr ON pr.tenant_id = sc.tenant_id AND pr.id = sc.risk_id
        LEFT JOIN logi.move mv ON mv.tenant_id = ap.tenant_id AND mv.id = ap.move_id
        LEFT JOIN logi.site mv_site ON mv_site.tenant_id = mv.tenant_id AND mv_site.id = mv.origin_id
        LEFT JOIN logi.replen rp ON rp.tenant_id = ap.tenant_id AND rp.id = ap.replen_id
        LEFT JOIN logi.site rp_site ON rp_site.tenant_id = rp.tenant_id AND rp_site.id = rp.site_id
        WHERE """ + " AND ".join(clauses) + " ORDER BY a.created_at DESC, a.id DESC"
    )
    all_rows = context.session.execute(text(sql), params).mappings().all()
    offset = _decode_offset(cursor) if cursor else 0
    page = all_rows[offset : offset + limit]
    items: list[dict[str, Any]] = []
    for row in page:
        ack = (
            context.session.execute(
                text(
                    """
                    SELECT external, rev FROM decide.ack
                    WHERE tenant_id = :tenant AND action_id = :action
                    ORDER BY created_at DESC, rev DESC LIMIT 1
                    """
                ),
                {"tenant": str(context.tenant_id), "action": str(row["id"])},
            )
            .mappings()
            .first()
        )
        data = {
            "id": str(row["id"]),
            "row_ver": int(row["row_ver"]),
            "request_key": row["request_key"],
            "approval_id": str(row["approval_id"]),
            "target": row["target"],
            "state": row["state"],
            "seq": int(row["seq"]),
            "reversal_id": str(row["reversal_id"]) if row["reversal_id"] else None,
            "external": ack["external"] if ack else None,
            "rev": int(ack["rev"]) if ack else None,
        }
        digest = "sha256:" + hashlib.sha256(
            json.dumps(data, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()
        item: dict[str, Any] = {
            "id": data["id"],
            "row_ver": data["row_ver"],
            "request_key": data["request_key"],
            "approval_id": data["approval_id"],
            "target": data["target"],
            "state": data["state"],
            "seq": data["seq"],
            "digest": digest,
        }
        if data["reversal_id"]:
            item["reversal_id"] = data["reversal_id"]
        if data["external"]:
            item["external"] = data["external"]
            item["rev"] = data["rev"]
        if row["retry_at"] is not None:
            item["retry_at"] = row["retry_at"].isoformat()
        items.append(item)
    response: dict[str, Any] = {
        "items": items,
        "trace": context.trace,
        "as_of": datetime.now(UTC).isoformat(),
        "stale": False,
        "redacted": [],
    }
    if offset + limit < len(all_rows):
        response["next_cursor"] = _encode_offset(offset + limit)
    if snapshot_id is not None:
        response["snapshot_id"] = str(snapshot_id)
    return response
