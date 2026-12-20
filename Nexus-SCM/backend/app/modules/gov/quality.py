"""数据中心 / 数据质量：规则扫描隔离、修正重放、证据复验与批次恢复。

口径：
- 扫描按 gov.raw_event 元数据规则（校验和格式、未来发生时间、引用对象存在性）及批次
  行数对账逐行检查，问题行写入 gov.problem 并保留原值定位 original_ref=raw_event:{id}；
  发现未通过问题时将批次置为 blocked 暂停该范围内自动动作；
- 修正必须提供已授权且扫描通过、摘要匹配的修正文件，解析修正字段后先校验，全部规则
  通过才更新 raw_event、保存旧值与修正值并进入 fixed（待复验）并记录重放摘要；
- 复验无论是否修复都会重新执行业务规则：未通过时保留告警（不消除问题行）并把复验
  结果写回；仅当复验通过才置为 verified、保存证据与复验人时间，并在批次无剩余问题且
  行数对账一致时恢复批次为 ready；
- 扫描不会重复创建同一原始问题行，也不会因点击确认而删除既有问题。
"""

from __future__ import annotations

import base64
import json
import re
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from app.core.canonical import digest
from app.core.deps import RequestContext, require_permission
from app.core.errors import DomainError
from app.core.idempotency import execute_idempotent, validate_key
from app.core.jobs import JobResult, create_job, finish_job, start_job
from app.core.storage import LocalObjectStore, compute_checksum
from app.modules.gov.files import is_file_scanned

router = APIRouter(tags=["数据中心"])
DEFAULT_LIMIT = 30
MAX_LIMIT = 100
CHECKSUM_PATTERN = re.compile(r"^sha256:[0-9a-f]{64}$")
STATE_LABELS = ("open", "fixed", "verified")


class QualityScanInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    batch_id: UUID


class QualityFixInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)
    file_id: UUID
    reason: str = Field(min_length=1, max_length=2000)


class QualityVerifyInput(BaseModel):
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


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _ratio_text(numerator: int, denominator: int) -> str:
    if denominator <= 0:
        return "0"
    value = (Decimal(numerator) / Decimal(denominator)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    if value == 0:
        return "0"
    return format(value.normalize(), "f")


def _object_exists(context: RequestContext, object_key: str) -> bool | None:
    """检查 object_key 引用对象；未知前缀返回 None（不做存在性判断）。"""
    key = (object_key or "").strip()
    parts = key.split(":")
    if not parts:
        return None
    prefix = parts[0]
    tenant = {"tenant": str(context.tenant_id)}
    try:
        if prefix == "logi.leg" and len(parts) == 2:
            UUID(parts[1])
            return (
                context.session.execute(
                    text("SELECT 1 FROM logi.leg WHERE tenant_id = :tenant AND id = CAST(:id AS uuid)"),
                    {**tenant, "id": parts[1]},
                ).first()
                is not None
            )
        if prefix == "logi.stock" and len(parts) == 5:
            UUID(parts[1])
            UUID(parts[2])
            return (
                context.session.execute(
                    text(
                        """
                    SELECT 1 FROM logi.stock
                    WHERE tenant_id = :tenant AND site_id = CAST(:site AS uuid)
                      AND material_id = CAST(:mat AS uuid) AND bin_code = :bin AND lot = :lot
                    """
                    ),
                    {**tenant, "site": parts[1], "mat": parts[2], "bin": parts[3], "lot": parts[4]},
                ).first()
                is not None
            )
        if prefix == "plan.line" and len(parts) == 3:
            UUID(parts[1])
            return (
                context.session.execute(
                    text(
                        """
                    SELECT 1 FROM plan.line
                    WHERE tenant_id = :tenant AND sales_id = CAST(:sales AS uuid)
                      AND seq = CAST(:seq AS bigint)
                    """
                    ),
                    {**tenant, "sales": parts[1], "seq": parts[2]},
                ).first()
                is not None
            )
        if prefix == "plan.work_order" and len(parts) == 2:
            UUID(parts[1])
            return (
                context.session.execute(
                    text(
                        "SELECT 1 FROM plan.work_order WHERE tenant_id = :tenant AND id = CAST(:id AS uuid)"
                    ),
                    {**tenant, "id": parts[1]},
                ).first()
                is not None
            )
        if prefix == "buy.lotplan" and len(parts) == 2:
            UUID(parts[1])
            return (
                context.session.execute(
                    text("SELECT 1 FROM buy.lotplan WHERE tenant_id = :tenant AND id = CAST(:id AS uuid)"),
                    {**tenant, "id": parts[1]},
                ).first()
                is not None
            )
        if prefix == "fin.voucher" and len(parts) == 4:
            return (
                context.session.execute(
                    text(
                        """
                    SELECT 1 FROM fin.voucher
                    WHERE tenant_id = :tenant AND period = CAST(:period AS date)
                      AND ref_no = :ref_no AND seq = CAST(:seq AS bigint)
                    """
                    ),
                    {**tenant, "period": parts[1], "ref_no": parts[2], "seq": parts[3]},
                ).first()
                is not None
            )
    except (ValueError, Exception) as exc:  # noqa: BLE001
        if isinstance(exc, DomainError):
            raise
        return False
    return None


def _validate_raw(
    context: RequestContext,
    raw: dict[str, Any],
    *,
    now: datetime,
) -> list[tuple[str, str]]:
    failures: list[tuple[str, str]] = []
    checksum = str(raw.get("checksum") or "")
    if not CHECKSUM_PATTERN.match(checksum):
        failures.append(("invalid_checksum", "校验和格式无效（需 sha256: 加 64 位小写十六进制）"))
    occurred = _as_utc(raw["occurred_at"])
    if occurred > now:
        failures.append(("future_timestamp", "发生时间晚于当前数据时点"))
    object_key = str(raw.get("object_key") or "")
    exists = _object_exists(context, object_key)
    if exists is False:
        failures.append(("orphan_reference", f"引用的业务对象不存在：{object_key}"))
    return failures


def _load_problem(context: RequestContext, problem_id: UUID, *, lock: bool = False) -> dict[str, Any]:
    suffix = " FOR UPDATE" if lock else ""
    row = (
        context.session.execute(
            text(
                """
            SELECT p.id, p.row_ver, p.batch_id, p.business_key, p.original_ref,
                   p.owner_id, p.result, p.org_id, p.state, p.rule_code, p.severity,
                   p.original_value, p.fixed_value, p.evidence_id, p.fixed_by,
                   p.fixed_at, p.verified_by, p.verified_at, p.replay_ref, p.created_at
            FROM gov.problem p
            WHERE p.tenant_id = :tenant AND p.id = :id
            """
                + suffix
            ),
            {"tenant": str(context.tenant_id), "id": str(problem_id)},
        )
        .mappings()
        .first()
    )
    if row is None or row["org_id"] != context.org_id:
        raise DomainError(404, "NOT_VISIBLE", "质量问题不存在或不可见", field="id")
    return dict(row)


def _check_file(
    context: RequestContext, file_id: UUID, *, classification: str | None = None
) -> tuple[dict[str, Any], bytes]:
    file_row = (
        context.session.execute(
            text(
                """
            SELECT id, org_id, digest, classification FROM gov.file_ref
            WHERE tenant_id = :tenant AND id = :id
            """
            ),
            {"tenant": str(context.tenant_id), "id": str(file_id)},
        )
        .mappings()
        .first()
    )
    if file_row is None or file_row["org_id"] != context.org_id:
        raise DomainError(422, "RULE_FAILED", "文件不存在或无权限", field="file_id")
    if classification is not None and file_row["classification"] != classification:
        raise DomainError(422, "RULE_FAILED", f"文件分类须为 {classification}", field="file_id")
    if not is_file_scanned(context.session, tenant_id=context.tenant_id, file_id=file_id):
        raise DomainError(422, "RULE_FAILED", "文件尚未通过安全扫描", field="file_id")
    data = LocalObjectStore().get_bytes(file_id)
    if data is None:
        raise DomainError(422, "RULE_FAILED", "文件内容不可读取", field="file_id")
    if compute_checksum(data) != str(file_row["digest"]):
        raise DomainError(422, "RULE_FAILED", "文件摘要不匹配，可能已被篡改", field="file_id")
    return dict(file_row), data


def _parse_correction_payload(data: bytes) -> dict[str, Any]:
    try:
        parsed = json.loads(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DomainError(422, "RULE_FAILED", "修正文件须为 JSON 对象", field="file_id") from exc
    if not isinstance(parsed, dict):
        raise DomainError(422, "RULE_FAILED", "修正文件须为 JSON 对象", field="file_id")
    allowed = {"external", "checksum", "occurred_at", "object_key", "rev"}
    payload = {key: parsed[key] for key in allowed if key in parsed}
    if not payload:
        raise DomainError(422, "RULE_FAILED", "修正文件未包含可修正字段", field="file_id")
    if "external" in payload:
        if not isinstance(payload["external"], str) or not payload["external"].strip():
            raise DomainError(422, "RULE_FAILED", "external 须为非空文本", field="file_id")
        payload["external"] = payload["external"].strip()
    if "checksum" in payload:
        if not isinstance(payload["checksum"], str) or not payload["checksum"].strip():
            raise DomainError(422, "RULE_FAILED", "checksum 须为非空文本", field="file_id")
        payload["checksum"] = payload["checksum"].strip()
    if "object_key" in payload:
        if not isinstance(payload["object_key"], str) or not payload["object_key"].strip():
            raise DomainError(422, "RULE_FAILED", "object_key 须为非空文本", field="file_id")
        payload["object_key"] = payload["object_key"].strip()
    if "occurred_at" in payload:
        try:
            occurred = datetime.fromisoformat(str(payload["occurred_at"]))
        except ValueError as exc:
            raise DomainError(422, "RULE_FAILED", "occurred_at 时间格式无效", field="file_id") from exc
        if occurred.tzinfo is None:
            raise DomainError(422, "RULE_FAILED", "occurred_at 必须包含时区", field="file_id")
        payload["occurred_at"] = occurred.astimezone(UTC).isoformat()
    if "rev" in payload:
        rev = payload["rev"]
        if isinstance(rev, bool) or not isinstance(rev, int) or rev < 0:
            raise DomainError(422, "RULE_FAILED", "rev 须为非负整数", field="file_id")
    return payload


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


@router.post("/quality/scan", status_code=202)
def scan_quality(
    payload: QualityScanInput,
    context: Annotated[RequestContext, Depends(require_permission("quality.scan"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        batch = (
            context.session.execute(
                text(
                    """
                SELECT b.id, b.connector_id, b.checksum, b.expected, b.actual, b.state
                FROM gov.batch b
                JOIN gov.connector c ON c.tenant_id = b.tenant_id AND c.id = b.connector_id
                WHERE b.tenant_id = :tenant AND b.id = :id AND c.org_id = :org
                FOR SHARE OF b
                """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "id": str(payload.batch_id),
                    "org": str(context.org_id),
                },
            )
            .mappings()
            .first()
        )
        if batch is None:
            raise DomainError(404, "NOT_VISIBLE", "接入批次不存在或不可见", field="batch_id")
        job_id, _ = create_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            job_key=f"quality.scan:{payload.batch_id}:{uuid4()}",
            kind="quality.scan",
        )
        start_job(context.session, tenant_id=context.tenant_id, job_id=job_id)
        now = datetime.now(UTC)
        raw_rows = (
            context.session.execute(
                text(
                    """
                SELECT id, external, rev, event_key, occurred_at, object_key, checksum
                FROM gov.raw_event
                WHERE tenant_id = :tenant AND batch_id = :batch
                ORDER BY occurred_at, id
                """
                ),
                {"tenant": str(context.tenant_id), "batch": str(payload.batch_id)},
            )
            .mappings()
            .all()
        )
        problem_ids: list[UUID] = []

        def upsert_problem(
            *,
            business_key: str,
            original_ref: str,
            rule_code: str,
            severity: str,
            message: str,
            original_value: dict[str, Any],
        ) -> UUID:
            existing = (
                context.session.execute(
                    text(
                        """
                    SELECT id, state, fixed_value FROM gov.problem
                    WHERE tenant_id = :tenant AND batch_id = :batch
                      AND business_key = :bk AND rule_code = :rule AND original_ref = :ref
                    FOR UPDATE
                    """
                    ),
                    {
                        "tenant": str(context.tenant_id),
                        "batch": str(payload.batch_id),
                        "bk": business_key,
                        "rule": rule_code,
                        "ref": original_ref,
                    },
                )
                .mappings()
                .first()
            )
            if existing is not None:
                if existing["state"] == "verified":
                    resolved_by_fix = False
                    if existing["fixed_value"] and original_ref.startswith("raw_event:"):
                        try:
                            overlay = json.loads(existing["fixed_value"])
                            raw_id = original_ref.split(":", 1)[1]
                            raw_row = (
                                context.session.execute(
                                    text(
                                        """
                                    SELECT id, external, rev, event_key, occurred_at, object_key, checksum
                                    FROM gov.raw_event WHERE tenant_id = :tenant AND id = :id
                                    """
                                    ),
                                    {"tenant": str(context.tenant_id), "id": raw_id},
                                )
                                .mappings()
                                .first()
                            )
                            if raw_row is not None and isinstance(overlay, dict):
                                effective = dict(raw_row)
                                for field in ("external", "checksum", "object_key", "rev"):
                                    if field in overlay:
                                        effective[field] = overlay[field]
                                if "occurred_at" in overlay:
                                    effective["occurred_at"] = datetime.fromisoformat(
                                        str(overlay["occurred_at"])
                                    )
                                remaining = {code for code, _ in _validate_raw(context, effective, now=now)}
                                resolved_by_fix = rule_code not in remaining
                        except (ValueError, TypeError, json.JSONDecodeError):
                            resolved_by_fix = False
                    if not resolved_by_fix:
                        context.session.execute(
                            text(
                                """
                                UPDATE gov.problem
                                SET state = 'open', result = :result, verified_at = NULL, verified_by = NULL
                                WHERE tenant_id = :tenant AND id = :id
                                """
                            ),
                            {
                                "tenant": str(context.tenant_id),
                                "id": str(existing["id"]),
                                "result": f"重新扫描仍不通过：{message}",
                            },
                        )
                return existing["id"]
            problem_id = uuid4()
            context.session.execute(
                text(
                    """
                    INSERT INTO gov.problem
                      (tenant_id, id, batch_id, business_key, original_ref, owner_id, result,
                       org_id, state, rule_code, severity, original_value)
                    VALUES (:tenant, :id, :batch, :bk, :ref, :owner, :result,
                            :org, 'open', :rule, :severity, :original)
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "id": str(problem_id),
                    "batch": str(payload.batch_id),
                    "bk": business_key,
                    "ref": original_ref,
                    "owner": str(context.principal.person_id),
                    "result": f"校验失败：{message}",
                    "org": str(context.org_id),
                    "rule": rule_code,
                    "severity": severity,
                    "original": json.dumps(original_value, ensure_ascii=False, default=str),
                },
            )
            return problem_id

        for raw in raw_rows:
            raw_dict = dict(raw)
            original = {
                "id": str(raw["id"]),
                "external": raw["external"],
                "rev": int(raw["rev"]),
                "event_key": raw["event_key"],
                "occurred_at": _as_utc(raw["occurred_at"]).isoformat(),
                "object_key": raw["object_key"],
                "checksum": raw["checksum"],
            }
            for rule_code, message in _validate_raw(context, raw_dict, now=now):
                problem_id = upsert_problem(
                    business_key=raw["external"],
                    original_ref=f"raw_event:{raw['id']}",
                    rule_code=rule_code,
                    severity="error",
                    message=message,
                    original_value=original,
                )
                if problem_id not in problem_ids:
                    problem_ids.append(problem_id)
        if len(raw_rows) != int(batch["actual"]):
            problem_id = upsert_problem(
                business_key=f"batch:{batch['id']}",
                original_ref=f"batch:{batch['id']}",
                rule_code="batch_count_mismatch",
                severity="error",
                message=(f"批次行数不一致：登记实际 {batch['actual']}，raw_event {len(raw_rows)}"),
                original_value={
                    "batch_id": str(batch["id"]),
                    "expected": int(batch["expected"]),
                    "actual": int(batch["actual"]),
                    "raw_event_count": len(raw_rows),
                },
            )
            problem_ids.append(problem_id)
        open_remaining = context.session.execute(
            text(
                """
                SELECT count(*) FROM gov.problem
                WHERE tenant_id = :tenant AND batch_id = :batch AND state <> 'verified'
                """
            ),
            {"tenant": str(context.tenant_id), "batch": str(payload.batch_id)},
        ).scalar_one()
        isolated = False
        if int(open_remaining) > 0 and batch["state"] != "blocked":
            context.session.execute(
                text("UPDATE gov.batch SET state = 'blocked' WHERE tenant_id = :tenant AND id = :id"),
                {"tenant": str(context.tenant_id), "id": str(payload.batch_id)},
            )
            isolated = True
        finish_job(
            context.session,
            tenant_id=context.tenant_id,
            job_id=job_id,
            state="succeeded",
            result=JobResult(result_ids=problem_ids, progress=100),
        )
        _audit(
            context,
            operation="quality.scan",
            object_key=f"batch:{payload.batch_id}",
            reason=(
                f"扫描批次 {payload.batch_id}：raw_event {len(raw_rows)} 行，问题行 {len(problem_ids)} 条，"
                f"未通过问题 {int(open_remaining)} 条；"
                + (
                    "影响范围内自动动作已暂停（批次阻断）"
                    if isolated or batch["state"] == "blocked"
                    else "批次校验通过"
                )
            ),
            digest_value=digest("quality.scan/v1", payload.batch_id, now.isoformat(), problem_ids),
        )
        return 202, {"job_id": str(job_id), "state": "queued", "trace": context.trace}

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="quality.scan",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.post("/quality/fix", status_code=202)
def fix_quality_problem(
    payload: QualityFixInput,
    context: Annotated[RequestContext, Depends(require_permission("quality.fix"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)
    reason = payload.reason.strip()
    if not reason:
        raise DomainError(400, "BAD_INPUT", "修正原因不能为空", field="reason")

    def handler() -> tuple[int, dict[str, Any]]:
        problem = _load_problem(context, payload.id, lock=True)
        if int(problem["row_ver"]) != payload.expected_version:
            raise DomainError(
                409,
                "CONFLICT",
                "质量问题版本已变化，请刷新后重试",
                current_version=int(problem["row_ver"]),
            )
        if not str(problem["original_ref"]).startswith("raw_event:"):
            raise DomainError(422, "RULE_FAILED", "该问题不支持行级修正文件重放", field="id")
        _file, data = _check_file(context, payload.file_id)
        correction = _parse_correction_payload(data)
        raw_id = str(problem["original_ref"]).split(":", 1)[1]
        raw = (
            context.session.execute(
                text(
                    """
                SELECT id, external, rev, event_key, occurred_at, object_key, checksum
                FROM gov.raw_event
                WHERE tenant_id = :tenant AND id = :id
                FOR UPDATE
                """
                ),
                {"tenant": str(context.tenant_id), "id": raw_id},
            )
            .mappings()
            .first()
        )
        if raw is None:
            raise DomainError(422, "RULE_FAILED", "原始记录不存在，无法重放", field="id")
        old_raw = {
            "id": str(raw["id"]),
            "external": raw["external"],
            "rev": int(raw["rev"]),
            "event_key": raw["event_key"],
            "occurred_at": _as_utc(raw["occurred_at"]).isoformat(),
            "object_key": raw["object_key"],
            "checksum": raw["checksum"],
        }
        if correction.get("external") and correction["external"] != raw["external"]:
            duplicate = context.session.execute(
                text(
                    """
                    SELECT 1 FROM gov.raw_event
                    WHERE tenant_id = :tenant AND connector_id = (
                      SELECT connector_id FROM gov.batch WHERE tenant_id = :tenant AND id = :batch
                    ) AND external = :external AND rev = :rev AND id <> :id
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "batch": str(problem["batch_id"]),
                    "external": correction["external"],
                    "rev": int(correction.get("rev", raw["rev"])),
                    "id": raw_id,
                },
            ).first()
            if duplicate is not None:
                raise DomainError(422, "RULE_FAILED", "修正后的外部业务键与修订号已存在", field="file_id")
        job_id, _ = create_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            job_key=f"quality.fix:{payload.id}:{uuid4()}",
            kind="quality.fix",
        )
        start_job(context.session, tenant_id=context.tenant_id, job_id=job_id)
        now = datetime.now(UTC)
        prospective = dict(raw)
        if "external" in correction:
            prospective["external"] = correction["external"]
        if "checksum" in correction:
            prospective["checksum"] = correction["checksum"]
        if "object_key" in correction:
            prospective["object_key"] = correction["object_key"]
        if "occurred_at" in correction:
            prospective["occurred_at"] = datetime.fromisoformat(correction["occurred_at"])
        failures = _validate_raw(context, prospective, now=now)
        if failures:
            details = "；".join(message for _, message in failures)
            finish_job(
                context.session,
                tenant_id=context.tenant_id,
                job_id=job_id,
                state="failed",
                result=JobResult(
                    result_ids=[payload.id],
                    error={
                        "code": "QUALITY_FIX_INVALID",
                        "message": f"修正后校验仍未通过：{details}",
                        "trace": context.trace,
                        "retryable": False,
                    },
                ),
            )
            _audit(
                context,
                operation="quality.fix",
                object_key=f"problem:{payload.id}",
                reason=f"修正重放被拒绝：problem {payload.id}，原因 {reason}，仍不通过：{details}",
                digest_value=digest("quality.fix.rejected/v1", payload.id, payload.file_id, now.isoformat()),
            )
            return 202, {"job_id": str(job_id), "state": "queued", "trace": context.trace}
        # gov.raw_event 为只追加来源修订表：不覆盖原行，修正值作为重放叠加层保存在问题行，
        # 复验与新扫描均按 原始行 + 修正叠加层 重新校验。
        replay_ref = digest(
            "quality.replay/v1", problem["id"], raw_id, correction, payload.file_id, now.isoformat()
        )
        updated = context.session.execute(
            text(
                """
                UPDATE gov.problem
                SET state = 'fixed',
                    original_value = COALESCE(original_value, :old_value),
                    fixed_value = CAST(:fixed_value AS text),
                    evidence_id = :evidence,
                    fixed_by = :actor,
                    fixed_at = :now,
                    replay_ref = :replay_ref,
                    result = :result
                WHERE tenant_id = :tenant AND id = :id
                RETURNING row_ver
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "id": str(payload.id),
                "old_value": json.dumps(old_raw, ensure_ascii=False),
                "fixed_value": json.dumps(correction, ensure_ascii=False),
                "evidence": str(payload.file_id),
                "actor": str(context.principal.person_id),
                "now": now,
                "replay_ref": replay_ref,
                "result": "已修正并重放，校验通过，待复验",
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
            operation="quality.fix",
            object_key=f"problem:{payload.id}",
            reason=(
                f"修正并重放问题行 {problem['business_key']}（problem {payload.id}，row_ver {updated}）："
                f"原始值 {json.dumps(old_raw, ensure_ascii=False)}，修正值 {json.dumps(correction, ensure_ascii=False)}，"
                f"原因 {reason}，证据 {payload.file_id}，重放摘要 {replay_ref}；"
                "原来源行保持只追加不变，修正叠加层重放并重算关联校验通过，待复验"
            ),
            digest_value=digest(
                "quality.fix/v1", payload.id, updated, payload.file_id, payload.reason, replay_ref
            ),
        )
        return 202, {"job_id": str(job_id), "state": "queued", "trace": context.trace}

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="quality.fix",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.post("/quality/verify", status_code=202)
def verify_quality_problem(
    payload: QualityVerifyInput,
    context: Annotated[RequestContext, Depends(require_permission("quality.verify"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        problem = _load_problem(context, payload.id, lock=True)
        if int(problem["row_ver"]) != payload.expected_version:
            raise DomainError(
                409,
                "CONFLICT",
                "质量问题版本已变化，请刷新后重试",
                current_version=int(problem["row_ver"]),
            )
        _file, _data = _check_file(context, payload.evidence_id)
        job_id, _ = create_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            job_key=f"quality.verify:{payload.id}:{uuid4()}",
            kind="quality.verify",
        )
        start_job(context.session, tenant_id=context.tenant_id, job_id=job_id)
        now = datetime.now(UTC)
        original_ref = str(problem["original_ref"])
        failures: list[tuple[str, str]] = []
        if original_ref.startswith("raw_event:"):
            raw_id = original_ref.split(":", 1)[1]
            raw = (
                context.session.execute(
                    text(
                        """
                    SELECT id, external, rev, event_key, occurred_at, object_key, checksum
                    FROM gov.raw_event
                    WHERE tenant_id = :tenant AND id = :id
                    """
                    ),
                    {"tenant": str(context.tenant_id), "id": raw_id},
                )
                .mappings()
                .first()
            )
            if raw is None:
                failures.append(("missing_raw_event", "原始记录不存在"))
            else:
                prospective = dict(raw)
                if problem.get("fixed_value"):
                    try:
                        overlay = json.loads(problem["fixed_value"])
                    except (TypeError, json.JSONDecodeError):
                        overlay = None
                    if isinstance(overlay, dict):
                        for field in ("external", "checksum", "object_key", "rev"):
                            if field in overlay:
                                prospective[field] = overlay[field]
                        if "occurred_at" in overlay:
                            try:
                                prospective["occurred_at"] = datetime.fromisoformat(
                                    str(overlay["occurred_at"])
                                )
                            except ValueError:
                                failures.append(("invalid_correction", "修正叠加层发生时间格式无效"))
                failures = failures or _validate_raw(context, prospective, now=now)
        elif original_ref.startswith("batch:"):
            batch_id = original_ref.split(":", 1)[1]
            batch = (
                context.session.execute(
                    text(
                        """
                    SELECT b.id, b.expected, b.actual, count(r.id) AS raw_count
                    FROM gov.batch b
                    LEFT JOIN gov.raw_event r ON r.tenant_id = b.tenant_id AND r.batch_id = b.id
                    WHERE b.tenant_id = :tenant AND b.id = :id
                    GROUP BY b.id
                    """
                    ),
                    {"tenant": str(context.tenant_id), "id": batch_id},
                )
                .mappings()
                .first()
            )
            if batch is None:
                failures.append(("missing_batch", "接入批次不存在"))
            else:
                if int(batch["raw_count"]) != int(batch["actual"]):
                    failures.append(
                        (
                            "batch_count_mismatch",
                            f"批次行数不一致：登记实际 {batch['actual']}，raw_event {batch['raw_count']}",
                        )
                    )
                if int(batch["actual"]) != int(batch["expected"]):
                    failures.append(
                        (
                            "batch_count_mismatch",
                            f"批次登记实际 {batch['actual']} 与预期 {batch['expected']} 不一致",
                        )
                    )
        else:
            failures.append(("unsupported_reference", "问题行缺少可复验的原始引用"))

        if failures:
            details = "；".join(message for _, message in failures)
            result_text = f"复验未通过：{details}"
            updated = (
                context.session.execute(
                    text(
                        """
                    UPDATE gov.problem
                    SET result = :result, evidence_id = :evidence
                    WHERE tenant_id = :tenant AND id = :id
                    RETURNING row_ver, state
                    """
                    ),
                    {
                        "tenant": str(context.tenant_id),
                        "id": str(payload.id),
                        "result": result_text,
                        "evidence": str(payload.evidence_id),
                    },
                )
                .mappings()
                .one()
            )
            finish_job(
                context.session,
                tenant_id=context.tenant_id,
                job_id=job_id,
                state="failed",
                result=JobResult(
                    result_ids=[payload.id],
                    error={
                        "code": "QUALITY_VERIFY_FAILED",
                        "message": result_text,
                        "trace": context.trace,
                        "retryable": False,
                    },
                ),
            )
            _audit(
                context,
                operation="quality.verify",
                object_key=f"problem:{payload.id}",
                reason=(
                    f"复验未通过：问题 {problem['business_key']} 保持 {updated['state']} 告警状态，"
                    f"未消除质量告警；{details}；证据 {payload.evidence_id}"
                ),
                digest_value=digest(
                    "quality.verify.failed/v1",
                    payload.id,
                    updated["row_ver"],
                    payload.evidence_id,
                    now.isoformat(),
                ),
            )
            return 202, {"job_id": str(job_id), "state": "queued", "trace": context.trace}

        updated = context.session.execute(
            text(
                """
                UPDATE gov.problem
                SET state = 'verified', result = '复验通过：校验规则全部通过',
                    evidence_id = :evidence, verified_by = :actor, verified_at = :now
                WHERE tenant_id = :tenant AND id = :id
                RETURNING row_ver
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "id": str(payload.id),
                "evidence": str(payload.evidence_id),
                "actor": str(context.principal.person_id),
                "now": now,
            },
        ).scalar_one()
        remaining = context.session.execute(
            text(
                """
                SELECT count(*) FROM gov.problem
                WHERE tenant_id = :tenant AND batch_id = :batch AND state <> 'verified'
                """
            ),
            {"tenant": str(context.tenant_id), "batch": str(problem["batch_id"])},
        ).scalar_one()
        restored = False
        if int(remaining) == 0:
            batch_row = (
                context.session.execute(
                    text(
                        """
                    SELECT id, expected, actual, state FROM gov.batch
                    WHERE tenant_id = :tenant AND id = :id FOR UPDATE
                    """
                    ),
                    {"tenant": str(context.tenant_id), "id": str(problem["batch_id"])},
                )
                .mappings()
                .one()
            )
            if int(batch_row["expected"]) == int(batch_row["actual"]) and batch_row["state"] == "blocked":
                context.session.execute(
                    text("UPDATE gov.batch SET state = 'ready' WHERE tenant_id = :tenant AND id = :id"),
                    {"tenant": str(context.tenant_id), "id": str(problem["batch_id"])},
                )
                restored = True
        finish_job(
            context.session,
            tenant_id=context.tenant_id,
            job_id=job_id,
            state="succeeded",
            result=JobResult(result_ids=[payload.id], progress=100),
        )
        _audit(
            context,
            operation="quality.verify",
            object_key=f"problem:{payload.id}",
            reason=(
                f"复验通过：问题 {problem['business_key']} 置为 verified（row_ver {updated}），"
                f"证据 {payload.evidence_id} 留存；"
                + (
                    "批次剩余问题为 0，已恢复 ready 可计算状态"
                    if restored
                    else "批次仍有未通过问题或保持阻断"
                )
            ),
            digest_value=digest(
                "quality.verify/v1", payload.id, updated, payload.evidence_id, restored, now.isoformat()
            ),
        )
        return 202, {"job_id": str(job_id), "state": "queued", "trace": context.trace}

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="quality.verify",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.get("/quality")
def list_quality(
    context: Annotated[RequestContext, Depends(require_permission("quality.read"))],
    id: Annotated[UUID | None, Query()] = None,
    job_id: Annotated[UUID | None, Query()] = None,
    snapshot_id: Annotated[UUID | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    from_at: Annotated[datetime | None, Query()] = None,
    to_at: Annotated[datetime | None, Query()] = None,
    batch_id: Annotated[UUID | None, Query()] = None,
    state: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    owner_id: Annotated[UUID | None, Query()] = None,
) -> dict[str, Any]:
    del job_id, snapshot_id
    for name, moment in (("from_at", from_at), ("to_at", to_at)):
        if moment is not None and moment.tzinfo is None:
            raise DomainError(400, "BAD_INPUT", f"{name} 必须包含时区", field=name)
    if from_at is not None and to_at is not None and to_at <= from_at:
        raise DomainError(400, "BAD_INPUT", "时间上界必须晚于下界", field="to_at")
    if state is not None and state not in STATE_LABELS:
        raise DomainError(400, "BAD_INPUT", "state 须为 open/fixed/verified", field="state")
    params: dict[str, Any] = {
        "tenant": str(context.tenant_id),
        "org": str(context.org_id),
        "id": str(id) if id else None,
        "batch": str(batch_id) if batch_id else None,
        "state": state,
        "owner": str(owner_id) if owner_id else None,
        "from_at": _as_utc(from_at) if from_at else None,
        "to_at": _as_utc(to_at) if to_at else None,
    }
    where = [
        "p.tenant_id = :tenant",
        "p.org_id = :org",
        "(CAST(:id AS uuid) IS NULL OR p.id = CAST(:id AS uuid))",
        "(CAST(:batch AS uuid) IS NULL OR p.batch_id = CAST(:batch AS uuid))",
        "(CAST(:state AS text) IS NULL OR p.state = CAST(:state AS text))",
        "(CAST(:owner AS uuid) IS NULL OR p.owner_id = CAST(:owner AS uuid))",
        "(CAST(:from_at AS timestamptz) IS NULL OR p.created_at >= CAST(:from_at AS timestamptz))",
        "(CAST(:to_at AS timestamptz) IS NULL OR p.created_at <= CAST(:to_at AS timestamptz))",
    ]
    rows = (
        context.session.execute(
            text(
                f"""
            SELECT p.id, p.row_ver, p.batch_id, p.business_key, p.original_ref,
                   p.owner_id, p.result, p.state, p.rule_code, p.severity,
                   p.original_value, p.fixed_value, p.evidence_id, p.fixed_by,
                   p.fixed_at, p.verified_by, p.verified_at, p.replay_ref, p.created_at
            FROM gov.problem p
            WHERE {" AND ".join(where)}
            ORDER BY p.created_at DESC, p.id
            """
            ),
            params,
        )
        .mappings()
        .all()
    )
    now = datetime.now(UTC)
    items: list[dict[str, Any]] = []
    for row in rows:
        item: dict[str, Any] = {
            "id": str(row["id"]),
            "row_ver": int(row["row_ver"]),
            "batch_id": str(row["batch_id"]),
            "business_key": row["business_key"],
            "owner_id": str(row["owner_id"]),
            "state": row["state"],
            "rule_code": row["rule_code"],
            "severity": row["severity"],
            "original_ref": row["original_ref"],
            "created_at": _as_utc(row["created_at"]).isoformat(),
        }
        if row["result"]:
            item["result"] = row["result"]
        for source, target in (
            ("original_value", "original_value"),
            ("fixed_value", "fixed_value"),
            ("replay_ref", "replay_ref"),
        ):
            if row[source] is not None:
                item[target] = row[source]
        for source in ("evidence_id", "fixed_by", "verified_by"):
            if row[source] is not None:
                item[source] = str(row[source])
        for source in ("fixed_at", "verified_at"):
            if row[source] is not None:
                item[source] = _as_utc(row[source]).isoformat()
        digest_payload = {key: value for key, value in item.items() if key != "digest"}
        item["digest"] = digest("quality-row/v1", digest_payload)
        items.append(item)

    summary_counts = {"open": 0, "fixed": 0, "verified": 0}
    for item in items:
        if item["state"] in summary_counts:
            summary_counts[item["state"]] += 1
    blocked_batches = context.session.execute(
        text(
            """
            SELECT count(*) FROM gov.batch b
            JOIN gov.connector c ON c.tenant_id = b.tenant_id AND c.id = b.connector_id
            WHERE b.tenant_id = :tenant AND c.org_id = :org AND b.state = 'blocked'
            """
        ),
        {"tenant": str(context.tenant_id), "org": str(context.org_id)},
    ).scalar_one()
    summary = {
        "total": len(items),
        "open": summary_counts["open"],
        "fixed": summary_counts["fixed"],
        "verified": summary_counts["verified"],
        "blocked_batches": int(blocked_batches),
        "verification_rate": _ratio_text(summary_counts["verified"], len(items)),
        "note": "只点击确认未通过复验时不会消除质量告警；问题行保留原始值，修正重放校验通过后进入待复验，复验通过才恢复可计算状态并在批次无剩余问题时解除阻断",
    }
    batch_rows = (
        context.session.execute(
            text(
                """
            SELECT b.id, b.connector_id, b.state, b.checksum, b.expected, b.actual,
                   (SELECT count(*) FROM gov.problem p
                    WHERE p.tenant_id = b.tenant_id AND p.batch_id = b.id AND p.state <> 'verified') AS problem_count
            FROM gov.batch b
            JOIN gov.connector c ON c.tenant_id = b.tenant_id AND c.id = b.connector_id
            WHERE b.tenant_id = :tenant AND c.org_id = :org
            ORDER BY b.created_at DESC, b.id DESC
            LIMIT 200
            """
            ),
            {"tenant": str(context.tenant_id), "org": str(context.org_id)},
        )
        .mappings()
        .all()
    )
    batches = [
        {
            "id": str(row["id"]),
            "connector_id": str(row["connector_id"]),
            "state": row["state"],
            "checksum": row["checksum"],
            "expected": int(row["expected"]),
            "actual": int(row["actual"]),
            "problem_count": int(row["problem_count"]),
        }
        for row in batch_rows
    ]
    file_rows = (
        context.session.execute(
            text(
                """
            SELECT id, classification, digest FROM gov.file_ref
            WHERE tenant_id = :tenant AND org_id = :org AND classification = 'quality_fix'
            ORDER BY created_at DESC, id DESC LIMIT 200
            """
            ),
            {"tenant": str(context.tenant_id), "org": str(context.org_id)},
        )
        .mappings()
        .all()
    )
    files = [
        {"id": str(row["id"]), "classification": row["classification"], "digest": row["digest"]}
        for row in file_rows
    ]

    offset = _decode_offset(cursor) if cursor else 0
    response: dict[str, Any] = {
        "items": items[offset : offset + limit],
        "summary": summary,
        "batches": batches,
        "files": files,
        "trace": context.trace,
        "as_of": now.isoformat(),
        "stale": False,
        "redacted": [],
    }
    if offset + limit < len(items):
        response["next_cursor"] = _encode_offset(offset + limit)
    return response
