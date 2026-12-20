"""P02 管理驾驶舱测试。

覆盖：同一锁定快照下卡片口径与快照号一致、OTIF 到期订单全部行按时足量、严重风险
下钻事件去重数与卡片一致、同一未交订单行被多风险引用按数量并集只计一次敞口、
7/30 天趋势重分桶且期末存量一致、集团组织树汇总与组织隔离、刷新发布指针与
gov.metric 落库、幂等与参数校验。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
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
            "manifest": f"manifest-db-{snapshot_id.hex[:6]}",
            "archive": f"archive-db-{snapshot_id.hex[:6]}",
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
def dashboard_env(app_database: Engine, api_runtime: None) -> dict[str, Any]:
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_org("CHILD")
    seeded.create_org("OTHER")
    for person in ("viewer", "operator", "noperm", "other_viewer"):
        seeded.create_person(person)
    seeded.grant("viewer", "HQ", "dash_viewer", ["dashboard.read"], ["*"])
    seeded.grant(
        "operator", "HQ", "dash_operator", ["dashboard.read", "dashboard.refresh", "jobs.read"], ["*"]
    )
    seeded.grant("noperm", "HQ", "guest", ["session.read"], ["*"])
    seeded.grant("other_viewer", "OTHER", "other_dash_viewer", ["dashboard.read"], ["*"])
    t = str(seeded.tenant_id)
    hq = str(seeded.orgs["HQ"])
    child = str(seeded.orgs["CHILD"])
    other = str(seeded.orgs["OTHER"])
    _run(
        seeded,
        "UPDATE gov.org SET parent_id = :parent WHERE tenant_id = :t AND id = :child",
        {"t": t, "parent": hq, "child": child},
    )
    connector_id = uuid.uuid4()
    batch_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO gov.connector
          (tenant_id, id, org_id, source_key, scope_key, secret_ref, schedule, cursor_seq)
        VALUES (:t, :id, :org, 'ERP', 'db-batch', 'vault://demo/erp', 'daily', 0)
        """,
        {"t": t, "id": str(connector_id), "org": hq},
    )
    _run(
        seeded,
        """
        INSERT INTO gov.batch
          (tenant_id, id, connector_id, checksum, from_seq, to_seq, expected, actual, state)
        VALUES (:t, :id, :conn, 'chk-db', 1, 10, 10, 10, 'ready')
        """,
        {"t": t, "id": str(batch_id), "conn": str(connector_id)},
    )
    sealed1 = _make_snapshot(seeded, "HQ", datetime(2026, 12, 20, 12, 0, tzinfo=UTC), batch_id, sealed=True)
    sealed2 = _make_snapshot(seeded, "HQ", datetime(2026, 12, 19, 12, 0, tzinfo=UTC), batch_id, sealed=True)
    unsealed = _make_snapshot(seeded, "HQ", datetime(2026, 12, 20, 12, 0, tzinfo=UTC), batch_id, sealed=False)
    other_snapshot = _make_snapshot(
        seeded, "OTHER", datetime(2026, 12, 20, 12, 0, tzinfo=UTC), batch_id, sealed=True
    )

    def utc(day: int, hour: int = 0, minute: int = 0) -> datetime:
        return datetime(2026, 12, day, hour, minute, tzinfo=UTC)

    def insert_risk(
        org_id: str,
        key: str,
        level: int,
        detected: datetime,
        *,
        closed_at: datetime | None = None,
        state: str = "open",
    ) -> uuid.UUID:
        risk_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO risk.risk
              (tenant_id, id, org_id, owner_id, fingerprint, level, detected_at,
               closed_at, state, conclusion)
            VALUES (:t, :id, :org, :owner, :fp, :level, :detected, :closed, :state, :conclusion)
            """,
            {
                "t": t,
                "id": str(risk_id),
                "org": org_id,
                "owner": str(seeded.people["operator"]),
                "fp": f"dash-{key}",
                "level": level,
                "detected": detected,
                "closed": closed_at,
                "state": state,
                "conclusion": "已关闭" if closed_at is not None else None,
            },
        )
        return risk_id

    risks = {
        "r1": insert_risk(hq, "severe-hq", 4, utc(18, 8)),
        "r2": insert_risk(child, "severe-child", 4, utc(20, 6)),
        "r3": insert_risk(hq, "medium", 2, utc(10, 8)),
        "r4": insert_risk(hq, "closed", 3, utc(12, 8), closed_at=utc(16, 10), state="closed"),
        "r6": insert_risk(hq, "low", 1, utc(19, 9)),
        "other": insert_risk(other, "other", 4, utc(18, 8)),
    }

    material1 = uuid.uuid4()
    material2 = uuid.uuid4()
    for material_id, code in ((material1, "M-DASH-1"), (material2, "M-DASH-2")):
        _run(
            seeded,
            """
            INSERT INTO plan.material (tenant_id, id, code, uom, family, valid_from)
            VALUES (:t, :id, :code, 'EA', 'FAM', :vf)
            """,
            {
                "t": t,
                "id": str(material_id),
                "code": code,
                "vf": utc(1, month=1) if False else datetime(2026, 1, 1, tzinfo=UTC),
            },
        )

    def insert_sales(org_id: str, order_no: str) -> uuid.UUID:
        sales_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO plan.sales (tenant_id, id, org_id, customer, period, order_no)
            VALUES (:t, :id, :org, '客户', '2026-12-01', :order_no)
            """,
            {"t": t, "id": str(sales_id), "org": org_id, "order_no": order_no},
        )
        return sales_id

    def insert_line(
        sales_id: uuid.UUID,
        material_id: uuid.UUID,
        seq: int,
        *,
        qty: str,
        open_qty: str,
        price: str | None,
        due: datetime,
    ) -> uuid.UUID:
        line_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO plan.line
              (tenant_id, id, sales_id, material_id, seq, due_at, qty, open_qty, price, currency)
            VALUES (:t, :id, :sales, :material, :seq, :due, CAST(:qty AS numeric),
                    CAST(:open_qty AS numeric), CAST(:price AS numeric), 'CNY')
            """,
            {
                "t": t,
                "id": str(line_id),
                "sales": str(sales_id),
                "material": str(material_id),
                "seq": seq,
                "due": due,
                "qty": qty,
                "open_qty": open_qty,
                "price": price,
            },
        )
        return line_id

    def insert_pod(line_id: uuid.UUID, external: str, qty: str, signed: datetime) -> None:
        _run(
            seeded,
            """
            INSERT INTO plan.pod (tenant_id, id, line_id, external, qty, signed_at)
            VALUES (:t, :id, :line, :external, CAST(:qty AS numeric), :signed)
            """,
            {
                "t": t,
                "id": str(uuid.uuid4()),
                "line": str(line_id),
                "external": external,
                "qty": qty,
                "signed": signed,
            },
        )

    # OTIF 到期订单：SO-A 两行均按时齐套；SO-B 迟到；SO-C 第二行部分签收
    so_a = insert_sales(hq, "SO-DASH-A")
    la1 = insert_line(so_a, material1, 1, qty="10", open_qty="0", price="20", due=utc(18, 12))
    la2 = insert_line(so_a, material2, 2, qty="5", open_qty="0", price="10", due=utc(19, 12))
    insert_pod(la1, "POD-A1", "10", utc(17, 12))
    insert_pod(la2, "POD-A2", "5", utc(19, 6))
    so_b = insert_sales(child, "SO-DASH-B")
    lb1 = insert_line(so_b, material1, 1, qty="10", open_qty="0", price="20", due=utc(18, 12))
    insert_pod(lb1, "POD-B1", "10", utc(19, 1))
    so_c = insert_sales(hq, "SO-DASH-C")
    lc1 = insert_line(so_c, material1, 1, qty="10", open_qty="5", price="20", due=utc(18, 12))
    lc2 = insert_line(so_c, material2, 2, qty="10", open_qty="0", price="10", due=utc(19, 12))
    insert_pod(lc1, "POD-C1", "5", utc(17, 12))
    insert_pod(lc2, "POD-C2", "10", utc(19, 10))
    # 未到期敞口订单（due 在快照之后），两风险共同关联第一行，第二行另一组织
    so_exp1 = insert_sales(hq, "SO-DASH-EXP1")
    exp_l1 = insert_line(so_exp1, material1, 1, qty="10", open_qty="10", price="20", due=utc(25, 12))
    so_exp2 = insert_sales(child, "SO-DASH-EXP2")
    exp_l2 = insert_line(so_exp2, material2, 1, qty="10", open_qty="10", price="5", due=utc(25, 12))
    so_exp_other = insert_sales(other, "SO-DASH-OTHER")
    exp_other = insert_line(so_exp_other, material1, 1, qty="10", open_qty="10", price="20", due=utc(25, 12))

    def insert_impact(
        risk_id: uuid.UUID, line_id: uuid.UUID, qty: str, snapshot: uuid.UUID = sealed1
    ) -> None:
        _run(
            seeded,
            """
            INSERT INTO risk.impact
              (tenant_id, id, risk_id, line_id, snapshot_id, path_key, qty, from_at, end_at)
            VALUES (:t, :id, :risk, :line, :snap, 'leg:dash', CAST(:qty AS numeric),
                    :from_at, :end_at)
            """,
            {
                "t": t,
                "id": str(uuid.uuid4()),
                "risk": str(risk_id),
                "line": str(line_id),
                "snap": str(snapshot),
                "qty": qty,
                "from_at": utc(16),
                "end_at": utc(20),
            },
        )

    insert_impact(risks["r1"], exp_l1, "10")
    insert_impact(risks["r2"], exp_l1, "10")
    insert_impact(risks["r1"], exp_l2, "6")
    insert_impact(risks["other"], exp_other, "10", other_snapshot)
    return {
        "seeded": seeded,
        "sealed1": sealed1,
        "sealed2": sealed2,
        "unsealed": unsealed,
        "other_snapshot": other_snapshot,
        "risks": risks,
        "line_ids": {"exp_l1": exp_l1, "exp_l2": exp_l2},
        "orgs": {"hq": hq, "child": child, "other": other},
    }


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

        query = "?" + urlencode({k: v for k, v in params.items() if v is not None})
    return call(
        "GET",
        "/api/dashboard" + query,
        token=seeded.token(account, org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
    )


def _refresh(
    env: dict[str, Any],
    *,
    body: dict[str, Any] | None = None,
    key: str | None = None,
    account: str = "operator",
    org_code: str = "HQ",
) -> httpx.Response:
    seeded: Seeded = env["seeded"]
    headers = {"Idempotency-Key": key} if key is not None else {}
    return call(
        "POST",
        "/api/dashboard/refresh",
        token=seeded.token(account, org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
        headers=headers,
        json_body=body,
    )


def _item(page: dict[str, Any], code: str) -> dict[str, Any]:
    return next(item for item in page["items"] if item["metric_code"] == code)


def test_dashboard_cards_snapshot_drill_exposure_union_and_trend_windows(
    dashboard_env: dict[str, Any],
) -> None:
    env = dashboard_env
    resp = _get(env, params={"period": "7d"})
    assert resp.status_code == 200, resp.text
    page = resp.json()
    assert page["snapshot_id"] == str(env["sealed1"])
    assert page["as_of"] == "2026-12-20T12:00:00+00:00"
    summary = page["summary"]
    assert summary["business_day"] == "2026-12-20"
    assert summary["snapshot_id"] == str(env["sealed1"])
    assert summary["period_days"] == 7
    assert summary["currency"] == "CNY"
    assert "同一锁定快照号" in summary["note"]
    assert "多个风险引用" in summary["note"]

    # OTIF：三个到期订单，仅 SO-DASH-A 全部行按时足量签收
    assert summary["otif"] == "1/3=0.3333"
    otif_item = _item(page, "OTIF")
    assert otif_item["numerator"] == "1" and otif_item["denominator"] == "3"
    assert otif_item["period"] == "2026-12-20"
    assert otif_item["digest"].startswith("sha256:")

    # 活动/严重事件与下钻事件列表一致（去重）
    assert summary["active_events"] == 4
    assert summary["severe_events"] == 2
    assert _item(page, "ACTIVE_RISKS")["numerator"] == "4"
    assert _item(page, "SEVERE_RISKS")["numerator"] == "2"
    assert len(page["risk_events"]) == 4
    assert len({event["id"] for event in page["risk_events"]}) == 4
    severe = page["severe_risk_events"]
    assert len(severe) == summary["severe_events"] == 2
    assert {event["id"] for event in severe} == {
        str(env["risks"]["r1"]),
        str(env["risks"]["r2"]),
    }
    assert all(event["level"] >= 4 for event in severe)
    assert all(event["org_id"] in {env["orgs"]["hq"], env["orgs"]["child"]} for event in severe)
    assert str(env["risks"]["other"]) not in {event["id"] for event in page["risk_events"]}

    # 集团敞口：同一未交 10 件订单行被两风险引用仅计一次 200；另一行 6*5=30
    assert summary["group_exposure"] == "230"
    assert summary["exposure_line_count"] == 2
    assert _item(page, "GROUP_EXPOSURE")["numerator"] == "230"
    assert _item(page, "GROUP_EXPOSURE")["exposure"] == "230"
    assert _item(page, "IMPACTED_ORDER_LINES")["numerator"] == "2"
    lines = {line["line_id"]: line for line in page["exposure_lines"]}
    first = lines[str(env["line_ids"]["exp_l1"])]
    assert first["order_no"] == "SO-DASH-EXP1"
    assert first["open_qty"] == "10" and first["risk_qty"] == "10" and first["covered_qty"] == "10"
    assert first["unit_price"] == "20" and first["exposure"] == "200"
    assert first["impact_count"] == 2
    assert set(first["risk_ids"]) == {str(env["risks"]["r1"]), str(env["risks"]["r2"])}
    second = lines[str(env["line_ids"]["exp_l2"])]
    assert second["exposure"] == "30" and second["covered_qty"] == "6"
    assert second["impact_count"] == 1

    # 等级分布与组织树地域分布
    levels = {row["level"]: row["active_events"] for row in page["level_distribution"]}
    assert levels[1] == 1 and levels[2] == 1 and levels[3] == 0 and levels[4] == 2
    regions = {row["region"]: row for row in page["regions"]}
    assert set(regions) == {"HQ", "CHILD"}
    assert regions["HQ"]["active_events"] == 3
    assert regions["HQ"]["severe_events"] == 1
    assert regions["HQ"]["exposure"] == "200"
    assert regions["CHILD"]["active_events"] == 1
    assert regions["CHILD"]["severe_events"] == 1
    assert regions["CHILD"]["exposure"] == "30"

    # 近 7 天趋势分桶：12-14 ~ 12-20，期末活跃与卡片一致
    trends = page["trends"]
    assert len(trends) == 7
    assert trends[0]["period"] == "2026-12-14"
    assert trends[-1]["period"] == "2026-12-20"
    assert trends[-1]["active"] == summary["active_events"] == 4
    by_day = {row["period"]: row for row in trends}
    assert by_day["2026-12-16"]["closed"] == 1
    assert by_day["2026-12-18"]["opened"] == 1
    assert by_day["2026-12-19"]["opened"] == 1
    assert by_day["2026-12-20"]["opened"] == 1
    assert by_day["2026-12-14"]["active"] == 2

    # 近 30 天：趋势重新分桶，但期末存量与近 7 天一致
    page30 = _get(env, params={"period": "30d"}).json()
    assert len(page30["trends"]) == 30
    assert page30["trends"][0]["period"] == "2026-11-21"
    assert page30["trends"][-1]["active"] == trends[-1]["active"] == 4
    assert page30["summary"]["period_days"] == 30
    assert page30["summary"]["active_events"] == summary["active_events"]
    assert _item(page30, "GROUP_EXPOSURE")["numerator"] == "230"
    assert page30["snapshot_id"] == page["snapshot_id"]
    by_day30 = {row["period"]: row for row in page30["trends"]}
    assert by_day30["2026-12-10"]["opened"] == 1
    assert by_day30["2026-12-12"]["opened"] == 1

    # 指定另一个封存快照：数据随快照截点变化且共享同一快照号
    older = _get(env, params={"snapshot_id": str(env["sealed2"])}).json()
    assert older["snapshot_id"] == str(env["sealed2"])
    assert older["as_of"] == "2026-12-19T12:00:00+00:00"
    assert older["summary"]["snapshot_id"] == str(env["sealed2"])
    assert older["summary"]["active_events"] == 3  # r2 在 12-20 才触发
    assert older["summary"]["severe_events"] == 1
    assert older["summary"]["group_exposure"] == "0"  # 该快照无影响明细
    assert _item(older, "OTIF")["period"] == "2026-12-19"

    # 组织隔离：OTHER 仅见自组织数据
    other = _get(env, account="other_viewer", org_code="OTHER").json()
    assert other["snapshot_id"] == str(env["other_snapshot"])
    assert other["summary"]["active_events"] == 1
    assert other["summary"]["severe_events"] == 1
    assert [event["org_id"] for event in other["severe_risk_events"]] == [env["orgs"]["other"]]
    assert other["summary"]["group_exposure"] == "200"
    assert other["summary"]["exposure_line_count"] == 1


def test_dashboard_refresh_publication_metrics_idempotency_and_validation(
    dashboard_env: dict[str, Any],
) -> None:
    env = dashboard_env
    seeded: Seeded = env["seeded"]

    expected_problem(_refresh(env), 400, "BAD_INPUT")
    expected_problem(_refresh(env, body={}, account="viewer"), 403, "DENIED")
    expected_problem(_get(env, account="noperm"), 403, "DENIED")
    expected_problem(_get(env, params={"snapshot_id": str(env["unsealed"])}), 422, "RULE_FAILED")
    expected_problem(_get(env, params={"snapshot_id": str(env["other_snapshot"])}), 404, "NOT_VISIBLE")
    expected_problem(_get(env, params={"period": "90d"}), 400, "BAD_INPUT")
    expected_problem(_get(env, params={"currency": "U$D"}), 400, "BAD_INPUT")
    expected_problem(_get(env, params={"compare_id": "bad"}), 400, "BAD_INPUT")
    expected_problem(_get(env, params={"cursor": "bad"}), 400, "BAD_INPUT")
    expected_problem(_get(env, params={"from_at": "2026-12-01T00:00:00"}), 400, "BAD_INPUT")
    expected_problem(
        _get(
            env,
            params={"from_at": "2026-12-02T00:00:00+00:00", "to_at": "2026-12-01T00:00:00+00:00"},
        ),
        400,
        "BAD_INPUT",
    )

    key = f"dash-refresh-{uuid.uuid4().hex}"
    refreshed = _refresh(
        env,
        body={"snapshot_id": str(env["sealed1"]), "period": "2026-12-20"},
        key=key,
    )
    assert refreshed.status_code == 202, refreshed.text
    job_id = refreshed.json()["job_id"]
    job = call(
        "GET",
        f"/api/jobs/{job_id}",
        token=seeded.token("operator", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
    )
    assert job.status_code == 200
    assert job.json()["state"] == "succeeded"
    assert job.json()["result_ids"] == [str(env["sealed1"])]

    # 发布指针与 gov.metric 卡片指标落库
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        pub = conn.execute(
            text(
                "SELECT snapshot_id FROM gov.publication WHERE tenant_id = :t AND org_id = :o AND area = 'dashboard'"
            ),
            {"t": str(seeded.tenant_id), "o": env["orgs"]["hq"]},
        ).scalar_one()
        metrics = (
            conn.execute(
                text(
                    """
                SELECT code, numerator, denominator, unit FROM gov.metric
                WHERE tenant_id = :t AND snapshot_id = :snap AND definition = 'dashboard/v1'
                ORDER BY code
                """
                ),
                {"t": str(seeded.tenant_id), "snap": str(env["sealed1"])},
            )
            .mappings()
            .all()
        )
    assert str(pub) == str(env["sealed1"])
    metric_map = {row["code"]: row for row in metrics}
    assert set(metric_map) == {
        "OTIF",
        "ACTIVE_RISKS",
        "SEVERE_RISKS",
        "GROUP_EXPOSURE",
        "IMPACTED_ORDER_LINES",
    }
    assert Decimal(metric_map["OTIF"]["numerator"]) == Decimal(1)
    assert Decimal(metric_map["OTIF"]["denominator"]) == Decimal(3)
    assert Decimal(metric_map["GROUP_EXPOSURE"]["numerator"]) == Decimal(230)
    assert Decimal(metric_map["SEVERE_RISKS"]["numerator"]) == Decimal(2)

    # 刷新后各卡片 GET 使用同一快照号
    first_get = _get(env).json()
    assert first_get["snapshot_id"] == str(env["sealed1"])
    assert first_get["summary"]["snapshot_id"] == first_get["snapshot_id"]
    assert int(_item(first_get, "SEVERE_RISKS")["numerator"]) == first_get["summary"]["severe_events"]

    # 幂等回放同键；同键异载荷 409；新键再次刷新同业务日仍发布同一快照
    refresh_body = {"snapshot_id": str(env["sealed1"]), "period": "2026-12-20"}
    replay = _refresh(env, body=refresh_body, key=key)
    assert replay.status_code == 202 and replay.json()["job_id"] == job_id
    expected_problem(
        _refresh(
            env,
            body={"snapshot_id": str(env["sealed1"]), "period": "2026-12-19"},
            key=key,
        ),
        409,
        "CONFLICT",
    )
    again = _refresh(env, body=refresh_body, key=f"again-{uuid.uuid4().hex}")
    assert again.status_code == 202
    assert _get(env).json()["snapshot_id"] == str(env["sealed1"])

    # 选择较早业务日封存快照 sealed2 重算：切换发布指针
    day_refresh = _refresh(
        env,
        body={"snapshot_id": str(env["sealed2"]), "period": "2026-12-19"},
        key=f"day-{uuid.uuid4().hex}",
    )
    assert day_refresh.status_code == 202, day_refresh.text
    day_job = call(
        "GET",
        f"/api/jobs/{day_refresh.json()['job_id']}",
        token=seeded.token("operator", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
    ).json()
    assert day_job["state"] == "succeeded"
    assert day_job["result_ids"] == [str(env["sealed2"])]
    after_day = _get(env).json()
    assert after_day["snapshot_id"] == str(env["sealed2"])
    assert after_day["summary"]["business_day"] == "2026-12-19"
    assert _item(after_day, "SEVERE_RISKS")["period"] == "2026-12-19"

    # 刷新参数校验：业务日与快照不一致、未封存/其他组织快照
    expected_problem(
        _refresh(
            env,
            body={"snapshot_id": str(env["sealed1"]), "period": "2026-12-01"},
            key=f"x1-{uuid.uuid4().hex}",
        ),
        422,
        "RULE_FAILED",
    )
    expected_problem(
        _refresh(
            env,
            body={"snapshot_id": str(env["unsealed"]), "period": "2026-12-20"},
            key=f"x2-{uuid.uuid4().hex}",
        ),
        422,
        "RULE_FAILED",
    )
    expected_problem(
        _refresh(
            env,
            body={"snapshot_id": str(env["other_snapshot"]), "period": "2026-12-20"},
            key=f"x3-{uuid.uuid4().hex}",
        ),
        404,
        "NOT_VISIBLE",
    )

    # 游标分页：卡片行不重不漏，其余页面字段保持一致
    collected: list[str] = []
    cursor: str | None = None
    for _ in range(5):
        params: dict[str, Any] = {"limit": 2, "snapshot_id": str(env["sealed1"])}
        if cursor:
            params["cursor"] = cursor
        slice_page = _get(env, params=params).json()
        collected.extend(item["metric_code"] for item in slice_page["items"])
        assert slice_page["summary"]["severe_events"] == 2
        cursor = slice_page.get("next_cursor")
        if not cursor:
            break
    assert cursor is None
    assert len(collected) == 5 and len(set(collected)) == 5
    audits = [
        row
        for row in seeded.audit_rows()
        if row["operation"] == "dashboard.refresh" and row["decision"] == "allow"
    ]
    assert audits and "发布指针已更新" in audits[-1]["reason"]
