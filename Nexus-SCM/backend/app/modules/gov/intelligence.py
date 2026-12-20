"""风险监控 / 外部情报：带来源信号登记、主体消歧匹配、人工核实转事件与排除留痕。

口径：
- 外部情报写入 risk.signal（origin/external 唯一），保存发布时间、证据文件地址与候选主体；
- 主体匹配按当前组织供应商名称/法人号与节点编码做别名匹配，并列出发布时点有效供货关系；
- 同名或简称命中多个主体时不自动归属，需人工选择唯一候选主体；未核实情报不得修改/冻结采购；
- 核实后创建风险事件并把新事件反查回原情报（risk.signal.risk_id）与核实人；排除保留依据；
- 证据文件须属当前组织且通过扫描。
"""
from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.core.canonical import digest
from app.core.deps import RequestContext, require_permission
from app.core.errors import DomainError
from app.core.idempotency import execute_idempotent, validate_key
from app.modules.gov.files import is_file_scanned

router = APIRouter(tags=["风险监控"])
DEFAULT_LIMIT = 30
MAX_LIMIT = 100
STATES = ("pending", "confirmed", "dismissed")


class IntelligenceIngestInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    origin: str = Field(min_length=1, max_length=2000)
    event_key: str = Field(min_length=1, max_length=2000)
    subject: str = Field(min_length=1, max_length=2000)
    observed_at: datetime
    evidence_id: UUID


class IntelligenceConfirmInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)
    subject_id: UUID
    evidence_id: UUID


class IntelligenceDismissInput(BaseModel):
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


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _check_evidence(context: RequestContext, evidence_id: UUID) -> str:
    file_row = context.session.execute(
        text(
            """
            SELECT id, org_id, digest, classification, object_key FROM gov.file_ref
            WHERE tenant_id = :tenant AND id = :id
            """
        ),
        {"tenant": str(context.tenant_id), "id": str(evidence_id)},
    ).mappings().first()
    if file_row is None or file_row["org_id"] != context.org_id:
        raise DomainError(422, "RULE_FAILED", "证据文件不存在或无权限", field="evidence_id")
    if not is_file_scanned(context.session, tenant_id=context.tenant_id, file_id=evidence_id):
        raise DomainError(422, "RULE_FAILED", "证据文件尚未通过扫描", field="evidence_id")
    return f"/api/files/{evidence_id}/download"


def _match_subjects(
    context: RequestContext, subject: str, observed_at: datetime
) -> list[dict[str, Any]]:
    subject_norm = subject.strip().lower()
    matches: list[dict[str, Any]] = []
    supplier_rows = context.session.execute(
        text(
            """
            SELECT id, name, legal_no, org_id, state FROM buy.supplier
            WHERE tenant_id = :tenant AND org_id = :org
            ORDER BY name, id
            """
        ),
        {"tenant": str(context.tenant_id), "org": str(context.org_id)},
    ).mappings().all()
    matched_supplier_ids: set[str] = set()
    for row in supplier_rows:
        name = str(row["name"]).strip()
        legal_no = str(row["legal_no"]).strip()
        reasons: list[str] = []
        if name and (name.lower() in subject_norm or subject_norm in name.lower()):
            reasons.append(f"供应商名称与情报主体匹配：{name}")
        if legal_no and legal_no.lower() in subject_norm:
            reasons.append(f"法人号匹配：{legal_no}")
        if not reasons:
            continue
        matched_supplier_ids.add(str(row["id"]))
        matches.append(
            {
                "id": str(row["id"]),
                "subject_type": "supplier",
                "name": name,
                "legal_no": legal_no,
                "org_id": str(row["org_id"]),
                "reasons": reasons,
                "supply_relations": [],
                "_match_source": "supplier",
            }
        )
    site_rows = context.session.execute(
        text(
            """
            SELECT id, code, kind, zone, org_id FROM logi.site
            WHERE tenant_id = :tenant AND org_id = :org
            ORDER BY code, id
            """
        ),
        {"tenant": str(context.tenant_id), "org": str(context.org_id)},
    ).mappings().all()
    matched_site_ids: set[str] = set()
    for row in site_rows:
        code = str(row["code"]).strip()
        reasons = []
        if code and code.lower() in subject_norm:
            reasons.append(f"节点编码匹配：{code}")
        if not reasons:
            continue
        matched_site_ids.add(str(row["id"]))
        matches.append(
            {
                "id": str(row["id"]),
                "subject_type": "site",
                "name": f"{code}（{row['kind']}）",
                "code": code,
                "org_id": str(row["org_id"]),
                "reasons": reasons,
                "supply_relations": [],
                "_match_source": "site",
            }
        )
    if not matched_supplier_ids and not matched_site_ids:
        return []

    relation_rows = context.session.execute(
        text(
            """
            SELECT src.id, src.supplier_id, sp.name AS supplier_name, src.material_id,
                   src.site_id, st.code AS site_code, src.valid_from, src.valid_to
            FROM buy.source src
            JOIN buy.supplier sp ON sp.tenant_id = src.tenant_id AND sp.id = src.supplier_id
            JOIN logi.site st ON st.tenant_id = src.tenant_id AND st.id = src.site_id
            WHERE src.tenant_id = :tenant AND sp.org_id = :org AND st.org_id = :org
              AND src.valid_from <= :observed
              AND (src.valid_to IS NULL OR src.valid_to > :observed)
            ORDER BY sp.name, st.code, src.valid_from
            """
        ),
        {"tenant": str(context.tenant_id), "org": str(context.org_id), "observed": observed_at},
    ).mappings().all()
    relations: list[dict[str, Any]] = []
    for row in relation_rows:
        relation: dict[str, Any] = {
            "source_id": str(row["id"]),
            "supplier_id": str(row["supplier_id"]),
            "supplier_name": row["supplier_name"],
            "material_id": str(row["material_id"]),
            "site_id": str(row["site_id"]),
            "site_code": row["site_code"],
            "valid_from": _as_utc(row["valid_from"]).isoformat(),
            "active": True,
            "reason": f"在供关系在发布时点有效：{row['supplier_name']} → {row['site_code']}",
        }
        if row["valid_to"] is not None:
            relation["valid_to"] = _as_utc(row["valid_to"]).isoformat()
        relations.append(relation)
    for match in matches:
        source = match.pop("_match_source")
        if source == "supplier":
            match["supply_relations"] = [
                relation for relation in relations if relation["supplier_id"] == match["id"]
            ]
        else:
            match["supply_relations"] = [
                relation for relation in relations if relation["site_id"] == match["id"]
            ]
    matches.sort(key=lambda item: (item["subject_type"], item["name"], item["id"]))
    return matches


def _confidence(candidates: list[str]) -> Decimal:
    if len(candidates) == 1:
        return Decimal("0.9")
    if len(candidates) > 1:
        return Decimal("0.5")
    return Decimal("0")


def _load_signal(context: RequestContext, signal_id: UUID, *, lock: bool = False) -> dict[str, Any]:
    suffix = " FOR UPDATE" if lock else ""
    row = context.session.execute(
        text(
            """
            SELECT id, row_ver, policy_id, risk_id, origin, external, subject, observed_at,
                   evidence, org_id, state, evidence_id, evidence_url, confidence,
                   candidate_ids, subject_id, matched_type, matched_name, confirmed_by,
                   confirmed_at, dismissed_by, dismissed_at, dismiss_reason,
                   verification_task_id
            FROM risk.signal
            WHERE tenant_id = :tenant AND id = :id
            """
            + suffix
        ),
        {"tenant": str(context.tenant_id), "id": str(signal_id)},
    ).mappings().first()
    if row is None or row["org_id"] != context.org_id:
        raise DomainError(404, "NOT_VISIBLE", "情报信号不存在或不可见", field="id")
    return dict(row)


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


@router.post("/intelligence/ingest", status_code=201)
def ingest_intelligence(
    payload: IntelligenceIngestInput,
    context: Annotated[RequestContext, Depends(require_permission("intelligence.ingest"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        if payload.observed_at.tzinfo is None:
            raise DomainError(422, "RULE_FAILED", "发布时间必须包含时区", field="observed_at")
        observed_at = payload.observed_at.astimezone(UTC)
        origin = payload.origin.strip()
        event_key = payload.event_key.strip()
        subject = payload.subject.strip()
        if not origin or not event_key or not subject:
            raise DomainError(400, "BAD_INPUT", "来源、事件键与主体不能为空")
        evidence_url = _check_evidence(context, payload.evidence_id)
        matches = _match_subjects(context, subject, observed_at)
        candidate_ids = [match["id"] for match in matches]
        confidence = _confidence(candidate_ids)
        matched = matches[0] if len(matches) == 1 else None
        signal_id = uuid4()
        try:
            row_ver = context.session.execute(
                text(
                    """
                    INSERT INTO risk.signal
                      (tenant_id, id, origin, external, subject, observed_at, evidence,
                       org_id, state, evidence_id, evidence_url, confidence, candidate_ids,
                       matched_type, matched_name)
                    VALUES (:tenant, :id, :origin, :external, :subject, :observed, :evidence,
                            :org, 'pending', :evidence_id, :evidence_url, CAST(:confidence AS numeric),
                            CAST(:candidates AS jsonb), :matched_type, :matched_name)
                    RETURNING row_ver
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "id": str(signal_id),
                    "origin": origin,
                    "external": event_key,
                    "subject": subject,
                    "observed": observed_at,
                    "evidence": json.dumps(
                        {"evidence_id": str(payload.evidence_id), "evidence_url": evidence_url},
                        ensure_ascii=False,
                    ),
                    "org": str(context.org_id),
                    "evidence_id": str(payload.evidence_id),
                    "evidence_url": evidence_url,
                    "confidence": str(confidence),
                    "candidates": json.dumps(candidate_ids, ensure_ascii=False),
                    "matched_type": matched["subject_type"] if matched else None,
                    "matched_name": matched["name"] if matched else None,
                },
            ).scalar_one()
        except IntegrityError as exc:
            raise DomainError(409, "CONFLICT", "同一来源的情报事件键已登记") from exc
        _audit(
            context,
            operation="intelligence.ingest",
            object_key=f"signal:{signal_id}",
            reason=(
                f"登记外部情报：来源 {origin}，事件键 {event_key}，主体「{subject}」，"
                f"发布时间 {observed_at.isoformat()}，证据 {evidence_url}；"
                f"候选主体 {len(candidate_ids)} 个（{', '.join(candidate_ids) or '无'}），"
                f"置信度 {confidence}"
                + ("；存在同名/多候选歧义，需人工选择唯一主体" if len(candidate_ids) > 1 else "")
            ),
            digest_value=digest(
                "intelligence.ingest/v1",
                signal_id,
                origin,
                event_key,
                subject,
                observed_at.isoformat(),
                payload.evidence_id,
                candidate_ids,
            ),
        )
        return 201, {
            "id": str(signal_id),
            "row_ver": int(row_ver),
            "state": "pending",
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="intelligence.ingest",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.post("/intelligence/confirm")
def confirm_intelligence(
    payload: IntelligenceConfirmInput,
    context: Annotated[RequestContext, Depends(require_permission("intelligence.confirm"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        signal = _load_signal(context, payload.id, lock=True)
        if int(signal["row_ver"]) != payload.expected_version:
            raise DomainError(
                409,
                "CONFLICT",
                "情报信号版本已变化，请刷新后重试",
                current_version=int(signal["row_ver"]),
            )
        if signal["state"] != "pending":
            raise DomainError(409, "CONFLICT", "该情报已核实或排除，不能重复处理")
        evidence_url = _check_evidence(context, payload.evidence_id)
        matches = _match_subjects(context, signal["subject"], _as_utc(signal["observed_at"]))
        candidate_ids = [match["id"] for match in matches]
        chosen = next((match for match in matches if match["id"] == str(payload.subject_id)), None)
        if not candidate_ids:
            raise DomainError(
                422, "RULE_FAILED", "情报未匹配到任何候选主体，不能核实转事件", field="subject_id"
            )
        if chosen is None:
            raise DomainError(
                422,
                "RULE_FAILED",
                "所选主体不在候选范围内；同名或多候选时须选择唯一主体",
                field="subject_id",
            )
        now = datetime.now(UTC)
        risk_id = uuid4()
        fingerprint = f"external-intel:{signal['id']}:{chosen['id']}:{risk_id}"
        context.session.execute(
            text(
                """
                INSERT INTO risk.risk
                  (tenant_id, id, org_id, owner_id, fingerprint, level, detected_at,
                   closed_at, state, conclusion)
                VALUES (:tenant, :id, :org, :owner, :fp, 3, :detected, NULL, 'open', NULL)
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "id": str(risk_id),
                "org": str(context.org_id),
                "owner": str(context.principal.person_id),
                "fp": fingerprint,
                "detected": now,
            },
        )
        task_id = uuid4()
        context.session.execute(
            text(
                """
                INSERT INTO risk.task
                  (tenant_id, id, owner_id, due_at, state, reason)
                VALUES (:tenant, :id, :owner, :due, 'open', :reason)
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "id": str(task_id),
                "owner": str(context.principal.person_id),
                "due": now + timedelta(days=1),
                "reason": (
                    f"核实外部情报 {signal['id']}（来源 {signal['origin']}，主体 {signal['subject']}）"
                    f"已转为风险事件 {risk_id}，确认主体 {chosen['name']}；原情报与核实人可反查，"
                    "未自动冻结任何供应商"
                ),
            },
        )
        updated = context.session.execute(
            text(
                """
                UPDATE risk.signal
                SET state = 'confirmed', risk_id = :risk, subject_id = :subject,
                    matched_type = :mtype, matched_name = :mname,
                    confirmed_by = :actor, confirmed_at = :now,
                    evidence_id = :evidence, evidence_url = :url,
                    candidate_ids = CAST(:candidates AS jsonb), confidence = CAST(:confidence AS numeric),
                    verification_task_id = :task
                WHERE tenant_id = :tenant AND id = :id
                RETURNING row_ver
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "id": str(payload.id),
                "risk": str(risk_id),
                "subject": chosen["id"],
                "mtype": chosen["subject_type"],
                "mname": chosen["name"],
                "actor": str(context.principal.person_id),
                "now": now,
                "evidence": str(payload.evidence_id),
                "url": evidence_url,
                "candidates": json.dumps(candidate_ids, ensure_ascii=False),
                "confidence": str(_confidence(candidate_ids)),
                "task": str(task_id),
            },
        ).scalar_one()
        _audit(
            context,
            operation="intelligence.confirm",
            object_key=f"signal:{payload.id}",
            reason=(
                f"核实外部情报 {payload.id} 转为风险事件 {risk_id}：选定唯一主体 {chosen['name']}"
                f"（{chosen['subject_type']}，{chosen['id']}，候选 {len(candidate_ids)} 个），"
                f"核实人 {context.principal.person_id}，证据 {evidence_url}，核实任务 {task_id}；"
                "新事件可通过 risk.signal.risk_id 反查原情报"
            ),
            digest_value=digest(
                "intelligence.confirm/v1",
                payload.id,
                updated,
                risk_id,
                payload.subject_id,
                payload.evidence_id,
                now.isoformat(),
            ),
        )
        return 200, {
            "id": str(payload.id),
            "row_ver": int(updated),
            "state": "confirmed",
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="intelligence.confirm",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.post("/intelligence/dismiss")
def dismiss_intelligence(
    payload: IntelligenceDismissInput,
    context: Annotated[RequestContext, Depends(require_permission("intelligence.dismiss"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)
    reason = payload.reason.strip()
    if not reason:
        raise DomainError(400, "BAD_INPUT", "排除依据不能为空", field="reason")

    def handler() -> tuple[int, dict[str, Any]]:
        signal = _load_signal(context, payload.id, lock=True)
        if int(signal["row_ver"]) != payload.expected_version:
            raise DomainError(
                409,
                "CONFLICT",
                "情报信号版本已变化，请刷新后重试",
                current_version=int(signal["row_ver"]),
            )
        if signal["state"] != "pending":
            raise DomainError(409, "CONFLICT", "该情报已核实或排除，不能重复处理")
        now = datetime.now(UTC)
        updated = context.session.execute(
            text(
                """
                UPDATE risk.signal
                SET state = 'dismissed', dismissed_by = :actor, dismissed_at = :now,
                    dismiss_reason = :reason
                WHERE tenant_id = :tenant AND id = :id
                RETURNING row_ver
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "id": str(payload.id),
                "actor": str(context.principal.person_id),
                "now": now,
                "reason": reason,
            },
        ).scalar_one()
        _audit(
            context,
            operation="intelligence.dismiss",
            object_key=f"signal:{payload.id}",
            reason=(
                f"排除外部情报 {payload.id}（主体「{signal['subject']}」，来源 {signal['origin']}）："
                f"依据 {reason}；保留否决依据与证据 {signal['evidence_url'] or signal['evidence_id']}，"
                "不修改或冻结任何供应商采购状态"
            ),
            digest_value=digest(
                "intelligence.dismiss/v1", payload.id, updated, reason, now.isoformat()
            ),
        )
        return 200, {
            "id": str(payload.id),
            "row_ver": int(updated),
            "state": "dismissed",
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="intelligence.dismiss",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.get("/intelligence")
def list_intelligence(
    context: Annotated[RequestContext, Depends(require_permission("intelligence.read"))],
    id: Annotated[UUID | None, Query()] = None,
    job_id: Annotated[UUID | None, Query()] = None,
    snapshot_id: Annotated[UUID | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    from_at: Annotated[datetime | None, Query()] = None,
    to_at: Annotated[datetime | None, Query()] = None,
    subject: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    state: Annotated[str | None, Query(min_length=1, max_length=32)] = None,
) -> dict[str, Any]:
    del job_id, snapshot_id
    for name, moment in (("from_at", from_at), ("to_at", to_at)):
        if moment is not None and moment.tzinfo is None:
            raise DomainError(400, "BAD_INPUT", f"{name} 必须包含时区", field=name)
    if from_at is not None and to_at is not None and to_at <= from_at:
        raise DomainError(400, "BAD_INPUT", "时间上界必须晚于下界", field="to_at")
    if state is not None and state not in STATES:
        raise DomainError(400, "BAD_INPUT", "state 须为 pending/confirmed/dismissed", field="state")
    if subject is not None and not subject.strip():
        raise DomainError(400, "BAD_INPUT", "subject 不能为空", field="subject")
    params: dict[str, Any] = {
        "tenant": str(context.tenant_id),
        "org": str(context.org_id),
        "id": str(id) if id else None,
        "state": state,
        "subject": f"%{subject.strip()}%" if subject else None,
        "from_at": _as_utc(from_at) if from_at else None,
        "to_at": _as_utc(to_at) if to_at else None,
    }
    rows = context.session.execute(
        text(
            """
            SELECT id, row_ver, policy_id, risk_id, origin, external, subject, observed_at,
                   evidence, org_id, state, evidence_id, evidence_url, confidence,
                   candidate_ids, subject_id, matched_type, matched_name, confirmed_by,
                   confirmed_at, dismissed_by, dismissed_at, dismiss_reason,
                   verification_task_id
            FROM risk.signal
            WHERE tenant_id = :tenant AND org_id = :org
              AND (CAST(:state AS text) IS NULL OR state = CAST(:state AS text))
              AND (CAST(:id AS uuid) IS NULL OR id = CAST(:id AS uuid))
              AND (CAST(:subject AS text) IS NULL OR subject ILIKE CAST(:subject AS text))
              AND (CAST(:from_at AS timestamptz) IS NULL OR observed_at >= CAST(:from_at AS timestamptz))
              AND (CAST(:to_at AS timestamptz) IS NULL OR observed_at <= CAST(:to_at AS timestamptz))
            ORDER BY observed_at DESC, id
            """
        ),
        params,
    ).mappings().all()
    now = datetime.now(UTC)
    items: list[dict[str, Any]] = []
    pending = confirmed = dismissed = ambiguous = 0
    for row in rows:
        observed = _as_utc(row["observed_at"])
        matches = _match_subjects(context, row["subject"], observed)
        candidate_ids = [match["id"] for match in matches]
        confidence = _confidence(candidate_ids)
        all_relations: list[dict[str, Any]] = []
        seen_relation: set[str] = set()
        for match in matches:
            for relation in match["supply_relations"]:
                if relation["source_id"] not in seen_relation:
                    seen_relation.add(relation["source_id"])
                    all_relations.append(relation)
        if row["state"] == "pending":
            pending += 1
            if len(candidate_ids) > 1:
                ambiguous += 1
        elif row["state"] == "confirmed":
            confirmed += 1
        elif row["state"] == "dismissed":
            dismissed += 1
        item: dict[str, Any] = {
            "id": str(row["id"]),
            "row_ver": int(row["row_ver"]),
            "subject": row["subject"],
            "origin": row["origin"],
            "observed_at": observed.isoformat(),
            "candidate_ids": candidate_ids,
            "confidence": format(confidence.normalize(), "f") if confidence != 0 else "0",
            "state": row["state"],
            "matches": matches,
            "supply_relations": all_relations,
        }
        if row["risk_id"] is not None:
            item["risk_id"] = str(row["risk_id"])
        if row["evidence_id"] is not None:
            item["evidence_id"] = str(row["evidence_id"])
        if row["evidence_url"]:
            item["evidence_url"] = row["evidence_url"]
        if row["subject_id"] is not None:
            item["subject_id"] = str(row["subject_id"])
        if row["matched_type"]:
            item["matched_type"] = row["matched_type"]
        if row["matched_name"]:
            item["matched_name"] = row["matched_name"]
        for source, target in (
            ("confirmed_by", "confirmed_by"),
            ("confirmed_at", "confirmed_at"),
            ("dismissed_by", "dismissed_by"),
            ("dismissed_at", "dismissed_at"),
            ("dismiss_reason", "dismiss_reason"),
            ("verification_task_id", "verification_task_id"),
        ):
            value = row[source]
            if value is None:
                continue
            if source.endswith("_at"):
                item[target] = _as_utc(value).isoformat()
            elif source.endswith("_by") or source == "verification_task_id":
                item[target] = str(value)
            else:
                item[target] = value
        item["digest"] = digest("intelligence-row/v1", {k: v for k, v in item.items() if k != "digest"})
        items.append(item)
    summary = {
        "total": len(items),
        "pending": pending,
        "confirmed": confirmed,
        "dismissed": dismissed,
        "ambiguous": ambiguous,
        "note": (
            "外部情报保存来源、发布时间与证据地址；主体按名称/法人号/节点编码与发布时点有效供货关系匹配，"
            "同名或多候选时不自动归属须人工选择唯一主体；核实转事件后可按 risk.signal.risk_id 反查原情报与核实人；"
            "排除保留依据且不冻结任何供应商采购"
        ),
    }
    file_rows = context.session.execute(
        text(
            """
            SELECT id, classification, digest FROM gov.file_ref
            WHERE tenant_id = :tenant AND org_id = :org
            ORDER BY created_at DESC, id DESC LIMIT 200
            """
        ),
        {"tenant": str(context.tenant_id), "org": str(context.org_id)},
    ).mappings().all()
    files = [
        {"id": str(row["id"]), "classification": row["classification"], "digest": row["digest"]}
        for row in file_rows
    ]
    offset = _decode_offset(cursor) if cursor else 0
    response: dict[str, Any] = {
        "items": items[offset : offset + limit],
        "summary": summary,
        "files": files,
        "trace": context.trace,
        "as_of": now.isoformat(),
        "stale": False,
        "redacted": [],
    }
    if offset + limit < len(items):
        response["next_cursor"] = _encode_offset(offset + limit)
    return response
