"""P30 需求预测测试。

覆盖：冻结训练截止日、标记异常订单并从基准样本排除；基准量与情景量同时保留，
修改增幅只更新情景量；新品无样本与全异常样本边界提示类比/人工录入、不输出虚假精度；
人工修订写入独立 manual 行并持久化修改人/理由/时间，版本冲突与幂等；
回测按 WAPE 加权绝对误差且不使用未来样本、实际总量为零不适用；过滤分页/组织隔离/权限。
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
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
            "manifest": f"manifest-fc-{snapshot_id.hex[:6]}",
            "archive": f"archive-fc-{snapshot_id.hex[:6]}",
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
def forecast_env(app_database: Engine, api_runtime: None) -> dict[str, Any]:
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_org("OTHER")
    for person in ("planner", "viewer", "noperm", "other_planner"):
        seeded.create_person(person)
    seeded.grant(
        "planner",
        "HQ",
        "forecast_planner",
        [
            "forecasts.read",
            "forecasts.predict",
            "forecasts.adjust",
            "forecasts.backtest",
            "jobs.read",
        ],
        ["*"],
    )
    seeded.grant("viewer", "HQ", "forecast_viewer", ["forecasts.read"], ["*"])
    seeded.grant("noperm", "HQ", "guest", ["session.read"], ["*"])
    seeded.grant(
        "other_planner",
        "OTHER",
        "other_planner",
        ["forecasts.read", "forecasts.predict", "forecasts.adjust", "forecasts.backtest"],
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
        VALUES (:t, :id, :org, 'ERP', 'fc-batch', 'vault://demo/erp', 'daily', 0)
        """,
        {"t": t, "id": str(connector_id), "org": hq},
    )
    _run(
        seeded,
        """
        INSERT INTO gov.batch
          (tenant_id, id, connector_id, checksum, from_seq, to_seq, expected, actual, state)
        VALUES (:t, :id, :conn, 'chk-fc', 1, 10, 10, 10, 'ready')
        """,
        {"t": t, "id": str(batch_id), "conn": str(connector_id)},
    )
    cutoff = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    snapshot_id = _make_snapshot(seeded, "HQ", cutoff, batch_id, sealed=True)
    unsealed_id = _make_snapshot(seeded, "HQ", cutoff, batch_id, sealed=False)
    other_snapshot_id = _make_snapshot(seeded, "OTHER", cutoff, batch_id, sealed=True)

    def insert_material(code: str, family: str = "电子件") -> uuid.UUID:
        material_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO plan.material (tenant_id, id, code, uom, family, valid_from)
            VALUES (:t, :id, :code, '件', :family, :vf)
            """,
            {
                "t": t,
                "id": str(material_id),
                "code": code,
                "family": family,
                "vf": datetime(2025, 1, 1, tzinfo=UTC),
            },
        )
        return material_id

    def insert_site(org_code: str, code: str) -> uuid.UUID:
        site_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO logi.site (tenant_id, id, org_id, code, kind, zone, calendar)
            VALUES (:t, :id, :org, :code, 'factory', 'Asia/Shanghai', 'factory-5d')
            """,
            {"t": t, "id": str(site_id), "org": str(seeded.orgs[org_code]), "code": code},
        )
        return site_id

    def insert_forecast(
        material_id: uuid.UUID,
        site_id: uuid.UUID,
        *,
        snapshot_for: uuid.UUID | None = None,
        method: str,
        cutoff_day: date,
        period: date,
        qty: str,
        reason: str | None = "模拟记录",
        abnormal: bool = False,
        adjusted_by: uuid.UUID | None = None,
        adjusted_at: datetime | None = None,
    ) -> uuid.UUID:
        forecast_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO plan.forecast
              (tenant_id, id, material_id, site_id, snapshot_id, cutoff, period, qty,
               method, reason, abnormal, adjusted_by, adjusted_at)
            VALUES (:t, :id, :material, :site, :snapshot, :cutoff, :period, :qty,
                    :method, :reason, :abnormal, :adjusted_by, :adjusted_at)
            """,
            {
                "t": t,
                "id": str(forecast_id),
                "material": str(material_id),
                "site": str(site_id),
                "snapshot": str(snapshot_for or snapshot_id),
                "cutoff": cutoff_day,
                "period": period,
                "qty": qty,
                "method": method,
                "reason": reason,
                "abnormal": abnormal,
                "adjusted_by": str(adjusted_by) if adjusted_by else None,
                "adjusted_at": adjusted_at,
            },
        )
        return forecast_id

    material1 = insert_material("MAT-FC-01")
    material_new = insert_material("MAT-FC-NEW")
    material_abn = insert_material("MAT-FC-ABN")
    material_auto = insert_material("MAT-FC-AUTO")
    material_zero = insert_material("MAT-FC-ZERO")
    material_other = insert_material("MAT-FC-OTHER")
    site1 = insert_site("HQ", "SITE-FC-01")
    site_other = insert_site("OTHER", "SITE-FC-OT")

    # M1：10 天实际量，12-16 为显式异常订单 500（reason 含“异常”）
    history_values = [
        (date(2026, 12, 11), "100", "历史实际需求", False),
        (date(2026, 12, 12), "110", "历史实际需求", False),
        (date(2026, 12, 13), "95", "历史实际需求", False),
        (date(2026, 12, 14), "120", "历史实际需求", False),
        (date(2026, 12, 15), "105", "历史实际需求", False),
        (date(2026, 12, 16), "500", "异常订单：促销大单", True),
        (date(2026, 12, 17), "115", "历史实际需求", False),
        (date(2026, 12, 18), "108", "历史实际需求", False),
        (date(2026, 12, 19), "112", "历史实际需求", False),
        (date(2026, 12, 20), "118", "历史实际需求", False),
    ]
    actual_ids: dict[date, uuid.UUID] = {}
    for period, qty, reason, abnormal in history_values:
        actual_ids[period] = insert_forecast(
            material1,
            site1,
            method="actual",
            cutoff_day=period - timedelta(days=1),
            period=period,
            qty=qty,
            reason=reason,
            abnormal=abnormal,
        )
    # 历史基线预测（用于回测）：预测期 12-17..12-20，训练截止 12-16
    for period, qty in (
        (date(2026, 12, 17), "110"),
        (date(2026, 12, 18), "105"),
        (date(2026, 12, 19), "110"),
        (date(2026, 12, 20), "115"),
    ):
        insert_forecast(
            material1,
            site1,
            method="baseline",
            cutoff_day=date(2026, 12, 16),
            period=period,
            qty=qty,
            reason="移动平均基线回测样本",
        )
    # 未来期样本（回测截止 12-20 时不得纳入）：预测期 12-21、实际期 12-21
    insert_forecast(
        material1,
        site1,
        method="baseline",
        cutoff_day=date(2026, 12, 20),
        period=date(2026, 12, 21),
        qty="999",
        reason="未来期基线样本",
    )
    insert_forecast(
        material1,
        site1,
        method="actual",
        cutoff_day=date(2026, 12, 20),
        period=date(2026, 12, 21),
        qty="200",
        reason="未来期实际样本",
    )
    # 未来训练截止的 scenario 行：回测截止 12-18 时同时因截止日与预测期被排除
    insert_forecast(
        material1,
        site1,
        method="scenario",
        cutoff_day=date(2026, 12, 19),
        period=date(2026, 12, 20),
        qty="1",
        reason="未来训练截止样本",
    )
    # M_auto：无显式异常理由但含离群 500，将自动标记并排除
    for offset, qty in enumerate(("100", "100", "100", "100", "500")):
        insert_forecast(
            material_auto,
            site1,
            method="actual",
            cutoff_day=date(2026, 12, 15) + timedelta(days=offset),
            period=date(2026, 12, 16) + timedelta(days=offset),
            qty=qty,
            reason="历史实际需求",
        )
    # M_abn：仅一条显式异常实际量
    insert_forecast(
        material_abn,
        site1,
        method="actual",
        cutoff_day=date(2026, 12, 18),
        period=date(2026, 12, 19),
        qty="50",
        reason="异常订单：渠道压货",
        abnormal=True,
    )
    # M_zero：实际量为 0，用于回测分母为零不适用
    insert_forecast(
        material_zero,
        site1,
        method="actual",
        cutoff_day=date(2026, 12, 19),
        period=date(2026, 12, 20),
        qty="0",
        reason="历史实际需求",
    )
    insert_forecast(
        material_zero,
        site1,
        method="manual",
        cutoff_day=date(2026, 12, 18),
        period=date(2026, 12, 20),
        qty="5",
        reason="人工修订样本",
        adjusted_by=seeded.people["planner"],
        adjusted_at=datetime(2026, 12, 18, tzinfo=UTC),
    )
    # 其他组织预测数据
    insert_forecast(
        material_other,
        site_other,
        snapshot_for=other_snapshot_id,
        method="actual",
        cutoff_day=date(2026, 12, 19),
        period=date(2026, 12, 20),
        qty="7",
        reason="其他组织实际",
    )
    return {
        "seeded": seeded,
        "snapshot_id": snapshot_id,
        "unsealed_snapshot_id": unsealed_id,
        "other_snapshot_id": other_snapshot_id,
        "materials": {
            "m1": material1,
            "new": material_new,
            "abn": material_abn,
            "auto": material_auto,
            "zero": material_zero,
            "other": material_other,
        },
        "sites": {"s1": site1, "other": site_other},
        "actual_ids": actual_ids,
    }


def _post(
    env: dict[str, Any],
    path: str,
    body: dict[str, Any],
    *,
    account: str = "planner",
    org_code: str = "HQ",
    key: str | None = None,
) -> httpx.Response:
    seeded: Seeded = env["seeded"]
    return call(
        "POST",
        path,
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
        "/api/forecasts" + query,
        token=seeded.token(account, org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
    )


def _job(env: dict[str, Any], job_id: str, *, account: str = "planner") -> dict[str, Any]:
    seeded: Seeded = env["seeded"]
    resp = call(
        "GET",
        f"/api/jobs/{job_id}",
        token=seeded.token(account, org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_predict_preserves_baseline_scenario_marks_anomalies_and_new_product(
    forecast_env: dict[str, Any],
) -> None:
    seeded: Seeded = forecast_env["seeded"]
    materials = forecast_env["materials"]
    snapshot_id = str(forecast_env["snapshot_id"])
    payload = {
        "snapshot_id": snapshot_id,
        "material_id": str(materials["m1"]),
        "site_id": str(forecast_env["sites"]["s1"]),
        "history_days": 10,
        "growth": "10",
    }
    expected_problem(
        _post(forecast_env, "/api/forecasts/predict", payload, account="viewer"), 403, "DENIED"
    )
    unsealed_payload = {**payload, "snapshot_id": str(forecast_env["unsealed_snapshot_id"])}
    expected_problem(
        _post(forecast_env, "/api/forecasts/predict", unsealed_payload), 422, "RULE_FAILED"
    )
    other_snapshot_payload = {**payload, "snapshot_id": str(forecast_env["other_snapshot_id"])}
    expected_problem(
        _post(forecast_env, "/api/forecasts/predict", other_snapshot_payload), 404, "NOT_VISIBLE"
    )
    expected_problem(
        _post(
            forecast_env,
            "/api/forecasts/predict",
            {**payload, "site_id": str(forecast_env["sites"]["other"])},
        ),
        404,
        "NOT_VISIBLE",
    )
    expected_problem(
        _post(forecast_env, "/api/forecasts/predict", {**payload, "growth": "-200"}),
        422,
        "RULE_FAILED",
    )
    no_key = call(
        "POST",
        "/api/forecasts/predict",
        token=seeded.token("planner", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
        json_body=payload,
    )
    expected_problem(no_key, 400, "BAD_INPUT")

    key = f"predict-{uuid.uuid4().hex}"
    predicted = _post(forecast_env, "/api/forecasts/predict", payload, key=key)
    assert predicted.status_code == 202, predicted.text
    job_id = predicted.json()["job_id"]
    job = _job(forecast_env, job_id)
    assert job["state"] == "succeeded"
    assert len(job["result_ids"]) == 14

    listed = _get(
        forecast_env,
        params={"material_id": str(materials["m1"]), "site_id": str(forecast_env["sites"]["s1"])},
    )
    assert listed.status_code == 200, listed.text
    page = listed.json()
    by_method: dict[str, list[dict[str, Any]]] = {}
    for item in page["items"]:
        by_method.setdefault(item["method"], []).append(item)
    baseline_rows = [
        row for row in by_method["baseline"] if row["period"] >= "2026-12-21"
    ]
    scenario_rows = [
        row for row in by_method["scenario"] if row["period"] >= "2026-12-21"
    ]
    assert len(baseline_rows) == 7
    assert len(scenario_rows) == 7
    first_baseline_ver = next(
        row["row_ver"] for row in baseline_rows if row["period"] == "2026-12-21"
    )
    assert sorted(row["period"] for row in baseline_rows) == [
        f"2026-12-{day:02d}" for day in range(21, 28)
    ]
    for row in baseline_rows:
        assert row["qty"] == "109.222222"  # (983 / 9)，500 异常订单被排除
        assert row["cutoff"] == "2026-12-20"
        assert row["snapshot_id"] == snapshot_id
        assert row["abnormal"] is False
        assert "异常订单已标记并排除：2026-12-16" in row["reason"]
        assert row["digest"].startswith("sha256:")
    for row in scenario_rows:
        assert row["qty"] == "120.144444"
        assert row["cutoff"] == "2026-12-20"
        assert "10%" in row["reason"]
        assert "同时保留基准量与情景量" in row["reason"]
    actual_rows = {
        row["period"]: row for row in page["items"] if row["method"] == "actual"
    }
    assert actual_rows["2026-12-16"]["abnormal"] is True
    assert actual_rows["2026-12-16"]["qty"] == "500"
    assert actual_rows["2026-12-15"]["abnormal"] is False
    assert actual_rows["2026-12-21"]["abnormal"] is False
    assert any(row["operation"] == "forecasts.predict" for row in seeded.audit_rows())

    # 修改增幅：基准量保留，情景量更新
    changed = _post(
        forecast_env,
        "/api/forecasts/predict",
        {**payload, "growth": "20"},
    )
    assert changed.status_code == 202, changed.text
    assert _job(forecast_env, changed.json()["job_id"])["state"] == "succeeded"
    after = _get(
        forecast_env,
        params={"material_id": str(materials["m1"]), "site_id": str(forecast_env["sites"]["s1"])},
    ).json()
    baseline_after = {row["period"]: row for row in after["items"] if row["method"] == "baseline"}
    scenario_after = {row["period"]: row for row in after["items"] if row["method"] == "scenario"}
    assert baseline_after["2026-12-21"]["qty"] == "109.222222"
    assert baseline_after["2026-12-21"]["row_ver"] == first_baseline_ver
    assert scenario_after["2026-12-21"]["qty"] == "131.066666"
    assert scenario_after["2026-12-21"]["row_ver"] == 2
    assert baseline_after["2026-12-27"]["qty"] == "109.222222"
    assert scenario_after["2026-12-27"]["qty"] == "131.066666"

    # 幂等回放与异载荷冲突
    replay = _post(forecast_env, "/api/forecasts/predict", payload, key=key)
    assert replay.status_code == 202
    assert replay.json()["job_id"] == job_id
    expected_problem(
        _post(forecast_env, "/api/forecasts/predict", {**payload, "growth": "5"}, key=key),
        409,
        "CONFLICT",
    )

    # 自动离群标记与排除：100,100,100,100,500 → 500 异常，基准 = 100
    auto_payload = {
        "snapshot_id": snapshot_id,
        "material_id": str(materials["auto"]),
        "site_id": str(forecast_env["sites"]["s1"]),
        "history_days": 5,
        "growth": "0",
    }
    auto_resp = _post(forecast_env, "/api/forecasts/predict", auto_payload)
    assert auto_resp.status_code == 202, auto_resp.text
    auto_page = _get(
        forecast_env,
        params={"material_id": str(materials["auto"]), "site_id": str(forecast_env["sites"]["s1"])},
    ).json()
    auto_actual = {
        row["period"]: row for row in auto_page["items"] if row["method"] == "actual"
    }
    assert auto_actual["2026-12-20"]["abnormal"] is True  # 500 > 2×中位数 100 自动标记
    assert auto_actual["2026-12-19"]["abnormal"] is False
    auto_baseline = [row for row in auto_page["items"] if row["method"] == "baseline"]
    assert all(row["qty"] == "100" for row in auto_baseline)
    auto_scenario = [row for row in auto_page["items"] if row["method"] == "scenario"]
    assert all(row["qty"] == "100" for row in auto_scenario)

    # 新品无样本与窗口内全异常：拒绝且不输出虚假精度
    new_payload = {
        "snapshot_id": snapshot_id,
        "material_id": str(materials["new"]),
        "site_id": str(forecast_env["sites"]["s1"]),
        "history_days": 7,
        "growth": "10",
    }
    new_resp = _post(forecast_env, "/api/forecasts/predict", new_payload)
    body = expected_problem(new_resp, 422, "RULE_FAILED")
    assert "新品无历史样本" in body["message"]
    assert "类比" in body["message"] and "人工录入" in body["message"]
    assert "不输出虚假精度" in body["message"]
    assert (
        _get(
            forecast_env,
            params={"material_id": str(materials["new"]), "site_id": str(forecast_env["sites"]["s1"])},
        ).json()["items"]
        == []
    )
    abn_payload = {**new_payload, "material_id": str(materials["abn"])}
    abn_body = expected_problem(
        _post(forecast_env, "/api/forecasts/predict", abn_payload), 422, "RULE_FAILED"
    )
    assert "均为异常订单" in abn_body["message"]
    assert "不输出虚假精度" in abn_body["message"]


def test_adjust_preserves_baseline_records_modifier_reason_and_conflict(
    forecast_env: dict[str, Any],
) -> None:
    seeded: Seeded = forecast_env["seeded"]
    materials = forecast_env["materials"]
    site1 = str(forecast_env["sites"]["s1"])
    snapshot_id = str(forecast_env["snapshot_id"])
    predicted = _post(
        forecast_env,
        "/api/forecasts/predict",
        {
            "snapshot_id": snapshot_id,
            "material_id": str(materials["m1"]),
            "site_id": site1,
            "history_days": 10,
            "growth": "10",
        },
    )
    assert predicted.status_code == 202, predicted.text
    rows = _get(
        forecast_env,
        params={
            "material_id": str(materials["m1"]),
            "site_id": site1,
            "period": "2026-12-21",
        },
    ).json()["items"]
    baseline = next(row for row in rows if row["method"] == "baseline")
    scenario = next(row for row in rows if row["method"] == "scenario")
    actual_row = next(
        row
        for row in _get(
            forecast_env,
            params={"material_id": str(materials["m1"]), "site_id": site1, "method": "actual"},
        ).json()["items"]
        if row["period"] == "2026-12-20"
    )
    payload = {
        "id": baseline["id"],
        "expected_version": baseline["row_ver"],
        "qty": "130",
        "reason": "客户追加订单",
    }
    expected_problem(
        _post(forecast_env, "/api/forecasts/adjust", payload, account="viewer"), 403, "DENIED"
    )
    expected_problem(
        _post(
            forecast_env,
            "/api/forecasts/adjust",
            {**payload, "id": str(uuid.uuid4())},
        ),
        404,
        "NOT_VISIBLE",
    )
    expected_problem(
        _post(
            forecast_env,
            "/api/forecasts/adjust",
            {**payload, "id": actual_row["id"], "expected_version": actual_row["row_ver"]},
        ),
        422,
        "RULE_FAILED",
    )
    expected_problem(
        _post(
            forecast_env,
            "/api/forecasts/adjust",
            payload,
            account="other_planner",
            org_code="OTHER",
        ),
        404,
        "NOT_VISIBLE",
    )
    expected_problem(
        _post(forecast_env, "/api/forecasts/adjust", {**payload, "expected_version": 99}),
        409,
        "CONFLICT",
    )
    no_key = call(
        "POST",
        "/api/forecasts/adjust",
        token=seeded.token("planner", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
        json_body=payload,
    )
    expected_problem(no_key, 400, "BAD_INPUT")

    key = f"adjust-{uuid.uuid4().hex}"
    adjusted = _post(forecast_env, "/api/forecasts/adjust", payload, key=key)
    assert adjusted.status_code == 200, adjusted.text
    body = adjusted.json()
    assert body["state"] == "updated"
    assert body["row_ver"] == 1
    manual_id = body["id"]
    assert manual_id != baseline["id"]

    after = _get(
        forecast_env,
        params={
            "material_id": str(materials["m1"]),
            "site_id": site1,
            "period": "2026-12-21",
        },
    ).json()["items"]
    base_after = next(row for row in after if row["method"] == "baseline")
    scen_after = next(row for row in after if row["method"] == "scenario")
    manual_after = next(row for row in after if row["method"] == "manual")
    assert base_after["qty"] == "109.222222"
    assert base_after["row_ver"] == baseline["row_ver"]
    assert base_after["id"] == baseline["id"]
    assert scen_after["qty"] == scenario["qty"]
    assert manual_after["id"] == manual_id
    assert manual_after["qty"] == "130"
    assert manual_after["reason"] == "客户追加订单"
    assert manual_after["adjusted_by"] == str(seeded.people["planner"])
    assert manual_after["adjusted_at"] is not None
    assert manual_after["cutoff"] == "2026-12-20"
    assert manual_after["snapshot_id"] == snapshot_id
    audit_rows = [
        row
        for row in seeded.audit_rows()
        if row["operation"] == "forecasts.adjust" and row["decision"] == "allow"
    ]
    assert any(
        row["actor_id"] == str(seeded.people["planner"]) and "客户追加订单" in row["reason"]
        for row in audit_rows
    )
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        db_row = conn.execute(
            text(
                "SELECT adjusted_by, reason, method, qty FROM plan.forecast "
                "WHERE tenant_id = :t AND id = :id"
            ),
            {"t": str(seeded.tenant_id), "id": manual_id},
        ).one()
        assert db_row[0] == seeded.people["planner"]
        assert db_row[1] == "客户追加订单"
        assert db_row[2] == "manual"
        assert db_row[3] == Decimal("130.000000")

    # 再次修订基准行：更新已有 manual 行而非覆盖基准行
    second = _post(
        forecast_env,
        "/api/forecasts/adjust",
        {**payload, "qty": "140", "reason": "客户二次追加"},
    )
    assert second.status_code == 200, second.text
    assert second.json()["id"] == manual_id
    assert second.json()["row_ver"] == 2
    # 直接修订 manual 行
    third = _post(
        forecast_env,
        "/api/forecasts/adjust",
        {
            "id": manual_id,
            "expected_version": 2,
            "qty": "150",
            "reason": "人工微调",
        },
    )
    assert third.status_code == 200, third.text
    assert third.json()["id"] == manual_id
    assert third.json()["row_ver"] == 3
    # 版本冲突：使用过期版本
    expected_problem(
        _post(
            forecast_env,
            "/api/forecasts/adjust",
            {"id": manual_id, "expected_version": 1, "qty": "160", "reason": "过期版本"},
        ),
        409,
        "CONFLICT",
    )
    # 幂等同键回放与异载荷冲突
    replay = _post(forecast_env, "/api/forecasts/adjust", payload, key=key)
    assert replay.status_code == 200
    assert replay.json()["id"] == manual_id
    expected_problem(
        _post(
            forecast_env,
            "/api/forecasts/adjust",
            {**payload, "qty": "131"},
            key=key,
        ),
        409,
        "CONFLICT",
    )
    final_items = _get(
        forecast_env,
        params={
            "material_id": str(materials["m1"]),
            "site_id": site1,
            "period": "2026-12-21",
        },
    ).json()["items"]
    assert next(row for row in final_items if row["method"] == "baseline")["qty"] == "109.222222"
    final_manual = next(row for row in final_items if row["method"] == "manual")
    assert final_manual["qty"] == "150"
    assert final_manual["reason"] == "人工微调"
    assert final_manual["row_ver"] == 3


def test_backtest_wape_no_future_samples_not_applicable_and_listing(
    forecast_env: dict[str, Any],
) -> None:
    seeded: Seeded = forecast_env["seeded"]
    materials = forecast_env["materials"]
    site1 = str(forecast_env["sites"]["s1"])
    snapshot_id = str(forecast_env["snapshot_id"])

    expected_problem(
        _post(
            forecast_env,
            "/api/forecasts/backtest",
            {"snapshot_id": snapshot_id, "model": "actual", "cutoff": "2026-12-20"},
        ),
        422,
        "RULE_FAILED",
    )
    expected_problem(
        _post(
            forecast_env,
            "/api/forecasts/backtest",
            {"snapshot_id": str(forecast_env["unsealed_snapshot_id"]), "model": "baseline", "cutoff": "2026-12-20"},
        ),
        422,
        "RULE_FAILED",
    )
    expected_problem(
        _post(
            forecast_env,
            "/api/forecasts/backtest",
            {"snapshot_id": str(forecast_env["other_snapshot_id"]), "model": "baseline", "cutoff": "2026-12-20"},
        ),
        404,
        "NOT_VISIBLE",
    )
    expected_problem(
        _post(
            forecast_env,
            "/api/forecasts/backtest",
            {"snapshot_id": snapshot_id, "model": "baseline", "cutoff": "2026-12-20"},
            account="viewer",
        ),
        403,
        "DENIED",
    )
    no_key = call(
        "POST",
        "/api/forecasts/backtest",
        token=seeded.token("planner", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
        json_body={"snapshot_id": snapshot_id, "model": "baseline", "cutoff": "2026-12-20"},
    )
    expected_problem(no_key, 400, "BAD_INPUT")

    key = f"backtest-{uuid.uuid4().hex}"
    body = {"snapshot_id": snapshot_id, "model": "baseline", "cutoff": "2026-12-20"}
    backtested = _post(forecast_env, "/api/forecasts/backtest", body, key=key)
    assert backtested.status_code == 202, backtested.text
    job_id = backtested.json()["job_id"]
    job = _job(forecast_env, job_id)
    assert job["state"] == "succeeded"
    assert len(job["result_ids"]) == 4  # 12-17..12-20，未来期 12-21 未纳入

    baseline_rows = _get(
        forecast_env,
        params={"method": "baseline", "material_id": str(materials["m1"]), "site_id": site1},
    ).json()
    by_period = {row["period"]: row for row in baseline_rows["items"]}
    assert by_period["2026-12-17"]["error_rate"] == "0.043478"  # 5/115
    assert by_period["2026-12-18"]["error_rate"] == "0.027778"  # 3/108
    assert by_period["2026-12-19"]["error_rate"] == "0.017857"  # 2/112
    assert by_period["2026-12-20"]["error_rate"] == "0.025424"  # 3/118
    assert "error_rate" not in by_period["2026-12-21"]  # 未来期未回测
    backtests = baseline_rows["backtests"]
    latest = next(
        entry
        for entry in backtests
        if entry["model"] == "baseline" and entry["cutoff"] == "2026-12-20"
    )
    assert latest["wape"] == "0.028698"  # 13 / 453
    assert latest["abs_error_total"] == "13"
    assert latest["actual_total"] == "453"
    assert latest["sample_count"] == 4
    assert latest["note"] == "ok"

    # 更早截止日 12-18：只使用 12-17 与 12-18 两个样本，不使用未来样本
    early = _post(
        forecast_env,
        "/api/forecasts/backtest",
        {"snapshot_id": snapshot_id, "model": "baseline", "cutoff": "2026-12-18"},
    )
    assert early.status_code == 202, early.text
    early_job = _job(forecast_env, early.json()["job_id"])
    assert early_job["state"] == "succeeded"
    assert len(early_job["result_ids"]) == 2
    early_backtests = _get(forecast_env, params={"method": "baseline"}).json()["backtests"]
    early_entry = next(
        entry
        for entry in early_backtests
        if entry["model"] == "baseline" and entry["cutoff"] == "2026-12-18"
    )
    assert early_entry["abs_error_total"] == "8"
    assert early_entry["actual_total"] == "223"
    assert early_entry["sample_count"] == 2
    assert early_entry["wape"] == "0.035874"  # 8 / 223

    # 未来训练截止的 scenario 行（cutoff 12-19 / 预测期 12-20）在截止 12-18 时排除 -> 无样本失败
    leak = _post(
        forecast_env,
        "/api/forecasts/backtest",
        {"snapshot_id": snapshot_id, "model": "scenario", "cutoff": "2026-12-18"},
    )
    assert leak.status_code == 202, leak.text
    leak_job = _job(forecast_env, leak.json()["job_id"])
    assert leak_job["state"] == "failed"
    assert leak_job["error"]["code"] == "NO_SAMPLES"
    # 截止 12-20 时该 scenario 样本合法纳入
    valid_scenario = _post(
        forecast_env,
        "/api/forecasts/backtest",
        {"snapshot_id": snapshot_id, "model": "scenario", "cutoff": "2026-12-20"},
    )
    assert valid_scenario.status_code == 202
    valid_job = _job(forecast_env, valid_scenario.json()["job_id"])
    assert valid_job["state"] == "succeeded"
    assert len(valid_job["result_ids"]) == 1
    scenario_entry = next(
        entry
        for entry in _get(forecast_env, params={"method": "scenario"}).json()["backtests"]
        if entry["model"] == "scenario" and entry["cutoff"] == "2026-12-20"
    )
    assert scenario_entry["sample_count"] == 1
    assert scenario_entry["abs_error_total"] == "117"
    assert scenario_entry["actual_total"] == "118"

    # 实际总量为零：WAPE 不适用，不输出虚假精度
    zero = _post(
        forecast_env,
        "/api/forecasts/backtest",
        {"snapshot_id": snapshot_id, "model": "manual", "cutoff": "2026-12-20"},
    )
    assert zero.status_code == 202, zero.text
    zero_job = _job(forecast_env, zero.json()["job_id"])
    assert zero_job["state"] == "succeeded"
    zero_manual = _get(
        forecast_env,
        params={"method": "manual", "material_id": str(materials["zero"])},
    ).json()
    zero_row = zero_manual["items"][0]
    assert "error_rate" not in zero_row
    assert "不适用" in zero_row["error_note"]
    zero_entry = next(
        entry
        for entry in zero_manual["backtests"]
        if entry["model"] == "manual" and entry["cutoff"] == "2026-12-20"
    )
    assert zero_entry["note"] == "not_applicable"
    assert "wape" not in zero_entry
    assert zero_entry["abs_error_total"] == "5"
    assert zero_entry["actual_total"] == "0"
    assert zero_entry["sample_count"] == 1
    # 幂等同键回放
    replay = _post(forecast_env, "/api/forecasts/backtest", body, key=key)
    assert replay.status_code == 202
    assert replay.json()["job_id"] == job_id
    assert any(row["operation"] == "forecasts.backtest" for row in seeded.audit_rows())

    # GET /forecasts 过滤分页、组织隔离与参数校验
    full = _get(forecast_env).json()
    assert full["snapshot_id"] == snapshot_id
    assert full["summary"]["row_count"] == len(full["items"])
    assert full["summary"]["actual_count"] >= 10
    assert full["summary"]["anomaly_count"] >= 2
    assert full["summary"]["manual_count"] >= 1
    assert {item["code"] for item in full["materials"]} >= {"MAT-FC-01", "MAT-FC-ZERO"}
    assert {item["code"] for item in full["sites"]} == {"SITE-FC-01"}
    assert all(item["id"] != str(materials["other"]) for item in full["items"])
    assert any(item["abnormal"] is True for item in full["items"])

    # 游标分页顺序稳定不重不漏
    collected: list[str] = []
    cursor: str | None = None
    for _ in range(10):
        params: dict[str, Any] = {"limit": 5}
        if cursor:
            params["cursor"] = cursor
        page = _get(forecast_env, params=params).json()
        collected.extend(item["id"] for item in page["items"])
        assert page["summary"]["row_count"] == full["summary"]["row_count"]
        cursor = page.get("next_cursor")
        if not cursor:
            break
    assert cursor is None
    assert collected == [item["id"] for item in full["items"]]

    by_material = _get(
        forecast_env,
        params={"material_id": str(materials["m1"]), "site_id": site1, "method": "actual"},
    ).json()
    assert {item["period"] for item in by_material["items"]} == {
        f"2026-12-{day:02d}" for day in range(11, 22)
    }
    by_period = _get(forecast_env, params={"period": "2026-12"}).json()
    assert len(by_period["items"]) == len(full["items"])
    date_period = _get(forecast_env, params={"period": "2026-12-20"}).json()
    assert all(item["period"] == "2026-12-20" for item in date_period["items"])
    time_filtered = _get(
        forecast_env,
        params={
            "from_at": "2026-12-20T00:00:00+00:00",
            "to_at": "2026-12-21T00:00:00+00:00",
        },
    ).json()
    assert {item["period"] for item in time_filtered["items"]} == {"2026-12-20", "2026-12-21"}
    expected_problem(
        _get(forecast_env, params={"id": str(uuid.uuid4())}), 404, "NOT_VISIBLE"
    )
    expected_problem(_get(forecast_env, account="noperm"), 403, "DENIED")
    expected_problem(
        _get(forecast_env, params={"snapshot_id": str(forecast_env["unsealed_snapshot_id"])}),
        422,
        "RULE_FAILED",
    )
    expected_problem(
        _get(forecast_env, params={"snapshot_id": str(forecast_env["other_snapshot_id"])}),
        404,
        "NOT_VISIBLE",
    )
    expected_problem(_get(forecast_env, params={"period": "bad"}), 400, "BAD_INPUT")
    expected_problem(_get(forecast_env, params={"cursor": "bad"}), 400, "BAD_INPUT")
    expected_problem(
        _get(forecast_env, params={"from_at": "2026-12-01T00:00:00"}), 400, "BAD_INPUT"
    )
    expected_problem(
        _get(
            forecast_env,
            params={
                "from_at": "2026-12-02T00:00:00+00:00",
                "to_at": "2026-12-01T00:00:00+00:00",
            },
        ),
        400,
        "BAD_INPUT",
    )
    other = _get(forecast_env, account="other_planner", org_code="OTHER").json()
    assert [item["material_id"] for item in other["items"]] == [str(materials["other"])]
    assert other["snapshot_id"] == str(forecast_env["other_snapshot_id"])
    assert {item["code"] for item in other["sites"]} == {"SITE-FC-OT"}
