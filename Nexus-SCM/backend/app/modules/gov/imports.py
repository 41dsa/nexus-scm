"""数据中心 / 数据接入：模板字段映射、逐行预校验、差异预览、提交覆盖复核与幂等防重。

口径：
- 模板 stock_adjust 将来源列（支持中文/英文别名）映射到目标字段 material_code、
  site_code、bin_code、lot、unit、good、blocked、reserved、target_rev，未识别列列入
  unmapped_source_columns；
- 预检逐行校验：文件内重复业务键（仓库+物料+库位+批号）、未知单位（与物料基本单位不
  一致）、外键失效、数值格式/负数/冻结+占用超过良品等进入 rejected；存在目标库存时按
  文件修订号与当前 logi.stock.rev 比对，匹配为 updated，不匹配或缺少修订号为 conflict，
  不存在为 added；整批校验，存在拒绝行或冲突行时提交不得过账；
- 同一连接器相同文件摘要再次预检直接返回原批次，不重复写入、不新增批次或问题行；
- 提交前重新加载并锁定目标库存行，二次验证修订号：若预览后目标库存已变化/已新增/
  已删除，返回 409 要求刷新后重新预览，零写入；全部校验通过才在同一事务中写入库存、
  追加 gov.raw_event 变更记录并封存批次；
- 错误与冲突行写入 gov.problem 隔离队列；预览摘要 digest 与快照在提交时复核；导入
  不自动执行任何外部业务指令。
"""

from __future__ import annotations

import base64
import csv
import io
import json
import re
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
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

router = APIRouter(tags=["数据中心"])
DEFAULT_LIMIT = 30
MAX_LIMIT = 100
NONNEG_PATTERN = re.compile(r"^(0|[1-9][0-9]{0,15})(\.[0-9]{1,6})?$")
MAX_ROWS = 5000
TEMPLATE_FIELDS: dict[str, dict[str, dict[str, Any]]] = {
    "stock_adjust": {
        "material_code": {
            "aliases": ("material_code", "物料编码", "物料", "sku"),
            "required": True,
        },
        "site_code": {"aliases": ("site_code", "仓库编码", "仓库", "warehouse"), "required": True},
        "bin_code": {"aliases": ("bin_code", "库位", "bin"), "required": True},
        "lot": {"aliases": ("lot", "批号"), "required": True},
        "unit": {"aliases": ("unit", "uom", "单位"), "required": True},
        "good": {"aliases": ("good", "良品", "qty", "数量"), "required": True},
        "blocked": {"aliases": ("blocked", "冻结"), "required": False},
        "reserved": {"aliases": ("reserved", "占用"), "required": False},
        "target_rev": {"aliases": ("target_rev", "rev", "revision", "修订号"), "required": False},
    }
}


class ImportPreviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    file_id: UUID
    connector_id: UUID
    template: str = Field(min_length=1, max_length=2000)


class ImportCommitInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)
    digest: str = Field(min_length=1, max_length=2000)
    snapshot_id: UUID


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


def _resolve_snapshot(
    context: RequestContext, snapshot_id: UUID | None, *, require: bool = False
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
            raise DomainError(422, "RULE_FAILED", "快照未封存，不能用于数据接入", field="snapshot_id")
        return {"id": row[0], "cutoff": row[2]}
    if require:
        raise DomainError(422, "RULE_FAILED", "缺少封存快照", field="snapshot_id")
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


def _normalize_header(value: str) -> str:
    return re.sub(r"\s+", "", str(value)).strip().lower()


def _decimal_text(value: str, label: str, errors: list[str]) -> Decimal | None:
    text_value = value.strip()
    if not text_value:
        return None
    if not NONNEG_PATTERN.match(text_value):
        errors.append(f"{label}不是有效非负十进制数")
        return None
    try:
        return Decimal(text_value)
    except InvalidOperation:
        errors.append(f"{label}格式无效")
        return None


def _parse_file(data: bytes) -> tuple[list[str], list[list[str]]]:
    try:
        text_value = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise DomainError(422, "RULE_FAILED", "导入文件必须为 UTF-8 编码 CSV", field="file_id") from exc
    try:
        rows = list(csv.reader(io.StringIO(text_value)))
    except csv.Error as exc:
        raise DomainError(422, "RULE_FAILED", "CSV 文件解析失败", field="file_id") from exc
    cleaned = [[cell.strip() for cell in row] for row in rows if any(cell.strip() for cell in row)]
    if not cleaned:
        raise DomainError(422, "RULE_FAILED", "导入文件为空", field="file_id")
    header = cleaned[0]
    data_rows = cleaned[1:]
    if not data_rows:
        raise DomainError(422, "RULE_FAILED", "导入文件缺少数据行", field="file_id")
    if len(data_rows) > MAX_ROWS:
        raise DomainError(422, "RULE_FAILED", f"单次导入最多 {MAX_ROWS} 行", field="file_id")
    return header, data_rows


def _detect_mappings(
    template: str, header: list[str]
) -> tuple[dict[str, int], list[dict[str, Any]], list[str]]:
    config = TEMPLATE_FIELDS[template]
    normalized = [_normalize_header(column) for column in header]
    indexes: dict[str, int] = {}
    mappings: list[dict[str, Any]] = []
    used_columns: set[int] = set()
    missing: list[str] = []
    for target_field, spec in config.items():
        aliases = {_normalize_header(alias) for alias in spec["aliases"]}
        found_index: int | None = None
        for index, name in enumerate(normalized):
            if name in aliases:
                found_index = index
                break
        if found_index is None:
            if spec["required"]:
                missing.append(target_field)
            continue
        indexes[target_field] = found_index
        used_columns.add(found_index)
        mappings.append(
            {
                "source_column": header[found_index],
                "target_field": target_field,
                "required": bool(spec["required"]),
            }
        )
    if missing:
        raise DomainError(
            422,
            "RULE_FAILED",
            f"模板缺少必填字段映射：{'、'.join(missing)}",
            field="template",
        )
    unmapped = [
        header[index] for index in range(len(header)) if index not in used_columns
    ]
    return indexes, mappings, unmapped


def _load_reference_maps(
    context: RequestContext,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    materials: dict[str, dict[str, Any]] = {}
    for row in (
        context.session.execute(
            text(
                """
                SELECT id, code, uom FROM plan.material
                WHERE tenant_id = :tenant ORDER BY code, valid_from DESC
                """
            ),
            {"tenant": str(context.tenant_id)},
        )
        .mappings()
        .all()
    ):
        materials.setdefault(str(row["code"]).upper(), dict(row))
    sites: dict[str, dict[str, Any]] = {}
    for row in (
        context.session.execute(
            text(
                """
                SELECT id, code FROM logi.site
                WHERE tenant_id = :tenant AND org_id = :org ORDER BY code
                """
            ),
            {"tenant": str(context.tenant_id), "org": str(context.org_id)},
        )
        .mappings()
        .all()
    ):
        sites.setdefault(str(row["code"]).upper(), dict(row))
    return materials, sites


def _preview_rows(
    context: RequestContext,
    *,
    indexes: dict[str, int],
    data_rows: list[list[str]],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    materials, sites = _load_reference_maps(context)
    parsed: list[dict[str, Any]] = []
    for row_no, cells in enumerate(data_rows, start=1):
        def cell(field: str, row_cells: list[str] = cells) -> str:
            index = indexes.get(field)
            if index is None or index >= len(row_cells):
                return ""
            return row_cells[index]

        parsed.append(
            {
                "row_no": row_no,
                "material_code": cell("material_code"),
                "site_code": cell("site_code"),
                "bin_code": cell("bin_code"),
                "lot": cell("lot"),
                "unit": cell("unit"),
                "good_raw": cell("good"),
                "blocked_raw": cell("blocked") or "0",
                "reserved_raw": cell("reserved") or "0",
                "target_rev_raw": cell("target_rev"),
                "cells": cells,
            }
        )
    business_keys: list[str] = []
    key_counts: dict[str, int] = {}
    for row in parsed:
        key = "|".join(
            [
                row["site_code"].upper(),
                row["material_code"].upper(),
                row["bin_code"],
                row["lot"],
            ]
        )
        row["business_key"] = key
        business_keys.append(key)
        key_counts[key] = key_counts.get(key, 0) + 1

    results: list[dict[str, Any]] = []
    counts = {"added": 0, "updated": 0, "conflict": 0, "rejected": 0}
    for row in parsed:
        errors: list[str] = []
        material_code = row["material_code"].strip().upper()
        site_code = row["site_code"].strip().upper()
        bin_code = row["bin_code"].strip()
        lot = row["lot"].strip()
        unit = row["unit"].strip().upper()
        if not material_code:
            errors.append("缺少物料编码")
        if not site_code:
            errors.append("缺少仓库编码")
        if not bin_code:
            errors.append("缺少库位")
        if not lot:
            errors.append("缺少批号")
        if not unit:
            errors.append("缺少单位")
        good = _decimal_text(row["good_raw"], "良品数量", errors)
        blocked = _decimal_text(row["blocked_raw"], "冻结数量", errors)
        reserved = _decimal_text(row["reserved_raw"], "占用数量", errors)
        target_rev: int | None = None
        if row["target_rev_raw"].strip():
            rev_text = row["target_rev_raw"].strip()
            if not rev_text.isdigit():
                errors.append("修订号必须为非负整数")
            else:
                target_rev = int(rev_text)
        if key_counts[row["business_key"]] > 1:
            errors.append("文件内重复业务键")
        material = materials.get(material_code) if material_code else None
        site = sites.get(site_code) if site_code else None
        if material_code and material is None:
            errors.append(f"外键失效：物料 {material_code} 不存在")
        if site_code and site is None:
            errors.append(f"外键失效：仓库 {site_code} 不存在或不属于当前组织")
        if material is not None and unit and unit != str(material["uom"]).upper():
            errors.append(
                f"未知单位：{unit}（物料 {material_code} 基本单位为 {material['uom']}）"
            )
        if (
            good is not None
            and blocked is not None
            and reserved is not None
            and reserved + blocked > good
        ):
            errors.append("冻结数量与占用数量之和超过良品数量")

        item: dict[str, Any] = {
            "row_no": row["row_no"],
            "business_key": row["business_key"],
            "material_code": material_code,
            "site_code": site_code,
            "bin_code": bin_code,
            "lot": lot,
            "unit": unit,
            "good": str(row["good_raw"]).strip(),
            "blocked": str(row["blocked_raw"]).strip(),
            "reserved": str(row["reserved_raw"]).strip(),
            "errors": errors,
        }
        if target_rev is not None:
            item["target_rev"] = target_rev

        if errors:
            item["category"] = "rejected"
            item["target_action"] = "blocked"
            item["reason"] = "；".join(dict.fromkeys(errors))
            counts["rejected"] += 1
            results.append(item)
            continue

        assert good is not None and blocked is not None and reserved is not None
        assert material is not None and site is not None
        existing = (
            context.session.execute(
                text(
                    """
                    SELECT id, good, blocked, reserved, rev FROM logi.stock
                    WHERE tenant_id = :tenant AND site_id = :site AND material_id = :material
                      AND bin_code = :bin AND lot = :lot
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "site": str(site["id"]),
                    "material": str(material["id"]),
                    "bin": bin_code,
                    "lot": lot,
                },
            )
            .mappings()
            .first()
        )
        after = {
            "good": str(good),
            "blocked": str(blocked),
            "reserved": str(reserved),
        }
        item["after"] = after
        if existing is None:
            if target_rev is not None and target_rev != 0:
                item["category"] = "conflict"
                item["target_action"] = "conflict"
                item["reason"] = f"目标库存不存在，但文件指定修订号 {target_rev}"
                item["errors"] = [item["reason"]]
                counts["conflict"] += 1
            else:
                item["category"] = "added"
                item["target_action"] = "insert"
                item["expected_rev"] = 0
                counts["added"] += 1
            results.append(item)
            continue
        before = {
            "good": format(Decimal(existing["good"]).normalize(), "f"),
            "blocked": format(Decimal(existing["blocked"]).normalize(), "f"),
            "reserved": format(Decimal(existing["reserved"]).normalize(), "f"),
            "rev": int(existing["rev"]),
        }
        item["before"] = before
        if target_rev is None:
            item["category"] = "conflict"
            item["target_action"] = "conflict"
            item["reason"] = f"目标库存已存在，缺少修订号（当前修订号 {int(existing['rev'])}）"
            item["errors"] = [item["reason"]]
            counts["conflict"] += 1
        elif target_rev != int(existing["rev"]):
            item["category"] = "conflict"
            item["target_action"] = "conflict"
            item["reason"] = (
                f"目标修订号不匹配：文件 {target_rev}，当前 {int(existing['rev'])}，请刷新后重新预览"
            )
            item["errors"] = [item["reason"]]
            item["expected_rev"] = int(existing["rev"])
            counts["conflict"] += 1
        else:
            item["category"] = "updated"
            item["target_action"] = "update"
            item["expected_rev"] = int(existing["rev"])
            counts["updated"] += 1
        results.append(item)
    return results, counts


@router.post("/imports/preview", status_code=202)
def preview_import(
    payload: ImportPreviewInput,
    context: Annotated[RequestContext, Depends(require_permission("imports.preview"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        template = payload.template.strip()
        if template not in TEMPLATE_FIELDS:
            raise DomainError(
                422, "RULE_FAILED", f"未知导入模板：仅支持 {'、'.join(TEMPLATE_FIELDS)}", field="template"
            )
        connector = (
            context.session.execute(
                text(
                    """
                    SELECT id, org_id, source_key, scope_key FROM gov.connector
                    WHERE tenant_id = :tenant AND id = :id
                    """
                ),
                {"tenant": str(context.tenant_id), "id": str(payload.connector_id)},
            )
            .mappings()
            .first()
        )
        if connector is None or connector["org_id"] != context.org_id:
            raise DomainError(404, "NOT_VISIBLE", "连接器不存在或不可见", field="connector_id")
        file_row = (
            context.session.execute(
                text(
                    """
                    SELECT id, org_id, object_key, digest, classification FROM gov.file_ref
                    WHERE tenant_id = :tenant AND id = :id
                    """
                ),
                {"tenant": str(context.tenant_id), "id": str(payload.file_id)},
            )
            .mappings()
            .first()
        )
        if file_row is None or file_row["org_id"] != context.org_id:
            raise DomainError(404, "NOT_VISIBLE", "导入文件不存在或不可见", field="file_id")
        store = LocalObjectStore()
        data = store.get_bytes(payload.file_id)
        if data is None:
            raise DomainError(404, "NOT_VISIBLE", "导入文件内容不存在或不可见", field="file_id")
        actual_digest = compute_checksum(data)
        if actual_digest != file_row["digest"]:
            raise DomainError(
                422, "RULE_FAILED", "文件内容摘要与登记摘要不一致，拒绝预检", field="file_id"
            )
        checksum = file_row["digest"]
        existing = (
            context.session.execute(
                text(
                    """
                    SELECT id FROM gov.batch
                    WHERE tenant_id = :tenant AND connector_id = :connector
                      AND checksum = :checksum AND template = :template
                    ORDER BY created_at, id LIMIT 1
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "connector": str(payload.connector_id),
                    "checksum": checksum,
                    "template": template,
                },
            )
            .first()
        )
        if existing is not None:
            job_id, _ = create_job(
                context.session,
                tenant_id=context.tenant_id,
                org_id=context.org_id,
                actor_id=context.principal.person_id,
                job_key=f"imports.preview.duplicate:{existing[0]}:{uuid4()}",
                kind="imports.preview",
            )
            start_job(context.session, tenant_id=context.tenant_id, job_id=job_id)
            finish_job(
                context.session,
                tenant_id=context.tenant_id,
                job_id=job_id,
                state="succeeded",
                result=JobResult(result_ids=[existing[0]], progress=100),
            )
            _audit_allow(
                context,
                operation="imports.preview",
                object_key=f"batch:{existing[0]}",
                reason=f"相同文件摘要返回原批次，不重复写入：template={template} checksum={checksum}",
                digest_value=digest(
                    "imports.preview.duplicate",
                    existing[0],
                    payload.connector_id,
                    checksum,
                    template,
                ),
            )
            return 202, {"job_id": str(job_id), "state": "queued", "trace": context.trace}

        snapshot = _resolve_snapshot(context, None)
        if snapshot is None:
            raise DomainError(422, "RULE_FAILED", "缺少封存快照，无法预检导入", field="snapshot_id")
        header, data_rows = _parse_file(data)
        indexes, mappings, unmapped = _detect_mappings(template, header)
        rows, counts = _preview_rows(context, indexes=indexes, data_rows=data_rows)
        row_count = len(rows)
        rejected = counts["rejected"] > 0
        import_state = "rejected" if rejected else "validated"
        batch_id = uuid4()
        now = datetime.now(UTC)
        preview_digest = digest(
            "import-preview/v1",
            batch_id,
            template,
            checksum,
            snapshot["id"],
            mappings,
            unmapped,
            counts,
            rows,
        )
        diff = {
            "counts": counts,
            "rows": rows,
            "unmapped_source_columns": unmapped,
            "reconciled": False,
        }
        batch_state = "blocked" if rejected else "loading"
        context.session.execute(
            text(
                """
                INSERT INTO gov.batch
                  (tenant_id, id, connector_id, checksum, from_seq, to_seq, expected,
                   actual, state, template, file_id, snapshot_id, preview_digest,
                   import_state, mappings, diff, row_count, previewed_at, previewed_by)
                VALUES (:tenant, :id, :connector, :checksum, 0, :to_seq, :expected,
                        0, :state, :template, :file_id, :snapshot, :preview_digest,
                        :import_state, CAST(:mappings AS jsonb), CAST(:diff AS jsonb),
                        :row_count, :previewed_at, :previewed_by)
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "id": str(batch_id),
                "connector": str(payload.connector_id),
                "checksum": checksum,
                "to_seq": row_count,
                "expected": row_count,
                "state": batch_state,
                "template": template,
                "file_id": str(payload.file_id),
                "snapshot": str(snapshot["id"]),
                "preview_digest": preview_digest,
                "import_state": import_state,
                "mappings": json.dumps(mappings, ensure_ascii=False),
                "diff": json.dumps(diff, ensure_ascii=False),
                "row_count": row_count,
                "previewed_at": now,
                "previewed_by": str(context.principal.person_id),
            },
        )
        for row in rows:
            if row["category"] not in ("rejected", "conflict"):
                continue
            context.session.execute(
                text(
                    """
                    INSERT INTO gov.problem
                      (tenant_id, batch_id, business_key, original_ref, owner_id, result,
                       org_id, state, rule_code, severity)
                    VALUES (:tenant, :batch, :key, :ref, :owner, :result,
                            :org, 'open', 'import_rejected', 'warning')
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "batch": str(batch_id),
                    "key": row["business_key"],
                    "ref": f"row:{row['row_no']}",
                    "owner": str(context.principal.person_id),
                    "org": str(context.org_id),
                    "result": row.get("reason") or "；".join(row.get("errors") or []),
                },
            )
        job_id, _ = create_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            job_key=f"imports.preview:{batch_id}",
            kind="imports.preview",
            snapshot_id=snapshot["id"],
        )
        start_job(context.session, tenant_id=context.tenant_id, job_id=job_id)
        finish_job(
            context.session,
            tenant_id=context.tenant_id,
            job_id=job_id,
            state="succeeded",
            result=JobResult(result_ids=[batch_id], progress=100),
        )
        _audit_allow(
            context,
            operation="imports.preview",
            object_key=f"batch:{batch_id}",
            reason=(
                f"导入预检：template={template}，文件 {payload.file_id}，摘要 {checksum}，"
                f"新增 {counts['added']}，更新 {counts['updated']}，冲突 {counts['conflict']}，"
                f"拒绝 {counts['rejected']}"
            ),
            digest_value=digest(
                "imports.preview",
                batch_id,
                payload.connector_id,
                payload.file_id,
                checksum,
                template,
                counts,
            ),
        )
        return 202, {"job_id": str(job_id), "state": "queued", "trace": context.trace}

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="imports.preview",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.post("/imports/commit", status_code=202)
def commit_import(
    payload: ImportCommitInput,
    context: Annotated[RequestContext, Depends(require_permission("imports.commit"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        batch = (
            context.session.execute(
                text(
                    """
                    SELECT b.*, c.org_id AS connector_org_id, c.source_key AS connector_source_key
                    FROM gov.batch b
                    JOIN gov.connector c ON c.tenant_id = b.tenant_id AND c.id = b.connector_id
                    WHERE b.tenant_id = :tenant AND b.id = :id
                    FOR UPDATE OF b
                    """
                ),
                {"tenant": str(context.tenant_id), "id": str(payload.id)},
            )
            .mappings()
            .first()
        )
        if (
            batch is None
            or batch["connector_org_id"] != context.org_id
            or batch["template"] is None
        ):
            raise DomainError(404, "NOT_VISIBLE", "导入批次不存在或不可见", field="id")
        if int(batch["row_ver"]) != payload.expected_version:
            raise DomainError(
                409,
                "CONFLICT",
                f"导入批次版本已变化（当前 v{int(batch['row_ver'])}），请刷新后重试",
                field="expected_version",
            )
        if batch["preview_digest"] != payload.digest:
            raise DomainError(
                409, "CONFLICT", "预览摘要不匹配，请刷新后重新预览", field="digest"
            )
        if batch["import_state"] == "rejected":
            raise DomainError(
                422,
                "RULE_FAILED",
                "批次存在拒绝行（重复行、未知单位或外键错误等），整批不得过账",
                field="id",
            )
        if batch["import_state"] in ("committed", "reconciled"):
            raise DomainError(
                409, "CONFLICT", "导入批次已提交，不能重复写入", field="id"
            )
        if batch["import_state"] != "validated":
            raise DomainError(
                409, "CONFLICT", "导入批次尚未完成有效预检，请重新预览", field="id"
            )
        snapshot = _resolve_snapshot(context, payload.snapshot_id, require=True)
        assert snapshot is not None
        if batch["snapshot_id"] != snapshot["id"]:
            raise DomainError(
                409, "CONFLICT", "数据快照已变化，请刷新后重新预览", field="snapshot_id"
            )
        diff = batch["diff"] if isinstance(batch["diff"], dict) else {}
        counts = diff.get("counts") if isinstance(diff.get("counts"), dict) else {}
        rows = diff.get("rows") if isinstance(diff.get("rows"), list) else []
        if int(counts.get("rejected", 0)) > 0:
            raise DomainError(
                422,
                "RULE_FAILED",
                "批次存在拒绝行（重复行、未知单位或外键错误等），整批不得过账",
                field="id",
            )
        if not rows:
            raise DomainError(422, "RULE_FAILED", "批次无可提交的差异行", field="id")
        if int(counts.get("conflict", 0)) > 0:
            first_conflict = next(
                (row for row in rows if row.get("category") == "conflict"), None
            )
            key_text = first_conflict.get("business_key") if first_conflict else ""
            raise DomainError(
                409,
                "CONFLICT",
                f"导入前目标修订号冲突：业务键 {key_text}，请刷新后重新预览",
                field="id",
            )

        # 第一阶段：重新校验全部目标修订号并锁定目标库存行，零写入
        materials, sites = _load_reference_maps(context)
        prepared: list[dict[str, Any]] = []
        now = datetime.now(UTC)
        for row in rows:
            category = row.get("category")
            business_key = row.get("business_key") or ""
            material_code = str(row.get("material_code") or "").upper()
            site_code = str(row.get("site_code") or "").upper()
            material = materials.get(material_code)
            site = sites.get(site_code)
            if material is None or site is None:
                raise DomainError(
                    409,
                    "CONFLICT",
                    f"目标主数据或节点已变化：业务键 {business_key}，请刷新后重新预览",
                    field="id",
                )
            existing = (
                context.session.execute(
                    text(
                        """
                        SELECT id, good, blocked, reserved, rev FROM logi.stock
                        WHERE tenant_id = :tenant AND site_id = :site AND material_id = :material
                          AND bin_code = :bin AND lot = :lot
                        FOR UPDATE
                        """
                    ),
                    {
                        "tenant": str(context.tenant_id),
                        "site": str(site["id"]),
                        "material": str(material["id"]),
                        "bin": row.get("bin_code") or "",
                        "lot": row.get("lot") or "",
                    },
                )
                .mappings()
                .first()
            )
            if category == "added":
                if existing is not None:
                    raise DomainError(
                        409,
                        "CONFLICT",
                        f"预览后目标库存已新增：业务键 {business_key}，请刷新后重新预览",
                        field="id",
                    )
                prepared.append(
                    {
                        "row": row,
                        "category": "added",
                        "site_id": site["id"],
                        "material_id": material["id"],
                    }
                )
            elif category == "updated":
                if existing is None:
                    raise DomainError(
                        409,
                        "CONFLICT",
                        f"预览后目标库存已不存在：业务键 {business_key}，请刷新后重新预览",
                        field="id",
                    )
                expected_rev = int(row.get("expected_rev", -1))
                if int(existing["rev"]) != expected_rev:
                    raise DomainError(
                        409,
                        "CONFLICT",
                        (
                            f"导入前库存已变：业务键 {business_key} 当前修订号 {int(existing['rev'])}"
                            f" 与预览 {expected_rev} 不一致，请刷新后重新预览"
                        ),
                        field="id",
                    )
                prepared.append(
                    {
                        "row": row,
                        "category": "updated",
                        "stock_id": existing["id"],
                        "expected_rev": expected_rev,
                    }
                )
            else:
                raise DomainError(
                    422, "RULE_FAILED", f"未知差异类型：{category}", field="id"
                )

        # 第二阶段：写入库存、追加 raw_event 变更记录
        applied = 0
        for item in prepared:
            row = item["row"]
            good = Decimal(str(row.get("good")))
            blocked = Decimal(str(row.get("blocked")))
            reserved = Decimal(str(row.get("reserved")))
            if item["category"] == "added":
                stock_id = uuid4()
                try:
                    context.session.execute(
                        text(
                            """
                            INSERT INTO logi.stock
                              (tenant_id, id, site_id, material_id, bin_code, lot,
                               good, blocked, reserved, rev)
                            VALUES (:tenant, :id, :site, :material, :bin, :lot,
                                    :good, :blocked, :reserved, 1)
                            """
                        ),
                        {
                            "tenant": str(context.tenant_id),
                            "id": str(stock_id),
                            "site": str(item["site_id"]),
                            "material": str(item["material_id"]),
                            "bin": row.get("bin_code"),
                            "lot": row.get("lot"),
                            "good": good,
                            "blocked": blocked,
                            "reserved": reserved,
                        },
                    )
                except Exception as exc:  # noqa: BLE001
                    raise DomainError(
                        409,
                        "CONFLICT",
                        f"导入目标发生并发变化：业务键 {row.get('business_key')}，请刷新后重新预览",
                        field="id",
                    ) from exc
                new_rev = 1
            else:
                updated = (
                    context.session.execute(
                        text(
                            """
                            UPDATE logi.stock
                            SET good = :good, blocked = :blocked, reserved = :reserved,
                                rev = rev + 1
                            WHERE tenant_id = :tenant AND id = :id AND rev = :expected
                            RETURNING id, rev
                            """
                        ),
                        {
                            "good": good,
                            "blocked": blocked,
                            "reserved": reserved,
                            "tenant": str(context.tenant_id),
                            "id": str(item["stock_id"]),
                            "expected": item["expected_rev"],
                        },
                    )
                    .mappings()
                    .first()
                )
                if updated is None:
                    raise DomainError(
                        409,
                        "CONFLICT",
                        f"导入前库存已变：业务键 {row.get('business_key')}，请刷新后重新预览",
                        field="id",
                    )
                stock_id = updated["id"]
                new_rev = int(updated["rev"])
            event_checksum = digest(
                "import-row/v1",
                batch["id"],
                row.get("row_no"),
                row.get("business_key"),
                new_rev,
                str(good),
                str(blocked),
                str(reserved),
            )
            context.session.execute(
                text(
                    """
                    INSERT INTO gov.raw_event
                      (tenant_id, batch_id, connector_id, external, rev, event_key,
                       occurred_at, object_key, checksum)
                    VALUES (:tenant, :batch, :connector, :external, :rev, :event_key,
                            :occurred_at, :object_key, :checksum)
                    ON CONFLICT DO NOTHING
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "batch": str(batch["id"]),
                    "connector": str(batch["connector_id"]),
                    "external": row.get("business_key"),
                    "rev": new_rev,
                    "event_key": f"import:{batch['id']}:{row.get('row_no')}",
                    "occurred_at": now,
                    "object_key": f"logi.stock:{stock_id}",
                    "checksum": event_checksum,
                },
            )
            applied += 1
        context.session.execute(
            text(
                """
                UPDATE gov.batch
                SET state = 'ready', actual = expected, import_state = 'committed',
                    committed_at = :now, committed_by = :actor
                WHERE tenant_id = :tenant AND id = :id
                """
            ),
            {
                "now": now,
                "actor": str(context.principal.person_id),
                "tenant": str(context.tenant_id),
                "id": str(batch["id"]),
            },
        )
        job_id, _ = create_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            job_key=f"imports.commit:{batch['id']}",
            kind="imports.commit",
            snapshot_id=snapshot["id"],
        )
        start_job(context.session, tenant_id=context.tenant_id, job_id=job_id)
        finish_job(
            context.session,
            tenant_id=context.tenant_id,
            job_id=job_id,
            state="succeeded",
            result=JobResult(result_ids=[batch["id"]], progress=100),
        )
        _audit_allow(
            context,
            operation="imports.commit",
            object_key=f"batch:{batch['id']}",
            reason=(
                f"导入提交：template={batch['template']}，新增 {counts.get('added', 0)}，"
                f"更新 {counts.get('updated', 0)}，实际写入 {applied} 行，逐行复核目标修订号一致"
            ),
            digest_value=digest(
                "imports.commit",
                batch["id"],
                payload.expected_version,
                payload.digest,
                snapshot["id"],
                counts,
                applied,
                payload.expected_version,
            ),
        )
        return 202, {"job_id": str(job_id), "state": "queued", "trace": context.trace}

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="imports.commit",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.get("/imports")
def list_imports(
    context: Annotated[RequestContext, Depends(require_permission("imports.read"))],
    id: Annotated[UUID | None, Query()] = None,
    job_id: Annotated[UUID | None, Query()] = None,
    snapshot_id: Annotated[UUID | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    from_at: Annotated[datetime | None, Query()] = None,
    to_at: Annotated[datetime | None, Query()] = None,
    batch_id: Annotated[UUID | None, Query()] = None,
    state: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
) -> dict[str, Any]:
    del job_id
    for name, moment in (("from_at", from_at), ("to_at", to_at)):
        if moment is not None and moment.tzinfo is None:
            raise DomainError(400, "BAD_INPUT", f"{name} 必须包含时区", field=name)
    if from_at is not None and to_at is not None and to_at <= from_at:
        raise DomainError(400, "BAD_INPUT", "时间上界必须晚于下界", field="to_at")
    snapshot = _resolve_snapshot(context, snapshot_id)
    clauses = [
        "b.tenant_id = :tenant",
        "c.org_id = :org",
        "b.template IS NOT NULL",
    ]
    params: dict[str, Any] = {
        "tenant": str(context.tenant_id),
        "org": str(context.org_id),
    }
    if snapshot_id is not None and snapshot is not None:
        clauses.append("b.snapshot_id = :snapshot")
        params["snapshot"] = str(snapshot["id"])
    if id is not None:
        clauses.append("b.id = :id")
        params["id"] = str(id)
    if batch_id is not None:
        clauses.append("b.id = :batch_id")
        params["batch_id"] = str(batch_id)
    if state:
        clauses.append("b.import_state = :state")
        params["state"] = state
    if from_at is not None:
        clauses.append("b.created_at >= :from_at")
        params["from_at"] = from_at
    if to_at is not None:
        clauses.append("b.created_at <= :to_at")
        params["to_at"] = to_at
    rows = (
        context.session.execute(
            text(
                """
                SELECT b.*, c.source_key AS connector_source_key
                FROM gov.batch b
                JOIN gov.connector c ON c.tenant_id = b.tenant_id AND c.id = b.connector_id
                WHERE """
                + " AND ".join(clauses)
                + " ORDER BY b.created_at DESC, b.id DESC"
            ),
            params,
        )
        .mappings()
        .all()
    )
    if (id is not None or batch_id is not None) and not rows:
        raise DomainError(404, "NOT_VISIBLE", "导入批次不存在或不可见", field="id")

    batch_ids = [str(row["id"]) for row in rows]
    problems_by_batch: dict[str, list[dict[str, Any]]] = {}
    if batch_ids:
        problem_rows = (
            context.session.execute(
                text(
                    """
                    SELECT id, batch_id, business_key, original_ref, owner_id, result, created_at
                    FROM gov.problem
                    WHERE tenant_id = :tenant AND batch_id = ANY(CAST(:ids AS uuid[]))
                    ORDER BY created_at, id
                    """
                ),
                {"tenant": str(context.tenant_id), "ids": batch_ids},
            )
            .mappings()
            .all()
        )
        for problem in problem_rows:
            entry: dict[str, Any] = {
                "id": str(problem["id"]),
                "business_key": problem["business_key"],
                "original_ref": problem["original_ref"],
                "owner_id": str(problem["owner_id"]),
                "created_at": problem["created_at"].isoformat(),
            }
            if problem["result"]:
                entry["result"] = problem["result"]
            problems_by_batch.setdefault(str(problem["batch_id"]), []).append(entry)

    items: list[dict[str, Any]] = []
    for row in rows:
        diff = row["diff"] if isinstance(row["diff"], dict) else {}
        counts_raw = diff.get("counts") if isinstance(diff.get("counts"), dict) else {}
        counts = {
            "added": int(counts_raw.get("added", 0)),
            "updated": int(counts_raw.get("updated", 0)),
            "conflict": int(counts_raw.get("conflict", 0)),
            "rejected": int(counts_raw.get("rejected", 0)),
        }
        mappings_raw = row["mappings"] if isinstance(row["mappings"], list) else []
        item: dict[str, Any] = {
            "id": str(row["id"]),
            "row_ver": int(row["row_ver"]),
            "state": row["import_state"],
            "expected": int(row["expected"]),
            "actual": int(row["actual"]),
            "conflict_count": counts["conflict"] + counts["rejected"],
            "checksum": row["checksum"],
            "digest": row["preview_digest"] or "",
            "template": row["template"],
            "connector_id": str(row["connector_id"]),
            "connector_source_key": row["connector_source_key"],
            "row_count": int(row["row_count"] or 0),
            "counts": counts,
            "mappings": mappings_raw,
            "unmapped_source_columns": diff.get("unmapped_source_columns") or [],
            "rows": diff.get("rows") or [],
            "problems": problems_by_batch.get(str(row["id"]), []),
            "reconciled": bool(
                row["import_state"] in ("committed", "reconciled")
                and int(row["actual"]) == int(row["expected"])
            ),
            "created_at": row["created_at"].isoformat(),
        }
        if row["file_id"] is not None:
            item["file_id"] = str(row["file_id"])
        if row["snapshot_id"] is not None:
            item["snapshot_id"] = str(row["snapshot_id"])
        if row["preview_digest"]:
            item["preview_digest"] = row["preview_digest"]
        if row["previewed_at"] is not None:
            item["previewed_at"] = row["previewed_at"].isoformat()
        if row["previewed_by"] is not None:
            item["previewed_by"] = str(row["previewed_by"])
        if row["committed_at"] is not None:
            item["committed_at"] = row["committed_at"].isoformat()
        if row["committed_by"] is not None:
            item["committed_by"] = str(row["committed_by"])
        items.append(item)

    summary = {
        "batch_count": len(items),
        "validated_count": sum(1 for item in items if item["state"] == "validated"),
        "committed_count": sum(1 for item in items if item["state"] == "committed"),
        "rejected_count": sum(1 for item in items if item["state"] == "rejected"),
        "total_rows": sum(item["row_count"] for item in items),
        "conflict_rows": sum(item["counts"]["conflict"] for item in items),
        "rejected_rows": sum(item["counts"]["rejected"] for item in items),
    }
    connectors = (
        context.session.execute(
            text(
                """
                SELECT id, source_key, scope_key FROM gov.connector
                WHERE tenant_id = :tenant AND org_id = :org
                ORDER BY source_key, id LIMIT 500
                """
            ),
            {"tenant": str(context.tenant_id), "org": str(context.org_id)},
        )
        .mappings()
        .all()
    )
    files = (
        context.session.execute(
            text(
                """
                SELECT id, object_key, digest, classification, created_at FROM gov.file_ref
                WHERE tenant_id = :tenant AND org_id = :org
                ORDER BY created_at DESC, id DESC LIMIT 300
                """
            ),
            {"tenant": str(context.tenant_id), "org": str(context.org_id)},
        )
        .mappings()
        .all()
    )
    offset = _decode_offset(cursor) if cursor else 0
    page_items = items[offset : offset + limit]
    now = datetime.now(UTC)
    as_of = snapshot["cutoff"] if snapshot is not None else now
    response: dict[str, Any] = {
        "items": page_items,
        "trace": context.trace,
        "as_of": as_of.isoformat(),
        "stale": False,
        "redacted": [],
        "summary": summary,
        "connectors": [
            {
                "id": str(row["id"]),
                "source_key": row["source_key"],
                "scope_key": row["scope_key"],
            }
            for row in connectors
        ],
        "files": [
            {
                "id": str(row["id"]),
                "object_key": row["object_key"],
                "digest": row["digest"],
                "classification": row["classification"],
                "created_at": row["created_at"].isoformat(),
            }
            for row in files
        ],
    }
    if snapshot is not None:
        response["snapshot_id"] = str(snapshot["id"])
    if offset + limit < len(items):
        response["next_cursor"] = _encode_offset(offset + limit)
    return response
