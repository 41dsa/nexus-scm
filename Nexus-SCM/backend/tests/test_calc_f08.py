"""F08 计算与指标框架测试。

覆盖：版本化计算输入与依据冻结、单位换算、锁定汇率与缺汇率失败、
工厂日历工作日/节假日/时区、隔离求解与预测进程（确定性、超时、取消、异常、
载荷约束）、固定快照复算一致、指标聚合（缺值不当零/零分母不适用/不加权平均）
与指标观察持久化。
"""

from __future__ import annotations

import os
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from app.core.calc import (
    build_calc_input,
    round_money,
    run_calculation,
)
from app.core.calc_errors import (
    CalcInputError,
    IsolatedWorkerError,
    IsolationCancelled,
    IsolationTimeout,
    MissingFxRate,
    MissingUnitConversion,
    SnapshotNotSealed,
)
from app.core.calc_workers import (
    baseline_moving_average_forecast,
    baseline_priority_allocation,
)
from app.core.calendar import FactoryCalendar
from app.core.isolation import run_isolated
from app.core.metrics import (
    aggregate_ratio,
    aggregate_sum,
    in_period,
    percentage_points,
    period_window,
    save_metric,
    save_ratio_metric,
)
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from tests import f08_workers
from tests.test_identity_audit import Seeded

CUTOFF = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
TZ_SH = ZoneInfo("Asia/Shanghai")


@dataclass
class CalcEnv:
    seeded: Seeded
    snapshot_id: uuid.UUID
    unsealed_snapshot_id: uuid.UUID
    other_snapshot_id: uuid.UUID
    other_org_snapshot_id: uuid.UUID
    site_sh: uuid.UUID
    site_sz: uuid.UUID
    site_other: uuid.UUID
    material_id: uuid.UUID
    material2_id: uuid.UUID


def _run(seeded: Seeded, sql: str, params: dict[str, object] | None = None) -> object:
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        result = conn.execute(text(sql), params or {})
        try:
            return result.scalar_one_or_none()
        except Exception:
            return None


@contextmanager
def _session(env: CalcEnv) -> Iterator[Session]:
    with env.seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(env.seeded.tenant_id)},
        )
        session = Session(bind=conn)
        try:
            yield session
            session.flush()
        finally:
            session.close()


def _make_snapshot(
    seeded: Seeded,
    org_code: str,
    batch_id: uuid.UUID,
    cutoff: datetime,
    *,
    sealed: bool,
) -> uuid.UUID:
    snapshot_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO gov.snapshot
          (tenant_id, id, org_id, cutoff, definition, manifest, archive, state)
        VALUES (:t, :id, :org, :cutoff, 'v1', :manifest, 'archive', 'building')
        """,
        {
            "t": str(seeded.tenant_id),
            "id": str(snapshot_id),
            "org": str(seeded.orgs[org_code]),
            "cutoff": cutoff,
            "manifest": f"manifest-{snapshot_id.hex[:6]}",
        },
    )
    if sealed:
        _run(
            seeded,
            """
            INSERT INTO plan.member
              (tenant_id, snapshot_id, batch_id, from_seq, to_seq, rev)
            VALUES (:t, :snap, :batch, 1, 10, 'v1')
            """,
            {
                "t": str(seeded.tenant_id),
                "snap": str(snapshot_id),
                "batch": str(batch_id),
            },
        )
        _run(
            seeded,
            "UPDATE gov.snapshot SET state = 'sealed' WHERE tenant_id = :t AND id = :id",
            {"t": str(seeded.tenant_id), "id": str(snapshot_id)},
        )
    return snapshot_id


def _make_ready_batch(seeded: Seeded, org_code: str) -> uuid.UUID:
    connector_id = uuid.uuid4()
    batch_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO gov.connector
          (tenant_id, id, org_id, source_key, scope_key, secret_ref, schedule, cursor_seq)
        VALUES (:t, :id, :org, 'ERP', :scope, 'vault://demo/erp', 'daily', 0)
        """,
        {
            "t": str(seeded.tenant_id),
            "id": str(connector_id),
            "org": str(seeded.orgs[org_code]),
            "scope": f"calc-{connector_id.hex[:8]}",
        },
    )
    _run(
        seeded,
        """
        INSERT INTO gov.batch
          (tenant_id, id, connector_id, checksum, from_seq, to_seq, expected, actual, state)
        VALUES (:t, :id, :conn, 'chk-calc', 1, 10, 10, 10, 'ready')
        """,
        {"t": str(seeded.tenant_id), "id": str(batch_id), "conn": str(connector_id)},
    )
    return batch_id


@pytest.fixture
def calc_env(app_database: Engine) -> CalcEnv:
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_org("OTHER")
    batch_id = _make_ready_batch(seeded, "HQ")
    snapshot_id = _make_snapshot(seeded, "HQ", batch_id, CUTOFF, sealed=True)
    other_snapshot_id = _make_snapshot(
        seeded, "HQ", batch_id, CUTOFF + timedelta(hours=1), sealed=True
    )
    unsealed_snapshot_id = _make_snapshot(seeded, "HQ", batch_id, CUTOFF, sealed=False)
    other_org_snapshot_id = _make_snapshot(seeded, "OTHER", batch_id, CUTOFF, sealed=True)
    t = str(seeded.tenant_id)
    hq = str(seeded.orgs["HQ"])
    other = str(seeded.orgs["OTHER"])

    site_ids: dict[str, uuid.UUID] = {}
    for key, org_id, code, calendar_code, zone in (
        ("sh", hq, "WH-SH", "D", "Asia/Shanghai"),
        ("sz", hq, "WH-SZ", "6D@08:00-12:00,13:00-17:00", "Asia/Shanghai"),
        ("other", other, "WH-OTHER", "7D", "UTC"),
    ):
        site_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO logi.site (tenant_id, id, org_id, code, kind, zone, calendar)
            VALUES (:t, :id, :org, :code, 'WH', :zone, :calendar)
            """,
            {
                "t": t,
                "id": str(site_id),
                "org": org_id,
                "code": code,
                "zone": zone,
                "calendar": calendar_code,
            },
        )
        site_ids[key] = site_id

    material_id = uuid.uuid4()
    material2_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO plan.material (tenant_id, id, code, uom, family, valid_from)
        VALUES (:t, :id, 'MAT-1', 'EA', 'chip', :vf)
        """,
        {"t": t, "id": str(material_id), "vf": CUTOFF - timedelta(days=30)},
    )
    _run(
        seeded,
        """
        INSERT INTO plan.material (tenant_id, id, code, uom, family, valid_from)
        VALUES (:t, :id, 'MAT-2', 'KG', 'metal', :vf)
        """,
        {"t": t, "id": str(material2_id), "vf": CUTOFF - timedelta(days=30)},
    )
    for mid, uom, factor, vf, vt in (
        (material_id, "BOX", "12", CUTOFF - timedelta(days=5), None),
        (material_id, "OLD", "5", CUTOFF - timedelta(days=10), CUTOFF - timedelta(days=1)),
        (material_id, "NEW", "24", CUTOFF + timedelta(days=1), None),
        (material2_id, "PALLET", "100", CUTOFF - timedelta(days=2), CUTOFF + timedelta(days=5)),
    ):
        _run(
            seeded,
            """
            INSERT INTO plan.conversion
              (tenant_id, material_id, uom, factor, valid_from, valid_to)
            VALUES (:t, :mat, :uom, :factor, :vf, :vt)
            """,
            {
                "t": t,
                "mat": str(mid),
                "uom": uom,
                "factor": factor,
                "vf": vf,
                "vt": vt,
            },
        )
    for currency, target, rate, rate_day in (
        ("USD", "CNY", "7.2", date(2026, 12, 19)),
        ("USD", "CNY", "7.25", date(2026, 12, 20)),
        ("USD", "CNY", "7.3", date(2026, 12, 25)),
    ):
        _run(
            seeded,
            """
            INSERT INTO fin.fx (tenant_id, snapshot_id, currency, target, rate, rate_day)
            VALUES (:t, :snap, :cur, :target, :rate, :day)
            """,
            {
                "t": t,
                "snap": str(snapshot_id),
                "cur": currency,
                "target": target,
                "rate": rate,
                "day": rate_day,
            },
        )
    return CalcEnv(
        seeded=seeded,
        snapshot_id=snapshot_id,
        unsealed_snapshot_id=unsealed_snapshot_id,
        other_snapshot_id=other_snapshot_id,
        other_org_snapshot_id=other_org_snapshot_id,
        site_sh=site_ids["sh"],
        site_sz=site_ids["sz"],
        site_other=site_ids["other"],
        material_id=material_id,
        material2_id=material2_id,
    )


def _build(env: CalcEnv, **overrides: object):
    params: dict[str, object] = {
        "tenant_id": env.seeded.tenant_id,
        "org_id": env.seeded.orgs["HQ"],
        "snapshot_id": env.snapshot_id,
        "rule_version": "rules/v1",
        "model_version": "model/v1",
        "solver_version": "solver/v1",
        "params": {"b": 2, "a": 1},
        "seed": 7,
        "window_start": datetime(2026, 12, 21, 0, 0, tzinfo=UTC),
        "window_end": datetime(2026, 12, 28, 0, 0, tzinfo=UTC),
        "holidays": {"WH-SH": ["2026-12-21"]},
    }
    params.update(overrides)
    with _session(env) as session:
        return build_calc_input(session, **params)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 版本化计算输入
# ---------------------------------------------------------------------------


def test_calc_input_versioning_basis_and_snapshot_guard(calc_env: CalcEnv) -> None:
    first = _build(calc_env)
    second = _build(calc_env, params={"a": 1, "b": 2})
    assert first.input_version == second.input_version
    assert first.input_version.startswith("sha256:")
    assert first.to_dict() == second.to_dict()
    assert first.params_digest.startswith("sha256:")
    assert first.seed == 7

    units = {entry["material_id"]: entry for entry in first.units}
    material_units = units[str(calc_env.material_id)]
    assert material_units["base_uom"] == "EA"
    assert material_units["conversions"] == [{"uom": "BOX", "factor": "12"}]
    assert units[str(calc_env.material2_id)]["conversions"] == [
        {"uom": "PALLET", "factor": "100"}
    ]

    fx = {(item["currency"], item["rate_day"]): item["rate"] for item in first.fx}
    assert fx[("USD", "2026-12-19")] == "7.2"
    assert fx[("USD", "2026-12-20")] == "7.25"
    assert fx[("USD", "2026-12-25")] == "7.3"

    calendars = {item["code"]: item for item in first.calendars}
    assert set(calendars) == {"WH-SH", "WH-SZ"}
    assert calendars["WH-SH"]["holidays"] == ["2026-12-21"]
    assert calendars["WH-SH"]["zone"] == "Asia/Shanghai"
    assert calendars["WH-SZ"]["calendar"] == "6D@08:00-12:00,13:00-17:00"
    assert "WH-OTHER" not in calendars

    assert _build(calc_env, params={"a": 1, "b": 3}).input_version != first.input_version
    assert _build(calc_env, seed=8).input_version != first.input_version
    assert _build(calc_env, rule_version="rules/v2").input_version != first.input_version
    assert _build(calc_env, model_version="model/v2").input_version != first.input_version
    assert _build(calc_env, solver_version="solver/v2").input_version != first.input_version
    assert (
        _build(calc_env, window_end=datetime(2026, 12, 29, 0, 0, tzinfo=UTC)).input_version
        != first.input_version
    )
    assert _build(calc_env, holidays={"WH-SH": ["2026-12-22"]}).input_version != first.input_version
    # 其他快照版本必然变化
    assert _build(calc_env, snapshot_id=calc_env.other_snapshot_id).input_version != first.input_version

    with pytest.raises(SnapshotNotSealed):
        _build(calc_env, snapshot_id=calc_env.unsealed_snapshot_id)
    with pytest.raises(CalcInputError):
        _build(calc_env, snapshot_id=calc_env.other_org_snapshot_id)
    with pytest.raises(CalcInputError):
        _build(calc_env, site_ids=[calc_env.site_other])
    with pytest.raises(CalcInputError):
        _build(calc_env, seed=-1)
    with pytest.raises(CalcInputError):
        _build(calc_env, rule_version="")
    with pytest.raises(CalcInputError):
        _build(calc_env, window_start=None)
    with pytest.raises(CalcInputError):
        _build(calc_env, window_end=datetime(2026, 12, 21, 0, 0, tzinfo=UTC))
    with pytest.raises(CalcInputError):
        _build(calc_env, params={"bad": object()})
    with pytest.raises(CalcInputError):
        _build(calc_env, params={"nan": float("nan")})


def test_units_and_fx_conversions_do_not_treat_missing_as_zero(calc_env: CalcEnv) -> None:
    calc_input = _build(calc_env)
    units = calc_input.unit_converter()
    assert units.base_uom(calc_env.material_id) == "EA"
    assert units.convert(calc_env.material_id, "3", "BOX") == Decimal("36")
    assert units.convert(calc_env.material_id, 5, "EA") == Decimal("5")
    assert units.convert(calc_env.material2_id, "2", "PALLET") == Decimal("200")
    with pytest.raises(MissingUnitConversion):
        units.convert(calc_env.material_id, "1", "PCS")
    with pytest.raises(MissingUnitConversion):
        units.convert(calc_env.material_id, "1", "OLD")
    with pytest.raises(MissingUnitConversion):
        units.convert(calc_env.material_id, "1", "NEW")
    with pytest.raises(MissingUnitConversion):
        units.convert(uuid.uuid4(), "1", "EA")
    with pytest.raises(CalcInputError):
        units.convert(calc_env.material_id, "-1", "BOX")
    with pytest.raises(CalcInputError):
        units.convert(calc_env.material_id, "NaN", "BOX")

    fx = calc_input.fx_converter()
    assert fx.rate("USD", "USD", date(2026, 12, 1)) == Decimal("1")
    assert fx.rate("USD", "CNY", date(2026, 12, 19)) == Decimal("7.2")
    assert fx.rate("USD", "CNY", date(2026, 12, 20)) == Decimal("7.25")
    assert fx.rate("USD", "CNY", date(2026, 12, 21)) == Decimal("7.25")
    assert fx.rate("USD", "CNY", date(2026, 12, 25)) == Decimal("7.3")
    with pytest.raises(MissingFxRate):
        fx.rate("USD", "CNY", date(2026, 12, 18))
    with pytest.raises(MissingFxRate):
        fx.rate("EUR", "CNY", date(2026, 12, 20))
    assert fx.convert("100", "USD", "CNY", date(2026, 12, 19)) == Decimal("720")

    complete = fx.aggregate_to_target(
        [("100", "USD"), ("50", "CNY")], "CNY", date(2026, 12, 19)
    )
    assert complete["complete"] is True
    assert complete["total"] == Decimal("770.00")
    assert complete["missing"] == []
    partial = fx.aggregate_to_target(
        [("100", "USD"), ("30", "EUR")], "CNY", date(2026, 12, 19)
    )
    assert partial["complete"] is False
    assert partial["total"] is None
    assert partial["converted_total"] == Decimal("720.00")
    assert partial["missing"] == [{"currency": "EUR", "amount": Decimal("30")}]
    empty = fx.aggregate_to_target([], "CNY", date(2026, 12, 19))
    assert empty["complete"] is True
    assert empty["total"] == Decimal("0.00")
    assert round_money("10.005") == Decimal("10.01")
    assert round_money("10.004") == Decimal("10.00")


# ---------------------------------------------------------------------------
# 工厂日历
# ---------------------------------------------------------------------------


def _local(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=TZ_SH)


def test_factory_calendar_workdays_holidays_timezones_and_windows() -> None:
    calendar = FactoryCalendar.from_code(
        "D", "Asia/Shanghai", holidays=["2026-12-21"]
    )
    assert calendar.is_working_day(date(2026, 12, 18)) is True
    assert calendar.is_working_day(date(2026, 12, 19)) is False
    assert calendar.is_working_day(date(2026, 12, 20)) is False
    assert calendar.is_working_day(date(2026, 12, 21)) is False
    assert calendar.is_working_day(date(2026, 12, 22)) is True

    assert calendar.working_minutes_between(_local(2026, 12, 18, 10), _local(2026, 12, 18, 12)) == 120
    # 周五 10:00 至周一 10:00：周五剩余 6h，周末与周一节假日不计。
    assert calendar.working_minutes_between(_local(2026, 12, 18, 10), _local(2026, 12, 21, 10)) == 360
    assert calendar.working_minutes_between(_local(2026, 12, 18, 7), _local(2026, 12, 18, 18)) == 480
    assert calendar.working_minutes_between(_local(2026, 12, 18, 12), _local(2026, 12, 18, 13)) == 0
    assert calendar.working_minutes_between(_local(2026, 12, 18, 10), _local(2026, 12, 18, 9)) == 0
    # UTC 02:00-04:00 = 上海 10:00-12:00
    assert (
        calendar.working_minutes_between(
            datetime(2026, 12, 18, 2, 0, tzinfo=UTC),
            datetime(2026, 12, 18, 4, 0, tzinfo=UTC),
        )
        == 120
    )

    assert calendar.add_working_minutes(_local(2026, 12, 18, 11, 30), 90) == _local(
        2026, 12, 18, 14
    )
    # 361 分钟跨周末与节假日：周二 08:01
    assert calendar.add_working_minutes(_local(2026, 12, 18, 10), 361) == _local(
        2026, 12, 22, 8, 1
    )
    assert calendar.add_working_minutes(_local(2026, 12, 18, 10), 0) == _local(2026, 12, 18, 10)
    with pytest.raises(CalcInputError):
        calendar.add_working_minutes(_local(2026, 12, 18, 10), -1)
    with pytest.raises(CalcInputError):
        calendar.working_minutes_between(datetime(2026, 12, 18, 10), _local(2026, 12, 18, 12))

    six_day = FactoryCalendar.from_code(
        "6D@08:00-12:00,13:00-17:00", "Asia/Shanghai"
    )
    assert six_day.is_working_day(date(2026, 12, 19)) is True
    assert (
        six_day.working_minutes_between(
            _local(2026, 12, 19, 10), _local(2026, 12, 19, 11)
        )
        == 60
    )
    seven_day = FactoryCalendar.from_code("7D", "Asia/Shanghai")
    assert seven_day.is_working_day(date(2026, 12, 20)) is True
    custom = FactoryCalendar.from_code("W:1-3", "UTC")
    assert custom.is_working_day(date(2026, 12, 21)) is True
    assert custom.is_working_day(date(2026, 12, 24)) is False
    for bad_code, zone in (("BAD", "UTC"), ("D@12:00-08:00", "UTC"), ("D", "Not/AZone")):
        with pytest.raises(CalcInputError):
            FactoryCalendar.from_code(bad_code, zone)


# ---------------------------------------------------------------------------
# 隔离计算进程
# ---------------------------------------------------------------------------


def test_isolated_worker_isolation_determinism_timeout_cancel_and_errors() -> None:
    pid_result = run_isolated(f08_workers.pid_worker, {})
    assert pid_result["pid"] != os.getpid()

    first = run_isolated(f08_workers.seeded_random_worker, {"n": 4}, seed=123)
    second = run_isolated(f08_workers.seeded_random_worker, {"n": 4}, seed=123)
    third = run_isolated(f08_workers.seeded_random_worker, {"n": 4}, seed=124)
    assert first["values"] == second["values"]
    assert first["pid"] != second["pid"]
    assert first["values"] != third["values"]

    with pytest.raises(IsolatedWorkerError) as exc_info:
        run_isolated(f08_workers.fail_worker, {"message": "boom-demo"})
    assert exc_info.value.error_type == "ValueError"
    assert "boom-demo" in exc_info.value.worker_message

    with pytest.raises(CalcInputError):
        run_isolated(f08_workers.pid_worker, {"bad": object()})
    with pytest.raises(CalcInputError):
        run_isolated(f08_workers.pid_worker, {}, timeout_seconds=0)
    with pytest.raises(CalcInputError):
        run_isolated(f08_workers.pid_worker, {}, memory_limit_mb=0)
    with pytest.raises(CalcInputError):
        run_isolated(f08_workers.pid_worker, {}, seed=-1)

    started = time.monotonic()
    with pytest.raises(IsolationTimeout):
        run_isolated(f08_workers.slow_worker, {"seconds": 10}, timeout_seconds=0.6)
    assert time.monotonic() - started < 3.5

    cancel_event = threading.Event()
    timer = threading.Timer(0.15, cancel_event.set)
    timer.start()
    started = time.monotonic()
    try:
        with pytest.raises(IsolationCancelled):
            run_isolated(
                f08_workers.slow_worker,
                {"seconds": 10},
                timeout_seconds=5,
                cancel_event=cancel_event,
            )
    finally:
        timer.cancel()
    assert time.monotonic() - started < 3.5


def test_isolated_calculation_recompute_and_baseline_workers(calc_env: CalcEnv) -> None:
    calc_input = _build(calc_env, seed=99)
    forecast_payload = {
        "history": [
            {"period": "2026-09", "qty": "10"},
            {"period": "2026-10", "qty": "20"},
            {"period": "2026-11", "qty": "30"},
            {"period": "2026-12", "qty": "40"},
        ],
        "window": 2,
        "horizon": 2,
    }
    first = run_calculation(calc_input, baseline_moving_average_forecast, forecast_payload)
    second = run_calculation(calc_input, baseline_moving_average_forecast, forecast_payload)
    assert first.to_dict() == second.to_dict()
    assert first.input_version == calc_input.input_version
    assert first.seed == 99
    assert first.result["status"] == "ok"
    assert first.result["forecast"] == [
        {"step": 1, "qty": "35"},
        {"step": 2, "qty": "35"},
    ]
    other_seed = run_calculation(
        calc_input, baseline_moving_average_forecast, forecast_payload, seed=100
    )
    assert other_seed.result == first.result
    assert other_seed.output_digest != first.output_digest

    insufficient = run_calculation(
        calc_input,
        baseline_moving_average_forecast,
        {"history": [{"period": "2026-12", "qty": "5"}], "window": 3, "horizon": 1},
    )
    assert insufficient.result["status"] == "insufficient"
    assert insufficient.result["forecast"] == []
    with pytest.raises(IsolatedWorkerError):
        run_calculation(
            calc_input,
            baseline_moving_average_forecast,
            {"history": [{"period": "2026-12", "qty": None}], "window": 1, "horizon": 1},
        )

    solver_payload = {
        "capacity": "100",
        "demands": [
            {"id": "A", "qty": "80", "priority": 1, "due_day": "2026-12-25"},
            {"id": "B", "qty": "50", "priority": 2, "due_day": "2026-12-24"},
            {"id": "C", "qty": "30", "priority": 1, "due_day": "2026-12-23"},
        ],
    }
    solved = run_calculation(calc_input, baseline_priority_allocation, solver_payload)
    assert solved.result["status"] == "partial"
    assert solved.result["allocations"] == [
        {"id": "B", "qty": "50", "priority": 2},
        {"id": "C", "qty": "30", "priority": 1},
        {"id": "A", "qty": "20", "priority": 1},
    ]
    assert solved.result["unmet"] == [{"id": "A", "qty": "60", "priority": 1}]
    assert solved.result["remaining_capacity"] == "0"
    assert run_calculation(
        calc_input, baseline_priority_allocation, solver_payload
    ).output_digest == solved.output_digest
    with pytest.raises(IsolatedWorkerError):
        run_calculation(
            calc_input,
            baseline_priority_allocation,
            {"capacity": "100", "demands": [{"id": "X", "qty": None, "priority": 1}]},
        )


# ---------------------------------------------------------------------------
# 指标聚合与持久化
# ---------------------------------------------------------------------------


def test_metrics_aggregation_periods_and_persistence(calc_env: CalcEnv) -> None:
    simple = aggregate_ratio([(8, 10)])
    assert simple.applicable is True
    assert simple.complete is True
    assert simple.value == Decimal("0.8")
    assert simple.format_percent() == "80.00%"
    assert simple.excluded_count == 0

    mixed = aggregate_ratio([(8, 10), (None, 10), ("7", 0)])
    assert mixed.numerator == Decimal("8")
    assert mixed.denominator == Decimal("10")
    assert mixed.value == Decimal("0.8")
    assert mixed.missing_count == 1
    assert mixed.zero_denominator_count == 1
    assert mixed.excluded_count == 2
    assert mixed.complete is False
    assert mixed.participating_count == 1

    factories = aggregate_ratio([(100, 200), (100, 100)])
    assert factories.value == Decimal(200) / Decimal(300)
    assert factories.format_percent() == "66.67%"
    assert percentage_points(factories.value, Decimal("0.5")) == "+16.67pp"

    zero = aggregate_ratio([(7, 0)])
    assert zero.applicable is False
    assert zero.value is None
    assert zero.format_percent() is None
    assert zero.zero_denominator_count == 1
    assert zero.participating_count == 0
    empty = aggregate_ratio([])
    assert empty.applicable is False
    assert empty.value is None
    assert empty.format_percent() is None
    with pytest.raises(CalcInputError):
        aggregate_ratio([(1, -1)])

    summed = aggregate_sum(["1", None, "2"])
    assert summed.total is None
    assert summed.present_total == Decimal("3")
    assert summed.complete is False
    assert summed.missing_count == 1
    complete_sum = aggregate_sum(["1", "2"])
    assert complete_sum.total == Decimal("3")
    assert complete_sum.complete is True

    start, end = period_window("day", date(2026, 12, 20), zone="Asia/Shanghai")
    assert start == datetime(2026, 12, 20, tzinfo=TZ_SH)
    assert end == datetime(2026, 12, 21, tzinfo=TZ_SH)
    week_start, week_end = period_window("week", date(2026, 12, 20), zone="Asia/Shanghai")
    assert week_start == datetime(2026, 12, 14, tzinfo=TZ_SH)
    assert week_end == datetime(2026, 12, 21, tzinfo=TZ_SH)
    month_start, month_end = period_window("month", date(2026, 12, 20), zone="Asia/Shanghai")
    assert month_start == datetime(2026, 12, 1, tzinfo=TZ_SH)
    assert month_end == datetime(2027, 1, 1, tzinfo=TZ_SH)
    assert in_period(start, start, end) is True
    assert in_period(end, start, end) is False
    assert in_period(end - timedelta(seconds=1), start, end) is True
    with pytest.raises(CalcInputError):
        period_window("quarter", date(2026, 12, 20))
    with pytest.raises(CalcInputError):
        in_period(datetime(2026, 12, 20, 10), start, end)

    with _session(calc_env) as session:
        metric_id = save_ratio_metric(
            session,
            tenant_id=calc_env.seeded.tenant_id,
            snapshot_id=calc_env.snapshot_id,
            code="SCM-KPI-009",
            definition="v1",
            period=date(2026, 12, 1),
            dimensions="org=HQ",
            ratio=simple,
        )
        updated_id = save_ratio_metric(
            session,
            tenant_id=calc_env.seeded.tenant_id,
            snapshot_id=calc_env.snapshot_id,
            code="SCM-KPI-009",
            definition="v1",
            period=date(2026, 12, 1),
            dimensions="org=HQ",
            ratio=aggregate_ratio([(9, 10)]),
        )
        assert updated_id == metric_id
        count = session.execute(
            text(
                "SELECT count(*) FROM gov.metric WHERE tenant_id = :t AND snapshot_id = :s"
            ),
            {"t": str(calc_env.seeded.tenant_id), "s": str(calc_env.snapshot_id)},
        ).scalar_one()
        assert count == 1
        row = session.execute(
            text(
                "SELECT numerator, denominator, unit FROM gov.metric "
                "WHERE tenant_id = :t AND id = :id"
            ),
            {"t": str(calc_env.seeded.tenant_id), "id": str(metric_id)},
        ).one()
        assert row[0] == Decimal("9.000000")
        assert row[1] == Decimal("10.000000")
        assert row[2] == "%"

        with pytest.raises(CalcInputError):
            save_ratio_metric(
                session,
                tenant_id=calc_env.seeded.tenant_id,
                snapshot_id=calc_env.snapshot_id,
                code="SCM-KPI-009",
                definition="v1",
                period=date(2026, 12, 1),
                dimensions="org=HQ-NA",
                ratio=zero,
            )
        with pytest.raises(CalcInputError):
            save_ratio_metric(
                session,
                tenant_id=calc_env.seeded.tenant_id,
                snapshot_id=calc_env.snapshot_id,
                code="SCM-KPI-009",
                definition="v1",
                period=date(2026, 12, 1),
                dimensions="org=HQ-PARTIAL",
                ratio=mixed,
            )
        partial_id = save_ratio_metric(
            session,
            tenant_id=calc_env.seeded.tenant_id,
            snapshot_id=calc_env.snapshot_id,
            code="SCM-KPI-009",
            definition="v1",
            period=date(2026, 12, 1),
            dimensions="org=HQ-PARTIAL",
            ratio=mixed,
            allow_partial=True,
        )
        assert partial_id is not None
        raw_id = save_metric(
            session,
            tenant_id=calc_env.seeded.tenant_id,
            snapshot_id=calc_env.snapshot_id,
            code="SCM-KPI-005",
            definition="v1",
            period=date(2026, 12, 1),
            dimensions="org=HQ",
            numerator="25",
            denominator=None,
            unit="minute",
        )
        assert raw_id is not None
