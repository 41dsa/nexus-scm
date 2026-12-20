"""AI 中心 / 运行日志：关联号追踪、参数脱敏、只读步骤重放与运行证据导出。

安全边界：
- 运行日志仅按授权组织可见（ai.run.org_id 或关联会话所属组织），并校验字段权限；
- 工具参数在写入与读取时双重脱敏：金额/成本/预算/价格/价值/工时等敏感字段、
  token/secret/password 等凭据字段以及当前身份无权字段统一替换为 [REDACTED]；
- 重放仅允许只读步骤：写操作步骤（is_write 或写命名工具）直接拒绝；参数包含敏感或
  已脱敏字段时禁止重放；只执行目标只读步骤，不触发原运行中任何已经成功的外部写入；
  重放运行以 replay_of/replay_step 关联原运行并单独留痕；
- 运行证据导出包含模型标识、工具调用脱敏参数、引用与人工修订字段，写入受控文件，
  导出行为审计；
- 运行写入完成后不可修改（人工修订字段仅作为证据展示来源，由独立流程登记）。
"""

from __future__ import annotations

import base64
import json
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.ai_gateway import ToolCallContext
from app.core.audit import audit_denied
from app.core.authorization import SENSITIVE_FIELDS, Scope, load_scope
from app.core.canonical import canonical_json, digest
from app.core.deps import RequestContext, current_scope, require_permission
from app.core.errors import DomainError
from app.core.idempotency import execute_idempotent, validate_key
from app.core.jobs import JobResult, create_job, finish_job, start_job
from app.core.storage import LocalObjectStore, compute_checksum
from app.modules.gov.assistant import _build_registry as build_assistant_registry

router = APIRouter(tags=["AI 中心"])
DEFAULT_LIMIT = 30
MAX_LIMIT = 100
WRITE_TOOL_PATTERN = re.compile(
    r"(^external_|(^|_)write($|_)|^create_|^update_|^delete_|^send_|^submit_|^approve_|_order$)",
    re.IGNORECASE,
)
CREDENTIAL_KEYS = {
    "token",
    "api_token",
    "access_token",
    "secret",
    "password",
    "passwd",
    "authorization",
    "credential",
    "api_key",
    "apikey",
}


class RunReplayInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)
    step: int = Field(ge=1)


class RunExportInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)
    reason: str = Field(min_length=1, max_length=2000)


def _num_text(value: Any) -> str:
    if value is None:
        return "0"
    number = value if isinstance(value, Decimal) else Decimal(str(value))
    if number == 0:
        return "0"
    result = format(number.normalize(), "f")
    if "." in result:
        result = result.rstrip("0").rstrip(".")
    return result


def _decimal(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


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


def _sensitive_key(key: str) -> bool:
    lower = key.lower()
    if key in SENSITIVE_FIELDS or key.rsplit("_", 1)[-1] in SENSITIVE_FIELDS:
        return True
    return lower in CREDENTIAL_KEYS or lower.endswith("_token") or lower.endswith("_secret")


def _redact_params(value: Any, scope: Scope) -> tuple[Any, list[str]]:
    redacted: set[str] = set()

    def walk(item: Any) -> Any:
        if isinstance(item, dict):
            result: dict[str, Any] = {}
            for key, nested in item.items():
                name = str(key)
                if (
                    _sensitive_key(name)
                    or name in scope.denied_fields
                    or nested == "[REDACTED]"
                ):
                    redacted.add(name)
                    result[name] = "[REDACTED]"
                else:
                    result[name] = walk(nested)
            return result
        if isinstance(item, list):
            return [walk(entry) for entry in item]
        if isinstance(item, str) and len(item) > 200:
            return item[:199] + "…"
        if isinstance(item, (Decimal, UUID)):
            return str(item)
        return item

    redacted_value = walk(value if isinstance(value, dict) else {})
    return redacted_value, sorted(redacted)


def _params_have_sensitive(value: Any) -> bool:
    if isinstance(value, dict):
        for key, nested in value.items():
            if _sensitive_key(str(key)) or nested == "[REDACTED]":
                return True
            if _params_have_sensitive(nested):
                return True
    elif isinstance(value, list):
        return any(_params_have_sensitive(entry) for entry in value)
    return False


def _resolve_snapshot(
    context: RequestContext, snapshot_id: UUID | None
) -> dict[str, Any] | None:
    if snapshot_id is not None:
        row = context.session.execute(
            text(
                """
                SELECT id, org_id, cutoff, state FROM gov.snapshot
                WHERE tenant_id = :tenant AND id = :id
                """
            ),
            {"tenant": str(context.tenant_id), "id": str(snapshot_id)},
        ).first()
        if row is None or row[1] != context.org_id:
            raise DomainError(404, "NOT_VISIBLE", "快照不存在或不可见", field="snapshot_id")
        if row[3] != "sealed":
            raise DomainError(422, "RULE_FAILED", "快照未封存，不能用于运行日志", field="snapshot_id")
        return {"id": row[0], "cutoff": row[2]}
    row = context.session.execute(
        text(
            """
            SELECT id, cutoff FROM gov.snapshot
            WHERE tenant_id = :tenant AND org_id = :org AND state = 'sealed'
            ORDER BY cutoff DESC, id DESC LIMIT 1
            """
        ),
        {"tenant": str(context.tenant_id), "org": str(context.org_id)},
    ).first()
    if row is None:
        return None
    return {"id": row[0], "cutoff": row[1]}


def _audit_allow(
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


VISIBLE_ORG_SUBQUERY = """
    (SELECT c.org_id FROM ai.turn t
     JOIN ai.conversation c ON c.tenant_id = t.tenant_id AND c.id = t.thread_id
     WHERE t.tenant_id = r.tenant_id AND t.run_id = r.id
     ORDER BY t.seq DESC LIMIT 1)
"""


def _load_run_for_org(
    session: Session,
    *,
    tenant_id: UUID,
    org_id: UUID,
    run_id: UUID,
    lock: bool = False,
) -> dict[str, Any]:
    sql = f"""
        SELECT r.*, COALESCE(r.org_id, {VISIBLE_ORG_SUBQUERY}) AS visible_org_id,
               a.name AS agent_name, a.identity_id AS agent_identity_id
        FROM ai.run r
        LEFT JOIN ai.agent a ON a.tenant_id = r.tenant_id AND a.id = r.agent_id
        WHERE r.tenant_id = :tenant AND r.id = :id
    """
    if lock:
        sql += " FOR UPDATE OF r"
    row = (
        session.execute(text(sql), {"tenant": str(tenant_id), "id": str(run_id)})
        .mappings()
        .first()
    )
    if row is None or row["visible_org_id"] != org_id:
        raise DomainError(404, "NOT_VISIBLE", "运行记录不存在或不可见", field="id")
    return dict(row)


def _citations_for_runs(
    session: Session, *, tenant_id: UUID, run_ids: list[str]
) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    if not run_ids:
        return grouped
    rows = (
        session.execute(
            text(
                """
                SELECT c.id, c.run_id, c.doc_id, c.locator, c.fragment, c.source_at,
                       c.invalid, d.source_key
                FROM ai.cite c
                LEFT JOIN ai.doc d ON d.tenant_id = c.tenant_id AND d.id = c.doc_id
                WHERE c.tenant_id = :tenant AND c.run_id = ANY(CAST(:ids AS uuid[]))
                ORDER BY c.created_at, c.id
                """
            ),
            {"tenant": str(tenant_id), "ids": run_ids},
        )
        .mappings()
        .all()
    )
    for row in rows:
        entry: dict[str, Any] = {
            "id": str(row["id"]),
            "locator": row["locator"],
            "fragment": row["fragment"],
            "source_at": row["source_at"].isoformat(),
            "invalid": bool(row["invalid"]),
        }
        if row["doc_id"] is not None:
            entry["doc_id"] = str(row["doc_id"])
        if row["source_key"]:
            entry["source_key"] = row["source_key"]
        grouped.setdefault(str(row["run_id"]), []).append(entry)
    return grouped


def _tool_calls_for_runs(
    session: Session, *, tenant_id: UUID, run_ids: list[str], scope: Scope
) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    if not run_ids:
        return grouped
    rows = (
        session.execute(
            text(
                """
                SELECT id, run_id, step, tool, args_hash, outcome, request_key,
                       params, duration_ms, is_write, error_text, created_at,
                       started_at, finished_at
                FROM ai.tool_call
                WHERE tenant_id = :tenant AND run_id = ANY(CAST(:ids AS uuid[]))
                ORDER BY run_id, step
                """
            ),
            {"tenant": str(tenant_id), "ids": run_ids},
        )
        .mappings()
        .all()
    )
    for row in rows:
        sanitized, redacted_fields = _redact_params(row["params"] or {}, scope)
        entry: dict[str, Any] = {
            "id": str(row["id"]),
            "step": int(row["step"]),
            "tool": row["tool"],
            "outcome": row["outcome"],
            "args_hash": row["args_hash"],
            "request_key": row["request_key"],
            "params": sanitized,
            "redacted_fields": redacted_fields,
            "duration_ms": int(row["duration_ms"] or 0),
            "is_write": bool(row["is_write"]),
        }
        if row["error_text"]:
            entry["error_text"] = row["error_text"]
        if row["created_at"] is not None:
            entry["created_at"] = row["created_at"].isoformat()
        if row["started_at"] is not None:
            entry["started_at"] = row["started_at"].isoformat()
        if row["finished_at"] is not None:
            entry["finished_at"] = row["finished_at"].isoformat()
        grouped.setdefault(str(row["run_id"]), []).append(entry)
    return grouped


@router.get("/runs")
def list_runs(
    context: Annotated[RequestContext, Depends(require_permission("runs.read"))],
    scope: Annotated[Scope, Depends(current_scope)],
    id: Annotated[UUID | None, Query()] = None,
    job_id: Annotated[UUID | None, Query()] = None,
    snapshot_id: Annotated[UUID | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    from_at: Annotated[datetime | None, Query()] = None,
    to_at: Annotated[datetime | None, Query()] = None,
    trace: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    run_id: Annotated[UUID | None, Query()] = None,
    outcome: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    agent_id: Annotated[UUID | None, Query()] = None,
) -> dict[str, Any]:
    del job_id
    if not (scope.allows_field("cost") and scope.allows_field("amount")):
        audit_denied(
            tenant_id=context.tenant_id,
            actor_id=context.principal.person_id,
            operation="runs.read",
            object_key="runs",
            reason="无金额字段权限，禁止查看运行费用",
            trace=context.trace,
            org=context.org_id,
        )
        raise DomainError(403, "DENIED", "无金额字段权限，禁止查看运行费用")
    for name, moment in (("from_at", from_at), ("to_at", to_at)):
        if moment is not None and moment.tzinfo is None:
            raise DomainError(400, "BAD_INPUT", f"{name} 必须包含时区", field=name)
    if from_at is not None and to_at is not None and to_at <= from_at:
        raise DomainError(400, "BAD_INPUT", "时间上界必须晚于下界", field="to_at")
    snapshot = _resolve_snapshot(context, snapshot_id)
    now = datetime.now(UTC)
    clauses = ["r.tenant_id = :tenant", f"COALESCE(r.org_id, {VISIBLE_ORG_SUBQUERY}) = :org"]
    params: dict[str, Any] = {
        "tenant": str(context.tenant_id),
        "org": str(context.org_id),
    }
    if snapshot_id is not None and snapshot is not None:
        clauses.append("r.snapshot_id = :snapshot")
        params["snapshot"] = str(snapshot["id"])
    if id is not None:
        clauses.append(
            "(r.id = :id OR EXISTS (SELECT 1 FROM ai.tool_call tc "
            "WHERE tc.tenant_id = r.tenant_id AND tc.id = :id AND tc.run_id = r.id))"
        )
        params["id"] = str(id)
    if run_id is not None:
        clauses.append("r.id = :run_id")
        params["run_id"] = str(run_id)
    if trace:
        clauses.append("r.trace = :trace")
        params["trace"] = trace
    if outcome:
        clauses.append("r.outcome = :outcome")
        params["outcome"] = outcome
    if agent_id is not None:
        clauses.append("r.agent_id = :agent_id")
        params["agent_id"] = str(agent_id)
    if from_at is not None:
        clauses.append("r.created_at >= :from_at")
        params["from_at"] = from_at
    if to_at is not None:
        clauses.append("r.created_at <= :to_at")
        params["to_at"] = to_at
    rows = (
        context.session.execute(
            text(
                f"""
                SELECT r.*, COALESCE(r.org_id, {VISIBLE_ORG_SUBQUERY}) AS visible_org_id,
                       a.name AS agent_name, a.identity_id AS agent_identity_id
                FROM ai.run r
                LEFT JOIN ai.agent a ON a.tenant_id = r.tenant_id AND a.id = r.agent_id
                WHERE """
                + " AND ".join(clauses)
                + " ORDER BY r.created_at DESC, r.id DESC"
            ),
            params,
        )
        .mappings()
        .all()
    )
    if (id is not None or run_id is not None) and not rows:
        raise DomainError(404, "NOT_VISIBLE", "运行记录不存在或不可见", field="id")

    from app.core.ai_knowledge import recheck_run_citations

    recheck_run_citations(
        context.session, tenant_id=context.tenant_id, org_id=context.org_id, now=now
    )
    run_ids = [str(row["id"]) for row in rows]
    calls_by_run = _tool_calls_for_runs(
        context.session, tenant_id=context.tenant_id, run_ids=run_ids, scope=scope
    )
    cites_by_run = _citations_for_runs(
        context.session, tenant_id=context.tenant_id, run_ids=run_ids
    )

    items: list[dict[str, Any]] = []
    cost_totals: dict[str, Decimal] = {}
    for row in rows:
        run_key = str(row["id"])
        calls = calls_by_run.get(run_key, [])
        cites = cites_by_run.get(run_key, [])
        source_ids: list[str] = []
        seen_docs: set[str] = set()
        for cite in cites:
            doc_id = cite.get("doc_id")
            if doc_id and doc_id not in seen_docs:
                seen_docs.add(doc_id)
                source_ids.append(doc_id)
        tool_names = []
        for call in calls:
            if call["tool"] not in tool_names:
                tool_names.append(call["tool"])
        tool_label = ",".join(tool_names) if tool_names else "none"
        args_hash = (
            digest("run-args", [call["args_hash"] for call in calls])
            if calls
            else digest("run-args", [])
        )
        cost = _decimal(row["cost"])
        cost_totals[row["currency"]] = cost_totals.get(row["currency"], Decimal(0)) + cost
        duration_ms = int(row["duration_ms"] or 0)
        if duration_ms == 0 and row["started_at"] is not None and row["finished_at"] is not None:
            duration_ms = max(
                0, int((row["finished_at"] - row["started_at"]).total_seconds() * 1000)
            )
        error_calls = sum(1 for call in calls if call["outcome"] not in ("ok",))
        write_calls = sum(1 for call in calls if call["is_write"])
        item: dict[str, Any] = {
            "id": run_key,
            "row_ver": int(row["row_ver"]),
            "model": row["model"],
            "tool": tool_label,
            "args_hash": args_hash,
            "outcome": row["outcome"],
            "cost": _num_text(cost),
            "currency": row["currency"],
            "tokens": int(row["tokens"]),
            "source_ids": source_ids,
            "org_id": str(row["visible_org_id"]),
            "agent_id": str(row["agent_id"]),
            "actor_id": str(row["actor_id"]),
            "duration_ms": duration_ms,
            "tool_count": len(calls),
            "error_tool_call_count": error_calls,
            "write_tool_call_count": write_calls,
            "tool_calls": calls,
            "citations": cites,
            "created_at": row["created_at"].isoformat(),
            "digest": "",
        }
        if row["agent_name"]:
            item["agent_name"] = row["agent_name"]
        if row["trace"]:
            item["trace"] = row["trace"]
        if row["snapshot_id"] is not None:
            item["snapshot_id"] = str(row["snapshot_id"])
        if row["started_at"] is not None:
            item["started_at"] = row["started_at"].isoformat()
        if row["finished_at"] is not None:
            item["finished_at"] = row["finished_at"].isoformat()
        if row["replay_of"] is not None:
            item["replay_of"] = str(row["replay_of"])
        if row["replay_step"] is not None:
            item["replay_step"] = int(row["replay_step"])
        if row["manual_revision"]:
            item["manual_revision"] = row["manual_revision"]
        if row["revised_by"] is not None:
            item["revised_by"] = str(row["revised_by"])
        if row["revised_at"] is not None:
            item["revised_at"] = row["revised_at"].isoformat()
        if row["answer"]:
            item["answer"] = row["answer"][:2000]
        digest_payload = {key: value for key, value in item.items() if key != "digest"}
        item["digest"] = digest("run-row/v1", digest_payload)
        items.append(item)

    summary = {
        "run_count": len(items),
        "ok_count": sum(1 for item in items if item["outcome"] in ("ok", "replayed")),
        "error_tool_calls": sum(item["error_tool_call_count"] for item in items),
        "write_tool_calls": sum(item["write_tool_call_count"] for item in items),
        "replayed_count": sum(1 for item in items if "replay_of" in item),
        "total_tokens": sum(item["tokens"] for item in items),
        "cost_totals": [
            {"currency": currency, "amount": _num_text(amount)}
            for currency, amount in sorted(cost_totals.items())
        ],
    }
    agents_seen: dict[str, dict[str, Any]] = {}
    for row in rows:
        agent_key = str(row["agent_id"])
        agents_seen.setdefault(
            agent_key,
            {
                "id": agent_key,
                "name": row["agent_name"] or f"agent-{agent_key[:8]}",
                "identity_id": str(row["agent_identity_id"]) if row["agent_identity_id"] else agent_key,
            },
        )
    agents = sorted(agents_seen.values(), key=lambda entry: (entry["name"], entry["id"]))

    offset = _decode_offset(cursor) if cursor else 0
    page_items = items[offset : offset + limit]
    as_of = snapshot["cutoff"] if snapshot is not None else now
    response: dict[str, Any] = {
        "items": page_items,
        "trace": context.trace,
        "as_of": as_of.isoformat(),
        "stale": False,
        "redacted": [],
        "summary": summary,
        "agents": agents,
    }
    if snapshot is not None:
        response["snapshot_id"] = str(snapshot["id"])
    if offset + limit < len(items):
        response["next_cursor"] = _encode_offset(offset + limit)
    return response


@router.post("/runs/replay", status_code=202)
def replay_run_step(
    payload: RunReplayInput,
    context: Annotated[RequestContext, Depends(require_permission("runs.replay"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        original = _load_run_for_org(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            run_id=payload.id,
            lock=True,
        )
        if int(original["row_ver"]) != payload.expected_version:
            raise DomainError(
                409,
                "CONFLICT",
                f"运行记录版本已变化（当前 v{int(original['row_ver'])}），不能静默覆盖",
                field="expected_version",
            )
        call = (
            context.session.execute(
                text(
                    """
                    SELECT tc.* FROM ai.tool_call tc
                    WHERE tc.tenant_id = :tenant AND tc.run_id = :run AND tc.step = :step
                    FOR UPDATE
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "run": str(original["id"]),
                    "step": payload.step,
                },
            )
            .mappings()
            .first()
        )
        if call is None:
            raise DomainError(404, "NOT_VISIBLE", "运行步骤不存在或不可见", field="step")
        tool_name = str(call["tool"])
        if bool(call["is_write"]) or WRITE_TOOL_PATTERN.search(tool_name):
            raise DomainError(
                422,
                "RULE_FAILED",
                "写操作步骤禁止重放：已成功的外部写入动作不得重复触发",
                field="step",
            )
        params = call["params"] if isinstance(call["params"], dict) else {}
        if _params_have_sensitive(params):
            raise DomainError(
                422,
                "RULE_FAILED",
                "步骤参数含敏感或已脱敏字段，禁止以日志参数重放，请人工处理",
                field="step",
            )
        registry = build_assistant_registry()
        spec = registry.get(tool_name)
        if spec is None:
            raise DomainError(
                422, "RULE_FAILED", f"工具 {tool_name} 未登记，禁止重放", field="step"
            )
        if spec.write:
            raise DomainError(
                422,
                "RULE_FAILED",
                "写操作步骤禁止重放：已成功的外部写入动作不得重复触发",
                field="step",
            )
        now = datetime.now(UTC)
        current_scope_now = load_scope(
            context.session,
            tenant_id=context.tenant_id,
            person_id=context.principal.person_id,
            org_id=context.org_id,
            moment=now,
        )
        if not current_scope_now.allows(spec.required_action):
            raise DomainError(
                403,
                "DENIED",
                f"当前身份无 {spec.required_action} 权限，拒绝重放只读步骤",
            )
        try:
            validated = spec.validate_args(params)
        except Exception as exc:  # noqa: BLE001
            raise DomainError(
                422,
                "RULE_FAILED",
                "步骤参数不符合工具登记字段，禁止重放人工处理",
                field="step",
            ) from exc

        new_run_id = uuid4()
        wall_started = datetime.now(UTC)
        import time as _time

        mono_started = _time.monotonic()
        outcome = "ok"
        error_text: str | None = None
        tool_ctx = ToolCallContext(
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            scope=current_scope_now,
            trace=context.trace,
            run_id=new_run_id,
            step=1,
            approval_id=None,
            session=context.session,
            now=now,
        )
        try:
            spec.handler(tool_ctx, validated)
        except Exception as exc:  # noqa: BLE001
            outcome = "error"
            error_text = f"工具执行失败：{type(exc).__name__}: {str(exc)[:300]}"
        wall_finished = datetime.now(UTC)
        duration_ms = max(0, int((_time.monotonic() - mono_started) * 1000))
        replay_details = {
            "replay_of": str(original["id"]),
            "replay_step": payload.step,
            "replay_tool": tool_name,
            "replay_outcome": outcome,
            "mode": "read_only",
            "original_trace": original["trace"],
        }
        context.session.execute(
            text(
                """
                INSERT INTO ai.run
                  (tenant_id, id, agent_id, actor_id, risk_id, snapshot_id, model,
                   config_hash, cost, currency, tokens, outcome, answer, details,
                   org_id, trace, started_at, finished_at, duration_ms,
                   replay_of, replay_step)
                VALUES (:tenant, :id, :agent, :actor, :risk, :snapshot, :model,
                        :config_hash, 0, :currency, 0, :outcome, :answer,
                        CAST(:details AS jsonb), :org, :trace, :started_at, :finished_at,
                        :duration_ms, :replay_of, :replay_step)
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "id": str(new_run_id),
                "agent": str(original["agent_id"]),
                "actor": str(context.principal.person_id),
                "risk": str(original["risk_id"]) if original["risk_id"] else None,
                "snapshot": str(original["snapshot_id"]) if original["snapshot_id"] else None,
                "model": original["model"],
                "config_hash": original["config_hash"],
                "currency": original["currency"],
                "outcome": "replayed" if outcome == "ok" else "replay_failed",
                "answer": original["answer"],
                "details": json.dumps(replay_details, ensure_ascii=False),
                "org": str(context.org_id),
                "trace": original["trace"] or context.trace,
                "started_at": wall_started,
                "finished_at": wall_finished,
                "duration_ms": duration_ms,
                "replay_of": str(original["id"]),
                "replay_step": payload.step,
            },
        )
        new_call_id = uuid4()
        context.session.execute(
            text(
                """
                INSERT INTO ai.tool_call
                  (tenant_id, id, run_id, approval_id, step, tool, args_hash, outcome,
                   request_key, params, duration_ms, is_write, error_text, started_at, finished_at)
                VALUES (:tenant, :id, :run, NULL, 1, :tool, :args_hash, :outcome,
                        :key, CAST(:params AS jsonb), :duration_ms, false, :error_text,
                        :started_at, :finished_at)
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "id": str(new_call_id),
                "run": str(new_run_id),
                "tool": tool_name,
                "args_hash": call["args_hash"],
                "outcome": outcome,
                "key": f"REPLAY-{new_run_id}-01",
                "params": canonical_json(params),
                "duration_ms": duration_ms,
                "error_text": error_text,
                "started_at": wall_started,
                "finished_at": wall_finished,
            },
        )
        cite_rows = (
            context.session.execute(
                text(
                    """
                    SELECT doc_id, locator, fragment, source_at, invalid
                    FROM ai.cite
                    WHERE tenant_id = :tenant AND run_id = :run
                    ORDER BY locator
                    """
                ),
                {"tenant": str(context.tenant_id), "run": str(original["id"])},
            )
            .mappings()
            .all()
        )
        for cite in cite_rows:
            context.session.execute(
                text(
                    """
                    INSERT INTO ai.cite
                      (tenant_id, run_id, doc_id, locator, fragment, source_at, invalid)
                    VALUES (:tenant, :run, :doc, :locator, :fragment, :source_at, :invalid)
                    ON CONFLICT (tenant_id, run_id, locator) DO NOTHING
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "run": str(new_run_id),
                    "doc": str(cite["doc_id"]) if cite["doc_id"] else None,
                    "locator": cite["locator"],
                    "fragment": cite["fragment"],
                    "source_at": cite["source_at"],
                    "invalid": bool(cite["invalid"]),
                },
            )
        from app.core.ai_knowledge import recheck_run_citations

        recheck_run_citations(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            run_id=new_run_id,
            now=now,
        )
        job_id, _ = create_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            job_key=f"runs.replay:{new_run_id}",
            kind="runs.replay",
            snapshot_id=original["snapshot_id"],
        )
        start_job(context.session, tenant_id=context.tenant_id, job_id=job_id)
        finish_job(
            context.session,
            tenant_id=context.tenant_id,
            job_id=job_id,
            state="succeeded",
            result=JobResult(result_ids=[new_run_id], progress=100),
        )
        _audit_allow(
            context,
            operation="runs.replay",
            object_key=f"ai.run:{new_run_id}",
            reason=(
                f"只读重放原运行 {original['id']} 第 {payload.step} 步工具 {tool_name}，"
                f"结果 {outcome}；未触发任何写操作步骤"
            ),
            digest_value=digest(
                "runs.replay",
                original["id"],
                payload.expected_version,
                payload.step,
                tool_name,
                outcome,
                new_run_id,
            ),
        )
        return 202, {"job_id": str(job_id), "state": "queued", "trace": context.trace}

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="runs.replay",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.post("/runs/export", status_code=202)
def export_run_evidence(
    payload: RunExportInput,
    context: Annotated[RequestContext, Depends(require_permission("runs.export"))],
    scope: Annotated[Scope, Depends(current_scope)],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        original = _load_run_for_org(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            run_id=payload.id,
            lock=False,
        )
        if int(original["row_ver"]) != payload.expected_version:
            raise DomainError(
                409,
                "CONFLICT",
                f"运行记录版本已变化（当前 v{int(original['row_ver'])}），不能静默覆盖",
                field="expected_version",
            )
        calls = _tool_calls_for_runs(
            context.session,
            tenant_id=context.tenant_id,
            run_ids=[str(original["id"])],
            scope=scope,
        ).get(str(original["id"]), [])
        cites = _citations_for_runs(
            context.session,
            tenant_id=context.tenant_id,
            run_ids=[str(original["id"])],
        ).get(str(original["id"]), [])
        exported_at = datetime.now(UTC)
        evidence = {
            "schema": "nexus-run-evidence/v1",
            "exported_at": exported_at.isoformat(),
            "exported_by": str(context.principal.person_id),
            "authorized_org": str(context.org_id),
            "reason": payload.reason,
            "run": {
                "id": str(original["id"]),
                "row_ver": int(original["row_ver"]),
                "model": original["model"],
                "config_hash": original["config_hash"],
                "agent_id": str(original["agent_id"]),
                "agent_name": original["agent_name"],
                "actor_id": str(original["actor_id"]),
                "snapshot_id": str(original["snapshot_id"]) if original["snapshot_id"] else None,
                "trace": original["trace"],
                "outcome": original["outcome"],
                "cost": _num_text(_decimal(original["cost"])),
                "currency": original["currency"],
                "tokens": int(original["tokens"]),
                "outcome_duration_ms": int(original["duration_ms"] or 0),
                "created_at": original["created_at"].isoformat(),
                "started_at": original["started_at"].isoformat() if original["started_at"] else None,
                "finished_at": original["finished_at"].isoformat() if original["finished_at"] else None,
                "replay_of": str(original["replay_of"]) if original["replay_of"] else None,
                "replay_step": original["replay_step"],
                "manual_revision": original["manual_revision"],
                "revised_by": str(original["revised_by"]) if original["revised_by"] else None,
                "revised_at": original["revised_at"].isoformat() if original["revised_at"] else None,
                "answer": original["answer"],
            },
            "tool_calls": calls,
            "citations": cites,
        }
        data = json.dumps(evidence, ensure_ascii=False, indent=2).encode("utf-8")
        checksum = compute_checksum(data)
        file_id = uuid4()
        object_key = f"run-export/{context.tenant_id}/{context.org_id}/{file_id}"
        retain_until = (exported_at + timedelta(days=90)).date()
        context.session.execute(
            text(
                """
                INSERT INTO gov.file_ref
                  (tenant_id, id, org_id, object_key, digest, classification, retain_until, legal_hold)
                VALUES (:tenant, :id, :org, :object_key, :digest, 'run_export', :retain, false)
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "id": str(file_id),
                "org": str(context.org_id),
                "object_key": object_key,
                "digest": checksum,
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
                "name": f"run-evidence-{original['id']}.json",
                "media_type": "application/json; charset=utf-8",
                "size": len(data),
                "checksum": checksum,
                "uploaded": True,
            },
        )
        store.put_bytes(file_id, data)
        scan_job_id, _ = create_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            job_key=f"files.scan:{file_id}",
            kind="files.scan",
        )
        start_job(context.session, tenant_id=context.tenant_id, job_id=scan_job_id)
        finish_job(
            context.session,
            tenant_id=context.tenant_id,
            job_id=scan_job_id,
            state="succeeded",
            result=JobResult(file_id=file_id, progress=100),
        )
        export_job_id, _ = create_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            job_key=f"runs.export:{file_id}",
            kind="runs.export",
            snapshot_id=original["snapshot_id"],
        )
        start_job(context.session, tenant_id=context.tenant_id, job_id=export_job_id)
        finish_job(
            context.session,
            tenant_id=context.tenant_id,
            job_id=export_job_id,
            state="succeeded",
            result=JobResult(result_ids=[original["id"]], file_id=file_id, progress=100),
        )
        _audit_allow(
            context,
            operation="runs.export",
            object_key=f"file:{file_id}",
            reason=(
                f"导出运行证据 {original['id']}，模型 {original['model']}，"
                f"人工修订 {'已记录' if original['manual_revision'] else '无'}：{payload.reason}"
            ),
            digest_value=digest(
                "runs.export",
                file_id,
                original["id"],
                original["model"],
                original["row_ver"],
                payload.reason,
                checksum,
            ),
        )
        return 202, {"job_id": str(export_job_id), "state": "queued", "trace": context.trace}

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="runs.export",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body
