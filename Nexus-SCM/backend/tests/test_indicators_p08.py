"""P08 供应链控制塔 / 指标分析测试。

覆盖：OTIF 口径与签收来源、到期范围、排除条件；全部行按期足量签收；分批签收取齐套时刻；
跨期趋势与可比/不可比口径标记及变动日期；目标偏差百分点；分母明细含到期未签收订单；
无到期订单显示不适用不得报满分；组织隔离、权限、游标分页与存储指标过滤。
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine

from tests.test_identity_audit import Seeded, call, expected_problem

TZ = ZoneInfo("Asia/Shanghai")


@dataclass
class IndicatorEnv:
    seeded: Seeded
    material_id: uuid.UUID
    snapshot_id: uuid.UUID
    cutoff: datetime
    order_ids: dict[str, uuid.UUID]
    line_ids: dict[str, list[uuid.UUID]]


def _run(seeded: Seeded, sql: str, params: dict[str, Any] | None = None) -> Any:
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
def _session(seeded: Seeded) -> Iterator[Any]:
    from sqlalchemy.orm import Session

    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        session = Session(bind=conn)
        try:
            yield session
            session.flush()
        finally:
            session.close()


def _make_snapshot(seeded: Seeded, org_code: str, cutoff: datetime) -> uuid.UUID:
    connector_id = uuid.uuid4()
    batch_id = uuid.uuid4()
    snapshot_id = uuid.uuid4()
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
            "scope": f"ind-{connector_id.hex[:8]}",
        },
    )
    _run(
        seeded,
        """
        INSERT INTO gov.batch
          (tenant_id, id, connector_id, checksum, from_seq, to_seq, expected, actual, state)
        VALUES (:t, :id, :conn, 'chk-ind', 1, 10, 10, 10, 'ready')
        """,
        {"t": str(seeded.tenant_id), "id": str(batch_id), "conn": str(connector_id)},
    )
    _run(
        seeded,
        """
        INSERT INTO gov.snapshot
          (tenant_id, id, org_id, cutoff, definition, manifest, archive, state)
        VALUES (:t, :id, :org, :cutoff, 'v1', 'manifest-ind', 'archive-ind', 'building')
        """,
        {
            "t": str(seeded.tenant_id),
            "id": str(snapshot_id),
            "org": str(seeded.orgs[org_code]),
            "cutoff": cutoff,
        },
    )
    _run(
        seeded,
        """
        INSERT INTO plan.member
          (tenant_id, snapshot_id, batch_id, from_seq, to_seq, rev)
        VALUES (:t, :snap, :batch, 1, 10, 'v1')
        """,
        {"t": str(seeded.tenant_id), "snap": str(snapshot_id), "batch": str(batch_id)},
    )
    _run(
        seeded,
        "UPDATE gov.snapshot SET state = 'sealed' WHERE tenant_id = :t AND id = :id",
        {"t": str(seeded.tenant_id), "id": str(snapshot_id)},
    )
    return snapshot_id


def _insert_order(
    env: IndicatorEnv,
    *,
    org_code: str,
    order_no: str,
    customer: str,
    lines: list[dict[str, Any]],
) -> tuple[uuid.UUID, list[uuid.UUID]]:
    seeded = env.seeded
    order_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO plan.sales
          (tenant_id, id, org_id, customer, period, order_no)
        VALUES (:t, :id, :org, :customer, :period, :order_no)
        """,
        {
            "t": str(seeded.tenant_id),
            "id": str(order_id),
            "org": str(seeded.orgs[org_code]),
            "customer": customer,
            "period": date(2026, 1, 1),
            "order_no": order_no,
        },
    )
    line_ids: list[uuid.UUID] = []
    for index, line in enumerate(lines, start=1):
        line_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO plan.line
              (tenant_id, id, sales_id, material_id, seq, due_at, qty, open_qty)
            VALUES (:t, :id, :sales, :mat, :seq, :due_at, :qty, 0)
            """,
            {
                "t": str(seeded.tenant_id),
                "id": str(line_id),
                "sales": str(order_id),
                "mat": str(env.material_id),
                "seq": index,
                "due_at": line["due_at"],
                "qty": line["qty"],
            },
        )
        line_ids.append(line_id)
    # pods 统一按 lines 中每行声明插入
    for index, line in enumerate(lines):
        for pod_index, pod in enumerate(line.get("pods", []), start=1):
            _run(
                seeded,
                """
                INSERT INTO plan.pod (tenant_id, line_id, external, qty, signed_at)
                VALUES (:t, :line, :ext, :qty, :signed_at)
                """,
                {
                    "t": str(seeded.tenant_id),
                    "line": str(line_ids[index]),
                    "ext": f"POD-{order_no}-{index + 1}-{pod_index}",
                    "qty": pod["qty"],
                    "signed_at": pod["signed_at"],
                },
            )
    return order_id, line_ids


def _local(year: int, month: int, day: int, hour: int = 10, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=TZ)


@pytest.fixture
def indicator_env(app_database: Engine, api_runtime: None) -> IndicatorEnv:
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_org("OTHER")
    for person in ("viewer", "other", "noperm"):
        seeded.create_person(person)
    seeded.grant("viewer", "HQ", "director_viewer", ["indicators.read"], ["*"])
    seeded.grant("other", "OTHER", "other_admin", ["indicators.read"], ["*"])
    seeded.grant("noperm", "HQ", "guest", ["session.read"], ["*"])
    t = str(seeded.tenant_id)
    material_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO plan.material (tenant_id, id, code, uom, family, valid_from)
        VALUES (:t, :id, 'IND-MAT-1', 'EA', 'chip', :vf)
        """,
        {"t": t, "id": str(material_id), "vf": datetime(2025, 1, 1, tzinfo=UTC)},
    )
    cutoff = datetime(2027, 2, 1, tzinfo=UTC)
    snapshot_id = _make_snapshot(seeded, "HQ", cutoff)
    env = IndicatorEnv(
        seeded=seeded,
        material_id=material_id,
        snapshot_id=snapshot_id,
        cutoff=cutoff,
        order_ids={},
        line_ids={},
    )
    # 2026-11：4 个到期订单：1 按期足量、1 逾期、1 部分、1 未签收
    order, lines = _insert_order(
        env,
        org_code="HQ",
        order_no="SO-11-001",
        customer="CUST-A",
        lines=[
            {
                "due_at": _local(2026, 11, 10),
                "qty": "100",
                "pods": [
                    {"qty": "60", "signed_at": _local(2026, 11, 9, 9)},
                    {"qty": "40", "signed_at": _local(2026, 11, 10, 9)},
                ],
            }
        ],
    )
    env.order_ids["SO-11-001"] = order
    env.line_ids["SO-11-001"] = lines
    order, lines = _insert_order(
        env,
        org_code="HQ",
        order_no="SO-11-002",
        customer="CUST-B",
        lines=[
            {
                "due_at": _local(2026, 11, 12),
                "qty": "50",
                "pods": [{"qty": "50", "signed_at": _local(2026, 11, 12, 11)}],
            }
        ],
    )
    env.order_ids["SO-11-002"] = order
    env.line_ids["SO-11-002"] = lines
    order, lines = _insert_order(
        env,
        org_code="HQ",
        order_no="SO-11-003",
        customer="CUST-C",
        lines=[
            {
                "due_at": _local(2026, 11, 15),
                "qty": "30",
                "pods": [{"qty": "10", "signed_at": _local(2026, 11, 14)}],
            }
        ],
    )
    env.order_ids["SO-11-003"] = order
    env.line_ids["SO-11-003"] = lines
    order, lines = _insert_order(
        env,
        org_code="HQ",
        order_no="SO-11-004",
        customer="CUST-D",
        lines=[{"due_at": _local(2026, 11, 20), "qty": "20", "pods": []}],
    )
    env.order_ids["SO-11-004"] = order
    env.line_ids["SO-11-004"] = lines
    # 多行订单：任一行逾期则整单不按期
    order, lines = _insert_order(
        env,
        org_code="HQ",
        order_no="SO-10-001",
        customer="CUST-M",
        lines=[
            {
                "due_at": _local(2026, 10, 10),
                "qty": "10",
                "pods": [{"qty": "10", "signed_at": _local(2026, 10, 9)}],
            },
            {
                "due_at": _local(2026, 10, 20),
                "qty": "10",
                "pods": [{"qty": "10", "signed_at": _local(2026, 10, 20, 11)}],
            },
        ],
    )
    env.order_ids["SO-10-001"] = order
    env.line_ids["SO-10-001"] = lines
    # 10 月按期足量订单
    order, lines = _insert_order(
        env,
        org_code="HQ",
        order_no="SO-10-002",
        customer="CUST-N",
        lines=[
            {
                "due_at": _local(2026, 10, 25),
                "qty": "40",
                "pods": [{"qty": "40", "signed_at": _local(2026, 10, 24)}],
            }
        ],
    )
    env.order_ids["SO-10-002"] = order
    env.line_ids["SO-10-002"] = lines
    # 9 月：1/2 按期（50%）
    order, lines = _insert_order(
        env,
        org_code="HQ",
        order_no="SO-09-001",
        customer="CUST-P",
        lines=[
            {
                "due_at": _local(2026, 9, 10),
                "qty": "10",
                "pods": [{"qty": "10", "signed_at": _local(2026, 9, 9)}],
            }
        ],
    )
    env.order_ids["SO-09-001"] = order
    env.line_ids["SO-09-001"] = lines
    order, lines = _insert_order(
        env,
        org_code="HQ",
        order_no="SO-09-002",
        customer="CUST-Q",
        lines=[{"due_at": _local(2026, 9, 15), "qty": "10", "pods": []}],
    )
    env.order_ids["SO-09-002"] = order
    env.line_ids["SO-09-002"] = lines
    # 其他组织 11 月订单，不得计入 HQ
    order, lines = _insert_order(
        env,
        org_code="OTHER",
        order_no="SO-OTHER-001",
        customer="CUST-X",
        lines=[
            {
                "due_at": _local(2026, 11, 10),
                "qty": "10",
                "pods": [{"qty": "10", "signed_at": _local(2026, 11, 9)}],
            }
        ],
    )
    env.order_ids["SO-OTHER-001"] = order
    env.line_ids["SO-OTHER-001"] = lines
    return env


def _get(
    env: IndicatorEnv,
    account: str = "viewer",
    *,
    org_code: str = "HQ",
    path: str = "/api/indicators",
    params: dict[str, Any] | None = None,
) -> httpx.Response:
    query = ""
    if params:
        from urllib.parse import urlencode

        query = "?" + urlencode({key: value for key, value in params.items() if value is not None})
    return call(
        "GET",
        path + query,
        token=env.seeded.token(account, org_codes=[org_code]),
        org_id=env.seeded.orgs[org_code],
    )


def test_otif_scope_basis_deviation_and_denominator_details(indicator_env: IndicatorEnv) -> None:
    response = _get(
        indicator_env,
        params={
            "metric_code": "OTIF",
            "period": "2026-11-01",
            "snapshot_id": str(indicator_env.snapshot_id),
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["snapshot_id"] == str(indicator_env.snapshot_id)
    assert body["stale"] is False
    assert body["redacted"] == []
    assert "trace" in body and "as_of" in body
    otif = body["items"][0]
    assert otif["metric_code"] == "OTIF"
    assert otif["unit"] == "%"
    assert otif["numerator"] == "1"
    assert otif["denominator"] == "4"
    assert otif["result"] == "25.00"
    assert otif["target"] == "96.00"
    assert otif["deviation_pp"] == "-71.00"
    assert otif["applicable"] is True
    assert otif["period"] == "2026-11-01"
    assert otif["definition_version"] == "otif/v1"
    assert otif["definition_effective_from"] == "2026-01-01"
    assert "OTIF" in otif["formula"]
    assert otif["digest"].startswith("sha256:")

    basis = otif["basis"]
    assert "plan.pod" in basis["sign_source"]
    assert "2026-11-01" in basis["due_scope"] and "2026-12-01" in basis["due_scope"]
    assert basis["timezone"] == "Asia/Shanghai"
    assert any("未签收" in item for item in basis["exclusions"])
    assert any("取消" in item for item in basis["exclusions"])

    details = {item["order_no"]: item for item in otif["denominator_details"]}
    assert set(details) == {"SO-11-001", "SO-11-002", "SO-11-003", "SO-11-004"}
    assert details["SO-11-001"]["status"] == "on_time"
    assert details["SO-11-001"]["signed_qty"] == "100"
    assert details["SO-11-001"]["missing_qty"] == "0"
    assert details["SO-11-001"]["lines"][0]["complete_at"] is not None
    assert details["SO-11-002"]["status"] == "late"
    assert details["SO-11-003"]["status"] == "partial"
    assert details["SO-11-003"]["signed_qty"] == "10"
    assert details["SO-11-003"]["missing_qty"] == "20"
    assert details["SO-11-004"]["status"] == "unsigned"
    assert details["SO-11-004"]["signed_qty"] == "0"
    assert details["SO-11-004"]["missing_qty"] == "20"
    assert otif["detail_total"] == 4
    assert otif["detail_truncated"] is False
    assert len(otif["detail_ids"]) == 4
    # 未签收与部分签收订单均出现在分母明细中
    unsigned_ids = {details["SO-11-003"]["order_id"], details["SO-11-004"]["order_id"]}
    assert unsigned_ids <= set(otif["detail_ids"])

    # 10 月多行订单：一行逾期整单不计分子；分母 2，分子 1（50%）
    october = _get(
        indicator_env,
        params={
            "metric_code": "OTIF",
            "period": "2026-10-01",
            "snapshot_id": str(indicator_env.snapshot_id),
        },
    )
    oct_row = october.json()["items"][0]
    assert oct_row["numerator"] == "1"
    assert oct_row["denominator"] == "2"
    assert oct_row["result"] == "50.00"
    assert oct_row["deviation_pp"] == "-46.00"
    oct_details = {item["order_no"]: item for item in oct_row["denominator_details"]}
    assert oct_details["SO-10-001"]["status"] == "late"
    assert len(oct_details["SO-10-001"]["lines"]) == 2
    assert oct_details["SO-10-001"]["lines"][0]["on_time"] is True
    assert oct_details["SO-10-001"]["lines"][1]["on_time"] is False

    # 其他组织只统计自己的订单
    other = _get(
        indicator_env,
        account="other",
        org_code="OTHER",
        params={"metric_code": "OTIF", "period": "2026-11-01"},
    )
    assert other.status_code == 200, other.text
    other_row = other.json()["items"][0]
    assert other_row["numerator"] == "1"
    assert other_row["denominator"] == "1"
    assert other_row["result"] == "100.00"
    assert other_row["deviation_pp"] == "4.00"

    # 无权限用户 403
    forbidden = _get(
        indicator_env,
        account="noperm",
        params={"metric_code": "OTIF", "period": "2026-11-01"},
    )
    expected_problem(forbidden, 403, "DENIED")


def test_empty_period_is_not_applicable_not_full_score(indicator_env: IndicatorEnv) -> None:
    response = _get(
        indicator_env,
        params={
            "metric_code": "OTIF",
            "period": "2025-01-01",
            "snapshot_id": str(indicator_env.snapshot_id),
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    row = body["items"][0]
    assert row["applicable"] is False
    assert "result" not in row
    assert "deviation_pp" not in row
    assert row["numerator"] == "0"
    assert row["denominator"] == "0"
    assert "不适用" in row["applicability_note"]
    assert row["denominator_details"] == []
    assert row["detail_ids"] == []
    assert row["detail_total"] == 0
    assert row["target"] == "96.00"
    # 趋势中的空期间同样不得报满分
    trend = _get(
        indicator_env,
        params={
            "metric_code": "OTIF",
            "period": "2026-10-01",
            "history_months": 4,
            "snapshot_id": str(indicator_env.snapshot_id),
        },
    )
    assert trend.status_code == 200, trend.text
    points = {item["period"]: item for item in trend.json()["trend"]}
    assert set(points) == {"2026-07-01", "2026-08-01", "2026-09-01", "2026-10-01"}
    assert points["2026-08-01"]["applicable"] is False
    assert "result" not in points["2026-08-01"]
    assert "不适用" in points["2026-08-01"]["applicability_note"]
    assert points["2026-09-01"]["result"] == "50.00"
    assert points["2026-10-01"]["result"] == "50.00"


def test_trend_and_cross_period_comparison_with_definition_change(
    indicator_env: IndicatorEnv,
) -> None:
    response = _get(
        indicator_env,
        params={
            "metric_code": "OTIF",
            "period": "2026-11-01",
            "history_months": 4,
            "snapshot_id": str(indicator_env.snapshot_id),
        },
    )
    assert response.status_code == 200, response.text
    trend = response.json()["trend"]
    by_period = {item["period"]: item for item in trend}
    assert [item["period"] for item in trend] == [
        "2026-08-01",
        "2026-09-01",
        "2026-10-01",
        "2026-11-01",
    ]
    assert by_period["2026-09-01"]["numerator"] == "1"
    assert by_period["2026-09-01"]["denominator"] == "2"
    assert by_period["2026-09-01"]["result"] == "50.00"
    assert by_period["2026-10-01"]["result"] == "50.00"
    assert by_period["2026-11-01"]["result"] == "25.00"
    assert by_period["2026-08-01"]["applicable"] is False
    assert by_period["2026-11-01"]["id"]
    oct_id = by_period["2026-10-01"]["id"]

    # 与上一期比较：同口径可比，差值百分点
    compared = _get(
        indicator_env,
        params={
            "metric_code": "OTIF",
            "period": "2026-11-01",
            "compare_id": oct_id,
            "snapshot_id": str(indicator_env.snapshot_id),
        },
    )
    assert compared.status_code == 200, compared.text
    row = compared.json()["items"][0]
    comparison = row["comparison"]
    assert comparison["comparable"] is True
    assert comparison["base_id"] == oct_id
    assert comparison["base_period"] == "2026-10-01"
    assert comparison["base_result"] == "50.00"
    assert comparison["difference_pp"] == "-25.00"
    assert comparison["current_definition_version"] == "otif/v1"
    assert "change_date" not in comparison
    assert row["digest"].startswith("sha256:")

    # 存储的旧口径 OTIF 观察：跨期不可比并标记变动日期
    legacy_id = uuid.uuid4()
    _run(
        indicator_env.seeded,
        """
        INSERT INTO gov.metric
          (tenant_id, id, snapshot_id, code, definition, period, dimensions,
           numerator, denominator, unit)
        VALUES (:t, :id, :snap, 'OTIF', 'otif/v0@2025-06-01|旧口径：按行统计', :period,
                'org=HQ', 8, 10, '%')
        """,
        {
            "t": str(indicator_env.seeded.tenant_id),
            "id": str(legacy_id),
            "snap": str(indicator_env.snapshot_id),
            "period": date(2026, 9, 1),
        },
    )
    incomparable = _get(
        indicator_env,
        params={
            "metric_code": "OTIF",
            "period": "2026-11-01",
            "compare_id": str(legacy_id),
            "snapshot_id": str(indicator_env.snapshot_id),
        },
    )
    assert incomparable.status_code == 200, incomparable.text
    comp = incomparable.json()["items"][0]["comparison"]
    assert comp["comparable"] is False
    assert comp["base_definition_version"] == "otif/v0"
    assert comp["base_effective_from"] == "2025-06-01"
    assert comp["current_definition_version"] == "otif/v1"
    assert comp["current_effective_from"] == "2026-01-01"
    assert comp["change_date"] == "2026-01-01"
    assert "口径版本不同" in comp["reason"]
    assert comp["base_result"] == "80.00"
    assert "difference_pp" not in comp

    # 同口径存储观察：可比且差值为 0
    same_id = uuid.uuid4()
    _run(
        indicator_env.seeded,
        """
        INSERT INTO gov.metric
          (tenant_id, id, snapshot_id, code, definition, period, dimensions,
           numerator, denominator, unit)
        VALUES (:t, :id, :snap, 'OTIF', 'otif/v1@2026-01-01|OTIF 当前口径', :period,
                'org=HQ', 1, 4, '%')
        """,
        {
            "t": str(indicator_env.seeded.tenant_id),
            "id": str(same_id),
            "snap": str(indicator_env.snapshot_id),
            "period": date(2026, 11, 1),
        },
    )
    same = _get(
        indicator_env,
        params={
            "metric_code": "OTIF",
            "period": "2026-11-01",
            "compare_id": str(same_id),
            "snapshot_id": str(indicator_env.snapshot_id),
        },
    )
    same_comp = same.json()["items"][0]["comparison"]
    assert same_comp["comparable"] is True
    assert same_comp["base_result"] == "25.00"
    assert same_comp["difference_pp"] == "0.00"


def test_stored_metrics_filters_pagination_and_errors(indicator_env: IndicatorEnv) -> None:
    t = str(indicator_env.seeded.tenant_id)
    snap = str(indicator_env.snapshot_id)
    # 当前期存储指标（非 OTIF）：缺货批次
    stockout_id = uuid.uuid4()
    _run(
        indicator_env.seeded,
        """
        INSERT INTO gov.metric
          (tenant_id, id, snapshot_id, code, definition, period, dimensions,
           numerator, denominator, unit)
        VALUES (:t, :id, :snap, '缺货批次', '可用量低于日耗的批次', :period,
                'org=HQ', 2, NULL, '批')
        """,
        {"t": t, "id": str(stockout_id), "snap": snap, "period": date(2026, 11, 1)},
    )
    # 另一种存储指标：零分母百分比不适用
    zero_id = uuid.uuid4()
    _run(
        indicator_env.seeded,
        """
        INSERT INTO gov.metric
          (tenant_id, id, snapshot_id, code, definition, period, dimensions,
           numerator, denominator, unit)
        VALUES (:t, :id, :snap, 'SCM-KPI-ZERO', 'v1', :period, 'org=HQ', 0, 0, '%')
        """,
        {"t": t, "id": str(zero_id), "snap": snap, "period": date(2026, 10, 1)},
    )

    # 全部指标：OTIF 计算行 + 当前期存储指标
    all_metrics = _get(
        indicator_env,
        params={
            "metric_code": "ALL",
            "period": "2026-11-01",
            "snapshot_id": snap,
        },
    )
    assert all_metrics.status_code == 200, all_metrics.text
    items = all_metrics.json()["items"]
    codes = [item["metric_code"] for item in items]
    assert codes[0] == "OTIF"
    assert "缺货批次" in codes
    stockout = next(item for item in items if item["metric_code"] == "缺货批次")
    assert stockout["numerator"] == "2"
    assert stockout["result"] == "2"
    assert "denominator" not in stockout
    assert stockout["applicable"] is True
    assert stockout["detail_ids"] == []
    assert stockout["digest"].startswith("sha256:")

    # 零分母存储指标不适用
    zero_resp = _get(
        indicator_env,
        params={
            "metric_code": "SCM-KPI-ZERO",
            "period": "2026-10-01",
            "snapshot_id": snap,
        },
    )
    zero_items = zero_resp.json()["items"]
    assert len(zero_items) == 1
    assert zero_items[0]["applicable"] is False
    assert "result" not in zero_items[0]
    assert zero_items[0]["numerator"] == "0"
    assert zero_items[0]["denominator"] == "0"

    # 游标分页
    page1 = _get(
        indicator_env,
        params={
            "metric_code": "ALL",
            "period": "2026-11-01",
            "snapshot_id": snap,
            "limit": 1,
        },
    )
    first_body = page1.json()
    assert len(first_body["items"]) == 1
    assert first_body["next_cursor"]
    page2 = _get(
        indicator_env,
        params={
            "metric_code": "ALL",
            "period": "2026-11-01",
            "snapshot_id": snap,
            "limit": 1,
            "cursor": first_body["next_cursor"],
        },
    )
    second_body = page2.json()
    assert len(second_body["items"]) == 1
    assert second_body["items"][0]["metric_code"] == "缺货批次"
    assert "next_cursor" not in second_body

    # id 查询（计算行与存储行）
    by_id = _get(
        indicator_env,
        params={"id": stockout_id, "snapshot_id": snap},
    )
    assert by_id.status_code == 200, by_id.text
    assert [item["id"] for item in by_id.json()["items"]] == [str(stockout_id)]
    computed_id = first_body["items"][0]["id"]
    computed_by_id = _get(
        indicator_env,
        params={"id": computed_id, "snapshot_id": snap},
    )
    assert computed_by_id.status_code == 200, computed_by_id.text
    assert computed_by_id.json()["items"][0]["id"] == computed_id
    assert computed_by_id.json()["items"][0]["metric_code"] == "OTIF"

    # 未知指标与对比指标、跨组织快照、未封存快照、非法时间与游标
    expected_problem(
        _get(indicator_env, params={"id": str(uuid.uuid4())}), 404, "NOT_VISIBLE"
    )
    expected_problem(
        _get(
            indicator_env,
            params={"period": "2026-11-01", "compare_id": str(uuid.uuid4())},
        ),
        404,
        "NOT_VISIBLE",
    )
    other_snapshot = _make_snapshot(indicator_env.seeded, "OTHER", indicator_env.cutoff)
    expected_problem(
        _get(indicator_env, params={"snapshot_id": str(other_snapshot)}), 404, "NOT_VISIBLE"
    )
    building = uuid.uuid4()
    _run(
        indicator_env.seeded,
        """
        INSERT INTO gov.snapshot
          (tenant_id, id, org_id, cutoff, definition, manifest, archive, state)
        VALUES (:t, :id, :org, :cutoff, 'v1', 'm', 'a', 'building')
        """,
        {
            "t": t,
            "id": str(building),
            "org": str(indicator_env.seeded.orgs["HQ"]),
            "cutoff": indicator_env.cutoff,
        },
    )
    expected_problem(
        _get(indicator_env, params={"snapshot_id": str(building)}), 422, "RULE_FAILED"
    )
    expected_problem(_get(indicator_env, params={"cursor": "bad-cursor"}), 400, "BAD_INPUT")
    expected_problem(
        _get(
            indicator_env,
            params={
                "from_at": "2026-11-01T00:00:00",
                "to_at": "2026-12-01T00:00:00+00:00",
            },
        ),
        400,
        "BAD_INPUT",
    )
    expected_problem(
        _get(
            indicator_env,
            params={
                "from_at": "2026-12-01T00:00:00+00:00",
                "to_at": "2026-11-01T00:00:00+00:00",
            },
        ),
        400,
        "BAD_INPUT",
    )
    expected_problem(_get(indicator_env, params={"history_months": 25}), 400, "BAD_INPUT")

    # 过滤不存在的指标返回空列表
    empty = _get(
        indicator_env,
        params={
            "metric_code": "NO-SUCH",
            "period": "2026-11-01",
            "snapshot_id": snap,
        },
    )
    assert empty.status_code == 200
    assert empty.json()["items"] == []


def test_stored_metrics_are_scoped_by_org_snapshot(indicator_env: IndicatorEnv) -> None:
    # OTHER 组织快照上的指标，对 HQ 不可见
    other_snapshot = _make_snapshot(indicator_env.seeded, "OTHER", indicator_env.cutoff)
    metric_id = uuid.uuid4()
    _run(
        indicator_env.seeded,
        """
        INSERT INTO gov.metric
          (tenant_id, id, snapshot_id, code, definition, period, dimensions,
           numerator, denominator, unit)
        VALUES (:t, :id, :snap, '缺货批次', '其他组织指标', :period, 'org=OTHER', 9, NULL, '批')
        """,
        {
            "t": str(indicator_env.seeded.tenant_id),
            "id": str(metric_id),
            "snap": str(other_snapshot),
            "period": date(2026, 11, 1),
        },
    )
    hq = _get(
        indicator_env,
        params={
            "metric_code": "缺货批次",
            "period": "2026-11-01",
            "snapshot_id": str(indicator_env.snapshot_id),
        },
    )
    assert hq.status_code == 200
    assert hq.json()["items"] == []
    other = _get(
        indicator_env,
        account="other",
        org_code="OTHER",
        params={"metric_code": "缺货批次", "period": "2026-11-01"},
    )
    assert other.status_code == 200
    assert [item["id"] for item in other.json()["items"]] == [str(metric_id)]
    # 通过 compare_id 也不能跨组织引用
    cross = _get(
        indicator_env,
        params={
            "metric_code": "OTIF",
            "period": "2026-11-01",
            "compare_id": str(metric_id),
            "snapshot_id": str(indicator_env.snapshot_id),
        },
    )
    expected_problem(cross, 404, "NOT_VISIBLE")


def test_deleted_or_future_pods_not_counted_and_cutoff_filters(indicator_env: IndicatorEnv) -> None:
    # 在较晚快照截点前仅能看到当时已签收的订单；晚于截点的签收不计入
    early_cutoff = _local(2026, 11, 21, 0)
    early_snapshot = _make_snapshot(indicator_env.seeded, "HQ", early_cutoff.astimezone(UTC))
    # 新增一个签收时间晚于 early_cutoff 的逾期订单，在 early 截点下应为未签收
    env = indicator_env

    order, lines = _insert_order(
        env,
        org_code="HQ",
        order_no="SO-11-LATE",
        customer="CUST-LATE",
        lines=[
            {
                "due_at": _local(2026, 11, 17),
                "qty": "10",
                "pods": [{"qty": "10", "signed_at": _local(2026, 11, 25)}],
            }
        ],
    )
    env.order_ids["SO-11-LATE"] = order
    env.line_ids["SO-11-LATE"] = lines
    response = _get(
        env,
        params={
            "metric_code": "OTIF",
            "period": "2026-11-01",
            "snapshot_id": str(early_snapshot),
        },
    )
    assert response.status_code == 200, response.text
    row = response.json()["items"][0]
    # 早截点下：原 4 单 + 新增晚签收单（在早截点时未签收）= 5 单，仅 1 单按期
    assert row["denominator"] == "5"
    assert row["numerator"] == "1"
    details = {item["order_no"]: item for item in row["denominator_details"]}
    assert details["SO-11-LATE"]["status"] == "unsigned"

    # 使用完整截点快照时，SO-11-LATE 已签收但逾期，仍不计分子且留在分母
    full = _get(
        env,
        params={
            "metric_code": "OTIF",
            "period": "2026-11-01",
            "snapshot_id": str(env.snapshot_id),
        },
    )
    full_row = full.json()["items"][0]
    assert full_row["denominator"] == "5"
    assert full_row["numerator"] == "1"
    full_details = {item["order_no"]: item for item in full_row["denominator_details"]}
    assert full_details["SO-11-LATE"]["status"] == "late"
    # 快照截止后的“未来签收”不能改变早截点重算结果：重复查询一致
    repeat = _get(
        env,
        params={
            "metric_code": "OTIF",
            "period": "2026-11-01",
            "snapshot_id": str(early_snapshot),
        },
    )
    assert repeat.json()["items"][0]["result"] == row["result"]
    assert repeat.json()["items"][0]["digest"] == row["digest"]
