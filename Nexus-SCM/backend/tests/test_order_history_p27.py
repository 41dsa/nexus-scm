"""P27 订单详情（履历）测试。

覆盖：订单行承诺与里程碑、快照内工单/物料/需求时间依赖、分批签收累计有效量
不超过交付数量、部分签收仅减少未交量且余量仍计入履约风险（100 签收 65 余 35
不标记齐套）、逾期后取消保留原承诺与考核依据、过滤分页/组织隔离/权限与参数校验。
"""

from __future__ import annotations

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
            "manifest": f"manifest-oh-{snapshot_id.hex[:6]}",
            "archive": f"archive-oh-{snapshot_id.hex[:6]}",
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
def order_history_env(app_database: Engine, api_runtime: None) -> dict[str, Any]:
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_org("OTHER")
    for person in ("viewer", "noperm", "other_viewer"):
        seeded.create_person(person)
    seeded.grant("viewer", "HQ", "planner_viewer", ["order-history.read"], ["*"])
    seeded.grant("noperm", "HQ", "guest", ["session.read"], ["*"])
    seeded.grant("other_viewer", "OTHER", "other_viewer", ["order-history.read"], ["*"])
    t = str(seeded.tenant_id)
    hq = str(seeded.orgs["HQ"])
    connector_id = uuid.uuid4()
    batch_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO gov.connector
          (tenant_id, id, org_id, source_key, scope_key, secret_ref, schedule, cursor_seq)
        VALUES (:t, :id, :org, 'ERP', 'oh-batch', 'vault://demo/erp', 'daily', 0)
        """,
        {"t": t, "id": str(connector_id), "org": hq},
    )
    _run(
        seeded,
        """
        INSERT INTO gov.batch
          (tenant_id, id, connector_id, checksum, from_seq, to_seq, expected, actual, state)
        VALUES (:t, :id, :conn, 'chk-oh', 1, 10, 10, 10, 'ready')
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

    material1 = insert_material("MAT-OH-01")
    material2 = insert_material("MAT-OH-02", "结构件")
    site_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO logi.site (tenant_id, id, org_id, code, kind, zone, calendar)
        VALUES (:t, :id, :org, 'SH-01', 'factory', 'Asia/Shanghai', 'factory-5d')
        """,
        {"t": t, "id": str(site_id), "org": hq},
    )

    def insert_sales(order_no: str, customer: str = "客户A", org_code: str = "HQ") -> uuid.UUID:
        sales_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO plan.sales (tenant_id, id, org_id, customer, period, order_no)
            VALUES (:t, :id, :org, :customer, '2026-12-01', :order_no)
            """,
            {"t": t, "id": str(sales_id), "org": str(seeded.orgs[org_code]), "customer": customer, "order_no": order_no},
        )
        return sales_id

    def insert_line(
        sales_id: uuid.UUID,
        seq: int,
        *,
        material_id: uuid.UUID | None = None,
        due_at: datetime,
        qty: str,
        open_qty: str,
        price: str = "20",
        currency: str = "CNY",
    ) -> uuid.UUID:
        line_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO plan.line
              (tenant_id, id, sales_id, material_id, seq, due_at, qty, open_qty, price, currency)
            VALUES (:t, :id, :sales, :mat, :seq, :due, :qty, :open, :price, :currency)
            """,
            {
                "t": t,
                "id": str(line_id),
                "sales": str(sales_id),
                "mat": str(material_id or material1),
                "seq": seq,
                "due": due_at,
                "qty": qty,
                "open": open_qty,
                "price": price,
                "currency": currency,
            },
        )
        return line_id

    def insert_pod(line_id: uuid.UUID, external: str, qty: str, signed_at: datetime) -> uuid.UUID:
        pod_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO plan.pod (tenant_id, id, line_id, external, qty, signed_at)
            VALUES (:t, :id, :line, :ext, :qty, :signed)
            """,
            {"t": t, "id": str(pod_id), "line": str(line_id), "ext": external, "qty": qty, "signed": signed_at},
        )
        return pod_id

    def insert_work(
        work_no: str,
        *,
        material_id: uuid.UUID | None = None,
        qty: str = "70",
        due_at: datetime,
        shift: str = "A",
        priority: int = 1,
    ) -> uuid.UUID:
        work_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO plan.work_order
              (tenant_id, id, material_id, site_id, work_no, qty, shift, priority, frozen, due_at)
            VALUES (:t, :id, :mat, :site, :no, :qty, :shift, :priority, false, :due)
            """,
            {
                "t": t,
                "id": str(work_id),
                "mat": str(material_id or material1),
                "site": str(site_id),
                "no": work_no,
                "qty": qty,
                "shift": shift,
                "priority": priority,
                "due": due_at,
            },
        )
        return work_id

    def insert_peg(
        line_id: uuid.UUID,
        work_id: uuid.UUID,
        *,
        snapshot_for: uuid.UUID | None = None,
        qty: str = "70",
        need_at: datetime,
        seq: int = 1,
    ) -> uuid.UUID:
        peg_id = uuid.UUID(int=uuid.uuid4().int)
        _run(
            seeded,
            """
            INSERT INTO plan.peg
              (tenant_id, id, line_id, work_id, snapshot_id, qty, need_at, seq)
            VALUES (:t, :id, :line, :work, :snap, :qty, :need, :seq)
            """,
            {
                "t": t,
                "id": str(peg_id),
                "line": str(line_id),
                "work": str(work_id),
                "snap": str(snapshot_for or snapshot_id),
                "qty": qty,
                "need": need_at,
                "seq": seq,
            },
        )
        return peg_id

    sales100 = insert_sales("SO-100", "客户甲")
    line1 = insert_line(
        sales100,
        1,
        material_id=material1,
        due_at=datetime(2027, 1, 10, 10, tzinfo=UTC),
        qty="100",
        open_qty="35",
        price="20",
        currency="USD",
    )
    insert_pod(line1, "POD-100-1", "40", datetime(2026, 12, 8, 10, tzinfo=UTC))
    insert_pod(line1, "POD-100-2", "25", datetime(2026, 12, 12, 10, tzinfo=UTC))
    insert_pod(line1, "POD-100-3", "10", datetime(2026, 12, 25, 10, tzinfo=UTC))
    line2 = insert_line(
        sales100,
        2,
        material_id=material2,
        due_at=datetime(2026, 12, 15, 10, tzinfo=UTC),
        qty="50",
        open_qty="0",
        price="15",
        currency="CNY",
    )
    work1 = insert_work(
        "WO-OH-01",
        material_id=material1,
        qty="70",
        due_at=datetime(2026, 12, 28, 18, tzinfo=UTC),
        shift="A",
        priority=1,
    )
    work2 = insert_work(
        "WO-OH-02",
        material_id=material2,
        qty="30",
        due_at=datetime(2026, 12, 29, 18, tzinfo=UTC),
        shift="B",
        priority=2,
    )
    peg1 = insert_peg(
        line1,
        work1,
        qty="70",
        need_at=datetime(2026, 12, 22, 8, tzinfo=UTC),
        seq=1,
    )
    peg2 = insert_peg(
        line1,
        work2,
        qty="30",
        need_at=datetime(2026, 12, 25, 8, tzinfo=UTC),
        seq=2,
    )
    # 非当前快照的工单分配不得混入当前履历
    insert_peg(
        line1,
        work2,
        snapshot_for=unsealed_id,
        qty="30",
        need_at=datetime(2026, 12, 26, 8, tzinfo=UTC),
        seq=3,
    )

    sales200 = insert_sales("SO-200", "客户乙")
    line3 = insert_line(
        sales200,
        1,
        due_at=datetime(2027, 2, 1, 10, tzinfo=UTC),
        qty="100",
        open_qty="0",
    )
    insert_pod(line3, "POD-200-1", "80", datetime(2026, 12, 1, 10, tzinfo=UTC))
    insert_pod(line3, "POD-200-2", "40", datetime(2026, 12, 2, 10, tzinfo=UTC))
    line4 = insert_line(
        sales200,
        2,
        due_at=datetime(2027, 2, 5, 10, tzinfo=UTC),
        qty="30",
        open_qty="0",
    )
    insert_pod(line4, "POD-200-3", "30", datetime(2026, 12, 3, 10, tzinfo=UTC))
    line5 = insert_line(
        sales200,
        3,
        due_at=datetime(2027, 3, 1, 10, tzinfo=UTC),
        qty="10",
        open_qty="10",
    )

    sales_other = insert_sales("SO-OTHER", "其他组织客户", org_code="OTHER")
    line_other = insert_line(
        sales_other,
        1,
        due_at=datetime(2027, 1, 20, 10, tzinfo=UTC),
        qty="20",
        open_qty="20",
    )
    return {
        "seeded": seeded,
        "snapshot_id": snapshot_id,
        "unsealed_snapshot_id": unsealed_id,
        "other_snapshot_id": other_snapshot_id,
        "sales": {"s100": sales100, "s200": sales200, "other": sales_other},
        "lines": {
            "l1": line1,
            "l2": line2,
            "l3": line3,
            "l4": line4,
            "l5": line5,
            "other": line_other,
        },
        "works": {"w1": work1, "w2": work2},
        "pegs": {"p1": peg1, "p2": peg2},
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
        "/api/order-history" + query,
        token=seeded.token(account, org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
    )


def test_order_history_partial_signature_milestones_pegs_and_cancel(
    order_history_env: dict[str, Any],
) -> None:
    seeded: Seeded = order_history_env["seeded"]
    lines = order_history_env["lines"]
    works = order_history_env["works"]
    pegs = order_history_env["pegs"]

    resp = _get(
        order_history_env,
        params={"order_no": "SO-100", "snapshot_id": str(order_history_env["snapshot_id"])},
    )
    assert resp.status_code == 200, resp.text
    page = resp.json()
    assert page["snapshot_id"] == str(order_history_env["snapshot_id"])
    assert page["as_of"] == "2026-12-20T12:00:00+00:00"
    assert len(page["items"]) == 2
    item = page["items"][0]
    assert item["id"] == str(lines["l1"])
    assert item["line_id"] == str(lines["l1"])
    assert item["row_ver"] == 1
    assert item["order_no"] == "SO-100"
    assert item["customer"] == "客户甲"
    assert item["line_seq"] == 1
    assert item["material_code"] == "MAT-OH-01"
    assert item["material_family"] == "电子件"
    assert item["material_uom"] == "件"
    assert item["due_at"] == "2027-01-10T10:00:00+00:00"
    assert item["qty"] == "100"
    assert item["signed_qty"] == "65"
    assert item["raw_signed_qty"] == "65"
    assert item["open_qty"] == "35"
    assert item["cancelled"] == "0"
    assert item["deliverable_qty"] == "100"
    assert item["over_received_qty"] == "0"
    assert item["fulfillment_state"] == "partial"
    assert item["kit_complete"] is False
    assert item["risk_included"] is True
    assert item["risk_included_qty"] == "35"
    assert item["promise_preserved"] is True
    assert item["signed_at"] == "2026-12-12T10:00:00+00:00"
    assert item["digest"].startswith("sha256:")

    # 分批签收：快照后批次不计入；累计有效签收不超过交付数量
    batches = item["pod_batches"]
    assert [batch["external"] for batch in batches] == ["POD-100-1", "POD-100-2", "POD-100-3"]
    assert batches[0]["effective"] is True
    assert batches[0]["accepted_qty"] == "40"
    assert batches[0]["cumulative_effective"] == "40"
    assert batches[1]["accepted_qty"] == "25"
    assert batches[1]["cumulative_effective"] == "65"
    assert batches[2]["effective"] is False
    assert batches[2]["accepted_qty"] == "0"
    assert batches[2]["cumulative_effective"] == "65"
    assert "晚于快照截点" in batches[2]["note"]

    # 生产依赖：仅当前快照内工单，按需求时间排序，展示物料与节点
    assert item["work_id"] == str(works["w1"])
    wo = item["work_orders"]
    assert len(wo) == 2
    assert wo[0]["peg_id"] == str(pegs["p1"])
    assert wo[0]["work_no"] == "WO-OH-01"
    assert wo[0]["work_material_code"] == "MAT-OH-01"
    assert wo[0]["need_at"] == "2026-12-22T08:00:00+00:00"
    assert wo[0]["work_due_at"] == "2026-12-28T18:00:00+00:00"
    assert wo[0]["site_code"] == "SH-01"
    assert wo[0]["site_kind"] == "factory"
    assert wo[0]["peg_qty"] == "70"
    assert wo[0]["shift"] == "A"
    assert wo[0]["work_qty"] == "70"
    assert wo[1]["peg_id"] == str(pegs["p2"])
    assert wo[1]["work_material_code"] == "MAT-OH-02"
    assert wo[1]["need_at"] == "2026-12-25T08:00:00+00:00"
    assert wo[1]["shift"] == "B"

    # 里程碑：部分签收明确未签收余量仍计入履约风险且不标记齐套
    milestones = {entry["key"]: entry for entry in item["milestones"]}
    assert set(milestones) == {
        "order_confirmed",
        "material_ready",
        "production_due",
        "partial_signed",
    }
    assert milestones["order_confirmed"]["state"] == "done"
    assert milestones["material_ready"]["at"] == "2026-12-22T08:00:00+00:00"
    assert milestones["production_due"]["at"] == "2026-12-29T18:00:00+00:00"
    assert milestones["production_due"]["state"] == "pending"
    assert "未签收余量 35" in milestones["partial_signed"]["detail"]
    assert "仍计入履约风险" in milestones["partial_signed"]["detail"]
    assert "不标记齐套" in milestones["partial_signed"]["detail"]

    # 逾期后取消：原承诺交期、原数量保留
    cancelled_item = page["items"][1]
    assert cancelled_item["id"] == str(lines["l2"])
    assert cancelled_item["qty"] == "50"
    assert cancelled_item["signed_qty"] == "0"
    assert cancelled_item["open_qty"] == "0"
    assert cancelled_item["cancelled"] == "50"
    assert cancelled_item["due_at"] == "2026-12-15T10:00:00+00:00"
    assert cancelled_item["fulfillment_state"] == "cancelled"
    assert cancelled_item["kit_complete"] is False
    assert cancelled_item["risk_included"] is False
    assert cancelled_item["promise_preserved"] is True
    cancelled_milestones = {entry["key"]: entry for entry in cancelled_item["milestones"]}
    assert cancelled_milestones["cancelled"]["at"] == "2026-12-15T10:00:00+00:00"
    assert "原承诺交期与原订购量保留" in cancelled_milestones["cancelled"]["detail"]

    summary = page["summary"]
    assert summary["line_count"] == 2
    assert summary["order_count"] == 1
    assert summary["partial_count"] == 1
    assert summary["cancelled_count"] == 1
    assert summary["kit_incomplete_count"] == 2
    assert summary["risk_included_line_count"] == 1
    assert summary["completed_count"] == 0

    order_nos = {order["order_no"] for order in page["orders"]}
    assert {"SO-100", "SO-200"} <= order_nos
    assert "SO-OTHER" not in order_nos

    # 单行过滤：line_id 与 id（行号或订单头号）
    by_line = _get(order_history_env, params={"line_id": str(lines["l1"])}).json()
    assert [entry["id"] for entry in by_line["items"]] == [str(lines["l1"])]
    by_id_line = _get(order_history_env, params={"id": str(lines["l1"])}).json()
    assert [entry["id"] for entry in by_id_line["items"]] == [str(lines["l1"])]
    by_sales = _get(order_history_env, params={"id": str(order_history_env["sales"]["s100"])}).json()
    assert {entry["id"] for entry in by_sales["items"]} == {str(lines["l1"]), str(lines["l2"])}
    expected_problem(_get(order_history_env, params={"id": str(uuid.uuid4())}), 404, "NOT_VISIBLE")
    assert _get(order_history_env, params={"line_id": str(uuid.uuid4())}).json()["items"] == []
    assert _get(order_history_env, params={"order_no": "SO-NONE"}).json()["items"] == []
    del seeded


def test_order_history_cumulative_effective_signature_cap_and_complete_states(
    order_history_env: dict[str, Any],
) -> None:
    lines = order_history_env["lines"]
    resp = _get(order_history_env, params={"order_no": "SO-200"})
    assert resp.status_code == 200, resp.text
    items = {item["id"]: item for item in resp.json()["items"]}
    assert set(items) == {str(lines["l3"]), str(lines["l4"]), str(lines["l5"])}

    over = items[str(lines["l3"])]
    assert over["qty"] == "100"
    assert over["raw_signed_qty"] == "120"
    assert over["signed_qty"] == "100"  # 累计有效签收按交付数量封顶
    assert over["open_qty"] == "0"
    assert over["cancelled"] == "0"
    assert over["over_received_qty"] == "20"
    assert over["fulfillment_state"] == "completed"
    assert over["kit_complete"] is True
    assert over["risk_included"] is False
    assert [batch["accepted_qty"] for batch in over["pod_batches"]] == ["80", "20"]
    assert over["pod_batches"][1]["excess_qty"] == "20"
    assert "不计入累计有效签收量" in over["pod_batches"][1]["note"]
    assert over["milestones"][-1]["key"] == "signed"
    assert over["milestones"][-1]["label"] == "签收完成"

    full = items[str(lines["l4"])]
    assert full["signed_qty"] == "30"
    assert full["open_qty"] == "0"
    assert full["kit_complete"] is True
    assert full["fulfillment_state"] == "completed"
    assert full["risk_included"] is False
    assert full["work_orders"] == []
    no_work_milestones = {entry["key"]: entry for entry in full["milestones"]}
    assert no_work_milestones["production"]["state"] == "pending"
    assert "不编造排程承诺" in no_work_milestones["production"]["detail"]

    open_item = items[str(lines["l5"])]
    assert open_item["signed_qty"] == "0"
    assert open_item["open_qty"] == "10"
    assert open_item["fulfillment_state"] == "open"
    assert open_item["kit_complete"] is False
    assert open_item["risk_included"] is True
    assert open_item["risk_included_qty"] == "10"
    assert open_item["milestones"][-1]["key"] == "signed"
    assert open_item["milestones"][-1]["state"] == "pending"

    # 只读接口不改变原始行与签收记录
    seeded: Seeded = order_history_env["seeded"]
    row_ver = _run(
        seeded,
        "SELECT row_ver FROM plan.line WHERE tenant_id = :t AND id = :id",
        {"t": str(seeded.tenant_id), "id": str(lines["l3"])},
    )
    assert row_ver == 1


def test_order_history_pagination_filters_org_permissions_and_validation(
    order_history_env: dict[str, Any],
) -> None:
    seeded: Seeded = order_history_env["seeded"]
    lines = order_history_env["lines"]

    full = _get(order_history_env).json()
    assert len(full["items"]) == 5
    assert [item["order_no"] for item in full["items"]] == [
        "SO-100",
        "SO-100",
        "SO-200",
        "SO-200",
        "SO-200",
    ]
    assert len(full["orders"]) == 2
    assert full["summary"]["line_count"] == 5
    assert full["summary"]["order_count"] == 2
    assert full["summary"]["completed_count"] == 2
    assert full["summary"]["partial_count"] == 1
    assert full["summary"]["cancelled_count"] == 1
    assert full["summary"]["kit_incomplete_count"] == 3
    assert full["summary"]["risk_included_line_count"] == 2

    # 稳定游标分页不重不漏，汇总不受分页影响
    collected: list[str] = []
    cursor: str | None = None
    for _ in range(3):
        params: dict[str, Any] = {"limit": 2}
        if cursor:
            params["cursor"] = cursor
        page = _get(order_history_env, params=params).json()
        collected.extend(item["id"] for item in page["items"])
        assert page["summary"]["line_count"] == 5
        cursor = page.get("next_cursor")
        if not cursor:
            break
    assert cursor is None
    assert collected == [item["id"] for item in full["items"]]

    # 承诺交期时间过滤
    in_window = _get(
        order_history_env,
        params={
            "from_at": "2026-12-01T00:00:00+00:00",
            "to_at": "2026-12-31T23:59:59+00:00",
        },
    ).json()
    assert [item["id"] for item in in_window["items"]] == [str(lines["l2"])]
    only_late = _get(
        order_history_env,
        params={"from_at": "2027-02-01T00:00:00+00:00", "to_at": "2027-02-28T00:00:00+00:00"},
    ).json()
    assert {item["id"] for item in only_late["items"]} == {str(lines["l3"]), str(lines["l4"])}

    # 组织隔离
    other = _get(order_history_env, account="other_viewer", org_code="OTHER").json()
    assert [item["id"] for item in other["items"]] == [str(lines["other"])]
    assert [order["order_no"] for order in other["orders"]] == ["SO-OTHER"]
    assert other["summary"]["line_count"] == 1

    # 权限与参数校验
    expected_problem(_get(order_history_env, account="noperm"), 403, "DENIED")
    expected_problem(
        _get(order_history_env, params={"snapshot_id": str(order_history_env["unsealed_snapshot_id"])}),
        422,
        "RULE_FAILED",
    )
    expected_problem(
        _get(order_history_env, params={"snapshot_id": str(order_history_env["other_snapshot_id"])}),
        404,
        "NOT_VISIBLE",
    )
    expected_problem(
        _get(order_history_env, params={"from_at": "2026-12-01T00:00:00"}), 400, "BAD_INPUT"
    )
    expected_problem(
        _get(
            order_history_env,
            params={
                "from_at": "2026-12-02T00:00:00+00:00",
                "to_at": "2026-12-01T00:00:00+00:00",
            },
        ),
        400,
        "BAD_INPUT",
    )
    expected_problem(_get(order_history_env, params={"cursor": "bad"}), 400, "BAD_INPUT")
    del seeded
