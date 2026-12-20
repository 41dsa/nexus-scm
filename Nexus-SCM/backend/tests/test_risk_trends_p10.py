"""P10 风险总览测试。

覆盖：按日新增按首次触发计数、前期未关闭风险计入存量但不算本期新增、同日关闭再重开
重开单列且期末只计一个活跃事件、各等级互斥且活跃之和等于期末活跃、跨月查看上一月、
趋势点下钻同一时窗同一指标事件集、等级/期间/游标分页、组织隔离与权限参数校验。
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
            "manifest": f"manifest-rt-{snapshot_id.hex[:6]}",
            "archive": f"archive-rt-{snapshot_id.hex[:6]}",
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
def trend_env(app_database: Engine, api_runtime: None) -> dict[str, Any]:
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_org("OTHER")
    for person in ("viewer", "noperm", "other_viewer"):
        seeded.create_person(person)
    seeded.grant("viewer", "HQ", "risk_viewer", ["risk-trends.read"], ["*"])
    seeded.grant("noperm", "HQ", "guest", ["session.read"], ["*"])
    seeded.grant("other_viewer", "OTHER", "other_risk_viewer", ["risk-trends.read"], ["*"])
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
        VALUES (:t, :id, :org, 'ERP', 'rt-batch', 'vault://demo/erp', 'daily', 0)
        """,
        {"t": t, "id": str(connector_id), "org": hq},
    )
    _run(
        seeded,
        """
        INSERT INTO gov.batch
          (tenant_id, id, connector_id, checksum, from_seq, to_seq, expected, actual, state)
        VALUES (:t, :id, :conn, 'chk-rt', 1, 10, 10, 10, 'ready')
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

    def utc(day: int, hour: int = 8, month: int = 12) -> datetime:
        return datetime(2026, month, day, hour, 0, tzinfo=UTC)

    def insert_risk(
        key: str,
        *,
        org_id: str = hq,
        level: int,
        detected: datetime,
        state: str = "open",
        closed_at: datetime | None = None,
        conclusion: str | None = None,
        owner_key: str | None = None,
    ) -> uuid.UUID:
        risk_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO risk.risk
              (tenant_id, id, org_id, owner_id, fingerprint, level, detected_at,
               closed_at, state, conclusion)
            VALUES (:t, :id, :org, :owner, :fp, :level, :detected,
                    :closed, :state, :conclusion)
            """,
            {
                "t": t,
                "id": str(risk_id),
                "org": org_id,
                "owner": str(seeded.people[owner_key]) if owner_key else None,
                "fp": f"rt-{key}",
                "level": level,
                "detected": detected,
                "closed": closed_at,
                "state": state,
                "conclusion": conclusion,
            },
        )
        return risk_id

    def insert_signal(
        risk_id: uuid.UUID, origin: str, observed: datetime, event: str
    ) -> None:
        _run(
            seeded,
            """
            INSERT INTO risk.signal
              (tenant_id, id, risk_id, origin, external, subject, observed_at, evidence)
            VALUES (:t, :id, :risk, :origin, :ext, :subject, :observed, :evidence)
            """,
            {
                "t": t,
                "id": str(uuid.uuid4()),
                "risk": str(risk_id),
                "origin": origin,
                "ext": f"{origin}:{risk_id}:{observed.isoformat()}",
                "subject": f"risk:{risk_id}",
                "observed": observed,
                "evidence": json.dumps({"event": event, "reason": "同日复核"}, ensure_ascii=False),
            },
        )

    risks = {
        "prior": insert_risk("prior", level=2, detected=utc(29, 8, month=11)),
        "closed_prior": insert_risk(
            "closed-prior",
            level=1,
            detected=utc(28, 8, month=11),
            state="closed",
            closed_at=utc(2, 9),
            conclusion="已处理关闭",
        ),
        "new1": insert_risk("new1", level=2, detected=utc(3)),
        "closed": insert_risk(
            "closed",
            level=3,
            detected=utc(4),
            state="closed",
            closed_at=utc(5, 9),
            conclusion="已恢复关闭",
        ),
        "reopen": insert_risk(
            "reopen", level=3, detected=utc(6), state="active", owner_key="viewer"
        ),
    }
    insert_signal(risks["reopen"], "risk_close", utc(10, 9), "close")
    insert_signal(risks["reopen"], "risk_reopen", utc(10, 10), "reopen")
    risks["same_day"] = insert_risk("same-day", level=4, detected=utc(11))
    insert_signal(risks["same_day"], "risk_close", utc(11, 9), "close")
    insert_signal(risks["same_day"], "risk_reopen", utc(11, 11), "reopen")
    risks["later"] = insert_risk(
        "later",
        level=2,
        detected=utc(12),
        state="closed",
        closed_at=utc(15, 18),
        conclusion="处置完成",
    )
    risks["future"] = insert_risk("future", level=3, detected=utc(21))
    risks["other"] = insert_risk(
        "other", org_id=other, level=4, detected=utc(5), owner_key="other_viewer"
    )
    # 重复触发信号不改变首次触发日新增计数
    insert_signal(risks["new1"], "metric_scan", utc(7, 10), "trigger")
    return {
        "seeded": seeded,
        "sealed_snapshot": sealed_snapshot,
        "unsealed_snapshot": unsealed_snapshot,
        "other_snapshot": other_snapshot,
        "risks": risks,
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

        query = "?" + urlencode({key: value for key, value in params.items() if value is not None})
    return call(
        "GET",
        "/api/risk-trends" + query,
        token=seeded.token(account, org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
    )


def _cell(page: dict[str, Any], period: str, level: int) -> dict[str, Any]:
    return next(
        item for item in page["items"] if item["period"] == period and item["level"] == level
    )


def test_risk_trends_daily_stock_new_closed_reopen_and_level_sums(
    trend_env: dict[str, Any],
) -> None:
    resp = _get(
        trend_env,
        params={
            "from_at": "2026-12-01T00:00:00+00:00",
            "to_at": "2026-12-31T23:59:59+00:00",
            "limit": 100,
            "snapshot_id": str(trend_env["sealed_snapshot"]),
        },
    )
    assert resp.status_code == 200, resp.text
    page = resp.json()
    assert page["snapshot_id"] == str(trend_env["sealed_snapshot"])
    assert page["as_of"] == "2026-12-20T12:00:00+00:00"
    # 时窗按快照截点收敛到 12-20；每天 4 个等级互斥行
    assert len(page["items"]) == 20 * 4
    assert {item["period"] for item in page["items"]} == {
        f"2026-12-{day:02d}" for day in range(1, 21)
    }
    sample = page["items"][0]
    assert sample["row_ver"] == 1
    assert sample["digest"].startswith("sha256:")

    # 1 日：前期未关闭风险进入存量（active=2），本期新增为 0
    assert _cell(page, "2026-12-01", 1)["active"] == 1
    assert _cell(page, "2026-12-01", 2)["active"] == 1
    for lvl in (1, 2, 3, 4):
        assert _cell(page, "2026-12-01", lvl)["opened"] == 0
    total_dec1 = next(
        row for row in page["summary"]["daily_totals"] if row["period"] == "2026-12-01"
    )
    assert total_dec1["total_active"] == 2
    assert total_dec1["total_opened"] == 0

    # 2 日前期存量关闭；3 日首次触发新增；4-5 日新增并关闭
    assert _cell(page, "2026-12-02", 1)["closed"] == 1
    assert _cell(page, "2026-12-02", 1)["active"] == 0
    assert _cell(page, "2026-12-03", 2)["opened"] == 1
    assert _cell(page, "2026-12-03", 2)["active"] == 2
    assert _cell(page, "2026-12-04", 3)["opened"] == 1
    assert _cell(page, "2026-12-05", 3)["closed"] == 1
    assert _cell(page, "2026-12-05", 3)["active"] == 0
    # 重复触发信号不改变首次触发日
    assert _cell(page, "2026-12-07", 2)["opened"] == 0

    # 同日关闭再重开：重开单列，关闭与重开各 1，期末活跃仍只计 1
    reopen_day = _cell(page, "2026-12-10", 3)
    assert reopen_day["opened"] == 0
    assert reopen_day["closed"] == 1
    assert reopen_day["reopened"] == 1
    assert reopen_day["active"] == 1
    assert _cell(page, "2026-12-10", 3)["reopened"] == 1
    same_day = _cell(page, "2026-12-11", 4)
    assert same_day["opened"] == 1
    assert same_day["closed"] == 1
    assert same_day["reopened"] == 1
    assert same_day["active"] == 1
    # 15 日后续关闭
    assert _cell(page, "2026-12-15", 2)["closed"] == 1
    assert _cell(page, "2026-12-15", 2)["active"] == 2
    # 21 日未来事件相对截点不纳入
    assert "2026-12-21" not in {item["period"] for item in page["items"]}

    # 20 日期末活跃：低危0、中危2、高危1、严重1，总和=4
    assert _cell(page, "2026-12-20", 1)["active"] == 0
    assert _cell(page, "2026-12-20", 2)["active"] == 2
    assert _cell(page, "2026-12-20", 3)["active"] == 1
    assert _cell(page, "2026-12-20", 4)["active"] == 1
    summary = page["summary"]
    assert summary["level_sums_match"] is True
    for total in summary["daily_totals"]:
        day_rows = [row for row in page["items"] if row["period"] == total["period"]]
        assert sum(row["active"] for row in day_rows) == total["total_active"]
        assert sum(row["opened"] for row in day_rows) == total["total_opened"]
    assert summary["total_opened"] == 5  # 3/4/6/11/12
    assert summary["total_closed"] == 5  # 2/5/10/11/15
    assert summary["total_reopened"] == 2  # 10/11
    assert summary["latest_active"] == 4
    assert summary["days"] == 20
    assert "前期产生且未关闭" in summary["note"]
    assert "同日关闭再重开" in summary["note"]
    assert summary["daily_totals"][-1]["period"] == "2026-12-20"
    assert summary["window_to"] == "2026-12-20T12:00:00+00:00"


def test_risk_trends_period_filter_drill_events_pagination_org_and_validation(
    trend_env: dict[str, Any],
) -> None:
    seeded: Seeded = trend_env["seeded"]
    risks = trend_env["risks"]

    # 选择分级：只返回该等级行
    level3 = _get(
        trend_env, params={"period": "2026-12", "level": 3, "limit": 100}
    )
    assert level3.status_code == 200, level3.text
    l3 = level3.json()
    assert len(l3["items"]) == 20
    assert all(item["level"] == 3 for item in l3["items"])
    assert _cell(l3, "2026-12-10", 3)["reopened"] == 1
    assert l3["summary"]["latest_active"] == 1
    assert l3["summary"]["level_sums_match"] is True

    # 跨月查看上一月：上一月已触发未关闭风险计入活跃存量，不属于 12 月新增
    nov_page1 = _get(trend_env, params={"period": "2026-11", "limit": 100})
    assert nov_page1.status_code == 200, nov_page1.text
    nov1 = nov_page1.json()
    assert len(nov1["items"]) == 100
    assert nov1["next_cursor"]
    nov_page2 = _get(
        trend_env,
        params={"period": "2026-11", "limit": 100, "cursor": nov1["next_cursor"]},
    ).json()
    assert len(nov_page2["items"]) == 20
    assert "next_cursor" not in nov_page2
    nov_items = nov1["items"] + nov_page2["items"]
    assert len({(item["period"], item["level"]) for item in nov_items}) == 120
    nov_by_key = {(item["period"], item["level"]): item for item in nov_items}
    assert nov_by_key[("2026-11-28", 1)]["opened"] == 1
    assert nov_by_key[("2026-11-29", 2)]["opened"] == 1
    assert nov_by_key[("2026-11-30", 1)]["active"] == 1
    assert nov_by_key[("2026-11-30", 2)]["active"] == 1
    dec_total = {day: 0 for day in range(1, 21)}
    dec_page = _get(trend_env, params={"period": "2026-12", "limit": 100}).json()
    dec_by_key = {(item["period"], item["level"]): item for item in dec_page["items"]}
    assert dec_by_key[("2026-12-01", 1)]["opened"] == 0
    assert dec_by_key[("2026-12-01", 2)]["opened"] == 0
    assert dec_by_key[("2026-12-01", 1)]["active"] == 1
    assert dec_by_key[("2026-12-01", 2)]["active"] == 1
    del dec_total

    # 点击趋势点下钻：同一时窗同一指标事件集
    window = {
        "from_at": "2026-12-01T00:00:00+00:00",
        "to_at": "2026-12-20T23:59:59+00:00",
        "limit": 100,
    }
    closed_drill = _get(
        trend_env,
        params={**window, "level": 3, "drill_period": "2026-12-10", "drill_metric": "closed"},
    ).json()
    assert closed_drill["drill"]["metric"] == "closed"
    assert closed_drill["drill"]["period"] == "2026-12-10"
    assert closed_drill["drill"]["level"] == 3
    assert closed_drill["drill"]["window_from"] == "2026-12-01T00:00:00+00:00"
    assert closed_drill["drill"]["window_to"] == "2026-12-20T12:00:00+00:00"
    assert closed_drill["drill"]["event_count"] == 1
    ev = closed_drill["drill"]["events"][0]
    assert ev["id"] == str(risks["reopen"])
    assert ev["fingerprint"] == "rt-reopen"
    assert ev["level"] == 3
    assert ev["closed_at"] == "2026-12-10T09:00:00+00:00"
    assert ev["owner_id"] == str(seeded.people["viewer"])
    assert ev["state"] == "active"
    reopened_drill = _get(
        trend_env,
        params={**window, "level": 3, "drill_period": "2026-12-10", "drill_metric": "reopened"},
    ).json()["drill"]
    assert [event["id"] for event in reopened_drill["events"]] == [str(risks["reopen"])]
    assert reopened_drill["events"][0]["reopened_at"] == "2026-12-10T10:00:00+00:00"
    active_drill = _get(
        trend_env,
        params={**window, "level": 3, "drill_period": "2026-12-10", "drill_metric": "active"},
    ).json()["drill"]
    assert [event["id"] for event in active_drill["events"]] == [str(risks["reopen"])]
    opened_drill = _get(
        trend_env,
        params={**window, "level": 3, "drill_period": "2026-12-10", "drill_metric": "opened"},
    ).json()["drill"]
    assert opened_drill["event_count"] == 0 and opened_drill["events"] == []
    opened_dec6 = _get(
        trend_env,
        params={**window, "level": 3, "drill_period": "2026-12-06", "drill_metric": "opened"},
    ).json()["drill"]
    assert [event["id"] for event in opened_dec6["events"]] == [str(risks["reopen"])]
    active_dec1 = _get(
        trend_env,
        params={**window, "level": 2, "drill_period": "2026-12-01", "drill_metric": "active"},
    ).json()["drill"]
    assert [event["id"] for event in active_dec1["events"]] == [str(risks["prior"])]
    # 等级 4 同日关闭再重开事件集
    level4_drill = _get(
        trend_env,
        params={**window, "level": 4, "drill_period": "2026-12-11", "drill_metric": "reopened"},
    ).json()["drill"]
    assert [event["id"] for event in level4_drill["events"]] == [str(risks["same_day"])]

    # 分页游标稳定，汇总不随分页变化
    collected: list[tuple[str, int]] = []
    cursor: str | None = None
    for _ in range(10):
        params: dict[str, Any] = {"period": "2026-12", "limit": 10}
        if cursor:
            params["cursor"] = cursor
        slice_page = _get(trend_env, params=params).json()
        collected.extend((item["period"], item["level"]) for item in slice_page["items"])
        assert slice_page["summary"]["latest_active"] == 4
        cursor = slice_page.get("next_cursor")
        if not cursor:
            break
    assert cursor is None
    assert len(collected) == 80 and len(set(collected)) == 80

    # id 过滤单事件：前期存量不因首次触发日不在窗口而消失
    single = _get(
        trend_env,
        params={"id": str(risks["reopen"]), "period": "2026-12-06", "limit": 100},
    ).json()
    assert _cell(single, "2026-12-06", 3)["opened"] == 1
    assert _cell(single, "2026-12-06", 3)["active"] == 1
    assert single["summary"]["latest_active"] == 1
    expected_problem(
        _get(trend_env, params={"id": str(uuid.uuid4())}), 404, "NOT_VISIBLE"
    )

    # 组织隔离：其他组织只看自己的风险
    other = _get(trend_env, account="other_viewer", org_code="OTHER", params={"period": "2026-12"}).json()
    assert _cell(other, "2026-12-05", 4)["opened"] == 1
    assert _cell(other, "2026-12-05", 4)["active"] == 1
    assert other["summary"]["latest_active"] == 1
    assert other["snapshot_id"] == str(trend_env["other_snapshot"])
    assert all(item["level"] == 4 for item in other["items"] if item["active"] > 0)

    # 权限与参数校验
    expected_problem(_get(trend_env, account="noperm"), 403, "DENIED")
    expected_problem(
        _get(trend_env, params={"snapshot_id": str(trend_env["unsealed_snapshot"])}),
        422,
        "RULE_FAILED",
    )
    expected_problem(
        _get(trend_env, params={"snapshot_id": str(trend_env["other_snapshot"])}),
        404,
        "NOT_VISIBLE",
    )
    expected_problem(_get(trend_env, params={"level": 5}), 400, "BAD_INPUT")
    expected_problem(_get(trend_env, params={"period": "bad"}), 400, "BAD_INPUT")
    expected_problem(_get(trend_env, params={"cursor": "bad"}), 400, "BAD_INPUT")
    expected_problem(_get(trend_env, params={"from_at": "2026-12-01T00:00:00"}), 400, "BAD_INPUT")
    expected_problem(
        _get(
            trend_env,
            params={"from_at": "2026-12-02T00:00:00+00:00", "to_at": "2026-12-01T00:00:00+00:00"},
        ),
        400,
        "BAD_INPUT",
    )
    expected_problem(
        _get(trend_env, params={**window, "drill_period": "2026-12-10"}),
        400,
        "BAD_INPUT",
    )
    expected_problem(
        _get(trend_env, params={**window, "drill_metric": "opened"}),
        400,
        "BAD_INPUT",
    )
    expected_problem(
        _get(
            trend_env,
            params={**window, "drill_period": "2026-12-10", "drill_metric": "unknown"},
        ),
        400,
        "BAD_INPUT",
    )
    expected_problem(
        _get(
            trend_env,
            params={**window, "drill_period": "2026-12-25", "drill_metric": "active"},
        ),
        400,
        "BAD_INPUT",
    )
    expected_problem(
        _get(
            trend_env,
            params={**window, "drill_period": "bad-date", "drill_metric": "active"},
        ),
        400,
        "BAD_INPUT",
    )
