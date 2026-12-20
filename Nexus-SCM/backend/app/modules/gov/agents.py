"""AI 中心 / 智能体管理：目录、职责与状态、手动运行、暂停、失败趋势与费用汇总。

智能体运行状态与职责、工具白名单、责任组织保存在 ai.agent.trigger_rule JSONB 中
（ai.agent 表结构没有独立 state/org 列）。手动运行通过 F09 隔离网关执行：
- 使用智能体绑定的服务身份在责任组织下重新加载授权；
- 只允许 agent 白名单 ∩ 登记工具 ∩ 当前授权动作 的只读工具；
- 费用受 agent.budget/currency 熔断约束，缺模型时降级返回规则入口；
- 暂停后手动运行与定时触发都不再启动新任务，历史运行与已发动作保留对账。
"""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from app.core.ai_gateway import (
    AiGateway,
    GatewayContext,
    MockModelProvider,
    ModelCircuitBreaker,
    ModelResponse,
    ModelToolInvocation,
    ModelUsage,
    RunLimits,
    ToolRegistry,
    ToolSpec,
)
from app.core.authorization import Scope, load_scope
from app.core.canonical import digest
from app.core.deps import RequestContext, current_scope, require_permission
from app.core.errors import DomainError
from app.core.idempotency import execute_idempotent, validate_key
from app.core.jobs import JobResult, create_job, finish_job, start_job

router = APIRouter(tags=["AI 中心"])
DEFAULT_LIMIT = 30
MAX_LIMIT = 100
AGENT_STATES = ("active", "paused")


class AgentsRunInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)
    snapshot_id: UUID


class AgentsPauseInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)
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


def _config(raw: Any) -> dict[str, Any]:
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return dict(raw) if isinstance(raw, dict) else {}


def _agent_state(cfg: dict[str, Any]) -> str:
    state = str(cfg.get("state", "active"))
    return state if state in AGENT_STATES else "active"


def _agent_org(cfg: dict[str, Any]) -> str | None:
    org = cfg.get("org_id")
    return str(org) if org is not None else None


def _ratio_text(numerator: int, denominator: int) -> str:
    if denominator <= 0:
        return "0"
    value = (Decimal(numerator) / Decimal(denominator)).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    if value == 0:
        return "0"
    text = format(value.normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _num_text(value: Any) -> str:
    if value is None:
        return "0"
    number = value if isinstance(value, Decimal) else Decimal(str(value))
    if number == 0:
        return "0"
    text = format(number.normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _resolve_snapshot(
    context: RequestContext, snapshot_id: UUID | None, *, require: bool = False
) -> dict[str, Any] | None:
    if snapshot_id is not None:
        row = context.session.execute(
            text(
                """
                SELECT id, org_id, cutoff, state
                FROM gov.snapshot
                WHERE tenant_id = :tenant AND id = :id
                """
            ),
            {"tenant": str(context.tenant_id), "id": str(snapshot_id)},
        ).first()
        if row is None or row[1] != context.org_id:
            raise DomainError(404, "NOT_VISIBLE", "快照不存在或不可见", field="snapshot_id")
        if row[3] != "sealed":
            raise DomainError(422, "RULE_FAILED", "快照未封存，不能用于智能体运行", field="snapshot_id")
        return {"id": row[0], "cutoff": row[2]}
    if require:
        raise DomainError(422, "RULE_FAILED", "缺少运行快照", field="snapshot_id")
    row = context.session.execute(
        text(
            """
            SELECT id, cutoff
            FROM gov.snapshot
            WHERE tenant_id = :tenant AND org_id = :org AND state = 'sealed'
            ORDER BY cutoff DESC, id DESC
            LIMIT 1
            """
        ),
        {"tenant": str(context.tenant_id), "org": str(context.org_id)},
    ).first()
    if row is None:
        return None
    return {"id": row[0], "cutoff": row[1]}


def _audit(
    context: RequestContext,
    *,
    operation: str,
    agent_id: UUID,
    reason: str,
    digest_value: str,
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
            "object_key": f"agent:{agent_id}",
            "operation": operation,
            "reason": reason,
            "trace": context.trace,
            "digest": digest_value,
        },
    )


def _select_agent(context: RequestContext, agent_id: UUID, *, lock: bool = False) -> dict[str, Any]:
    suffix = " FOR UPDATE" if lock else ""
    row = (
        context.session.execute(
            text(
                """
                SELECT id, row_ver, identity_id, name, rev, trigger_rule, budget,
                       currency, created_at
                FROM ai.agent
                WHERE tenant_id = :tenant AND id = :id
                """
                + suffix
            ),
            {"tenant": str(context.tenant_id), "id": str(agent_id)},
        )
        .mappings()
        .first()
    )
    if row is None:
        raise DomainError(404, "NOT_VISIBLE", "智能体不存在或不可见")
    data = dict(row)
    data["config"] = _config(data["trigger_rule"])
    if _agent_org(data["config"]) not in (None, str(context.org_id)):
        raise DomainError(404, "NOT_VISIBLE", "智能体不存在或不可见")
    return data


def _inventory_overview(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    del args
    assert ctx.session is not None
    row = ctx.session.execute(
        text(
            """
            SELECT COALESCE(SUM(s.good), 0), COALESCE(SUM(s.blocked), 0),
                   COALESCE(SUM(s.reserved), 0), count(*)
            FROM logi.stock s
            JOIN logi.site st ON st.tenant_id = s.tenant_id AND st.id = s.site_id
            WHERE s.tenant_id = :tenant AND st.org_id = :org
            """
        ),
        {"tenant": str(ctx.tenant_id), "org": str(ctx.org_id)},
    ).one()
    return {
        "kind": "inventory_overview",
        "good": _num_text(row[0]),
        "blocked": _num_text(row[1]),
        "reserved": _num_text(row[2]),
        "batch_count": int(row[3]),
        "scope": "authorized_org_only",
    }


def _task_overview(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    del args
    assert ctx.session is not None
    row = ctx.session.execute(
        text(
            """
            SELECT count(*), count(*) FILTER (WHERE t.state IN ('open', 'active', 'claimed'))
            FROM risk.task t
            JOIN risk.risk r ON r.tenant_id = t.tenant_id AND r.id = t.risk_id
            WHERE t.tenant_id = :tenant AND r.org_id = :org
            """
        ),
        {"tenant": str(ctx.tenant_id), "org": str(ctx.org_id)},
    ).one()
    return {
        "kind": "task_overview",
        "total": int(row[0]),
        "open": int(row[1]),
        "scope": "authorized_org_only",
    }


def _policy_overview(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    del args
    assert ctx.session is not None
    row = ctx.session.execute(
        text(
            """
            SELECT count(*),
                   count(*) FILTER (WHERE thresholds->>'state' = 'active'),
                   count(*) FILTER (WHERE thresholds->>'state' = 'paused')
            FROM risk.policy
            WHERE tenant_id = :tenant AND thresholds->>'org_id' = :org
            """
        ),
        {"tenant": str(ctx.tenant_id), "org": str(ctx.org_id)},
    ).one()
    return {
        "kind": "policy_overview",
        "total": int(row[0]),
        "active": int(row[1]),
        "paused": int(row[2]),
        "scope": "authorized_org_only",
    }


def _registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(
        ToolSpec(
            name="inventory_overview",
            required_action="inventory.read",
            args={},
            handler=_inventory_overview,
            description="汇总授权组织库存良品/冻结/预留（只读）",
        )
    )
    registry.register(
        ToolSpec(
            name="policy_overview",
            required_action="policies.read",
            args={},
            handler=_policy_overview,
            description="汇总授权组织预警规则运行状态（只读）",
        )
    )
    registry.register(
        ToolSpec(
            name="task_overview",
            required_action="tasks.read",
            args={},
            handler=_task_overview,
            description="汇总授权组织协同任务数量（只读）",
        )
    )
    return registry


def _manual_provider() -> MockModelProvider:
    def first(request: Any) -> ModelResponse:
        usage = ModelUsage(prompt_tokens=20, completion_tokens=10, cost=Decimal("0.02"))
        if request.tools:
            tool_name = str(request.tools[0]["name"])
            return ModelResponse(
                tool_calls=(ModelToolInvocation(call_id=f"call-{tool_name}", name=tool_name, arguments={}),),
                usage=usage,
            )
        return ModelResponse(content="当前没有可用授权工具，请直接查看原始单据与规则告警。", usage=usage)

    def second(request: Any) -> ModelResponse:
        usage = ModelUsage(prompt_tokens=25, completion_tokens=12, cost=Decimal("0.02"))
        tool_message = next(
            (message for message in reversed(request.messages) if message.role == "tool"), None
        )
        detail = tool_message.content[:400] if tool_message is not None else "无工具结果"
        return ModelResponse(content=f"已基于授权只读工具汇总：{detail}", usage=usage)

    return MockModelProvider([first, second])


def _execute_agent_run(
    context: RequestContext,
    agent: dict[str, Any],
    cfg: dict[str, Any],
    snapshot: dict[str, Any],
) -> Any:
    try:
        budget = Decimal(str(agent["budget"]))
    except (InvalidOperation, ValueError) as exc:
        raise DomainError(422, "RULE_FAILED", "智能体预算配置无效") from exc
    currency = str(agent["currency"])
    allowed_tools = cfg.get("allowed_tools")
    if not isinstance(allowed_tools, list) or not all(isinstance(item, str) for item in allowed_tools):
        allowed_tools = ["inventory_overview"]
    duty = str(cfg.get("duty") or cfg.get("responsibility") or "运营巡检")
    service_person = agent["identity_id"]

    def scope_provider() -> Scope:
        return load_scope(
            context.session,
            tenant_id=context.tenant_id,
            person_id=service_person,
            org_id=context.org_id,
        )

    scope = scope_provider()
    gateway = AiGateway(
        _manual_provider(),
        registry=_registry(),
        breaker=ModelCircuitBreaker(failure_threshold=2, cooldown_seconds=60),
    )
    try:
        timeout_seconds = float(cfg.get("timeout_seconds") or 10)
    except (TypeError, ValueError):
        timeout_seconds = 10.0
    max_outputs = int(cfg.get("max_outputs") or 10)
    limits = RunLimits(
        max_steps=4,
        max_tool_calls=2,
        max_tokens=2000,
        max_cost=budget,
        currency=currency,
        timeout_seconds=timeout_seconds,
        max_sources=0,
        retrieval_enabled=False,
    )
    gateway_context = GatewayContext(
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        actor_id=service_person,
        scope=scope,
        session=context.session,
        scope_provider=scope_provider,
        trace=f"{context.trace}:agent:{agent['id']}",
        agent_id=agent["id"],
        snapshot_id=snapshot["id"],
        now=datetime.now(UTC),
    )
    return gateway.run(
        context=gateway_context,
        question=f"[{duty}] 请基于授权工具汇总当前运营情况，仅输出授权范围内只读结果。",
        allowed_tools=allowed_tools,
        limits=limits,
        config={
            "agent_rev": int(agent["rev"]),
            "duty": duty,
            "published_config_hash": cfg.get("published_config_hash"),
            "allowed_tools": allowed_tools,
            "zone": cfg.get("zone"),
            "schedule": cfg.get("schedule"),
            "budget": str(agent["budget"]),
            "currency": currency,
            "max_outputs": max_outputs,
        },
        fallback=lambda ctx: "规则降级：模型暂不可用，请查看原始单据、规则告警与手工处置入口。",
    )


@router.post("/agents/run", status_code=202)
def run_agent(
    payload: AgentsRunInput,
    context: Annotated[RequestContext, Depends(require_permission("agents.run"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        agent = _select_agent(context, payload.id, lock=True)
        if int(agent["row_ver"]) != payload.expected_version:
            raise DomainError(
                409,
                "CONFLICT",
                "智能体版本已变化，请刷新后重试",
                current_version=int(agent["row_ver"]),
            )
        cfg = agent["config"]
        if _agent_state(cfg) != "active":
            raise DomainError(409, "CONFLICT", "智能体已停用，不再启动新的运行任务")
        snapshot = _resolve_snapshot(context, payload.snapshot_id, require=True)
        assert snapshot is not None
        job_id, _ = create_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            job_key=f"agents.run:{payload.id}:{snapshot['id']}:{uuid4()}",
            kind="agents.run",
            snapshot_id=snapshot["id"],
        )
        start_job(context.session, tenant_id=context.tenant_id, job_id=job_id)
        try:
            result = _execute_agent_run(context, agent, cfg, snapshot)
        except Exception as exc:
            finish_job(
                context.session,
                tenant_id=context.tenant_id,
                job_id=job_id,
                state="failed",
                result=JobResult(
                    error={
                        "code": "AGENT_RUN_FAILED",
                        "message": f"智能体运行失败：{type(exc).__name__}",
                        "trace": context.trace,
                        "retryable": False,
                    }
                ),
            )
            raise DomainError(422, "RULE_FAILED", "智能体运行失败，请查看任务记录") from exc
        job_state = "succeeded" if result.outcome == "ok" else ("partial" if result.degraded else "failed")
        finish_job(
            context.session,
            tenant_id=context.tenant_id,
            job_id=job_id,
            state=job_state,
            result=JobResult(
                result_ids=[result.run_id],
                progress=100,
                **(
                    {
                        "error": {
                            "code": "AGENT_RUN_NOT_OK",
                            "message": (
                                f"运行结果状态：{result.outcome}"
                                + (f"；{result.stop_reason}" if getattr(result, "stop_reason", None) else "")
                            ),
                            "trace": context.trace,
                            "retryable": False,
                        }
                    }
                    if job_state == "failed"
                    else {}
                ),
            ),
        )
        _audit(
            context,
            operation="agents.run",
            agent_id=payload.id,
            reason=(
                f"手动运行智能体 {agent['name']} rev{int(agent['rev'])}，"
                f"运行 {result.run_id} 结果 {result.outcome}，费用 {result.cost} {result.currency}"
            ),
            digest_value=digest(
                "agents.run",
                payload.id,
                payload.expected_version,
                snapshot["id"],
                result.run_id,
                result.outcome,
                result.config_hash,
            ),
        )
        return 202, {"job_id": str(job_id), "state": "queued", "trace": context.trace}

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="agents.run",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.post("/agents/pause")
def pause_agent(
    payload: AgentsPauseInput,
    context: Annotated[RequestContext, Depends(require_permission("agents.pause"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        agent = _select_agent(context, payload.id, lock=True)
        if int(agent["row_ver"]) != payload.expected_version:
            raise DomainError(
                409,
                "CONFLICT",
                "智能体版本已变化，请刷新后重试",
                current_version=int(agent["row_ver"]),
            )
        cfg = dict(agent["config"])
        if _agent_state(cfg) == "paused":
            raise DomainError(409, "CONFLICT", "智能体已停用，无需重复操作")
        now = datetime.now(UTC)
        cfg["state"] = "paused"
        cfg["paused_at"] = now.isoformat()
        cfg["pause_reason"] = payload.reason
        if "org_id" not in cfg:
            cfg["org_id"] = str(context.org_id)
        updated = context.session.execute(
            text(
                """
                UPDATE ai.agent
                SET trigger_rule = CAST(:trigger_rule AS jsonb)
                WHERE tenant_id = :tenant AND id = :id
                RETURNING row_ver
                """
            ),
            {
                "trigger_rule": json.dumps(cfg, ensure_ascii=False),
                "tenant": str(context.tenant_id),
                "id": str(payload.id),
            },
        ).scalar_one()
        _audit(
            context,
            operation="agents.pause",
            agent_id=payload.id,
            reason=(
                f"停用智能体 {agent['name']}：{payload.reason}；"
                "停止新触发与定时运行，历史运行与已发动作保留对账"
            ),
            digest_value=digest("agents.pause", payload.id, updated, payload.reason, now.isoformat()),
        )
        return 200, {
            "id": str(payload.id),
            "row_ver": int(updated),
            "state": "paused",
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="agents.pause",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.get("/agents")
def list_agents(
    context: Annotated[RequestContext, Depends(require_permission("agents.read"))],
    scope: Annotated[Scope, Depends(current_scope)],
    id: Annotated[UUID | None, Query()] = None,
    job_id: Annotated[UUID | None, Query()] = None,
    snapshot_id: Annotated[UUID | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    from_at: Annotated[datetime | None, Query()] = None,
    to_at: Annotated[datetime | None, Query()] = None,
    state: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    keyword: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
) -> dict[str, Any]:
    del job_id
    for name, moment in (("from_at", from_at), ("to_at", to_at)):
        if moment is not None and moment.tzinfo is None:
            raise DomainError(400, "BAD_INPUT", f"{name} 必须包含时区", field=name)
    if from_at is not None and to_at is not None and to_at <= from_at:
        raise DomainError(400, "BAD_INPUT", "时间上界必须晚于下界", field="to_at")
    if state is not None and state not in AGENT_STATES:
        raise DomainError(400, "BAD_INPUT", "state 仅支持 active/paused", field="state")
    snapshot = _resolve_snapshot(context, snapshot_id)
    clauses = [
        "tenant_id = :tenant",
        "trigger_rule->>'org_id' = :org",
    ]
    params: dict[str, Any] = {
        "tenant": str(context.tenant_id),
        "org": str(context.org_id),
    }
    if id is not None:
        clauses.append("id = :id")
        params["id"] = str(id)
    if from_at is not None:
        clauses.append("created_at >= :from_at")
        params["from_at"] = from_at
    if to_at is not None:
        clauses.append("created_at <= :to_at")
        params["to_at"] = to_at
    sql = (
        "SELECT id, row_ver, identity_id, name, rev, trigger_rule, budget, currency, created_at "
        "FROM ai.agent WHERE " + " AND ".join(clauses) + " ORDER BY created_at DESC, id DESC"
    )
    all_rows = context.session.execute(text(sql), params).mappings().all()
    if id is not None and not all_rows:
        raise DomainError(404, "NOT_VISIBLE", "智能体不存在或不可见", field="id")
    filtered: list[Any] = []
    for row in all_rows:
        cfg = _config(row["trigger_rule"])
        row_state = _agent_state(cfg)
        if state is not None and row_state != state:
            continue
        if keyword:
            haystack = " ".join(
                str(value)
                for value in (
                    row["name"],
                    cfg.get("duty"),
                    cfg.get("responsibility"),
                    cfg.get("description"),
                )
                if value is not None
            ).lower()
            if keyword.lower() not in haystack:
                continue
        filtered.append(row)
    offset = _decode_offset(cursor) if cursor else 0
    page = filtered[offset : offset + limit]

    agent_ids = [str(row["id"]) for row in page]
    runs_by_agent: dict[str, list[dict[str, Any]]] = {}
    if agent_ids:
        run_rows = (
            context.session.execute(
                text(
                    """
                SELECT id, agent_id, model, cost, currency, tokens, outcome, created_at
                FROM ai.run
                WHERE tenant_id = :tenant AND agent_id = ANY(CAST(:ids AS uuid[]))
                ORDER BY created_at DESC, id DESC
                """
                ),
                {"tenant": str(context.tenant_id), "ids": agent_ids},
            )
            .mappings()
            .all()
        )
        for run in run_rows:
            runs_by_agent.setdefault(str(run["agent_id"]), []).append(dict(run))

    cost_allowed = scope.allows_field("cost") and scope.allows_field("budget")
    redacted_fields: list[str] = [] if cost_allowed else ["cost", "budget"]
    items: list[dict[str, Any]] = []
    for row in page:
        cfg = _config(row["trigger_rule"])
        runs = runs_by_agent.get(str(row["id"]), [])
        total_runs = len(runs)
        success_runs = [run for run in runs if run["outcome"] == "ok"]
        failed_runs = total_runs - len(success_runs)
        latest = runs[0] if runs else None
        last_success = max((run["created_at"] for run in success_runs), default=None)
        item: dict[str, Any] = {
            "id": str(row["id"]),
            "row_ver": int(row["row_ver"]),
            "name": row["name"],
            "rev": int(row["rev"]),
            "state": _agent_state(cfg),
            "failure_rate": _ratio_text(failed_runs, total_runs),
            "responsibility": str(cfg.get("duty") or cfg.get("responsibility") or ""),
            "org_id": _agent_org(cfg) or str(context.org_id),
            "identity_id": str(row["identity_id"]),
            "allowed_tools": [str(tool) for tool in (cfg.get("allowed_tools") or ["inventory_overview"])],
            "run_count": total_runs,
            "success_count": len(success_runs),
            "failed_count": failed_runs,
            "total_tokens": sum(int(run["tokens"]) for run in runs),
            "digest": "",
        }
        if latest is not None:
            item["last_run_id"] = str(latest["id"])
        if last_success is not None:
            item["last_success_at"] = last_success.isoformat()
        if cfg.get("paused_at"):
            item["paused_at"] = str(cfg["paused_at"])
        if cfg.get("pause_reason"):
            item["pause_reason"] = str(cfg["pause_reason"])
        if cost_allowed:
            total_cost = sum((Decimal(str(run["cost"])) for run in runs), Decimal(0))
            item["budget"] = _num_text(row["budget"])
            item["currency"] = row["currency"]
            item["total_cost"] = _num_text(total_cost)
        item["recent_runs"] = [
            {
                "id": str(run["id"]),
                "model": run["model"],
                "outcome": run["outcome"],
                "tokens": int(run["tokens"]),
                "created_at": run["created_at"].isoformat(),
                **({"cost": _num_text(run["cost"]), "currency": run["currency"]} if cost_allowed else {}),
            }
            for run in runs[:10]
        ]
        item["digest"] = digest("agent-row/v1", item)
        items.append(item)

    as_of = snapshot["cutoff"] if snapshot is not None else datetime.now(UTC)
    response: dict[str, Any] = {
        "items": items,
        "trace": context.trace,
        "as_of": as_of.isoformat(),
        "stale": False,
        "redacted": redacted_fields if items else [],
    }
    if snapshot is not None:
        response["snapshot_id"] = str(snapshot["id"])
    if offset + limit < len(filtered):
        response["next_cursor"] = _encode_offset(offset + limit)
    return response


def scheduled_trigger(
    session: Any,
    *,
    tenant_id: UUID,
    org_id: UUID,
    agent_id: UUID,
    snapshot_id: UUID,
    slot: str,
    actor_id: UUID | None = None,
) -> dict[str, Any]:
    """定时调度入口：仅 active 智能体可创建排队任务；暂停后不产生新任务。"""
    agent = (
        session.execute(
            text(
                """
                SELECT id, row_ver, identity_id, name, rev, trigger_rule, budget, currency
                FROM ai.agent
                WHERE tenant_id = :tenant AND id = :id
                FOR UPDATE
                """
            ),
            {"tenant": str(tenant_id), "id": str(agent_id)},
        )
        .mappings()
        .first()
    )
    if agent is None:
        return {"started": False, "reason": "agent_not_found", "job_id": None}
    cfg = _config(agent["trigger_rule"])
    if _agent_org(cfg) not in (None, str(org_id)):
        return {"started": False, "reason": "agent_not_found", "job_id": None}
    state = _agent_state(cfg)
    if state != "active":
        return {"started": False, "reason": f"agent_{state}", "job_id": None}
    snapshot = session.execute(
        text(
            """
            SELECT id FROM gov.snapshot
            WHERE tenant_id = :tenant AND id = :id AND org_id = :org AND state = 'sealed'
            """
        ),
        {"tenant": str(tenant_id), "id": str(snapshot_id), "org": str(org_id)},
    ).first()
    if snapshot is None:
        return {"started": False, "reason": "snapshot_unavailable", "job_id": None}
    job_id, created = create_job(
        session,
        tenant_id=tenant_id,
        org_id=org_id,
        actor_id=actor_id or agent["identity_id"],
        job_key=f"agents.scheduled:{agent_id}:{snapshot_id}:{slot}",
        kind="agents.scheduled",
        snapshot_id=snapshot_id,
    )
    if not created:
        return {"started": False, "reason": "duplicate_slot", "job_id": str(job_id)}
    return {"started": True, "reason": "queued", "job_id": str(job_id)}
