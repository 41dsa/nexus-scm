"""AI 中心 / 智能体配置：草稿保存、权限边界校验、下一次触发预览、审批发布与配置回退。

口径：
- 配置版本保存在 ai.agent.trigger_rule JSON（versions / published_rev / draft_rev），不改变
  已发布版本历史；ai.agent 行上的 budget/currency/identity_id/rev 始终镜像当前已发布版本；
- 保存与发布均校验工具清单不超过服务身份在当前组织内的有效角色授权；缺项时拒绝并列出
  缺少的工具与动作（SCM-FR-AI-012 / AI-017）；
- 时区与 5 段 Cron 周期校验后按当前时区计算下一次触发时间 next_trigger_at（SCM-FR-AI-013）；
- 发布必须引用同组织快照上已通过的评测记录，新运行读取已发布版本的 allowed_tools、预算、
  币种、超时与配置摘要；回退只切换当前发布指针并标记旧版本，在途 ai.run 的 config_hash
  保持不变（SCM-FR-AI-015 / AI-016）。
"""

from __future__ import annotations

import base64
import json
import re
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Annotated, Any
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, Header, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.core.canonical import digest
from app.core.deps import RequestContext, require_permission
from app.core.errors import DomainError
from app.core.idempotency import execute_idempotent, validate_key

router = APIRouter(tags=["AI 中心"])
DEFAULT_LIMIT = 30
MAX_LIMIT = 100
BUDGET_PATTERN = re.compile(r"^(0|[1-9][0-9]{0,15})(\.[0-9]{1,6})?$")
CURRENCY_PATTERN = re.compile(r"^[A-Z]{3}$")
QUANT = Decimal("0.000001")

TOOL_ACTIONS: dict[str, str] = {
    "inventory_overview": "inventory.read",
    "policy_overview": "policies.read",
    "task_overview": "tasks.read",
    "risk_overview": "risks.read",
    "root_cause_evidence": "risks.read",
    "benefit_overview": "savings.read",
    "shipment_overview": "tracking.read",
    "carrier_eta_overview": "tracking.read",
}


class AgentConfigSaveInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)
    tools: list[str] = Field(min_length=1, max_length=100)
    zone: str = Field(min_length=1, max_length=2000)
    schedule: str = Field(min_length=1, max_length=2000)
    budget: str = Field(pattern=r"^(0|[1-9][0-9]{0,15})(\.[0-9]{1,6})?$")
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    identity_id: UUID
    max_outputs: int = Field(default=10, ge=1, le=100)
    timeout_seconds: int = Field(default=30, ge=1, le=3600)


class AgentConfigPublishInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)
    evaluation_id: UUID


class AgentConfigRollbackInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)
    rev: int = Field(ge=1)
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


def _money_text(value: Any) -> str:
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise DomainError(422, "RULE_FAILED", "预算金额格式无效", field="budget") from exc
    number = number.quantize(QUANT, rounding=ROUND_HALF_UP)
    if number == 0:
        return "0"
    return format(number.normalize(), "f")


def _config(raw: Any) -> dict[str, Any]:
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return dict(raw) if isinstance(raw, dict) else {}


def _parse_tool_list(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    result: list[str] = []
    for item in raw:
        if isinstance(item, str) and item and item not in result:
            result.append(item)
    return result


def _tool_actions_for(tools: list[str]) -> tuple[list[str], list[str]]:
    normalized: list[str] = []
    missing_known: list[str] = []
    for tool in tools:
        if tool not in TOOL_ACTIONS:
            missing_known.append(tool)
        elif tool not in normalized:
            normalized.append(tool)
    if missing_known:
        raise DomainError(
            422,
            "RULE_FAILED",
            f"未知工具：{', '.join(missing_known)}；可选工具：{', '.join(sorted(TOOL_ACTIONS))}",
            field="tools",
        )
    return normalized, [TOOL_ACTIONS[tool] for tool in normalized]


def _parse_field_spec(token: str, minimum: int, maximum: int, *, weekday: bool = False) -> set[int]:
    token = token.strip()
    if not token:
        raise ValueError("empty cron field")
    values: set[int] = set()

    def parse_atom(atom: str) -> int:
        if not atom.isdigit():
            raise ValueError("invalid cron number")
        number = int(atom)
        upper = 7 if weekday else maximum
        if number < minimum or number > upper:
            raise ValueError("cron number out of range")
        if weekday and number == 7:
            number = 0
        return number

    for part in token.split(","):
        part = part.strip()
        if not part:
            raise ValueError("empty cron list item")
        step = 1
        if "/" in part:
            base, step_text = part.split("/", 1)
            if not step_text.isdigit() or int(step_text) < 1:
                raise ValueError("invalid cron step")
            step = int(step_text)
            part = base
        if part == "*":
            start, end = minimum, (7 if weekday else maximum)
        elif "-" in part:
            start_text, end_text = part.split("-", 1)
            start = parse_atom(start_text)
            end = parse_atom(end_text)
            if weekday and end == 0 and start > 0:
                end = 7
        else:
            start = parse_atom(part)
            end = (7 if weekday else maximum) if step > 1 and "/" in token else start
            if "/" in token and "*" not in token:
                end = 7 if weekday else maximum
        if end < start:
            raise ValueError("cron range reversed")
        for number in range(start, end + 1, step):
            normalized = 0 if weekday and number == 7 else number
            values.add(normalized)
    return values


def _parse_cron(expr: str) -> dict[str, Any]:
    parts = expr.split()
    if len(parts) != 5:
        raise ValueError("Cron 需为 5 段：分 时 日 月 周")
    minute_tokens, hour_tokens, day_tokens, month_tokens, weekday_tokens = parts
    minutes = _parse_field_spec(minute_tokens, 0, 59)
    hours = _parse_field_spec(hour_tokens, 0, 23)
    days = _parse_field_spec(day_tokens, 1, 31)
    months = _parse_field_spec(month_tokens, 1, 12)
    weekdays = _parse_field_spec(weekday_tokens, 0, 6, weekday=True)
    return {
        "minutes": minutes,
        "hours": hours,
        "days": days,
        "months": months,
        "weekdays": weekdays,
        "day_star": day_tokens.strip() == "*",
        "weekday_star": weekday_tokens.strip() == "*",
    }


def _next_trigger(schedule: str, zone_name: str, after: datetime) -> str:
    try:
        zone = ZoneInfo(zone_name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise DomainError(422, "RULE_FAILED", f"时区无效：{zone_name}", field="zone") from exc
    try:
        cron = _parse_cron(schedule)
    except ValueError as exc:
        raise DomainError(422, "RULE_FAILED", f"触发周期无效：{exc}", field="schedule") from exc
    now_local = _as_utc(after).astimezone(zone)
    for day_offset in range(0, 370):
        day_value: date = (now_local + timedelta(days=day_offset)).date()
        if day_value.month not in cron["months"]:
            continue
        cron_weekday = (day_value.weekday() + 1) % 7
        dom_ok = day_value.day in cron["days"]
        dow_ok = cron_weekday in cron["weekdays"]
        if cron["day_star"] and cron["weekday_star"]:
            day_ok = True
        elif cron["day_star"]:
            day_ok = dow_ok
        elif cron["weekday_star"]:
            day_ok = dom_ok
        else:
            day_ok = dom_ok or dow_ok
        if not day_ok:
            continue
        for hour in sorted(cron["hours"]):
            for minute in sorted(cron["minutes"]):
                candidate = datetime.combine(day_value, time(hour, minute), tzinfo=zone)
                if candidate > now_local:
                    return candidate.astimezone(UTC).isoformat()
    raise DomainError(422, "RULE_FAILED", "触发周期在一年内没有可执行时间", field="schedule")


def _entry_digest(agent_id: str, rev: int, entry: dict[str, Any]) -> str:
    return digest(
        "agent-config/v1",
        agent_id,
        rev,
        entry["tools"],
        entry["zone"],
        entry["schedule"],
        entry["budget"],
        entry["currency"],
        entry["identity_id"],
        entry["max_outputs"],
        entry["timeout_seconds"],
    )


def _legacy_version(agent: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    rev = max(1, int(agent["rev"]))
    tools = _parse_tool_list(cfg.get("allowed_tools")) or ["inventory_overview"]
    entry: dict[str, Any] = {
        "rev": rev,
        "tools": tools,
        "zone": str(cfg.get("zone") or "Asia/Shanghai"),
        "schedule": str(cfg.get("schedule") or "0 6 * * *"),
        "budget": _money_text(agent["budget"]),
        "currency": str(agent["currency"]),
        "identity_id": str(agent["identity_id"]),
        "max_outputs": int(cfg.get("max_outputs") or 10),
        "timeout_seconds": int(cfg.get("timeout_seconds") or 30),
        "state": "published",
        "evaluation_id": cfg.get("published_evaluation_id"),
        "saved_at": _as_utc(agent["created_at"]).isoformat(),
        "published_at": _as_utc(agent["created_at"]).isoformat(),
        "published_by": str(agent["identity_id"]),
    }
    entry["digest"] = _entry_digest(str(agent["id"]), rev, entry)
    return entry


def _versions(
    agent: dict[str, Any], cfg: dict[str, Any]
) -> tuple[dict[str, dict[str, Any]], int, int | None]:
    raw = cfg.get("versions")
    versions: dict[str, dict[str, Any]] = {}
    if isinstance(raw, dict):
        for _key, value in raw.items():
            if isinstance(value, dict) and value.get("rev"):
                entry = dict(value)
                entry["rev"] = int(entry["rev"])
                entry["tools"] = _parse_tool_list(entry.get("tools"))
                versions[str(entry["rev"])] = entry
    if not versions:
        legacy = _legacy_version(agent, cfg)
        versions[str(legacy["rev"])] = legacy
    published_rev_raw = cfg.get("published_rev") or agent["rev"]
    try:
        published_rev = int(published_rev_raw)
    except (TypeError, ValueError):
        published_rev = max(int(key) for key in versions)
    if str(published_rev) not in versions:
        published_candidates = [int(k) for k, v in versions.items() if v.get("state") == "published"]
        published_rev = max(published_candidates) if published_candidates else max(int(k) for k in versions)
    draft_candidates = [int(k) for k, v in versions.items() if v.get("state") == "draft"]
    draft_rev = max(draft_candidates) if draft_candidates else None
    return versions, published_rev, draft_rev


def _identity_actions(context: RequestContext, identity_id: UUID, now: datetime) -> dict[str, Any] | None:
    person = (
        context.session.execute(
            text("SELECT id, identity_key, state FROM gov.person WHERE tenant_id = :tenant AND id = :id"),
            {"tenant": str(context.tenant_id), "id": str(identity_id)},
        )
        .mappings()
        .first()
    )
    if person is None:
        return None
    grants = (
        context.session.execute(
            text(
                """
            SELECT role_code, actions FROM gov.role_grant
            WHERE tenant_id = :tenant AND person_id = :person AND org_id = :org
              AND valid_from <= :now AND (valid_to IS NULL OR valid_to > :now)
            ORDER BY role_code
            """
            ),
            {
                "tenant": str(context.tenant_id),
                "person": str(identity_id),
                "org": str(context.org_id),
                "now": now,
            },
        )
        .mappings()
        .all()
    )
    actions: set[str] = set()
    roles: list[str] = []
    for grant in grants:
        role = str(grant["role_code"])
        if role not in roles:
            roles.append(role)
        raw_actions = grant["actions"]
        if isinstance(raw_actions, str):
            try:
                raw_actions = json.loads(raw_actions)
            except json.JSONDecodeError:
                raw_actions = []
        if isinstance(raw_actions, list):
            actions.update(str(item) for item in raw_actions if isinstance(item, str))
    return {
        "id": str(person["id"]),
        "identity_key": person["identity_key"],
        "state": person["state"],
        "role_code": roles[0] if roles else "",
        "roles": roles,
        "actions": actions,
    }


def _allows(actions: set[str], required: str) -> bool:
    if required in actions or "*" in actions or "*.*" in actions:
        return True
    prefix = required.split(".", 1)[0]
    return f"{prefix}.*" in actions


def _allowed_tools_for_actions(actions: set[str]) -> list[str]:
    return [tool for tool, action in TOOL_ACTIONS.items() if _allows(actions, action)]


def _validate_identity_tools(
    context: RequestContext,
    identity_id: UUID,
    tools: list[str],
    now: datetime,
) -> dict[str, Any]:
    normalized, required_actions = _tool_actions_for(tools)
    identity = _identity_actions(context, identity_id, now)
    if identity is None:
        raise DomainError(404, "NOT_VISIBLE", "服务身份不存在或不可见", field="identity_id")
    missing: list[str] = []
    for tool, action in zip(normalized, required_actions, strict=True):
        if not _allows(identity["actions"], action):
            label = f"{tool}({action})"
            if label not in missing:
                missing.append(label)
    if missing:
        raise DomainError(
            422,
            "RULE_FAILED",
            "服务身份无权读取指定范围，缺少权限项：" + "、".join(missing),
            field="tools",
        )
    return identity


def _load_agent(context: RequestContext, agent_id: UUID, *, lock: bool = False) -> dict[str, Any]:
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
        raise DomainError(404, "NOT_VISIBLE", "智能体不存在或不可见", field="id")
    agent = dict(row)
    cfg = _config(agent["trigger_rule"])
    org_value = cfg.get("org_id")
    if org_value is not None and str(org_value) != str(context.org_id):
        raise DomainError(404, "NOT_VISIBLE", "智能体不存在或不可见", field="id")
    agent["config"] = cfg
    return agent


def _save_trigger_rule(
    context: RequestContext,
    agent_id: UUID,
    cfg: dict[str, Any],
    *,
    published: dict[str, Any] | None = None,
) -> int:
    if published is None:
        updated = context.session.execute(
            text(
                """
                UPDATE ai.agent SET trigger_rule = CAST(:tr AS jsonb)
                WHERE tenant_id = :tenant AND id = :id
                RETURNING row_ver
                """
            ),
            {
                "tr": json.dumps(cfg, ensure_ascii=False),
                "tenant": str(context.tenant_id),
                "id": str(agent_id),
            },
        ).scalar_one()
        return int(updated)
    try:
        updated = context.session.execute(
            text(
                """
                UPDATE ai.agent
                SET trigger_rule = CAST(:tr AS jsonb), rev = :rev, budget = CAST(:budget AS numeric),
                    currency = :currency, identity_id = CAST(:identity AS uuid)
                WHERE tenant_id = :tenant AND id = :id
                RETURNING row_ver
                """
            ),
            {
                "tr": json.dumps(cfg, ensure_ascii=False),
                "tenant": str(context.tenant_id),
                "id": str(agent_id),
                "rev": int(published["rev"]),
                "budget": str(published["budget"]),
                "currency": str(published["currency"]),
                "identity": str(published["identity_id"]),
            },
        ).scalar_one()
        return int(updated)
    except IntegrityError as exc:
        raise DomainError(409, "CONFLICT", "同一智能体名称与修订号已存在") from exc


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


@router.post("/agent-config/save")
def save_agent_config(
    payload: AgentConfigSaveInput,
    context: Annotated[RequestContext, Depends(require_permission("agent-config.save"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        now = datetime.now(UTC)
        agent = _load_agent(context, payload.id, lock=True)
        if int(agent["row_ver"]) != payload.expected_version:
            raise DomainError(
                409,
                "CONFLICT",
                "智能体配置已被修改，请刷新后重试",
                current_version=int(agent["row_ver"]),
            )
        tools, _ = _tool_actions_for(payload.tools)
        if not BUDGET_PATTERN.match(payload.budget):
            raise DomainError(400, "BAD_INPUT", "预算金额格式无效", field="budget")
        if not CURRENCY_PATTERN.match(payload.currency):
            raise DomainError(400, "BAD_INPUT", "币种须为三位大写字母", field="currency")
        try:
            budget_text = _money_text(Decimal(payload.budget))
        except InvalidOperation as exc:
            raise DomainError(400, "BAD_INPUT", "预算金额格式无效", field="budget") from exc
        _validate_identity_tools(context, payload.identity_id, tools, now)
        next_trigger = _next_trigger(payload.schedule, payload.zone, now)
        cfg = dict(agent["config"])
        if "org_id" not in cfg:
            cfg["org_id"] = str(context.org_id)
        versions, published_rev, draft_rev = _versions(agent, cfg)
        if draft_rev is not None and versions.get(str(draft_rev), {}).get("state") == "draft":
            rev = draft_rev
        else:
            rev = max(int(item) for item in versions) + 1
        entry: dict[str, Any] = {
            "rev": rev,
            "tools": tools,
            "zone": payload.zone,
            "schedule": payload.schedule,
            "budget": budget_text,
            "currency": payload.currency,
            "identity_id": str(payload.identity_id),
            "max_outputs": int(payload.max_outputs),
            "timeout_seconds": int(payload.timeout_seconds),
            "state": "draft",
            "saved_at": now.isoformat(),
            "saved_by": str(context.principal.person_id),
            "next_trigger_at": next_trigger,
            "digest": _entry_digest(
                str(agent["id"]),
                rev,
                {
                    "tools": tools,
                    "zone": payload.zone,
                    "schedule": payload.schedule,
                    "budget": budget_text,
                    "currency": payload.currency,
                    "identity_id": str(payload.identity_id),
                    "max_outputs": int(payload.max_outputs),
                    "timeout_seconds": int(payload.timeout_seconds),
                },
            ),
        }
        versions[str(rev)] = entry
        cfg["versions"] = versions
        cfg["published_rev"] = published_rev
        cfg["draft_rev"] = rev
        cfg["next_trigger_at"] = next_trigger
        updated = _save_trigger_rule(context, payload.id, cfg)
        _audit(
            context,
            operation="agent-config.save",
            object_key=f"agent:{payload.id}",
            reason=(
                f"保存智能体 {agent['name']} 配置草稿 rev{rev}：工具 {', '.join(tools)}，"
                f"服务身份 {payload.identity_id} 权限校验通过；时区 {payload.zone}，周期 {payload.schedule}，"
                f"下次触发预览 {next_trigger}；成本上限 {budget_text} {payload.currency}，"
                f"输出上限 {payload.max_outputs}，超时 {payload.timeout_seconds}s"
            ),
            digest_value=entry["digest"],
        )
        return 200, {
            "id": str(payload.id),
            "row_ver": int(updated),
            "state": "draft",
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="agent-config.save",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.post("/agent-config/publish")
def publish_agent_config(
    payload: AgentConfigPublishInput,
    context: Annotated[RequestContext, Depends(require_permission("agent-config.publish"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        now = datetime.now(UTC)
        agent = _load_agent(context, payload.id, lock=True)
        if int(agent["row_ver"]) != payload.expected_version:
            raise DomainError(
                409,
                "CONFLICT",
                "智能体配置已被修改，请刷新后重试",
                current_version=int(agent["row_ver"]),
            )
        evaluation = (
            context.session.execute(
                text(
                    """
                SELECT e.id, e.snapshot_id, e.model, e.test_set, e.passed, s.org_id
                FROM ai.evaluation e
                JOIN gov.snapshot s ON s.tenant_id = e.tenant_id AND s.id = e.snapshot_id
                WHERE e.tenant_id = :tenant AND e.id = :id
                """
                ),
                {"tenant": str(context.tenant_id), "id": str(payload.evaluation_id)},
            )
            .mappings()
            .first()
        )
        if evaluation is None or str(evaluation["org_id"]) != str(context.org_id):
            raise DomainError(404, "NOT_VISIBLE", "评测记录不存在或不可见", field="evaluation_id")
        if not evaluation["passed"]:
            raise DomainError(422, "RULE_FAILED", "评测未通过，不能发布配置", field="evaluation_id")
        cfg = dict(agent["config"])
        versions, published_rev, draft_rev = _versions(agent, cfg)
        if draft_rev is None or versions.get(str(draft_rev), {}).get("state") != "draft":
            raise DomainError(409, "CONFLICT", "没有待发布的配置草稿", field="id")
        entry = dict(versions[str(draft_rev)])
        identity_uuid = UUID(str(entry["identity_id"]))
        _validate_identity_tools(context, identity_uuid, entry["tools"], now)
        next_trigger = _next_trigger(entry["schedule"], entry["zone"], now)
        for version in versions.values():
            if version.get("state") == "published" and int(version["rev"]) != int(entry["rev"]):
                version["state"] = "superseded"
        entry["state"] = "published"
        entry["evaluation_id"] = str(payload.evaluation_id)
        entry["published_at"] = now.isoformat()
        entry["published_by"] = str(context.principal.person_id)
        entry["next_trigger_at"] = next_trigger
        versions[str(entry["rev"])] = entry
        cfg["versions"] = versions
        cfg["draft_rev"] = None
        cfg["published_rev"] = int(entry["rev"])
        cfg["allowed_tools"] = entry["tools"]
        cfg["zone"] = entry["zone"]
        cfg["schedule"] = entry["schedule"]
        cfg["identity_id"] = entry["identity_id"]
        cfg["max_outputs"] = entry["max_outputs"]
        cfg["timeout_seconds"] = entry["timeout_seconds"]
        cfg["published_config_hash"] = entry["digest"]
        cfg["published_evaluation_id"] = str(payload.evaluation_id)
        cfg["next_trigger_at"] = next_trigger
        cfg["rollback_reason"] = None
        updated = _save_trigger_rule(context, payload.id, cfg, published=entry)
        _audit(
            context,
            operation="agent-config.publish",
            object_key=f"agent:{payload.id}",
            reason=(
                f"发布智能体 {agent['name']} 配置 rev{entry['rev']}，评测 {payload.evaluation_id}"
                f"（{evaluation['model']}/{evaluation['test_set']}）通过；新运行绑定该配置摘要 "
                f"{entry['digest']}，服务身份权限校验通过；下次触发 {next_trigger}"
            ),
            digest_value=digest(
                "agent-config.publish/v1",
                payload.id,
                entry["rev"],
                entry["digest"],
                payload.evaluation_id,
            ),
        )
        return 200, {
            "id": str(payload.id),
            "row_ver": int(updated),
            "state": "published",
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="agent-config.publish",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.post("/agent-config/rollback")
def rollback_agent_config(
    payload: AgentConfigRollbackInput,
    context: Annotated[RequestContext, Depends(require_permission("agent-config.rollback"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        now = datetime.now(UTC)
        agent = _load_agent(context, payload.id, lock=True)
        if int(agent["row_ver"]) != payload.expected_version:
            raise DomainError(
                409,
                "CONFLICT",
                "智能体配置已被修改，请刷新后重试",
                current_version=int(agent["row_ver"]),
            )
        cfg = dict(agent["config"])
        versions, published_rev, _draft_rev = _versions(agent, cfg)
        target = versions.get(str(payload.rev))
        if target is None:
            raise DomainError(404, "NOT_VISIBLE", "目标配置修订不存在", field="rev")
        if target.get("state") == "draft":
            raise DomainError(409, "CONFLICT", "不能回退到尚未发布的草稿修订", field="rev")
        identity_uuid = UUID(str(target["identity_id"]))
        _validate_identity_tools(context, identity_uuid, target["tools"], now)
        next_trigger = _next_trigger(target["schedule"], target["zone"], now)
        for version in versions.values():
            if version.get("state") == "published" and int(version["rev"]) != payload.rev:
                version["state"] = "rolled_back"
                version["rolled_back_at"] = now.isoformat()
            if version.get("state") == "draft":
                version["state"] = "superseded"
        target["state"] = "published"
        target["next_trigger_at"] = next_trigger
        versions[str(payload.rev)] = target
        cfg["versions"] = versions
        cfg["draft_rev"] = None
        cfg["published_rev"] = int(payload.rev)
        cfg["allowed_tools"] = target["tools"]
        cfg["zone"] = target["zone"]
        cfg["schedule"] = target["schedule"]
        cfg["identity_id"] = target["identity_id"]
        cfg["max_outputs"] = target["max_outputs"]
        cfg["timeout_seconds"] = target["timeout_seconds"]
        cfg["published_config_hash"] = target["digest"]
        cfg["next_trigger_at"] = next_trigger
        cfg["rollback_reason"] = payload.reason
        cfg["rolled_back_at"] = now.isoformat()
        updated = _save_trigger_rule(context, payload.id, cfg, published=target)
        _audit(
            context,
            operation="agent-config.rollback",
            object_key=f"agent:{payload.id}",
            reason=(
                f"回退智能体 {agent['name']} 配置到 rev{payload.rev}：{payload.reason}；"
                f"配置摘要 {target['digest']}，服务身份权限校验通过；"
                f"在途运行保留原 config_hash 与运行记录，不静默改写"
            ),
            digest_value=digest(
                "agent-config.rollback/v1",
                payload.id,
                payload.rev,
                published_rev,
                payload.reason,
                target["digest"],
            ),
        )
        return 200, {
            "id": str(payload.id),
            "row_ver": int(updated),
            "state": "rolled_back",
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="agent-config.rollback",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.get("/agent-config")
def list_agent_config(
    context: Annotated[RequestContext, Depends(require_permission("agent-config.read"))],
    id: Annotated[UUID | None, Query()] = None,
    job_id: Annotated[UUID | None, Query()] = None,
    snapshot_id: Annotated[UUID | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    from_at: Annotated[datetime | None, Query()] = None,
    to_at: Annotated[datetime | None, Query()] = None,
    agent_id: Annotated[UUID | None, Query()] = None,
) -> dict[str, Any]:
    del job_id, snapshot_id
    for name, moment in (("from_at", from_at), ("to_at", to_at)):
        if moment is not None and moment.tzinfo is None:
            raise DomainError(400, "BAD_INPUT", f"{name} 必须包含时区", field=name)
    if from_at is not None and to_at is not None and to_at <= from_at:
        raise DomainError(400, "BAD_INPUT", "时间上界必须晚于下界", field="to_at")
    now = datetime.now(UTC)
    target_id = agent_id or id
    rows = (
        context.session.execute(
            text(
                """
            SELECT id, row_ver, identity_id, name, rev, trigger_rule, budget,
                   currency, created_at
            FROM ai.agent
            WHERE tenant_id = :tenant
            ORDER BY name, id
            """
            ),
            {"tenant": str(context.tenant_id)},
        )
        .mappings()
        .all()
    )
    visible = [
        dict(row) for row in rows if _config(row["trigger_rule"]).get("org_id") in (None, str(context.org_id))
    ]
    if target_id is not None:
        visible = [row for row in visible if row["id"] == target_id]
        if not visible:
            raise DomainError(404, "NOT_VISIBLE", "智能体不存在或不可见", field="agent_id")
    items: list[dict[str, Any]] = []
    for agent in visible:
        created = _as_utc(agent["created_at"])
        if from_at is not None and created < _as_utc(from_at):
            continue
        if to_at is not None and created > _as_utc(to_at):
            continue
        cfg = _config(agent["trigger_rule"])
        versions, published_rev, draft_rev = _versions(agent, cfg)
        effective_rev = draft_rev if draft_rev is not None else published_rev
        entry = dict(versions[str(effective_rev)])
        try:
            next_trigger = _next_trigger(entry["schedule"], entry["zone"], now)
        except DomainError:
            next_trigger = None
        history = [
            {
                "rev": int(v["rev"]),
                "tools": v.get("tools") or [],
                "zone": v.get("zone") or "",
                "schedule": v.get("schedule") or "",
                "budget": _money_text(v.get("budget") or "0"),
                "currency": v.get("currency") or "CNY",
                "identity_id": v.get("identity_id") or str(agent["identity_id"]),
                "max_outputs": int(v.get("max_outputs") or 10),
                "timeout_seconds": int(v.get("timeout_seconds") or 30),
                "state": v.get("state")
                if v.get("state") in {"draft", "published", "superseded", "rolled_back"}
                else "published",
                "digest": v.get("digest") or _entry_digest(str(agent["id"]), int(v["rev"]), v),
                **({"evaluation_id": str(v["evaluation_id"])} if v.get("evaluation_id") else {}),
                **({"saved_at": v["saved_at"]} if v.get("saved_at") else {}),
                **({"published_at": v["published_at"]} if v.get("published_at") else {}),
                **({"published_by": str(v["published_by"])} if v.get("published_by") else {}),
            }
            for _, v in sorted(versions.items(), key=lambda item: int(item[0]))
        ]
        identity_id = entry.get("identity_id") or str(agent["identity_id"])
        identity = (
            context.session.execute(
                text("SELECT identity_key FROM gov.person WHERE tenant_id = :tenant AND id = :id"),
                {"tenant": str(context.tenant_id), "id": identity_id},
            )
            .mappings()
            .first()
        )
        item: dict[str, Any] = {
            "id": str(agent["id"]),
            "row_ver": int(agent["row_ver"]),
            "agent_id": str(agent["id"]),
            "name": agent["name"],
            "tools": entry.get("tools") or [],
            "zone": entry.get("zone") or "Asia/Shanghai",
            "schedule": entry.get("schedule") or "0 6 * * *",
            "budget": _money_text(entry.get("budget") or "0"),
            "currency": entry.get("currency") or str(agent["currency"]),
            "rev": int(entry["rev"]),
            "digest": entry.get("digest") or _entry_digest(str(agent["id"]), int(entry["rev"]), entry),
            "state": entry.get("state")
            if entry.get("state") in {"draft", "published", "superseded", "rolled_back"}
            else "published",
            "agent_state": str(cfg.get("state") or "active"),
            "identity_id": str(identity_id),
            "max_outputs": int(entry.get("max_outputs") or 10),
            "timeout_seconds": int(entry.get("timeout_seconds") or 30),
            "published_rev": published_rev,
            "history": history,
        }
        if identity is not None:
            item["identity_key"] = identity["identity_key"]
        if next_trigger is not None:
            item["next_trigger_at"] = next_trigger
        if entry.get("evaluation_id"):
            item["evaluation_id"] = str(entry["evaluation_id"])
        if draft_rev is not None:
            item["draft_rev"] = draft_rev
        if entry.get("saved_at"):
            item["saved_at"] = entry["saved_at"]
        if entry.get("published_at"):
            item["published_at"] = entry["published_at"]
        if cfg.get("rollback_reason"):
            item["rollback_reason"] = cfg["rollback_reason"]
        items.append(item)

    eval_rows = (
        context.session.execute(
            text(
                """
            SELECT e.id, e.model, e.test_set, e.snapshot_id, e.passed, e.created_at
            FROM ai.evaluation e
            JOIN gov.snapshot s ON s.tenant_id = e.tenant_id AND s.id = e.snapshot_id
            WHERE e.tenant_id = :tenant AND s.org_id = :org
              AND (s.state = 'sealed' OR s.state = 'building')
            ORDER BY e.created_at DESC, e.id DESC
            LIMIT 100
            """
            ),
            {"tenant": str(context.tenant_id), "org": str(context.org_id)},
        )
        .mappings()
        .all()
    )
    evaluations = [
        {
            "id": str(row["id"]),
            "model": row["model"],
            "test_set": row["test_set"],
            "snapshot_id": str(row["snapshot_id"]),
            "passed": bool(row["passed"]),
            "created_at": _as_utc(row["created_at"]).isoformat(),
        }
        for row in eval_rows
    ]
    grant_rows = (
        context.session.execute(
            text(
                """
            SELECT g.person_id, p.identity_key, g.role_code, g.actions
            FROM gov.role_grant g
            JOIN gov.person p ON p.tenant_id = g.tenant_id AND p.id = g.person_id
            WHERE g.tenant_id = :tenant AND g.org_id = :org
              AND g.valid_from <= :now AND (g.valid_to IS NULL OR g.valid_to > :now)
            ORDER BY p.identity_key, g.role_code
            """
            ),
            {"tenant": str(context.tenant_id), "org": str(context.org_id), "now": now},
        )
        .mappings()
        .all()
    )
    identity_map: dict[str, dict[str, Any]] = {}
    for grant in grant_rows:
        key_text = str(grant["person_id"])
        bucket = identity_map.setdefault(
            key_text,
            {
                "id": key_text,
                "identity_key": grant["identity_key"],
                "role_code": grant["role_code"],
                "actions": set(),
            },
        )
        raw_actions = grant["actions"]
        if isinstance(raw_actions, str):
            try:
                raw_actions = json.loads(raw_actions)
            except json.JSONDecodeError:
                raw_actions = []
        if isinstance(raw_actions, list):
            bucket["actions"].update(str(item) for item in raw_actions if isinstance(item, str))
    identities = [
        {
            "id": bucket["id"],
            "identity_key": bucket["identity_key"],
            "role_code": bucket["role_code"],
            "allowed_tools": _allowed_tools_for_actions(bucket["actions"]),
        }
        for bucket in identity_map.values()
    ]

    offset = _decode_offset(cursor) if cursor else 0
    response: dict[str, Any] = {
        "items": items[offset : offset + limit],
        "evaluations": evaluations,
        "identities": identities,
        "trace": context.trace,
        "as_of": now.isoformat(),
        "stale": False,
        "redacted": [],
    }
    if offset + limit < len(items):
        response["next_cursor"] = _encode_offset(offset + limit)
    return response
