"""P32 库存调拨测试。

覆盖：建议校验（同仓拒绝、来源可用不足、批次效期、缺审批路由）、并发占用不超过可用量、
出库释放占用并增加在途、部分放行只有已签收且放行数量进入目标可用、取消未发运释放占用、
差异报损保留凭证、调拨守恒（出库=实收+在途+损耗+退回）、重复签收只入账一次、
权限/版本/幂等/组织隔离与列表筛选分页。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest
from app.core.storage import LocalObjectStore, compute_checksum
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


@pytest.fixture
def transfer_env(app_database: Engine, api_runtime: None) -> dict[str, Any]:
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_org("OTHER")
    for person in ("planner", "warehouse", "viewer", "noperm", "other_planner"):
        seeded.create_person(person)
    seeded.grant(
        "planner",
        "HQ",
        "transfer_planner",
        [
            "transfers.read",
            "transfers.propose",
            "transfers.reserve",
            "transfers.dispatch",
            "transfers.release",
            "transfers.cancel",
            "transfers.loss",
            "jobs.read",
        ],
        ["*"],
    )
    seeded.grant(
        "warehouse",
        "HQ",
        "transfer_warehouse",
        ["transfers.read", "transfers.dispatch", "transfers.release", "jobs.read"],
        ["*"],
    )
    seeded.grant("viewer", "HQ", "transfer_viewer", ["transfers.read"], ["*"])
    seeded.grant("noperm", "HQ", "guest", ["session.read"], ["*"])
    seeded.grant(
        "other_planner",
        "OTHER",
        "other_transfer_planner",
        [
            "transfers.read",
            "transfers.propose",
            "transfers.reserve",
            "transfers.dispatch",
            "transfers.release",
            "transfers.cancel",
            "transfers.loss",
            "jobs.read",
        ],
        ["*"],
    )
    t = str(seeded.tenant_id)
    hq = str(seeded.orgs["HQ"])
    other = str(seeded.orgs["OTHER"])
    now = datetime.now(UTC)

    def insert_site(org_id: str, code: str) -> uuid.UUID:
        site_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO logi.site (tenant_id, id, org_id, code, kind, zone, calendar)
            VALUES (:t, :id, :org, :code, 'WH', 'Asia/Shanghai', 'D')
            """,
            {"t": t, "id": str(site_id), "org": org_id, "code": code},
        )
        return site_id

    site_a = insert_site(hq, "WH-A")
    site_b = insert_site(hq, "WH-B")
    site_other = insert_site(other, "WH-O")

    def insert_material(code: str, *, valid_to: datetime | None = None) -> uuid.UUID:
        material_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO plan.material (tenant_id, id, code, uom, family, valid_from, valid_to)
            VALUES (:t, :id, :code, 'EA', 'FAM', :vf, :vt)
            """,
            {
                "t": t,
                "id": str(material_id),
                "code": code,
                "vf": now - timedelta(days=30),
                "vt": valid_to,
            },
        )
        return material_id

    material = insert_material("M-TRANS")
    expired_material = insert_material("M-EXPIRED", valid_to=now - timedelta(days=1))

    def insert_stock(site_id: uuid.UUID, material_id: uuid.UUID, good: str, blocked: str = "0") -> uuid.UUID:
        stock_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO logi.stock
              (tenant_id, id, site_id, material_id, bin_code, lot, good, blocked, reserved, rev)
            VALUES (:t, :id, :site, :mat, 'B1', 'L1', CAST(:good AS numeric),
                    CAST(:blocked AS numeric), 0, 1)
            """,
            {"t": t, "id": str(stock_id), "site": str(site_id), "mat": str(material_id), "good": good, "blocked": blocked},
        )
        return stock_id

    stock_a = insert_stock(site_a, material, "900")
    stock_b = insert_stock(site_b, material, "100")
    insert_stock(site_other, material, "500")
    insert_stock(site_a, expired_material, "500")

    def insert_route(min_amt: str, max_amt: str | None) -> uuid.UUID:
        route_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO gov.route
              (tenant_id, id, org_id, level, min_amt, max_amt, currency, steps, valid_from)
            VALUES (:t, :id, :org, 1, CAST(:min_amt AS numeric), CAST(:max_amt AS numeric),
                    'CNY', CAST(:steps AS jsonb), :vf)
            """,
            {
                "t": t,
                "id": str(route_id),
                "org": hq,
                "min_amt": min_amt,
                "max_amt": max_amt,
                "steps": '[{"step": 1, "kind": "review", "name": "采购经理", "next": [2]}, {"step": 2, "kind": "end", "name": "完成", "next": []}]',
                "vf": now - timedelta(days=1),
            },
        )
        return route_id

    insert_route("0", "1000000")

    def make_file(org_id: str = hq, *, scanned: bool = True, tag: str = "ok") -> uuid.UUID:
        file_id = uuid.uuid4()
        data = f"transfer-evidence-{tag}".encode()
        LocalObjectStore().put_bytes(file_id, data)
        _run(
            seeded,
            """
            INSERT INTO gov.file_ref
              (tenant_id, id, org_id, object_key, digest, classification, retain_until, legal_hold)
            VALUES (:t, :id, :org, :key, :digest, 'transfer_evidence', '2027-12-31', false)
            """,
            {"t": t, "id": str(file_id), "org": org_id, "key": f"{t}/{org_id}/{file_id}.txt", "digest": compute_checksum(data)},
        )
        if scanned:
            _run(
                seeded,
                """
                INSERT INTO gov.job (tenant_id, org_id, actor_id, job_key, kind, state, attempts)
                VALUES (:t, :org, :actor, :key, 'files.scan', 'succeeded', 1)
                """,
                {"t": t, "org": org_id, "actor": str(seeded.people["planner"]), "key": f"files.scan:{file_id}"},
            )
        return file_id

    files = {"ok": make_file(tag="ok"), "unscanned": make_file(scanned=False, tag="unscanned")}

    # 封存快照（建议需要）
    connector_id = uuid.uuid4()
    batch_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO gov.connector
          (tenant_id, id, org_id, source_key, scope_key, secret_ref, schedule, cursor_seq)
        VALUES (:t, :id, :org, 'WMS', 'tr-batch', 'vault://demo/wms', 'daily', 0)
        """,
        {"t": t, "id": str(connector_id), "org": hq},
    )
    _run(
        seeded,
        """
        INSERT INTO gov.batch
          (tenant_id, id, connector_id, checksum, from_seq, to_seq, expected, actual, state)
        VALUES (:t, :id, :conn, 'chk-tr', 1, 10, 10, 10, 'ready')
        """,
        {"t": t, "id": str(batch_id), "conn": str(connector_id)},
    )
    snapshot_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO gov.snapshot
          (tenant_id, id, org_id, cutoff, definition, manifest, archive, state)
        VALUES (:t, :id, :org, :cutoff, 'v1', 'manifest-tr', 'archive-tr', 'building')
        """,
        {"t": t, "id": str(snapshot_id), "org": hq, "cutoff": now},
    )
    _run(
        seeded,
        """
        INSERT INTO plan.member (tenant_id, snapshot_id, batch_id, from_seq, to_seq, rev)
        VALUES (:t, :snap, :batch, 1, 10, 'v1')
        """,
        {"t": t, "snap": str(snapshot_id), "batch": str(batch_id)},
    )
    _run(
        seeded,
        "UPDATE gov.snapshot SET state = 'sealed' WHERE tenant_id = :t AND id = :id",
        {"t": t, "id": str(snapshot_id)},
    )
    return {
        "seeded": seeded,
        "people": dict(seeded.people),
        "orgs": {"hq": hq, "other": other},
        "sites": {"a": site_a, "b": site_b, "other": site_other},
        "materials": {"main": material, "expired": expired_material},
        "stocks": {"a": stock_a, "b": stock_b},
        "files": files,
        "snapshot": snapshot_id,
    }


def _rows(seeded: Seeded, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        return list(conn.execute(text(sql), params or {}).mappings().all())


def _post(
    env: dict[str, Any],
    path: str,
    body: dict[str, Any],
    *,
    key: str | None = None,
    account: str = "planner",
    org_code: str = "HQ",
) -> httpx.Response:
    seeded: Seeded = env["seeded"]
    headers = {"Idempotency-Key": key if key is not None else f"tr-{uuid.uuid4().hex}"}
    return call(
        "POST",
        path,
        token=seeded.token(account, org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
        headers=headers,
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

        query = "?" + urlencode({k: v for k, v in params.items() if v is not None})
    return call(
        "GET",
        "/api/transfers" + query,
        token=seeded.token(account, org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
    )


def _approve(env: dict[str, Any], move_id: uuid.UUID) -> uuid.UUID:
    """把调拨行对应的审批实例推进到已批准（独立审批人签署）。"""
    seeded: Seeded = env["seeded"]
    approval_id = _run(
        seeded,
        "SELECT id FROM decide.approval WHERE tenant_id = :t AND move_id = :m",
        {"t": str(seeded.tenant_id), "m": str(move_id)},
    )
    _run(
        seeded,
        """
        INSERT INTO decide.vote (tenant_id, id, approval_id, reviewer_id, step, verdict, reason)
        VALUES (:t, :id, :approval, :reviewer, 1, 'approve', '来源安全余量与线路已核对')
        """,
        {
            "t": str(seeded.tenant_id),
            "id": str(uuid.uuid4()),
            "approval": str(approval_id),
            "reviewer": str(seeded.people["warehouse"]),
        },
    )
    _run(
        seeded,
        "UPDATE decide.approval SET state = 'approved' WHERE tenant_id = :t AND id = :id",
        {"t": str(seeded.tenant_id), "id": str(approval_id)},
    )
    return approval_id


def _propose(
    env: dict[str, Any],
    *,
    qty: str = "700",
    origin: str = "a",
    target: str = "b",
    material: str = "main",
    key: str | None = None,
    account: str = "planner",
    org_code: str = "HQ",
) -> httpx.Response:
    return _post(
        env,
        "/api/transfers/propose",
        {
            "snapshot_id": str(env["snapshot"]),
            "origin_id": str(env["sites"][origin]),
            "target_id": str(env["sites"][target]),
            "material_id": str(env["materials"][material]),
            "qty": qty,
        },
        key=key,
        account=account,
        org_code=org_code,
    )


def _row(env: dict[str, Any], move_id: uuid.UUID, account: str = "viewer") -> dict[str, Any]:
    body = _get(env, account=account, params={"id": str(move_id), "limit": 10}).json()
    return body["items"][0]


def test_transfer_propose_validation_reserve_dispatch_and_conservation(
    transfer_env: dict[str, Any],
) -> None:
    env = transfer_env
    seeded: Seeded = env["seeded"]

    # 同仓申请拒绝
    same = expected_problem(_propose(env, origin="a", target="a"), 422, "RULE_FAILED")
    assert "同仓" in same["message"]
    # 来源可用不足拒绝
    insufficient = expected_problem(_propose(env, qty="5000"), 422, "RULE_FAILED")
    assert "可用安全余量不足" in insufficient["message"]
    # 过期批次拒绝
    expired = expected_problem(
        _propose(env, material="expired"), 422, "RULE_FAILED"
    )
    assert "过效期" in expired["message"]
    # 权限与组织隔离
    expected_problem(_propose(env, account="viewer"), 403, "DENIED")
    expected_problem(_propose(env, account="noperm"), 403, "DENIED")
    expected_problem(
        _propose(env, account="other_planner", org_code="OTHER"),
        404,
        "NOT_VISIBLE",
    )

    # 正常建议：生成草稿调拨行与待审批实例
    key = f"prop-{uuid.uuid4().hex}"
    proposed = _propose(env, key=key)
    assert proposed.status_code == 201, proposed.text
    body = proposed.json()
    move_id = uuid.UUID(body["id"])
    assert body["state"] == "draft"
    assert body["row_ver"] == 1
    replay = _propose(env, key=key)
    assert replay.status_code == 201 and replay.json() == body
    approval_id = _approve(env, move_id)

    row = _row(env, move_id)
    assert row["ref_no"].startswith("MV-")
    assert row["origin_code"] == "WH-A" and row["target_code"] == "WH-B"
    assert row["material_code"] == "M-TRANS"
    assert row["qty"] == "700"
    assert row["shipped"] == "0" and row["received"] == "0"
    assert row["in_transit"] == "0" and row["state"] == "draft"
    assert row["digest"].startswith("sha256:")

    # 未审批不能占用：另一个仍待审批的调拨行
    unapproved = _propose(env, qty="100")
    assert unapproved.status_code == 201, unapproved.text
    unapproved_id = uuid.UUID(unapproved.json()["id"])
    unapproved_approval = _run(
        seeded,
        "SELECT id FROM decide.approval WHERE tenant_id = :t AND move_id = :m",
        {"t": str(seeded.tenant_id), "m": str(unapproved_id)},
    )
    unapproved_approval_id = (
        unapproved_approval if isinstance(unapproved_approval, UUID) else unapproved_approval[0]
    )
    expected_problem(
        _post(
            env,
            "/api/transfers/reserve",
            {
                "id": str(unapproved_id),
                "expected_version": 1,
                "approval_id": str(unapproved_approval_id),
                "stock_id": str(env["stocks"]["a"]),
                "qty": "100",
                "seq": 1,
            },
        ),
        422,
        "RULE_FAILED",
    )

    # 版本冲突
    expected_problem(
        _post(
            env,
            "/api/transfers/reserve",
            {
                "id": str(move_id),
                "expected_version": 99,
                "approval_id": str(approval_id),
                "stock_id": str(env["stocks"]["a"]),
                "qty": "700",
                "seq": 1,
            },
        ),
        409,
        "CONFLICT",
    )
    # 来源可用不足阻止占用
    expected_problem(
        _post(
            env,
            "/api/transfers/reserve",
            {
                "id": str(move_id),
                "expected_version": 1,
                "approval_id": str(approval_id),
                "stock_id": str(env["stocks"]["a"]),
                "qty": "5000",
                "seq": 1,
            },
        ),
        422,
        "RULE_FAILED",
    )
    # 正常占用：来源占用量增加，可用下降
    reserved = _post(
        env,
        "/api/transfers/reserve",
        {
            "id": str(move_id),
            "expected_version": 1,
            "approval_id": str(approval_id),
            "stock_id": str(env["stocks"]["a"]),
            "qty": "700",
            "seq": 1,
        },
    )
    assert reserved.status_code == 202, reserved.text
    stock_after = _rows(
        seeded,
        "SELECT good, reserved FROM logi.stock WHERE tenant_id = :t AND id = :id",
        {"t": str(seeded.tenant_id), "id": str(env["stocks"]["a"])},
    )[0]
    assert Decimal(str(stock_after["reserved"])) == Decimal("700")
    assert Decimal(str(stock_after["good"])) == Decimal("900")
    stocks = {s["id"]: s for s in _get(env, params={"limit": 100}).json()["stocks"]}
    assert stocks[str(env["stocks"]["a"])]["free"] == "200"

    # 并发占用总量不超过可用量：已占用 700 后可用仅 200
    over = expected_problem(_propose(env, qty="700"), 422, "RULE_FAILED")
    assert "可用安全余量不足" in over["message"]
    second = _propose(env, qty="200")
    assert second.status_code == 201, second.text
    second_id = uuid.UUID(second.json()["id"])
    second_approval = _approve(env, second_id)
    # 超出剩余可用的占用被拒绝
    expected_problem(
        _post(
            env,
            "/api/transfers/reserve",
            {
                "id": str(second_id),
                "expected_version": 1,
                "approval_id": str(second_approval),
                "stock_id": str(env["stocks"]["a"]),
                "qty": "300",
                "seq": 1,
            },
        ),
        422,
        "RULE_FAILED",
    )
    # 占用 200 可以成功
    ok_reserve = _post(
        env,
        "/api/transfers/reserve",
        {
            "id": str(second_id),
            "expected_version": 1,
            "approval_id": str(second_approval),
            "stock_id": str(env["stocks"]["a"]),
            "qty": "200",
            "seq": 2,
        },
    )
    assert ok_reserve.status_code == 202, ok_reserve.text
    assert (
        _rows(
            seeded,
            "SELECT reserved FROM logi.stock WHERE tenant_id = :t AND id = :id",
            {"t": str(seeded.tenant_id), "id": str(env["stocks"]["a"])},
        )[0]["reserved"]
        == Decimal("900")
    )

    # 出库：释放占用、扣减来源良品、在途增加
    dispatched = _post(
        env,
        "/api/transfers/dispatch",
        {
            "id": str(move_id),
            "expected_version": 2,
            "approval_id": str(approval_id),
            "qty": "700",
            "seq": 1,
        },
    )
    assert dispatched.status_code == 202, dispatched.text
    after_dispatch = _row(env, move_id)
    assert after_dispatch["shipped"] == "700"
    assert after_dispatch["in_transit"] == "700"
    assert after_dispatch["state"] == "in_transit"
    origin_stock = _rows(
        seeded,
        "SELECT good, reserved FROM logi.stock WHERE tenant_id = :t AND id = :id",
        {"t": str(seeded.tenant_id), "id": str(env["stocks"]["a"])},
    )[0]
    assert Decimal(str(origin_stock["good"])) == Decimal("200")
    assert Decimal(str(origin_stock["reserved"])) == Decimal("200")
    events = _get(env, params={"limit": 100}).json()["events"]
    dispatch_events = [e for e in events if e["move_id"] == str(move_id) and e["kind"] == "dispatch"]
    assert dispatch_events and dispatch_events[0]["qty"] == "700"

    # 未占用数量不足时不能出库
    expected_problem(
        _post(
            env,
            "/api/transfers/dispatch",
            {
                "id": str(second_id),
                "expected_version": 2,
                "approval_id": str(second_approval),
                "qty": "500",
                "seq": 3,
            },
        ),
        422,
        "RULE_FAILED",
    )
    # 取消未发运数量：释放占用
    cancelled = _post(
        env,
        "/api/transfers/cancel",
        {
            "id": str(second_id),
            "expected_version": 2,
            "qty": "200",
            "reason": "需求取消",
            "approval_id": str(second_approval),
            "seq": 4,
        },
    )
    assert cancelled.status_code == 202, cancelled.text
    after_cancel = _row(env, second_id)
    assert after_cancel["cancelled"] == "200"
    origin_stock2 = _rows(
        seeded,
        "SELECT good, reserved FROM logi.stock WHERE tenant_id = :t AND id = :id",
        {"t": str(seeded.tenant_id), "id": str(env["stocks"]["a"])},
    )[0]
    assert Decimal(str(origin_stock2["reserved"])) == Decimal("0")
    assert Decimal(str(origin_stock2["good"])) == Decimal("200")
    # 已发运数量不能取消
    shipped_version = int(_row(env, move_id)["row_ver"])
    expected_problem(
        _post(
            env,
            "/api/transfers/cancel",
            {
                "id": str(move_id),
                "expected_version": shipped_version,
                "qty": "100",
                "reason": "已发运",
                "approval_id": str(approval_id),
                "seq": 2,
            },
        ),
        422,
        "RULE_FAILED",
    )
    # 报损：需凭证，且不超过在途
    expected_problem(
        _post(
            env,
            "/api/transfers/loss",
            {
                "id": str(move_id),
                "expected_version": shipped_version,
                "qty": "50",
                "evidence_id": str(env["files"]["unscanned"]),
                "approval_id": str(approval_id),
                "seq": 3,
            },
        ),
        422,
        "RULE_FAILED",
    )
    lost = _post(
        env,
        "/api/transfers/loss",
        {
            "id": str(move_id),
            "expected_version": shipped_version,
            "qty": "50",
            "evidence_id": str(env["files"]["ok"]),
            "approval_id": str(approval_id),
            "seq": 4,
        },
    )
    assert lost.status_code == 202, lost.text
    after_loss = _row(env, move_id)
    assert after_loss["lost"] == "50"
    assert after_loss["in_transit"] == "650"
    audits = [
        row
        for row in seeded.audit_rows()
        if row["operation"] == "transfers.loss" and row["decision"] == "allow"
    ]
    assert audits and "授权凭证" in audits[-1]["reason"]


def test_transfer_release_partial_inbound_once_and_target_availability(
    transfer_env: dict[str, Any],
) -> None:
    env = transfer_env
    seeded: Seeded = env["seeded"]
    proposed = _propose(env, qty="700")
    assert proposed.status_code == 201, proposed.text
    move_id = uuid.UUID(proposed.json()["id"])
    approval_id = _approve(env, move_id)
    assert (
        _post(
            env,
            "/api/transfers/reserve",
            {
                "id": str(move_id),
                "expected_version": 1,
                "approval_id": str(approval_id),
                "stock_id": str(env["stocks"]["a"]),
                "qty": "700",
                "seq": 1,
            },
        ).status_code
        == 202
    )
    assert (
        _post(
            env,
            "/api/transfers/dispatch",
            {
                "id": str(move_id),
                "expected_version": 2,
                "approval_id": str(approval_id),
                "qty": "700",
                "seq": 1,
            },
        ).status_code
        == 202
    )

    # 收货行：400 件先到（未放行）
    receipt_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO logi.receipt
          (tenant_id, id, move_id, external, qty, released, rejected, received_at)
        VALUES (:t, :id, :move, 'RCV-TR-1', 400, 0, 0, :received)
        """,
        {"t": str(seeded.tenant_id), "id": str(receipt_id), "move": str(move_id), "received": datetime.now(UTC)},
    )
    row_after_receipt = _row(env, move_id)
    assert row_after_receipt["received"] == "400"
    assert row_after_receipt["in_transit"] == "300"
    assert row_after_receipt["released"] == "0"
    # 未放行的收货不进入目标可用
    target_good_before = _rows(
        seeded,
        """
        SELECT COALESCE(sum(good), 0) AS good FROM logi.stock
        WHERE tenant_id = :t AND site_id = :site AND material_id = :mat
        """,
        {
            "t": str(seeded.tenant_id),
            "site": str(env["sites"]["b"]),
            "mat": str(env["materials"]["main"]),
        },
    )[0]["good"]
    assert Decimal(str(target_good_before)) == Decimal("100")

    # 部分放行 250：只有放行数量进入目标可用
    release_version = int(_row(env, move_id)["row_ver"])
    released = _post(
        env,
        "/api/transfers/release",
        {
            "id": str(move_id),
            "expected_version": release_version,
            "receipt_id": str(receipt_id),
            "qty": "250",
            "evidence_id": str(env["files"]["ok"]),
            "approval_id": str(approval_id),
            "seq": 2,
        },
    )
    assert released.status_code == 202, released.text
    target_good_after = _rows(
        seeded,
        """
        SELECT COALESCE(sum(good), 0) AS good FROM logi.stock
        WHERE tenant_id = :t AND site_id = :site AND material_id = :mat
        """,
        {
            "t": str(seeded.tenant_id),
            "site": str(env["sites"]["b"]),
            "mat": str(env["materials"]["main"]),
        },
    )[0]["good"]
    assert Decimal(str(target_good_after)) == Decimal("350")
    row_after_release = _row(env, move_id)
    assert row_after_release["released"] == "250"
    assert row_after_release["in_transit"] == "300"
    # 放行数量超过可放行数量被拒绝
    expected_problem(
        _post(
            env,
            "/api/transfers/release",
            {
                "id": str(move_id),
                "expected_version": release_version + 1,
                "receipt_id": str(receipt_id),
                "qty": "200",
                "evidence_id": str(env["files"]["ok"]),
                "approval_id": str(approval_id),
                "seq": 3,
            },
        ),
        422,
        "RULE_FAILED",
    )

    # 第二批 300 件到货并放行：目标可用累计增加 300，剩余 300 件未放行不进入可用
    receipt2 = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO logi.receipt
          (tenant_id, id, move_id, external, qty, released, rejected, received_at)
        VALUES (:t, :id, :move, 'RCV-TR-2', 300, 0, 0, :received)
        """,
        {"t": str(seeded.tenant_id), "id": str(receipt2), "move": str(move_id), "received": datetime.now(UTC)},
    )
    assert (
        _post(
            env,
            "/api/transfers/release",
            {
                "id": str(move_id),
                "expected_version": int(_row(env, move_id)["row_ver"]),
                "receipt_id": str(receipt2),
                "qty": "300",
                "evidence_id": str(env["files"]["ok"]),
                "approval_id": str(approval_id),
                "seq": 4,
            },
        ).status_code
        == 202
    )
    final_row = _row(env, move_id)
    assert final_row["received"] == "700"
    assert final_row["released"] == "550"
    assert final_row["in_transit"] == "0"
    target_final = _rows(
        seeded,
        """
        SELECT COALESCE(sum(good), 0) AS good FROM logi.stock
        WHERE tenant_id = :t AND site_id = :site AND material_id = :mat
        """,
        {
            "t": str(seeded.tenant_id),
            "site": str(env["sites"]["b"]),
            "mat": str(env["materials"]["main"]),
        },
    )[0]["good"]
    # 初始 100 + 放行 250 + 放行 300 = 650；未放行 150 不进入可用
    assert Decimal(str(target_final)) == Decimal("650")
    # 守恒：出库 700 = 实收 700 + 在途 0 + 损耗 0 + 退回 0
    assert Decimal(final_row["shipped"]) == (
        Decimal(final_row["received"])
        + Decimal(final_row["in_transit"])
        + Decimal(final_row["lost"])
        + Decimal(final_row["returned"])
    )
    # 重复签收同一来源行只入账一次
    dup = expected_problem(
        _post(
            env,
            "/api/transfers/release",
            {
                "id": str(move_id),
                "expected_version": int(_row(env, move_id)["row_ver"]),
                "receipt_id": str(receipt2),
                "qty": "10",
                "evidence_id": str(env["files"]["ok"]),
                "approval_id": str(approval_id),
                "seq": 5,
            },
        ),
        422,
        "RULE_FAILED",
    )
    assert "重复签收" in dup["message"]
    # 未放行数量不计入目标可用：收货行 released 合计 = 550
    released_total = _rows(
        seeded,
        """
        SELECT COALESCE(sum(released), 0) AS released FROM logi.receipt
        WHERE tenant_id = :t AND move_id = :m
        """,
        {"t": str(seeded.tenant_id), "m": str(move_id)},
    )[0]["released"]
    assert Decimal(str(released_total)) == Decimal("550")


def test_transfer_list_filters_pagination_org_isolation_and_permissions(
    transfer_env: dict[str, Any],
) -> None:
    env = transfer_env
    seeded: Seeded = env["seeded"]
    proposed = _propose(env, qty="300")
    assert proposed.status_code == 201, proposed.text
    move_id = uuid.UUID(proposed.json()["id"])

    page = _get(env, params={"limit": 100}).json()
    assert page["summary"]["total_moves"] == 1
    assert page["summary"]["draft"] == 1
    assert page["summary"]["total_qty"] == "300"
    assert page["summary"]["total_in_transit"] == "0"
    assert "出库量 = 目标实收" in page["summary"]["note"]
    assert page["stocks"]
    assert page["events"] == []

    assert _get(env, params={"state": "draft"}).json()["summary"]["total_moves"] == 1
    assert _get(env, params={"state": "in_transit"}).json()["summary"]["total_moves"] == 0
    assert len(_get(env, params={"ref_no": "MV-"}).json()["items"]) == 1
    assert (
        len(
            _get(env, params={"material_id": str(env["materials"]["main"])}).json()["items"]
        )
        == 1
    )
    # 游标分页
    first = _get(env, params={"limit": 1}).json()
    assert len(first["items"]) == 1
    expected_problem(_get(env, params={"state": "bad"}), 400, "BAD_INPUT")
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
    expected_problem(_get(env, account="noperm"), 403, "DENIED")
    # 组织隔离
    other_page = _get(env, account="other_planner", org_code="OTHER").json()
    assert other_page["summary"]["total_moves"] == 0
    expected_problem(
        _get(env, account="other_planner", org_code="OTHER", params={"id": str(move_id)}),
        404,
        "NOT_VISIBLE",
    )
    # 仓储角色只读：不能发起建议
    expected_problem(_propose(env, account="warehouse"), 403, "DENIED")
    del seeded
