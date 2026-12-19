"""风险监控 / 预警规则：草稿校验、历史回放、发布生效、停用与回退、扫描归并。

规则配置冻结在 risk.policy.thresholds JSONB 中：
- threshold / recovery / unit / direction / include_equal / recovery_include_equal
- level（1 低危、2 中危、3 高危、4 严重）、owner_id、org_id、subject_scope、state
- replay：最近一次历史回放摘要

用户可配置等于阈值时是否触发（include_equal）及恢复是否包含等于
（recovery_include_equal）；滞回方向必须满足：上限规则 recovery < threshold，
下限规则 recovery > threshold。连续命中在恢复前归并到同一主事件，恢复后再次触发
建立新事件并记录前一事件关联。
"""

from __future__ import annotations

import base64
import json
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

router = APIRouter(tags=["风险监控"])
DEFAULT_LIMIT = 30
MAX_LIMIT = 100
DECIMAL_PATTERN = r"^-?(0|[1-9][0-9]{0,15})(\.[0-9]{1,6})?$"
POLICY_STATES = ("draft", "active", "disabled")
VALID_LEVELS = (1, 2, 3, 4)


class PoliciesDraftInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    family: str = Field(min_length=1, max_length=2000)
    threshold: str = Field(pattern=DECIMAL_PATTERN, max_length=40)
    recovery: str = Field(pattern=DECIMAL_PATTERN, max_length=40)
    window_sec: int = Field(ge=1, le=31_536_000)
    unit: str = Field(min_length=1, max_length=2000)
    direction: Literal["upper", "lower"] = "upper"
    include_equal: bool = True
    recovery_include_equal: bool = True
    level: int = Field(default=2, ge=1, le=4)
    owner_id: UUID | None = None
    subject_scope: str = Field(default="subject", min_length=1, max_length=2000)


class PoliciesReplayInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)
    snapshot_id: UUID


class PoliciesPublishInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)
    valid_from: datetime


class PoliciesDisableInput(BaseModel):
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


def _decimal(value: Any, field: str) -> Decimal:
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise DomainError(422, "RULE_FAILED", f"字段 {field} 不是有效数值", field=field) from exc
    if not number.is_finite():
        raise DomainError(422, "RULE_FAILED", f"字段 {field} 不是有效数值", field=field)
    return number


def _num_text(value: Decimal) -> str:
    if value == 0:
        return "0"
    text = format(value.normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _decimal_text(value: Decimal, digits: int = 2) -> str:
    quantum = Decimal(1).scaleb(-digits)
    return format(value.quantize(quantum, rounding=ROUND_HALF_UP), "f")


def _aware(value: datetime, field: str) -> datetime:
    if value.tzinfo is None:
        raise DomainError(400, "BAD_INPUT", f"字段 {field} 必须包含时区", field=field)
    return value.astimezone(UTC)


def _thresholds(row: Any) -> dict[str, Any]:
    raw = row["thresholds"] if isinstance(row, dict) or hasattr(row, "keys") else row
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return dict(raw) if isinstance(raw, dict) else {}


def _policy_row_mapping(row: Any) -> dict[str, Any]:
    data = dict(row)
    cfg = _thresholds(data)
    data["config"] = cfg
    return data


def _digest_policy(row: dict[str, Any]) -> str:
    cfg = row["config"]
    return digest(
        "policy/v1",
        {
            "id": str(row["id"]),
            "row_ver": int(row["row_ver"]),
            "family": row["family"],
            "rev": int(row["rev"]),
            "threshold": cfg.get("threshold"),
            "recovery": cfg.get("recovery"),
            "unit": cfg.get("unit"),
            "direction": cfg.get("direction", "upper"),
            "include_equal": cfg.get("include_equal", True),
            "recovery_include_equal": cfg.get("recovery_include_equal", True),
            "window_sec": int(row["window_sec"]),
            "state": cfg.get("state", "draft"),
            "level": cfg.get("level", 2),
            "owner_id": cfg.get("owner_id"),
            "org_id": cfg.get("org_id"),
            "subject_scope": cfg.get("subject_scope", "subject"),
            "valid_from": row["valid_from"].isoformat() if row.get("valid_from") else None,
            "valid_to": row["valid_to"].isoformat() if row.get("valid_to") else None,
        },
    )


def _serialize_policy(
    row: dict[str, Any],
    history: list[dict[str, Any]],
) -> dict[str, Any]:
    cfg = row["config"]
    result: dict[str, Any] = {
        "id": str(row["id"]),
        "row_ver": int(row["row_ver"]),
        "family": row["family"],
        "rev": int(row["rev"]),
        "threshold": str(cfg.get("threshold", "0")),
        "recovery": str(cfg.get("recovery", "0")),
        "window_sec": int(row["window_sec"]),
        "unit": str(cfg.get("unit", "")),
        "direction": str(cfg.get("direction", "upper")),
        "include_equal": bool(cfg.get("include_equal", True)),
        "recovery_include_equal": bool(cfg.get("recovery_include_equal", True)),
        "level": int(cfg.get("level", 2)),
        "owner_id": cfg.get("owner_id"),
        "org_id": cfg.get("org_id"),
        "subject_scope": str(cfg.get("subject_scope", "subject")),
        "state": str(cfg.get("state", "draft")),
        "valid_from": row["valid_from"].isoformat() if row.get("valid_from") else None,
        "valid_to": row["valid_to"].isoformat() if row.get("valid_to") else None,
        "digest": _digest_policy(row),
        "history": history,
    }
    replay = cfg.get("replay")
    if isinstance(replay, dict):
        result["replay"] = replay
    return result


def _select_policy(
    context: RequestContext, policy_id: UUID, *, lock: bool = False
) -> dict[str, Any]:
    suffix = " FOR UPDATE" if lock else ""
    row = (
        context.session.execute(
            text(
                """
                SELECT id, row_ver, family, rev, thresholds, window_sec, valid_from,
                       valid_to, created_at
                FROM risk.policy
                WHERE tenant_id = :tenant AND id = :id
                """
                + suffix
            ),
            {"tenant": str(context.tenant_id), "id": str(policy_id)},
        )
        .mappings()
        .first()
    )
    if row is None:
        raise DomainError(404, "NOT_VISIBLE", "预警规则不存在或不可见")
    data = _policy_row_mapping(row)
    cfg = data["config"]
    if cfg.get("org_id") and str(cfg.get("org_id")) != str(context.org_id):
        raise DomainError(404, "NOT_VISIBLE", "预警规则不存在或不可见")
    return data


def _history_for(
    context: RequestContext, policy_id: UUID
) -> list[dict[str, Any]]:
    rows = context.session.execute(
        text(
            """
            SELECT actor_id, transition, reason, effective_at, created_at
            FROM risk.policy_history
            WHERE tenant_id = :tenant AND policy_id = :policy
            ORDER BY created_at, id
            """
        ),
        {"tenant": str(context.tenant_id), "policy": str(policy_id)},
    ).all()
    return [
        {
            "actor_id": str(row[0]),
            "transition": row[1],
            "reason": row[2],
            "effective_at": row[3].isoformat(),
            "created_at": row[4].isoformat(),
        }
        for row in rows
    ]


def _write_history(
    context: RequestContext,
    *,
    policy_id: UUID,
    transition: str,
    reason: str,
    effective_at: datetime,
) -> None:
    context.session.execute(
        text(
            """
            INSERT INTO risk.policy_history
              (tenant_id, policy_id, actor_id, transition, reason, effective_at)
            VALUES (:tenant, :policy, :actor, :transition, :reason, :effective_at)
            """
        ),
        {
            "tenant": str(context.tenant_id),
            "policy": str(policy_id),
            "actor": str(context.principal.person_id),
            "transition": transition,
            "reason": reason,
            "effective_at": effective_at,
        },
    )


def _audit(
    context: RequestContext,
    *,
    operation: str,
    policy_id: UUID,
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
            "object_key": f"policy:{policy_id}",
            "operation": operation,
            "reason": reason,
            "trace": context.trace,
            "digest": digest_value,
        },
    )


def _validate_config(
    *,
    threshold: Decimal,
    recovery: Decimal,
    direction: str,
    unit: str,
    level: int,
) -> None:
    if not unit.strip():
        raise DomainError(422, "RULE_FAILED", "单位不能为空", field="unit")
    if level not in VALID_LEVELS:
        raise DomainError(422, "RULE_FAILED", "等级只能为 1-4（低危/中危/高危/严重）", field="level")
    if direction == "upper" and recovery >= threshold:
        raise DomainError(
            422,
            "RULE_FAILED",
            "滞回条件无效：上限规则恢复值必须严格小于触发阈值",
            field="recovery",
        )
    if direction == "lower" and recovery <= threshold:
        raise DomainError(
            422,
            "RULE_FAILED",
            "滞回条件无效：下限规则恢复值必须严格大于触发阈值",
            field="recovery",
        )


def _validate_owner(context: RequestContext, owner_id: UUID | None) -> None:
    if owner_id is None:
        return
    row = context.session.execute(
        text(
            """
            SELECT state, valid_from, valid_to FROM gov.person
            WHERE tenant_id = :tenant AND id = :id
            """
        ),
        {"tenant": str(context.tenant_id), "id": str(owner_id)},
    ).first()
    now = datetime.now(UTC)
    if row is None or row[0] != "active":
        raise DomainError(422, "RULE_FAILED", "负责人不存在或已停用", field="owner_id")
    if row[1] > now or (row[2] is not None and row[2] <= now):
        raise DomainError(422, "RULE_FAILED", "负责人不在有效期内", field="owner_id")


def _trigger(value: Decimal, cfg: dict[str, Any]) -> bool:
    threshold = Decimal(str(cfg["threshold"]))
    include_equal = bool(cfg.get("include_equal", True))
    if cfg.get("direction", "upper") == "upper":
        return value >= threshold if include_equal else value > threshold
    return value <= threshold if include_equal else value < threshold


def _recover(value: Decimal, cfg: dict[str, Any]) -> bool:
    recovery = Decimal(str(cfg["recovery"]))
    include_equal = bool(cfg.get("recovery_include_equal", True))
    if cfg.get("direction", "upper") == "upper":
        return value <= recovery if include_equal else value < recovery
    return value >= recovery if include_equal else value > recovery


def evaluate_policy_sequence(
    config: dict[str, Any], observations: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """纯函数回放：按主体与时间顺序归并连续异常区间。"""
    ordered = sorted(
        observations,
        key=lambda item: (
            str(item["subject"]),
            item["observed_at"],
            str(item.get("external", "")),
        ),
    )
    states: dict[str, dict[str, Any]] = {}
    events: list[dict[str, Any]] = []
    for obs in ordered:
        subject = str(obs["subject"])
        value = Decimal(str(obs["value"]))
        when = obs["observed_at"]
        state = states.setdefault(subject, {"active": None, "previous": None})
        active = state["active"]
        if _trigger(value, config):
            if active is None:
                event = {
                    "index": len(events) + 1,
                    "subject": subject,
                    "started_at": when,
                    "last_hit_at": when,
                    "recovered_at": None,
                    "trigger_hits": 1,
                    "merged_hits": 0,
                    "previous_event_index": state["previous"],
                    "evidence_externals": [obs.get("external")],
                }
                events.append(event)
                state["active"] = event
            else:
                active["trigger_hits"] += 1
                active["merged_hits"] += 1
                active["last_hit_at"] = when
                active["evidence_externals"].append(obs.get("external"))
        elif active is not None and _recover(value, config):
            active["recovered_at"] = when
            state["previous"] = active["index"]
            state["active"] = None
        elif active is not None:
            # 滞回区间内既不新触发也不恢复，保持当前连续异常区间。
            active["last_seen_at"] = when
    return events


def _resolve_snapshot(
    context: RequestContext, snapshot_id: UUID | None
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
            raise DomainError(422, "RULE_FAILED", "快照未封存，不能用于规则回放", field="snapshot_id")
        return {"id": row[0], "cutoff": row[2]}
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


def _false_positive_risks(
    context: RequestContext,
    *,
    family: str,
    window_start: datetime,
    window_end: datetime,
) -> list[dict[str, Any]]:
    rows = context.session.execute(
        text(
            """
            SELECT DISTINCT r.id, r.fingerprint, r.conclusion, r.closed_at
            FROM risk.risk r
            JOIN risk.signal s ON s.tenant_id = r.tenant_id AND s.risk_id = r.id
            JOIN risk.policy p ON p.tenant_id = s.tenant_id AND p.id = s.policy_id
            WHERE r.tenant_id = :tenant AND r.org_id = :org
              AND p.family = :family
              AND r.closed_at IS NOT NULL
              AND r.closed_at >= :window_start AND r.closed_at <= :window_end
              AND (
                    r.conclusion ILIKE '%误报%'
                 OR r.conclusion ILIKE '%false_positive%'
                 OR r.conclusion ILIKE '%排除依据%'
              )
            ORDER BY r.closed_at, r.id
            """
        ),
        {
            "tenant": str(context.tenant_id),
            "org": str(context.org_id),
            "family": family,
            "window_start": window_start,
            "window_end": window_end,
        },
    ).all()
    return [
        {
            "risk_id": str(row[0]),
            "fingerprint": row[1],
            "conclusion": row[2],
            "closed_at": row[3].isoformat(),
        }
        for row in rows
    ]


@router.post("/policies/draft", status_code=201)
def draft_policy(
    payload: PoliciesDraftInput,
    context: Annotated[RequestContext, Depends(require_permission("policies.draft"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        threshold = _decimal(payload.threshold, "threshold")
        recovery = _decimal(payload.recovery, "recovery")
        _validate_config(
            threshold=threshold,
            recovery=recovery,
            direction=payload.direction,
            unit=payload.unit,
            level=payload.level,
        )
        _validate_owner(context, payload.owner_id)
        now = datetime.now(UTC)
        context.session.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
            {"key": f"policy-rev:{context.tenant_id}:{payload.family}"},
        )
        next_rev = int(
            context.session.execute(
                text(
                    "SELECT COALESCE(MAX(rev), 0) + 1 FROM risk.policy "
                    "WHERE tenant_id = :tenant AND family = :family"
                ),
                {"tenant": str(context.tenant_id), "family": payload.family},
            ).scalar_one()
        )
        config = {
            "threshold": _num_text(threshold),
            "recovery": _num_text(recovery),
            "unit": payload.unit.strip(),
            "direction": payload.direction,
            "include_equal": payload.include_equal,
            "recovery_include_equal": payload.recovery_include_equal,
            "level": payload.level,
            "owner_id": str(payload.owner_id) if payload.owner_id else str(context.principal.person_id),
            "subject_scope": payload.subject_scope.strip(),
            "org_id": str(context.org_id),
            "state": "draft",
        }
        row = context.session.execute(
            text(
                """
                INSERT INTO risk.policy
                  (tenant_id, family, rev, thresholds, window_sec, valid_from)
                VALUES (:tenant, :family, :rev, CAST(:thresholds AS jsonb), :window, :valid_from)
                RETURNING id, row_ver
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "family": payload.family.strip(),
                "rev": next_rev,
                "thresholds": json.dumps(config, ensure_ascii=False),
                "window": payload.window_sec,
                "valid_from": now,
            },
        ).mappings().one()
        _write_history(
            context,
            policy_id=row["id"],
            transition="draft",
            reason="创建预警规则草稿",
            effective_at=now,
        )
        _audit(
            context,
            operation="policies.draft",
            policy_id=row["id"],
            reason=(
                f"规则族 {payload.family} rev{next_rev} 草稿："
                f"{payload.direction} 阈值 {_num_text(threshold)} 恢复 {_num_text(recovery)} "
                f"{payload.unit}，等于阈值触发={payload.include_equal}，窗口 {payload.window_sec}s"
            ),
            digest_value=digest(
                "policies.draft",
                row["id"],
                payload.model_dump(mode="json"),
            ),
        )
        return 201, {
            "id": str(row["id"]),
            "row_ver": int(row["row_ver"]),
            "state": "draft",
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="policies.draft",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.post("/policies/replay", status_code=202)
def replay_policy(
    payload: PoliciesReplayInput,
    context: Annotated[RequestContext, Depends(require_permission("policies.replay"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        policy = _select_policy(context, payload.id, lock=True)
        if int(policy["row_ver"]) != payload.expected_version:
            raise DomainError(
                409,
                "CONFLICT",
                "规则版本已变化，请刷新后重试",
                current_version=int(policy["row_ver"]),
            )
        snapshot = _resolve_snapshot(context, payload.snapshot_id)
        assert snapshot is not None
        cutoff = snapshot["cutoff"]
        if cutoff.tzinfo is None:
            cutoff = cutoff.replace(tzinfo=UTC)
        window_start = cutoff - timedelta(seconds=int(policy["window_sec"]))
        cfg = policy["config"]
        rows = context.session.execute(
            text(
                """
                SELECT id, external, subject, observed_at,
                       CASE WHEN evidence LIKE '{%' THEN evidence::jsonb ELSE NULL END
                FROM risk.signal
                WHERE tenant_id = :tenant AND origin = 'metric_scan'
                  AND observed_at >= :window_start AND observed_at <= :window_end
                  AND (CASE WHEN evidence LIKE '{%' THEN evidence::jsonb ELSE NULL END)->>'family' = :family
                  AND (CASE WHEN evidence LIKE '{%' THEN evidence::jsonb ELSE NULL END)->>'org_id' = :org
                  AND (CASE WHEN evidence LIKE '{%' THEN evidence::jsonb ELSE NULL END)->>'unit' = :unit
                ORDER BY subject, observed_at, external, id
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "window_start": window_start,
                "window_end": cutoff,
                "family": policy["family"],
                "org": str(context.org_id),
                "unit": cfg.get("unit", ""),
            },
        ).all()
        observations: list[dict[str, Any]] = []
        invalid_observations = 0
        for _signal_id, external, subject, observed_at, evidence in rows:
            if not isinstance(evidence, dict) or evidence.get("value") is None:
                invalid_observations += 1
                continue
            try:
                value = Decimal(str(evidence["value"]))
            except (InvalidOperation, ValueError):
                invalid_observations += 1
                continue
            if not value.is_finite():
                invalid_observations += 1
                continue
            observations.append(
                {
                    "external": external,
                    "subject": subject,
                    "observed_at": observed_at,
                    "value": value,
                }
            )
        events = evaluate_policy_sequence(cfg, observations)
        trigger_hits = sum(event["trigger_hits"] for event in events)
        merged_hits = sum(event["merged_hits"] for event in events)
        recovered_count = sum(1 for event in events if event["recovered_at"] is not None)
        false_positives = _false_positive_risks(
            context,
            family=policy["family"],
            window_start=window_start,
            window_end=cutoff,
        )
        job_id, _ = create_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            job_key=f"policies.replay:{payload.id}:{uuid4()}",
            kind="policies.replay",
            snapshot_id=snapshot["id"],
        )
        start_job(context.session, tenant_id=context.tenant_id, job_id=job_id)
        summary: dict[str, Any] = {
            "snapshot_id": str(snapshot["id"]),
            "job_id": str(job_id),
            "cutoff": cutoff.isoformat(),
            "window_start": window_start.isoformat(),
            "window_end": cutoff.isoformat(),
            "observations": len(observations),
            "invalid_observations": invalid_observations,
            "hits": len(events),
            "trigger_hits": trigger_hits,
            "merged_hits": merged_hits,
            "recovered_intervals": recovered_count,
            "false_positives": len(false_positives),
            "false_positive_risks": false_positives[:50],
            "events": [
                {
                    "index": event["index"],
                    "subject": event["subject"],
                    "started_at": event["started_at"].isoformat(),
                    "recovered_at": (
                        event["recovered_at"].isoformat()
                        if event["recovered_at"] is not None
                        else None
                    ),
                    "trigger_hits": event["trigger_hits"],
                    "merged_hits": event["merged_hits"],
                    "previous_event_index": event["previous_event_index"],
                    "evidence_externals": event["evidence_externals"][:100],
                }
                for event in events[:100]
            ],
        }
        summary["digest"] = digest("policy-replay/v1", {
            key: value for key, value in summary.items() if key not in ("job_id",)
        })
        updated_cfg = dict(cfg)
        updated_cfg["replay"] = summary
        updated_ver = context.session.execute(
            text(
                """
                UPDATE risk.policy
                SET thresholds = CAST(:thresholds AS jsonb)
                WHERE tenant_id = :tenant AND id = :id
                RETURNING row_ver
                """
            ),
            {
                "thresholds": json.dumps(updated_cfg, ensure_ascii=False),
                "tenant": str(context.tenant_id),
                "id": str(payload.id),
            },
        ).scalar_one()
        finish_job(
            context.session,
            tenant_id=context.tenant_id,
            job_id=job_id,
            state="succeeded",
            result=JobResult(result_ids=[payload.id], progress=100),
        )
        _audit(
            context,
            operation="policies.replay",
            policy_id=payload.id,
            reason=(
                f"回放窗口 {window_start.isoformat()} ~ {cutoff.isoformat()}："
                f"去重命中 {len(events)}，触发观测 {trigger_hits}，合并连续命中 {merged_hits}，"
                f"已裁定误报 {len(false_positives)}，非法观测 {invalid_observations}"
            ),
            digest_value=digest(
                "policies.replay",
                payload.id,
                updated_ver,
                summary["digest"],
            ),
        )
        return 202, {"job_id": str(job_id), "state": "queued", "trace": context.trace}

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="policies.replay",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.post("/policies/publish")
def publish_policy(
    payload: PoliciesPublishInput,
    context: Annotated[RequestContext, Depends(require_permission("policies.publish"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        valid_from = _aware(payload.valid_from, "valid_from")
        policy = _select_policy(context, payload.id, lock=True)
        if int(policy["row_ver"]) != payload.expected_version:
            raise DomainError(
                409,
                "CONFLICT",
                "规则版本已变化，请刷新后重试",
                current_version=int(policy["row_ver"]),
            )
        cfg = dict(policy["config"])
        state = cfg.get("state", "draft")
        if state == "active":
            raise DomainError(409, "CONFLICT", "规则已处于生效状态，无需重复发布")
        transition = "approve" if state == "draft" else "rollback"
        if not isinstance(cfg.get("replay"), dict) or not cfg["replay"].get("digest"):
            raise DomainError(
                422,
                "RULE_FAILED",
                "发布前必须完成历史回放（试算去重命中与已裁定误报）",
                field="replay",
            )
        reason = (
            "审批通过并发布生效"
            if transition == "approve"
            else f"回退启用历史版本 rev{int(policy['rev'])}"
        )
        # 自动停止同规则族当前生效版本，避免生效区间重叠。
        active_rows = (
            context.session.execute(
                text(
                    """
                    SELECT id, rev, thresholds, window_sec, valid_from, valid_to, created_at
                    FROM risk.policy
                    WHERE tenant_id = :tenant AND family = :family AND id <> :id
                      AND thresholds->>'org_id' = :org
                      AND thresholds->>'state' = 'active'
                    FOR UPDATE
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "family": policy["family"],
                    "id": str(payload.id),
                    "org": str(context.org_id),
                },
            )
            .mappings()
            .all()
        )
        for old in active_rows:
            old_data = _policy_row_mapping(old)
            if valid_from <= old_data["valid_from"]:
                raise DomainError(
                    422,
                    "RULE_FAILED",
                    "新版本生效时间必须晚于当前生效版本的生效时间",
                    field="valid_from",
                )
            old_cfg = dict(old_data["config"])
            old_cfg["state"] = "disabled"
            context.session.execute(
                text(
                    """
                    UPDATE risk.policy
                    SET thresholds = CAST(:thresholds AS jsonb), valid_to = :valid_to
                    WHERE tenant_id = :tenant AND id = :id
                    """
                ),
                {
                    "thresholds": json.dumps(old_cfg, ensure_ascii=False),
                    "valid_to": valid_from,
                    "tenant": str(context.tenant_id),
                    "id": str(old["id"]),
                },
            )
            _write_history(
                context,
                policy_id=old["id"],
                transition="disable",
                reason=f"版本 rev{int(policy['rev'])} {reason}，旧版本自动停止",
                effective_at=valid_from,
            )
        cfg["state"] = "active"
        updated = context.session.execute(
            text(
                """
                UPDATE risk.policy
                SET thresholds = CAST(:thresholds AS jsonb),
                    valid_from = :valid_from, valid_to = NULL
                WHERE tenant_id = :tenant AND id = :id
                RETURNING row_ver
                """
            ),
            {
                "thresholds": json.dumps(cfg, ensure_ascii=False),
                "valid_from": valid_from,
                "tenant": str(context.tenant_id),
                "id": str(payload.id),
            },
        ).scalar_one()
        _write_history(
            context,
            policy_id=payload.id,
            transition=transition,
            reason=reason,
            effective_at=valid_from,
        )
        _audit(
            context,
            operation="policies.publish",
            policy_id=payload.id,
            reason=f"{reason}，生效时间 {valid_from.isoformat()}",
            digest_value=digest(
                "policies.publish",
                payload.id,
                updated,
                transition,
                valid_from.isoformat(),
                [str(old["id"]) for old in active_rows],
            ),
        )
        return 200, {
            "id": str(payload.id),
            "row_ver": int(updated),
            "state": "active",
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="policies.publish",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.post("/policies/disable")
def disable_policy(
    payload: PoliciesDisableInput,
    context: Annotated[RequestContext, Depends(require_permission("policies.disable"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        policy = _select_policy(context, payload.id, lock=True)
        if int(policy["row_ver"]) != payload.expected_version:
            raise DomainError(
                409,
                "CONFLICT",
                "规则版本已变化，请刷新后重试",
                current_version=int(policy["row_ver"]),
            )
        cfg = dict(policy["config"])
        state = cfg.get("state", "draft")
        if state not in ("draft", "active"):
            raise DomainError(409, "CONFLICT", "规则已停用或不可停用")
        now = datetime.now(UTC)
        valid_from = policy["valid_from"]
        if valid_from.tzinfo is None:
            valid_from = valid_from.replace(tzinfo=UTC)
        effective_at = max(now, valid_from + timedelta(seconds=1))
        cfg["state"] = "disabled"
        updated = context.session.execute(
            text(
                """
                UPDATE risk.policy
                SET thresholds = CAST(:thresholds AS jsonb), valid_to = :valid_to
                WHERE tenant_id = :tenant AND id = :id
                RETURNING row_ver
                """
            ),
            {
                "thresholds": json.dumps(cfg, ensure_ascii=False),
                "valid_to": effective_at,
                "tenant": str(context.tenant_id),
                "id": str(payload.id),
            },
        ).scalar_one()
        _write_history(
            context,
            policy_id=payload.id,
            transition="disable",
            reason=payload.reason,
            effective_at=effective_at,
        )
        _audit(
            context,
            operation="policies.disable",
            policy_id=payload.id,
            reason=f"停用规则：{payload.reason}",
            digest_value=digest(
                "policies.disable", payload.id, updated, payload.reason, effective_at.isoformat()
            ),
        )
        return 200, {
            "id": str(payload.id),
            "row_ver": int(updated),
            "state": "disabled",
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="policies.disable",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.get("/policies")
def list_policies(
    context: Annotated[RequestContext, Depends(require_permission("policies.read"))],
    id: Annotated[UUID | None, Query()] = None,
    job_id: Annotated[UUID | None, Query()] = None,
    snapshot_id: Annotated[UUID | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    from_at: Annotated[datetime | None, Query()] = None,
    to_at: Annotated[datetime | None, Query()] = None,
    family: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    state: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
) -> dict[str, Any]:
    del job_id
    if from_at is not None and from_at.tzinfo is None:
        raise DomainError(400, "BAD_INPUT", "from_at 必须包含时区", field="from_at")
    if to_at is not None and to_at.tzinfo is None:
        raise DomainError(400, "BAD_INPUT", "to_at 必须包含时区", field="to_at")
    if from_at is not None and to_at is not None and to_at <= from_at:
        raise DomainError(400, "BAD_INPUT", "时间上界必须晚于下界", field="to_at")
    if state is not None and state not in POLICY_STATES:
        raise DomainError(400, "BAD_INPUT", "state 仅支持 draft/active/disabled", field="state")
    snapshot = _resolve_snapshot(context, snapshot_id)
    clauses = [
        "tenant_id = :tenant",
        "thresholds->>'org_id' = :org",
    ]
    params: dict[str, Any] = {
        "tenant": str(context.tenant_id),
        "org": str(context.org_id),
    }
    if id is not None:
        clauses.append("id = :id")
        params["id"] = str(id)
    if family:
        clauses.append("family = :family")
        params["family"] = family
    if state:
        clauses.append("thresholds->>'state' = :state")
        params["state"] = state
    if snapshot_id is not None:
        # 快照用于回放/口径上下文，但规则本身按组织与版本读取；保留参数校验。
        pass
    sql = (
        "SELECT id, row_ver, family, rev, thresholds, window_sec, valid_from, valid_to, created_at "
        "FROM risk.policy WHERE " + " AND ".join(clauses) + " ORDER BY created_at DESC, id DESC"
    )
    all_rows = context.session.execute(text(sql), params).mappings().all()
    if from_at is not None or to_at is not None:
        filtered = []
        for row in all_rows:
            created = row["created_at"]
            if from_at is not None and created < from_at:
                continue
            if to_at is not None and created > to_at:
                continue
            filtered.append(row)
        all_rows = filtered
    offset = _decode_offset(cursor) if cursor else 0
    page = all_rows[offset : offset + limit]
    items: list[dict[str, Any]] = []
    for row in page:
        data = _policy_row_mapping(row)
        history = _history_for(context, data["id"])
        items.append(_serialize_policy(data, history))
    as_of = snapshot["cutoff"] if snapshot is not None else datetime.now(UTC)
    response: dict[str, Any] = {
        "items": items,
        "trace": context.trace,
        "as_of": as_of.isoformat(),
        "stale": False,
        "redacted": [],
    }
    if snapshot is not None:
        response["snapshot_id"] = str(snapshot["id"])
    if offset + limit < len(all_rows):
        response["next_cursor"] = _encode_offset(offset + limit)
    return response


# ---------------------------------------------------------------------------
# 扫描与事件归并（供后续风险事件接入与测试使用）
# ---------------------------------------------------------------------------


def scan_observation(
    session: Any,
    *,
    tenant_id: UUID,
    org_id: UUID,
    family: str,
    subject: str,
    observed_at: datetime,
    value: Any,
    unit: str,
    external: str | None = None,
    actor_id: UUID | None = None,
) -> dict[str, Any]:
    """登记一次指标扫描并按生效规则归并主事件。

    返回 triggered/created/recovered/risk_id/policy_id 等结果。连续命中在恢复前
    只关联同一主事件；恢复后再次触发创建新事件，并在事件信号中记录前一事件。
    """
    if not family or not subject or not unit:
        raise DomainError(422, "RULE_FAILED", "规则族、主体与单位不能为空")
    observed_at = _aware(observed_at, "observed_at")
    numeric = _decimal(value, "value")
    ext = external or f"scan-{uuid4()}"
    policy = (
        session.execute(
            text(
                """
                SELECT id, row_ver, family, rev, thresholds, window_sec, valid_from, valid_to
                FROM risk.policy
                WHERE tenant_id = :tenant AND family = :family
                  AND thresholds->>'org_id' = :org
                  AND thresholds->>'state' = 'active'
                  AND valid_from <= :observed_at
                  AND (valid_to IS NULL OR valid_to > :observed_at)
                ORDER BY rev DESC, id DESC
                LIMIT 1
                FOR UPDATE
                """
            ),
            {
                "tenant": str(tenant_id),
                "family": family,
                "org": str(org_id),
                "observed_at": observed_at,
            },
        )
        .mappings()
        .first()
    )
    evidence = json.dumps(
        {
            "family": family,
            "unit": unit,
            "org_id": str(org_id),
            "value": _num_text(numeric),
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    try:
        with session.begin_nested():
            signal_id = session.execute(
                text(
                    """
                    INSERT INTO risk.signal
                      (tenant_id, origin, external, subject, observed_at, evidence)
                    VALUES (:tenant, 'metric_scan', :external, :subject, :observed_at, :evidence)
                    RETURNING id
                    """
                ),
                {
                    "tenant": str(tenant_id),
                    "external": ext,
                    "subject": subject,
                    "observed_at": observed_at,
                    "evidence": evidence,
                },
            ).scalar_one()
    except IntegrityError as exc:
        raise DomainError(409, "CONFLICT", "同一来源信号已登记") from exc
    if policy is None:
        return {
            "triggered": False,
            "created": False,
            "recovered": False,
            "risk_id": None,
            "policy_id": None,
            "signal_id": str(signal_id),
            "reason": "no_active_policy",
        }
    policy_id = policy["id"]
    cfg = _thresholds(policy)
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
        {"key": f"policy-scan:{tenant_id}:{policy_id}:{subject}"},
    )
    latest_risk = (
        session.execute(
            text(
                """
                SELECT r.id, r.level, r.state, r.fingerprint, r.detected_at,
                       EXISTS (
                         SELECT 1 FROM risk.signal rs
                         WHERE rs.tenant_id = r.tenant_id AND rs.risk_id = r.id
                           AND rs.origin = 'policy_recovery'
                       ) AS recovered
                FROM risk.risk r
                WHERE r.tenant_id = :tenant AND r.org_id = :org
                  AND EXISTS (
                    SELECT 1 FROM risk.signal s
                    WHERE s.tenant_id = r.tenant_id AND s.risk_id = r.id
                      AND s.policy_id = :policy
                  )
                ORDER BY r.detected_at DESC, r.id DESC
                LIMIT 1
                """
            ),
            {"tenant": str(tenant_id), "org": str(org_id), "policy": str(policy_id)},
        )
        .mappings()
        .first()
    )
    active = latest_risk if latest_risk is not None and not latest_risk["recovered"] and latest_risk["state"] != "closed" else None
    if _trigger(numeric, cfg):
        if active is not None:
            session.execute(
                text(
                    "UPDATE risk.signal SET policy_id = :policy, risk_id = :risk "
                    "WHERE tenant_id = :tenant AND id = :id"
                ),
                {
                    "policy": str(policy_id),
                    "risk": str(active["id"]),
                    "tenant": str(tenant_id),
                    "id": str(signal_id),
                },
            )
            if int(cfg.get("level", 2)) > int(active["level"]):
                session.execute(
                    text(
                        "UPDATE risk.risk SET level = :level, owner_id = COALESCE(:owner, owner_id) "
                        "WHERE tenant_id = :tenant AND id = :id"
                    ),
                    {
                        "level": int(cfg["level"]),
                        "owner": cfg.get("owner_id"),
                        "tenant": str(tenant_id),
                        "id": str(active["id"]),
                    },
                )
            return {
                "triggered": True,
                "created": False,
                "recovered": False,
                "risk_id": str(active["id"]),
                "policy_id": str(policy_id),
                "signal_id": str(signal_id),
            }
        previous_id = str(latest_risk["id"]) if latest_risk is not None else None
        fingerprint = f"{org_id}|{policy['family']}|{subject}|{observed_at.isoformat()}"
        risk_id = session.execute(
            text(
                """
                INSERT INTO risk.risk
                  (tenant_id, org_id, owner_id, fingerprint, level, detected_at, state)
                VALUES (:tenant, :org, :owner, :fingerprint, :level, :detected_at, 'open')
                RETURNING id
                """
            ),
            {
                "tenant": str(tenant_id),
                "org": str(org_id),
                "owner": cfg.get("owner_id"),
                "fingerprint": fingerprint,
                "level": int(cfg.get("level", 2)),
                "detected_at": observed_at,
            },
        ).scalar_one()
        session.execute(
            text(
                "UPDATE risk.signal SET policy_id = :policy, risk_id = :risk "
                "WHERE tenant_id = :tenant AND id = :id"
            ),
            {
                "policy": str(policy_id),
                "risk": str(risk_id),
                "tenant": str(tenant_id),
                "id": str(signal_id),
            },
        )
        session.execute(
            text(
                """
                INSERT INTO risk.signal
                  (tenant_id, policy_id, risk_id, origin, external, subject, observed_at, evidence)
                VALUES (:tenant, :policy, :risk, 'policy_event', :external, :subject,
                        :observed_at, :evidence)
                """
            ),
            {
                "tenant": str(tenant_id),
                "policy": str(policy_id),
                "risk": str(risk_id),
                "external": f"trigger:{risk_id}",
                "subject": subject,
                "observed_at": observed_at,
                "evidence": json.dumps(
                    {
                        "event": "trigger",
                        "previous_risk_id": previous_id,
                        "value": _num_text(numeric),
                        "fingerprint": fingerprint,
                        "actor_id": str(actor_id) if actor_id else None,
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                ),
            },
        )
        return {
            "triggered": True,
            "created": True,
            "recovered": False,
            "risk_id": str(risk_id),
            "policy_id": str(policy_id),
            "signal_id": str(signal_id),
            "previous_risk_id": previous_id,
        }
    if active is not None and _recover(numeric, cfg):
        session.execute(
            text(
                "UPDATE risk.signal SET policy_id = :policy, risk_id = :risk "
                "WHERE tenant_id = :tenant AND id = :id"
            ),
            {
                "policy": str(policy_id),
                "risk": str(active["id"]),
                "tenant": str(tenant_id),
                "id": str(signal_id),
            },
        )
        session.execute(
            text(
                """
                INSERT INTO risk.signal
                  (tenant_id, policy_id, risk_id, origin, external, subject, observed_at, evidence)
                VALUES (:tenant, :policy, :risk, 'policy_recovery', :external, :subject,
                        :observed_at, :evidence)
                """
            ),
            {
                "tenant": str(tenant_id),
                "policy": str(policy_id),
                "risk": str(active["id"]),
                "external": f"recovery:{uuid4()}",
                "subject": subject,
                "observed_at": observed_at,
                "evidence": json.dumps(
                    {"event": "recovered", "value": _num_text(numeric)},
                    ensure_ascii=False,
                    sort_keys=True,
                ),
            },
        )
        return {
            "triggered": False,
            "created": False,
            "recovered": True,
            "risk_id": str(active["id"]),
            "policy_id": str(policy_id),
            "signal_id": str(signal_id),
        }
    session.execute(
        text(
            "UPDATE risk.signal SET policy_id = :policy, risk_id = :risk "
            "WHERE tenant_id = :tenant AND id = :id"
        ),
        {
            "policy": str(policy_id),
            "risk": str(active["id"]) if active is not None else None,
            "tenant": str(tenant_id),
            "id": str(signal_id),
        },
    )
    return {
        "triggered": False,
        "created": False,
        "recovered": False,
        "risk_id": str(active["id"]) if active is not None else None,
        "policy_id": str(policy_id),
        "signal_id": str(signal_id),
        "in_hysteresis": active is not None,
    }
