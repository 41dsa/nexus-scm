"""版本化计算输入、计量换算、锁定汇率与工厂日历。

一次计算从已封存快照开始，冻结：
- 租户/组织/快照/截止时刻/计划窗口；
- 规则、模型、求解器修订号与参数摘要、随机种子；
- 截止时刻有效的物料单位换算；
- 快照内锁定的汇率表；
- 组织内履约节点的工厂日历与节假日。

相同输入得到相同 input_version；任何影响结果的依据变化都会改变版本。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.calc_errors import (
    CalcInputError,
    MissingFxRate,
    MissingUnitConversion,
    SnapshotNotSealed,
)
from app.core.calendar import FactoryCalendar, parse_calendar_spec
from app.core.canonical import digest, normalize

CALC_INPUT_VERSION = "calc-input/v1"


def round_money(value: Decimal | int | str, digits: int = 2) -> Decimal:
    number = value if isinstance(value, Decimal) else Decimal(str(value))
    if not number.is_finite():
        raise CalcInputError("金额必须为有限数值")
    quantum = Decimal(1).scaleb(-digits)
    return number.quantize(quantum, rounding=ROUND_HALF_UP)


def _decimal(value: Any, field_name: str, *, allow_negative: bool = True) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise CalcInputError(f"字段 {field_name} 不是有效数值", field=field_name)
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise CalcInputError(f"字段 {field_name} 不是有效数值", field=field_name) from exc
    if not number.is_finite():
        raise CalcInputError(f"字段 {field_name} 不是有效数值", field=field_name)
    if not allow_negative and number < 0:
        raise CalcInputError(f"字段 {field_name} 不能为负数", field=field_name)
    return number


def _utc(moment: datetime, field_name: str) -> datetime:
    if moment.tzinfo is None:
        raise CalcInputError(f"字段 {field_name} 必须包含时区", field=field_name)
    return moment.astimezone(UTC)


def _dec_text(value: Decimal) -> str:
    normalized = normalize(value)
    if not isinstance(normalized, str):
        raise CalcInputError("数值规范文本生成失败")
    return normalized


@dataclass(frozen=True)
class CalcInput:
    tenant_id: UUID
    org_id: UUID
    snapshot_id: UUID
    cutoff: datetime
    window_start: datetime | None
    window_end: datetime | None
    rule_version: str
    model_version: str
    solver_version: str
    params: dict[str, Any]
    params_digest: str
    seed: int
    calendars: tuple[dict[str, Any], ...]
    units: tuple[dict[str, Any], ...]
    fx: tuple[dict[str, Any], ...]
    input_version: str

    def payload(self) -> dict[str, Any]:
        return {
            "version": CALC_INPUT_VERSION,
            "tenant_id": str(self.tenant_id),
            "org_id": str(self.org_id),
            "snapshot_id": str(self.snapshot_id),
            "cutoff": self.cutoff.isoformat().replace("+00:00", "Z"),
            "window_start": (
                self.window_start.isoformat().replace("+00:00", "Z")
                if self.window_start is not None
                else None
            ),
            "window_end": (
                self.window_end.isoformat().replace("+00:00", "Z")
                if self.window_end is not None
                else None
            ),
            "rule_version": self.rule_version,
            "model_version": self.model_version,
            "solver_version": self.solver_version,
            "params": self.params,
            "params_digest": self.params_digest,
            "seed": self.seed,
            "calendars": list(self.calendars),
            "units": list(self.units),
            "fx": list(self.fx),
        }

    def to_dict(self) -> dict[str, Any]:
        payload = self.payload()
        payload["input_version"] = self.input_version
        return payload

    def unit_converter(self) -> UnitConverter:
        return UnitConverter(self.units)

    def fx_converter(self) -> FxConverter:
        return FxConverter(self.fx)

    def factories(self) -> dict[str, FactoryCalendar]:
        result: dict[str, FactoryCalendar] = {}
        for entry in self.calendars:
            site_id = entry.get("site_id")
            if not isinstance(site_id, str):
                raise CalcInputError("日历依据缺少 site_id")
            result[site_id] = FactoryCalendar.from_basis(entry)
        return result


def _load_unit_basis(session: Session, *, tenant_id: UUID, cutoff: datetime) -> tuple[dict[str, Any], ...]:
    rows = session.execute(
        text(
            """
            SELECT m.id, m.uom AS base_uom, c.uom AS conv_uom, c.factor
            FROM plan.material m
            LEFT JOIN plan.conversion c
              ON c.tenant_id = m.tenant_id AND c.material_id = m.id
             AND c.valid_from <= :cutoff
             AND (c.valid_to IS NULL OR c.valid_to > :cutoff)
            WHERE m.tenant_id = :tenant
              AND m.valid_from <= :cutoff
              AND (m.valid_to IS NULL OR m.valid_to > :cutoff)
            ORDER BY m.id, c.uom, c.valid_from
            """
        ),
        {"tenant": str(tenant_id), "cutoff": cutoff},
    ).all()
    grouped: dict[str, dict[str, Any]] = {}
    for material_id, base_uom, conv_uom, factor in rows:
        key = str(material_id)
        entry = grouped.setdefault(key, {"material_id": key, "base_uom": base_uom, "conversions": {}})
        if conv_uom is None:
            continue
        if conv_uom in entry["conversions"]:
            raise CalcInputError(
                f"物料 {key} 的单位 {conv_uom} 存在重叠的生效换算，请先收口有效期"
            )
        entry["conversions"][conv_uom] = _dec_text(_decimal(factor, "factor"))
    result: list[dict[str, Any]] = []
    for key in sorted(grouped):
        entry = grouped[key]
        conversions = [
            {"uom": uom, "factor": entry["conversions"][uom]}
            for uom in sorted(entry["conversions"])
        ]
        result.append(
            {
                "material_id": entry["material_id"],
                "base_uom": entry["base_uom"],
                "conversions": conversions,
            }
        )
    return tuple(result)


def _load_fx_basis(
    session: Session, *, tenant_id: UUID, snapshot_id: UUID
) -> tuple[dict[str, Any], ...]:
    rows = session.execute(
        text(
            """
            SELECT currency, target, rate, rate_day
            FROM fin.fx
            WHERE tenant_id = :tenant AND snapshot_id = :snapshot
            ORDER BY currency, target, rate_day
            """
        ),
        {"tenant": str(tenant_id), "snapshot": str(snapshot_id)},
    ).all()
    result = []
    seen: set[tuple[str, str, date]] = set()
    for currency, target, rate, rate_day in rows:
        marker = (currency, target, rate_day)
        if marker in seen:
            raise CalcInputError(f"汇率快照存在重复行：{currency}->{target} {rate_day}")
        seen.add(marker)
        result.append(
            {
                "currency": currency,
                "target": target,
                "rate": _dec_text(_decimal(rate, "rate")),
                "rate_day": rate_day.isoformat(),
            }
        )
    return tuple(result)


def _holidays_for(
    holidays: Mapping[Any, Iterable[date | datetime | str]] | None,
    *,
    site_id: UUID,
    code: str,
) -> list[str]:
    if holidays is None:
        return []
    if not isinstance(holidays, Mapping):
        raise CalcInputError("节假日配置必须是按节点或节点编码索引的映射")
    values: Iterable[date | datetime | str] = ()
    for key in (str(site_id), site_id, code):
        if key in holidays:
            values = holidays[key]
            break
    # 校验日期格式后输出排序后的 ISO 日期，确保版本摘要稳定。
    normalized: set[str] = set()
    for item in values:
        if isinstance(item, datetime):
            normalized.add(item.date().isoformat())
        elif isinstance(item, date):
            normalized.add(item.isoformat())
        elif isinstance(item, str):
            try:
                normalized.add(date.fromisoformat(item).isoformat())
            except ValueError as exc:
                raise CalcInputError(f"节假日日期格式错误：{item}") from exc
        else:
            raise CalcInputError(f"节假日日期类型不支持：{type(item).__name__}")
    return sorted(normalized)


def _load_calendar_basis(
    session: Session,
    *,
    tenant_id: UUID,
    org_id: UUID,
    site_ids: Sequence[UUID] | None,
    holidays: Mapping[Any, Iterable[date | datetime | str]] | None,
) -> tuple[dict[str, Any], ...]:
    params: dict[str, Any] = {"tenant": str(tenant_id), "org": str(org_id)}
    clause = ""
    if site_ids is not None:
        ids = list(dict.fromkeys(site_ids))
        if not ids:
            raise CalcInputError("site_ids 不能为空列表", field="site_ids")
        placeholders = []
        for index, site_id in enumerate(ids):
            key = f"site_{index}"
            params[key] = str(site_id)
            placeholders.append(f":{key}")
        clause = f" AND id IN ({', '.join(placeholders)})"
    rows = session.execute(
        text(
            "SELECT id, code, zone, calendar FROM logi.site "
            "WHERE tenant_id = :tenant AND org_id = :org" + clause + " ORDER BY id"
        ),
        params,
    ).all()
    if site_ids is not None and len(rows) != len(set(site_ids)):
        raise CalcInputError("指定的履约节点不存在或不属于授权组织", field="site_ids")
    result: list[dict[str, Any]] = []
    for site_id, code, zone, calendar_code in rows:
        holiday_list = _holidays_for(holidays, site_id=site_id, code=code)
        parse_calendar_spec(calendar_code, zone, holidays=holiday_list)
        result.append(
            {
                "site_id": str(site_id),
                "code": code,
                "zone": zone,
                "calendar": calendar_code,
                "holidays": holiday_list,
            }
        )
    return tuple(result)


def build_calc_input(
    session: Session,
    *,
    tenant_id: UUID,
    org_id: UUID,
    snapshot_id: UUID,
    rule_version: str,
    model_version: str,
    solver_version: str = "baseline/v1",
    params: Mapping[str, Any] | None = None,
    seed: int = 0,
    window_start: datetime | None = None,
    window_end: datetime | None = None,
    site_ids: Sequence[UUID] | None = None,
    holidays: Mapping[Any, Iterable[date | datetime | str]] | None = None,
) -> CalcInput:
    """冻结一次计算的全部输入依据并生成版本摘要。"""
    for name, value in (
        ("rule_version", rule_version),
        ("model_version", model_version),
        ("solver_version", solver_version),
    ):
        if not isinstance(value, str) or not value.strip():
            raise CalcInputError(f"字段 {name} 不能为空", field=name)
    if isinstance(seed, bool) or not isinstance(seed, int) or not (0 <= seed < 2**63):
        raise CalcInputError("seed 必须是 0 到 2^63-1 的整数", field="seed")
    if (window_start is None) != (window_end is None):
        raise CalcInputError("计划窗口起止必须同时提供", field="window_start")
    start_utc: datetime | None = None
    end_utc: datetime | None = None
    if window_start is not None and window_end is not None:
        start_utc = _utc(window_start, "window_start")
        end_utc = _utc(window_end, "window_end")
        if end_utc <= start_utc:
            raise CalcInputError("计划窗口结束必须晚于开始", field="window_end")

    params_data = dict(params) if params is not None else {}
    try:
        params_digest = digest("calc-params", params_data)
        canonical_params = normalize(params_data)
    except (TypeError, ValueError) as exc:
        raise CalcInputError(f"计算参数必须是规范纯数据：{exc}", field="params") from exc
    if not isinstance(canonical_params, dict):
        raise CalcInputError("计算参数必须是对象", field="params")

    snapshot = session.execute(
        text(
            """
            SELECT id, org_id, cutoff, state
            FROM gov.snapshot
            WHERE tenant_id = :tenant AND id = :id
            """
        ),
        {"tenant": str(tenant_id), "id": str(snapshot_id)},
    ).first()
    if snapshot is None or snapshot[1] != org_id:
        raise CalcInputError("快照不存在或不属于授权组织", field="snapshot_id")
    if snapshot[3] != "sealed":
        raise SnapshotNotSealed("快照未封存，禁止用于计算", field="snapshot_id")
    cutoff = _utc(snapshot[2], "cutoff")

    calendars = _load_calendar_basis(
        session,
        tenant_id=tenant_id,
        org_id=org_id,
        site_ids=site_ids,
        holidays=holidays,
    )
    units = _load_unit_basis(session, tenant_id=tenant_id, cutoff=cutoff)
    fx = _load_fx_basis(session, tenant_id=tenant_id, snapshot_id=snapshot_id)

    payload = {
        "version": CALC_INPUT_VERSION,
        "tenant_id": str(tenant_id),
        "org_id": str(org_id),
        "snapshot_id": str(snapshot_id),
        "cutoff": cutoff.isoformat().replace("+00:00", "Z"),
        "window_start": (
            start_utc.isoformat().replace("+00:00", "Z") if start_utc is not None else None
        ),
        "window_end": end_utc.isoformat().replace("+00:00", "Z") if end_utc is not None else None,
        "rule_version": rule_version,
        "model_version": model_version,
        "solver_version": solver_version,
        "params": canonical_params,
        "params_digest": params_digest,
        "seed": seed,
        "calendars": list(calendars),
        "units": list(units),
        "fx": list(fx),
    }
    input_version = digest(CALC_INPUT_VERSION, payload)
    return CalcInput(
        tenant_id=tenant_id,
        org_id=org_id,
        snapshot_id=snapshot_id,
        cutoff=cutoff,
        window_start=start_utc,
        window_end=end_utc,
        rule_version=rule_version,
        model_version=model_version,
        solver_version=solver_version,
        params=canonical_params,
        params_digest=params_digest,
        seed=seed,
        calendars=calendars,
        units=units,
        fx=fx,
        input_version=input_version,
    )


class UnitConverter:
    """按计算输入冻结的换算表把数量转到物料基本单位。"""

    def __init__(self, units: Sequence[Mapping[str, Any]]) -> None:
        self._materials: dict[str, dict[str, Any]] = {}
        for entry in units:
            material_id = str(entry["material_id"])
            conversions: dict[str, Decimal] = {}
            for item in entry.get("conversions", []):
                uom = str(item["uom"])
                factor = _decimal(item["factor"], "factor")
                if factor <= 0:
                    raise CalcInputError(f"物料 {material_id} 单位 {uom} 换算因子必须大于 0")
                if uom in conversions:
                    raise CalcInputError(f"物料 {material_id} 单位 {uom} 存在重复换算")
                conversions[uom] = factor
            self._materials[material_id] = {
                "base_uom": str(entry["base_uom"]),
                "conversions": conversions,
            }

    def base_uom(self, material_id: UUID | str) -> str:
        entry = self._materials.get(str(material_id))
        if entry is None:
            raise MissingUnitConversion(str(material_id), "<base>")
        return str(entry["base_uom"])

    def convert(self, material_id: UUID | str, qty: Any, uom: str) -> Decimal:
        entry = self._materials.get(str(material_id))
        if entry is None:
            raise MissingUnitConversion(str(material_id), uom)
        number = _decimal(qty, "qty")
        if number < 0:
            raise CalcInputError("换算数量不能为负数", field="qty")
        if uom == entry["base_uom"]:
            return number
        factor = entry["conversions"].get(uom)
        if factor is None:
            raise MissingUnitConversion(str(material_id), uom)
        return number * factor


class FxConverter:
    """按快照锁定的汇率折算金额；缺汇率显式失败，禁止按 1:1 处理。"""

    def __init__(self, fx: Sequence[Mapping[str, Any]]) -> None:
        self._rates: dict[tuple[str, str], dict[date, Decimal]] = {}
        for entry in fx:
            pair = (str(entry["currency"]), str(entry["target"]))
            try:
                rate_day = date.fromisoformat(str(entry["rate_day"]))
            except ValueError as exc:
                raise CalcInputError(f"汇率适用日期格式错误：{entry.get('rate_day')}") from exc
            rate = _decimal(entry["rate"], "rate")
            if rate <= 0:
                raise CalcInputError("汇率必须大于 0", field="rate")
            table = self._rates.setdefault(pair, {})
            if rate_day in table:
                raise CalcInputError(f"汇率 {pair[0]}->{pair[1]} 在 {rate_day} 重复")
            table[rate_day] = rate

    def rate(self, currency: str, target: str, on_date: date) -> Decimal:
        source = currency.strip().upper()
        dest = target.strip().upper()
        if source == dest:
            return Decimal(1)
        table = self._rates.get((source, dest))
        if not table:
            raise MissingFxRate(source, dest, on_date)
        eligible = [day for day in table if day <= on_date]
        if not eligible:
            raise MissingFxRate(source, dest, on_date)
        return table[max(eligible)]

    def convert(self, amount: Any, currency: str, target: str, on_date: date) -> Decimal:
        number = _decimal(amount, "amount")
        return number * self.rate(currency, target, on_date)

    def aggregate_to_target(
        self,
        rows: Iterable[tuple[Any, str]],
        target: str,
        on_date: date,
        *,
        precision: int = 2,
    ) -> dict[str, Any]:
        """逐行按锁定汇率转换，汇总后舍入；存在缺汇率行时不给合计并保留原币。"""
        dest = target.strip().upper()
        total = Decimal(0)
        converted_count = 0
        missing: list[dict[str, Any]] = []
        for amount, currency in rows:
            source = currency.strip().upper()
            try:
                converted = self.convert(amount, source, dest, on_date)
            except MissingFxRate:
                missing.append(
                    {
                        "currency": source,
                        "amount": _decimal(amount, "amount"),
                    }
                )
                continue
            total += converted
            converted_count += 1
        complete = not missing
        return {
            "target": dest,
            "on_date": on_date.isoformat(),
            "complete": complete,
            "total": round_money(total, precision) if complete else None,
            "converted_total": round_money(total, precision),
            "converted_count": converted_count,
            "missing": missing,
        }


@dataclass(frozen=True)
class CalcResult:
    input_version: str
    seed: int
    worker: str
    result: Any
    output_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "input_version": self.input_version,
            "seed": self.seed,
            "worker": self.worker,
            "result": self.result,
            "output_digest": self.output_digest,
        }


def run_calculation(
    calc_input: CalcInput,
    fn: Any,
    payload: Any,
    *,
    seed: int | None = None,
    timeout_seconds: float = 30.0,
    memory_limit_mb: int | None = None,
    cancel_event: Any = None,
) -> CalcResult:
    """在隔离子进程中执行计算，并返回可复算的输入/种子/输出摘要。"""
    from app.core.isolation import run_isolated

    effective_seed = calc_input.seed if seed is None else seed
    worker_name = f"{getattr(fn, '__module__', '')}.{getattr(fn, '__qualname__', repr(fn))}"
    result = run_isolated(
        fn,
        payload,
        timeout_seconds=timeout_seconds,
        memory_limit_mb=memory_limit_mb,
        seed=effective_seed,
        cancel_event=cancel_event,
    )
    output_digest = digest(
        "calc-result/v1",
        {
            "input_version": calc_input.input_version,
            "seed": effective_seed,
            "worker": worker_name,
            "result": result,
        },
    )
    return CalcResult(
        input_version=calc_input.input_version,
        seed=effective_seed,
        worker=worker_name,
        result=result,
        output_digest=output_digest,
    )
