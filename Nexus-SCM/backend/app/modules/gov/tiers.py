"""供应商管理 / 多级供应链：层级展开、共同上游识别、认证状态与关系依据补录。"""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import UTC, date, datetime
from typing import Annotated, Any
from uuid import NAMESPACE_URL, UUID, uuid5

from fastapi import APIRouter, Depends, Header, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from app.core.audit import digest_of
from app.core.deps import RequestContext, require_permission
from app.core.errors import DomainError
from app.core.idempotency import execute_idempotent, validate_key
from app.modules.gov.files import is_file_scanned

router = APIRouter(tags=["供应商管理"])

DEFAULT_LIMIT = 30
MAX_LIMIT = 100
MAX_DEPTH = 5
NIL_UUID = UUID(int=0)
PENDING_PREFIX = "pending_verification|"


class TiersDocumentInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)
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


def _parse_evidence(evidence: str) -> tuple[UUID | None, str]:
    pending = evidence.startswith(PENDING_PREFIX)
    value = evidence[len(PENDING_PREFIX) :] if pending else evidence
    evidence_id: UUID | None = None
    if value.startswith("file:"):
        try:
            evidence_id = UUID(value[5:].split(";")[0])
        except ValueError:
            evidence_id = None
    return evidence_id, "pending_verification" if pending else "recorded"


def _cert_for_supplier(context: RequestContext, supplier_id: UUID) -> tuple[UUID | None, date | None, str]:
    row = context.session.execute(
        text(
            """
            SELECT c.id, c.expires
            FROM buy.source s
            JOIN buy.cert c ON c.tenant_id = s.tenant_id AND c.source_id = s.id
            WHERE s.tenant_id = :tenant AND s.supplier_id = :supplier
            ORDER BY c.expires DESC LIMIT 1
            """
        ),
        {"tenant": str(context.tenant_id), "supplier": str(supplier_id)},
    ).first()
    if row is None:
        return None, None, "missing"
    expires: date = row[1]
    if expires < datetime.now(UTC).date():
        return row[0], expires, "expired"
    return row[0], expires, "valid"


def _visible_supplier_ids(context: RequestContext) -> set[str]:
    rows = context.session.execute(
        text("SELECT id FROM buy.supplier WHERE tenant_id = :tenant AND org_id = :org"),
        {"tenant": str(context.tenant_id), "org": str(context.org_id)},
    ).scalars().all()
    return {str(i) for i in rows}


def _edge_digest(row: dict[str, Any]) -> str:
    payload = {
        "id": str(row["id"]),
        "row_ver": int(row["row_ver"]),
        "upstream_id": str(row["upstream_id"]),
        "downstream_id": str(row["downstream_id"]),
        "unknown": bool(row["unknown"]),
        "level": row.get("level"),
        "cert_id": str(row["cert_id"]) if row.get("cert_id") else None,
        "expires": row["expires"].isoformat() if row.get("expires") else None,
        "evidence_id": str(row["evidence_id"]) if row.get("evidence_id") else None,
    }
    return "sha256:" + hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def _unknown_row(supplier_id: str, level: int) -> dict[str, Any]:
    row_id = uuid5(NAMESPACE_URL, f"nexus-tier-unknown:{supplier_id}")
    data = {
        "id": row_id,
        "row_ver": 1,
        "upstream_id": NIL_UUID,
        "downstream_id": UUID(supplier_id),
        "unknown": True,
        "level": level,
        "cert_id": None,
        "expires": None,
        "evidence_id": None,
    }
    return {
        "id": str(row_id),
        "row_ver": 1,
        "upstream_id": str(NIL_UUID),
        "downstream_id": supplier_id,
        "unknown": True,
        "level": level,
        "digest": _edge_digest(data),
    }


@router.get("/tiers")
def list_tiers(
    context: Annotated[RequestContext, Depends(require_permission("tiers.read"))],
    id: Annotated[UUID | None, Query()] = None,
    supplier_id: Annotated[UUID | None, Query()] = None,
    depth: Annotated[int, Query(ge=1, le=MAX_DEPTH)] = 1,
    material_id: Annotated[UUID | None, Query()] = None,
    from_at: Annotated[datetime | None, Query()] = None,
    to_at: Annotated[datetime | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    snapshot_id: Annotated[UUID | None, Query()] = None,
    job_id: Annotated[UUID | None, Query()] = None,
) -> dict[str, Any]:
    """展开多级供应关系，标记共享上游与认证过期，缺失上游显示资料不足。"""
    del job_id
    visible = _visible_supplier_ids(context)
    if supplier_id is not None and str(supplier_id) not in visible:
        raise DomainError(404, "NOT_VISIBLE", "供应商不存在或不可见")

    now = datetime.now(UTC)
    params: dict[str, Any] = {"tenant": str(context.tenant_id), "now": now}
    base_clauses = [
        "e.tenant_id = :tenant",
        "e.valid_from <= :now",
        "(e.valid_to IS NULL OR e.valid_to > :now)",
    ]
    if material_id is not None:
        base_clauses.append(
            "EXISTS (SELECT 1 FROM buy.source s WHERE s.tenant_id = e.tenant_id "
            "AND s.supplier_id = e.upstream_id AND s.material_id = :material_id "
            "AND s.valid_from <= :now AND (s.valid_to IS NULL OR s.valid_to > :now))"
        )
        params["material_id"] = str(material_id)
    if from_at is not None:
        base_clauses.append("e.valid_from >= :from_at")
        params["from_at"] = from_at
    if to_at is not None:
        base_clauses.append("e.valid_from <= :to_at")
        params["to_at"] = to_at

    base_sql = (
        "SELECT e.id, e.row_ver, e.upstream_id, e.downstream_id, e.evidence, e.created_at "
        "FROM buy.edge e WHERE " + " AND ".join(base_clauses)
    )
    all_edges = context.session.execute(text(base_sql), params).mappings().all()
    visible_edges = [
        row
        for row in all_edges
        if str(row["upstream_id"]) in visible and str(row["downstream_id"]) in visible
    ]

    downstream_counts: dict[str, int] = {}
    upstreams_with_outgoing: dict[str, set[str]] = {}
    for row in visible_edges:
        downstream_counts.setdefault(str(row["upstream_id"]), 0)
        upstreams_with_outgoing.setdefault(str(row["downstream_id"]), set()).add(str(row["upstream_id"]))
    shared_counts: dict[str, set[str]] = {}
    for row in visible_edges:
        shared_counts.setdefault(str(row["upstream_id"]), set()).add(str(row["downstream_id"]))
    for upstream, downs in shared_counts.items():
        downstream_counts[upstream] = len(downs)

    cert_cache: dict[str, tuple[UUID | None, date | None, str]] = {}

    def make_edge_row(row: Any, level: int) -> dict[str, Any]:
        upstream = str(row["upstream_id"])
        if upstream not in cert_cache:
            cert_cache[upstream] = _cert_for_supplier(context, row["upstream_id"])
        cert_id, expires, cert_status = cert_cache[upstream]
        evidence_id, verification_state = _parse_evidence(row["evidence"])
        shared = downstream_counts.get(upstream, 0) > 1
        data = {
            "id": row["id"],
            "row_ver": row["row_ver"],
            "upstream_id": row["upstream_id"],
            "downstream_id": row["downstream_id"],
            "unknown": False,
            "level": level,
            "cert_id": cert_id,
            "expires": expires,
            "evidence_id": evidence_id,
        }
        item: dict[str, Any] = {
            "id": str(row["id"]),
            "row_ver": int(row["row_ver"]),
            "upstream_id": upstream,
            "downstream_id": str(row["downstream_id"]),
            "unknown": False,
            "level": level,
            "shared_upstream": shared,
            "cert_status": cert_status,
            "verification_state": verification_state,
            "digest": _edge_digest(data),
        }
        if cert_id is not None:
            item["cert_id"] = str(cert_id)
        if expires is not None:
            item["expires"] = expires.isoformat()
        if evidence_id is not None:
            item["evidence_id"] = str(evidence_id)
        return item

    rows: list[dict[str, Any]] = []
    if supplier_id is None:
        for row in sorted(visible_edges, key=lambda r: (r["created_at"], r["id"]), reverse=True):
            rows.append(make_edge_row(row, 1))
    else:
        visited: dict[str, int] = {str(supplier_id): 0}
        frontier = {str(supplier_id)}
        edge_rows_by_id: dict[str, dict[str, Any]] = {}
        for level in range(1, depth + 1):
            next_frontier: set[str] = set()
            for row in visible_edges:
                if str(row["downstream_id"]) in frontier and str(row["id"]) not in edge_rows_by_id:
                    edge_rows_by_id[str(row["id"])] = make_edge_row(row, level)
                    upstream = str(row["upstream_id"])
                    if upstream not in visited:
                        visited[upstream] = level
                        next_frontier.add(upstream)
            frontier = next_frontier
            if not frontier:
                break
        rows.extend(edge_rows_by_id.values())
        # 缺失已知上游的供应商标为“资料不足”，不得推断为无依赖
        for supplier, level in visited.items():
            if supplier not in upstreams_with_outgoing:
                rows.append(_unknown_row(supplier, level + 1))

    if id is not None:
        rows = [row for row in rows if row["id"] == str(id)]
    rows.sort(key=lambda r: (r.get("level", 1), r["downstream_id"], r["upstream_id"], r["id"]))

    offset = _decode_offset(cursor) if cursor else 0
    page = rows[offset : offset + limit]
    has_more = offset + limit < len(rows)
    response: dict[str, Any] = {
        "items": page,
        "trace": context.trace,
        "as_of": now.isoformat(),
        "stale": False,
        "redacted": [],
    }
    if has_more:
        response["next_cursor"] = _encode_offset(offset + limit)
    if snapshot_id is not None:
        response["snapshot_id"] = str(snapshot_id)
    return response


@router.post("/tiers/document")
def document_tier_relation(
    payload: TiersDocumentInput,
    context: Annotated[RequestContext, Depends(require_permission("tiers.document"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    """补录多级供应关系依据：替换为已扫描证据并标记待核实。"""
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        edge = (
            context.session.execute(
                text(
                    """
                    SELECT e.id, e.row_ver, e.upstream_id, e.downstream_id,
                           up.org_id AS up_org, dn.org_id AS down_org
                    FROM buy.edge e
                    JOIN buy.supplier up ON up.tenant_id = e.tenant_id AND up.id = e.upstream_id
                    JOIN buy.supplier dn ON dn.tenant_id = e.tenant_id AND dn.id = e.downstream_id
                    WHERE e.tenant_id = :tenant AND e.id = :id
                    FOR UPDATE OF e
                    """
                ),
                {"tenant": str(context.tenant_id), "id": str(payload.id)},
            )
            .mappings()
            .first()
        )
        if (
            edge is None
            or edge["up_org"] != context.org_id
            or edge["down_org"] != context.org_id
        ):
            raise DomainError(404, "NOT_VISIBLE", "供应关系不存在或不可见")
        if int(edge["row_ver"]) != payload.expected_version:
            raise DomainError(
                409,
                "CONFLICT",
                "供应关系版本已变化，请刷新后重试",
                current_version=int(edge["row_ver"]),
            )
        evidence = context.session.execute(
            text("SELECT id, org_id FROM gov.file_ref WHERE tenant_id = :tenant AND id = :id"),
            {"tenant": str(context.tenant_id), "id": str(payload.evidence_id)},
        ).first()
        if evidence is None or evidence[1] != context.org_id:
            raise DomainError(422, "RULE_FAILED", "证据文件不存在或无权限", field="evidence_id")
        if not is_file_scanned(
            context.session, tenant_id=context.tenant_id, file_id=payload.evidence_id
        ):
            raise DomainError(422, "RULE_FAILED", "证据文件尚未通过扫描", field="evidence_id")
        new_evidence = f"{PENDING_PREFIX}file:{payload.evidence_id}"
        updated = context.session.execute(
            text(
                """
                UPDATE buy.edge SET evidence = :evidence
                WHERE tenant_id = :tenant AND id = :id
                RETURNING row_ver
                """
            ),
            {
                "evidence": new_evidence,
                "tenant": str(context.tenant_id),
                "id": str(payload.id),
            },
        ).scalar_one()
        context.session.execute(
            text(
                """
                INSERT INTO gov.audit
                  (tenant_id, actor_id, object_key, operation, decision, reason, trace, digest)
                VALUES (:tenant, :actor, :object_key, 'tiers.document', 'allow', :reason,
                        :trace, :digest)
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "actor": str(context.principal.person_id),
                "object_key": f"tier_edge:{payload.id}",
                "reason": "补充供应关系依据（待核实）",
                "trace": context.trace,
                "digest": digest_of("tiers.document", payload.id, payload.evidence_id),
            },
        )
        return 200, {
            "id": str(payload.id),
            "row_ver": int(updated),
            "state": "pending_verification",
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="tiers.document",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body
