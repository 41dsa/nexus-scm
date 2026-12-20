"""P53 ROI 分析测试。

覆盖：一次性与经常性投入不重复汇总；确认直接节省净额（负值保留）进入 ROI、估算避免
损失独立不影响 ROI；ROI 386/180=114.4%；逐月净现金流首次覆盖投入月份回收期；零投入
ROI 不适用、非正净现金流不显示虚假回收期；兑现率与情景投入试算隔离不写真实台账；
快照汇率折算与缺汇率不完整标记；字段权限、组织隔离、过滤分页与参数校验。
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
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
            "manifest": f"manifest-ro-{snapshot_id.hex[:6]}",
            "archive": f"archive-ro-{snapshot_id.hex[:6]}",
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
def returns_env(app_database: Engine, api_runtime: None) -> dict[str, Any]:
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_org("OTHER")
    for person in ("finance", "limited", "noperm", "other_finance"):
        seeded.create_person(person)
    seeded.grant(
        "finance",
        "HQ",
        "finance_roi",
        ["returns.read"],
        ["amount", "cost", "budget", "gross", "hours", "currency", "*"],
    )
    seeded.grant("limited", "HQ", "roi_qty", ["returns.read"], ["quantity"])
    seeded.grant("noperm", "HQ", "guest", ["session.read"], ["*"])
    seeded.grant(
        "other_finance",
        "OTHER",
        "other_roi",
        ["returns.read"],
        ["amount", "cost", "budget", "gross", "hours", "currency", "*"],
    )
    t = str(seeded.tenant_id)
    hq = str(seeded.orgs["HQ"])
    other = str(seeded.orgs["OTHER"])
    connector_id = uuid.uuid4()
    batch_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO gov.connector
          (tenant_id, id, org_id, source_key, scope_key, secret_ref, schedule, cursor_seq)
        VALUES (:t, :id, :org, 'ERP', 'ro-batch', 'vault://demo/erp', 'daily', 0)
        """,
        {"t": t, "id": str(connector_id), "org": hq},
    )
    _run(
        seeded,
        """
        INSERT INTO gov.batch
          (tenant_id, id, connector_id, checksum, from_seq, to_seq, expected, actual, state)
        VALUES (:t, :id, :conn, 'chk-ro', 1, 10, 10, 10, 'ready')
        """,
        {"t": t, "id": str(batch_id), "conn": str(connector_id)},
    )
    sealed_snapshot = _make_snapshot(
        seeded, "HQ", datetime(2026, 12, 20, 12, 0, tzinfo=UTC), batch_id, sealed=True
    )
    unsealed_snapshot = _make_snapshot(
        seeded, "HQ", datetime(2026, 12, 20, 12, 0, tzinfo=UTC), batch_id, sealed=False
    )
    other_snapshot = _make_snapshot(
        seeded, "OTHER", datetime(2026, 12, 20, 12, 0, tzinfo=UTC), batch_id, sealed=True
    )
    for currency, target, rate, rate_day in (
        ("USD", "CNY", "7.2", "2026-12-20"),
        ("CNY", "USD", "0.14", "2026-12-20"),
    ):
        _run(
            seeded,
            """
            INSERT INTO fin.fx (tenant_id, snapshot_id, currency, target, rate, rate_day)
            VALUES (:t, :snap, :cur, :target, :rate, :day)
            """,
            {
                "t": t,
                "snap": str(sealed_snapshot),
                "cur": currency,
                "target": target,
                "rate": rate,
                "day": rate_day,
            },
        )

    def insert_metric(
        project_id: uuid.UUID,
        project_name: str,
        code: str,
        definition: str,
        period: str,
        amount: str,
        *,
        unit: str = "CNY",
        org_id: str = hq,
        snapshot_for: uuid.UUID | None = None,
    ) -> None:
        dimensions = json.dumps(
            {"org_id": org_id, "project": project_name, "project_id": str(project_id)},
            ensure_ascii=False,
            sort_keys=True,
        )
        _run(
            seeded,
            """
            INSERT INTO gov.metric
              (tenant_id, id, snapshot_id, code, definition, period, dimensions, numerator, unit)
            VALUES (:t, :id, :snap, :code, :definition, CAST(:period AS date),
                    :dimensions, CAST(:numerator AS numeric), :unit)
            ON CONFLICT (tenant_id, snapshot_id, code, definition, period, dimensions)
            DO UPDATE SET numerator = EXCLUDED.numerator, unit = EXCLUDED.unit
            """,
            {
                "t": t,
                "id": str(uuid.uuid4()),
                "snap": str(snapshot_for or sealed_snapshot),
                "code": code,
                "definition": definition,
                "period": period,
                "dimensions": dimensions,
                "numerator": amount,
                "unit": unit,
            },
        )

    def insert_baseline(
        cohort: str,
        *,
        currency: str = "CNY",
        period: str = "2026-09-01",
        org_id: str = hq,
        snapshot_for: uuid.UUID | None = None,
    ) -> uuid.UUID:
        baseline_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO fin.baseline
              (tenant_id, id, org_id, period, cohort, volume, rate, currency, snapshot_id)
            VALUES (:t, :id, :org, CAST(:period AS date), :cohort, 100, 90, :currency, :snap)
            """,
            {
                "t": t,
                "id": str(baseline_id),
                "org": org_id,
                "period": period,
                "cohort": cohort,
                "currency": currency,
                "snap": str(snapshot_for or sealed_snapshot),
            },
        )
        return baseline_id

    def insert_benefit(
        baseline_id: uuid.UUID,
        kind: str,
        *,
        gross: str,
        cost: str = "0",
        residual: str = "0",
        overlap: str = "0",
        currency: str = "CNY",
        conclusion: str = "模拟收益",
    ) -> None:
        _run(
            seeded,
            """
            INSERT INTO fin.benefit
              (tenant_id, id, baseline_id, author_id, kind, cost, residual, overlap,
               gross, hours, currency, conclusion)
            VALUES (:t, :id, :baseline, :author, :kind, :cost, :residual, :overlap,
                    :gross, 0, :currency, :conclusion)
            """,
            {
                "t": t,
                "id": str(uuid.uuid4()),
                "baseline": str(baseline_id),
                "author": str(seeded.people["finance"]),
                "kind": kind,
                "cost": cost,
                "residual": residual,
                "overlap": overlap,
                "gross": gross,
                "currency": currency,
                "conclusion": conclusion,
            },
        )

    # P1 示例项目：150 一次性 + 30 持续 = 180；确认直接 400-14=386；估算 128 独立
    p1 = uuid.uuid4()
    insert_metric(p1, "ROI示例项目", "ROI_INVESTMENT", "one_time", "2026-09-01", "150")
    insert_metric(p1, "ROI示例项目", "ROI_INVESTMENT", "recurring", "2026-09-01", "30")
    insert_metric(p1, "ROI示例项目", "ROI_CASHFLOW", "net_cashflow", "2026-10-01", "80")
    insert_metric(p1, "ROI示例项目", "ROI_CASHFLOW", "net_cashflow", "2026-11-01", "110")
    b1 = insert_baseline("ROI示例项目")
    insert_benefit(b1, "direct", gross="400", cost="14", conclusion="确认直接节省")
    insert_benefit(b1, "estimate", gross="128", cost="0", conclusion="估算避免损失")

    # P2 零投入：投入为零 ROI 不适用；现金流持续为负不显示回收期
    p2 = uuid.uuid4()
    insert_metric(p2, "零投入试点", "ROI_INVESTMENT", "one_time", "2026-09-01", "0")
    insert_metric(p2, "零投入试点", "ROI_CASHFLOW", "net_cashflow", "2026-10-01", "-5")
    insert_metric(p2, "零投入试点", "ROI_CASHFLOW", "net_cashflow", "2026-11-01", "-10")
    b2 = insert_baseline("零投入试点")
    insert_benefit(b2, "direct", gross="20", cost="0", conclusion="零投入确认收益")

    # P3 负现金流：投入 100，累计现金流永不覆盖投入，不显示虚假回收期；项目期为 2026-10
    p3 = uuid.uuid4()
    insert_metric(p3, "负现金流项目", "ROI_INVESTMENT", "recurring", "2026-10-01", "100")
    insert_metric(p3, "负现金流项目", "ROI_CASHFLOW", "net_cashflow", "2026-11-01", "-20")
    insert_metric(p3, "负现金流项目", "ROI_CASHFLOW", "net_cashflow", "2026-12-01", "-30")

    # P4 美元项目：100 USD 投入按 7.2 折 720 CNY，190 USD 直接节省折 1368 CNY
    p4 = uuid.uuid4()
    insert_metric(p4, "美元项目", "ROI_INVESTMENT", "one_time", "2026-09-01", "100", unit="USD")
    insert_metric(p4, "美元项目", "ROI_CASHFLOW", "net_cashflow", "2026-10-01", "100", unit="USD")
    b4 = insert_baseline("美元项目", currency="USD")
    insert_benefit(
        b4, "direct", gross="200", cost="10", currency="USD", conclusion="美元直接节省"
    )

    # P5 缺汇率项目：EUR 无授权汇率，标记不完整且不按 1:1 折算
    p5 = uuid.uuid4()
    insert_metric(p5, "缺汇率项目", "ROI_INVESTMENT", "one_time", "2026-09-01", "50", unit="EUR")

    # P6 负收益项目：直接节省 10-50=-40，负收益不截断为零，ROI 为负
    p6 = uuid.uuid4()
    insert_metric(p6, "负收益项目", "ROI_INVESTMENT", "one_time", "2026-09-01", "100")
    b6 = insert_baseline("负收益项目")
    insert_benefit(b6, "direct", gross="10", cost="50", conclusion="负差额直接节省")

    # OTHER 组织项目
    p_other = uuid.uuid4()
    insert_metric(
        p_other,
        "其他组织项目",
        "ROI_INVESTMENT",
        "one_time",
        "2026-09-01",
        "100",
        org_id=other,
        snapshot_for=other_snapshot,
    )
    return {
        "seeded": seeded,
        "sealed_snapshot": sealed_snapshot,
        "unsealed_snapshot": unsealed_snapshot,
        "other_snapshot": other_snapshot,
        "projects": {
            "p1": p1,
            "p2": p2,
            "p3": p3,
            "p4": p4,
            "p5": p5,
            "p6": p6,
            "other": p_other,
        },
        "insert_metric": insert_metric,
        "insert_baseline": insert_baseline,
        "insert_benefit": insert_benefit,
        "hq": hq,
        "tx": t,
    }


def _get(
    env: dict[str, Any],
    *,
    account: str = "finance",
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
        "/api/returns" + query,
        token=seeded.token(account, org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
    )


def test_returns_roi_payback_zero_negative_cashflow_fx_and_permissions(
    returns_env: dict[str, Any],
) -> None:
    seeded: Seeded = returns_env["seeded"]
    projects = returns_env["projects"]

    resp = _get(returns_env)
    assert resp.status_code == 200, resp.text
    page = resp.json()
    assert page["snapshot_id"] == str(returns_env["sealed_snapshot"])
    assert page["as_of"] == "2026-12-20T12:00:00+00:00"
    items = {item["project_name"]: item for item in page["items"]}
    assert set(items) == {
        "ROI示例项目",
        "零投入试点",
        "负现金流项目",
        "美元项目",
        "缺汇率项目",
        "负收益项目",
    }
    p1 = items["ROI示例项目"]
    assert p1["project_id"] == str(projects["p1"])
    assert p1["investment"] == "180"
    assert p1["one_time_cost"] == "150"
    assert p1["recurring_cost"] == "30"
    assert p1["realized"] == "386"
    assert p1["realized_actual"] == "386"
    assert p1["roi"] == "114.4"
    assert p1["roi_ratio"] == "1.144444"
    assert p1["roi_applicable"] is True
    assert p1["payback_months"] == "2"
    assert p1["payback_applicable"] is True
    assert p1["net_income"] == "206"
    assert p1["estimated_avoided_loss"] == "128"  # 估算独立展示，不进入 ROI 386
    assert p1["direct_benefit_count"] == 1
    assert p1["estimated_benefit_count"] == 1
    assert p1["currency"] == "CNY"
    assert p1["missing_rate"] is False
    assert p1["digest"].startswith("sha256:")
    assert p1["monthly_cashflows"] == [
        {"period": "2026-10-01", "net_cashflow": "80", "cumulative": "-100"},
        {"period": "2026-11-01", "net_cashflow": "110", "cumulative": "10"},
    ]
    scenario = p1["scenario"]
    assert scenario["realization"] == "1"
    assert scenario["investment"] == "180"
    assert scenario["realized"] == "386"
    assert scenario["roi"] == "114.4"
    assert scenario["payback_months"] == "2"
    assert scenario["payback_applicable"] is True
    assert "不改变真实收益台账" in scenario["note"]

    zero = items["零投入试点"]
    assert zero["investment"] == "0"
    assert zero["realized"] == "20"
    assert "roi" not in zero
    assert zero["roi_applicable"] is False
    assert "投入为零" in zero["roi_note"] and "不适用" in zero["roi_note"]
    assert "payback_months" not in zero
    assert zero["payback_applicable"] is False
    assert zero["scenario"]["roi_applicable"] is False
    assert zero["scenario"]["payback_applicable"] is False

    negative_cash = items["负现金流项目"]
    assert negative_cash["investment"] == "100"
    assert negative_cash["roi"] == "-100"
    assert "payback_months" not in negative_cash
    assert negative_cash["payback_applicable"] is False
    assert "未覆盖投入" in negative_cash["payback_note"]
    assert "不显示虚假回收期" in negative_cash["payback_note"]
    assert negative_cash["period"] == "2026-10-01"
    assert negative_cash["monthly_cashflows"][-1]["cumulative"] == "-150"

    usd = items["美元项目"]
    assert usd["investment"] == "720"
    assert usd["realized"] == "1368"
    assert usd["roi"] == "90"
    assert usd["payback_months"] == "1"
    assert usd["currency"] == "CNY"
    assert usd["fx_rate_day"] == "2026-12-20"

    missing = items["缺汇率项目"]
    assert missing["missing_rate"] is True
    assert missing["missing_rate_currencies"] == ["EUR"]
    assert "roi" not in missing
    assert missing["roi_applicable"] is False
    assert "缺少授权汇率" in missing["roi_note"]
    assert "payback_months" not in missing
    assert missing["scenario"]["roi_applicable"] is False

    negative = items["负收益项目"]
    assert negative["investment"] == "100"
    assert negative["realized"] == "-40"  # 负收益不截断为零
    assert negative["roi"] == "-140"
    assert negative["roi_ratio"] == "-1.4"
    assert negative["payback_applicable"] is False
    assert "无逐月净现金流数据" in negative["payback_note"]

    summary = page["summary"]
    assert summary["project_count"] == 6
    assert summary["total_investment"] == "1100"
    assert summary["total_realized"] == "1734"  # 386+20+0+1368+0-40
    assert summary["total_estimated_avoided_loss"] == "128"
    assert summary["total_complete"] is False
    assert summary["roi_applicable"] is False
    assert "roi" not in summary
    assert "缺少授权汇率" in summary["roi_note"]
    assert summary["negative_roi_count"] == 2
    assert summary["payback_applicable_count"] == 2
    assert summary["zero_investment_count"] == 2
    assert summary["missing_rate_count"] == 1
    assert "估算避免损失" in summary["note"]

    # 单项目过滤：组合完整时计算组合 ROI
    single = _get(returns_env, params={"id": str(projects["p1"])}).json()
    assert len(single["items"]) == 1
    assert single["items"][0]["roi"] == "114.4"
    assert single["summary"]["total_investment"] == "180"
    assert single["summary"]["total_realized"] == "386"
    assert single["summary"]["total_complete"] is True
    assert single["summary"]["roi_applicable"] is True
    assert single["summary"]["roi"] == "114.4"

    # 期间过滤、分页、组织隔离与校验
    by_period = _get(returns_env, params={"period": "2026-10-01"}).json()
    assert [item["project_name"] for item in by_period["items"]] == ["负现金流项目"]
    collected: list[str] = []
    cursor: str | None = None
    for _ in range(5):
        params: dict[str, Any] = {"limit": 2}
        if cursor:
            params["cursor"] = cursor
        slice_page = _get(returns_env, params=params).json()
        collected.extend(item["id"] for item in slice_page["items"])
        assert slice_page["summary"]["project_count"] == 6
        cursor = slice_page.get("next_cursor")
        if not cursor:
            break
    assert cursor is None
    assert len(collected) == 6 and len(set(collected)) == 6
    assert "2026-09-01" in _get(returns_env).json()["periods"]
    expected_problem(_get(returns_env, params={"id": str(uuid.uuid4())}), 404, "NOT_VISIBLE")
    expected_problem(_get(returns_env, account="limited"), 403, "DENIED")
    expected_problem(_get(returns_env, account="noperm"), 403, "DENIED")
    assert any(
        row["operation"] == "returns.read" and row["decision"] == "deny"
        for row in seeded.audit_rows()
    )
    other = _get(returns_env, account="other_finance", org_code="OTHER").json()
    assert [item["project_name"] for item in other["items"]] == ["其他组织项目"]
    assert other["snapshot_id"] == str(returns_env["other_snapshot"])
    expected_problem(
        _get(returns_env, params={"snapshot_id": str(returns_env["unsealed_snapshot"])}),
        422,
        "RULE_FAILED",
    )
    expected_problem(
        _get(returns_env, params={"snapshot_id": str(returns_env["other_snapshot"])}),
        404,
        "NOT_VISIBLE",
    )
    expected_problem(_get(returns_env, params={"currency": "cny"}), 400, "BAD_INPUT")
    expected_problem(_get(returns_env, params={"realization": "1.2"}), 400, "BAD_INPUT")
    expected_problem(
        _get(returns_env, params={"scenario_one_time": "-1"}), 400, "BAD_INPUT"
    )
    expected_problem(_get(returns_env, params={"cursor": "bad"}), 400, "BAD_INPUT")
    expected_problem(
        _get(returns_env, params={"from_at": "2026-12-01T00:00:00"}), 400, "BAD_INPUT"
    )
    expected_problem(
        _get(
            returns_env,
            params={
                "from_at": "2026-12-02T00:00:00+00:00",
                "to_at": "2026-12-01T00:00:00+00:00",
            },
        ),
        400,
        "BAD_INPUT",
    )


def test_returns_scenario_isolation_realization_and_investment_override(
    returns_env: dict[str, Any],
) -> None:
    seeded: Seeded = returns_env["seeded"]
    projects = returns_env["projects"]

    def ledger_snapshot() -> tuple[Any, ...]:
        with seeded.engine.begin() as conn:
            conn.execute(
                text("SELECT set_config('app.tenant_id', :tenant, true)"),
                {"tenant": str(seeded.tenant_id)},
            )
            metric_sum = conn.execute(
                text(
                    "SELECT count(*), COALESCE(SUM(numerator), 0) FROM gov.metric "
                    "WHERE tenant_id = :t"
                ),
                {"t": str(seeded.tenant_id)},
            ).one()
            benefit_sum = conn.execute(
                text(
                    "SELECT count(*), COALESCE(SUM(gross), 0), COALESCE(SUM(cost), 0) "
                    "FROM fin.benefit WHERE tenant_id = :t"
                ),
                {"t": str(seeded.tenant_id)},
            ).one()
            baseline_count = conn.execute(
                text("SELECT count(*) FROM fin.baseline WHERE tenant_id = :t"),
                {"t": str(seeded.tenant_id)},
            ).scalar_one()
            return (tuple(metric_sum), tuple(benefit_sum), baseline_count)

    before = ledger_snapshot()
    scenario = _get(
        returns_env,
        params={
            "id": str(projects["p1"]),
            "realization": "0.8",
            "scenario_one_time": "200",
            "scenario_recurring": "10",
        },
    )
    assert scenario.status_code == 200, scenario.text
    body = scenario.json()
    row = body["items"][0]
    # 实际字段与真实台账保持不变
    assert row["investment"] == "180"
    assert row["one_time_cost"] == "150"
    assert row["recurring_cost"] == "30"
    assert row["realized"] == "386"
    assert row["roi"] == "114.4"
    assert row["payback_months"] == "2"
    assert row["realization"] == "0.8"
    # 情景试算独立：兑现率 0.8，投入 200+10=210
    trial = row["scenario"]
    assert trial["realization"] == "0.8"
    assert trial["one_time_cost"] == "200"
    assert trial["recurring_cost"] == "10"
    assert trial["investment"] == "210"
    assert trial["realized"] == "308.8"
    assert trial["roi"] == "47"  # (308.8-210)/210*100=47.047→47.0
    assert trial["roi_applicable"] is True
    assert "payback_months" not in trial
    assert trial["payback_applicable"] is False
    assert "未覆盖投入" in trial["payback_note"]
    assert "不改变真实收益台账" in trial["note"]
    # 查询后数据库真实台账未变化（没有隐藏写入）
    assert ledger_snapshot() == before

    # 仅调整兑现率：实际收益台账与 ROI 不变，情景收益按比例变化
    half = _get(
        returns_env, params={"id": str(projects["p1"]), "realization": "0.5"}
    ).json()["items"][0]
    assert half["realized"] == "386"
    assert half["roi"] == "114.4"
    assert half["scenario"]["realized"] == "193"
    assert half["scenario"]["investment"] == "180"
    assert half["scenario"]["roi"] == "7.2"  # (193-180)/180*100=7.222→7.2
    # 兑现率 1 下正现金流足够回收（80*1 + 110*1）；0.5 下 40+55=95<180 未回收
    assert half["scenario"]["payback_applicable"] is False
    assert "未覆盖投入" in half["scenario"]["payback_note"]

    # 零投入项目：无论兑现率如何 ROI 均不适用，不显示虚假回收期
    zero = _get(
        returns_env, params={"id": str(projects["p2"]), "realization": "0.5"}
    ).json()["items"][0]
    assert zero["realized"] == "20"
    assert "roi" not in zero
    assert zero["roi_applicable"] is False
    assert zero["scenario"]["realized"] == "10"
    assert zero["scenario"]["roi_applicable"] is False
    assert zero["scenario"]["payback_applicable"] is False
    assert ledger_snapshot() == before

    # 币种折算：USD 报告币种使用 CNY->USD 汇率；同币种项目不折算
    usd_report = _get(returns_env, params={"currency": "USD"}).json()
    usd_items = {item["project_name"]: item for item in usd_report["items"]}
    assert usd_items["美元项目"]["investment"] == "100"
    assert usd_items["美元项目"]["realized"] == "190"
    assert usd_items["美元项目"]["roi"] == "90"
    assert usd_items["美元项目"]["currency"] == "USD"
    assert usd_items["ROI示例项目"]["currency"] == "USD"
    assert usd_items["ROI示例项目"]["investment"] == "25.2"
    assert usd_items["ROI示例项目"]["roi"] == "114.4"
    assert ledger_snapshot() == before


def test_returns_negative_benefit_not_clamped_and_estimate_excluded(
    returns_env: dict[str, Any],
) -> None:
    projects = returns_env["projects"]
    insert_benefit = returns_env["insert_benefit"]
    baseline_id = _run(
        returns_env["seeded"],
        "SELECT id FROM fin.baseline WHERE tenant_id = :t AND cohort = 'ROI示例项目' LIMIT 1",
        {"t": str(returns_env["tx"])},
    )
    assert baseline_id is not None
    # 追加一笔估算避免损失：确认直接节省与 ROI 保持不变
    insert_benefit(
        baseline_id,
        "estimate",
        gross="57",
        cost="3.5",
        conclusion="新增估算避免损失",
    )
    row = _get(returns_env, params={"id": str(projects["p1"])}).json()["items"][0]
    assert row["realized"] == "386"
    assert row["roi"] == "114.4"
    assert row["estimated_avoided_loss"] == "181.5"  # 128 + 57 - 3.5
    assert row["estimated_benefit_count"] == 2
    assert row["direct_benefit_count"] == 1

    # 往资产负收益项目追加负项后负值继续保留
    negative_benefit = _get(
        returns_env, params={"id": str(projects["p6"])}
    ).json()["items"][0]
    assert negative_benefit["realized"] == "-40"
    assert negative_benefit["roi"] == "-140"
