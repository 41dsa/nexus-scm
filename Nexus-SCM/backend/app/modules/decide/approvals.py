"""智能决策 / 审批：路由匹配、提交、撤回与表决。"""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.core.audit import audit_denied, digest_of
from app.core.deps import RequestContext, require_permission
from app.core.errors import DomainError
from app.core.idempotency import execute_idempotent, validate_key
from app.modules.decide.common import (
    chain_steps,
    fmt,
    subject_org_and_meta,
    write_audit,
)

router = APIRouter(tags=["智能决策"])
DEFAULT_LIMIT = 30
MAX_LIMIT = 100
APPROVAL_TTL = timedelta(hours=24)


class ApprovalsSubmitInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    subject_type: str = Field(pattern=r"^(plan|move|replen)$")
    subject_id: UUID
    subject_version: int = Field(ge=1)
    digest: str = Field(min_length=1, max_length=2000)
    snapshot_id: UUID


class ApprovalsWithdrawInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)
    reason: str = Field(min_length=1, max_length=2000)


class ApprovalsVoteInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)
    step: int = Field(ge=1)
    verdict: str = Field(pattern=r"^(approve|reject)$")
    digest: str = Field(min_length=1, max_length=2000)
    reason: str = Field(min_length=1, max_length=2000)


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


def _match_route(
    context: RequestContext, *, org_id: UUID, currency: str, level: int, amount: Any
) -> dict[str, Any]:
    rows = (
        context.session.execute(
            text(
                """
                SELECT id, steps FROM gov.route
                WHERE tenant_id = :tenant AND org_id = :org AND currency = :currency
                  AND level = :level AND min_amt <= :amount
                  AND (max_amt IS NULL OR max_amt >= :amount)
                  AND valid_from <= clock_timestamp()
                  AND (valid_to IS NULL OR valid_to > clock_timestamp())
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "org": str(org_id),
                "currency": currency,
                "level": level,
                "amount": amount,
            },
        )
        .mappings()
        .all()
    )
    if not rows:
        raise DomainError(422, "RULE_FAILED", "未匹配审批链（组织、金额区间或风险等级缺失）")
    if len(rows) > 1:
        raise DomainError(422, "RULE_FAILED", "审批路由金额区间存在重叠，阻断审批")
    route = dict(rows[0])
    steps = chain_steps(route["steps"])
    if not steps:
        raise DomainError(422, "RULE_FAILED", "审批链步骤未配置")
    route["steps_list"] = steps
    return route


def _create_outbox_actions(context: RequestContext, approval: dict[str, Any]) -> None:
    """审批通过后生成动作发件箱条目，每行动作独立请求号。"""
    if approval["plan_id"]:
        plan = (
            context.session.execute(
                text(
                    """
                    SELECT p.id, p.cost, p.currency, p.affected, p.scene_id
                    FROM decide.plan p
                    WHERE p.tenant_id = :tenant AND p.id = :id
                    """
                ),
                {"tenant": str(context.tenant_id), "id": str(approval["plan_id"])},
            )
            .mappings()
            .first()
        )
        if plan is None:
            return
        affected = plan["affected"]
        if isinstance(affected, str):
            try:
                affected = json.loads(affected)
            except json.JSONDecodeError:
                affected = None
        actions: list[dict[str, Any]] = []
        if isinstance(affected, list):
            for index, item in enumerate(affected, start=1):
                if not isinstance(item, dict):
                    continue
                target = str(item.get("target") or "WMS")
                payload = item.get("payload") if isinstance(item.get("payload"), dict) else item
                actions.append({"seq": index, "target": target, "payload": payload})
        if not actions:
            actions = [
                {
                    "seq": 1,
                    "target": "DECISION",
                    "payload": {
                        "subject_type": "plan",
                        "plan_id": str(plan["id"]),
                        "cost": fmt(plan["cost"]),
                        "currency": plan["currency"],
                    },
                }
            ]
        for action in actions:
            context.session.execute(
                text(
                    """
                    INSERT INTO decide.action
                      (tenant_id, approval_id, request_key, target, seq, payload, state)
                    VALUES (:tenant, :approval, :request_key, :target, :seq,
                            CAST(:payload AS jsonb), 'ready')
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "approval": str(approval["id"]),
                    "request_key": f"PLAN-{plan['id']}-{action['seq']:02d}",
                    "target": action["target"],
                    "seq": action["seq"],
                    "payload": json.dumps(action["payload"], ensure_ascii=False),
                },
            )
    elif approval["move_id"]:
        move = (
            context.session.execute(
                text(
                    """
                    SELECT id, ref_no, qty, material_id, origin_id FROM logi.move
                    WHERE tenant_id = :tenant AND id = :id
                    """
                ),
                {"tenant": str(context.tenant_id), "id": str(approval["move_id"])},
            )
            .mappings()
            .first()
        )
        if move is None:
            return
        kind_by_seq = {1: "dispatch", 2: "loss", 3: "return", 4: "cancel"}
        for seq, kind in kind_by_seq.items():
            context.session.execute(
                text(
                    """
                    INSERT INTO decide.action
                      (tenant_id, approval_id, request_key, target, seq, payload, state)
                    VALUES (:tenant, :approval, :request_key, 'WMS', :seq,
                            CAST(:payload AS jsonb), 'ready')
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "approval": str(approval["id"]),
                    "request_key": f"MOVE-{move['ref_no']}-{seq:02d}",
                    "seq": seq,
                    "payload": json.dumps(
                        {
                            "move_id": str(move["id"]),
                            "kind": kind,
                            "qty": fmt(move["qty"]),
                        },
                        ensure_ascii=False,
                    ),
                },
            )
    elif approval["replen_id"]:
        replen = (
            context.session.execute(
                text(
                    """
                    SELECT id, qty, due_at FROM logi.replen
                    WHERE tenant_id = :tenant AND id = :id
                    """
                ),
                {"tenant": str(context.tenant_id), "id": str(approval["replen_id"])},
            )
            .mappings()
            .first()
        )
        if replen is None:
            return
        context.session.execute(
            text(
                """
                INSERT INTO decide.action
                  (tenant_id, approval_id, request_key, target, seq, payload, state)
                VALUES (:tenant, :approval, :request_key, 'ERP', 1,
                        CAST(:payload AS jsonb), 'ready')
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "approval": str(approval["id"]),
                "request_key": f"REPLEN-{replen['id']}-01",
                "payload": json.dumps(
                    {
                        "replen_id": str(replen["id"]),
                        "qty": fmt(replen["qty"]),
                        "due_at": replen["due_at"].isoformat(),
                    },
                    ensure_ascii=False,
                ),
            },
        )


@router.post("/approvals/submit", status_code=201)
def submit_approval(
    payload: ApprovalsSubmitInput,
    context: Annotated[RequestContext, Depends(require_permission("approvals.submit"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        meta = subject_org_and_meta(context, payload.subject_type, payload.subject_id)
        if meta is None or meta["org_id"] != context.org_id:
            raise DomainError(404, "NOT_VISIBLE", "审批对象不存在或不可见")
        if int(meta["row_ver"]) != payload.subject_version:
            raise DomainError(
                409,
                "CONFLICT",
                "审批对象版本已变化，请刷新后重试",
                current_version=int(meta["row_ver"]),
            )
        if meta["subject_type"] == "plan" and not meta["feasible"]:
            raise DomainError(422, "RULE_FAILED", "方案不可行或硬约束未满足，禁止提交审批")
        snapshot = (
            context.session.execute(
                text(
                    """
                    SELECT id, org_id, state FROM gov.snapshot
                    WHERE tenant_id = :tenant AND id = :id
                    """
                ),
                {"tenant": str(context.tenant_id), "id": str(payload.snapshot_id)},
            )
            .mappings()
            .first()
        )
        if snapshot is None or snapshot["org_id"] != context.org_id:
            raise DomainError(422, "RULE_FAILED", "快照不存在或不属于授权组织", field="snapshot_id")
        if snapshot["state"] != "sealed":
            raise DomainError(422, "RULE_FAILED", "快照未封存，不能冻结授权", field="snapshot_id")
        if meta["subject_type"] == "plan" and str(meta["snapshot_id"]) != str(payload.snapshot_id):
            raise DomainError(422, "RULE_FAILED", "方案快照与提交快照不一致", field="snapshot_id")

        # 同一对象已有待审批申请：返回原审批单号（幂等提交）
        existing = (
            context.session.execute(
                text(
                    """
                    SELECT id, row_ver, state, digest FROM decide.approval
                    WHERE tenant_id = :tenant AND state = 'pending'
                      AND ((plan_id IS NOT NULL AND plan_id = :plan)
                        OR (move_id IS NOT NULL AND move_id = :move)
                        OR (replen_id IS NOT NULL AND replen_id = :replen))
                    ORDER BY created_at DESC LIMIT 1
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "plan": str(payload.subject_id) if payload.subject_type == "plan" else None,
                    "move": str(payload.subject_id) if payload.subject_type == "move" else None,
                    "replen": str(payload.subject_id) if payload.subject_type == "replen" else None,
                },
            )
            .mappings()
            .first()
        )
        if existing is not None:
            if existing["digest"] != payload.digest:
                raise DomainError(409, "CONFLICT", "该对象已有待审批申请，且内容摘要不同")
            return 201, {
                "id": str(existing["id"]),
                "row_ver": int(existing["row_ver"]),
                "state": "pending",
                "trace": context.trace,
            }

        route = _match_route(
            context,
            org_id=meta["org_id"],
            currency=meta["currency"],
            level=meta["level"],
            amount=meta["amount"],
        )
        now = datetime.now(UTC)
        row = (
            context.session.execute(
                text(
                    """
                    INSERT INTO decide.approval
                      (tenant_id, plan_id, move_id, replen_id, route_id, applicant_id,
                       digest, chain, state, expires_at)
                    VALUES (:tenant, :plan, :move, :replen, :route, :applicant,
                            :digest, CAST(:chain AS jsonb), 'pending', :expires)
                    RETURNING id, row_ver
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "plan": str(payload.subject_id) if payload.subject_type == "plan" else None,
                    "move": str(payload.subject_id) if payload.subject_type == "move" else None,
                    "replen": str(payload.subject_id) if payload.subject_type == "replen" else None,
                    "route": str(route["id"]),
                    "applicant": str(context.principal.person_id),
                    "digest": payload.digest,
                    "chain": json.dumps(route["steps_list"]),
                    "expires": now + APPROVAL_TTL,
                },
            )
            .mappings()
            .one()
        )
        write_audit(
            context,
            operation="approvals.submit",
            object_key=f"approval:{row['id']}",
            reason=f"提交审批 {payload.subject_type}:{payload.subject_id}，路由 {route['id']}",
            digest=digest_of(
                "approvals.submit", row["id"], payload.subject_type, payload.subject_id,
                payload.digest, payload.snapshot_id,
            ),
        )
        return 201, {
            "id": str(row["id"]),
            "row_ver": int(row["row_ver"]),
            "state": "pending",
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="approvals.submit",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.post("/approvals/withdraw")
def withdraw_approval(
    payload: ApprovalsWithdrawInput,
    context: Annotated[RequestContext, Depends(require_permission("approvals.withdraw"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        approval = (
            context.session.execute(
                text(
                    """
                    SELECT id, applicant_id, state, row_ver FROM decide.approval
                    WHERE tenant_id = :tenant AND id = :id FOR UPDATE
                    """
                ),
                {"tenant": str(context.tenant_id), "id": str(payload.id)},
            )
            .mappings()
            .first()
        )
        if approval is None:
            raise DomainError(404, "NOT_VISIBLE", "审批申请不存在或不可见")
        if int(approval["row_ver"]) != payload.expected_version:
            raise DomainError(
                409,
                "CONFLICT",
                "审批版本已变化，请刷新后重试",
                current_version=int(approval["row_ver"]),
            )
        if approval["applicant_id"] != context.principal.person_id:
            raise DomainError(403, "DENIED", "只有申请人可以撤回审批申请")
        if approval["state"] != "pending":
            raise DomainError(409, "CONFLICT", "仅在批准前且待审批状态可以撤回")
        updated = context.session.execute(
            text(
                """
                UPDATE decide.approval SET state = 'void'
                WHERE tenant_id = :tenant AND id = :id RETURNING row_ver
                """
            ),
            {"tenant": str(context.tenant_id), "id": str(payload.id)},
        ).scalar_one()
        write_audit(
            context,
            operation="approvals.withdraw",
            object_key=f"approval:{payload.id}",
            reason=payload.reason,
            digest=digest_of("approvals.withdraw", payload.id, payload.reason),
        )
        return 200, {
            "id": str(payload.id),
            "row_ver": int(updated),
            "state": "void",
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="approvals.withdraw",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.post("/approvals/vote")
def vote_approval(
    payload: ApprovalsVoteInput,
    context: Annotated[RequestContext, Depends(require_permission("approvals.vote"))],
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
                {"tenant": str(context.tenant_id), "id": str(payload.id)},
            )
            .mappings()
            .first()
        )
        if approval is None:
            raise DomainError(404, "NOT_VISIBLE", "审批申请不存在或不可见")
        meta = subject_org_and_meta(
            context,
            "plan" if approval["plan_id"] else "move" if approval["move_id"] else "replen",
            approval["plan_id"] or approval["move_id"] or approval["replen_id"],
        )
        if meta is None or meta["org_id"] != context.org_id:
            raise DomainError(404, "NOT_VISIBLE", "审批申请不存在或不可见")
        if int(approval["row_ver"]) != payload.expected_version:
            raise DomainError(
                409,
                "CONFLICT",
                "审批版本已变化，请刷新后重试",
                current_version=int(approval["row_ver"]),
            )
        if approval["state"] != "pending":
            raise DomainError(409, "CONFLICT", "审批已结束，不能继续表决")
        if approval["expires_at"] <= datetime.now(UTC):
            raise DomainError(409, "CONFLICT", "审批已过期，不能继续表决")
        if approval["digest"] != payload.digest:
            raise DomainError(409, "CONFLICT", "审批内容摘要不一致，请刷新后重试")
        if approval["applicant_id"] == context.principal.person_id:
            audit_denied(
                tenant_id=context.tenant_id,
                actor_id=context.principal.person_id,
                operation="approvals.vote",
                object_key=f"approval:{payload.id}",
                reason="申请人不能审批本人申请",
                trace=context.trace,
            )
            raise DomainError(403, "DENIED", "申请人不能审批本人申请（切换岗位仍按自然人校验）")

        steps = chain_steps(approval["chain"])
        if payload.step not in steps:
            raise DomainError(422, "RULE_FAILED", "审批步骤不存在", field="step")
        existing_vote = context.session.execute(
            text(
                """
                SELECT id FROM decide.vote
                WHERE tenant_id = :tenant AND approval_id = :approval
                  AND step = :step AND reviewer_id = :reviewer
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "approval": str(payload.id),
                "step": payload.step,
                "reviewer": str(context.principal.person_id),
            },
        ).first()
        if existing_vote is not None:
            raise DomainError(409, "CONFLICT", "已在该审批节点表决，不能重复投票")
        approved_votes = context.session.execute(
            text(
                """
                SELECT step FROM decide.vote
                WHERE tenant_id = :tenant AND approval_id = :approval AND verdict = 'approve'
                """
            ),
            {"tenant": str(context.tenant_id), "approval": str(payload.id)},
        ).scalars().all()
        approved_set = {int(s) for s in approved_votes}
        pending_steps = [step for step in steps if step not in approved_set]
        current_step = pending_steps[0] if pending_steps else steps[-1]
        if payload.step != current_step:
            raise DomainError(
                422, "RULE_FAILED", f"请按审批顺序在当前节点（第 {current_step} 步）表决", field="step"
            )
        try:
            context.session.execute(
                text(
                    """
                    INSERT INTO decide.vote
                      (tenant_id, approval_id, reviewer_id, step, verdict, reason)
                    VALUES (:tenant, :approval, :reviewer, :step, :verdict, :reason)
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "approval": str(payload.id),
                    "reviewer": str(context.principal.person_id),
                    "step": payload.step,
                    "verdict": payload.verdict,
                    "reason": payload.reason,
                },
            )
        except IntegrityError as exc:
            raise DomainError(409, "CONFLICT", "同一节点重复表决") from exc

        new_state = "pending"
        new_ver = int(approval["row_ver"])
        if payload.verdict == "reject":
            new_ver = int(
                context.session.execute(
                    text(
                        """
                        UPDATE decide.approval SET state = 'rejected'
                        WHERE tenant_id = :tenant AND id = :id RETURNING row_ver
                        """
                    ),
                    {"tenant": str(context.tenant_id), "id": str(payload.id)},
                ).scalar_one()
            )
            new_state = "rejected"
        else:
            approved_set.add(payload.step)
            if all(step in approved_set for step in steps):
                new_ver = int(
                    context.session.execute(
                        text(
                            """
                            UPDATE decide.approval SET state = 'approved'
                            WHERE tenant_id = :tenant AND id = :id RETURNING row_ver
                            """
                        ),
                        {"tenant": str(context.tenant_id), "id": str(payload.id)},
                    ).scalar_one()
                )
                new_state = "approved"
                refreshed = dict(approval)
                refreshed["state"] = "approved"
                refreshed["row_ver"] = new_ver
                _create_outbox_actions(context, refreshed)

        write_audit(
            context,
            operation="approvals.vote",
            object_key=f"approval:{payload.id}",
            reason=f"{payload.verdict}：{payload.reason}",
            digest=digest_of(
                "approvals.vote", payload.id, payload.step, payload.verdict, payload.reason
            ),
        )
        return 200, {
            "id": str(payload.id),
            "row_ver": new_ver,
            "state": new_state,
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="approvals.vote",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.get("/approvals")
def list_approvals(
    context: Annotated[RequestContext, Depends(require_permission("approvals.read"))],
    id: Annotated[UUID | None, Query()] = None,
    applicant_id: Annotated[UUID | None, Query()] = None,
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
    if applicant_id is not None:
        clauses.append("a.applicant_id = :applicant_id")
        params["applicant_id"] = str(applicant_id)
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
        SELECT a.id, a.row_ver, a.applicant_id, a.route_id, a.digest, a.state,
               a.chain, a.expires_at, a.created_at
        FROM decide.approval a
        LEFT JOIN decide.plan p ON p.tenant_id = a.tenant_id AND p.id = a.plan_id
        LEFT JOIN decide.scene sc ON sc.tenant_id = p.tenant_id AND sc.id = p.scene_id
        LEFT JOIN risk.risk pr ON pr.tenant_id = sc.tenant_id AND pr.id = sc.risk_id
        LEFT JOIN logi.move mv ON mv.tenant_id = a.tenant_id AND mv.id = a.move_id
        LEFT JOIN logi.site mv_site ON mv_site.tenant_id = mv.tenant_id AND mv_site.id = mv.origin_id
        LEFT JOIN logi.replen rp ON rp.tenant_id = a.tenant_id AND rp.id = a.replen_id
        LEFT JOIN logi.site rp_site ON rp_site.tenant_id = rp.tenant_id AND rp_site.id = rp.site_id
        WHERE """ + " AND ".join(clauses) + " ORDER BY a.created_at DESC, a.id DESC"
    )
    all_rows = context.session.execute(text(sql), params).mappings().all()
    offset = _decode_offset(cursor) if cursor else 0
    page = all_rows[offset : offset + limit]
    approvals_ids = [row["id"] for row in page]
    votes: dict[str, set[int]] = {}
    if approvals_ids:
        vote_rows = context.session.execute(
            text(
                """
                SELECT approval_id, step FROM decide.vote
                WHERE tenant_id = :tenant AND approval_id = ANY(CAST(:ids AS uuid[]))
                  AND verdict = 'approve'
                """
            ),
            {"tenant": str(context.tenant_id), "ids": [str(i) for i in approvals_ids]},
        ).all()
        for approval_id, step in vote_rows:
            votes.setdefault(str(approval_id), set()).add(int(step))

    items: list[dict[str, Any]] = []
    for row in page:
        steps = chain_steps(row["chain"])
        approved = votes.get(str(row["id"]), set())
        pending = [step for step in steps if step not in approved]
        current_step = pending[0] if pending else (steps[-1] if steps else 1)
        items.append(
            {
                "id": str(row["id"]),
                "row_ver": int(row["row_ver"]),
                "applicant_id": str(row["applicant_id"]),
                "route_id": str(row["route_id"]),
                "digest": row["digest"],
                "state": row["state"],
                "step": current_step,
                "expires_at": row["expires_at"].isoformat(),
            }
        )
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
