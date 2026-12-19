"""P51 业务价值 / 成本收益测试。

覆盖：费用基线冻结与幂等；凭证分摊不超过可分摊净额；登记人与复核人分离；
仅直接节省价值事件可分摊；负差额保留负数；冲销关联原分摊并恢复凭证余额，
禁止重复冲销；金额字段权限、组织隔离、过滤分页与参数错误。
"""

from __future__ import annotations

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
            "manifest": f"manifest-sav-{snapshot_id.hex[:6]}",
            "archive": f"archive-sav-{snapshot_id.hex[:6]}",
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
def savings_env(app_database: Engine, api_runtime: None) -> dict[str, Any]:
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_org("OTHER")
    for person in ("author", "reviewer", "viewer", "limited", "noperm", "other", "other_reviewer"):
        seeded.create_person(person)
    all_actions = [
        "savings.read",
        "savings.baseline",
        "savings.allocate",
        "savings.reverse",
    ]
    seeded.grant("author", "HQ", "benefit_author", all_actions, ["*"])
    seeded.grant("reviewer", "HQ", "finance_reviewer", all_actions, ["*"])
    seeded.grant("viewer", "HQ", "savings_viewer", ["savings.read"], ["*"])
    seeded.grant("limited", "HQ", "savings_qty", ["savings.read"], ["quantity"])
    seeded.grant("noperm", "HQ", "guest", ["session.read"], ["*"])
    seeded.grant("other", "OTHER", "other_finance", all_actions, ["*"])
    seeded.grant("other_reviewer", "OTHER", "other_reviewer", all_actions, ["*"])
    t = str(seeded.tenant_id)
    hq = str(seeded.orgs["HQ"])
    connector_id = uuid.uuid4()
    batch_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO gov.connector
          (tenant_id, id, org_id, source_key, scope_key, secret_ref, schedule, cursor_seq)
        VALUES (:t, :id, :org, 'ERP', 'sav-batch', 'vault://demo/erp', 'daily', 0)
        """,
        {"t": t, "id": str(connector_id), "org": hq},
    )
    _run(
        seeded,
        """
        INSERT INTO gov.batch
          (tenant_id, id, connector_id, checksum, from_seq, to_seq, expected, actual, state)
        VALUES (:t, :id, :conn, 'chk-sav', 1, 10, 10, 10, 'ready')
        """,
        {"t": t, "id": str(batch_id), "conn": str(connector_id)},
    )
    cutoff = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    snapshot_id = _make_snapshot(seeded, "HQ", cutoff, batch_id, sealed=True)
    unsealed_id = _make_snapshot(seeded, "HQ", cutoff, batch_id, sealed=False)
    other_snapshot_id = _make_snapshot(seeded, "OTHER", cutoff, batch_id, sealed=True)

    def insert_baseline(
        org_code: str = "HQ",
        *,
        snapshot_for: uuid.UUID | None = None,
        period: date = date(2026, 12, 1),
        cohort: str = "费用基线组",
        volume: str = "100",
        rate: str = "50",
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

    def insert_voucher(
        org_code: str = "HQ",
        *,
        period: date = date(2026, 12, 1),
        ref_no: str | None = None,
        seq: int = 1,
        item: str = "logistics",
        amount: str = "1000",
        currency: str = "CNY",
        used: str = "0",
    ) -> uuid.UUID:
        voucher_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO fin.voucher
              (tenant_id, id, org_id, period, ref_no, seq, item, amount, currency, used)
            VALUES (:t, :id, :org, :period, :ref, :seq, :item, :amount, :currency, :used)
            """,
            {
                "t": t,
                "id": str(voucher_id),
                "org": str(seeded.orgs[org_code]),
                "period": period,
                "ref": ref_no or f"VCH-{voucher_id.hex[:8]}",
                "seq": seq,
                "item": item,
                "amount": amount,
                "currency": currency,
                "used": used,
            },
        )
        return voucher_id

    def insert_benefit(
        *,
        author_key: str = "author",
        baseline_id: uuid.UUID | None,
        kind: str = "direct",
        gross: str = "500",
        cost: str = "50",
        residual: str = "0",
        overlap: str = "0",
        hours: str = "0",
        currency: str = "CNY",
        conclusion: str = "确认直接节省",
    ) -> uuid.UUID:
        benefit_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO fin.benefit
              (tenant_id, id, baseline_id, author_id, kind, cost, residual, overlap,
               gross, hours, currency, conclusion)
            VALUES (:t, :id, :baseline, :author, :kind, :cost, :residual, :overlap,
                    :gross, :hours, :currency, :conclusion)
            """,
            {
                "t": t,
                "id": str(benefit_id),
                "baseline": str(baseline_id) if baseline_id else None,
                "author": str(seeded.people[author_key]),
                "kind": kind,
                "cost": cost,
                "residual": residual,
                "overlap": overlap,
                "gross": gross,
                "hours": hours,
                "currency": currency,
                "conclusion": conclusion,
            },
        )
        return benefit_id

    return {
        "seeded": seeded,
        "snapshot_id": snapshot_id,
        "unsealed_snapshot_id": unsealed_id,
        "other_snapshot_id": other_snapshot_id,
        "insert_baseline": insert_baseline,
        "insert_voucher": insert_voucher,
        "insert_benefit": insert_benefit,
    }


def _post(
    env: dict[str, Any],
    path: str,
    body: dict[str, Any],
    *,
    account: str = "reviewer",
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
        "/api/savings" + query,
        token=seeded.token(account, org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
    )


def _allocate(
    env: dict[str, Any],
    voucher_id: uuid.UUID,
    value_id: uuid.UUID,
    amount: str,
    currency: str = "CNY",
    *,
    account: str = "reviewer",
    org_code: str = "HQ",
    key: str | None = None,
) -> httpx.Response:
    return _post(
        env,
        "/api/savings/allocate",
        {
            "voucher_id": str(voucher_id),
            "value_id": str(value_id),
            "amount": amount,
            "currency": currency,
        },
        account=account,
        org_code=org_code,
        key=key,
    )


def _reverse(
    env: dict[str, Any],
    share_id: str,
    reason: str = "原凭证更正",
    *,
    account: str = "reviewer",
    key: str | None = None,
) -> httpx.Response:
    return _post(
        env,
        "/api/savings/reverse",
        {"share_id": share_id, "reason": reason},
        account=account,
        key=key,
    )


def test_baseline_freeze_permissions_and_validation(savings_env: dict[str, Any]) -> None:
    seeded: Seeded = savings_env["seeded"]
    payload = {
        "snapshot_id": str(savings_env["snapshot_id"]),
        "cohort": "物流费用组",
        "period": "2026-12-01",
        "volume": "100",
        "rate": "50",
        "currency": "CNY",
    }
    key = f"base-{uuid.uuid4().hex}"
    created = _post(savings_env, "/api/savings/baseline", payload, account="author", key=key)
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["state"] == "frozen"
    assert body["row_ver"] == 1
    replay = _post(savings_env, "/api/savings/baseline", payload, account="author", key=key)
    assert replay.status_code == 201
    assert replay.json()["id"] == body["id"]
    same = _post(savings_env, "/api/savings/baseline", payload, account="author")
    assert same.status_code == 201
    assert same.json()["id"] == body["id"]
    changed = _post(
        savings_env,
        "/api/savings/baseline",
        {**payload, "rate": "55"},
        account="author",
    )
    expected_problem(changed, 409, "CONFLICT")

    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        baseline_row = conn.execute(
            text(
                "SELECT volume, rate, currency, org_id, snapshot_id, cohort, period "
                "FROM fin.baseline WHERE tenant_id = :t AND id = :id"
            ),
            {"t": str(seeded.tenant_id), "id": body["id"]},
        ).one()
        assert baseline_row[0] == Decimal("100.000000")
        assert baseline_row[1] == Decimal("50.000000")
        assert baseline_row[2] == "CNY"
        assert baseline_row[3] == seeded.orgs["HQ"]
        assert baseline_row[4] == savings_env["snapshot_id"]
        assert baseline_row[5] == "物流费用组"
        assert baseline_row[6] == date(2026, 12, 1)

    listed = _get(savings_env, account="viewer")
    assert listed.status_code == 200, listed.text
    lb = listed.json()
    assert lb["snapshot_id"] == str(savings_env["snapshot_id"])
    assert any(item["id"] == body["id"] for item in lb["baselines"])

    # 校验：快照、业务量、费率、币种、权限
    expected_problem(
        _post(
            savings_env,
            "/api/savings/baseline",
            {**payload, "snapshot_id": str(savings_env["unsealed_snapshot_id"])},
            account="author",
        ),
        422,
        "RULE_FAILED",
    )
    expected_problem(
        _post(
            savings_env,
            "/api/savings/baseline",
            {**payload, "snapshot_id": str(savings_env["other_snapshot_id"])},
            account="author",
        ),
        404,
        "NOT_VISIBLE",
    )
    expected_problem(
        _post(savings_env, "/api/savings/baseline", {**payload, "volume": "0"}, account="author"),
        422,
        "RULE_FAILED",
    )
    expected_problem(
        _post(savings_env, "/api/savings/baseline", {**payload, "rate": "-1"}, account="author"),
        400,
        "BAD_INPUT",
    )
    expected_problem(
        _post(savings_env, "/api/savings/baseline", {**payload, "currency": "cny"}, account="author"),
        400,
        "BAD_INPUT",
    )
    expected_problem(
        _post(savings_env, "/api/savings/baseline", payload, account="viewer"), 403, "DENIED"
    )
    no_key = call(
        "POST",
        "/api/savings/baseline",
        token=seeded.token("author", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
        json_body={**payload, "cohort": "无键基线"},
    )
    expected_problem(no_key, 400, "BAD_INPUT")
    assert any(row["operation"] == "savings.baseline" for row in seeded.audit_rows())


def test_allocate_cap_independent_negative_and_reversal(savings_env: dict[str, Any]) -> None:
    seeded: Seeded = savings_env["seeded"]
    baseline_id = savings_env["insert_baseline"]()
    voucher1 = savings_env["insert_voucher"](amount="1000", ref_no="VCH-P51-001", seq=1)
    voucher_eur = savings_env["insert_voucher"](
        amount="100", currency="EUR", ref_no="VCH-P51-EUR", seq=1
    )
    other_baseline = savings_env["insert_baseline"]("OTHER", snapshot_for=savings_env["other_snapshot_id"])
    other_voucher = savings_env["insert_voucher"](
        "OTHER", amount="500", ref_no="VCH-OTHER-001", seq=1
    )
    b1 = savings_env["insert_benefit"](
        baseline_id=baseline_id, gross="500", cost="50", conclusion="物流费用优化确认节省"
    )
    b2 = savings_env["insert_benefit"](
        baseline_id=baseline_id, gross="50", cost="80", conclusion="负差额：实际支出高于基准"
    )
    b3 = savings_env["insert_benefit"](
        baseline_id=baseline_id, kind="estimate", gross="200", cost="20", conclusion="估算避免损失"
    )
    other_benefit = savings_env["insert_benefit"](
        author_key="other",
        baseline_id=other_baseline,
        gross="100",
        cost="10",
        conclusion="其他组织收益",
    )

    # 自审拒绝并留拒绝审计；只读/无权限拒绝
    self_allocate = _allocate(savings_env, voucher1, b1, "300", account="author")
    expected_problem(self_allocate, 403, "DENIED")
    denied = [row for row in seeded.audit_rows() if row["decision"] == "deny"]
    assert any(
        row["operation"] == "savings.allocate" and "登记人不能同时复核" in row["reason"]
        for row in denied
    )
    expected_problem(_allocate(savings_env, voucher1, b1, "300", account="viewer"), 403, "DENIED")
    expected_problem(_allocate(savings_env, other_voucher, other_benefit, "50", account="reviewer"), 404, "NOT_VISIBLE")
    expected_problem(_allocate(savings_env, other_voucher, b1, "50", account="reviewer"), 404, "NOT_VISIBLE")
    expected_problem(_allocate(savings_env, voucher1, other_benefit, "50", account="reviewer"), 404, "NOT_VISIBLE")

    # 正常复核分摊 + 幂等
    key = f"alloc-{uuid.uuid4().hex}"
    allocated = _allocate(savings_env, voucher1, b1, "300", key=key)
    assert allocated.status_code == 201, allocated.text
    share1 = allocated.json()
    assert share1["state"] == "confirmed"
    assert share1["row_ver"] == 1
    replay = _allocate(savings_env, voucher1, b1, "300", key=key)
    assert replay.status_code == 201
    assert replay.json()["id"] == share1["id"]
    changed = _allocate(savings_env, voucher1, b1, "200", key=key)
    expected_problem(changed, 409, "CONFLICT")
    assert _run(
        seeded,
        "SELECT used FROM fin.voucher WHERE tenant_id = :t AND id = :id",
        {"t": str(seeded.tenant_id), "id": str(voucher1)},
    ) == Decimal("300.000000")

    # 超额分摊拒绝且不改变余额
    over = _allocate(savings_env, voucher1, b1, "800")
    body = expected_problem(over, 422, "RULE_FAILED")
    assert "净额" in body["message"] or "余额" in body["message"]
    assert _run(
        seeded,
        "SELECT used FROM fin.voucher WHERE tenant_id = :t AND id = :id",
        {"t": str(seeded.tenant_id), "id": str(voucher1)},
    ) == Decimal("300.000000")

    # 币种、价值类型校验
    expected_problem(_allocate(savings_env, voucher1, b1, "50", currency="USD"), 422, "RULE_FAILED")
    expected_problem(_allocate(savings_env, voucher_eur, b1, "50", currency="EUR"), 422, "RULE_FAILED")
    expected_problem(_allocate(savings_env, voucher1, b3, "50"), 422, "RULE_FAILED")

    # 负差额价值事件仍可登记分摊，净额保留负数
    negative_alloc = _allocate(savings_env, voucher1, b2, "50")
    assert negative_alloc.status_code == 201, negative_alloc.text
    neg_share = negative_alloc.json()
    assert neg_share["state"] == "confirmed"
    listed = _get(savings_env, account="viewer")
    assert listed.status_code == 200, listed.text
    page = listed.json()
    items = {item["id"]: item for item in page["items"]}
    row1 = items[share1["id"]]
    assert row1["voucher_id"] == str(voucher1)
    assert row1["amount"] == "1000"
    assert row1["used"] == "350"
    assert row1["balance"] == "650"
    assert row1["currency"] == "CNY"
    assert row1["net"] == "450"
    assert row1["share_amount"] == "300"
    assert row1["value_id"] == str(b1)
    assert row1["state"] == "confirmed"
    assert row1["reviewer_id"] == str(seeded.people["reviewer"])
    assert row1["period"] == "2026-12-01"
    assert row1["cohort"] == "费用基线组"
    assert row1["baseline_id"] == str(baseline_id)
    assert row1["gross"] == "500" and row1["cost"] == "50"
    assert row1["digest"].startswith("sha256:")
    neg_row = items[neg_share["id"]]
    assert neg_row["net"] == "-30"
    assert Decimal(neg_row["net"]) < 0
    assert page["summary"]["share_count"] == 2
    assert page["summary"]["confirmed_count"] == 2
    assert page["summary"]["reversed_count"] == 0
    assert page["summary"]["reversal_count"] == 0
    assert page["summary"]["negative_net_count"] == 1
    assert "不截断为零" in page["summary"]["note"]
    vouchers = {v["id"]: v for v in page["vouchers"]}
    assert vouchers[str(voucher1)]["used"] == "350"
    assert vouchers[str(voucher1)]["balance"] == "650"
    values = {v["id"]: v for v in page["value_events"]}
    assert values[str(b1)]["net"] == "450"
    assert values[str(b2)]["net"] == "-30"
    assert str(b3) not in values  # 仅直接节省事件参与分摊

    # 冲销：独立复核、全额、关联原行、余额恢复、不可重复
    expected_problem(_reverse(savings_env, share1["id"], account="author"), 403, "DENIED")
    expected_problem(_reverse(savings_env, share1["id"], account="viewer"), 403, "DENIED")
    reversed_resp = _reverse(savings_env, share1["id"], reason="原凭证金额更正")
    assert reversed_resp.status_code == 201, reversed_resp.text
    reversal = reversed_resp.json()
    assert reversal["state"] == "reversed"
    assert reversal["id"] != share1["id"]
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        used_after = conn.execute(
            text("SELECT used FROM fin.voucher WHERE tenant_id = :t AND id = :id"),
            {"t": str(seeded.tenant_id), "id": str(voucher1)},
        ).scalar_one()
        assert used_after == Decimal("50.000000")
        original_row = conn.execute(
            text(
                "SELECT reviewer_id, amount, ref_no, reversal_id FROM fin.share "
                "WHERE tenant_id = :t AND id = :id"
            ),
            {"t": str(seeded.tenant_id), "id": share1["id"]},
        ).one()
        assert original_row[0] == seeded.people["reviewer"]
        assert original_row[1] == Decimal("300.000000")
        assert original_row[3] is None
        reversal_row = conn.execute(
            text(
                "SELECT value_id, voucher_id, reviewer_id, amount, reversal_id FROM fin.share "
                "WHERE tenant_id = :t AND id = :id"
            ),
            {"t": str(seeded.tenant_id), "id": reversal["id"]},
        ).one()
        assert reversal_row[0] == b1
        assert reversal_row[1] == voucher1
        assert reversal_row[2] == seeded.people["reviewer"]
        assert reversal_row[3] == Decimal("300.000000")
        assert reversal_row[4] == uuid.UUID(share1["id"])

    after = _get(savings_env, account="viewer").json()
    after_items = {item["id"]: item for item in after["items"]}
    assert after_items[share1["id"]]["state"] == "reversed"
    assert after_items[reversal["id"]]["state"] == "reversal"
    assert after_items[reversal["id"]]["reversal_id"] == share1["id"]
    assert after_items[share1["id"]]["used"] == "50"
    assert after_items[share1["id"]]["balance"] == "950"
    assert after["summary"]["reversed_count"] == 1
    assert after["summary"]["reversal_count"] == 1
    assert after["summary"]["confirmed_count"] == 1

    expected_problem(_reverse(savings_env, share1["id"], reason="重复冲销"), 409, "CONFLICT")
    expected_problem(_reverse(savings_env, reversal["id"], reason="冲销单再冲销"), 409, "CONFLICT")
    expected_problem(_reverse(savings_env, str(uuid.uuid4()), reason="不存在"), 404, "NOT_VISIBLE")


def test_savings_filters_pagination_org_redaction_and_validation(
    savings_env: dict[str, Any],
) -> None:
    seeded: Seeded = savings_env["seeded"]
    baseline_id = savings_env["insert_baseline"]()
    voucher1 = savings_env["insert_voucher"](amount="1000", ref_no="VCH-01", period=date(2026, 12, 1))
    voucher2 = savings_env["insert_voucher"](
        amount="500", ref_no="VCH-02", period=date(2027, 1, 1)
    )
    b1 = savings_env["insert_benefit"](baseline_id=baseline_id, gross="500", cost="50")
    b2 = savings_env["insert_benefit"](baseline_id=baseline_id, gross="300", cost="10")
    share1 = _allocate(savings_env, voucher1, b1, "200").json()
    share2 = _allocate(savings_env, voucher2, b2, "100").json()
    assert share1["state"] == "confirmed" and share2["state"] == "confirmed"

    all_rows = _get(savings_env, account="viewer")
    assert all_rows.status_code == 200, all_rows.text
    assert len(all_rows.json()["items"]) == 2
    by_period = _get(savings_env, params={"period": "2026-12-01"}).json()
    assert [item["id"] for item in by_period["items"]] == [share1["id"]]
    by_voucher = _get(savings_env, params={"voucher_id": str(voucher2)}).json()
    assert [item["id"] for item in by_voucher["items"]] == [share2["id"]]
    by_value = _get(savings_env, params={"value_id": str(b1)}).json()
    assert [item["id"] for item in by_value["items"]] == [share1["id"]]
    by_id = _get(savings_env, params={"id": share1["id"]}).json()
    assert [item["id"] for item in by_id["items"]] == [share1["id"]]
    expected_problem(_get(savings_env, params={"id": str(uuid.uuid4())}), 404, "NOT_VISIBLE")

    # 分页与汇总稳定
    page1 = _get(savings_env, params={"limit": 1}).json()
    assert len(page1["items"]) == 1
    assert page1["next_cursor"]
    assert page1["summary"]["share_count"] == 2
    page2 = _get(savings_env, params={"limit": 1, "cursor": page1["next_cursor"]}).json()
    assert len(page2["items"]) == 1
    assert "next_cursor" not in page2
    assert page2["summary"]["share_count"] == 2
    assert page2["items"][0]["id"] != page1["items"][0]["id"]

    # 组织隔离
    other_baseline = savings_env["insert_baseline"](
        "OTHER", snapshot_for=savings_env["other_snapshot_id"]
    )
    other_voucher = savings_env["insert_voucher"]("OTHER", amount="300", ref_no="VCH-OTHER")
    other_benefit = savings_env["insert_benefit"](
        author_key="other", baseline_id=other_baseline, gross="200", cost="20"
    )
    other_share_resp = _allocate(
        savings_env, other_voucher, other_benefit, "80", account="other_reviewer", org_code="OTHER"
    )
    assert other_share_resp.status_code == 201, other_share_resp.text
    other_list = _get(savings_env, account="other_reviewer", org_code="OTHER").json()
    assert [item["id"] for item in other_list["items"]] == [other_share_resp.json()["id"]]
    assert all(item["id"] not in {share1["id"], share2["id"]} for item in other_list["items"])
    assert all(v["id"] != str(voucher1) for v in other_list["vouchers"])

    # 金额字段权限与参数错误
    expected_problem(_get(savings_env, account="limited"), 403, "DENIED")
    expected_problem(_get(savings_env, account="noperm"), 403, "DENIED")
    expected_problem(
        _get(savings_env, params={"snapshot_id": str(savings_env["unsealed_snapshot_id"])}),
        422,
        "RULE_FAILED",
    )
    expected_problem(
        _get(savings_env, params={"snapshot_id": str(savings_env["other_snapshot_id"])}),
        404,
        "NOT_VISIBLE",
    )
    expected_problem(_get(savings_env, params={"cursor": "bad"}), 400, "BAD_INPUT")
    expected_problem(_get(savings_env, params={"from_at": "2026-12-01T00:00:00"}), 400, "BAD_INPUT")
    expected_problem(
        _get(
            savings_env,
            params={
                "from_at": "2026-12-02T00:00:00+00:00",
                "to_at": "2026-12-01T00:00:00+00:00",
            },
        ),
        400,
        "BAD_INPUT",
    )
    del seeded
