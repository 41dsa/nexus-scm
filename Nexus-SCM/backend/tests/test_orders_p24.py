"""P24 采购与订单 / 订单履约测试。

覆盖：订单组按订单头去重与客户筛选；行级风险敞口按去重风险数量并集与未交量封顶；
多路径证据不重复计量；部分取消只调整获批取消未交部分；报告币种与指定汇率日切换；
缺当日授权汇率保留原币、不给不完整合计且不按 1:1 折算；金额字段权限脱敏；
快照/组织隔离、过滤、分页与错误校验。
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine

from tests.test_identity_audit import Seeded, call, expected_problem

TZ_OFFSET = timedelta(hours=8)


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
    seeded: Seeded,
    org_code: str,
    cutoff: datetime,
    *,
    sealed: bool,
    ready_batch: uuid.UUID,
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
            "manifest": f"manifest-orders-{snapshot_id.hex[:6]}",
            "archive": f"archive-orders-{snapshot_id.hex[:6]}",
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
def order_env(app_database: Engine, api_runtime: None) -> dict[str, Any]:
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_org("OTHER")
    for person in ("viewer", "limited", "noperm", "other"):
        seeded.create_person(person)
    seeded.grant("viewer", "HQ", "planner_viewer", ["orders.read"], ["*"])
    seeded.grant("limited", "HQ", "qty_only", ["orders.read"], ["quantity", "due_at"])
    seeded.grant("noperm", "HQ", "guest", ["session.read"], ["*"])
    seeded.grant("other", "OTHER", "other_viewer", ["orders.read"], ["*"])
    t = str(seeded.tenant_id)
    hq = str(seeded.orgs["HQ"])
    cutoff = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    material_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO plan.material (tenant_id, id, code, uom, family, valid_from)
        VALUES (:t, :id, 'ORD-MAT-1', 'EA', 'chip', :vf)
        """,
        {"t": t, "id": str(material_id), "vf": datetime(2025, 1, 1, tzinfo=UTC)},
    )
    connector_id = uuid.uuid4()
    batch_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO gov.connector
          (tenant_id, id, org_id, source_key, scope_key, secret_ref, schedule, cursor_seq)
        VALUES (:t, :id, :org, 'ERP', 'orders-batch', 'vault://demo/erp', 'daily', 0)
        """,
        {"t": t, "id": str(connector_id), "org": hq},
    )
    _run(
        seeded,
        """
        INSERT INTO gov.batch
          (tenant_id, id, connector_id, checksum, from_seq, to_seq, expected, actual, state)
        VALUES (:t, :id, :conn, 'chk-orders', 1, 10, 10, 10, 'ready')
        """,
        {"t": t, "id": str(batch_id), "conn": str(connector_id)},
    )
    snapshot_id = _make_snapshot(seeded, "HQ", cutoff, sealed=True, ready_batch=batch_id)
    unsealed_id = _make_snapshot(seeded, "HQ", cutoff, sealed=False, ready_batch=batch_id)
    empty_snapshot_id = _make_snapshot(
        seeded, "HQ", cutoff + timedelta(days=1), sealed=True, ready_batch=batch_id
    )
    other_snapshot_id = _make_snapshot(
        seeded, "OTHER", cutoff, sealed=True, ready_batch=batch_id
    )
    # 汇率：指定日 2026-12-20 USD->CNY 7.2、CNY->USD 0.14；2026-12-19 有 USD->CNY 7.1
    for currency, target, rate, rate_day in (
        ("USD", "CNY", "7.2", date(2026, 12, 20)),
        ("CNY", "USD", "0.14", date(2026, 12, 20)),
        ("USD", "CNY", "7.1", date(2026, 12, 19)),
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
    risks: dict[str, uuid.UUID] = {}
    for key, level, org in (("R1", 3, hq), ("R2", 2, hq), ("R3", 1, hq)):
        risk_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO risk.risk
              (tenant_id, id, org_id, fingerprint, level, detected_at, state)
            VALUES (:t, :id, :org, :fp, :level, :detected, 'open')
            """,
            {
                "t": t,
                "id": str(risk_id),
                "org": org,
                "fp": f"p24-{key}-{risk_id.hex[:6]}",
                "level": level,
                "detected": datetime(2026, 12, 10, tzinfo=UTC),
            },
        )
        risks[key] = risk_id

    def insert_order(
        *,
        org_code: str,
        order_no: str,
        customer: str,
        snapshot_for_impacts: uuid.UUID | None = None,
        lines: list[dict[str, Any]],
    ) -> tuple[uuid.UUID, list[uuid.UUID]]:
        order_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO plan.sales (tenant_id, id, org_id, customer, period, order_no)
            VALUES (:t, :id, :org, :customer, '2026-12-01', :order_no)
            """,
            {
                "t": t,
                "id": str(order_id),
                "org": str(seeded.orgs[org_code]),
                "customer": customer,
                "order_no": order_no,
            },
        )
        line_ids: list[uuid.UUID] = []
        for index, line in enumerate(lines, start=1):
            line_id = uuid.uuid4()
            line_ids.append(line_id)
            price = line.get("price")
            currency = line.get("currency")
            _run(
                seeded,
                """
                INSERT INTO plan.line
                  (tenant_id, id, sales_id, material_id, seq, due_at, qty, open_qty, price, currency)
                VALUES (:t, :id, :sales, :mat, :seq, :due_at, :qty, :open_qty, :price, :currency)
                """,
                {
                    "t": t,
                    "id": str(line_id),
                    "sales": str(order_id),
                    "mat": str(material_id),
                    "seq": index,
                    "due_at": line["due_at"],
                    "qty": line["qty"],
                    "open_qty": line["open_qty"],
                    "price": price,
                    "currency": currency,
                },
            )
            for pod_index, pod in enumerate(line.get("pods", []), start=1):
                _run(
                    seeded,
                    """
                    INSERT INTO plan.pod (tenant_id, line_id, external, qty, signed_at)
                    VALUES (:t, :line, :ext, :qty, :signed_at)
                    """,
                    {
                        "t": t,
                        "line": str(line_id),
                        "ext": f"POD-{order_no}-{index}-{pod_index}",
                        "qty": pod["qty"],
                        "signed_at": pod["signed_at"],
                    },
                )
            for impact_index, impact in enumerate(line.get("impacts", []), start=1):
                _run(
                    seeded,
                    """
                    INSERT INTO risk.impact
                      (tenant_id, risk_id, line_id, snapshot_id, path_key, qty, from_at, end_at)
                    VALUES (:t, :risk, :line, :snap, :path, :qty, :from_at, :end_at)
                    """,
                    {
                        "t": t,
                        "risk": str(risks[impact["risk"]]),
                        "line": str(line_id),
                        "snap": str(snapshot_for_impacts or snapshot_id),
                        "path": impact.get("path") or f"P{impact_index}",
                        "qty": impact["qty"],
                        "from_at": impact.get("from_at")
                        or datetime(2026, 12, 10, tzinfo=UTC),
                        "end_at": impact.get("end_at")
                        or datetime(2027, 1, 10, tzinfo=UTC),
                    },
                )
        return order_id, line_ids

    order_ids: dict[str, uuid.UUID] = {}
    line_ids: dict[str, uuid.UUID] = {}
    # O1 客户甲：L1 部分签收/部分取消，多风险含多路径；L2 本币
    o1, l1s = insert_order(
        org_code="HQ",
        order_no="SO-P24-001",
        customer="客户甲",
        lines=[
            {
                "due_at": datetime(2027, 1, 15, 10, tzinfo=UTC),
                "qty": "100",
                "open_qty": "30",
                "price": "20",
                "currency": "USD",
                "pods": [{"qty": "50", "signed_at": datetime(2026, 12, 10, tzinfo=UTC)}],
                "impacts": [
                    {"risk": "R1", "qty": "30", "path": "PATH-A"},
                    {"risk": "R1", "qty": "30", "path": "PATH-B"},
                    {"risk": "R2", "qty": "20", "path": "PATH-A"},
                ],
            },
            {
                "due_at": datetime(2027, 1, 20, 10, tzinfo=UTC),
                "qty": "50",
                "open_qty": "20",
                "price": "100",
                "currency": "CNY",
                "pods": [{"qty": "30", "signed_at": datetime(2026, 12, 12, tzinfo=UTC)}],
                "impacts": [{"risk": "R1", "qty": "20"}],
            },
        ],
    )
    order_ids["O1"] = o1
    line_ids["L1"], line_ids["L2"] = l1s
    # O2 客户乙：EUR，无 EUR 汇率
    o2, l2s = insert_order(
        org_code="HQ",
        order_no="SO-P24-002",
        customer="客户乙",
        lines=[
            {
                "due_at": datetime(2027, 2, 1, 10, tzinfo=UTC),
                "qty": "40",
                "open_qty": "10",
                "price": "50",
                "currency": "EUR",
                "impacts": [{"risk": "R3", "qty": "10"}],
            }
        ],
    )
    order_ids["O2"] = o2
    line_ids["L3"] = l2s[0]
    # O3 客户甲：无风险 USD 行，用于订单头去重
    o3, l3s = insert_order(
        org_code="HQ",
        order_no="SO-P24-003",
        customer="客户甲",
        lines=[
            {
                "due_at": datetime(2027, 1, 25, 10, tzinfo=UTC),
                "qty": "20",
                "open_qty": "20",
                "price": "10",
                "currency": "USD",
            }
        ],
    )
    order_ids["O3"] = o3
    line_ids["L4"] = l3s[0]
    # O5 客户丙：部分取消 20，风险 50 仅按未交 10 计价
    o5, l5s = insert_order(
        org_code="HQ",
        order_no="SO-P24-004",
        customer="客户丙",
        lines=[
            {
                "due_at": datetime(2027, 1, 28, 10, tzinfo=UTC),
                "qty": "100",
                "open_qty": "10",
                "price": "50",
                "currency": "CNY",
                "pods": [{"qty": "70", "signed_at": datetime(2026, 12, 14, tzinfo=UTC)}],
                "impacts": [{"risk": "R1", "qty": "50"}],
            }
        ],
    )
    order_ids["O5"] = o5
    line_ids["L5"] = l5s[0]
    # 其他组织订单，不应进入 HQ
    o4, l4s = insert_order(
        org_code="OTHER",
        order_no="SO-OTHER-001",
        customer="其他客户",
        lines=[
            {
                "due_at": datetime(2027, 1, 18, 10, tzinfo=UTC),
                "qty": "15",
                "open_qty": "15",
                "price": "10",
                "currency": "CNY",
            }
        ],
    )
    order_ids["O4"] = o4
    line_ids["L6"] = l4s[0]
    return {
        "seeded": seeded,
        "snapshot_id": snapshot_id,
        "unsealed_snapshot_id": unsealed_id,
        "empty_snapshot_id": empty_snapshot_id,
        "other_snapshot_id": other_snapshot_id,
        "order_ids": order_ids,
        "line_ids": line_ids,
        "cutoff": cutoff,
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
        "/api/orders" + query,
        token=seeded.token(account, org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
    )


def _by_id(response: httpx.Response) -> dict[str, dict[str, Any]]:
    assert response.status_code == 200, response.text
    return {item["id"]: item for item in response.json()["items"]}


def test_order_heads_dedupe_customer_filter_groups_and_pagination(order_env: dict[str, Any]) -> None:
    response = _get(order_env, params={"snapshot_id": str(order_env["snapshot_id"])})
    assert response.status_code == 200, response.text
    body = response.json()
    items = _by_id(response)
    assert set(items) == {
        str(order_env["line_ids"][key]) for key in ("L1", "L2", "L3", "L4", "L5")
    }
    summary = body["summary"]
    # 5 行来自 4 个订单头（客户甲 2 个订单头 3 行）
    assert summary["order_count"] == 4
    assert summary["line_count"] == 5
    assert summary["customer_count"] == 3
    groups = {group["customer"]: group for group in summary["groups"]}
    assert groups["客户甲"]["order_count"] == 2
    assert groups["客户甲"]["line_count"] == 3
    assert groups["客户乙"]["order_count"] == 1
    assert groups["客户丙"]["order_count"] == 1
    assert items[str(order_env["line_ids"]["L1"])]["order_no"] == "SO-P24-001"
    assert items[str(order_env["line_ids"]["L1"])]["customer"] == "客户甲"

    # 按客户筛选订单组：笔数仍按订单头去重
    filtered = _get(
        order_env,
        params={"customer": "客户甲", "snapshot_id": str(order_env["snapshot_id"])},
    )
    assert filtered.status_code == 200, filtered.text
    fbody = filtered.json()
    assert fbody["summary"]["order_count"] == 2
    assert fbody["summary"]["line_count"] == 3
    assert fbody["summary"]["customer_count"] == 1
    assert [g["customer"] for g in fbody["summary"]["groups"]] == ["客户甲"]
    assert {item["customer"] for item in fbody["items"]} == {"客户甲"}

    ifz = _get(
        order_env,
        params={"order_no": "SO-P24-002", "snapshot_id": str(order_env["snapshot_id"])},
    )
    assert ifz.json()["summary"]["order_count"] == 1
    assert [item["id"] for item in ifz.json()["items"]] == [str(order_env["line_ids"]["L3"])]

    usd = _get(
        order_env,
        params={"currency": "USD", "snapshot_id": str(order_env["snapshot_id"])},
    )
    assert usd.status_code == 200, usd.text
    usd_body = usd.json()
    assert usd_body["summary"]["order_count"] == 2
    assert usd_body["summary"]["line_count"] == 2
    assert usd_body["summary"]["total_complete"] is True
    assert usd_body["summary"]["total_exposure_report"] == "4320"
    assert {item["currency"] for item in usd_body["items"]} == {"USD"}

    # 分页不改变汇总
    page1 = _get(
        order_env,
        params={"limit": 2, "snapshot_id": str(order_env["snapshot_id"])},
    )
    assert page1.status_code == 200
    p1 = page1.json()
    assert len(p1["items"]) == 2
    assert p1["next_cursor"]
    assert p1["summary"]["line_count"] == 5
    assert p1["summary"]["order_count"] == 4
    page2 = _get(
        order_env,
        params={
            "limit": 2,
            "cursor": p1["next_cursor"],
            "snapshot_id": str(order_env["snapshot_id"]),
        },
    )
    p2 = page2.json()
    assert len(p2["items"]) == 2
    assert p2["next_cursor"]
    assert p2["summary"]["line_count"] == 5
    page3 = _get(
        order_env,
        params={
            "limit": 2,
            "cursor": p2["next_cursor"],
            "snapshot_id": str(order_env["snapshot_id"]),
        },
    )
    p3 = page3.json()
    assert len(p3["items"]) == 1
    assert "next_cursor" not in p3
    all_ids = {item["id"] for page in (p1, p2, p3) for item in page["items"]}
    assert len(all_ids) == 5

    # 组织隔离
    other = _get(order_env, account="other", org_code="OTHER")
    assert other.status_code == 200, other.text
    assert other.json()["summary"]["order_count"] == 1
    assert [item["order_no"] for item in other.json()["items"]] == ["SO-OTHER-001"]
    assert str(order_env["line_ids"]["L6"]) not in items


def test_risk_exposure_union_partial_cancel_and_snapshot_boundary(
    order_env: dict[str, Any],
) -> None:
    response = _get(
        order_env,
        params={"id": str(order_env["line_ids"]["L1"]), "snapshot_id": str(order_env["snapshot_id"])},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["summary"]["order_count"] == 1
    item = body["items"][0]
    # 同一风险多路径取最大 30，不累计为 60；另一风险 20，合计 50 与未交 30 取较小值
    assert item["qty"] == "100"
    assert item["signed_qty"] == "50"
    assert item["cancelled_qty"] == "20"
    assert item["open_qty"] == "30"
    assert item["risk_qty"] == "30"
    assert item["risk_count"] == 2
    assert item["risk_level"] == 3
    assert item["price"] == "20"
    assert item["currency"] == "USD"
    assert item["exposure"] == "600"
    assert item["rate"] == "7.2"
    assert item["rate_day"] == "2026-12-20"
    assert item["report_currency"] == "CNY"
    assert item["exposure_report"] == "4320"
    assert item["exposure_missing_rate"] is False
    assert item["fulfillment_state"] == "partial"
    assert len(item["impacts"]) == 3
    assert {impact["risk_id"] for impact in item["impacts"]} == {
        str(order_env["risks"]["R1"]),
        str(order_env["risks"]["R2"]),
    }

    # 本币订单行：汇率 1，部分取消只调整未交之外的部分
    l5 = _by_id(
        _get(
            order_env,
            params={"id": str(order_env["line_ids"]["L5"]), "snapshot_id": str(order_env["snapshot_id"])},
        )
    )[str(order_env["line_ids"]["L5"])]
    assert l5["qty"] == "100"
    assert l5["signed_qty"] == "70"
    assert l5["cancelled_qty"] == "20"
    assert l5["open_qty"] == "10"
    # 风险 50 仅按未交 10 计价，取消 20 不进入敞口
    assert l5["risk_qty"] == "10"
    assert l5["exposure"] == "500"
    assert l5["rate"] == "1"
    assert l5["currency"] == "CNY"
    assert l5["exposure_report"] == "500"

    # 无风险行为 0
    l4 = _by_id(
        _get(
            order_env,
            params={"id": str(order_env["line_ids"]["L4"]), "snapshot_id": str(order_env["snapshot_id"])},
        )
    )[str(order_env["line_ids"]["L4"])]
    assert l4["risk_qty"] == "0"
    assert l4["exposure"] == "0"
    assert l4["exposure_report"] == "0"
    assert l4["fulfillment_state"] == "open"

    # 快照隔离：无影响明细的封存快照下风险数量为 0（本币行无需汇率）
    empty = _by_id(
        _get(
            order_env,
            params={
                "id": str(order_env["line_ids"]["L5"]),
                "snapshot_id": str(order_env["empty_snapshot_id"]),
                "rate_day": "2026-12-20",
            },
        )
    )[str(order_env["line_ids"]["L5"])]
    assert empty["risk_qty"] == "0"
    assert empty["exposure"] == "0"
    assert empty["exposure_report"] == "0"
    assert empty["impacts"] == []
    assert empty["cancelled_qty"] == "20"


def test_report_currency_rate_day_and_missing_rate_not_one_to_one(
    order_env: dict[str, Any],
) -> None:
    # 默认报告币种 CNY，客户甲全部可折算
    cny_customer_a = _get(
        order_env,
        params={"customer": "客户甲", "snapshot_id": str(order_env["snapshot_id"])},
    )
    assert cny_customer_a.status_code == 200, cny_customer_a.text
    a_body = cny_customer_a.json()
    summary_a = a_body["summary"]
    assert summary_a["report_currency"] == "CNY"
    assert summary_a["rate_day"] == "2026-12-20"
    assert summary_a["total_complete"] is True
    assert summary_a["total_exposure_report"] == "6320"
    assert summary_a["missing_rates"] == []
    by_currency = {item["currency"]: item["amount"] for item in summary_a["currency_totals"]}
    assert by_currency == {"CNY": "2000", "USD": "600"}
    assert summary_a["groups"][0]["total_complete"] is True
    assert summary_a["groups"][0]["total_exposure_report"] == "6320"

    # 包含 EUR 行：缺少当日汇率，保留原币、标记缺失且不给合计
    all_rows = _get(order_env, params={"snapshot_id": str(order_env["snapshot_id"])})
    assert all_rows.status_code == 200, all_rows.text
    all_body = all_rows.json()
    assert all_body["summary"]["total_complete"] is False
    assert "total_exposure_report" not in all_body["summary"]
    missing = all_body["summary"]["missing_rates"]
    assert missing == [
        {
            "currency": "EUR",
            "target": "CNY",
            "rate_day": "2026-12-20",
            "line_count": 1,
            "exposure": "500",
        }
    ]
    l3 = _by_id(all_rows)[str(order_env["line_ids"]["L3"])]
    assert l3["currency"] == "EUR"
    assert l3["exposure"] == "500"
    assert l3["exposure_missing_rate"] is True
    assert "exposure_report" not in l3
    assert "rate" not in l3
    assert l3["report_currency"] == "CNY"
    assert l3["rate_day"] == "2026-12-20"
    # 不按 1:1 折算
    assert l3.get("exposure_report") != l3["exposure"]
    eur_only = _get(
        order_env,
        params={"currency": "EUR", "snapshot_id": str(order_env["snapshot_id"])},
    )
    assert eur_only.json()["summary"]["total_complete"] is False
    assert "total_exposure_report" not in eur_only.json()["summary"]

    # 切换报告币种 USD：使用 USD 汇率表折算 CNY 行
    usd_customer_a = _get(
        order_env,
        params={
            "customer": "客户甲",
            "report_currency": "USD",
            "snapshot_id": str(order_env["snapshot_id"]),
        },
    )
    assert usd_customer_a.status_code == 200, usd_customer_a.text
    usd_body = usd_customer_a.json()
    usd_items = _by_id(usd_customer_a)
    l1 = usd_items[str(order_env["line_ids"]["L1"])]
    l2 = usd_items[str(order_env["line_ids"]["L2"])]
    assert l1["report_currency"] == "USD"
    assert l1["currency"] == "USD"
    assert l1["rate"] == "1"
    assert l1["exposure_report"] == "600"
    assert l2["currency"] == "CNY"
    assert l2["rate"] == "0.14"
    assert l2["exposure"] == "2000"
    assert l2["exposure_report"] == "280"
    assert usd_body["summary"]["total_complete"] is True
    assert usd_body["summary"]["total_exposure_report"] == "880"
    # 原币金额保持
    assert usd_body["summary"]["currency_totals"] == [
        {"currency": "CNY", "amount": "2000"},
        {"currency": "USD", "amount": "600"},
    ]

    # 指定汇率日 2026-12-21：无当日授权汇率，不得回退使用 12-20 汇率
    missing_day = _get(
        order_env,
        params={
            "customer": "客户甲",
            "rate_day": "2026-12-21",
            "snapshot_id": str(order_env["snapshot_id"]),
        },
    )
    assert missing_day.status_code == 200, missing_day.text
    md_body = missing_day.json()
    assert md_body["summary"]["rate_day"] == "2026-12-21"
    assert md_body["summary"]["total_complete"] is False
    assert "total_exposure_report" not in md_body["summary"]
    assert md_body["summary"]["missing_rates"] == [
        {
            "currency": "USD",
            "target": "CNY",
            "rate_day": "2026-12-21",
            "line_count": 2,
            "exposure": "600",
        }
    ]
    md_l1 = _by_id(missing_day)[str(order_env["line_ids"]["L1"])]
    assert md_l1["exposure"] == "600"
    assert md_l1["exposure_missing_rate"] is True
    assert "exposure_report" not in md_l1
    assert "rate" not in md_l1
    md_l2 = _by_id(missing_day)[str(order_env["line_ids"]["L2"])]
    assert md_l2["currency"] == "CNY"
    assert md_l2["rate"] == "1"
    assert md_l2["exposure_report"] == "2000"

    # 指定汇率日 2026-12-19：使用当日 7.1，而不是 12-20 的 7.2
    day19 = _get(
        order_env,
        params={
            "customer": "客户甲",
            "rate_day": "2026-12-19",
            "snapshot_id": str(order_env["snapshot_id"]),
        },
    )
    assert day19.status_code == 200, day19.text
    day19_body = day19.json()
    assert day19_body["summary"]["total_complete"] is True
    assert day19_body["summary"]["total_exposure_report"] == "6260"
    d_l1 = _by_id(day19)[str(order_env["line_ids"]["L1"])]
    assert d_l1["rate"] == "7.1"
    assert d_l1["exposure_report"] == "4260"
    assert d_l1["rate_day"] == "2026-12-19"


def test_field_redaction_permissions_filters_and_validation(order_env: dict[str, Any]) -> None:
    # 无金额/价格字段权：不返回价格、敞口与合计，不在响应中泄露金额
    limited = _get(
        order_env,
        account="limited",
        params={"customer": "客户甲", "snapshot_id": str(order_env["snapshot_id"])},
    )
    assert limited.status_code == 200, limited.text
    lbody = limited.json()
    assert set(lbody["redacted"]) == {"price", "exposure", "exposure_report"}
    lsummary = lbody["summary"]
    assert "total_exposure_report" not in lsummary
    assert "currency_totals" not in lsummary
    for item in lbody["items"]:
        assert "price" not in item
        assert "exposure" not in item
        assert "exposure_report" not in item
        assert "currency" not in item
        assert item["risk_qty"] in ("0", "20", "30")
        assert item["qty"] in ("50", "20", "100")
    for group in lsummary["groups"]:
        assert "currency_totals" not in group
        assert "total_exposure_report" not in group
    if lsummary["missing_rates"]:
        assert all("exposure" not in entry for entry in lsummary["missing_rates"])
    serialized = limited.text
    assert "4320" not in serialized
    assert "2000" not in serialized

    expected_problem(_get(order_env, account="noperm"), 403, "DENIED")
    expected_problem(
        _get(order_env, params={"id": str(uuid.uuid4())}), 404, "NOT_VISIBLE"
    )
    expected_problem(
        _get(order_env, params={"snapshot_id": str(order_env["other_snapshot_id"])}),
        404,
        "NOT_VISIBLE",
    )
    expected_problem(
        _get(order_env, params={"snapshot_id": str(order_env["unsealed_snapshot_id"])}),
        422,
        "RULE_FAILED",
    )
    expected_problem(_get(order_env, params={"report_currency": "US"}), 400, "BAD_INPUT")
    expected_problem(_get(order_env, params={"report_currency": "12A"}), 400, "BAD_INPUT")
    expected_problem(_get(order_env, params={"currency": "usd"}), 400, "BAD_INPUT")
    expected_problem(_get(order_env, params={"rate_day": "2026-13-40"}), 400, "BAD_INPUT")
    expected_problem(_get(order_env, params={"cursor": "bad"}), 400, "BAD_INPUT")
    expected_problem(
        _get(
            order_env,
            params={
                "from_at": "2027-01-01T00:00:00",
                "to_at": "2027-02-01T00:00:00+00:00",
            },
        ),
        400,
        "BAD_INPUT",
    )
    expected_problem(
        _get(
            order_env,
            params={
                "from_at": "2027-02-01T00:00:00+00:00",
                "to_at": "2027-01-01T00:00:00+00:00",
            },
        ),
        400,
        "BAD_INPUT",
    )

    # 交期范围筛选
    january = _get(
        order_env,
        params={
            "from_at": "2027-01-01T00:00:00+00:00",
            "to_at": "2027-01-31T23:59:59+00:00",
            "snapshot_id": str(order_env["snapshot_id"]),
        },
    )
    assert january.status_code == 200, january.text
    jbody = january.json()
    assert jbody["summary"]["line_count"] == 4  # L1 L2 L4 L5；O2 为 2 月 1 日
    assert all(
        item["order_no"] != "SO-P24-002" for item in jbody["items"]
    )
    assert {item["id"] for item in jbody["items"]} == {
        str(order_env["line_ids"][key]) for key in ("L1", "L2", "L4", "L5")
    }
    assert jbody["summary"]["order_count"] == 3
