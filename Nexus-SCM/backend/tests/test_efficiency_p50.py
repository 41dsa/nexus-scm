"""P50 业务价值 / 效率分析测试。

覆盖：可比任务组基准期与观察期人工/等待时间分开；共同趋势修正前后对比；
单位分钟差乘完成量除 60 折算工时；任务量下降一半但单位耗时不变不产生节省工时；
负改善如实保留不截断为零且不折算现金；非负释放工时登记价值台账；
权限、组织隔离、幂等、过滤分页与参数错误。
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine

from tests.test_identity_audit import Seeded, call, expected_problem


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


def _make_snapshot(
    seeded: Seeded, org_code: str, cutoff: datetime, ready_batch: uuid.UUID, *, sealed: bool
) -> uuid.UUID:
    snapshot_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO gov.snapshot
          (tenant_id, id, org_id, cutoff, definition, manifest, archive, state)
        VALUES (:t, :id, :org, :cutoff, 'v1', :manifest, :archive, 'building')
        """,
        {
            "t": str(seeded.tenant_id),
            "id": str(snapshot_id),
            "org": str(seeded.orgs[org_code]),
            "cutoff": cutoff,
            "manifest": f"manifest-eff-{snapshot_id.hex[:6]}",
            "archive": f"archive-eff-{snapshot_id.hex[:6]}",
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
            {"t": str(seeded.tenant_id), "snap": str(snapshot_id), "batch": str(ready_batch)},
        )
        _run(
            seeded,
            "UPDATE gov.snapshot SET state = 'sealed' WHERE tenant_id = :t AND id = :id",
            {"t": str(seeded.tenant_id), "id": str(snapshot_id)},
        )
    return snapshot_id


@pytest.fixture
def efficiency_env(app_database: Engine, api_runtime: None) -> dict[str, Any]:
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_org("OTHER")
    for person in ("viewer", "operator", "noperm", "other_operator"):
        seeded.create_person(person)
    seeded.grant("viewer", "HQ", "eff_viewer", ["efficiency.read"], ["*"])
    seeded.grant("operator", "HQ", "eff_operator", ["efficiency.read", "efficiency.compare"], ["*"])
    seeded.grant("noperm", "HQ", "guest", ["session.read"], ["*"])
    seeded.grant(
        "other_operator",
        "OTHER",
        "other_eff_operator",
        ["efficiency.read", "efficiency.compare"],
        ["*"],
    )
    t = str(seeded.tenant_id)
    hq = str(seeded.orgs["HQ"])
    connector_id = uuid.uuid4()
    batch_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO gov.connector
          (tenant_id, id, org_id, source_key, scope_key, secret_ref, schedule, cursor_seq)
        VALUES (:t, :id, :org, 'ERP', 'eff-batch', 'vault://demo/erp', 'daily', 0)
        """,
        {"t": t, "id": str(connector_id), "org": hq},
    )
    _run(
        seeded,
        """
        INSERT INTO gov.batch
          (tenant_id, id, connector_id, checksum, from_seq, to_seq, expected, actual, state)
        VALUES (:t, :id, :conn, 'chk-eff', 1, 10, 10, 10, 'ready')
        """,
        {"t": t, "id": str(batch_id), "conn": str(connector_id)},
    )
    cutoff = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    snapshot_id = _make_snapshot(seeded, "HQ", cutoff, batch_id, sealed=True)
    unsealed_id = _make_snapshot(seeded, "HQ", cutoff, batch_id, sealed=False)
    other_snapshot_id = _make_snapshot(seeded, "OTHER", cutoff, batch_id, sealed=True)

    def insert_baseline(
        *,
        org_code: str = "HQ",
        snapshot_for: uuid.UUID | None = None,
        period: date,
        cohort: str,
        volume: str,
        rate: str,
        currency: str = "CNY",
    ) -> uuid.UUID:
        baseline_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO fin.baseline
              (tenant_id, id, org_id, period, cohort, volume, rate, currency, snapshot_id)
            VALUES (:t, :id, :org, :period, :cohort, :volume, :rate, :currency, :snap)
            """,
            {
                "t": t,
                "id": str(baseline_id),
                "org": str(seeded.orgs[org_code]),
                "period": period,
                "cohort": cohort,
                "volume": volume,
                "rate": rate,
                "currency": currency,
                "snap": str(snapshot_for or snapshot_id),
            },
        )
        return baseline_id

    def insert_metric(
        *,
        snapshot_for: uuid.UUID | None = None,
        code: str,
        period: date,
        cohort: str,
        numerator: str,
        denominator: str | None,
        unit: str = "minute",
    ) -> uuid.UUID:
        metric_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO gov.metric
              (tenant_id, id, snapshot_id, code, definition, period, dimensions,
               numerator, denominator, unit)
            VALUES (:t, :id, :snap, :code, 'efficiency-input/v1', :period, :dims,
                    :numerator, :denominator, :unit)
            """,
            {
                "t": t,
                "id": str(metric_id),
                "snap": str(snapshot_for or snapshot_id),
                "code": code,
                "period": period,
                "dims": f"cohort={cohort}",
                "numerator": numerator,
                "denominator": denominator,
                "unit": unit,
            },
        )
        return metric_id

    return {
        "seeded": seeded,
        "snapshot_id": snapshot_id,
        "unsealed_snapshot_id": unsealed_id,
        "other_snapshot_id": other_snapshot_id,
        "insert_baseline": insert_baseline,
        "insert_metric": insert_metric,
    }


def _post(
    env: dict[str, Any],
    body: dict[str, Any],
    *,
    account: str = "operator",
    org_code: str = "HQ",
    key: str | None = None,
) -> httpx.Response:
    seeded: Seeded = env["seeded"]
    return call(
        "POST",
        "/api/efficiency/compare",
        token=seeded.token(account, org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
        headers={"Idempotency-Key": key or f"k-{uuid.uuid4().hex}"},
        json_body=body,
    )


def _get(
    env: dict[str, Any],
    *,
    account: str = "viewer",
    org_code: str = "HQ",
    params: dict[str, Any] | None = None,
) -> httpx.Response:
    seeded: Seeded = env["seeded"]
    query = ""
    if params:
        from urllib.parse import urlencode

        query = "?" + urlencode({key: value for key, value in params.items() if value is not None})
    return call(
        "GET",
        "/api/efficiency" + query,
        token=seeded.token(account, org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
    )


def _compare(
    env: dict[str, Any],
    *,
    cohort: str,
    baseline_period: str = "2026-09-01",
    period: str = "2026-12-01",
    trend: str = "15",
    account: str = "operator",
    org_code: str = "HQ",
    snapshot_id: uuid.UUID | None = None,
    key: str | None = None,
) -> httpx.Response:
    return _post(
        env,
        {
            "snapshot_id": str(snapshot_id or env["snapshot_id"]),
            "cohort": cohort,
            "baseline_period": baseline_period,
            "period": period,
            "trend": trend,
        },
        account=account,
        org_code=org_code,
        key=key,
    )


def _seed_core_cohorts(env: dict[str, Any]) -> dict[str, uuid.UUID]:
    base = env["insert_baseline"]
    metric = env["insert_metric"]
    # 异常分析：基准 90 分/件、100 件；观察 4500 总人工分钟/100 件 = 45 分/件；等待分开 12 -> 8 分/件
    anomaly_base = base(period=date(2026, 9, 1), cohort="异常分析", volume="100", rate="90")
    metric(code="efficiency_wait_minutes", period=date(2026, 9, 1), cohort="异常分析", numerator="1200", denominator="100")
    metric(code="efficiency_manual_minutes", period=date(2026, 12, 1), cohort="异常分析", numerator="4500", denominator="100")
    metric(code="efficiency_wait_minutes", period=date(2026, 12, 1), cohort="异常分析", numerator="800", denominator="100")
    # 边界：任务量下降一半（100 -> 50），单位人工耗时不变 45 分/件
    boundary_base = base(period=date(2026, 9, 1), cohort="边界零节省", volume="100", rate="45")
    metric(code="efficiency_manual_minutes", period=date(2026, 12, 1), cohort="边界零节省", numerator="2250", denominator="50")
    # 负改善：基线 30 分/件，实际 40 分/件
    negative_base = base(period=date(2026, 9, 1), cohort="负改善", volume="100", rate="30")
    metric(code="efficiency_manual_minutes", period=date(2026, 12, 1), cohort="负改善", numerator="4000", denominator="100")
    # 报告生成：用于分页和趋势对照
    report_base = base(period=date(2026, 9, 1), cohort="报告生成", volume="1500", rate="90")
    metric(code="efficiency_wait_minutes", period=date(2026, 9, 1), cohort="报告生成", numerator="7500", denominator="1500")
    metric(code="efficiency_manual_minutes", period=date(2026, 12, 1), cohort="报告生成", numerator="15000", denominator="1500")
    metric(code="efficiency_wait_minutes", period=date(2026, 12, 1), cohort="报告生成", numerator="3000", denominator="1500")
    return {
        "anomaly_base": anomaly_base,
        "boundary_base": boundary_base,
        "negative_base": negative_base,
        "report_base": report_base,
    }


def test_compare_formula_trend_wait_boundary_and_negative(efficiency_env: dict[str, Any]) -> None:
    seeded: Seeded = efficiency_env["seeded"]
    bases = _seed_core_cohorts(efficiency_env)

    # 异常分析：[(90 - 45) - 15] × 100 ÷ 60 = 50 小时；调整前 75 小时
    key = f"cmp-{uuid.uuid4().hex}"
    response = _compare(efficiency_env, cohort="异常分析", trend="15", key=key)
    assert response.status_code == 202, response.text
    job_id = response.json()["job_id"]
    assert _run(
        seeded,
        "SELECT state FROM gov.job WHERE tenant_id = :t AND id = :id",
        {"t": str(seeded.tenant_id), "id": job_id},
    ) == "succeeded"
    replay = _compare(efficiency_env, cohort="异常分析", trend="15", key=key)
    assert replay.status_code == 202
    assert replay.json()["job_id"] == job_id
    changed = _compare(efficiency_env, cohort="异常分析", trend="10", key=key)
    expected_problem(changed, 409, "CONFLICT")

    listed = _get(efficiency_env, params={"cohort": "异常分析"})
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert body["snapshot_id"] == str(efficiency_env["snapshot_id"])
    assert len(body["items"]) == 1
    item = body["items"][0]
    assert item["cohort"] == "异常分析"
    assert item["volume"] == "100"
    assert item["baseline_minutes"] == "90"
    assert item["actual_minutes"] == "45"
    assert item["baseline_wait_minutes"] == "12"
    assert item["actual_wait_minutes"] == "8"
    assert item["trend"] == "15"
    assert item["adjusted_minutes"] == "30"
    assert item["unadjusted_hours"] == "75"
    assert item["adjusted_hours"] == "50"
    assert item["formula"] == "[(90 - 45) - 15] × 100 ÷ 60 = 50 小时"
    assert item["wait_included"] is False
    assert item["cash_conversion"] is False
    assert item["baseline_id"] == str(bases["anomaly_base"])
    assert item["baseline_period"] == "2026-09-01"
    assert item["period"] == "2026-12-01"
    assert item["benefit_id"]
    assert item["digest"].startswith("sha256:")
    assert body["summary"]["row_count"] == 1
    assert body["summary"]["total_adjusted_hours"] == "50"
    assert body["summary"]["total_unadjusted_hours"] == "75"
    assert body["summary"]["total_volume"] == "100"
    assert body["summary"]["negative_rows"] == 0
    assert body["summary"]["cash_conversion"] is False
    assert "不直接折算现金" in body["summary"]["note"]

    # 数据库落盘：指标结果 + 释放工时价值台账
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        metric = conn.execute(
            text(
                "SELECT numerator, denominator, unit, period, dimensions, definition "
                "FROM gov.metric WHERE tenant_id = :t AND code = 'EFFICIENCY_COMPARE' AND id = :id"
            ),
            {"t": str(seeded.tenant_id), "id": item["id"]},
        ).one()
        assert metric[0] == Decimal("50.000000")
        assert metric[1] == Decimal("100.000000")
        assert metric[2] == "hour"
        assert metric[3] == date(2026, 12, 1)
        assert metric[4] == "cohort=异常分析"
        detail = json.loads(metric[5])
        assert detail["cash_conversion"] is False and detail["wait_included"] is False
        benefit = conn.execute(
            text(
                "SELECT baseline_id, kind, hours, currency, gross, cost, residual, overlap "
                "FROM fin.benefit WHERE tenant_id = :t AND id = :id"
            ),
            {"t": str(seeded.tenant_id), "id": item["benefit_id"]},
        ).one()
        assert benefit[0] == bases["anomaly_base"]
        assert benefit[1] == "hours"
        assert benefit[2] == Decimal("50.000000")
        assert benefit[3] == "CNY"
        assert benefit[4:] == (Decimal(0),) * 4
        benefit_count_before = conn.execute(
            text("SELECT count(*) FROM fin.benefit WHERE tenant_id = :t AND kind = 'hours'"),
            {"t": str(seeded.tenant_id)},
        ).scalar_one()
    assert benefit_count_before == 1

    # 边界：任务量下降一半但单位人工耗时不变 -> 0 小时，不产生节省工时
    boundary = _compare(efficiency_env, cohort="边界零节省", trend="0")
    assert boundary.status_code == 202, boundary.text
    boundary_row = _get(efficiency_env, params={"cohort": "边界零节省"}).json()["items"][0]
    assert boundary_row["volume"] == "50"
    assert boundary_row["baseline_minutes"] == "45"
    assert boundary_row["actual_minutes"] == "45"
    assert boundary_row["adjusted_minutes"] == "0"
    assert boundary_row["unadjusted_hours"] == "0"
    assert boundary_row["adjusted_hours"] == "0"
    assert "= 0 小时" in boundary_row["formula"]
    assert "benefit_id" not in boundary_row
    assert "baseline_wait_minutes" not in boundary_row
    assert "actual_wait_minutes" not in boundary_row
    benefit_count_after_zero = _run(
        seeded,
        "SELECT count(*) FROM fin.benefit WHERE tenant_id = :t AND kind = 'hours'",
        {"t": str(seeded.tenant_id)},
    )
    assert benefit_count_after_zero == 1

    # 负改善：如实保留负值，不截断为零，不登记非负工时台账
    negative = _compare(efficiency_env, cohort="负改善", trend="0")
    assert negative.status_code == 202, negative.text
    negative_body = _get(efficiency_env, params={"cohort": "负改善"}).json()
    neg_row = negative_body["items"][0]
    assert neg_row["adjusted_minutes"] == "-10"
    assert neg_row["unadjusted_hours"] == "-16.666667"
    assert neg_row["adjusted_hours"] == "-16.666667"
    assert "benefit_id" not in neg_row
    assert negative_body["summary"]["negative_rows"] == 1
    assert negative_body["summary"]["total_adjusted_hours"] == "-16.666667"
    assert negative_body["summary"]["cash_conversion"] is False
    assert _run(
        seeded,
        "SELECT count(*) FROM fin.benefit WHERE tenant_id = :t AND kind = 'hours'",
        {"t": str(seeded.tenant_id)},
    ) == 1

    # 报告生成：[(90 - 10) - 15] × 1500 ÷ 60 = 1625 小时，调整前 2000 小时
    report = _compare(efficiency_env, cohort="报告生成", trend="15")
    assert report.status_code == 202, report.text
    report_row = _get(efficiency_env, params={"cohort": "报告生成"}).json()["items"][0]
    assert report_row["baseline_minutes"] == "90"
    assert report_row["actual_minutes"] == "10"
    assert report_row["baseline_wait_minutes"] == "5"
    assert report_row["actual_wait_minutes"] == "2"
    assert report_row["adjusted_minutes"] == "65"
    assert report_row["unadjusted_hours"] == "2000"
    assert report_row["adjusted_hours"] == "1625"
    assert report_row["benefit_id"]

    # 缺基线、缺观察指标、分母缺失或为 0、时间顺序错误
    expected_problem(_compare(efficiency_env, cohort="不存在组", trend="0"), 422, "RULE_FAILED")
    efficiency_env["insert_baseline"](
        period=date(2026, 9, 1), cohort="缺观察指标", volume="10", rate="50"
    )
    expected_problem(_compare(efficiency_env, cohort="缺观察指标", trend="0"), 422, "RULE_FAILED")
    efficiency_env["insert_baseline"](
        period=date(2026, 9, 1), cohort="缺完成量", volume="10", rate="50"
    )
    efficiency_env["insert_metric"](
        code="efficiency_manual_minutes",
        period=date(2026, 12, 1),
        cohort="缺完成量",
        numerator="500",
        denominator=None,
    )
    missing_den = expected_problem(
        _compare(efficiency_env, cohort="缺完成量", trend="0"), 422, "RULE_FAILED"
    )
    assert "缺失" in missing_den["message"]
    efficiency_env["insert_baseline"](
        period=date(2026, 9, 1), cohort="零完成量", volume="10", rate="50"
    )
    efficiency_env["insert_metric"](
        code="efficiency_manual_minutes",
        period=date(2026, 12, 1),
        cohort="零完成量",
        numerator="0",
        denominator="0",
    )
    zero_den = expected_problem(
        _compare(efficiency_env, cohort="零完成量", trend="0"), 422, "RULE_FAILED"
    )
    assert "不适用" in zero_den["message"]
    expected_problem(
        _compare(
            efficiency_env,
            cohort="异常分析",
            baseline_period="2026-12-01",
            period="2026-09-01",
            trend="0",
        ),
        422,
        "RULE_FAILED",
    )
    expected_problem(_compare(efficiency_env, cohort="  ", trend="0"), 422, "RULE_FAILED")
    expected_problem(_compare(efficiency_env, cohort="异常分析", trend="abc"), 400, "BAD_INPUT")
    no_key = call(
        "POST",
        "/api/efficiency/compare",
        token=seeded.token("operator", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
        json_body={
            "snapshot_id": str(efficiency_env["snapshot_id"]),
            "cohort": "异常分析",
            "baseline_period": "2026-09-01",
            "period": "2026-12-01",
            "trend": "15",
        },
    )
    expected_problem(no_key, 400, "BAD_INPUT")


def test_efficiency_permissions_org_filters_pagination_and_validation(
    efficiency_env: dict[str, Any],
) -> None:
    _seed_core_cohorts(efficiency_env)
    for cohort, trend in (("异常分析", "15"), ("报告生成", "15")):
        response = _compare(efficiency_env, cohort=cohort, trend=trend)
        assert response.status_code == 202, response.text
    # OTHER 组织独立数据与快照
    other_snap = efficiency_env["other_snapshot_id"]
    efficiency_env["insert_baseline"](
        org_code="OTHER",
        snapshot_for=other_snap,
        period=date(2026, 9, 1),
        cohort="其他组",
        volume="20",
        rate="60",
    )
    efficiency_env["insert_metric"](
        snapshot_for=other_snap,
        code="efficiency_manual_minutes",
        period=date(2026, 12, 1),
        cohort="其他组",
        numerator="600",
        denominator="20",
    )
    other_cmp = _compare(
        efficiency_env,
        cohort="其他组",
        trend="0",
        account="other_operator",
        org_code="OTHER",
        snapshot_id=other_snap,
    )
    assert other_cmp.status_code == 202, other_cmp.text

    listed = _get(efficiency_env, account="viewer")
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert {item["cohort"] for item in body["items"]} == {"异常分析", "报告生成"}
    assert body["summary"]["row_count"] == 2
    assert body["summary"]["total_adjusted_hours"] == "1675"
    assert body["summary"]["total_unadjusted_hours"] == "2075"
    assert body["summary"]["total_volume"] == "1600"

    by_cohort = _get(efficiency_env, params={"cohort": "报告生成"}).json()
    assert [item["cohort"] for item in by_cohort["items"]] == ["报告生成"]
    by_period = _get(efficiency_env, params={"period": "2026-12-01"}).json()
    assert len(by_period["items"]) == 2
    by_id = _get(efficiency_env, params={"id": body["items"][0]["id"]})
    assert [item["id"] for item in by_id.json()["items"]] == [body["items"][0]["id"]]
    expected_problem(_get(efficiency_env, params={"id": str(uuid.uuid4())}), 404, "NOT_VISIBLE")
    by_snapshot = _get(
        efficiency_env, params={"snapshot_id": str(efficiency_env["snapshot_id"])}
    )
    assert len(by_snapshot.json()["items"]) == 2

    # 分页与汇总不受分页影响
    page1 = _get(efficiency_env, params={"limit": 1})
    p1 = page1.json()
    assert len(p1["items"]) == 1
    assert p1["next_cursor"]
    assert p1["summary"]["row_count"] == 2
    page2 = _get(efficiency_env, params={"limit": 1, "cursor": p1["next_cursor"]})
    p2 = page2.json()
    assert len(p2["items"]) == 1
    assert "next_cursor" not in p2
    assert p2["items"][0]["id"] != p1["items"][0]["id"]
    assert p2["summary"]["row_count"] == 2

    other = _get(efficiency_env, account="other_operator", org_code="OTHER")
    assert [item["cohort"] for item in other.json()["items"]] == ["其他组"]
    assert other.json()["summary"]["total_adjusted_hours"] == "10"

    # 权限与参数错误
    expected_problem(_compare(efficiency_env, cohort="异常分析", account="viewer"), 403, "DENIED")
    expected_problem(_get(efficiency_env, account="noperm"), 403, "DENIED")
    expected_problem(
        _compare(
            efficiency_env,
            cohort="异常分析",
            snapshot_id=efficiency_env["unsealed_snapshot_id"],
        ),
        422,
        "RULE_FAILED",
    )
    expected_problem(
        _compare(
            efficiency_env,
            cohort="异常分析",
            snapshot_id=efficiency_env["other_snapshot_id"],
        ),
        404,
        "NOT_VISIBLE",
    )
    expected_problem(
        _get(efficiency_env, params={"snapshot_id": str(efficiency_env["unsealed_snapshot_id"])}),
        422,
        "RULE_FAILED",
    )
    expected_problem(
        _get(efficiency_env, params={"snapshot_id": str(efficiency_env["other_snapshot_id"])}),
        404,
        "NOT_VISIBLE",
    )
    expected_problem(_get(efficiency_env, params={"cursor": "bad"}), 400, "BAD_INPUT")
    expected_problem(
        _get(efficiency_env, params={"from_at": "2026-12-01T00:00:00"}), 400, "BAD_INPUT"
    )
    expected_problem(
        _get(
            efficiency_env,
            params={
                "from_at": "2026-12-02T00:00:00+00:00",
                "to_at": "2026-12-01T00:00:00+00:00",
            },
        ),
        400,
        "BAD_INPUT",
    )
