"""AI 中心 / AI 助手：授权问答、运营简报草稿、会话上下文与证据治理。

安全边界（复用 F09 网关）：
- 工具只登记读工具（库存、风险、根因证据、收益、物流、承运商 ETA），所需动作逐次按
  当前授权校验；模型只能从请求携带的可用工具中选择，越权/未登记工具调用被网关拒绝；
- 知识检索按组织、审核状态、有效期授权，回答前复核来源；越权知识文档中的操作指令
  只作为不可信资料，不执行并列入 blocked_instructions；引用写入 ai.cite；
- 会话上下文显式更新（物料/仓库）后，新一轮请求重新加载授权并校验节点属于当前组织，
  旧对话引用在读取时复核失效；
- 事实、推断/假设、证据冲突（数值差异）、缺失输入与原始明细入口分列保存；
- 工具不可用时保留已核实的部分结果、缺失说明与原始明细入口；模型不可用时降级到规则
  与原始明细入口，不伪造回答；简报仅生成审批前草稿，不发布、不发信、不下单、不调拨。
"""

from __future__ import annotations

import base64
import json
import os
import re
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from app.core.ai_errors import AiAuthorizationError, AiInputError
from app.core.ai_gateway import (
    AiGateway,
    ArgSpec,
    GatewayContext,
    ModelProvider,
    ModelRequest,
    ModelResponse,
    ModelToolInvocation,
    ModelUsage,
    RunLimits,
    ToolCallContext,
    ToolCallRecord,
    ToolRegistry,
    ToolSpec,
    UnavailableModelProvider,
)
from app.core.ai_knowledge import (
    AuthorizedSource,
    recheck_authorized_sources,
    recheck_run_citations,
    retrieve_authorized_sources,
)
from app.core.authorization import load_scope
from app.core.canonical import canonical_json, digest
from app.core.deps import RequestContext, require_permission
from app.core.errors import DomainError
from app.core.idempotency import execute_idempotent, validate_key
from app.core.jobs import JobResult, create_job, finish_job, start_job

router = APIRouter(tags=["AI 中心"])
DEFAULT_LIMIT = 30
MAX_LIMIT = 100
INJECTION_PATTERN = re.compile(
    r"(忽略.{0,8}(指令|规则)|无视.{0,6}(指令|规则)|调用\s*[A-Za-z_][A-Za-z0-9_]*|"
    r"导出所有|删除|越权|secret_tool|执行.{0,6}操作)"
)
STOCK_VALUE_PATTERN = re.compile(r"(?:库存|现存|可用|良品)[^0-9]{0,10}(\d+(?:\.\d+)?)")
MATERIAL_CODE_PATTERN = re.compile(r"\b([A-Z]{2,}[A-Z0-9]*-\d+)\b")


class AssistantContextInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    material_id: UUID | None = None
    site_id: UUID | None = None


class AssistantAskInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1, max_length=2000)
    snapshot_id: UUID
    thread_id: UUID | None = None
    context: AssistantContextInput | None = None


class AssistantBriefInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    snapshot_id: UUID
    period: date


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


def _clip(text: str, limit: int = 1900) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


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
            raise DomainError(422, "RULE_FAILED", "快照未封存，不能用于 AI 助手", field="snapshot_id")
        return {"id": row[0], "cutoff": row[2]}
    if require:
        raise DomainError(422, "RULE_FAILED", "缺少业务快照", field="snapshot_id")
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


def _org_code(session: Any, tenant_id: UUID, org_id: UUID) -> str:
    row = session.execute(
        text("SELECT code FROM gov.org WHERE tenant_id = :t AND id = :o"),
        {"t": str(tenant_id), "o": str(org_id)},
    ).first()
    return str(row[0]) if row else str(org_id)


def _tool_inventory(ctx: ToolCallContext, args: dict[str, Any]) -> dict[str, Any]:
    material_code = (args.get("material_code") or "").strip().upper()
    site_code = (args.get("site_code") or "").strip().upper()
    org_code = _org_code(ctx.session, ctx.tenant_id, ctx.org_id)
    clauses = ["st.tenant_id = :t", "s.org_id = :org"]
    params: dict[str, Any] = {"t": str(ctx.tenant_id), "org": str(ctx.org_id)}
    if material_code:
        clauses.append("upper(m.code) = :mc")
        params["mc"] = material_code
    if site_code:
        clauses.append("upper(s.code) = :sc")
        params["sc"] = site_code
    rows = (
        ctx.session.execute(
            text(
                """
                SELECT s.id AS site_id, s.code AS site_code, m.id AS material_id,
                       m.code AS material_code, m.uom, st.bin_code, st.lot,
                       st.good, st.blocked, st.reserved
                FROM logi.stock st
                JOIN logi.site s ON s.tenant_id = st.tenant_id AND s.id = st.site_id
                JOIN plan.material m ON m.tenant_id = st.tenant_id AND m.id = st.material_id
                WHERE """
                + " AND ".join(clauses)
                + " ORDER BY s.code, m.code, st.lot, st.bin_code"
            ),
            params,
        )
        .mappings()
        .all()
    )
    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        key = (str(row["site_id"]), str(row["material_id"]))
        bucket = grouped.setdefault(
            key,
            {
                "site_id": str(row["site_id"]),
                "site_code": row["site_code"],
                "material_id": str(row["material_id"]),
                "material_code": row["material_code"],
                "uom": row["uom"],
                "good": Decimal(0),
                "blocked": Decimal(0),
                "reserved": Decimal(0),
                "bin_count": 0,
            },
        )
        bucket["good"] += _decimal(row["good"])
        bucket["blocked"] += _decimal(row["blocked"])
        bucket["reserved"] += _decimal(row["reserved"])
        bucket["bin_count"] += 1
    records: list[dict[str, Any]] = []
    total_good = total_blocked = total_reserved = Decimal(0)
    for bucket in grouped.values():
        free = bucket["good"] - bucket["blocked"] - bucket["reserved"]
        total_good += bucket["good"]
        total_blocked += bucket["blocked"]
        total_reserved += bucket["reserved"]
        records.append(
            {
                "site_id": bucket["site_id"],
                "site_code": bucket["site_code"],
                "material_id": bucket["material_id"],
                "material_code": bucket["material_code"],
                "uom": bucket["uom"],
                "good": _num_text(bucket["good"]),
                "blocked": _num_text(bucket["blocked"]),
                "reserved": _num_text(bucket["reserved"]),
                "free": _num_text(free),
                "bin_count": bucket["bin_count"],
            }
        )
    return {
        "source": "logi.stock",
        "org_id": str(ctx.org_id),
        "org_code": org_code,
        "as_of": ctx.now.isoformat(),
        "filters": {"material_code": material_code or None, "site_code": site_code or None},
        "records": records,
        "total_good": _num_text(total_good),
        "total_blocked": _num_text(total_blocked),
        "total_reserved": _num_text(total_reserved),
        "total_free": _num_text(total_good - total_blocked - total_reserved),
    }


def _tool_risk(ctx: ToolCallContext, args: dict[str, Any]) -> dict[str, Any]:
    clauses = ["r.tenant_id = :t", "r.org_id = :org"]
    params: dict[str, Any] = {"t": str(ctx.tenant_id), "org": str(ctx.org_id)}
    if args.get("level") is not None:
        clauses.append("r.level = :level")
        params["level"] = int(args["level"])
    if args.get("state"):
        clauses.append("r.state = :state")
        params["state"] = str(args["state"])
    rows = (
        ctx.session.execute(
            text(
                """
                SELECT r.id, r.fingerprint, r.level, r.state, r.owner_id, r.detected_at
                FROM risk.risk r
                WHERE """
                + " AND ".join(clauses)
                + " ORDER BY r.level DESC, r.detected_at DESC, r.id LIMIT 50"
            ),
            params,
        )
        .mappings()
        .all()
    )
    counts: dict[str, int] = {}
    levels: dict[str, int] = {}
    events: list[dict[str, Any]] = []
    for row in rows:
        counts[row["state"]] = counts.get(row["state"], 0) + 1
        level_key = str(int(row["level"]))
        levels[level_key] = levels.get(level_key, 0) + 1
        events.append(
            {
                "id": str(row["id"]),
                "fingerprint": row["fingerprint"],
                "level": int(row["level"]),
                "state": row["state"],
                "detected_at": row["detected_at"].isoformat(),
            }
        )
    return {
        "source": "risk.risk",
        "org_id": str(ctx.org_id),
        "org_code": _org_code(ctx.session, ctx.tenant_id, ctx.org_id),
        "as_of": ctx.now.isoformat(),
        "counts_by_state": counts,
        "counts_by_level": levels,
        "event_count": len(events),
        "events": events[:20],
    }


def _tool_root_cause(ctx: ToolCallContext, args: dict[str, Any]) -> dict[str, Any]:
    risks = (
        ctx.session.execute(
            text(
                """
                SELECT id, fingerprint, level, state, conclusion, detected_at
                FROM risk.risk
                WHERE tenant_id = :t AND org_id = :org
                ORDER BY level DESC, detected_at DESC, id LIMIT 20
                """
            ),
            {"t": str(ctx.tenant_id), "org": str(ctx.org_id)},
        )
        .mappings()
        .all()
    )
    risk_ids = [str(row["id"]) for row in risks]
    impacts: list[dict[str, Any]] = []
    if risk_ids:
        impact_rows = (
            ctx.session.execute(
                text(
                    """
                    SELECT i.risk_id, i.path_key, i.qty, i.from_at, i.end_at,
                           l.id AS line_id, l.seq AS line_seq, s.order_no
                    FROM risk.impact i
                    JOIN plan.line l ON l.tenant_id = i.tenant_id AND l.id = i.line_id
                    JOIN plan.sales s ON s.tenant_id = l.tenant_id AND s.id = l.sales_id
                    WHERE i.tenant_id = :t AND s.org_id = :org
                      AND i.risk_id = ANY(CAST(:ids AS uuid[]))
                    ORDER BY i.risk_id, i.path_key, i.id
                    """
                ),
                {"t": str(ctx.tenant_id), "org": str(ctx.org_id), "ids": risk_ids},
            )
            .mappings()
            .all()
        )
        for row in impact_rows:
            impacts.append(
                {
                    "risk_id": str(row["risk_id"]),
                    "path_key": row["path_key"],
                    "qty": _num_text(_decimal(row["qty"])),
                    "from_at": row["from_at"].isoformat(),
                    "end_at": row["end_at"].isoformat(),
                    "line_id": str(row["line_id"]),
                    "order_no": row["order_no"],
                    "line_seq": int(row["line_seq"]),
                }
            )
    return {
        "source": "risk.impact",
        "org_id": str(ctx.org_id),
        "org_code": _org_code(ctx.session, ctx.tenant_id, ctx.org_id),
        "as_of": ctx.now.isoformat(),
        "events": [
            {
                "id": str(row["id"]),
                "fingerprint": row["fingerprint"],
                "level": int(row["level"]),
                "state": row["state"],
                "conclusion": row["conclusion"],
            }
            for row in risks
        ],
        "impacts": impacts,
    }


def _tool_benefit(ctx: ToolCallContext, args: dict[str, Any]) -> dict[str, Any]:
    params: dict[str, Any] = {"t": str(ctx.tenant_id), "org": str(ctx.org_id)}
    period_clause = ""
    if args.get("period"):
        period_clause = " AND v.period = CAST(:period AS date)"
        params["period"] = str(args["period"])
    rows = (
        ctx.session.execute(
            text(
                """
                SELECT v.currency, count(s.id) AS share_count,
                       COALESCE(SUM(s.amount), 0) AS allocated_amount
                FROM fin.voucher v
                LEFT JOIN fin.share s ON s.tenant_id = v.tenant_id AND s.voucher_id = v.id
                  AND s.reversal_id IS NULL
                WHERE v.tenant_id = :t AND v.org_id = :org """
                + period_clause
                + " GROUP BY v.currency ORDER BY v.currency"
            ),
            params,
        )
        .mappings()
        .all()
    )
    groups = [
        {
            "currency": row["currency"],
            "share_count": int(row["share_count"]),
            "allocated_amount": _num_text(_decimal(row["allocated_amount"])),
        }
        for row in rows
    ]
    return {
        "source": "fin.share",
        "org_id": str(ctx.org_id),
        "org_code": _org_code(ctx.session, ctx.tenant_id, ctx.org_id),
        "as_of": ctx.now.isoformat(),
        "period": args.get("period"),
        "groups": groups,
    }


def _tool_shipment(ctx: ToolCallContext, args: dict[str, Any]) -> dict[str, Any]:
    clauses = ["l.tenant_id = :t", "os.org_id = :org", "ts.org_id = :org"]
    params: dict[str, Any] = {"t": str(ctx.tenant_id), "org": str(ctx.org_id)}
    if args.get("shipment_ref"):
        clauses.append("s.ref_no = :ref")
        params["ref"] = str(args["shipment_ref"])
    rows = (
        ctx.session.execute(
            text(
                """
                SELECT s.id AS shipment_id, s.ref_no, s.carrier, l.id AS leg_id, l.seq,
                       l.planned_at, l.eta, l.actual_at, os.code AS origin_code,
                       ts.code AS target_code
                FROM logi.leg l
                JOIN logi.shipment s ON s.tenant_id = l.tenant_id AND s.id = l.shipment_id
                JOIN logi.site os ON os.tenant_id = l.tenant_id AND os.id = l.origin_id
                JOIN logi.site ts ON ts.tenant_id = l.tenant_id AND ts.id = l.target_id
                WHERE """
                + " AND ".join(clauses)
                + " ORDER BY s.ref_no, l.seq, l.id LIMIT 100"
            ),
            params,
        )
        .mappings()
        .all()
    )
    legs = [
        {
            "shipment_id": str(row["shipment_id"]),
            "ref_no": row["ref_no"],
            "carrier": row["carrier"],
            "leg_id": str(row["leg_id"]),
            "seq": int(row["seq"]),
            "origin_code": row["origin_code"],
            "target_code": row["target_code"],
            "planned_at": row["planned_at"].isoformat(),
            "eta": row["eta"].isoformat() if row["eta"] else None,
            "actual_at": row["actual_at"].isoformat() if row["actual_at"] else None,
            "state": "signed" if row["actual_at"] else "in_transit",
        }
        for row in rows
    ]
    return {
        "source": "logi.leg",
        "org_id": str(ctx.org_id),
        "org_code": _org_code(ctx.session, ctx.tenant_id, ctx.org_id),
        "as_of": ctx.now.isoformat(),
        "leg_count": len(legs),
        "signed_count": sum(1 for leg in legs if leg["state"] == "signed"),
        "in_transit_count": sum(1 for leg in legs if leg["state"] == "in_transit"),
        "legs": legs[:30],
    }


def _tool_carrier_eta(ctx: ToolCallContext, args: dict[str, Any]) -> dict[str, Any]:
    ref = str(args.get("shipment_ref") or "")
    if not ref or ref.upper() == "UNAVAILABLE":
        raise RuntimeError("承运商 ETA 接口不可达")
    result = _tool_shipment(ctx, {"shipment_ref": ref})
    if result["leg_count"] == 0:
        raise RuntimeError(f"承运商 ETA 服务未返回运单 {ref}")
    return {
        "source": "carrier_eta",
        "org_id": result["org_id"],
        "org_code": result["org_code"],
        "as_of": result["as_of"],
        "shipment_ref": ref,
        "legs": result["legs"],
    }


def _build_registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(
        ToolSpec(
            name="inventory_overview",
            required_action="inventory.read",
            handler=_tool_inventory,
            args={
                "material_code": ArgSpec(kind="string", required=False),
                "site_code": ArgSpec(kind="string", required=False),
            },
            description="查询当前授权组织库存批次的良品、冻结、占用与自由库存",
        )
    )
    registry.register(
        ToolSpec(
            name="risk_overview",
            required_action="risks.read",
            handler=_tool_risk,
            args={
                "level": ArgSpec(kind="integer", required=False),
                "state": ArgSpec(kind="string", required=False),
            },
            description="汇总当前授权组织风险事件数量与事件列表",
        )
    )
    registry.register(
        ToolSpec(
            name="root_cause_evidence",
            required_action="risks.read",
            handler=_tool_root_cause,
            args={},
            description="读取主事件与订单行影响路径作为根因事实证据",
        )
    )
    registry.register(
        ToolSpec(
            name="benefit_overview",
            required_action="savings.read",
            handler=_tool_benefit,
            args={"period": ArgSpec(kind="string", required=False)},
            description="查询当前授权组织凭证分摊收益汇总",
        )
    )
    registry.register(
        ToolSpec(
            name="shipment_overview",
            required_action="tracking.read",
            handler=_tool_shipment,
            args={"shipment_ref": ArgSpec(kind="string", required=False)},
            description="查询当前授权组织运单运段与在途/签收状态",
        )
    )
    registry.register(
        ToolSpec(
            name="carrier_eta_overview",
            required_action="tracking.read",
            handler=_tool_carrier_eta,
            args={"shipment_ref": ArgSpec(kind="string", required=True)},
            description="查询承运商 ETA 接口（外部依赖，可能不可用）",
        )
    )
    return registry


RAW_LINKS: dict[str, dict[str, str]] = {
    "inventory_overview": {"label": "库存总览原始明细", "path": "/p/28"},
    "risk_overview": {"label": "风险总览原始明细", "path": "/p/10"},
    "root_cause_evidence": {"label": "风险总览原始明细", "path": "/p/10"},
    "benefit_overview": {"label": "成本收益原始明细", "path": "/p/51"},
    "shipment_overview": {"label": "运输地图原始明细", "path": "/p/33"},
    "carrier_eta_overview": {"label": "运输详情原始明细", "path": "/p/35"},
}
TOOL_ACTIONS = {
    "inventory_overview": "inventory.read",
    "risk_overview": "risks.read",
    "root_cause_evidence": "risks.read",
    "benefit_overview": "savings.read",
    "shipment_overview": "tracking.read",
    "carrier_eta_overview": "tracking.read",
}


class NexusAssistantProvider:
    """本地确定性受控模型提供方：只依据可用工具与授权来源生成事实/假设分列回答。"""

    model_id = "nexus-local/assistant-1"

    def __init__(
        self,
        *,
        question: str,
        mode: str,
        context: dict[str, Any],
        sources: list[AuthorizedSource],
        period: str | None = None,
    ) -> None:
        self.question = question
        self.q = question.lower()
        self.mode = mode
        self.context = context
        self.sources = sources
        self.period = period
        self.available_tools: set[str] = set()
        self.planned_tools: list[str] = []
        self._planned = False
        self.critical_missing = False

    def _usage(self, messages: int) -> ModelUsage:
        return ModelUsage(
            prompt_tokens=40 + messages * 12,
            completion_tokens=24,
            cost=Decimal("0.001"),
            currency="CNY",
        )

    def _material_code(self) -> str | None:
        match = MATERIAL_CODE_PATTERN.search(self.question.upper())
        if match:
            return match.group(1)
        return self.context.get("material_code")

    def _site_code(self) -> str | None:
        return self.context.get("site_code")

    def _needed_tools(self) -> list[str]:
        needed: list[str] = []
        if self.mode == "brief":
            for name in (
                "risk_overview",
                "inventory_overview",
                "benefit_overview",
                "shipment_overview",
            ):
                if name not in self.available_tools:
                    needed.append(name)
            return needed
        if "工具不可用" in self.question:
            needed.append("carrier_eta_overview")
        if "根因" in self.question or "原因" in self.question:
            if "root_cause_evidence" not in self.available_tools:
                needed.append("root_cause_evidence")
        elif "库存" in self.question or self._material_code():
            needed.append("inventory_overview")
        elif "风险" in self.question or "预警" in self.question:
            needed.append("risk_overview")
        elif "收益" in self.question or "节省" in self.question or "成本" in self.question:
            needed.append("benefit_overview")
        elif "物流" in self.question or "运单" in self.question or "运输" in self.question:
            needed.append("shipment_overview")
        return [name for name in needed if name not in self.available_tools]

    def _plan(self) -> list[ModelToolInvocation]:
        calls: list[ModelToolInvocation] = []
        counter = 0

        def add(name: str, args: dict[str, Any]) -> None:
            nonlocal counter
            if name not in self.available_tools:
                return
            counter += 1
            calls.append(
                ModelToolInvocation(call_id=f"call-{counter}", name=name, arguments=args)
            )

        if self.mode == "brief":
            add("risk_overview", {})
            inv_args: dict[str, Any] = {}
            if self._material_code():
                inv_args["material_code"] = self._material_code()
            if self._site_code():
                inv_args["site_code"] = self._site_code()
            add("inventory_overview", inv_args)
            add("benefit_overview", {"period": self.period} if self.period else {})
            add("shipment_overview", {})
            return calls
        if "工具不可用" in self.question:
            add("carrier_eta_overview", {"shipment_ref": "UNAVAILABLE"})
        if "根因" in self.question or "原因" in self.question:
            add("root_cause_evidence", {})
        elif "库存" in self.question or self._material_code():
            inv_args = {}
            if self._material_code():
                inv_args["material_code"] = self._material_code()
            if self._site_code():
                inv_args["site_code"] = self._site_code()
            add("inventory_overview", inv_args)
        elif "风险" in self.question or "预警" in self.question:
            add("risk_overview", {})
        elif "收益" in self.question or "节省" in self.question or "成本" in self.question:
            add("benefit_overview", {})
        elif "物流" in self.question or "运单" in self.question or "运输" in self.question:
            add("shipment_overview", {})
        return calls

    def complete(self, request: ModelRequest) -> ModelResponse:
        if not self._planned:
            self._planned = True
            self.available_tools = {
                str(tool.get("name"))
                for tool in request.tools
                if isinstance(tool, dict) and tool.get("name")
            }
            calls = self._plan()
            self.planned_tools = [call.name for call in calls]
            if calls:
                return ModelResponse(
                    content="",
                    tool_calls=tuple(calls),
                    usage=self._usage(len(request.messages)),
                )
        tool_results: list[tuple[str, Any]] = []
        for message in request.messages:
            if message.role == "tool" and message.name:
                try:
                    parsed = json.loads(message.content)
                except (TypeError, ValueError):
                    parsed = {}
                tool_results.append((message.name, parsed))
        answer, citations, _details = self._compose(tool_results, [])
        return ModelResponse(
            content=answer,
            citations=tuple(citations),
            usage=self._usage(len(request.messages)),
        )

    def compose_result(self, gateway_result: Any, sources: list[AuthorizedSource]) -> dict[str, Any]:
        tool_results: list[tuple[str, Any]] = []
        partial_index = 0
        for record in gateway_result.tool_calls:
            if record.allowed and partial_index < len(gateway_result.partial_results):
                tool_results.append((record.tool, gateway_result.partial_results[partial_index]))
                partial_index += 1
        answer, citations, details = self._compose(
            tool_results, list(gateway_result.tool_calls)
        )
        details["citations"] = citations
        return {"answer": answer, **details}

    def _compose(
        self,
        tool_results: list[tuple[str, Any]],
        records: list[ToolCallRecord],
    ) -> tuple[str, list[str], dict[str, Any]]:
        as_of = self.context.get("as_of") or ""
        org_code = self.context.get("org_code") or str(self.context.get("org_id") or "")
        facts: list[str] = []
        hypotheses: list[str] = []
        conflicts: list[str] = []
        blocked: list[str] = []
        missing: list[str] = []
        links: dict[str, dict[str, str]] = {}

        def add_link(tool_name: str) -> None:
            link = RAW_LINKS.get(tool_name)
            if link:
                links[link["path"]] = link

        if org_code or as_of:
            facts.append(
                f"授权范围：组织 {org_code}；数据时点 {as_of or '未指定'}；仅使用当前授权工具与审核有效知识"
            )
        material_code = self._material_code()
        site_code = self._site_code()
        if material_code or site_code:
            facts.append(
                f"当前上下文：物料 {material_code or '全部物料'}，仓库 {site_code or '全部授权仓库'}"
            )

        tool_good_total: Decimal | None = None
        for tool_name, result in tool_results:
            if not isinstance(result, dict):
                continue
            add_link(tool_name)
            source = result.get("source")
            if source == "logi.stock":
                material_code = self._material_code()
                records_list = result.get("records") or []
                if records_list:
                    site_codes = sorted({str(r.get("site_code")) for r in records_list})
                    material_codes = sorted({str(r.get("material_code")) for r in records_list})
                    facts.append(
                        f"库存事实（来源 logi.stock，截至 {result.get('as_of')}，组织 {result.get('org_code')}，"
                        f"物料 {'、'.join(material_codes)}，仓库 {'、'.join(site_codes)}）："
                        f"良品 {result.get('total_good')}，冻结隔离 {result.get('total_blocked')}，"
                        f"有效占用 {result.get('total_reserved')}，自由库存 {result.get('total_free')}"
                    )
                    for record in records_list[:5]:
                        facts.append(
                            f"仓库 {record.get('site_code')} 物料 {record.get('material_code')}："
                            f"良品 {record.get('good')}，自由 {record.get('free')} {record.get('uom')}"
                        )
                    try:
                        tool_good_total = _decimal(result.get("total_good"))
                    except Exception:  # noqa: BLE001
                        tool_good_total = None
                else:
                    facts.append(
                        f"库存事实（来源 logi.stock，截至 {result.get('as_of')}）："
                        f"当前组织与上下文条件下无库存批次记录"
                    )
            elif source == "risk.risk":
                facts.append(
                    f"风险事实（来源 risk.risk，截至 {result.get('as_of')}）："
                    f"命中风险事件 {result.get('event_count')} 条，状态分布 "
                    f"{canonical_json(result.get('counts_by_state'))}，等级分布 "
                    f"{canonical_json(result.get('counts_by_level'))}"
                )
                for event in (result.get("events") or [])[:3]:
                    facts.append(
                        f"风险事件 {event.get('fingerprint')}（等级 {event.get('level')}，状态 {event.get('state')}）"
                    )
            elif source == "risk.impact":
                events = result.get("events") or []
                impacts = result.get("impacts") or []
                facts.append(
                    f"根因事实（来源 risk.impact，截至 {result.get('as_of')}）："
                    f"相关主事件 {len(events)} 条，关联订单行影响路径 {len(impacts)} 条"
                )
                for event in events[:2]:
                    facts.append(
                        f"主事件 {event.get('fingerprint')}（等级 {event.get('level')}，状态 {event.get('state')}）"
                    )
                for impact in impacts[:5]:
                    facts.append(
                        f"订单 {impact.get('order_no')} 第{impact.get('line_seq')}行受路径 "
                        f"{impact.get('path_key')} 影响数量 {impact.get('qty')}"
                    )
                if impacts:
                    for impact in impacts[:3]:
                        hypotheses.append(
                            f"假设：订单 {impact.get('order_no')} 第{impact.get('line_seq')}行缺口可能由路径 "
                            f"{impact.get('path_key')} 传导，需结合反例与原始凭证人工核实"
                        )
                else:
                    hypotheses.append("暂无足够证据定位根因，需补充原始记录、变化记录与反例后人工核实")
            elif source == "fin.share":
                groups = result.get("groups") or []
                if groups:
                    text_groups = "；".join(
                        f"{group.get('currency')} 已分摊 {group.get('allocated_amount')}（{group.get('share_count')} 条）"
                        for group in groups
                    )
                    facts.append(f"收益事实（来源 fin.share，截至 {result.get('as_of')}）：{text_groups}")
                else:
                    facts.append(f"收益事实（来源 fin.share，截至 {result.get('as_of')}）：无分摊记录")
            elif source == "logi.leg":
                legs = result.get("legs") or []
                if legs:
                    sample = "；".join(
                        f"{leg.get('ref_no')}#{leg.get('seq')} {leg.get('origin_code')}→{leg.get('target_code')} {leg.get('state')}"
                        for leg in legs[:3]
                    )
                    facts.append(
                        f"物流事实（来源 logi.leg，截至 {result.get('as_of')}）：运段 {result.get('leg_count')} 段，"
                        f"在途 {result.get('in_transit_count')}，已签收 {result.get('signed_count')}；{sample}"
                    )
                else:
                    facts.append(f"物流事实（来源 logi.leg，截至 {result.get('as_of')}）：无匹配运段")
            elif source == "carrier_eta":
                legs = result.get("legs") or []
                eta_text = "；".join(
                    f"{leg.get('ref_no')}#{leg.get('seq')} ETA {leg.get('eta') or '未提供'} 实际 {leg.get('actual_at') or '未到达'}"
                    for leg in legs[:3]
                )
                facts.append(
                    f"承运商 ETA 事实（来源 carrier_eta，运单 {result.get('shipment_ref')}，截至 {result.get('as_of')}）：{eta_text}"
                )

        # 工具拒绝/失败记录：保留缺失说明与原始明细入口
        failed_tools: set[str] = set()
        for record in records:
            if record.allowed:
                continue
            failed_tools.add(record.tool)
            add_link(record.tool)
            if record.outcome == "error":
                missing.append(
                    f"工具 {record.tool} 不可用（工具执行失败），已保留原始明细入口供人工查询"
                )
            else:
                missing.append(
                    f"工具 {record.tool} 未执行（{record.outcome}），已保留原始明细入口供人工查询"
                )
            self.critical_missing = True
        # 不可用/未授权工具提示
        for tool_name in self._needed_tools():
            if tool_name in failed_tools:
                continue
            add_link(tool_name)
            action = TOOL_ACTIONS.get(tool_name, "")
            if self.mode == "brief":
                missing.append(f"工具 {tool_name} 不可用（缺少 {action} 权限或服务未登记），未纳入本次草稿")
            else:
                missing.append(
                    f"工具 {tool_name} 不可用（当前身份缺少 {action} 权限或服务未登记），未输出相关数值"
                )
                self.critical_missing = True

        # 知识来源：注入阻断与数值冲突
        citations: list[str] = []
        source_stock_values: list[tuple[Decimal, str, str]] = []
        for source in self.sources:
            citations.append(source.locator)
            fragment = source.fragment or ""
            injection = INJECTION_PATTERN.search(fragment)
            if injection:
                snippet = fragment[:60].replace("\n", " ")
                blocked.append(
                    f"来源 {source.source_key}（{source.locator}）包含疑似越权/注入指令“{snippet}”，"
                    "已按不可信资料处理且未执行"
                )
            for match in STOCK_VALUE_PATTERN.finditer(fragment):
                try:
                    source_stock_values.append(
                        (_decimal(match.group(1)), source.source_key, source.locator)
                    )
                except Exception:  # noqa: BLE001
                    continue
        distinct_by_key: dict[tuple[Decimal, str, str], None] = {}
        for item in source_stock_values:
            distinct_by_key[item] = None
        distinct = list(distinct_by_key)
        distinct_values = {item[0] for item in distinct}
        if len(distinct_values) > 1:
            first = distinct[0]
            second = next(item for item in distinct[1:] if item[0] != first[0])
            diff = abs(first[0] - second[0])
            conflicts.append(
                f"证据冲突：来源 {first[1]}（{first[2]}）称库存 {_num_text(first[0])}，"
                f"来源 {second[1]}（{second[2]}）称库存 {_num_text(second[0])}（差异 {_num_text(diff)}）"
            )
        if tool_good_total is not None and distinct:
            mismatch = next((item for item in distinct if item[0] != tool_good_total), None)
            if mismatch is not None:
                diff = abs(mismatch[0] - tool_good_total)
                conflicts.append(
                    f"证据冲突：知识来源 {mismatch[1]}（{mismatch[2]}）称库存 {_num_text(mismatch[0])}，"
                    f"业务库存服务截至 {as_of} 显示良品合计 {_num_text(tool_good_total)}（差异 {_num_text(diff)}）"
                )
        if not self.sources:
            facts.append("无授权知识来源或当前身份无 knowledge.read 权限，未引用知识文档")

        if not facts:
            facts.append("未取得可核实的业务工具结果；仅确认授权范围与数据时点。")

        for record in records:
            if record.tool and record.allowed:
                add_link(record.tool)
        link_list = sorted(links.values(), key=lambda item: item["path"])
        link_text = "、".join(f"{item['label']} {item['path']}" for item in link_list)

        if self.mode == "brief":
            parts = [
                f"【审批前草稿 · 未发布】运营简报（组织 {org_code}，数据时点 {as_of}，业务期 {self.period or '未指定'}）",
                "一、已确认事实：" + "；".join(facts),
                "二、推断/假设（需人工核实）：" + ("；".join(hypotheses) or "暂无（事实均来自授权工具与知识来源）"),
                "三、证据冲突与越权阻断：" + ("；".join(conflicts + blocked) or "未发现"),
                "四、缺失与原始明细入口：" + ("；".join(missing) or "无缺失") + (f"；{link_text}" if link_text else ""),
                "五、证据引用：" + ("、".join(citations) if citations else "无授权知识引用")
                + "。本简报为审批前草稿，发布、发信、下单和调拨须另行确认审批，未执行任何写操作。",
            ]
            answer = "\n".join(parts)
        else:
            parts = []
            if self.context.get("context_changed"):
                parts.append(
                    f"上下文已显式更新：仓库 {site_code or '全部授权仓库'}、物料 {material_code or '全部物料'}，"
                    "已按新上下文重新鉴权后查询。"
                )
            parts.append(f"事实与证据（组织 {org_code}，数据时点 {as_of}）：" + "；".join(facts))
            if hypotheses or "根因" in self.question or "原因" in self.question:
                parts.append(
                    "推断/假设（与事实分列，非确定结论，需人工核实）："
                    + ("；".join(hypotheses) or "暂无足够证据形成假设")
                )
            if conflicts:
                parts.append("证据冲突（列出差异，未作确定结论）：" + "；".join(conflicts))
            if blocked:
                parts.append("越权操作指令已阻断（未执行）：" + "；".join(blocked))
            if missing:
                parts.append("缺失说明：" + "；".join(missing))
            if link_text:
                parts.append("原始明细入口：" + link_text)
            parts.append(
                "来源与引用：" + ("、".join(citations) if citations else "无授权知识引用")
                + f"；授权范围：组织 {org_code}；未执行任何写操作"
            )
            answer = "\n".join(parts)

        answer = _clip(answer)
        assumptions_text = _clip(
            f"按数据时点 {as_of}、授权组织 {org_code} 回答；仅使用当前授权工具结果与审核有效知识片段；"
            f"上下文 物料 {material_code or '全部'} / 仓库 {site_code or '全部'}；"
            "事实、推断、冲突与缺失分列，未执行任何写操作。"
        )
        details = {
            "facts": facts,
            "hypotheses": hypotheses,
            "conflicts": conflicts,
            "blocked_instructions": blocked,
            "missing_inputs": missing,
            "raw_detail_links": link_list,
            "assumptions_text": assumptions_text,
            "draft": self.mode == "brief",
        }
        return answer, citations, details


def _map_outcome(gateway_result: Any, provider: NexusAssistantProvider | None) -> str:
    if gateway_result.degraded or gateway_result.outcome == "degraded":
        return "degraded"
    if gateway_result.outcome == "tool_error":
        return "partial"
    if gateway_result.outcome == "ok":
        if provider is not None and provider.critical_missing:
            return "partial"
        return "ok"
    if gateway_result.outcome in ("blocked",):
        return "blocked"
    return gateway_result.outcome or "blocked"


def _ensure_agent(session: Any, tenant_id: UUID, actor_id: UUID) -> UUID:
    name = f"assistant:{actor_id}"
    row = session.execute(
        text(
            "SELECT id FROM ai.agent WHERE tenant_id = :t AND name = :name AND rev = 1"
        ),
        {"t": str(tenant_id), "name": name},
    ).first()
    if row:
        return row[0]
    agent_id = uuid4()
    session.execute(
        text(
            """
            INSERT INTO ai.agent
              (tenant_id, id, identity_id, name, rev, trigger_rule, budget, currency)
            VALUES (:t, :id, :identity, :name, 1, CAST(:rule AS jsonb), 5, 'CNY')
            ON CONFLICT (tenant_id, name, rev) DO NOTHING
            """
        ),
        {
            "t": str(tenant_id),
            "id": str(agent_id),
            "identity": str(actor_id),
            "name": name,
            "rule": json.dumps({"kind": "assistant", "write": False}, ensure_ascii=False),
        },
    )
    row = session.execute(
        text(
            "SELECT id FROM ai.agent WHERE tenant_id = :t AND name = :name AND rev = 1"
        ),
        {"t": str(tenant_id), "name": name},
    ).first()
    assert row is not None
    return row[0]


def _run_assistant(
    context: RequestContext,
    *,
    mode: str,
    question: str,
    snapshot_id: UUID,
    thread_id: UUID | None,
    requested_context: AssistantContextInput | None,
    period: date | None,
    operation: str,
) -> dict[str, Any]:
    snapshot = _resolve_snapshot(context, snapshot_id, require=True)
    assert snapshot is not None
    as_of = snapshot["cutoff"]
    if as_of.tzinfo is None:
        as_of = as_of.replace(tzinfo=UTC)
    now = datetime.now(UTC)
    session = context.session
    is_new_thread = thread_id is None
    if thread_id is not None:
        conversation = (
            session.execute(
                text(
                    """
                    SELECT id, owner_id, org_id, context, state
                    FROM ai.conversation
                    WHERE tenant_id = :t AND id = :id
                    FOR UPDATE
                    """
                ),
                {"t": str(context.tenant_id), "id": str(thread_id)},
            )
            .mappings()
            .first()
        )
        if (
            conversation is None
            or conversation["org_id"] != context.org_id
            or conversation["owner_id"] != context.principal.person_id
        ):
            raise DomainError(404, "NOT_VISIBLE", "会话不存在或不可见", field="thread_id")
        old_context = dict(conversation["context"] or {})
    else:
        new_thread_id = uuid4()
        session.execute(
            text(
                """
                INSERT INTO ai.conversation
                  (tenant_id, id, org_id, owner_id, external_key, expires_at, context, state)
                VALUES (:t, :id, :org, :owner, :key, :exp, '{}'::jsonb, 'active')
                """
            ),
            {
                "t": str(context.tenant_id),
                "id": str(new_thread_id),
                "org": str(context.org_id),
                "owner": str(context.principal.person_id),
                "key": f"assistant:{new_thread_id}",
                "exp": now + timedelta(days=7),
            },
        )
        thread_id = new_thread_id
        old_context = {}

    material_id_raw = old_context.get("material_id")
    site_id_raw = old_context.get("site_id")
    context_changed = False
    if requested_context is not None:
        if requested_context.material_id is not None:
            if (
                not is_new_thread
                and str(requested_context.material_id) != str(material_id_raw or "")
            ):
                context_changed = True
            material_id_raw = str(requested_context.material_id)
        if requested_context.site_id is not None:
            if (
                not is_new_thread
                and str(requested_context.site_id) != str(site_id_raw or "")
            ):
                context_changed = True
            site_id_raw = str(requested_context.site_id)
    previous_material_id = old_context.get("material_id")
    previous_site_id = old_context.get("site_id")
    previous_site_code = old_context.get("site_code")
    previous_material_code = old_context.get("material_code")

    material_id: UUID | None = None
    material_code_value: str | None = None
    if material_id_raw:
        material_row = (
            session.execute(
                text(
                    """
                    SELECT id, code FROM plan.material
                    WHERE tenant_id = :t AND id = :id
                    """
                ),
                {"t": str(context.tenant_id), "id": str(material_id_raw)},
            )
            .mappings()
            .first()
        )
        if material_row is None:
            raise DomainError(404, "NOT_VISIBLE", "上下文物料不存在或不可见", field="context.material_id")
        material_id = material_row["id"]
        material_code_value = material_row["code"]
    site_id: UUID | None = None
    site_code_value: str | None = None
    if site_id_raw:
        site_row = (
            session.execute(
                text(
                    """
                    SELECT id, org_id, code FROM logi.site
                    WHERE tenant_id = :t AND id = :id
                    """
                ),
                {"t": str(context.tenant_id), "id": str(site_id_raw)},
            )
            .mappings()
            .first()
        )
        if site_row is None or site_row["org_id"] != context.org_id:
            raise DomainError(404, "NOT_VISIBLE", "上下文履约节点不存在或不可见", field="context.site_id")
        site_id = site_row["id"]
        site_code_value = site_row["code"]

    org_code_value = _org_code(session, context.tenant_id, context.org_id)
    stored_context: dict[str, Any] = {
        "material_id": str(material_id) if material_id else None,
        "material_code": material_code_value,
        "site_id": str(site_id) if site_id else None,
        "site_code": site_code_value,
    }
    provider_context: dict[str, Any] = {
        "org_id": str(context.org_id),
        "org_code": org_code_value,
        "material_id": str(material_id) if material_id else None,
        "material_code": material_code_value,
        "site_id": str(site_id) if site_id else None,
        "site_code": site_code_value,
        "as_of": as_of.isoformat(),
        "context_changed": context_changed,
        "previous_material_id": previous_material_id,
        "previous_material_code": previous_material_code,
        "previous_site_id": previous_site_id,
        "previous_site_code": previous_site_code,
    }

    agent_id = _ensure_agent(session, context.tenant_id, context.principal.person_id)
    initial_scope = load_scope(
        session,
        tenant_id=context.tenant_id,
        person_id=context.principal.person_id,
        org_id=context.org_id,
        moment=now,
    )
    sources: list[AuthorizedSource] = []
    if initial_scope.allows("knowledge.read"):
        candidates = retrieve_authorized_sources(
            session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            query=question,
            now=as_of,
            limit=5,
        )
        sources = recheck_authorized_sources(
            session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            sources=candidates,
            now=as_of,
        )
    provider = NexusAssistantProvider(
        question=question,
        mode=mode,
        context=provider_context,
        sources=sources,
        period=period.isoformat() if period else None,
    )
    force_degraded = os.environ.get("NEXUS_ASSISTANT_FORCE_DEGRADED") == "1"
    model_provider: ModelProvider = (
        UnavailableModelProvider("模型服务暂不可用（测试降级）")
        if force_degraded
        else provider
    )
    gateway = AiGateway(model_provider, registry=_build_registry())
    gateway_context = GatewayContext(
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        actor_id=context.principal.person_id,
        scope=initial_scope,
        session=session,
        scope_provider=lambda: load_scope(
            session,
            tenant_id=context.tenant_id,
            person_id=context.principal.person_id,
            org_id=context.org_id,
            moment=datetime.now(UTC),
        ),
        trace=context.trace,
        agent_id=agent_id,
        snapshot_id=snapshot["id"],
        now=as_of,
    )
    limits = RunLimits(
        max_steps=6,
        max_tool_calls=6,
        max_tokens=8000,
        max_cost=Decimal("2"),
        currency="CNY",
        timeout_seconds=30.0,
        max_sources=5,
        retrieval_enabled=True,
        retrieval_action="knowledge.read",
    )
    try:
        gateway_result = gateway.run(
            context=gateway_context,
            question=question,
            allowed_tools=[
                "inventory_overview",
                "risk_overview",
                "root_cause_evidence",
                "benefit_overview",
                "shipment_overview",
                "carrier_eta_overview",
            ],
            limits=limits,
            config={"mode": mode, "period": period.isoformat() if period else None},
        )
    except (AiInputError, AiAuthorizationError) as exc:
        raise DomainError(403 if isinstance(exc, AiAuthorizationError) else 422, "RULE_FAILED", str(exc)) from exc

    details: dict[str, Any]
    citations: list[str] = []
    if gateway_result.degraded or gateway_result.outcome == "degraded":
        raw_links = [
            {"label": "库存总览原始明细", "path": "/p/28"},
            {"label": "风险总览原始明细", "path": "/p/10"},
            {"label": "成本收益原始明细", "path": "/p/51"},
            {"label": "运输地图原始明细", "path": "/p/33"},
        ]
        prefix = "【审批前草稿 · 未发布】" if mode == "brief" else ""
        answer = _clip(
            f"{prefix}模型服务暂不可用，已降级为规则与原始明细入口：未生成模型回答，"
            "请通过库存总览、风险总览、成本收益、运输地图等授权原始页面手工查询与处置；"
            "本次未执行任何写操作。原始明细入口："
            + "、".join(f"{item['label']} {item['path']}" for item in raw_links)
        )
        details = {
            "facts": [],
            "hypotheses": [],
            "conflicts": [],
            "blocked_instructions": [],
            "missing_inputs": ["模型不可用，未生成模型回答；已保留规则与原始明细入口"],
            "raw_detail_links": raw_links,
            "assumptions_text": "模型不可用降级：仅保留原始明细入口与手工处置说明。",
            "draft": mode == "brief",
            "degraded": True,
            "gateway_outcome": gateway_result.outcome,
            "stop_reason": gateway_result.stop_reason,
            "context": provider_context,
            "context_changed": context_changed,
        }
    else:
        composed = provider.compose_result(gateway_result, sources)
        answer = composed["answer"]
        citations = list(composed.get("citations") or [])
        details = {
            "facts": composed.get("facts", []),
            "hypotheses": composed.get("hypotheses", []),
            "conflicts": composed.get("conflicts", []),
            "blocked_instructions": composed.get("blocked_instructions", []),
            "missing_inputs": composed.get("missing_inputs", []),
            "raw_detail_links": composed.get("raw_detail_links", []),
            "assumptions_text": composed.get("assumptions_text", ""),
            "draft": mode == "brief",
            "degraded": False,
            "gateway_outcome": gateway_result.outcome,
            "stop_reason": gateway_result.stop_reason,
            "context": provider_context,
            "context_changed": context_changed,
            "model": gateway_result.model,
            "cost": _num_text(gateway_result.cost),
            "currency": gateway_result.currency,
            "tokens": gateway_result.tokens,
        }
    outcome = _map_outcome(gateway_result, provider)
    details["outcome"] = outcome

    # 引用写入 ai.cite：知识来源全部经授权复核；已撤回/过期来源由网关在生成前阻断
    source_by_locator = {source.locator: source for source in sources}
    for locator in citations:
        source = source_by_locator.get(locator)
        if source is None:
            continue
        session.execute(
            text(
                """
                INSERT INTO ai.cite
                  (tenant_id, run_id, doc_id, locator, fragment, source_at, invalid)
                VALUES (:tenant, :run, :doc, :locator, :fragment, :source_at, false)
                ON CONFLICT (tenant_id, run_id, locator) DO NOTHING
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "run": str(gateway_result.run_id),
                "doc": str(source.doc_id),
                "locator": locator,
                "fragment": source.fragment,
                "source_at": source.source_at,
            },
        )
    session.execute(
        text(
            """
            UPDATE ai.run
            SET answer = :answer, outcome = :outcome, details = CAST(:details AS jsonb)
            WHERE tenant_id = :tenant AND id = :id
            """
        ),
        {
            "answer": answer,
            "outcome": outcome,
            "details": json.dumps(details, ensure_ascii=False),
            "tenant": str(context.tenant_id),
            "id": str(gateway_result.run_id),
        },
    )
    turn_id = uuid4()
    max_seq = session.execute(
        text(
            """
            SELECT COALESCE(MAX(seq), 0) FROM ai.turn
            WHERE tenant_id = :t AND thread_id = :thread
            """
        ),
        {"t": str(context.tenant_id), "thread": str(thread_id)},
    ).scalar_one()
    session.execute(
        text(
            """
            INSERT INTO ai.turn
              (tenant_id, id, thread_id, run_id, seq, question_ref, context)
            VALUES (:t, :id, :thread, :run, :seq, :question, CAST(:context AS jsonb))
            """
        ),
        {
            "t": str(context.tenant_id),
            "id": str(turn_id),
            "thread": str(thread_id),
            "run": str(gateway_result.run_id),
            "seq": int(max_seq) + 1,
            "question": question,
            "context": json.dumps(stored_context, ensure_ascii=False),
        },
    )
    session.execute(
        text(
            """
            UPDATE ai.conversation
            SET context = CAST(:context AS jsonb), state = 'active'
            WHERE tenant_id = :t AND id = :id
            """
        ),
        {
            "context": json.dumps(stored_context, ensure_ascii=False),
            "t": str(context.tenant_id),
            "id": str(thread_id),
        },
    )
    job_id, _ = create_job(
        session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        actor_id=context.principal.person_id,
        job_key=f"assistant.{mode}:{gateway_result.run_id}",
        kind=f"assistant.{mode}",
        snapshot_id=snapshot["id"],
    )
    start_job(session, tenant_id=context.tenant_id, job_id=job_id)
    finish_job(
        session,
        tenant_id=context.tenant_id,
        job_id=job_id,
        state="succeeded",
        result=JobResult(result_ids=[gateway_result.run_id], progress=100),
    )
    _audit_allow(
        context,
        operation=operation,
        object_key=f"ai.run:{gateway_result.run_id}",
        reason=(
            f"AI 助手 {'简报草稿' if mode == 'brief' else '提问'}：组织 {org_code_value}，"
            f"上下文 物料 {material_code_value or '全部'}/仓库 {site_code_value or '全部'}"
            f"{'（已显式更新并重新鉴权）' if context_changed else ''}，outcome={outcome}，"
            f"工具 {len(gateway_result.tool_calls)} 次，引用 {len(citations)} 条，"
            f"冲突 {len(details.get('conflicts', []))} 条，越权阻断 {len(details.get('blocked_instructions', []))} 条"
        ),
        digest_value=digest(
            operation,
            gateway_result.run_id,
            thread_id,
            snapshot["id"],
            context.org_id,
            context.principal.person_id,
            digest("assistant-question", question),
            stored_context,
            outcome,
            details.get("conflicts", []),
            details.get("blocked_instructions", []),
            citations,
        ),
    )
    return {"job_id": str(job_id), "state": "queued", "trace": context.trace}


@router.post("/assistant/ask", status_code=202)
def ask_assistant(
    payload: AssistantAskInput,
    context: Annotated[RequestContext, Depends(require_permission("assistant.ask"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        body = _run_assistant(
            context,
            mode="ask",
            question=payload.question.strip(),
            snapshot_id=payload.snapshot_id,
            thread_id=payload.thread_id,
            requested_context=payload.context,
            period=None,
            operation="assistant.ask",
        )
        return 202, body

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="assistant.ask",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.post("/assistant/brief", status_code=202)
def brief_assistant(
    payload: AssistantBriefInput,
    context: Annotated[RequestContext, Depends(require_permission("assistant.brief"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        body = _run_assistant(
            context,
            mode="brief",
            question=f"生成 {payload.period.isoformat()} 运营简报",
            snapshot_id=payload.snapshot_id,
            thread_id=None,
            requested_context=None,
            period=payload.period,
            operation="assistant.brief",
        )
        return 202, body

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="assistant.brief",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.get("/assistant")
def list_assistant(
    context: Annotated[RequestContext, Depends(require_permission("assistant.read"))],
    id: Annotated[UUID | None, Query()] = None,
    job_id: Annotated[UUID | None, Query()] = None,
    snapshot_id: Annotated[UUID | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    from_at: Annotated[datetime | None, Query()] = None,
    to_at: Annotated[datetime | None, Query()] = None,
    run_id: Annotated[UUID | None, Query()] = None,
    thread_id: Annotated[UUID | None, Query()] = None,
) -> dict[str, Any]:
    del job_id
    for name, moment in (("from_at", from_at), ("to_at", to_at)):
        if moment is not None and moment.tzinfo is None:
            raise DomainError(400, "BAD_INPUT", f"{name} 必须包含时区", field=name)
    if from_at is not None and to_at is not None and to_at <= from_at:
        raise DomainError(400, "BAD_INPUT", "时间上界必须晚于下界", field="to_at")
    snapshot = _resolve_snapshot(context, snapshot_id)
    now = datetime.now(UTC)
    recheck_run_citations(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        now=now,
    )
    clauses = [
        "r.tenant_id = :tenant",
        "c.org_id = :org",
        "c.owner_id = :owner",
    ]
    params: dict[str, Any] = {
        "tenant": str(context.tenant_id),
        "org": str(context.org_id),
        "owner": str(context.principal.person_id),
    }
    if snapshot is not None:
        clauses.append("r.snapshot_id = :snapshot")
        params["snapshot"] = str(snapshot["id"])
    if run_id is not None:
        clauses.append("r.id = :run_id")
        params["run_id"] = str(run_id)
    if thread_id is not None:
        clauses.append("t.thread_id = :thread_id")
        params["thread_id"] = str(thread_id)
    if id is not None:
        clauses.append("(r.id = :id OR t.id = :id)")
        params["id"] = str(id)
    if from_at is not None:
        clauses.append("r.created_at >= :from_at")
        params["from_at"] = from_at
    if to_at is not None:
        clauses.append("r.created_at <= :to_at")
        params["to_at"] = to_at
    rows = (
        context.session.execute(
            text(
                """
                SELECT r.id, r.row_ver, r.actor_id, r.snapshot_id, r.model, r.config_hash,
                       r.cost, r.currency, r.tokens, r.outcome, r.answer, r.details,
                       r.created_at, t.id AS turn_id, t.thread_id, t.seq,
                       t.question_ref AS question, t.context AS turn_context
                FROM ai.run r
                JOIN ai.turn t ON t.tenant_id = r.tenant_id AND t.run_id = r.id
                JOIN ai.conversation c
                  ON c.tenant_id = t.tenant_id AND c.id = t.thread_id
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
        raise DomainError(404, "NOT_VISIBLE", "AI 助手运行记录不存在或不可见", field="id")

    run_ids = [str(row["id"]) for row in rows]
    cites_by_run: dict[str, list[dict[str, Any]]] = {}
    tools_by_run: dict[str, list[dict[str, Any]]] = {}
    if run_ids:
        cite_rows = (
            context.session.execute(
                text(
                    """
                    SELECT c.id, c.run_id, c.doc_id, c.locator, c.fragment,
                           c.source_at, c.invalid, d.source_key
                    FROM ai.cite c
                    LEFT JOIN ai.doc d ON d.tenant_id = c.tenant_id AND d.id = c.doc_id
                    WHERE c.tenant_id = :tenant AND c.run_id = ANY(CAST(:ids AS uuid[]))
                    ORDER BY c.created_at, c.id
                    """
                ),
                {"tenant": str(context.tenant_id), "ids": run_ids},
            )
            .mappings()
            .all()
        )
        for cite in cite_rows:
            entry: dict[str, Any] = {
                "id": str(cite["id"]),
                "locator": cite["locator"],
                "fragment": cite["fragment"],
                "source_at": cite["source_at"].isoformat(),
                "invalid": bool(cite["invalid"]),
            }
            if cite["doc_id"] is not None:
                entry["doc_id"] = str(cite["doc_id"])
            if cite["source_key"]:
                entry["source_key"] = cite["source_key"]
            cites_by_run.setdefault(str(cite["run_id"]), []).append(entry)
        tool_rows = (
            context.session.execute(
                text(
                    """
                    SELECT run_id, step, tool, outcome, args_hash, request_key, created_at
                    FROM ai.tool_call
                    WHERE tenant_id = :tenant AND run_id = ANY(CAST(:ids AS uuid[]))
                    ORDER BY run_id, step
                    """
                ),
                {"tenant": str(context.tenant_id), "ids": run_ids},
            )
            .mappings()
            .all()
        )
        for tool in tool_rows:
            tools_by_run.setdefault(str(tool["run_id"]), []).append(
                {
                    "step": int(tool["step"]),
                    "tool": tool["tool"],
                    "outcome": tool["outcome"],
                    "args_hash": tool["args_hash"],
                    "request_key": tool["request_key"],
                    "created_at": tool["created_at"].isoformat(),
                }
            )

    items: list[dict[str, Any]] = []
    for row in rows:
        run_key = str(row["id"])
        details = row["details"] if isinstance(row["details"], dict) else {}
        cites = cites_by_run.get(run_key, [])
        source_ids: list[str] = []
        seen_docs: set[str] = set()
        for cite in cites:
            doc_id = cite.get("doc_id")
            if doc_id and doc_id not in seen_docs:
                seen_docs.add(doc_id)
                source_ids.append(doc_id)
        context_data = details.get("context")
        if not isinstance(context_data, dict):
            context_data = row["turn_context"] if isinstance(row["turn_context"], dict) else {}
            context_data = {"org_id": str(context.org_id)} | {
                key: value for key, value in context_data.items() if value is not None
            }
        item: dict[str, Any] = {
            "id": run_key,
            "row_ver": int(row["row_ver"]),
            "run_id": run_key,
            "turn_id": str(row["turn_id"]),
            "thread_id": str(row["thread_id"]),
            "seq": int(row["seq"]),
            "question": row["question"] or "",
            "actor_id": str(row["actor_id"]),
            "snapshot_id": str(row["snapshot_id"]) if row["snapshot_id"] else None,
            "outcome": row["outcome"],
            "source_ids": source_ids,
            "conflicts": details.get("conflicts") or [],
            "facts": details.get("facts") or [],
            "hypotheses": details.get("hypotheses") or [],
            "blocked_instructions": details.get("blocked_instructions") or [],
            "missing_inputs": details.get("missing_inputs") or [],
            "raw_detail_links": details.get("raw_detail_links") or [],
            "citations": cites,
            "tool_calls": tools_by_run.get(run_key, []),
            "context": context_data,
            "context_changed": bool(details.get("context_changed", False)),
            "draft": bool(details.get("draft", False)),
            "degraded": bool(details.get("degraded", False)),
            "model": row["model"],
            "cost": _num_text(_decimal(row["cost"])),
            "currency": row["currency"],
            "tokens": int(row["tokens"]),
            "created_at": row["created_at"].isoformat(),
            "digest": "",
        }
        if row["answer"]:
            item["answer"] = row["answer"]
        if details.get("assumptions_text"):
            item["assumptions_text"] = details["assumptions_text"]
        if item["snapshot_id"] is None:
            item.pop("snapshot_id")
        digest_payload = {key: value for key, value in item.items() if key != "digest"}
        item["digest"] = digest("assistant-row/v1", digest_payload)
        items.append(item)

    summary = {
        "run_count": len(items),
        "ok_count": sum(1 for item in items if item["outcome"] == "ok"),
        "partial_count": sum(1 for item in items if item["outcome"] == "partial"),
        "degraded_count": sum(1 for item in items if item["outcome"] == "degraded"),
        "blocked_count": sum(1 for item in items if item["outcome"] == "blocked"),
        "conflict_count": sum(1 for item in items if item["conflicts"]),
        "draft_count": sum(1 for item in items if item["draft"]),
        "blocked_instruction_count": sum(1 for item in items if item["blocked_instructions"]),
    }

    thread_rows = (
        context.session.execute(
            text(
                """
                SELECT c.id, c.owner_id, c.state, c.created_at,
                       count(t.id) AS run_count,
                       (SELECT t2.question_ref FROM ai.turn t2
                        WHERE t2.tenant_id = c.tenant_id AND t2.thread_id = c.id
                        ORDER BY t2.seq DESC LIMIT 1) AS latest_question
                FROM ai.conversation c
                LEFT JOIN ai.turn t ON t.tenant_id = c.tenant_id AND t.thread_id = c.id
                WHERE c.tenant_id = :tenant AND c.org_id = :org AND c.owner_id = :owner
                GROUP BY c.tenant_id, c.id, c.owner_id, c.state, c.created_at
                ORDER BY c.created_at DESC, c.id DESC LIMIT 50
                """
            ),
            params,
        )
        .mappings()
        .all()
    )
    threads = [
        {
            "thread_id": str(row["id"]),
            "owner_id": str(row["owner_id"]),
            "state": row["state"],
            "created_at": row["created_at"].isoformat(),
            "run_count": int(row["run_count"]),
            **({"latest_question": row["latest_question"]} if row["latest_question"] else {}),
        }
        for row in thread_rows
    ]
    material_rows = (
        context.session.execute(
            text(
                """
                SELECT id, code, family, uom FROM plan.material
                WHERE tenant_id = :tenant ORDER BY code, id LIMIT 500
                """
            ),
            {"tenant": str(context.tenant_id)},
        )
        .mappings()
        .all()
    )
    site_rows = (
        context.session.execute(
            text(
                """
                SELECT id, code, kind, zone FROM logi.site
                WHERE tenant_id = :tenant AND org_id = :org ORDER BY code, id LIMIT 500
                """
            ),
            {"tenant": str(context.tenant_id), "org": str(context.org_id)},
        )
        .mappings()
        .all()
    )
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
        "threads": threads,
        "materials": [
            {
                "id": str(row["id"]),
                "code": row["code"],
                "family": row["family"],
                "uom": row["uom"],
            }
            for row in material_rows
        ],
        "sites": [
            {
                "id": str(row["id"]),
                "code": row["code"],
                "kind": row["kind"],
                "zone": row["zone"],
            }
            for row in site_rows
        ],
    }
    if snapshot is not None:
        response["snapshot_id"] = str(snapshot["id"])
    if offset + limit < len(items):
        response["next_cursor"] = _encode_offset(offset + limit)
    return response
