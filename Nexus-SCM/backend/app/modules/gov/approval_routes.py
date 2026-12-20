"""系统管理 / 审批流程：金额区间配置、跨组织试算、代理期限与在途改签。

口径：
- 审批路由按组织、币种、风险等级维护金额区间 [min_amt, max_amt)，端点相接不重叠；
  配置时按生效时刻检查同组织/币种/等级已有路由，首段必须从 0 起，内部缺口或重叠阻止发布；
  步骤引用须存在且不得成环，结束步骤不得再指定下一步；
- 试算按申请人有效授权组织、风险等级、币种与金额匹配在途生效路由，按步骤名称/条件匹配
  角色授权持有人，并加入授权期内且代理人有效的代理；本人自批一律排除并阻断，代理到期
  不生效；审批人不可用或代理到期导致无可用审批人时进入升级队列而不自动放行；
- 代理授权须在有效授权期内；到期代理仍保留记录但在试算中忽略并列出原因；
- 在途改签保留原审批实例与原链不变（原实例置 void），新建待审批实例绑定目标路由，并在
  新链中保存原链与重新授权记录；新审批实例创建后沿用原计划/调拨/补货对象。
"""

from __future__ import annotations

import base64
import json
import re
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.core.canonical import digest
from app.core.deps import RequestContext, require_permission
from app.core.errors import DomainError
from app.core.idempotency import execute_idempotent, validate_key
from app.core.jobs import JobResult, create_job, finish_job, start_job

router = APIRouter(tags=["系统管理"])
DEFAULT_LIMIT = 30
MAX_LIMIT = 100
AMOUNT_PATTERN = re.compile(r"^(0|[1-9][0-9]{0,15})(\.[0-9]{1,6})?$")
CURRENCY_PATTERN = re.compile(r"^[A-Z]{3}$")
QUANT = Decimal("0.000001")


class RouteStep(BaseModel):
    model_config = ConfigDict(extra="forbid")

    step: int = Field(ge=1)
    kind: Literal["review", "tool", "branch", "end"]
    name: str = Field(min_length=1, max_length=2000)
    next: list[int] = Field(max_length=100)
    condition: str | None = Field(default=None, min_length=1, max_length=2000)


class ApprovalConfigureInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    level: int = Field(ge=1)
    min_amt: str = Field(pattern=r"^(0|[1-9][0-9]{0,15})(\.[0-9]{1,6})?$")
    max_amt: str | None = Field(
        default=None, pattern=r"^[1-9][0-9]{0,15}(\.[0-9]{1,6})?$|^0\.[0-9]{0,5}[1-9][0-9]*$"
    )
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    steps: list[RouteStep] = Field(min_length=1, max_length=100)
    valid_from: datetime


class ApprovalPreviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    subject_id: UUID
    amount: str = Field(pattern=r"^(0|[1-9][0-9]{0,15})(\.[0-9]{1,6})?$")
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    level: int = Field(ge=1)


class ApprovalDelegateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    grant_id: UUID
    delegate_id: UUID
    valid_from: datetime
    valid_to: datetime


class ApprovalRerouteInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)
    approval_id: UUID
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


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _aware(value: datetime, field: str) -> datetime:
    if value.tzinfo is None:
        raise DomainError(422, "RULE_FAILED", f"{field} 必须包含时区", field=field)
    return value.astimezone(UTC)


def _amount(value: Any) -> Decimal:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise DomainError(400, "BAD_INPUT", "金额格式无效", field="amount") from exc
    return number.quantize(QUANT, rounding=ROUND_HALF_UP)


def _amount_text(value: Any) -> str:
    number = _amount(value)
    if number == 0:
        return "0"
    return format(number.normalize(), "f")


def _steps_json(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return []
    if not isinstance(raw, list):
        return []
    return [dict(item) for item in raw if isinstance(item, dict)]


def _validate_steps(steps: list[RouteStep]) -> list[dict[str, Any]]:
    by_id: dict[int, RouteStep] = {}
    for step in steps:
        if step.step in by_id:
            raise DomainError(422, "RULE_FAILED", f"审批步骤编号重复：{step.step}", field="steps")
        by_id[step.step] = step
    for step in steps:
        if step.kind == "end" and step.next:
            raise DomainError(422, "RULE_FAILED", f"结束步骤 {step.step} 不得指定下一步", field="steps")
        if step.kind != "end" and not step.next:
            raise DomainError(422, "RULE_FAILED", f"非结束步骤 {step.step} 必须指定下一步", field="steps")
        for target in step.next:
            if target not in by_id:
                raise DomainError(
                    422,
                    "RULE_FAILED",
                    f"步骤 {step.step} 指向不存在的步骤 {target}",
                    field="steps",
                )
    visiting: set[int] = set()
    visited: set[int] = set()

    def visit(node: int) -> None:
        if node in visiting:
            raise DomainError(422, "RULE_FAILED", "审批步骤存在循环依赖", field="steps")
        if node in visited:
            return
        visiting.add(node)
        for target in by_id[node].next:
            visit(target)
        visiting.remove(node)
        visited.add(node)

    for step_id in by_id:
        visit(step_id)
    if not any(step.kind == "end" for step in steps):
        raise DomainError(422, "RULE_FAILED", "审批步骤缺少结束节点", field="steps")
    return [step.model_dump(mode="json") for step in steps]


def _ordered_steps(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_id = {int(step["step"]): step for step in steps if isinstance(step.get("step"), int)}
    if not by_id:
        return []
    ordered: list[dict[str, Any]] = []
    seen: set[int] = set()

    def walk(node: int) -> None:
        if node in seen or node not in by_id:
            return
        seen.add(node)
        ordered.append(by_id[node])
        for target in by_id[node].get("next", []) or []:
            walk(int(target))

    walk(min(by_id))
    for step_id in sorted(by_id):
        if step_id not in seen:
            ordered.append(by_id[step_id])
    return ordered


def _check_intervals(
    context: RequestContext,
    *,
    level: int,
    currency: str,
    min_amt: Decimal,
    max_amt: Decimal | None,
    valid_from: datetime,
) -> None:
    rows = (
        context.session.execute(
            text(
                """
            SELECT min_amt, max_amt, valid_from, id FROM gov.route
            WHERE tenant_id = :tenant AND org_id = :org AND level = :level
              AND currency = :currency
              AND valid_from <= :vf AND (valid_to IS NULL OR valid_to > :vf)
            """
            ),
            {
                "tenant": str(context.tenant_id),
                "org": str(context.org_id),
                "level": level,
                "currency": currency,
                "vf": valid_from,
            },
        )
        .mappings()
        .all()
    )
    intervals: list[tuple[Decimal, Decimal | None, str]] = []
    for row in rows:
        existing_min = _amount(row["min_amt"])
        existing_max = _amount(row["max_amt"]) if row["max_amt"] is not None else None
        intervals.append((existing_min, existing_max, str(row["id"])))
    intervals.append((min_amt, max_amt, "new"))
    intervals.sort(key=lambda item: (item[0], item[1] is None, item[1] or Decimal(0)))
    if intervals[0][0] > 0:
        raise DomainError(
            422,
            "RULE_FAILED",
            f"金额区间存在缺口：缺少 0 ~ {_amount_text(intervals[0][0])}",
            field="min_amt",
        )
    for previous, current in zip(intervals, intervals[1:], strict=False):
        prev_min, prev_max, _ = previous
        cur_min, cur_max, _ = current
        if prev_max is None:
            raise DomainError(
                422,
                "RULE_FAILED",
                f"金额区间重叠：无上界区间（起点 {_amount_text(prev_min)}）与 {_amount_text(cur_min)} 起区间重叠",
                field="min_amt",
            )
        if cur_min < prev_max:
            raise DomainError(
                422,
                "RULE_FAILED",
                f"金额区间重叠：{_amount_text(cur_min)} ~ {_amount_text(cur_max) if cur_max is not None else '∞'} "
                f"与 {_amount_text(prev_min)} ~ {_amount_text(prev_max)} 重叠",
                field="min_amt",
            )
        if cur_min > prev_max:
            raise DomainError(
                422,
                "RULE_FAILED",
                f"金额区间存在缺口：{_amount_text(prev_max)} ~ {_amount_text(cur_min)} 未覆盖",
                field="min_amt",
            )


def _audit(
    context: RequestContext, *, operation: str, object_key: str, reason: str, digest_value: str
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
            "digest": digest_value,
        },
    )


def _build_preview(
    context: RequestContext,
    *,
    route: dict[str, Any],
    applicant_id: UUID,
    amount: Decimal,
    currency: str,
    now: datetime,
) -> dict[str, Any]:
    route_org_id = route["org_id"]
    grant_rows = (
        context.session.execute(
            text(
                """
            SELECT g.id, g.person_id, g.role_code, g.valid_from, g.valid_to,
                   p.identity_key, p.state
            FROM gov.role_grant g
            JOIN gov.person p ON p.tenant_id = g.tenant_id AND p.id = g.person_id
            WHERE g.tenant_id = :tenant AND g.org_id = :org
              AND g.valid_from <= :now AND (g.valid_to IS NULL OR g.valid_to > :now)
            ORDER BY g.role_code, p.identity_key, g.id
            """
            ),
            {"tenant": str(context.tenant_id), "org": str(route_org_id), "now": now},
        )
        .mappings()
        .all()
    )
    grants = [dict(row) for row in grant_rows]
    grant_ids = [str(grant["id"]) for grant in grants]
    delegations: list[dict[str, Any]] = []
    if grant_ids:
        delegation_rows = (
            context.session.execute(
                text(
                    """
                SELECT d.id, d.grant_id, d.delegate_id, d.valid_from, d.valid_to,
                       p.identity_key, p.state
                FROM gov.delegation d
                JOIN gov.person p ON p.tenant_id = d.tenant_id AND p.id = d.delegate_id
                WHERE d.tenant_id = :tenant AND d.grant_id = ANY(CAST(:ids AS uuid[]))
                ORDER BY d.valid_from, d.id
                """
                ),
                {"tenant": str(context.tenant_id), "ids": grant_ids},
            )
            .mappings()
            .all()
        )
        delegations = [dict(row) for row in delegation_rows]

    def person_available(state: Any) -> bool:
        return str(state or "").strip().lower() in {"active", "enabled", "on_duty"}

    active_delegations: dict[str, list[dict[str, Any]]] = {}
    ignored_delegations: list[dict[str, Any]] = []
    for delegation in delegations:
        start = _as_utc(delegation["valid_from"])
        end = _as_utc(delegation["valid_to"]) if delegation["valid_to"] is not None else None
        if start <= now and (end is None or end > now) and person_available(delegation["state"]):
            active_delegations.setdefault(str(delegation["grant_id"]), []).append(delegation)
        else:
            if end is not None and end <= now:
                reason = "代理已到期，不能代批"
            elif start > now:
                reason = "代理尚未生效"
            else:
                reason = "代理人不可用，不能代批"
            item: dict[str, Any] = {
                "grant_id": str(delegation["grant_id"]),
                "delegate_id": str(delegation["delegate_id"]),
                "reason": reason,
            }
            if end is not None:
                item["valid_to"] = end.isoformat()
            ignored_delegations.append(item)

    steps = _ordered_steps(_steps_json(route["steps"]))
    chain: list[dict[str, Any]] = []
    escalations: list[dict[str, Any]] = []
    self_approval_blocked = False
    for step in steps:
        kind = str(step.get("kind") or "review")
        name = str(step.get("name") or "")
        condition = step.get("condition")
        if kind == "end":
            chain.append(
                {
                    "step": int(step["step"]),
                    "name": name,
                    "kind": kind,
                    "assignees": [],
                    "status": "ready",
                    "note": "结束节点",
                }
            )
            continue
        role_codes = {grant["role_code"] for grant in grants}
        target_role = None
        for candidate in (condition, name):
            if candidate and candidate in role_codes:
                target_role = candidate
                break
        candidate_grants = (
            [grant for grant in grants if grant["role_code"] == target_role] if target_role else grants
        )
        assignees: list[dict[str, Any]] = []
        seen_person: set[str] = set()
        unavailable_count = 0
        own_blocked = False
        for grant in candidate_grants:
            owner_available = person_available(grant["state"])
            if str(grant["person_id"]) == str(applicant_id):
                self_approval_blocked = True
                own_blocked = True
            elif owner_available:
                person_key = str(grant["person_id"])
                if person_key not in seen_person:
                    seen_person.add(person_key)
                    assignees.append(
                        {
                            "person_id": person_key,
                            "identity_key": grant["identity_key"],
                            "via_delegate": False,
                        }
                    )
            else:
                unavailable_count += 1
            for delegation in active_delegations.get(str(grant["id"]), []):
                delegate_id = str(delegation["delegate_id"])
                if delegate_id == str(applicant_id):
                    self_approval_blocked = True
                    own_blocked = True
                    continue
                if delegate_id in seen_person:
                    continue
                seen_person.add(delegate_id)
                assignee: dict[str, Any] = {
                    "person_id": delegate_id,
                    "identity_key": delegation["identity_key"],
                    "via_delegate": True,
                    "delegation_id": str(delegation["id"]),
                }
                if delegation["valid_to"] is not None:
                    assignee["valid_to"] = _as_utc(delegation["valid_to"]).isoformat()
                assignees.append(assignee)
        entry: dict[str, Any] = {
            "step": int(step["step"]),
            "name": name,
            "kind": kind,
            "assignees": assignees,
            "status": "ready" if assignees else "escalated",
        }
        if condition:
            entry["condition"] = condition
        if target_role:
            entry["role_code"] = target_role
        if not assignees:
            reason = (
                "审批人不可用或本人自批已被阻断，无可用审批人"
                if own_blocked or unavailable_count
                else "无可用审批人或代理已到期"
            )
            entry["note"] = reason
            escalations.append(
                {
                    "step": int(step["step"]),
                    "name": name,
                    "reason": reason,
                    "handling": "进入升级队列，不自动放行",
                }
            )
        else:
            entry["note"] = (
                "本人自批已排除，由其他审批人或有效代理处理" if own_blocked else "已匹配可用审批人"
            )
        chain.append(entry)
    if escalations:
        decision = "escalated"
        note = "存在不可用审批步骤，已进入升级队列，不自动放行"
    elif self_approval_blocked:
        decision = "blocked_self_approval"
        note = "本人自批已阻断；其余步骤存在独立审批人，可继续审批"
    else:
        decision = "ready"
        note = "路由匹配成功，审批人可用且代理在有效期内"
    return {
        "route_id": str(route["id"]),
        "route_org_id": str(route_org_id),
        "route_org_code": route.get("org_code") or "",
        "route_level": int(route["level"]),
        "amount": _amount_text(amount),
        "currency": currency,
        "chain": chain,
        "escalations": escalations,
        "ignored_delegations": ignored_delegations,
        "self_approval_blocked": self_approval_blocked,
        "decision": decision,
        "note": note,
    }


def _load_route(context: RequestContext, route_id: UUID, *, org_id: UUID | None = None) -> dict[str, Any]:
    row = (
        context.session.execute(
            text(
                """
            SELECT r.id, r.row_ver, r.org_id, o.code AS org_code, r.level, r.min_amt,
                   r.max_amt, r.currency, r.steps, r.valid_from, r.valid_to, r.created_at
            FROM gov.route r
            JOIN gov.org o ON o.tenant_id = r.tenant_id AND o.id = r.org_id
            WHERE r.tenant_id = :tenant AND r.id = :id
            """
            ),
            {"tenant": str(context.tenant_id), "id": str(route_id)},
        )
        .mappings()
        .first()
    )
    if row is None:
        raise DomainError(404, "NOT_VISIBLE", "审批路由不存在或不可见", field="id")
    target_org = org_id or context.org_id
    if row["org_id"] != target_org:
        raise DomainError(404, "NOT_VISIBLE", "审批路由不存在或不可见", field="id")
    return dict(row)


@router.post("/approval-routes/configure", status_code=201)
def configure_approval_route(
    payload: ApprovalConfigureInput,
    context: Annotated[RequestContext, Depends(require_permission("approval-routes.configure"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        valid_from = _aware(payload.valid_from, "valid_from")
        if not AMOUNT_PATTERN.match(payload.min_amt):
            raise DomainError(400, "BAD_INPUT", "金额下界格式无效", field="min_amt")
        if not CURRENCY_PATTERN.match(payload.currency):
            raise DomainError(400, "BAD_INPUT", "币种须为三位大写字母", field="currency")
        min_amt = _amount(payload.min_amt)
        max_amt: Decimal | None = None
        if payload.max_amt is not None:
            if not AMOUNT_PATTERN.match(payload.max_amt):
                raise DomainError(400, "BAD_INPUT", "金额上界格式无效", field="max_amt")
            max_amt = _amount(payload.max_amt)
            if max_amt <= min_amt:
                raise DomainError(422, "RULE_FAILED", "金额上界必须大于下界", field="max_amt")
        steps = _validate_steps(payload.steps)
        _check_intervals(
            context,
            level=payload.level,
            currency=payload.currency,
            min_amt=min_amt,
            max_amt=max_amt,
            valid_from=valid_from,
        )
        route_id = uuid4()
        try:
            row_ver = context.session.execute(
                text(
                    """
                    INSERT INTO gov.route
                      (tenant_id, id, org_id, level, min_amt, max_amt, currency, steps, valid_from)
                    VALUES (:tenant, :id, :org, :level, CAST(:min_amt AS numeric),
                            CAST(:max_amt AS numeric), :currency, CAST(:steps AS jsonb), :valid_from)
                    RETURNING row_ver
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "id": str(route_id),
                    "org": str(context.org_id),
                    "level": payload.level,
                    "min_amt": str(min_amt),
                    "max_amt": str(max_amt) if max_amt is not None else None,
                    "currency": payload.currency,
                    "steps": json.dumps(steps, ensure_ascii=False),
                    "valid_from": valid_from,
                },
            ).scalar_one()
        except IntegrityError as exc:
            raise DomainError(409, "CONFLICT", "相同审批路由已存在") from exc
        route_digest = digest(
            "approval-route/v1",
            route_id,
            context.org_id,
            payload.level,
            _amount_text(min_amt),
            _amount_text(max_amt) if max_amt is not None else None,
            payload.currency,
            steps,
            valid_from.isoformat(),
        )
        _audit(
            context,
            operation="approval-routes.configure",
            object_key=f"route:{route_id}",
            reason=(
                f"配置审批路由：组织 {context.org_id} 等级 {payload.level} {payload.currency} "
                f"[{_amount_text(min_amt)}, {_amount_text(max_amt) if max_amt is not None else '∞'})，"
                f"步骤 {len(steps)} 个，生效 {valid_from.isoformat()}；区间端点检查无重叠无缺口"
            ),
            digest_value=route_digest,
        )
        return 201, {
            "id": str(route_id),
            "row_ver": int(row_ver),
            "state": "active" if valid_from <= datetime.now(UTC) else "scheduled",
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="approval-routes.configure",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.post("/approval-routes/preview", status_code=202)
def preview_approval_route(
    payload: ApprovalPreviewInput,
    context: Annotated[RequestContext, Depends(require_permission("approval-routes.preview"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        amount = _amount(payload.amount)
        now = datetime.now(UTC)
        subject = (
            context.session.execute(
                text("SELECT id, identity_key, state FROM gov.person WHERE tenant_id = :tenant AND id = :id"),
                {"tenant": str(context.tenant_id), "id": str(payload.subject_id)},
            )
            .mappings()
            .first()
        )
        if subject is None:
            raise DomainError(404, "NOT_VISIBLE", "申请人不存在或不可见", field="subject_id")
        org_rows = context.session.execute(
            text(
                """
                SELECT DISTINCT g.org_id FROM gov.role_grant g
                WHERE g.tenant_id = :tenant AND g.person_id = :person
                  AND g.valid_from <= :now AND (g.valid_to IS NULL OR g.valid_to > :now)
                """
            ),
            {"tenant": str(context.tenant_id), "person": str(payload.subject_id), "now": now},
        ).all()
        org_ids = [str(row[0]) for row in org_rows]
        if not org_ids:
            raise DomainError(
                422, "RULE_FAILED", "申请人无有效授权组织，不能匹配审批路由", field="subject_id"
            )
        route_row = (
            context.session.execute(
                text(
                    """
                SELECT r.id, r.row_ver, r.org_id, o.code AS org_code, r.level, r.min_amt,
                       r.max_amt, r.currency, r.steps, r.valid_from, r.valid_to, r.created_at
                FROM gov.route r
                JOIN gov.org o ON o.tenant_id = r.tenant_id AND o.id = r.org_id
                WHERE r.tenant_id = :tenant AND r.org_id = ANY(CAST(:orgs AS uuid[]))
                  AND r.level = :level AND r.currency = :currency
                  AND r.valid_from <= :now AND (r.valid_to IS NULL OR r.valid_to > :now)
                  AND r.min_amt <= CAST(:amount AS numeric)
                  AND (r.max_amt IS NULL OR r.max_amt > CAST(:amount AS numeric))
                ORDER BY (r.org_id = CAST(:current_org AS uuid)) DESC,
                         r.valid_from DESC, r.id DESC
                LIMIT 1
                """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "orgs": org_ids,
                    "level": payload.level,
                    "currency": payload.currency,
                    "now": now,
                    "amount": str(amount),
                    "current_org": str(context.org_id),
                },
            )
            .mappings()
            .first()
        )
        if route_row is None:
            raise DomainError(
                422,
                "RULE_FAILED",
                f"无匹配审批路由：等级 {payload.level}，金额 {_amount_text(amount)} {payload.currency}，阻断申请",
                field="level",
            )
        route = dict(route_row)
        preview = _build_preview(
            context,
            route=route,
            applicant_id=payload.subject_id,
            amount=amount,
            currency=payload.currency,
            now=now,
        )
        job_id, _ = create_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            job_key=f"approval-routes.preview:{payload.subject_id}:{uuid4()}",
            kind="approval-routes.preview",
        )
        start_job(context.session, tenant_id=context.tenant_id, job_id=job_id)
        finish_job(
            context.session,
            tenant_id=context.tenant_id,
            job_id=job_id,
            state="succeeded",
            result=JobResult(result_ids=[route["id"]], progress=100),
        )
        _audit(
            context,
            operation="approval-routes.preview",
            object_key=f"route:{route['id']}",
            reason=(
                f"试算审批路线：申请人 {subject['identity_key']}，等级 {payload.level}，"
                f"金额 {_amount_text(amount)} {payload.currency}，匹配组织 {route['org_code']} "
                f"路由 {route['id']}，决策 {preview['decision']}，"
                f"升级队列 {len(preview['escalations'])} 项，忽略代理 {len(preview['ignored_delegations'])} 项"
            ),
            digest_value=digest("approval-routes.preview/v1", route["id"], preview, now.isoformat()),
        )
        return 202, {
            "job_id": str(job_id),
            "state": "queued",
            "trace": context.trace,
            "preview": preview,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="approval-routes.preview",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.post("/approval-routes/delegate", status_code=201)
def delegate_approval_grant(
    payload: ApprovalDelegateInput,
    context: Annotated[RequestContext, Depends(require_permission("approval-routes.delegate"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        valid_from = _aware(payload.valid_from, "valid_from")
        valid_to = _aware(payload.valid_to, "valid_to")
        if valid_to <= valid_from:
            raise DomainError(422, "RULE_FAILED", "代理授权截止必须晚于起始时间", field="valid_to")
        grant = (
            context.session.execute(
                text(
                    """
                SELECT g.id, g.person_id, g.org_id, g.role_code, p.identity_key
                FROM gov.role_grant g
                JOIN gov.person p ON p.tenant_id = g.tenant_id AND p.id = g.person_id
                WHERE g.tenant_id = :tenant AND g.id = :id
                """
                ),
                {"tenant": str(context.tenant_id), "id": str(payload.grant_id)},
            )
            .mappings()
            .first()
        )
        if grant is None or grant["org_id"] != context.org_id:
            raise DomainError(404, "NOT_VISIBLE", "角色授权不存在或不可见", field="grant_id")
        delegate = (
            context.session.execute(
                text("SELECT id, identity_key, state FROM gov.person WHERE tenant_id = :tenant AND id = :id"),
                {"tenant": str(context.tenant_id), "id": str(payload.delegate_id)},
            )
            .mappings()
            .first()
        )
        if delegate is None:
            raise DomainError(404, "NOT_VISIBLE", "代理人不存在或不可见", field="delegate_id")
        if str(payload.delegate_id) == str(grant["person_id"]):
            raise DomainError(422, "RULE_FAILED", "不能向角色授权本人设置代理", field="delegate_id")
        delegation_id = uuid4()
        try:
            row_ver = context.session.execute(
                text(
                    """
                    INSERT INTO gov.delegation
                      (tenant_id, id, grant_id, delegate_id, valid_from, valid_to)
                    VALUES (:tenant, :id, :grant, :delegate, :valid_from, :valid_to)
                    RETURNING row_ver
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "id": str(delegation_id),
                    "grant": str(payload.grant_id),
                    "delegate": str(payload.delegate_id),
                    "valid_from": valid_from,
                    "valid_to": valid_to,
                },
            ).scalar_one()
        except IntegrityError as exc:
            raise DomainError(409, "CONFLICT", "同一角色授权的代理授权已存在") from exc
        now = datetime.now(UTC)
        if valid_from <= now < valid_to:
            state = "active"
        elif now < valid_from:
            state = "scheduled"
        else:
            state = "expired"
        _audit(
            context,
            operation="approval-routes.delegate",
            object_key=f"grant:{payload.grant_id}",
            reason=(
                f"设置代理授权：角色授权 {grant['role_code']}（{grant['identity_key']}）"
                f"在 {valid_from.isoformat()} ~ {valid_to.isoformat()} 授权给 "
                f"{delegate['identity_key']}，当前状态 {state}；仅授权期内允许代审，到期自动失效"
            ),
            digest_value=digest(
                "approval-routes.delegate/v1",
                payload.grant_id,
                payload.delegate_id,
                valid_from.isoformat(),
                valid_to.isoformat(),
            ),
        )
        return 201, {
            "id": str(delegation_id),
            "row_ver": int(row_ver),
            "state": state,
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="approval-routes.delegate",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.post("/approval-routes/reroute", status_code=202)
def reroute_approval(
    payload: ApprovalRerouteInput,
    context: Annotated[RequestContext, Depends(require_permission("approval-routes.reroute"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)
    reason = payload.reason.strip()
    if not reason:
        raise DomainError(400, "BAD_INPUT", "改签原因不能为空", field="reason")

    def handler() -> tuple[int, dict[str, Any]]:
        approval = (
            context.session.execute(
                text(
                    """
                SELECT a.id, a.row_ver, a.plan_id, a.move_id, a.replen_id, a.route_id,
                       a.applicant_id, a.digest, a.chain, a.state, a.expires_at,
                       r.org_id AS route_org_id
                FROM decide.approval a
                JOIN gov.route r ON r.tenant_id = a.tenant_id AND r.id = a.route_id
                WHERE a.tenant_id = :tenant AND a.id = :id
                FOR UPDATE OF a
                """
                ),
                {"tenant": str(context.tenant_id), "id": str(payload.approval_id)},
            )
            .mappings()
            .first()
        )
        if approval is None or approval["route_org_id"] != context.org_id:
            raise DomainError(404, "NOT_VISIBLE", "审批实例不存在或不可见", field="approval_id")
        if approval["state"] != "pending":
            raise DomainError(409, "CONFLICT", "仅待审批实例可改签在途审批路径", field="approval_id")
        if payload.id == payload.approval_id:
            if int(approval["row_ver"]) != payload.expected_version:
                raise DomainError(
                    409,
                    "CONFLICT",
                    "审批实例版本已变化，不能静默覆盖",
                    current_version=int(approval["row_ver"]),
                )
            target_route = _load_route(context, approval["route_id"])
        else:
            target_route = _load_route(context, payload.id)
            if int(target_route["row_ver"]) != payload.expected_version:
                raise DomainError(
                    409,
                    "CONFLICT",
                    "目标审批路由版本已变化，不能静默覆盖",
                    current_version=int(target_route["row_ver"]),
                )
        now = datetime.now(UTC)
        old_chain_raw = approval["chain"]
        if isinstance(old_chain_raw, str):
            try:
                old_chain = json.loads(old_chain_raw)
            except json.JSONDecodeError:
                old_chain = {"raw": old_chain_raw}
        else:
            old_chain = old_chain_raw if isinstance(old_chain_raw, dict) else {"raw": old_chain_raw}
        preview = _build_preview(
            context,
            route=target_route,
            applicant_id=approval["applicant_id"],
            amount=Decimal("0"),
            currency=str(target_route["currency"]),
            now=now,
        )
        new_approval_id = uuid4()
        original_chain = old_chain.get("original_chain", old_chain)
        existing_reauth = old_chain.get("reauthorizations")
        if not isinstance(existing_reauth, list):
            existing_reauth = []
        reauth_entry = {
            "at": now.isoformat(),
            "by": str(context.principal.person_id),
            "reason": reason,
            "from_approval_id": str(approval["id"]),
            "to_approval_id": str(new_approval_id),
            "from_route_id": str(approval["route_id"]),
            "to_route_id": str(target_route["id"]),
            "previous_chain": old_chain,
        }
        new_chain = {
            "steps": preview["chain"],
            "escalations": preview["escalations"],
            "ignored_delegations": preview["ignored_delegations"],
            "self_approval_blocked": preview["self_approval_blocked"],
            "decision": preview["decision"],
            "note": preview["note"],
            "route_id": str(target_route["id"]),
            "original_chain": original_chain,
            "original_approval_id": old_chain.get("original_approval_id", str(approval["id"])),
            "original_route_id": old_chain.get("original_route_id", str(approval["route_id"])),
            "reauthorizations": [*existing_reauth, reauth_entry],
        }
        expires_at = _as_utc(approval["expires_at"])
        if expires_at <= now:
            expires_at = now + timedelta(hours=24)
        new_digest = digest(
            "approval-reroute/v1",
            approval["digest"],
            target_route["id"],
            new_chain,
            now.isoformat(),
        )
        context.session.execute(
            text(
                """
                INSERT INTO decide.approval
                  (tenant_id, id, plan_id, move_id, replen_id, route_id, applicant_id,
                   digest, chain, state, expires_at)
                VALUES (:tenant, :id, :plan, :move, :replen, :route, :applicant,
                        :digest, CAST(:chain AS jsonb), 'pending', :expires_at)
                RETURNING row_ver
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "id": str(new_approval_id),
                "plan": str(approval["plan_id"]) if approval["plan_id"] is not None else None,
                "move": str(approval["move_id"]) if approval["move_id"] is not None else None,
                "replen": str(approval["replen_id"]) if approval["replen_id"] is not None else None,
                "route": str(target_route["id"]),
                "applicant": str(approval["applicant_id"]),
                "digest": new_digest,
                "chain": json.dumps(new_chain, ensure_ascii=False),
                "expires_at": expires_at,
            },
        ).scalar_one()
        context.session.execute(
            text(
                """
                UPDATE decide.approval SET state = 'void'
                WHERE tenant_id = :tenant AND id = :id
                """
            ),
            {"tenant": str(context.tenant_id), "id": str(approval["id"])},
        )
        job_id, _ = create_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            job_key=f"approval-routes.reroute:{new_approval_id}",
            kind="approval-routes.reroute",
        )
        start_job(context.session, tenant_id=context.tenant_id, job_id=job_id)
        finish_job(
            context.session,
            tenant_id=context.tenant_id,
            job_id=job_id,
            state="succeeded",
            result=JobResult(result_ids=[new_approval_id], progress=100),
        )
        _audit(
            context,
            operation="approval-routes.reroute",
            object_key=f"approval:{new_approval_id}",
            reason=(
                f"在途审批改签：原审批 {approval['id']} 保留原链并置 void，新审批 {new_approval_id} "
                f"绑定路由 {target_route['id']}，重新授权记录 {len(new_chain['reauthorizations'])} 条；"
                f"原因 {reason}，决策 {preview['decision']}"
            ),
            digest_value=new_digest,
        )
        return 202, {
            "job_id": str(job_id),
            "state": "queued",
            "trace": context.trace,
            "approval_id": str(new_approval_id),
            "route_id": str(target_route["id"]),
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="approval-routes.reroute",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.get("/approval-routes")
def list_approval_routes(
    context: Annotated[RequestContext, Depends(require_permission("approval-routes.read"))],
    id: Annotated[UUID | None, Query()] = None,
    job_id: Annotated[UUID | None, Query()] = None,
    snapshot_id: Annotated[UUID | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    from_at: Annotated[datetime | None, Query()] = None,
    to_at: Annotated[datetime | None, Query()] = None,
    level: Annotated[int | None, Query(ge=1)] = None,
    currency: Annotated[str | None, Query(min_length=1, max_length=16)] = None,
) -> dict[str, Any]:
    del job_id, snapshot_id
    for name, moment in (("from_at", from_at), ("to_at", to_at)):
        if moment is not None and moment.tzinfo is None:
            raise DomainError(400, "BAD_INPUT", f"{name} 必须包含时区", field=name)
    if from_at is not None and to_at is not None and to_at <= from_at:
        raise DomainError(400, "BAD_INPUT", "时间上界必须晚于下界", field="to_at")
    now = datetime.now(UTC)
    params: dict[str, Any] = {
        "tenant": str(context.tenant_id),
        "org": str(context.org_id),
        "id": str(id) if id else None,
        "level": level,
        "currency": currency,
        "from_at": _as_utc(from_at) if from_at else None,
        "to_at": _as_utc(to_at) if to_at else None,
    }
    where = [
        "r.tenant_id = :tenant",
        "r.org_id = :org",
        "(CAST(:id AS uuid) IS NULL OR r.id = CAST(:id AS uuid))",
        "(CAST(:level AS bigint) IS NULL OR r.level = CAST(:level AS bigint))",
        "(CAST(:currency AS text) IS NULL OR r.currency = CAST(:currency AS text))",
        "(CAST(:from_at AS timestamptz) IS NULL OR r.valid_from >= CAST(:from_at AS timestamptz))",
        "(CAST(:to_at AS timestamptz) IS NULL OR r.valid_from <= CAST(:to_at AS timestamptz))",
    ]
    route_rows = (
        context.session.execute(
            text(
                f"""
            SELECT r.id, r.row_ver, r.org_id, o.code AS org_code, r.level, r.min_amt,
                   r.max_amt, r.currency, r.steps, r.valid_from, r.valid_to, r.created_at
            FROM gov.route r
            JOIN gov.org o ON o.tenant_id = r.tenant_id AND o.id = r.org_id
            WHERE {" AND ".join(where)}
            ORDER BY r.level, r.currency, r.min_amt, r.valid_from DESC, r.id
            """
            ),
            params,
        )
        .mappings()
        .all()
    )
    items: list[dict[str, Any]] = []
    for row in route_rows:
        steps = _steps_json(row["steps"])
        valid_from = _as_utc(row["valid_from"])
        valid_to = _as_utc(row["valid_to"]) if row["valid_to"] is not None else None
        active = valid_from <= now and (valid_to is None or valid_to > now)
        item: dict[str, Any] = {
            "id": str(row["id"]),
            "row_ver": int(row["row_ver"]),
            "org_id": str(row["org_id"]),
            "org_code": row["org_code"],
            "level": int(row["level"]),
            "min_amt": _amount_text(row["min_amt"]),
            "currency": row["currency"],
            "steps": steps,
            "valid_from": valid_from.isoformat(),
            "active": active,
        }
        if row["max_amt"] is not None:
            item["max_amt"] = _amount_text(row["max_amt"])
        if valid_to is not None:
            item["valid_to"] = valid_to.isoformat()
        item["created_at"] = _as_utc(row["created_at"]).isoformat()
        item["digest"] = digest("approval-route-row/v1", item)
        items.append(item)

    approval_rows = (
        context.session.execute(
            text(
                """
            SELECT a.id, a.row_ver, a.route_id, a.applicant_id, a.state, a.chain,
                   a.expires_at, a.digest
            FROM decide.approval a
            JOIN gov.route r ON r.tenant_id = a.tenant_id AND r.id = a.route_id
            WHERE a.tenant_id = :tenant AND r.org_id = :org
            ORDER BY a.created_at DESC, a.id DESC LIMIT 200
            """
            ),
            {"tenant": str(context.tenant_id), "org": str(context.org_id)},
        )
        .mappings()
        .all()
    )
    approvals: list[dict[str, Any]] = []
    for row in approval_rows:
        chain = row["chain"]
        if isinstance(chain, str):
            try:
                chain = json.loads(chain)
            except json.JSONDecodeError:
                chain = {"raw": chain}
        approvals.append(
            {
                "id": str(row["id"]),
                "row_ver": int(row["row_ver"]),
                "route_id": str(row["route_id"]),
                "applicant_id": str(row["applicant_id"]),
                "state": row["state"],
                "chain": chain if isinstance(chain, dict) else {"raw": chain},
                "expires_at": _as_utc(row["expires_at"]).isoformat(),
                "digest": row["digest"],
            }
        )
    delegation_rows = (
        context.session.execute(
            text(
                """
            SELECT d.id, d.row_ver, d.grant_id, d.delegate_id, p.identity_key AS delegate_key,
                   d.valid_from, d.valid_to
            FROM gov.delegation d
            JOIN gov.role_grant g ON g.tenant_id = d.tenant_id AND g.id = d.grant_id
            JOIN gov.person p ON p.tenant_id = d.tenant_id AND p.id = d.delegate_id
            WHERE d.tenant_id = :tenant AND g.org_id = :org
            ORDER BY d.valid_from DESC, d.id LIMIT 200
            """
            ),
            {"tenant": str(context.tenant_id), "org": str(context.org_id)},
        )
        .mappings()
        .all()
    )
    delegations: list[dict[str, Any]] = []
    for row in delegation_rows:
        valid_from = _as_utc(row["valid_from"])
        valid_to = _as_utc(row["valid_to"]) if row["valid_to"] is not None else None
        if valid_from <= now and (valid_to is None or valid_to > now):
            state = "active"
        elif now < valid_from:
            state = "scheduled"
        else:
            state = "expired"
        item = {
            "id": str(row["id"]),
            "row_ver": int(row["row_ver"]),
            "grant_id": str(row["grant_id"]),
            "delegate_id": str(row["delegate_id"]),
            "delegate_key": row["delegate_key"],
            "valid_from": valid_from.isoformat(),
            "state": state,
        }
        if valid_to is not None:
            item["valid_to"] = valid_to.isoformat()
        delegations.append(item)
    grant_rows = (
        context.session.execute(
            text(
                """
            SELECT g.id, g.person_id, p.identity_key, g.role_code, g.org_id,
                   g.valid_from, g.valid_to
            FROM gov.role_grant g
            JOIN gov.person p ON p.tenant_id = g.tenant_id AND p.id = g.person_id
            WHERE g.tenant_id = :tenant AND g.org_id = :org
            ORDER BY g.role_code, p.identity_key, g.id
            """
            ),
            {"tenant": str(context.tenant_id), "org": str(context.org_id)},
        )
        .mappings()
        .all()
    )
    grants = []
    for row in grant_rows:
        vf = _as_utc(row["valid_from"])
        vt = _as_utc(row["valid_to"]) if row["valid_to"] is not None else None
        grant_item: dict[str, Any] = {
            "id": str(row["id"]),
            "person_id": str(row["person_id"]),
            "identity_key": row["identity_key"],
            "role_code": row["role_code"],
            "org_id": str(row["org_id"]),
            "valid_from": vf.isoformat(),
            "active": vf <= now and (vt is None or vt > now),
        }
        if vt is not None:
            grant_item["valid_to"] = vt.isoformat()
        grants.append(grant_item)
    person_rows = (
        context.session.execute(
            text(
                """
            SELECT id, identity_key, state FROM gov.person
            WHERE tenant_id = :tenant ORDER BY identity_key, id LIMIT 400
            """
            ),
            {"tenant": str(context.tenant_id)},
        )
        .mappings()
        .all()
    )
    persons = [
        {"id": str(row["id"]), "identity_key": row["identity_key"], "state": row["state"]}
        for row in person_rows
    ]
    summary = {
        "route_count": len(items),
        "level_count": len({item["level"] for item in items}),
        "currency_count": len({item["currency"] for item in items}),
        "approval_count": len(approvals),
        "delegation_count": len(delegations),
        "note": "金额区间按 [下界, 上界) 比较，首段从 0 开始，重叠或缺口阻止配置；本人自批一律阻断；代理仅在授权期内生效，到期不能代批；审批人不可用时进入升级队列而不自动放行",
    }

    offset = _decode_offset(cursor) if cursor else 0
    response: dict[str, Any] = {
        "items": items[offset : offset + limit],
        "summary": summary,
        "approvals": approvals,
        "delegations": delegations,
        "grants": grants,
        "persons": persons,
        "trace": context.trace,
        "as_of": now.isoformat(),
        "stale": False,
        "redacted": [],
    }
    if offset + limit < len(items):
        response["next_cursor"] = _encode_offset(offset + limit)
    if id is not None and not items:
        raise DomainError(404, "NOT_VISIBLE", "审批路由不存在或不可见", field="id")
    return response
